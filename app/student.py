import re
import secrets
from datetime import datetime, timedelta
from pathlib import Path

import click
from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, session, url_for
from flask.cli import with_appcontext

from . import (
    FULFILMENT_LABELS, IST, LABELS, PAYMENT_LABELS, STAGES, TERMINAL,
    audit_log, check_rate_limit, current_customer, db, now, settings, timestamp,
)
from .data import MENU
from .accounts import guest_key
from .payments import demo_claim_enabled, provider_configured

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


def _instant_pickup(config, effective_prep, clock, start, close, interval, booked, win_start, win_end):
    """Compute immediate pickup availability and earliest open slot for today."""
    ready_dt = clock + timedelta(minutes=effective_prep)
    opens = config['opens']
    closes = config['closes']
    if config['paused']:
        return {
            'available': False,
            'slot': None,
            'ready_at_label': None,
            'eta_minutes': effective_prep,
            'reason': 'Ordering is currently paused.',
        }
    if not (opens <= clock.strftime('%H:%M') < closes):
        return {
            'available': False,
            'slot': None,
            'ready_at_label': None,
            'eta_minutes': effective_prep,
            'reason': f'Canteen is closed right now (hours {opens}–{closes} IST).',
        }
    if win_start > win_end:
        return {
            'available': False,
            'slot': None,
            'ready_at_label': None,
            'eta_minutes': effective_prep,
            'reason': 'Items in your cart have incompatible serving windows.',
        }
    if ready_dt.date() != clock.date():
        return {
            'available': False,
            'slot': None,
            'ready_at_label': None,
            'eta_minutes': effective_prep,
            'reason': 'Preparation finishes after closing or outside item serving windows.',
        }

    min_slot = ready_dt - timedelta(minutes=max(0, config['duration'] - 1))
    max_slot = ready_dt + timedelta(minutes=30)
    candidate_in_window = False
    slot_dt = start
    while slot_dt < close:
        if min_slot <= slot_dt <= max_slot and slot_dt >= start and slot_dt < close:
            slot_hhmm = slot_dt.strftime('%H:%M')
            if win_start <= slot_hhmm <= win_end:
                candidate_in_window = True
                slot_key = slot_dt.isoformat(timespec='minutes')
                record = booked.get(slot_key)
                slot_cap = record['slot_cap'] if record else config['capacity']
                used = record['used'] if record else 0
                closed = bool(record and record['closed'])
                if not closed and used < slot_cap:
                    return {
                        'available': True,
                        'slot': slot_key,
                        'ready_at_label': ready_dt.strftime('%I:%M %p').lstrip('0') + ' IST',
                        'slot_label': slot_dt.strftime('%d %b · %I:%M %p').lstrip('0'),
                        'eta_minutes': effective_prep,
                        'reason': None,
                    }
        slot_dt += interval

    reason = (
        'Immediate pickup slots are full.'
        if candidate_in_window
        else 'Preparation finishes after closing or outside item serving windows.'
    )
    return {
        'available': False,
        'slot': None,
        'ready_at_label': None,
        'eta_minutes': effective_prep,
        'reason': reason,
    }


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
        instant = _instant_pickup(config, effective_prep, clock, clock, clock, timedelta(minutes=config['duration']), {}, win_start, win_end)
        return {
            'slots': [],
            'timeline': [],
            'instant': instant,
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
            LEFT JOIN orders o ON o.slot=p.starts AND o.deleted_at IS NULL AND o.status NOT IN ('Cancelled','Rejected')
            WHERE substr(p.starts,1,10) BETWEEN ? AND ? GROUP BY p.starts
        """, (config['capacity'], str(clock.date()), str(clock.date() + timedelta(days=1))))
    }

    instant = _instant_pickup(
        config, effective_prep, clock, start, close, interval, booked, win_start, win_end
    )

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
        'instant': instant,
        'prep': effective_prep,
        'window_compatible': window_compatible,
        'window_start': win_start,
        'window_end': win_end,
        'conflicts': conflicts,
        'recommended_slot': recommended_slot,
    }


def order_details(reference):
    order = db().execute('SELECT * FROM orders WHERE reference=?', (reference,)).fetchone()
    if order is None:
        abort(404)
    owner = db().execute('SELECT * FROM order_owners WHERE order_id=?', (order['id'],)).fetchone()
    if owner:
        customer = current_customer()
        customer_id = customer['id'] if customer else None
        allowed = (
            owner['customer_id'] is not None and owner['customer_id'] == customer_id
            or owner['guest_key'] is not None and owner['guest_key'] == session.get('guest_key')
        )
    else:
        # Older tickets were issued as private bearer links, before accounts existed.
        # Seeded examples have no customer. Their references stay staff-side.
        allowed = not order['demo']
    if not allowed:
        abort(404)
    if order['deleted_at'] is not None:
        return order, [], []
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
    items = menu_items()
    available_items = [i for i in items if i['available'] and i['stock'] > 0]
    sold_out_items = [i for i in items if not i['available'] or i['stock'] == 0]
    return render_template(
        'menu.html',
        items=items,
        available_items=available_items,
        sold_out_items=sold_out_items,
        categories=db().execute('SELECT * FROM categories ORDER BY id').fetchall(),
    )


@student.get('/cart')
def cart():
    guest_key()
    return render_template('cart.html', items=menu_items(), config=settings())


@student.get('/checkout')
def checkout():
    customer = current_customer()
    guest_key()
    key = session.get('checkout_key')
    if not key or db().execute('SELECT 1 FROM orders WHERE request_key=?', (key,)).fetchone():
        session['checkout_key'] = secrets.token_urlsafe(24)
    return render_template(
        'checkout.html',
        customer=customer,
        items=menu_items(),
        config=settings(),
        date=now().date(),
        checkout_key=session['checkout_key'],
        online_enabled=provider_configured(),
        demo_payment_claim=demo_claim_enabled(),
    )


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


def save_order(
    connection,
    guest,
    usn,
    notes,
    slot,
    request_key,
    items,
    created,
    demo=0,
    fulfilment_mode='schedule',
    payment_method='cash',
    payment_status='awaiting_payment',
):
    total = sum(item['price'] * quantity for item, quantity in items)
    reference = secrets.token_urlsafe(32)
    connection.execute('INSERT OR IGNORE INTO pickup_slots(starts) VALUES(?)', (slot,))
    order_id = connection.execute("""
        INSERT INTO orders(
            reference, request_key, guest, usn, notes, slot, created, total, demo,
            fulfilment_mode, payment_method, payment_status
        )
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        reference, request_key, guest, usn, notes, slot, created, total, demo,
        fulfilment_mode, payment_method, payment_status,
    )).lastrowid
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
    customer = current_customer()
    if not customer:
        return jsonify(error='Sign in with an approved student or faculty account to place an order.'), 401
    if customer['status'] != 'approved':
        abort(403, 'Your account is pending admin approval and cannot place new orders.')

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        abort(400, 'Invalid order.')
    allowed = {'guest', 'usn', 'notes', 'slot', 'items', 'key', 'fulfilment_mode', 'payment_method'}
    if payload.keys() - allowed:
        abort(400, 'Unexpected order fields. Prices are calculated at the canteen.')

    raw_fields = {
        'guest': payload.get('guest', ''),
        'usn': payload.get('usn', ''),
        'notes': payload.get('notes', ''),
        'slot': payload.get('slot', ''),
        'key': payload.get('key', ''),
        'fulfilment_mode': payload.get('fulfilment_mode', 'schedule'),
        'payment_method': payload.get('payment_method', 'cash'),
    }
    if any(not isinstance(value, str) for value in raw_fields.values()):
        abort(400, 'Enter valid checkout details.')

    notes = raw_fields['notes'].strip()
    slot = raw_fields['slot'].strip()
    key = raw_fields['key'].strip()
    fulfilment_mode = raw_fields['fulfilment_mode'].strip().lower()
    payment_method = raw_fields['payment_method'].strip().lower()

    if len(notes) > 250:
        abort(400, 'Order instructions can be up to 250 characters.')
    if fulfilment_mode not in ('instant', 'schedule'):
        abort(400, 'Choose instant or scheduled pickup.')
    if payment_method not in ('cash', 'online'):
        abort(400, 'Choose cash or online payment.')
    if not key or key != session.get('checkout_key'):
        abort(400, 'Reload checkout to start a new order.')

    quantities = payload.get('items')
    if not isinstance(quantities, dict) or not 1 <= len(quantities) <= 30:
        abort(400, 'Add between 1 and 30 different food items.')
    if any(not re.fullmatch(r'[1-9][0-9]{0,17}', item_id) or type(qty) is not int or not 1 <= qty <= 20
           for item_id, qty in quantities.items()):
        abort(400, 'Each quantity must be between 1 and 20.')

    guest = (customer['full_name'] or customer['username']).strip()[:60]
    if customer['role'] == 'student':
        usn = (customer['usn'] or '').strip().upper()
        if not usn:
            abort(400, 'Your student profile is missing a USN.')
    else:
        usn = 'FACULTY'

    payment_status = (
        'pending_provider'
        if (payment_method == 'online' and provider_configured())
        else 'awaiting_payment'
    )

    connection = db()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        prior = connection.execute(
            """
            SELECT o.reference, o.deleted_at, o.payment_method, o.payment_status, ow.customer_id
            FROM orders o
            LEFT JOIN order_owners ow ON ow.order_id = o.id
            WHERE o.request_key = ?
            """,
            (key,),
        ).fetchone()
        if prior:
            if prior['customer_id'] != customer['id']:
                abort(403, 'Reload checkout to start a new order.')
            if prior['deleted_at'] is not None:
                return jsonify(error='Order removed by canteen admin.', removed=True), 410
            return jsonify(
                url=url_for('student.receipt', reference=prior['reference']),
                reference=prior['reference'],
                payment_method=prior['payment_method'],
                payment_status=prior['payment_status'],
            )

        check_rate_limit(connection, 'orders', f"customer:{customer['id']}", 30, 60)
        items = []
        for item_id, quantity in quantities.items():
            item = connection.execute('SELECT * FROM menu WHERE id=?', (item_id,)).fetchone()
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

        if fulfilment_mode == 'instant':
            if not slot_info['instant']['available']:
                abort(400, slot_info['instant']['reason'] or 'Instant pickup is unavailable right now.')
            chosen_slot = slot_info['instant']['slot']
        else:
            if slot not in {entry['value'] for entry in slot_info['slots']}:
                matching = next((entry for entry in slot_info['timeline'] if entry['value'] == slot), None)
                if matching and matching['status'] == 'window_incompatible':
                    abort(400, f"That pickup time is outside the serving window ({slot_info['window_start']}–{slot_info['window_end']}).")
                abort(400, 'That pickup time is unavailable. Choose another slot.')
            chosen_slot = slot

        reference, order_id = save_order(
            connection,
            guest,
            usn,
            notes,
            chosen_slot,
            key,
            items,
            clock.isoformat(timespec='seconds'),
            fulfilment_mode=fulfilment_mode,
            payment_method=payment_method,
            payment_status=payment_status,
        )
        connection.execute('INSERT INTO order_owners VALUES(?,?,?)', (order_id, customer['id'], None))
        actor_label = customer['full_name'] or customer['username']
        audit_log(
            connection,
            'customer',
            customer['id'],
            actor_label,
            'order.placed',
            'order',
            order_id,
            f'token=MIT-{order_id:04d} slot={chosen_slot} mode={fulfilment_mode} pay={payment_method}',
        )
    return jsonify(
        url=url_for('student.receipt', reference=reference),
        reference=reference,
        payment_method=payment_method,
        payment_status=payment_status,
    )


