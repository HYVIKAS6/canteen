import hashlib
import re
import secrets
import sqlite3
from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from jinja2 import TemplateNotFound
from werkzeug.security import check_password_hash, generate_password_hash

from . import (
    active_departments,
    audit_log,
    check_rate_limit,
    current_customer,
    db,
    is_valid_full_name,
    is_valid_gmail,
    is_valid_usn,
    timestamp,
)
from .mailer import consume_auth_token, issue_auth_token, mail_mode, send_email

accounts = Blueprint('accounts', __name__)
ORDER_STATUSES = ('Placed', 'Accepted', 'Preparing', 'Ready', 'Collected', 'Cancelled', 'Rejected')
DUMMY_PASSWORD = generate_password_hash(secrets.token_urlsafe(32))


def guest_key():
    """Return or create the persistent session key for guest orders."""
    return session.setdefault('guest_key', secrets.token_urlsafe(32))


def _derive_unique_username(connection, email, usn=''):
    """Derive a unique 3–32 char username from email or USN."""
    local_part = (email.split('@')[0] if '@' in email else '') or usn or 'user'
    base = re.sub(r'[^a-z0-9_]', '_', local_part.lower()).strip('_')
    if len(base) < 3:
        base = f'user_{base}' if base else 'student'
    base = base[:25]
    candidate = base
    suffix = 1
    while connection.execute('SELECT 1 FROM customers WHERE lower(username)=lower(?)', (candidate,)).fetchone():
        suffix += 1
        candidate = f'{base}_{suffix}' if suffix <= 999 else f'{base[:24]}_{secrets.token_hex(3)}'
    return candidate


def _render_account_template(primary_template, fallback_action, **context):
    """Render a dedicated account template or fall back to account.html if absent."""
    try:
        return render_template(primary_template, **context)
    except TemplateNotFound:
        return render_template('account.html', action=fallback_action, **context)


def _send_verification_email(connection, customer_id, full_name, email):
    """Issue a verify_email token and send verification email if mail is enabled."""
    if mail_mode() == 'disabled' or not email:
        return False
    with connection:
        raw_token = issue_auth_token(connection, 'customer', customer_id, 'verify_email', ttl_minutes=20)
    verify_url = url_for('accounts.verify_email', token=raw_token, _external=True)
    body = (
        f'Hello {full_name or "MIT BITE user"},\n\n'
        f'Please verify your Gmail address by opening the link below:\n{verify_url}\n\n'
        'This link expires in 20 minutes.'
    )
    sent, _ = send_email(email, 'Verify your MIT BITE email address', body)
    return sent


