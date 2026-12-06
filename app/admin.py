import csv
import io
import re
import secrets
import sqlite3
import statistics
import time
import warnings
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path

from flask import (
    Blueprint,
    Response,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from PIL import Image, ImageOps
from werkzeug.security import check_password_hash, generate_password_hash

from . import IST, LABELS, STAGES, TRANSITIONS, audit_log, db, instance, now, settings, timestamp

admin = Blueprint('admin', __name__)
DUMMY_PASSWORD = generate_password_hash(secrets.token_urlsafe(32))
TIME_RE = re.compile(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]')
DATE_RE = re.compile(r'\d{4}-\d{2}-\d{2}')
SLOT_RE = re.compile(r'\d{4}-\d{2}-\d{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]\+05:30')
NEXT_STEP = {
    'Placed': ('Preparing', 'Start preparing'),
    'Accepted': ('Preparing', 'Start preparing'),
    'Preparing': ('Ready', 'Mark ready'),
    'Ready': ('Collected', 'Mark collected'),
}
KITCHEN_STATUS_FILTERS = ('active', 'all', 'Placed', 'Accepted', 'Preparing', 'Ready', 'Collected', 'Cancelled', 'Rejected')


def authorized(*roles):
    def decorator(view):
        @wraps(view)
        def guarded(*args, **kwargs):
            user = db().execute('SELECT * FROM admins WHERE id=?', (session.get('admin_id'),)).fetchone()
            if not user or user['version'] != session.get('version') or time.time() >= session.get('expires', 0):
                if request.method == 'GET' and not request.path.startswith('/api/'):
                    return redirect(url_for('admin.login'))
                abort(403)
            if user['role'] not in roles:
                abort(403)
            g.admin = user
            return view(*args, **kwargs)
        return guarded
    return decorator


def _parse_ist(value):
    """Parse an ISO timestamp string and ensure IST timezone awareness."""
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=IST)


def _money(value):
    """Format integer paise as an INR string matching Jinja's money filter."""
    amount = int(value or 0)
    return f'₹{amount // 100:,}' + (f'.{amount % 100:02d}' if amount % 100 else '')


def _slot_hour_label(hhmm):
    """Format an HH:MM string as 12-hour time like '2:00 PM'."""
    try:
        return datetime.strptime(hhmm, '%H:%M').strftime('%I:%M %p').lstrip('0')
    except ValueError:
        return hhmm


def _parse_date_str(raw_value, fallback_date):
    """Return a validated YYYY-MM-DD string or fallback_date."""
    candidate = (raw_value or '').strip()
    if DATE_RE.fullmatch(candidate):
        try:
            date.fromisoformat(candidate)
            return candidate
        except ValueError:
            pass
    return fallback_date


@admin.route('/admin/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username', '').strip().lower()[:64]
        password = request.form.get('password', '')
        identity = request.remote_addr or 'unknown'
        epoch = int(time.time())
        connection = db()
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute('DELETE FROM login_limits WHERE since<=?', (epoch - 900,))
            limit = connection.execute('SELECT attempts FROM login_limits WHERE identity=?', (identity,)).fetchone()
            if limit and limit['attempts'] >= 8:
                abort(429, 'Too many login attempts. Try again in 15 minutes.')
            connection.execute("""
                INSERT INTO login_limits VALUES(?,1,?) ON CONFLICT(identity) DO UPDATE SET attempts=attempts+1
            """, (identity, epoch))
        user = connection.execute('SELECT * FROM admins WHERE username=?', (username,)).fetchone()
        valid = len(password) <= 128 and check_password_hash(user['password'] if user else DUMMY_PASSWORD, password)
        if user and valid:
            session.clear()
            session.update(admin_id=user['id'], version=user['version'], expires=epoch + 7200)
            return redirect(url_for('admin.dashboard' if user['role'] == 'admin' else 'admin.kitchen'))
        return render_template('login.html', error='Invalid username or password.'), 401
    return render_template('login.html')


@admin.post('/admin/logout')
@authorized('admin', 'kitchen')
def logout():
    session.clear()
    return redirect(url_for('admin.login'))


def popularity():
    return db().execute("""
        SELECT m.name, SUM(i.quantity) AS portions FROM order_items i
        JOIN menu m ON m.id=i.item_id JOIN orders o ON o.id=i.order_id
        WHERE o.status='Collected' GROUP BY i.item_id ORDER BY portions DESC LIMIT 10
    """).fetchall()


def schedule():
    return db().execute("""
        SELECT p.starts, p.closed, p.capacity AS custom_capacity, COUNT(o.id) AS used
        FROM pickup_slots p
        LEFT JOIN orders o ON o.slot=p.starts AND o.status NOT IN ('Cancelled','Rejected')
        WHERE p.starts LIKE ? GROUP BY p.starts ORDER BY p.starts
    """, (f'{now().date()}%',)).fetchall()


