import logging
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import click
from flask import Flask, abort, g, jsonify, render_template, request, session
from werkzeug.security import generate_password_hash

ROOT = Path(__file__).resolve().parent.parent
IST = ZoneInfo('Asia/Kolkata')
STAGES = ('Placed', 'Accepted', 'Preparing', 'Ready', 'Collected')
TERMINAL = ('Cancelled', 'Rejected')
TRANSITIONS = {
    'Placed': ('Preparing', 'Accepted', 'Rejected', 'Cancelled'),
    'Accepted': ('Preparing', 'Cancelled'),
    'Preparing': ('Ready',),
    'Ready': ('Collected',),
}
LABELS = {
    'Placed': 'Order Placed',
    'Accepted': 'Accepted',
    'Preparing': 'Preparing',
    'Ready': 'Ready for Pickup',
    'Collected': 'Collected',
    'Cancelled': 'Cancelled',
    'Rejected': 'Rejected',
}
PAYMENT_LABELS = {
    'awaiting_payment': 'Awaiting payment',
    'pending_provider': 'Awaiting online checkout',
    'pending_verification': 'Payment reported — awaiting verification',
    'reported_paid': 'Payment reported — awaiting verification',
    'claimed_paid': 'Payment reported — awaiting verification',
    'paid': 'Paid',
    'failed': 'Payment failed',
    'refund_pending': 'Refund pending',
    'refund_recorded': 'Refund recorded',
    'refunded': 'Refunded',
    'voided': 'Voided',
    'cash': 'Cash at Pickup',
    'upi': 'UPI',
    'upi_qr': 'UPI QR',
    'online': 'Pay Online',
    'card': 'Card',
    'razorpay': 'Razorpay',
    'cashfree': 'Cashfree',
}
FULFILMENT_LABELS = {
    'schedule': 'Scheduled Pickup',
    'scheduled': 'Scheduled Pickup',
    'now': 'Order Now (ASAP)',
    'asap': 'Order Now (ASAP)',
    'instant': 'Instant Pickup',
    'dine_in': 'Dine In',
    'takeaway': 'Takeaway',
}
DEFAULT_DEPARTMENTS = (
    'CSE',
    'CSE\u2013AI',
    'CSBS',
    'Computer Engineering',
    'Mechanical Engineering',
    'Electrical Engineering',
    'Electronics and Communication Engineering',
)
_AUDIT_LOGGER = logging.getLogger('mit_bite.audit')


def is_valid_full_name(value):
    """Validate a full name (2–80 chars, letters/spaces/.'-, no digits)."""
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not 2 <= len(value) <= 80 or any(ch.isdigit() for ch in value):
        return False
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z .'\-]{1,79}", value))


def is_valid_usn(value):
    """Validate an alphanumeric USN of 4–20 characters."""
    if not isinstance(value, str):
        return False
    return bool(re.fullmatch(r'[A-Za-z0-9]{4,20}', value.strip()))


def is_valid_gmail(value):
    """Validate a @gmail.com email address."""
    if not isinstance(value, str):
        return False
    return bool(re.fullmatch(r'[A-Za-z0-9._%+\-]{1,64}@gmail\.com', value.strip().lower()))


def now():
    return datetime.now(IST)


def timestamp():
    return now().isoformat(timespec='seconds')


def db():
    if 'db' not in g:
        g.db = sqlite3.connect(Path(instance()) / 'canteen.sqlite3', timeout=10)
        g.db.row_factory = sqlite3.Row
        g.db.execute('PRAGMA foreign_keys = ON')
        g.db.execute('PRAGMA busy_timeout = 10000')
        g.db.execute('PRAGMA synchronous = NORMAL')
        g.db.execute('PRAGMA temp_store = MEMORY')
        g.db.execute('PRAGMA cache_size = -8000')
    return g.db


def _add_missing_columns(connection, table_name, column_defs):
    """Add any missing columns to an existing SQLite table."""
    existing = {row[1] for row in connection.execute(f'PRAGMA table_info({table_name})').fetchall()}
    for col_name, col_ddl in column_defs:
        if col_name not in existing:
            connection.execute(f'ALTER TABLE {table_name} ADD COLUMN {col_name} {col_ddl}')


