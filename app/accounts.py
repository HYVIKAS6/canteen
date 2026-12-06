import re
import secrets
import sqlite3
from flask import Blueprint, abort, redirect, render_template, request, session
from werkzeug.security import check_password_hash, generate_password_hash
from . import audit_log, check_rate_limit, db

accounts = Blueprint('accounts', __name__)
ORDER_STATUSES = ('Placed', 'Accepted', 'Preparing', 'Ready', 'Collected', 'Cancelled', 'Rejected')


def guest_key():
    return session.setdefault('guest_key', secrets.token_urlsafe(32))


@accounts.route('/account/<action>', methods=['GET', 'POST'])
def account(action):
    if action not in ('register', 'login'):
        abort(404)
    error = None
    if request.method == 'POST':
        connection = db()
        check_rate_limit(connection, 'customer_auth', request.remote_addr or 'unknown', 25, 900)
        username = request.form.get('username', '').strip().lower()
        password = request.form.get('password', '')
        if not re.fullmatch(r'[a-z0-9_]{3,32}', username) or not 12 <= len(password) <= 128:
            error = 'Use a 3–32 character username and a password of 12–128 characters.'
        elif action == 'register':
            try:
                with connection:
                    customer = connection.execute('INSERT INTO customers(username,password) VALUES(?,?)',
                                                  (username, generate_password_hash(password))).lastrowid
                    audit_log(connection, 'customer', customer, username, 'customer.register', 'customer', customer)
            except sqlite3.IntegrityError:
                error = 'That username is already registered.'
        else:
            row = connection.execute('SELECT * FROM customers WHERE username=?', (username,)).fetchone()
            if not row or not check_password_hash(row['password'], password):
                error = 'Invalid username or password.'
                with connection:
                    audit_log(connection, 'customer', None, username, 'customer.login_failed', 'customer', username)
            else:
                customer = row['id']
        if not error:
            with connection:
                connection.execute('UPDATE order_owners SET customer_id=?,guest_key=NULL WHERE guest_key=?',
                                   (customer, guest_key()))
                if action == 'login':
                    audit_log(connection, 'customer', customer, username, 'customer.login', 'customer', customer)
            session.clear()
            session.update(customer=customer, username=username)
            session.permanent = True
            return redirect('/checkout' if request.args.get('next') == 'checkout' else '/my-orders')
    return render_template('account.html', action=action, error=error), 400 if error else 200


@accounts.post('/customer/logout')
def logout():
    session.clear()
    return redirect('/')


@accounts.get('/my-orders')
def orders():
    status_filter = request.args.get('status', 'All')
    if status_filter not in ('All', *ORDER_STATUSES):
        status_filter = 'All'
    all_rows = db().execute("""
        SELECT o.* FROM orders o JOIN order_owners a ON a.order_id=o.id
        WHERE a.customer_id=? OR a.guest_key=? ORDER BY o.id DESC
    """, (session.get('customer'), guest_key())).fetchall()
    counts = {'All': len(all_rows)}
    for status_name in ORDER_STATUSES:
        counts[status_name] = 0
    for row in all_rows:
        counts[row['status']] = counts.get(row['status'], 0) + 1
    rows = all_rows if status_filter == 'All' else [row for row in all_rows if row['status'] == status_filter]
    return render_template('orders.html', orders=rows, status_filter=status_filter, counts=counts)