def compute_analytics(connection, range_key='today', start_str=None, end_str=None):
    """Compute operations summary, prep duration stats, window volume, top items, and status breakdown."""
    today = now().date()
    key = range_key if range_key in ('today', '7d', '30d', 'custom') else 'today'
    if key == 'today':
        start_d = end_d = today
        range_label = f"Today ({today.strftime('%d %b %Y')})"
    elif key == '7d':
        start_d = today - timedelta(days=6)
        end_d = today
        range_label = f"Last 7 days ({start_d.strftime('%d %b')} – {end_d.strftime('%d %b %Y')})"
    elif key == '30d':
        start_d = today - timedelta(days=29)
        end_d = today
        range_label = f"Last 30 days ({start_d.strftime('%d %b')} – {end_d.strftime('%d %b %Y')})"
    else:
        raw_start = (start_str or '').strip()
        raw_end = (end_str or '').strip()
        if not raw_start and not raw_end:
            start_d = end_d = today
        else:
            if not (DATE_RE.fullmatch(raw_start) and DATE_RE.fullmatch(raw_end)):
                abort(400, 'Enter valid custom start and end dates.')
            try:
                start_d = date.fromisoformat(raw_start)
                end_d = date.fromisoformat(raw_end)
            except ValueError:
                abort(400, 'Enter valid custom start and end dates.')
            if start_d > end_d:
                abort(400, 'Start date must be on or before end date.')
        range_label = f"{start_d.strftime('%d %b %Y')} – {end_d.strftime('%d %b %Y')}"

    start_iso = start_d.isoformat()
    end_iso = end_d.isoformat()

    summary_row = connection.execute("""
        SELECT
            COUNT(*) AS total_orders,
            COALESCE(SUM(CASE WHEN status='Collected' THEN 1 ELSE 0 END), 0) AS collected_orders,
            COALESCE(SUM(CASE WHEN status='Collected' THEN total ELSE 0 END), 0) AS collected_value,
            COALESCE(SUM(CASE WHEN status IN ('Placed','Accepted','Preparing','Ready') THEN 1 ELSE 0 END), 0) AS active_orders,
            COALESCE(SUM(CASE WHEN status IN ('Cancelled','Rejected') THEN 1 ELSE 0 END), 0) AS cancelled_orders
        FROM orders
        WHERE substr(created, 1, 10) BETWEEN ? AND ?
    """, (start_iso, end_iso)).fetchone()

    prep_rows = connection.execute("""
        SELECT
            MIN(CASE WHEN h.status='Placed' THEN h.created END) AS placed_at,
            MIN(CASE WHEN h.status='Ready' THEN h.created END) AS ready_at
        FROM status_history h
        JOIN orders o ON o.id = h.order_id
        WHERE substr(o.created, 1, 10) BETWEEN ? AND ?
          AND h.status IN ('Placed', 'Ready')
        GROUP BY h.order_id
        HAVING placed_at IS NOT NULL AND ready_at IS NOT NULL
    """, (start_iso, end_iso)).fetchall()

    prep_durations = [
        max(0.0, (_parse_ist(row['ready_at']) - _parse_ist(row['placed_at'])).total_seconds() / 60.0)
        for row in prep_rows
    ]
    prep_samples = len(prep_durations)
    if prep_samples:
        avg_prep_minutes = round(sum(prep_durations) / prep_samples, 1)
        median_prep_minutes = round(statistics.median(prep_durations), 1)
    else:
        avg_prep_minutes = None
        median_prep_minutes = None

    collected_value = summary_row['collected_value'] or 0
    summary = {
        'total_orders': summary_row['total_orders'] or 0,
        'collected_orders': summary_row['collected_orders'] or 0,
        'collected_value': collected_value,
        'collected_value_label': _money(collected_value),
        'active_orders': summary_row['active_orders'] or 0,
        'cancelled_orders': summary_row['cancelled_orders'] or 0,
        'avg_prep_minutes': avg_prep_minutes,
        'median_prep_minutes': median_prep_minutes,
        'prep_samples': prep_samples,
    }

    by_window = [
        {
            'window': row['window'],
            'label': _slot_hour_label(row['window']),
            'orders': row['orders'],
            'value': row['value'],
            'value_label': _money(row['value']),
        }
        for row in connection.execute("""
            SELECT substr(slot, 12, 5) AS window,
                   COUNT(*) AS orders,
                   COALESCE(SUM(CASE WHEN status='Collected' THEN total ELSE 0 END), 0) AS value
            FROM orders
            WHERE substr(created, 1, 10) BETWEEN ? AND ?
            GROUP BY window
            ORDER BY window ASC
        """, (start_iso, end_iso)).fetchall()
    ]

    top_items = [
        {
            'name': row['name'],
            'category': row['category'],
            'portions': row['portions'],
            'value': row['value'],
            'value_label': _money(row['value']),
        }
        for row in connection.execute("""
            SELECT i.name,
                   COALESCE(c.name, 'Menu') AS category,
                   SUM(i.quantity) AS portions,
                   SUM(i.price * i.quantity) AS value
            FROM order_items i
            JOIN orders o ON o.id = i.order_id
            LEFT JOIN menu m ON m.id = i.item_id
            LEFT JOIN categories c ON c.id = m.category_id
            WHERE substr(o.created, 1, 10) BETWEEN ? AND ?
              AND o.status NOT IN ('Cancelled', 'Rejected')
            GROUP BY i.item_id, i.name
            ORDER BY portions DESC, value DESC
            LIMIT 10
        """, (start_iso, end_iso)).fetchall()
    ]

    status_counts = {status: 0 for status in (*STAGES, 'Cancelled', 'Rejected')}
    for row in connection.execute("""
        SELECT status, COUNT(*) AS count
        FROM orders
        WHERE substr(created, 1, 10) BETWEEN ? AND ?
        GROUP BY status
    """, (start_iso, end_iso)).fetchall():
        status_counts[row['status']] = row['count']

    by_status = [
        {'status': status, 'label': LABELS.get(status, status), 'count': count}
        for status, count in status_counts.items()
    ]

    return {
        'range': key,
        'start_date': start_iso,
        'end_date': end_iso,
        'range_label': range_label,
        'summary': summary,
        'by_window': by_window,
        'top_items': top_items,
        'by_status': by_status,
    }


