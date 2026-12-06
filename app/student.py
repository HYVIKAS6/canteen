import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path

import click
from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, session, url_for
from flask.cli import with_appcontext

from . import IST, LABELS, STAGES, TERMINAL, audit_log, check_rate_limit, db, now, settings, timestamp
from .data import MENU
from .accounts import guest_key

student = Blueprint('student', __name__)


def menu_items():
    return db().execute("""
        SELECT m.*, c.name AS category, COALESCE(p.sold, 0) AS sold
        FROM menu m JOIN categories c ON c.id=m.category_id
        LEFT JOIN (
            SELECT i.item_id, SUM(i.quantity) AS sold
            FROM order_items i JOIN orders o ON o.id=i.order_id
            WHERE o.status='Collected' GROUP BY i.item_id
        ) p ON m.id=p.item_id
        WHERE m.archived=0 ORDER BY m.category_id, m.id
    """).fetchall()


def _window_conflicts(item_windows, win_start, win_end, any_slot_fits):
    """Identify items responsible for incompatible or unfulfillable serving windows."""
    if not item_windows:
        return []
    conflicts = []
    seen = set()
    if win_start > win_end:
        for i, (id_a, name_a, start_a, end_a) in enumerate(item_windows):
            for j, (_, _, start_b, end_b) in enumerate(item_windows):
                if i != j and max(start_a, start_b) > min(end_a, end_b):
                    if id_a not in seen:
                        seen.add(id_a)
                        conflicts.append({'id': id_a, 'name': name_a, 'serving_start': start_a, 'serving_end': end_a})
                    break
    if not conflicts and (win_start > win_end or not any_slot_fits):
        for item_id, name, s_start, s_end in item_windows:
            if s_start == win_start or s_end == win_end:
                if item_id not in seen:
                    seen.add(item_id)
                    conflicts.append({'id': item_id, 'name': name, 'serving_start': s_start, 'serving_end': s_end})
    return conflicts


