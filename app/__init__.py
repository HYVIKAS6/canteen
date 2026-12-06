import logging
import os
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
_AUDIT_LOGGER = logging.getLogger('mit_bite.audit')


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


def apply_migrations(connection):
    """Apply additive schema migrations for existing SQLite databases."""
    tables = {
        row[0]
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if 'menu' in tables:
        menu_cols = {row[1] for row in connection.execute('PRAGMA table_info(menu)').fetchall()}
        if 'portion' not in menu_cols:
            connection.execute("ALTER TABLE menu ADD COLUMN portion TEXT NOT NULL DEFAULT '1 serving'")
        if 'serving_start' not in menu_cols:
            connection.execute("ALTER TABLE menu ADD COLUMN serving_start TEXT NOT NULL DEFAULT '08:00'")
        if 'serving_end' not in menu_cols:
            connection.execute("ALTER TABLE menu ADD COLUMN serving_end TEXT NOT NULL DEFAULT '17:00'")
    if 'pickup_slots' in tables:
        slot_cols = {row[1] for row in connection.execute('PRAGMA table_info(pickup_slots)').fetchall()}
        if 'capacity' not in slot_cols:
            connection.execute(
                'ALTER TABLE pickup_slots ADD COLUMN capacity INTEGER CHECK(capacity IS NULL OR capacity >= 0)'
            )
    connection.executescript((ROOT / 'app/schema.sql').read_text())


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

    app.jinja_env.globals.update(csrf_token=csrf_token, labels=LABELS, transitions=TRANSITIONS)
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
    @click.password_option()
    def create_admin(username, role, password):
        username = username.strip().lower()
        if not username or len(username) > 64 or not 12 <= len(password) <= 128:
            raise click.ClickException('Use a username of 1–64 characters and password of 12–128 characters.')
        try:
            with db():
                db().execute('INSERT INTO admins(username,password,role) VALUES(?,?,?)',
                             (username, generate_password_hash(password), role))
        except sqlite3.IntegrityError as error:
            raise click.ClickException('That username already exists.') from error
        click.echo(f'Created {role} account {username}.')

    from .student import student, seed_demo
    from .admin import admin
    from .accounts import accounts
    app.register_blueprint(accounts)
    app.register_blueprint(student)
    app.register_blueprint(admin)
    app.cli.add_command(seed_demo)
    return app