@admin.get('/admin')
@authorized('admin', 'kitchen')
def dashboard():
    if g.admin['role'] == 'kitchen':
        return redirect(url_for('admin.kitchen'))
    connection = db()
    today = f'{now().date()}%'
    metrics = connection.execute("""
        SELECT status,COUNT(*) AS count,SUM(total) AS value FROM orders
        WHERE created LIKE ? GROUP BY status
    """, (today,)).fetchall()
    recent = connection.execute('SELECT * FROM orders ORDER BY id DESC LIMIT 8').fetchall()
    low = connection.execute('SELECT * FROM menu WHERE archived=0 AND stock<=low_stock ORDER BY stock').fetchall()
    analytics = compute_analytics(
        connection,
        request.args.get('range', 'today'),
        request.args.get('start'),
        request.args.get('end'),
    )
    return render_template(
        'dashboard.html',
        metrics={row['status']: row for row in metrics},
        recent=recent,
        low=low,
        popular=popularity(),
        slots=schedule(),
        config=settings(),
        analytics=analytics,
    )


@admin.get('/api/admin/analytics')
@authorized('admin')
def api_analytics():
    analytics = compute_analytics(
        db(),
        request.args.get('range', 'today'),
        request.args.get('start'),
        request.args.get('end'),
    )
    return jsonify(analytics)