@accounts.route('/account/<action>', methods=['GET', 'POST'])
def account(action):
    """Handle student/faculty registration and customer login."""
    if action not in ('register', 'login'):
        abort(404)
    error = None
    departments = [row['name'] for row in active_departments()]
    requested_role = request.args.get('role', 'student').strip().lower()
    role = requested_role if requested_role in ('student', 'faculty') else 'student'

    if request.method == 'POST':
        connection = db()
        check_rate_limit(connection, 'customer_auth', request.remote_addr or 'unknown', 25, 900)

        if action == 'register':
            role = request.form.get('role', 'student').strip().lower()
            full_name = request.form.get('full_name', '').strip()
            department = request.form.get('department', '').strip()
            email = request.form.get('email', '').strip().lower()
            raw_usn = request.form.get('usn', '').strip().upper()
            password = request.form.get('password', '')
            raw_username = request.form.get('username', '').strip().lower()

            dept_row = connection.execute(
                'SELECT name FROM departments WHERE active=1 AND lower(name)=lower(?)',
                (department,),
            ).fetchone()

            if role not in ('student', 'faculty'):
                error = 'Select either Student or Faculty registration.'
                role = 'student'
            elif not is_valid_full_name(full_name):
                error = 'Enter a valid full name (2–80 letters, no digits).'
            elif not dept_row:
                error = 'Select an active department.'
            elif not is_valid_gmail(email):
                error = 'Enter a valid @gmail.com email address.'
            elif role == 'student' and not is_valid_usn(raw_usn):
                error = 'Enter a valid alphanumeric USN (4–20 characters).'
            elif not 12 <= len(password) <= 128:
                error = 'Use a password of 12–128 characters.'
            elif raw_username and not re.fullmatch(r'[a-z0-9_]{3,32}', raw_username):
                error = 'Use a 3–32 character username (letters, numbers, or underscores).'
            elif connection.execute('SELECT 1 FROM customers WHERE lower(email)=lower(?)', (email,)).fetchone():
                error = 'That Gmail address is already registered.'
            else:
                usn = raw_usn if role == 'student' else ''
                username = raw_username or _derive_unique_username(connection, email, usn)
                dept_name = dept_row['name']
                created_at = timestamp()
                try:
                    with connection:
                        customer_id = connection.execute(
                            """
                            INSERT INTO customers(
                                username, password, role, full_name, usn, department,
                                email, email_verified, status, session_version, created_at
                            ) VALUES(?,?,?,?,?,?,?,0,'pending',1,?)
                            """,
                            (
                                username,
                                generate_password_hash(password),
                                role,
                                full_name,
                                usn,
                                dept_name,
                                email,
                                created_at,
                            ),
                        ).lastrowid
                        audit_log(
                            connection,
                            'customer',
                            customer_id,
                            username,
                            'customer.register',
                            'customer',
                            customer_id,
                            f'role={role} department={dept_name}',
                        )
                        connection.execute(
                            'UPDATE order_owners SET customer_id=?, guest_key=NULL WHERE guest_key=?',
                            (customer_id, guest_key()),
                        )
                except sqlite3.IntegrityError:
                    error = 'An account with that email or username already exists.'

                if not error:
                    sent = _send_verification_email(connection, customer_id, full_name, email)
                    session.clear()
                    session.update(
                        customer=customer_id,
                        username=username,
                        customer_version=1,
                        customer_role=role,
                        customer_status='pending',
                    )
                    session.permanent = True
                    if sent:
                        flash('Account created and awaiting admin approval. Verification email sent.')
                    else:
                        flash('Account created and awaiting admin approval.')
                    return redirect('/checkout' if request.args.get('next') == 'checkout' else '/my-orders')

            return (
                render_template('account.html', action=action, error=error, departments=departments, role=role),
                400,
            )

        identifier = (request.form.get('identifier') or request.form.get('username') or '').strip()
        password = request.form.get('password', '')
        row = None
        if identifier:
            row = connection.execute(
                """
                SELECT * FROM customers
                WHERE lower(email)=lower(?)
                   OR (usn != '' AND upper(usn)=upper(?))
                   OR lower(username)=lower(?)
                """,
                (identifier, identifier, identifier),
            ).fetchone()
        password_ok = (
            bool(identifier)
            and 1 <= len(password) <= 128
            and check_password_hash(row['password'] if row else DUMMY_PASSWORD, password)
        )
        if not row or not password_ok:
            error = 'Invalid login credentials.'
            with connection:
                audit_log(
                    connection,
                    'customer',
                    None,
                    identifier or 'unknown',
                    'customer.login_failed',
                    'customer',
                    identifier or 'unknown',
                )
            return (
                render_template('account.html', action=action, error=error, departments=departments, role=role),
                401,
            )
        if row['status'] == 'suspended':
            error = 'This account has been suspended by the canteen admin.'
            with connection:
                audit_log(
                    connection,
                    'customer',
                    row['id'],
                    row['username'],
                    'customer.login_suspended',
                    'customer',
                    row['id'],
                )
            return (
                render_template('account.html', action=action, error=error, departments=departments, role=role),
                403,
            )

        customer_id = row['id']
        username = row['username']
        with connection:
            connection.execute(
                'UPDATE order_owners SET customer_id=?, guest_key=NULL WHERE guest_key=?',
                (customer_id, guest_key()),
            )
            audit_log(connection, 'customer', customer_id, username, 'customer.login', 'customer', customer_id)
        session.clear()
        session.update(
            customer=customer_id,
            username=username,
            customer_version=row['session_version'],
            customer_role=row['role'],
            customer_status=row['status'],
        )
        session.permanent = True
        return redirect('/checkout' if request.args.get('next') == 'checkout' else '/my-orders')

    return render_template('account.html', action=action, error=error, departments=departments, role=role)


@accounts.get('/account/verify-email/<token>')
def verify_email(token):
    """Consume an email verification token and mark the customer's email verified."""
    connection = db()
    with connection:
        user_id = consume_auth_token(connection, token, 'customer', 'verify_email')
        if user_id is not None:
            connection.execute('UPDATE customers SET email_verified=1 WHERE id=?', (user_id,))
            row = connection.execute('SELECT username FROM customers WHERE id=?', (user_id,)).fetchone()
            if row:
                audit_log(
                    connection,
                    'customer',
                    user_id,
                    row['username'],
                    'customer.email_verified',
                    'customer',
                    user_id,
                )
    if user_id is not None:
        flash('Your email address has been verified.')
    else:
        flash('This verification link is invalid or has expired.')
    return redirect('/my-orders' if current_customer() else '/account/login')


@accounts.post('/account/resend-verification')
def resend_verification():
    """Resend an email verification link to the signed-in customer."""
    customer = current_customer()
    if not customer:
        return redirect('/account/login')
    connection = db()
    check_rate_limit(connection, 'verify_email', f"customer:{customer['id']}", 5, 900)
    if customer['email_verified']:
        flash('Your email address is already verified.')
    elif not customer['email']:
        flash('No Gmail address is configured for this account.')
    elif mail_mode() == 'disabled':
        flash('Email delivery is not configured on this server. Ask the canteen admin for assistance.')
    else:
        sent = _send_verification_email(connection, customer['id'], customer['full_name'], customer['email'])
        if sent:
            flash('Verification email sent to your Gmail address.')
        else:
            flash('Unable to send verification email right now.')
    return redirect('/my-orders')