def _cancel_order(reference):
    order, _, _ = order_details(reference)
    if order['deleted_at'] is not None:
        return order
    connection = db()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        current = connection.execute('SELECT * FROM orders WHERE id=?', (order['id'],)).fetchone()
        if current and current['deleted_at'] is not None:
            return current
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
        customer = current_customer()
        actor_type = 'customer' if customer is not None else 'guest'
        actor_id = customer['id'] if customer is not None else None
        actor_label = (customer['full_name'] or customer['username']) if customer is not None else 'guest'
        audit_log(connection, actor_type, actor_id, actor_label, 'order.cancelled', 'order', current['id'],
                  f"token={current['token']}")
    return None


@student.post('/order/<reference>/cancel')
def cancel_order(reference):
    removed = _cancel_order(reference)
    if removed is not None:
        return render_template('removed_order.html', order=removed, message='Order removed by canteen admin.'), 410
    flash('Order cancelled.')
    next_url = request.form.get('next')
    target = '/my-orders' if next_url == '/my-orders' else url_for('student.receipt', reference=reference)
    return redirect(target, code=303)


@student.post('/api/order/<reference>/cancel')
def api_cancel_order(reference):
    removed = _cancel_order(reference)
    if removed is not None:
        return jsonify(error='Order removed by canteen admin.', removed=True), 410
    return jsonify(status='Cancelled', label=LABELS.get('Cancelled', 'Cancelled'), can_cancel=False)