def _build_kitchen_data(connection):
    """Query and group kitchen orders by pickup window for the board view and API."""
    clock = now()
    today_date = str(clock.date())
    tomorrow_date = str(clock.date() + timedelta(days=1))
    selected_date = _parse_date_str(request.args.get('date'), today_date)
    raw_status = (request.args.get('status') or 'active').strip()
    selected_status = raw_status if raw_status in KITCHEN_STATUS_FILTERS else 'active'
    token_query = (request.args.get('token') or '').strip()[:40]

    conditions = []
    params = []
    if selected_status == 'active':
        conditions.append("o.status IN ('Placed', 'Accepted', 'Preparing', 'Ready')")
        if selected_date != today_date:
            conditions.append('o.slot LIKE ?')
            params.append(f'{selected_date}%')
    elif selected_status == 'all':
        conditions.append('o.slot LIKE ?')
        params.append(f'{selected_date}%')
    else:
        conditions.append('o.slot LIKE ?')
        params.append(f'{selected_date}%')
        conditions.append('o.status = ?')
        params.append(selected_status)

    if token_query:
        conditions.append('instr(lower(o.token), lower(?)) > 0')
        params.append(token_query)

    where_sql = ' AND '.join(conditions)
    rows = connection.execute(f"""
        SELECT o.*, COALESCE(GROUP_CONCAT(i.quantity || ' × ' || i.name, ' · '), '') AS summary
        FROM orders o
        LEFT JOIN order_items i ON i.order_id = o.id
        WHERE {where_sql}
        GROUP BY o.id
        ORDER BY o.slot ASC, o.id ASC
    """, params).fetchall()

    grouped = {}
    for row in rows:
        slot_dt = _parse_ist(row['slot'])
        created_dt = _parse_ist(row['created'])
        due_soon = (
            row['status'] in ('Placed', 'Accepted', 'Preparing')
            and 0 <= (slot_dt - clock).total_seconds() <= 1200
        )
        overdue = (
            clock > slot_dt
            and row['status'] not in ('Ready', 'Collected', 'Cancelled', 'Rejected')
        )
        waiting = max(0, int((clock - created_dt).total_seconds() // 60))
        next_status, next_label = NEXT_STEP.get(row['status'], (None, None))
        slot_label = slot_dt.strftime('%d %b · %I:%M %p').lstrip('0')
        created_label = created_dt.strftime('%d %b · %I:%M %p').lstrip('0')

        order_dict = {
            'id': row['id'],
            'token': row['token'],
            'guest': row['guest'],
            'usn': row['usn'],
            'summary': row['summary'],
            'notes': row['notes'],
            'slot': row['slot'],
            'slot_label': slot_label,
            'created_label': created_label,
            'waiting': waiting,
            'due_soon': due_soon,
            'overdue': overdue,
            'total': row['total'],
            'total_label': _money(row['total']),
            'status': row['status'],
            'demo': bool(row['demo']),
            'next_status': next_status,
            'next_label': next_label,
            'transitions': list(TRANSITIONS.get(row['status'], ())),
        }

        slot_key = row['slot']
        if slot_key not in grouped:
            grouped[slot_key] = {
                'slot': slot_key,
                'slot_label': slot_label,
                'is_due_soon': False,
                'is_overdue': False,
                'orders': [],
            }
        window = grouped[slot_key]
        window['orders'].append(order_dict)
        if due_soon:
            window['is_due_soon'] = True
        if overdue:
            window['is_overdue'] = True

    counts = {'Placed': 0, 'Preparing': 0, 'Ready': 0, 'Collected': 0, 'active': 0}
    for row in connection.execute(
        'SELECT status, COUNT(*) AS cnt FROM orders WHERE slot LIKE ? GROUP BY status',
        (f'{selected_date}%',),
    ).fetchall():
        if row['status'] in counts:
            counts[row['status']] = row['cnt']
        if row['status'] in ('Placed', 'Accepted', 'Preparing', 'Ready'):
            counts['active'] += row['cnt']

    refreshed_at = clock.strftime('%I:%M:%S %p IST').lstrip('0')
    return {
        'windows': list(grouped.values()),
        'counts': counts,
        'selected_date': selected_date,
        'selected_status': selected_status,
        'token_query': token_query,
        'refreshed_at': refreshed_at,
        'today_date': today_date,
        'tomorrow_date': tomorrow_date,
    }


@admin.get('/admin/kitchen')
@authorized('admin', 'kitchen')
def kitchen():
    data = _build_kitchen_data(db())
    return render_template('kitchen.html', **data)


@admin.get('/api/admin/kitchen')
@authorized('admin', 'kitchen')
def api_kitchen():
    data = _build_kitchen_data(db())
    return jsonify(
        windows=data['windows'],
        counts=data['counts'],
        refreshed_at=data['refreshed_at'],
        selected_date=data['selected_date'],
        selected_status=data['selected_status'],
    )


@admin.post('/admin/orders/<int:order_id>/status')
@authorized('admin', 'kitchen')
def change_status(order_id):
    payload = request.get_json(silent=True) if request.is_json else None
    target = request.form.get('status') or (payload.get('status') if isinstance(payload, dict) else None)
    connection = db()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        order = connection.execute('SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()
        if not order:
            abort(404)
        if target not in TRANSITIONS.get(order['status'], ()):
            abort(400, 'That transition is no longer available. Reload the kitchen board.')
        created = timestamp()
        if target in ('Cancelled', 'Rejected') and not order['demo']:
            items = connection.execute('SELECT item_id,quantity FROM order_items WHERE order_id=?', (order_id,))
            for item in items:
                connection.execute('UPDATE menu SET stock=stock+? WHERE id=?', (item['quantity'], item['item_id']))
                connection.execute("""
                    INSERT INTO inventory(item_id,order_id,delta,reason,created) VALUES(?,?,?,'Restored',?)
                """, (item['item_id'], order_id, item['quantity'], created))
        connection.execute('UPDATE orders SET status=? WHERE id=?', (target, order_id))
        connection.execute('INSERT INTO status_history(order_id,status,created) VALUES(?,?,?)',
                           (order_id, target, created))
        audit_log(
            connection,
            'staff',
            g.admin['id'],
            g.admin['username'],
            f'order_status_{target.lower()}',
            'order',
            str(order_id),
            f'from={order["status"]} to={target}',
        )
    if request.headers.get('X-Requested-With') == 'fetch' or request.is_json:
        return jsonify(ok=True, status=target, order_id=order_id)
    return redirect(
        url_for(
            'admin.kitchen',
            date=request.form.get('date') or None,
            status=request.form.get('filter_status') or None,
            token=request.form.get('token_filter') or request.form.get('token') or None,
        ),
        code=303,
    )


@admin.get('/admin/menu')
@authorized('admin')
def menu_admin():
    items = db().execute("""
        SELECT m.*, c.name AS category FROM menu m JOIN categories c ON c.id=m.category_id
        ORDER BY m.archived,c.id,m.name
    """).fetchall()
    return render_template('manage.html', items=items)


def bounded_int(name, minimum, maximum):
    try:
        value = int(request.form.get(name, ''))
    except ValueError:
        abort(400, f'Enter a valid {name.replace("_", " ")}.')
    if not minimum <= value <= maximum:
        abort(400, f'{name.replace("_", " ").capitalize()} must be between {minimum} and {maximum}.')
    return value


def uploaded_image():
    upload = request.files.get('image')
    if not upload or not upload.filename:
        return None
    try:
        with warnings.catch_warnings(), Image.open(upload.stream) as image:
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            if image.format not in ('JPEG', 'PNG', 'WEBP') or image.width * image.height > 16_000_000:
                abort(400, 'Upload a JPEG, PNG or WebP image under 16 megapixels.')
            image = ImageOps.exif_transpose(image).convert('RGB')
            image.thumbnail((1000, 750))
            directory = Path(instance()) / 'uploads'
            directory.mkdir(exist_ok=True)
            filename = f'{secrets.token_hex(16)}.webp'
            image.save(directory / filename, 'WEBP', quality=84)
            return f'upload:{filename}'
    except (OSError, ValueError, Image.DecompressionBombWarning, Image.DecompressionBombError):
        abort(400, 'Upload a valid JPEG, PNG or WebP image.')


@admin.get('/food-image/<filename>')
def image_file(filename):
    if not re.fullmatch(r'[a-f0-9]{32}\.webp', filename):
        abort(404)
    return send_from_directory(Path(instance()) / 'uploads', filename, max_age=86400)


def item_image(filename):
    if filename.startswith('upload:'):
        return url_for('admin.image_file', filename=filename[7:])
    return url_for('static', filename='images/' + filename)


admin.add_app_template_global(item_image)


@admin.route('/admin/menu/new', defaults={'item_id': None}, methods=['GET', 'POST'])
@admin.route('/admin/menu/<int:item_id>', methods=['GET', 'POST'])
@authorized('admin')
def edit_menu(item_id):
    connection = db()
    categories = connection.execute('SELECT * FROM categories ORDER BY id').fetchall()
    item = connection.execute('SELECT * FROM menu WHERE id=?', (item_id,)).fetchone() if item_id else None
    if item_id and item is None:
        abort(404)
    if request.method == 'GET':
        return render_template('edit_menu.html', item=item, categories=categories)
    name = request.form.get('name', '').strip()
    description = request.form.get('description', '').strip()
    dietary = request.form.get('dietary')
    category = bounded_int('category', 1, 1000)
    rupees = request.form.get('price', '')
    if not (1 <= len(name) <= 80 and 1 <= len(description) <= 240 and dietary in ('Vegetarian','Vegan','Non-vegetarian')
            and category in {row['id'] for row in categories} and re.fullmatch(r'[0-9]{1,4}(\.[0-9]{1,2})?', rupees)):
        abort(400, 'Check the item name, description, category, dietary label and price.')
    whole, _, fraction = rupees.partition('.')
    price = int(whole) * 100 + int(fraction.ljust(2, '0'))
    if price < 1:
        abort(400, 'Price must be greater than zero.')
    low = bounded_int('low_stock', 0, 10000)
    prep = bounded_int('prep', 1, 120)
    delta = bounded_int('stock', -10000 if item else 0, 10000)

    raw_portion = request.form.get('portion')
    if raw_portion is None:
        portion = (item['portion'] if item and 'portion' in item.keys() else '1 serving') or '1 serving'
    else:
        portion = raw_portion.strip() or '1 serving'
    if not 1 <= len(portion) <= 40:
        abort(400, 'Portion size must be between 1 and 40 characters.')

    raw_start = request.form.get('serving_start')
    raw_end = request.form.get('serving_end')
    serving_start = raw_start.strip() if raw_start is not None and raw_start.strip() else (
        item['serving_start'] if item and 'serving_start' in item.keys() else '00:00'
    )
    serving_end = raw_end.strip() if raw_end is not None and raw_end.strip() else (
        item['serving_end'] if item and 'serving_end' in item.keys() else '23:59'
    )
    if not (TIME_RE.fullmatch(serving_start) and TIME_RE.fullmatch(serving_end) and serving_start < serving_end):
        abort(400, 'Enter valid same-day serving start and end times.')

    image = uploaded_image()
    previous_image = None
    try:
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            current = connection.execute('SELECT * FROM menu WHERE id=?', (item_id,)).fetchone() if item else None
            stock = delta + (current['stock'] if current else 0)
            if not 0 <= stock <= 10000:
                abort(400, 'The stock adjustment would put available portions outside 0–10,000.')
            previous_image = current['image'] if current else None
            values = (
                category, name, description, price, stock, low, prep, dietary,
                image or previous_image or 'fallback.svg',
                int('available' in request.form),
                int('archived' in request.form),
                int('special' in request.form),
                portion, serving_start, serving_end,
            )
            if current:
                connection.execute("""
                    UPDATE menu SET category_id=?,name=?,description=?,price=?,stock=?,low_stock=?,prep=?,
                    dietary=?,image=?,available=?,archived=?,special=?,portion=?,serving_start=?,serving_end=? WHERE id=?
                """, (*values, item_id))
            else:
                item_id = connection.execute("""
                    INSERT INTO menu(category_id,name,description,price,stock,low_stock,prep,dietary,image,
                    available,archived,special,portion,serving_start,serving_end)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, values).lastrowid
            if delta:
                connection.execute("INSERT INTO inventory(item_id,delta,reason,created) VALUES(?,?,'Manual',?)",
                                   (item_id, delta, timestamp()))
            audit_log(
                connection,
                'staff',
                g.admin['id'],
                g.admin['username'],
                'menu_updated' if current else 'menu_created',
                'menu',
                str(item_id),
                f'name={name} stock={stock}',
            )
    except Exception as error:
        if image:
            (Path(instance()) / 'uploads' / image[7:]).unlink(missing_ok=True)
        if isinstance(error, sqlite3.IntegrityError):
            abort(400, 'A menu item already uses that name.')
        raise
    if image and previous_image and previous_image.startswith('upload:'):
        (Path(instance()) / 'uploads' / previous_image[7:]).unlink(missing_ok=True)
    flash('Menu item saved.')
    return redirect(url_for('admin.menu_admin'), code=303)


@admin.post('/admin/menu/<int:item_id>/toggle')
@authorized('admin')
def toggle_menu(item_id):
    connection = db()
    has_available = 'available' in request.form
    has_archived = 'archived' in request.form
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        item = connection.execute('SELECT * FROM menu WHERE id=?', (item_id,)).fetchone()
        if not item:
            abort(404)
        changes = []
        if has_archived:
            raw_arch = request.form.get('archived', '')
            if raw_arch not in ('0', '1'):
                abort(400, 'Invalid archive state.')
            new_archived = int(raw_arch)
            connection.execute('UPDATE menu SET archived=? WHERE id=?', (new_archived, item_id))
            changes.append(f'archived={new_archived}')
        if has_available or not has_archived:
            if has_available:
                raw_avail = request.form.get('available', '')
                if raw_avail not in ('0', '1'):
                    abort(400, 'Invalid availability state.')
                new_available = int(raw_avail)
            else:
                new_available = 0 if item['available'] else 1
            connection.execute('UPDATE menu SET available=? WHERE id=?', (new_available, item_id))
            changes.append(f'available={new_available}')
        audit_log(
            connection,
            'staff',
            g.admin['id'],
            g.admin['username'],
            'menu_toggled',
            'menu',
            str(item_id),
            ' '.join(changes),
        )
    flash(f"{item['name']} updated.")
    return redirect(url_for('admin.menu_admin'), code=303)


def _build_capacity_slots(connection, config, selected_date, clock):
    """Generate all configured pickup windows for selected_date joined with overrides and active counts."""
    start = datetime.fromisoformat(f"{selected_date}T{config['opens']}").replace(tzinfo=IST)
    close = datetime.fromisoformat(f"{selected_date}T{config['closes']}").replace(tzinfo=IST)
    interval = timedelta(minutes=config['duration'])
    slot_rows = {
        row['starts']: row
        for row in connection.execute("""
            SELECT p.starts, p.closed, p.capacity AS custom_capacity, COUNT(o.id) AS used
            FROM pickup_slots p
            LEFT JOIN orders o ON o.slot = p.starts AND o.status NOT IN ('Cancelled', 'Rejected')
            WHERE p.starts LIKE ?
            GROUP BY p.starts
        """, (f'{selected_date}%',)).fetchall()
    }
    slots = []
    cursor = start
    while cursor < close:
        starts = cursor.isoformat(timespec='minutes')
        record = slot_rows.get(starts)
        used = record['used'] if record else 0
        closed = bool(record['closed']) if record else False
        custom_capacity = record['custom_capacity'] if record else None
        effective_capacity = custom_capacity if custom_capacity is not None else config['capacity']
        is_past = cursor < clock
        is_full = (not closed) and used >= effective_capacity
        if is_past:
            slot_status = 'Past'
        elif closed:
            slot_status = 'Closed'
        elif used >= effective_capacity:
            slot_status = 'Full'
        elif effective_capacity > 0 and (used / effective_capacity) >= 0.75:
            slot_status = 'Filling up'
        else:
            slot_status = 'Open'
        slots.append({
            'starts': starts,
            'time_label': cursor.strftime('%I:%M %p').lstrip('0'),
            'used': used,
            'capacity': effective_capacity,
            'custom_capacity': custom_capacity,
            'available_places': 0 if closed else max(0, effective_capacity - used),
            'closed': closed,
            'is_past': is_past,
            'is_full': is_full,
            'status': slot_status,
        })
        cursor += interval
    return slots


@admin.route('/admin/capacity', methods=['GET', 'POST'])
@authorized('admin')
def capacity():
    clock = now()
    today_date = str(clock.date())
    tomorrow_date = str(clock.date() + timedelta(days=1))
    connection = db()
    config = settings()

    if request.method == 'POST':
        action = request.form.get('action', '')
        if action == 'slot':
            starts = request.form.get('starts', '').strip()
            if not SLOT_RE.fullmatch(starts) or starts[:10] not in (today_date, tomorrow_date):
                abort(400, 'Choose a valid pickup slot for today or tomorrow.')
            try:
                datetime.fromisoformat(starts)
            except ValueError:
                abort(400, 'Choose a valid pickup slot for today or tomorrow.')
            closed_raw = request.form.get('closed', '0')
            if closed_raw not in ('0', '1'):
                abort(400, 'Invalid slot status.')
            closed_val = int(closed_raw)
            cap_raw = request.form.get('capacity', '').strip()
            if cap_raw == '':
                cap_override = None
            else:
                try:
                    cap_override = int(cap_raw)
                except ValueError:
                    abort(400, 'Enter a valid slot capacity.')
                if not 0 <= cap_override <= 200:
                    abort(400, 'Slot capacity must be between 0 and 200.')
            with connection:
                connection.execute('BEGIN IMMEDIATE')
                connection.execute("""
                    INSERT INTO pickup_slots(starts, closed, capacity) VALUES(?, ?, ?)
                    ON CONFLICT(starts) DO UPDATE SET closed=excluded.closed, capacity=excluded.capacity
                """, (starts, closed_val, cap_override))
                audit_log(
                    connection,
                    'staff',
                    g.admin['id'],
                    g.admin['username'],
                    'slot_capacity_updated',
                    'pickup_slot',
                    starts,
                    f'closed={closed_val} capacity={cap_override}',
                )
            flash('Pickup slot capacity updated.')
            return redirect(url_for('admin.capacity', date=starts[:10]), code=303)

        if action == 'default':
            new_capacity = (
                bounded_int('capacity', 1, 100)
                if 'capacity' in request.form
                else config['capacity']
            )
            if 'paused' in request.form:
                raw_paused = request.form.get('paused', '').strip().lower()
                paused_val = 0 if raw_paused in ('0', 'false', 'off', '') else 1
            else:
                paused_val = 0
            target_date = request.form.get('date', '').strip()
            if target_date not in (today_date, tomorrow_date):
                target_date = today_date
            with connection:
                connection.execute('BEGIN IMMEDIATE')
                connection.execute('UPDATE settings SET capacity=?, paused=? WHERE id=1', (new_capacity, paused_val))
                audit_log(
                    connection,
                    'staff',
                    g.admin['id'],
                    g.admin['username'],
                    'capacity_default_updated',
                    'settings',
                    '1',
                    f'capacity={new_capacity} paused={paused_val}',
                )
            flash('Default pickup capacity saved.')
            return redirect(url_for('admin.capacity', date=target_date), code=303)

        abort(400, 'Invalid capacity action.')

    raw_date = (request.args.get('date') or '').strip()
    selected_date = raw_date if raw_date in (today_date, tomorrow_date) else today_date
    slots = _build_capacity_slots(connection, config, selected_date, clock)
    return render_template(
        'capacity.html',
        slots=slots,
        config=config,
        selected_date=selected_date,
        today_date=today_date,
        tomorrow_date=tomorrow_date,
    )


@admin.route('/admin/settings', methods=['GET', 'POST'])
@authorized('admin')
def configure():
    config = settings()
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        opens, closes = (request.form.get(key, '') for key in ('opens', 'closes'))
        if not (1 <= len(name) <= 80 and all(TIME_RE.fullmatch(x) for x in (opens, closes)) and opens < closes):
            abort(400, 'Enter a canteen name and same-day opening and closing times.')
        values = (name, opens, closes, bounded_int('duration', 5, 120), bounded_int('capacity', 1, 100),
                  bounded_int('prep', 1, 120), int('paused' in request.form))
        connection = db()
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            connection.execute(
                'UPDATE settings SET name=?,opens=?,closes=?,duration=?,capacity=?,prep=?,paused=? WHERE id=1',
                values,
            )
            audit_log(
                connection,
                'staff',
                g.admin['id'],
                g.admin['username'],
                'settings_updated',
                'settings',
                '1',
                f'opens={opens} closes={closes} capacity={values[4]} paused={values[6]}',
            )
        flash('Canteen settings saved.')
        return redirect(url_for('admin.configure'), code=303)
    return render_template('settings.html', config=config, slots=schedule(), date=now().date())


@admin.post('/admin/slots')
@authorized('admin')
def close_slot():
    day = request.form.get('date', '')
    at = request.form.get('time', '')
    state = request.form.get('closed')
    if day != str(now().date()) or not TIME_RE.fullmatch(at) or state not in ('0', '1'):
        abort(400, 'Choose a slot on today’s schedule.')
    start_iso = datetime.fromisoformat(f'{day}T{at}').replace(tzinfo=IST).isoformat(timespec='minutes')
    connection = db()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        connection.execute("""
            INSERT INTO pickup_slots(starts, closed) VALUES(?, ?)
            ON CONFLICT(starts) DO UPDATE SET closed=excluded.closed
        """, (start_iso, int(state)))
        audit_log(
            connection,
            'staff',
            g.admin['id'],
            g.admin['username'],
            'slot_updated',
            'pickup_slot',
            start_iso,
            f'closed={int(state)}',
        )
    flash('Slot availability updated.')
    return redirect(url_for('admin.configure'), code=303)


@admin.post('/admin/password')
@authorized('admin')
def password_change():
    old, new = (request.form.get(key, '') for key in ('old', 'new'))
    if len(old) > 128 or not 12 <= len(new) <= 128 or not check_password_hash(g.admin['password'], old):
        abort(400, 'Enter the current password and a new password of 12–128 characters.')
    connection = db()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        result = connection.execute('UPDATE admins SET password=?,version=version+1 WHERE id=? AND version=?',
                                    (generate_password_hash(new), g.admin['id'], g.admin['version']))
        if not result.rowcount:
            abort(403)
        audit_log(
            connection,
            'staff',
            g.admin['id'],
            g.admin['username'],
            'password_changed',
            'admin',
            str(g.admin['id']),
            '',
        )
    session.clear()
    flash('Password changed. Sign in again.')
    return redirect(url_for('admin.login'), code=303)


@admin.get('/admin/reports.csv')
@admin.get('/admin/reports')
@authorized('admin')
def reports():
    connection = db()
    daily = connection.execute("""
        SELECT substr(created,1,10) AS day,demo,COUNT(*) AS orders,
        SUM(CASE WHEN status='Collected' THEN total ELSE 0 END) AS value
        FROM orders GROUP BY day,demo ORDER BY day DESC LIMIT 60
    """).fetchall()
    if request.path.endswith('.csv'):
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(('Day (IST)', 'Seeded demo', 'Orders', 'Collected value (INR)'))
        writer.writerows((row['day'], bool(row['demo']), row['orders'], f"{row['value'] // 100}.{row['value'] % 100:02d}")
                         for row in daily)
        return Response(output.getvalue(), mimetype='text/csv',
                        headers={'Content-Disposition': 'attachment; filename=mit-bite-daily.csv'})
    hours = connection.execute("""
        SELECT substr(created,12,2) AS hour,COUNT(*) AS count FROM orders GROUP BY hour ORDER BY count DESC,hour LIMIT 8
    """).fetchall()
    statuses = connection.execute('SELECT status,COUNT(*) AS count FROM orders GROUP BY status ORDER BY count DESC').fetchall()
    analytics = compute_analytics(
        connection,
        request.args.get('range', '30d'),
        request.args.get('start'),
        request.args.get('end'),
    )
    return render_template(
        'reports.html',
        daily=daily,
        popular=popularity(),
        hours=hours,
        statuses=statuses,
        slots=schedule(),
        config=settings(),
        analytics=analytics,
    )