def apply_migrations(connection):
    """Apply additive schema migrations for existing SQLite databases."""
    tables = {
        row[0]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if 'menu' in tables:
        _add_missing_columns(connection, 'menu', (
            ('low_stock', 'INTEGER NOT NULL DEFAULT 5 CHECK(low_stock >= 0)'),
            ('prep', 'INTEGER NOT NULL DEFAULT 10'),
            ('dietary', "TEXT NOT NULL DEFAULT 'Vegetarian'"),
            ('image', "TEXT NOT NULL DEFAULT 'fallback.svg'"),
            ('available', 'INTEGER NOT NULL DEFAULT 1'),
            ('archived', 'INTEGER NOT NULL DEFAULT 0'),
            ('special', 'INTEGER NOT NULL DEFAULT 0'),
            ('portion', "TEXT NOT NULL DEFAULT '1 serving'"),
            ('serving_start', "TEXT NOT NULL DEFAULT '08:00'"),
            ('serving_end', "TEXT NOT NULL DEFAULT '17:00'"),
        ))
    if 'pickup_slots' in tables:
        _add_missing_columns(connection, 'pickup_slots', (
            ('capacity', 'INTEGER CHECK(capacity IS NULL OR capacity >= 0)'),
        ))
    if 'customers' in tables:
        _add_missing_columns(connection, 'customers', (
            ('role', "TEXT NOT NULL DEFAULT 'student' CHECK(role IN ('student','faculty'))"),
            ('full_name', "TEXT NOT NULL DEFAULT ''"),
            ('usn', "TEXT NOT NULL DEFAULT ''"),
            ('department', "TEXT NOT NULL DEFAULT ''"),
            ('email', "TEXT NOT NULL DEFAULT ''"),
            ('email_verified', 'INTEGER NOT NULL DEFAULT 0'),
            ('status', "TEXT NOT NULL DEFAULT 'approved' CHECK(status IN ('pending','approved','rejected','suspended'))"),
            ('session_version', 'INTEGER NOT NULL DEFAULT 1'),
            ('created_at', "TEXT NOT NULL DEFAULT ''"),
        ))
    if 'admins' in tables:
        _add_missing_columns(connection, 'admins', (
            ('role', "TEXT NOT NULL DEFAULT 'admin' CHECK(role IN ('admin','kitchen'))"),
            ('version', 'INTEGER NOT NULL DEFAULT 1'),
            ('full_name', "TEXT NOT NULL DEFAULT ''"),
            ('email', "TEXT NOT NULL DEFAULT ''"),
            ('email_verified', 'INTEGER NOT NULL DEFAULT 0'),
            ('status', "TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','suspended'))"),
            ('created_at', "TEXT NOT NULL DEFAULT ''"),
        ))
    if 'orders' in tables:
        _add_missing_columns(connection, 'orders', (
            ('fulfilment_mode', "TEXT NOT NULL DEFAULT 'schedule'"),
            ('payment_method', "TEXT NOT NULL DEFAULT 'cash'"),
            ('payment_status', "TEXT NOT NULL DEFAULT 'awaiting_payment'"),
            ('payment_note', "TEXT NOT NULL DEFAULT ''"),
            ('payment_provider_ref', "TEXT NOT NULL DEFAULT ''"),
            ('payment_verified_by', 'INTEGER'),
            ('payment_verified_name', "TEXT NOT NULL DEFAULT ''"),
            ('payment_verified_at', "TEXT NOT NULL DEFAULT ''"),
            ('assigned_staff_id', 'INTEGER'),
            ('assigned_staff_name', "TEXT NOT NULL DEFAULT ''"),
            ('assigned_at', "TEXT NOT NULL DEFAULT ''"),
            ('collected_by', 'INTEGER'),
            ('collected_at', "TEXT NOT NULL DEFAULT ''"),
            ('deleted_at', 'TEXT'),
            ('deleted_by', 'INTEGER'),
            ('deleted_by_name', "TEXT NOT NULL DEFAULT ''"),
            ('delete_reason', "TEXT NOT NULL DEFAULT ''"),
            ('payment_disposition', "TEXT NOT NULL DEFAULT ''"),
        ))
    connection.executescript((ROOT / 'app/schema.sql').read_text(encoding='utf-8'))
    with connection:
        for sort_order, department_name in enumerate(DEFAULT_DEPARTMENTS, start=1):
            connection.execute(
                'INSERT OR IGNORE INTO departments(name, active, sort_order) VALUES(?, 1, ?)',
                (department_name, sort_order),
            )


def audit_log(connection, actor_type, actor_id, actor_label, action, target_type, target_id, details=''):
    """Persist an audit trail entry and emit a safe structured log record."""
    created = timestamp()
    connection.execute(
        """
        INSERT INTO audit_logs(actor_type, actor_id, actor_label, action, target_type, target_id, details, created)
        VALUES(?,?,?,?,?,?,?,?)
        """,
        (actor_type, actor_id, str(actor_label), action, target_type, str(target_id), details, created),
    )
    _AUDIT_LOGGER.info(
        'actor_type=%s actor_id=%s actor_label=%s action=%s target_type=%s target_id=%s details=%s',
        actor_type, actor_id, actor_label, action, target_type, target_id, details,
    )


def _enforce_rate_limit(connection, bucket, identity, max_attempts, window_seconds):
    epoch = int(time.time())
    cutoff = epoch - window_seconds
    connection.execute('DELETE FROM rate_limits WHERE bucket=? AND since<=?', (bucket, cutoff))
    row = connection.execute(
        'SELECT attempts FROM rate_limits WHERE bucket=? AND identity=?',
        (bucket, identity),
    ).fetchone()
    attempts = row['attempts'] if isinstance(row, sqlite3.Row) else (row[0] if row else 0)
    if row and attempts >= max_attempts:
        abort(429, 'Too many attempts. Please wait a moment and try again.')
    connection.execute(
        """
        INSERT INTO rate_limits(bucket, identity, attempts, since) VALUES(?,?,1,?)
        ON CONFLICT(bucket, identity) DO UPDATE SET attempts=attempts+1
        """,
        (bucket, identity, epoch),
    )


def check_rate_limit(connection, bucket, identity, max_attempts, window_seconds):
    """Enforce a persistent SQLite-backed sliding-window rate limit."""
    if connection.in_transaction:
        _enforce_rate_limit(connection, bucket, identity, max_attempts, window_seconds)
    else:
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            _enforce_rate_limit(connection, bucket, identity, max_attempts, window_seconds)


def instance():
    from flask import current_app
    return current_app.instance_path


def settings():
    return db().execute('SELECT * FROM settings WHERE id=1').fetchone()


def active_departments():
    """Return active academic departments ordered for selection."""
    return db().execute('SELECT * FROM departments WHERE active=1 ORDER BY sort_order, name').fetchall()


def current_customer():
    """Return the active logged-in customer dict if valid and not suspended, else clear session keys."""
    customer_id = session.get('customer')
    if not customer_id:
        return None
    row = db().execute('SELECT * FROM customers WHERE id=?', (customer_id,)).fetchone()
    if not row or row['status'] == 'suspended' or row['session_version'] != session.get('customer_version', 1):
        for key in ('customer', 'username', 'customer_version', 'customer_role', 'customer_status'):
            session.pop(key, None)
        return None
    data = dict(row)
    data.setdefault('approval_status', data.get('status', 'pending'))
    data.setdefault('rejection_reason', '')
    return data


def csrf_token():
    if 'csrf' not in session:
        session['csrf'] = secrets.token_urlsafe(32)
    return session['csrf']


def create_app(config=None):
    app = Flask(__name__, root_path=str(ROOT),
                instance_path=str(Path(os.environ.get('MIT_BITE_INSTANCE', ROOT / 'instance')).resolve()))
    app.config.update(
        SECRET_KEY=os.environ.get('MIT_BITE_SECRET'),
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
        SESSION_COOKIE_SECURE=os.environ.get('MIT_BITE_SECURE_COOKIE') == '1',
        PERMANENT_SESSION_LIFETIME=timedelta(hours=2), SESSION_REFRESH_EACH_REQUEST=False,
        MAX_CONTENT_LENGTH=5 * 1024 * 1024, MAX_FORM_MEMORY_SIZE=128 * 1024,
        SEND_FILE_MAX_AGE_DEFAULT=3600,
    )
    app.config.update(config or {})
    if len(app.config.get('SECRET_KEY') or '') < 32:
        raise RuntimeError('Set MIT_BITE_SECRET to a random value of at least 32 characters.')
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    db_path = Path(app.instance_path) / 'canteen.sqlite3'
    if db_path.exists():
        migration_conn = sqlite3.connect(db_path, timeout=10)
        try:
            if migration_conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone():
                apply_migrations(migration_conn)
        finally:
            migration_conn.close()

    @app.teardown_appcontext
    def close_db(error):
        connection = g.pop('db', None)
        if connection is not None:
            connection.close()

    @app.before_request
    def protect_post():
        if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            if request.path == '/api/payments/webhook':
                return
            supplied = request.headers.get('X-CSRF-Token') or request.form.get('csrf', '')
            expected = session.get('csrf', '')
            if not expected or not secrets.compare_digest(supplied.encode(), expected.encode()):
                abort(400, 'Your session form expired. Reload the page and try again.')

    @app.after_request
    def security_headers(response):
        response.headers.update({
            'Content-Security-Policy': "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
            'X-Content-Type-Options': 'nosniff',
            'X-Frame-Options': 'DENY',
            'Referrer-Policy': 'no-referrer',
            'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
        })
        if request.path.startswith(('/admin', '/api/', '/order/', '/checkout', '/my-orders', '/account/')):
            response.headers['Cache-Control'] = 'no-store'
            response.headers['X-Robots-Tag'] = 'noindex, nofollow'
        elif request.path.startswith('/static/'):
            response.headers['Cache-Control'] = 'public, max-age=3600'
        return response

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    @app.errorhandler(429)
    @app.errorhandler(500)
    def error_page(error):
        if request.path.startswith('/api/'):
            return jsonify(error=error.description), error.code
        return render_template('error.html', error=error), error.code

    app.jinja_env.globals.update(
        csrf_token=csrf_token,
        labels=LABELS,
        transitions=TRANSITIONS,
        PAYMENT_LABELS=PAYMENT_LABELS,
        FULFILMENT_LABELS=FULFILMENT_LABELS,
        payment_labels=PAYMENT_LABELS,
        fulfilment_labels=FULFILMENT_LABELS,
        current_customer=current_customer,
        active_departments=active_departments,
    )
    app.jinja_env.filters['money'] = lambda value: f'₹{value // 100:,}' + (f'.{value % 100:02d}' if value % 100 else '')
    app.jinja_env.filters['pickup'] = lambda value: datetime.fromisoformat(value).strftime('%d %b · %I:%M %p')

    @app.cli.command('init-db')
    def init_db():
        connection = db()
        connection.execute('PRAGMA journal_mode=WAL')
        apply_migrations(connection)
        click.echo('Database initialized.')

    @app.cli.command('create-admin')
    @click.argument('username')
    @click.option('--role', type=click.Choice(['admin', 'kitchen']), default='admin')
    @click.option('--email', default='', help='Optional email address.')
    @click.option('--full-name', default='Canteen Admin', help='Full name for the admin or kitchen account.')
    @click.option('--verified', is_flag=True, default=False, help='Mark email as verified.')
    @click.password_option()
    def create_admin(username, role, email, full_name, verified, password):
        username = username.strip().lower()
        email = email.strip().lower()
        full_name = full_name.strip() or 'Canteen Admin'
        if not username or len(username) > 64 or not 12 <= len(password) <= 128:
            raise click.ClickException('Use a username of 1–64 characters and password of 12–128 characters.')
        if not is_valid_full_name(full_name):
            raise click.ClickException('Use a valid full name (2–80 letters, no digits).')
        if email and not re.fullmatch(r'[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}', email):
            raise click.ClickException('Provide a valid email address.')
        email_verified = 1 if (email or verified) else 0
        created_at = timestamp()
        try:
            with db():
                db().execute(
                    """
                    INSERT INTO admins(username, password, role, full_name, email, email_verified, status, created_at)
                    VALUES(?,?,?,?,?,?,?,?)
                    """,
                    (username, generate_password_hash(password), role, full_name, email, email_verified, 'active', created_at),
                )
        except sqlite3.IntegrityError as error:
            raise click.ClickException('That username or email already exists.') from error
        click.echo(f'Created {role} account {username}.')

    @app.cli.command('reset-admin-password')
    @click.argument('username')
    @click.password_option()
    def reset_admin_password(username, password):
        username = username.strip().lower()
        if not 12 <= len(password) <= 128:
            raise click.ClickException('Use a password of 12–128 characters.')
        connection = db()
        row = connection.execute("SELECT * FROM admins WHERE username=? AND role='admin'", (username,)).fetchone()
        if not row:
            raise click.ClickException('Admin account not found.')
        with connection:
            connection.execute(
                'UPDATE admins SET password=?, version=version+1 WHERE id=?',
                (generate_password_hash(password), row['id']),
            )
            audit_log(connection, 'cli', None, 'vm-operator', 'admin_password_reset_cli', 'admin', str(row['id']))
        click.echo(f'Reset password for admin {username}.')

    @app.cli.command('setup-admin')
    @click.option('--username', envvar='MIT_BITE_ADMIN_USERNAME', default='canteen', help='Admin username (defaults to canteen).')
    @click.option('--full-name', envvar='MIT_BITE_ADMIN_FULL_NAME', default='Canteen Admin', help='Full name for the admin account.')
    @click.option('--email', envvar='MIT_BITE_ADMIN_EMAIL', default='', help='Optional recovery email address.')
    @click.option('--reset', is_flag=True, default=False, help='Explicitly reset the existing admin password and invalidate old sessions.')
    def setup_admin(username, full_name, email, reset):
        username = username.strip().lower()
        full_name = full_name.strip() or 'Canteen Admin'
        email = email.strip().lower()
        password = os.environ.get('MIT_BITE_ADMIN_PASSWORD') or ''
        reset_env = (os.environ.get('MIT_BITE_ADMIN_RESET') or '').strip().lower() in ('1', 'true', 'yes', 'on')
        do_reset = reset or reset_env

        if not username or len(username) > 64:
            raise click.ClickException('Admin username must be 1–64 characters.')
        if not is_valid_full_name(full_name):
            raise click.ClickException('Use a valid full name (2–80 letters, no digits).')
        if email and not re.fullmatch(r'[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}', email):
            raise click.ClickException('Provide a valid email address.')

        if not password:
            if do_reset:
                raise click.ClickException('MIT_BITE_ADMIN_PASSWORD must be set (12–128 characters) to reset the admin password.')
            click.echo(f'Skipping admin setup for {username}: MIT_BITE_ADMIN_PASSWORD is not set.')
            return

        if not 12 <= len(password) <= 128:
            raise click.ClickException('MIT_BITE_ADMIN_PASSWORD must be 12–128 characters.')

        connection = db()
        action_taken = 'unchanged'
        try:
            with connection:
                connection.execute('BEGIN IMMEDIATE')
                row = connection.execute('SELECT * FROM admins WHERE lower(username)=?', (username,)).fetchone()
                if row is None:
                    created_at = timestamp()
                    email_verified = 1 if email else 0
                    admin_id = connection.execute(
                        """
                        INSERT INTO admins(username, password, role, full_name, email, email_verified, status, created_at)
                        VALUES(?, ?, 'admin', ?, ?, ?, 'active', ?)
                        """,
                        (username, generate_password_hash(password), full_name, email, email_verified, created_at),
                    ).lastrowid
                    audit_log(
                        connection,
                        'cli',
                        None,
                        'server-setup',
                        'admin_setup_created',
                        'admin',
                        str(admin_id),
                        f'username={username}',
                    )
                    action_taken = 'created'
                elif row['role'] != 'admin':
                    raise click.ClickException(f'Account {username} exists with non-admin role.')
                elif do_reset:
                    connection.execute(
                        "UPDATE admins SET password=?, version=version+1, status='active' WHERE id=?",
                        (generate_password_hash(password), row['id']),
                    )
                    if email:
                        connection.execute(
                            'UPDATE admins SET email=?, email_verified=1 WHERE id=?',
                            (email, row['id']),
                        )
                    connection.execute(
                        "UPDATE auth_tokens SET used_at=? WHERE user_type='admin' AND user_id=? AND used_at IS NULL",
                        (timestamp(), row['id']),
                    )
                    audit_log(
                        connection,
                        'cli',
                        None,
                        'server-setup',
                        'admin_setup_reset',
                        'admin',
                        str(row['id']),
                        f'username={username}',
                    )
                    action_taken = 'reset'
        except sqlite3.IntegrityError as error:
            raise click.ClickException('That username or email already exists on another account.') from error

        if action_taken == 'created':
            click.echo(f'Created admin account {username}.')
        elif action_taken == 'reset':
            click.echo(f'Reset password and invalidated old sessions for admin {username}.')
        else:
            click.echo(f'Admin account {username} already exists; keeping existing password.')

    from .student import student, seed_demo
    from .admin import admin
    from .accounts import accounts
    from .payments import payments
    app.register_blueprint(accounts)
    app.register_blueprint(student)
    app.register_blueprint(admin)
    app.register_blueprint(payments)
    app.cli.add_command(seed_demo)
    return app