@student.post('/order/<reference>/report-payment')
def report_payment(reference):
    if not demo_claim_enabled():
        abort(403, 'Demo payment reporting is disabled.')
    customer = current_customer()
    if not customer:
        abort(401, 'Sign in to report payment.')
    order = db().execute(
        """
        SELECT o.*
        FROM orders o
        JOIN order_owners ow ON ow.order_id = o.id
        WHERE o.reference = ? AND ow.customer_id = ?
        """,
        (reference, customer['id']),
    ).fetchone()
    if order is None:
        abort(404)
    if order['deleted_at'] is not None:
        return render_template('removed_order.html', order=order, message='Order removed by canteen admin.'), 410

    note = (request.form.get('note') or request.form.get('payment_note') or '').strip()[:120]
    connection = db()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        current = connection.execute('SELECT * FROM orders WHERE id=?', (order['id'],)).fetchone()
        if current is None:
            abort(404)
        if current['deleted_at'] is not None:
            return render_template('removed_order.html', order=current, message='Order removed by canteen admin.'), 410
        if current['status'] in ('Cancelled', 'Rejected'):
            abort(400, 'Cannot report payment for a cancelled or rejected order.')
        if current['payment_status'] not in ('awaiting_payment', 'pending_provider'):
            abort(400, 'Payment has already been reported or verified for this order.')
        connection.execute(
            "UPDATE orders SET payment_status='reported_paid', payment_note=? WHERE id=?",
            (note, current['id']),
        )
        actor_label = customer['full_name'] or customer['username']
        audit_log(
            connection,
            'customer',
            customer['id'],
            actor_label,
            'payment.reported',
            'order',
            str(current['id']),
            f"token={current['token']}",
        )
    flash('Payment reported — awaiting staff verification.')
    return redirect(url_for('student.receipt', reference=reference), code=303)