def pickup_slots(config, prep, clock, item_windows=None):
    effective_prep = max(config['prep'], prep)
    if item_windows:
        win_start = max(w[2] for w in item_windows)
        win_end = min(w[3] for w in item_windows)
    else:
        win_start = config['opens']
        win_end = config['closes']

    if config['paused']:
        window_compatible = win_start <= win_end
        conflicts = _window_conflicts(item_windows, win_start, win_end, True) if not window_compatible else []
        return {
            'slots': [],
            'timeline': [],
            'prep': effective_prep,
            'window_compatible': window_compatible,
            'window_start': win_start,
            'window_end': win_end,
            'conflicts': conflicts,
            'recommended_slot': None,
        }

    start = datetime.fromisoformat(f"{clock.date()}T{config['opens']}").replace(tzinfo=IST)
    close = datetime.fromisoformat(f"{clock.date()}T{config['closes']}").replace(tzinfo=IST)
    interval = timedelta(minutes=config['duration'])
    earliest = clock + timedelta(minutes=effective_prep)
    booked = {
        row['starts']: row for row in db().execute("""
            SELECT p.starts, p.closed, COALESCE(p.capacity, ?) AS slot_cap, COUNT(o.id) AS used
            FROM pickup_slots p
            LEFT JOIN orders o ON o.slot=p.starts AND o.status NOT IN ('Cancelled','Rejected')
            WHERE substr(p.starts,1,10) BETWEEN ? AND ? GROUP BY p.starts
        """, (config['capacity'], str(clock.date()), str(clock.date() + timedelta(days=1))))
    }

    has_valid_range = win_start <= win_end
    any_slot_fits = False
    timeline = []
    for day in range(2):
        day_label = 'Today' if day == 0 else 'Tomorrow'
        cursor = start + timedelta(days=day)
        while cursor < close + timedelta(days=day):
            if cursor >= earliest:
                key = cursor.isoformat(timespec='minutes')
                record = booked.get(key)
                slot_cap = record['slot_cap'] if record else config['capacity']
                used = record['used'] if record else 0
                remaining = max(0, slot_cap - used)
                slot_hhmm = cursor.strftime('%H:%M')
                in_window = (not item_windows) or (has_valid_range and win_start <= slot_hhmm <= win_end)
                if in_window:
                    any_slot_fits = True
                if record and record['closed']:
                    status_code, status_label, selectable = 'closed', 'Closed', False
                elif not in_window:
                    status_code, status_label, selectable = 'window_incompatible', 'Outside item window', False
                elif remaining <= 0:
                    status_code, status_label, selectable = 'full', 'Full', False
                elif remaining <= max(1, slot_cap // 3):
                    status_code, status_label, selectable = 'filling', 'Filling up', True
                else:
                    status_code, status_label, selectable = 'available', 'Available', True
                time_label = cursor.strftime('%I:%M %p').lstrip('0')
                label = cursor.strftime('%d %b · %I:%M %p').lstrip('0')
                timeline.append({
                    'value': key,
                    'date': str(cursor.date()),
                    'day_label': day_label,
                    'time_label': time_label,
                    'label': label,
                    'used': used,
                    'capacity': slot_cap,
                    'remaining': remaining,
                    'status': status_code,
                    'status_label': status_label,
                    'selectable': selectable,
                    'recommended': False,
                })
            cursor += interval

    window_compatible = has_valid_range and (any_slot_fits or not timeline)
    conflicts = [] if window_compatible else _window_conflicts(item_windows, win_start, win_end, any_slot_fits)

    slots = []
    recommended_slot = None
    for entry in timeline:
        if entry['selectable']:
            if recommended_slot is None:
                entry['recommended'] = True
                recommended_slot = entry['value']
            slots.append({'value': entry['value'], 'label': entry['label']})

    return {
        'slots': slots,
        'timeline': timeline,
        'prep': effective_prep,
        'window_compatible': window_compatible,
        'window_start': win_start,
        'window_end': win_end,
        'conflicts': conflicts,
        'recommended_slot': recommended_slot,
    }


def order_details(reference):
    order = db().execute('SELECT * FROM orders WHERE reference=?', (reference,)).fetchone()
    if order is not None:
        owner = db().execute('SELECT * FROM order_owners WHERE order_id=?', (order['id'],)).fetchone()
        if owner:
            allowed = (owner['customer_id'] is not None and owner['customer_id'] == session.get('customer')
                       or owner['guest_key'] is not None and owner['guest_key'] == session.get('guest_key'))
        else:
            # Older tickets were issued as private bearer links, before accounts existed.
            # Seeded examples have no customer. Their references stay staff-side.
            allowed = not order['demo']
        if not allowed:
            abort(404)
    if order is None:
        abort(404)
    items = db().execute('SELECT * FROM order_items WHERE order_id=? ORDER BY item_id', (order['id'],)).fetchall()
    history = db().execute('SELECT * FROM status_history WHERE order_id=? ORDER BY id', (order['id'],)).fetchall()
    return order, items, history


@student.get('/')
def home():
    config = settings()
    clock = now()
    open_now = not config['paused'] and config['opens'] <= clock.strftime('%H:%M') < config['closes']
    return render_template('home.html', config=config, open_now=open_now, items=menu_items(),
                           categories=db().execute('SELECT * FROM categories ORDER BY id').fetchall())


@student.get('/menu')
def menu():
    return render_template('menu.html', items=menu_items(),
                           categories=db().execute('SELECT * FROM categories ORDER BY id').fetchall())


@student.get('/checkout')
def checkout():
    guest_key()
    key = session.get('checkout_key')
    if not key or db().execute('SELECT 1 FROM orders WHERE request_key=?', (key,)).fetchone():
        session['checkout_key'] = secrets.token_urlsafe(24)
    return render_template('checkout.html', items=menu_items(), config=settings(), date=now().date(),
                           checkout_key=session['checkout_key'])


@student.get('/api/slots')
def slots():
    try:
        prep = int(request.args.get('prep', 0))
        if not 0 <= prep <= 120:
            raise ValueError
    except ValueError:
        abort(400, 'Invalid preparation duration.')
    item_windows = None
    items_param = request.args.get('items', '').strip()
    if items_param:
        raw_ids = [part.strip() for part in items_param.split(',') if part.strip()]
        if len(raw_ids) > 50 or any(not re.fullmatch(r'[1-9][0-9]{0,17}', part) for part in raw_ids):
            abort(400, 'Invalid menu item selection.')
        unique_ids = list(dict.fromkeys(int(part) for part in raw_ids))
        if unique_ids:
            placeholders = ','.join('?' for _ in unique_ids)
            rows = db().execute(
                f'SELECT id, name, prep, serving_start, serving_end FROM menu WHERE archived=0 AND id IN ({placeholders})',
                unique_ids,
            ).fetchall()
            if rows:
                prep = min(120, max(prep, *(row['prep'] for row in rows)))
                item_windows = [(row['id'], row['name'], row['serving_start'], row['serving_end']) for row in rows]
    config = settings()
    return jsonify(**pickup_slots(config, prep, now(), item_windows=item_windows))


def save_order(connection, guest, usn, notes, slot, request_key, items, created, demo=0):
    total = sum(item['price'] * quantity for item, quantity in items)
    reference = secrets.token_urlsafe(32)
    connection.execute('INSERT OR IGNORE INTO pickup_slots(starts) VALUES(?)', (slot,))
    order_id = connection.execute("""
        INSERT INTO orders(reference,request_key,guest,usn,notes,slot,created,total,demo)
        VALUES(?,?,?,?,?,?,?,?,?)
    """, (reference, request_key, guest, usn, notes, slot, created, total, demo)).lastrowid
    connection.execute('UPDATE orders SET token=? WHERE id=?', (f'MIT-{order_id:04d}', order_id))
    connection.execute("INSERT INTO status_history(order_id,status,created) VALUES(?,'Placed',?)", (order_id, created))
    for item, quantity in items:
        connection.execute('INSERT INTO order_items VALUES(?,?,?,?,?)',
                           (order_id, item['id'], item['name'], item['price'], quantity))
        if not demo:
            connection.execute('UPDATE menu SET stock=stock-? WHERE id=?', (quantity, item['id']))
            connection.execute("""
                INSERT INTO inventory(item_id,order_id,delta,reason,created) VALUES(?,?,?,'Order',?)
            """, (item['id'], order_id, -quantity, created))
    return reference, order_id


@student.post('/api/orders')
def place_order():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        abort(400, 'Invalid order.')
    allowed = {'guest', 'usn', 'notes', 'slot', 'items', 'key'}
    if payload.keys() - allowed:
        abort(400, 'Unexpected order fields. Prices are calculated at the canteen.')
    fields = [payload.get(name, '') for name in ('guest', 'usn', 'notes', 'slot', 'key')]
    if any(not isinstance(value, str) for value in fields):
        abort(400, 'Enter valid checkout details.')
    guest, usn, notes, slot, key = (value.strip() for value in fields)
    if not (1 <= len(guest) <= 60 and re.fullmatch(r'[A-Za-z0-9]{4,20}', usn) and len(notes) <= 250):
        abort(400, 'Enter a demo name, an alphanumeric sample USN and up to 250 characters of instructions.')
    if not key or key != session.get('checkout_key'):
        abort(400, 'Reload checkout to start a new order.')
    quantities = payload.get('items')
    if not isinstance(quantities, dict) or not 1 <= len(quantities) <= 30:
        abort(400, 'Add between 1 and 30 different food items.')
    if any(not re.fullmatch(r'[1-9][0-9]{0,17}', item_id) or type(qty) is not int or not 1 <= qty <= 20
           for item_id, qty in quantities.items()):
        abort(400, 'Each quantity must be between 1 and 20.')
    connection = db()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        prior = connection.execute('SELECT reference FROM orders WHERE request_key=?', (key,)).fetchone()
        if prior:
            reference = prior['reference']
        else:
            customer = session.get('customer')
            rl_identity = (
                f'customer:{customer}'
                if customer is not None
                else (session.get('guest_key') or request.remote_addr or 'unknown')
            )
            check_rate_limit(connection, 'orders', rl_identity, 30, 60)
            items = []
            for item_id, quantity in quantities.items():
                item = connection.execute('SELECT * FROM menu WHERE id=?',
                                          (item_id,)).fetchone()
                if not item or item['archived'] or not item['available'] or item['stock'] < quantity:
                    abort(400, f"{item['name'] if item else 'An item'} has insufficient stock or is unavailable.")
                items.append((item, quantity))
            clock = now()
            item_windows = [(item['id'], item['name'], item['serving_start'], item['serving_end']) for item, _ in items]
            slot_info = pickup_slots(settings(), max(i['prep'] for i, _ in items), clock, item_windows=item_windows)
            if not slot_info['window_compatible']:
                conflict_names = ', '.join(conflict['name'] for conflict in slot_info['conflicts'])
                abort(400, (
                    f'Selected items have incompatible serving windows ({conflict_names}).'
                    if conflict_names else 'Selected items have incompatible serving windows.'
                ))
            if slot not in {entry['value'] for entry in slot_info['slots']}:
                matching = next((entry for entry in slot_info['timeline'] if entry['value'] == slot), None)
                if matching and matching['status'] == 'window_incompatible':
                    abort(400, f"That pickup time is outside the serving window ({slot_info['window_start']}–{slot_info['window_end']}).")
                abort(400, 'That pickup time is unavailable. Choose another slot.')
            reference, order_id = save_order(connection, guest, usn.upper(), notes, slot, key, items,
                                             clock.isoformat(timespec='seconds'))
            connection.execute('INSERT INTO order_owners VALUES(?,?,?)',
                               (order_id, customer, None if customer else guest_key()))
            actor_type = 'customer' if customer is not None else 'guest'
            actor_label = session.get('username') or 'guest'
            audit_log(connection, actor_type, customer, actor_label, 'order.placed', 'order', order_id,
                      f'token=MIT-{order_id:04d} slot={slot}')
    return jsonify(url=url_for('student.receipt', reference=reference))


def _cancel_order(reference):
    order, _, _ = order_details(reference)
    connection = db()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        current = connection.execute('SELECT * FROM orders WHERE id=?', (order['id'],)).fetchone()
        if not current or current['status'] != 'Placed':
            abort(400, 'Only orders in Placed status can be cancelled.')
        created = timestamp()
        if not current['demo']:
            items = connection.execute('SELECT item_id, quantity FROM order_items WHERE order_id=?',
                                       (current['id'],)).fetchall()
            for item in items:
                connection.execute('UPDATE menu SET stock=stock+? WHERE id=?', (item['quantity'], item['item_id']))
                connection.execute(
                    "INSERT INTO inventory(item_id,order_id,delta,reason,created) VALUES(?,?,?,'Restored',?)",
                    (item['item_id'], current['id'], item['quantity'], created),
                )
        connection.execute("UPDATE orders SET status='Cancelled' WHERE id=?", (current['id'],))
        connection.execute("INSERT INTO status_history(order_id,status,created) VALUES(?,'Cancelled',?)",
                           (current['id'], created))
        customer = session.get('customer')
        actor_type = 'customer' if customer is not None else 'guest'
        actor_label = session.get('username') or 'guest'
        audit_log(connection, actor_type, customer, actor_label, 'order.cancelled', 'order', current['id'],
                  f"token={current['token']}")


@student.post('/order/<reference>/cancel')
def cancel_order(reference):
    _cancel_order(reference)
    flash('Order cancelled.')
    next_url = request.form.get('next')
    target = '/my-orders' if next_url == '/my-orders' else url_for('student.receipt', reference=reference)
    return redirect(target, code=303)


@student.post('/api/order/<reference>/cancel')
def api_cancel_order(reference):
    _cancel_order(reference)
    return jsonify(status='Cancelled', label=LABELS.get('Cancelled', 'Cancelled'), can_cancel=False)


@student.get('/order/<reference>')
def receipt(reference):
    order, items, history = order_details(reference)
    return render_template('receipt.html', order=order, items=items, history=history)


@student.get('/order/<reference>/track')
def track(reference):
    order, _, history = order_details(reference)
    return render_template('track.html', order=order, history=history, stages=STAGES, terminal=TERMINAL)


@student.get('/api/order/<reference>')
def status(reference):
    order, _, history = order_details(reference)
    return jsonify(
        status=order['status'],
        label=LABELS.get(order['status'], order['status']),
        can_cancel=order['status'] == 'Placed',
        refreshed_at=now().strftime('%I:%M:%S %p IST').lstrip('0'),
        history=[dict(row) for row in history],
    )


@click.command('seed-demo')
@with_appcontext
def seed_demo():
    """Add fictional menu entries and labelled historical orders without resetting selected edits."""
    connection = db()
    assets = Path(__file__).resolve().parent.parent / 'static/images'
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        for category, entries in MENU.items():
            connection.execute('INSERT OR IGNORE INTO categories(name) VALUES(?)', (category,))
            category_id = connection.execute('SELECT id FROM categories WHERE name=?', (category,)).fetchone()[0]
            for name, description, price, image, portion, serving_start, serving_end in entries:
                filename = f'{image}.webp'
                if not (assets / filename).exists():
                    filename = 'fallback.svg'
                connection.execute("""
                    INSERT OR IGNORE INTO menu(category_id,name,description,price,image,stock,special,portion,serving_start,serving_end)
                    VALUES(?,?,?,?,?,?,?,?,?,?)
                """, (category_id, name, description, price * 100, filename,
                      0 if name == 'Badam Milk' else 40, int(name in ('Masala Dosa', 'Pav Bhaji Combo')),
                      portion, serving_start, serving_end))
        sample_time = (now() - timedelta(days=1)).replace(hour=12, minute=0, second=0, microsecond=0)
        for number, name in enumerate(('Masala Dosa', 'Idli & Chutney', 'Punjabi Samosa', 'Filter Coffee')):
            key = f'seed-demo-{number}'
            if connection.execute('SELECT 1 FROM orders WHERE request_key=?', (key,)).fetchone():
                continue
            item = connection.execute('SELECT * FROM menu WHERE name=?', (name,)).fetchone()
            if item is None:
                continue
            _, order_id = save_order(connection, f'Demo Guest {number + 1}', f'DEMO000{number + 1}', '',
                                     sample_time.isoformat(timespec='minutes'), key, [(item, 5 - number)],
                                     (sample_time - timedelta(minutes=30)).isoformat(timespec='seconds'), demo=1)
            connection.execute("UPDATE orders SET status='Collected' WHERE id=?", (order_id,))
            connection.executemany('INSERT INTO status_history(order_id,status,created) VALUES(?,?,?)',
                                   [(order_id, status, sample_time.isoformat(timespec='seconds')) for status in STAGES[1:]])
    click.echo('Fictional menu and labelled demonstration orders are available.')