@accounts.route('/account/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    """Handle password reset requests for verified active customer Gmail accounts."""
    message = None
    error = None
    mail_enabled = mail_mode() != 'disabled'
    if request.method == 'POST':
        connection = db()
        check_rate_limit(connection, 'password_reset', request.remote_addr or 'unknown', 10, 900)
        if not mail_enabled:
            message = 'Email delivery is not configured on this server. Ask the canteen admin for assistance.'
        else:
            email = request.form.get('email', '').strip().lower()
            if is_valid_gmail(email):
                row = connection.execute(
                    """
                    SELECT * FROM customers
                    WHERE lower(email)=lower(?) AND status!='suspended' AND email_verified=1
                    """,
                    (email,),
                ).fetchone()
                if row:
                    with connection:
                        raw_token = issue_auth_token(connection, 'customer', row['id'], 'reset_password', ttl_minutes=20)
                        audit_log(
                            connection,
                            'customer',
                            row['id'],
                            row['username'],
                            'customer.password_reset_requested',
                            'customer',
                            row['id'],
                        )
                    reset_url = url_for('accounts.reset_password', token=raw_token, _external=True)
                    body = (
                        f'Hello {row["full_name"] or row["username"]},\n\n'
                        f'Reset your MIT BITE password using the link below:\n{reset_url}\n\n'
                        'This link expires in 20 minutes and can only be used once.'
                    )
                    send_email(row['email'], 'Reset your MIT BITE password', body)
            message = 'If a verified Gmail account matches that address, a password reset link has been sent.'
    return _render_account_template(
        'forgot_password.html',
        'forgot',
        error=error,
        message=message,
        mail_enabled=mail_enabled,
    )


@accounts.route('/account/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    """Verify a single-use password reset token and update the customer password."""
    connection = db()
    error = None
    if request.method == 'POST':
        password = request.form.get('password', '')
        if not 12 <= len(password) <= 128:
            error = 'Use a password of 12–128 characters.'
            return (
                _render_account_template(
                    'reset_password.html',
                    'reset',
                    error=error,
                    token=token,
                    token_valid=True,
                    invalid=False,
                    expired=False,
                ),
                400,
            )
        with connection:
            user_id = consume_auth_token(connection, token, 'customer', 'reset_password')
            if user_id is None:
                error = 'This password reset link is invalid or has expired.'
                return (
                    _render_account_template(
                        'reset_password.html',
                        'reset',
                        error=error,
                        token=token,
                        token_valid=False,
                        invalid=True,
                        expired=False,
                    ),
                    400,
                )
            connection.execute(
                'UPDATE customers SET password=?, session_version=session_version+1 WHERE id=?',
                (generate_password_hash(password), user_id),
            )
            row = connection.execute('SELECT username FROM customers WHERE id=?', (user_id,)).fetchone()
            audit_log(
                connection,
                'customer',
                user_id,
                row['username'] if row else str(user_id),
                'customer.password_reset',
                'customer',
                user_id,
            )
        session.clear()
        flash('Your password has been reset. Sign in with your new password.')
        return redirect('/account/login')

    token_hash = hashlib.sha256(token.encode()).hexdigest()
    valid_row = connection.execute(
        """
        SELECT 1 FROM auth_tokens
        WHERE token_hash=? AND user_type='customer' AND purpose='reset_password'
          AND used_at IS NULL AND expires_at > ?
        """,
        (token_hash, timestamp()),
    ).fetchone()
    token_valid = bool(valid_row)
    if not token_valid:
        error = 'This password reset link is invalid or has expired.'
    return (
        _render_account_template(
            'reset_password.html',
            'reset',
            error=error,
            token=token,
            token_valid=token_valid,
            invalid=not token_valid,
            expired=False,
        ),
        200 if token_valid else 400,
    )


@accounts.post('/customer/logout')
def logout():
    """Clear the active customer session."""
    session.clear()
    return redirect('/')


@accounts.get('/my-orders')
def orders():
    """Display active non-deleted orders for the signed-in customer or guest session."""
    customer = current_customer()
    customer_id = customer['id'] if customer else None
    status_filter = request.args.get('status', 'All')
    if status_filter not in ('All', *ORDER_STATUSES):
        status_filter = 'All'
    all_rows = db().execute(
        """
        SELECT o.* FROM orders o JOIN order_owners a ON a.order_id=o.id
        WHERE o.deleted_at IS NULL AND (a.customer_id=? OR a.guest_key=?)
        ORDER BY o.id DESC
        """,
        (customer_id, guest_key()),
    ).fetchall()
    counts = {'All': len(all_rows)}
    for status_name in ORDER_STATUSES:
        counts[status_name] = 0
    for row in all_rows:
        counts[row['status']] = counts.get(row['status'], 0) + 1
    rows = all_rows if status_filter == 'All' else [row for row in all_rows if row['status'] == status_filter]
    return render_template(
        'orders.html',
        customer=customer,
        orders=rows,
        status_filter=status_filter,
        counts=counts,
    )