@student.get('/order/<reference>')
def receipt(reference):
    order, items, history = order_details(reference)
    if order['deleted_at'] is not None:
        return render_template('removed_order.html', order=order, message='Order removed by canteen admin.'), 410
    return render_template(
        'receipt.html',
        order=order,
        items=items,
        history=history,
        stages=STAGES,
        terminal=TERMINAL,
        demo_payment_claim=demo_claim_enabled(),
        online_enabled=provider_configured(),
    )


@student.get('/order/<reference>/track')
def track(reference):
    order, items, history = order_details(reference)
    if order['deleted_at'] is not None:
        return render_template('removed_order.html', order=order, message='Order removed by canteen admin.'), 410
    return render_template(
        'track.html',
        order=order,
        items=items,
        history=history,
        stages=STAGES,
        terminal=TERMINAL,
        demo_payment_claim=demo_claim_enabled(),
        online_enabled=provider_configured(),
    )


@student.get('/api/order/<reference>')
def status(reference):
    order, _, history = order_details(reference)
    if order['deleted_at'] is not None:
        return jsonify(error='Order removed by canteen admin.', removed=True), 410
    pay_status = order['payment_status']
    fulfilment = order['fulfilment_mode']
    return jsonify(
        status=order['status'],
        label=LABELS.get(order['status'], order['status']),
        payment_status=pay_status,
        payment_label=PAYMENT_LABELS.get(pay_status, pay_status),
        payment_method=order['payment_method'],
        fulfilment_mode=fulfilment,
        fulfilment_label=FULFILMENT_LABELS.get(fulfilment, fulfilment),
        assigned_staff_name=order['assigned_staff_name'],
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
