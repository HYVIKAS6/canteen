import hashlib
import hmac
import os
import re
import secrets
import sqlite3

from flask import Blueprint, abort, flash, jsonify, redirect, request, url_for

from . import PAYMENT_LABELS, audit_log, current_customer, db, timestamp

payments = Blueprint('payments', __name__)

_REF_RE = re.compile(r'[A-Za-z0-9_.:-]{3,128}')


def payment_key_id():
    """Return the configured payment provider key ID, if any."""
    return os.environ.get('MIT_BITE_PAYMENT_KEY_ID', '').strip()


def payment_key_secret():
    """Return the configured payment provider HMAC secret, if any."""
    return os.environ.get('MIT_BITE_PAYMENT_KEY_SECRET', '').strip()


def webhook_secret():
    """Return the configured webhook HMAC secret, falling back to the provider secret."""
    return os.environ.get('MIT_BITE_PAYMENT_WEBHOOK_SECRET', '').strip() or payment_key_secret()


def provider_configured():
    """Return True when both payment provider key ID and secret are configured."""
    return bool(payment_key_id() and payment_key_secret())


def demo_claim_enabled():
    """Return True when the optional customer 'I've paid' claim flow is enabled."""
    return os.environ.get('MIT_BITE_DEMO_PAYMENT_CLAIM', '1') == '1'


def verify_hmac_signature(message_bytes, signature_hex, secret):
    """Verify an HMAC-SHA256 hex digest in constant time."""
    if not secret or not isinstance(signature_hex, str) or not signature_hex.strip():
        return False
    if isinstance(message_bytes, str):
        message_bytes = message_bytes.encode('utf-8')
    expected = hmac.new(secret.encode('utf-8'), message_bytes, hashlib.sha256).hexdigest()
    return secrets.compare_digest(expected, signature_hex.strip().lower())


def _owned_order(reference, customer_id):
    """Fetch an order by reference and enforce customer ownership."""
    row = db().execute(
        """
        SELECT o.*
        FROM orders o
        JOIN order_owners ow ON ow.order_id = o.id
        WHERE o.reference = ? AND ow.customer_id = ?
        """,
        (reference, customer_id),
    ).fetchone()
    if row is None:
        abort(404)
    return row


@payments.get('/pay/sandbox/<reference>')
def sandbox_checkout(reference):
    """Redirect to hosted sandbox payment if configured; disabled when unconfigured."""
    if not provider_configured():
        abort(404)
    customer = current_customer()
    if not customer:
        abort(401, 'Sign in to continue to payment.')
    order = _owned_order(reference, customer['id'])
    if order['deleted_at'] is not None:
        abort(410, 'Order removed by canteen admin.')
    if order['status'] in ('Cancelled', 'Rejected'):
        abort(400, 'Cannot pay for a cancelled or rejected order.')
    hosted_url = os.environ.get('MIT_BITE_PAYMENT_HOSTED_URL', '').strip()
    if hosted_url:
        separator = '&' if '?' in hosted_url else '?'
        return redirect(
            f"{hosted_url}{separator}order_ref={order['reference']}&amount={order['total']}&currency=INR"
        )
    flash('Complete online payment via the gateway prompt on your receipt.')
    return redirect(url_for('student.receipt', reference=reference))


@payments.post('/api/payments/create/<reference>')
def create_payment(reference):
    """Create a hosted/sandbox payment payload for an approved customer order."""
    if not provider_configured():
        return jsonify(error='Online payment gateway is not configured.'), 503
    customer = current_customer()
    if not customer:
        return jsonify(error='Sign in to pay for this order.'), 401
    order = _owned_order(reference, customer['id'])
    if order['deleted_at'] is not None:
        return jsonify(error='Order removed by canteen admin.', removed=True), 410
    if order['status'] in ('Cancelled', 'Rejected'):
        return jsonify(error='Cannot pay for a cancelled or rejected order.'), 400
    if order['payment_status'] == 'paid':
        return jsonify(error='This order is already paid.'), 400
    return jsonify(
        provider=os.environ.get('MIT_BITE_PAYMENT_PROVIDER', 'sandbox').strip() or 'sandbox',
        key_id=payment_key_id(),
        order_ref=order['reference'],
        amount=order['total'],
        currency='INR',
        callback_url=url_for('payments.verify_payment', reference=order['reference']),
        sandbox_url=url_for('payments.sandbox_checkout', reference=order['reference']),
    )


@payments.post('/api/payments/verify/<reference>')
def verify_payment(reference):
    """Verify a signed online payment callback and mark the order paid idempotently."""
    if not provider_configured():
        return jsonify(error='Online payment gateway is not configured.'), 503
    customer = current_customer()
    if not customer:
        return jsonify(error='Sign in to verify payment.'), 401
    order = _owned_order(reference, customer['id'])
    if order['deleted_at'] is not None:
        return jsonify(error='Order removed by canteen admin.', removed=True), 410
    if order['status'] in ('Cancelled', 'Rejected'):
        return jsonify(error='Cannot verify payment for a cancelled or rejected order.'), 400

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error='Invalid payment verification payload.'), 400

    provider_payment_id = payload.get('provider_payment_id', '')
    provider_order_id = payload.get('provider_order_id', '')
    signature = payload.get('signature', '')
    amount = payload.get('amount')
    currency = payload.get('currency')

    if (
        not isinstance(provider_payment_id, str)
        or not isinstance(provider_order_id, str)
        or not isinstance(signature, str)
    ):
        return jsonify(error='Invalid payment verification fields.'), 400

    provider_payment_id = provider_payment_id.strip()
    signature = signature.strip()
    if not _REF_RE.fullmatch(provider_payment_id) or not signature or len(signature) > 256:
        return jsonify(error='Invalid payment reference or signature format.'), 400
    if len(provider_order_id.strip()) > 128:
        return jsonify(error='Invalid provider order reference.'), 400
    if type(amount) is not int or amount != order['total'] or currency != 'INR':
        return jsonify(error='Payment amount or currency mismatch.'), 400

    signed_payload = f"{order['reference']}|{provider_payment_id}|{order['total']}|INR".encode('utf-8')
    if not verify_hmac_signature(signed_payload, signature, payment_key_secret()):
        return jsonify(error='Invalid payment signature.'), 400

    verified_at = timestamp()
    connection = db()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        current = connection.execute('SELECT * FROM orders WHERE id=?', (order['id'],)).fetchone()
        if current is None:
            abort(404)
        if current['deleted_at'] is not None:
            return jsonify(error='Order removed by canteen admin.', removed=True), 410
        if current['status'] in ('Cancelled', 'Rejected'):
            return jsonify(error='Cannot verify payment for a cancelled or rejected order.'), 400
        if amount != current['total']:
            return jsonify(error='Payment amount mismatch.'), 400

        try:
            connection.execute(
                """
                INSERT INTO payment_events(
                    provider_event_id, order_id, event_type, amount, currency, payload_summary, created_at
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    provider_payment_id,
                    current['id'],
                    'payment.verified',
                    current['total'],
                    'INR',
                    f"ref={current['reference']} callback=1"[:200],
                    verified_at,
                ),
            )
        except sqlite3.IntegrityError:
            existing = connection.execute(
                'SELECT order_id FROM payment_events WHERE provider_event_id=?',
                (provider_payment_id,),
            ).fetchone()
            if existing and existing['order_id'] != current['id']:
                return jsonify(error='Payment reference already used for another order.'), 409
            pay_status = current['payment_status']
            return jsonify(
                ok=True,
                idempotent=True,
                payment_status=pay_status,
                payment_label=PAYMENT_LABELS.get(pay_status, pay_status),
                provider_ref=provider_payment_id,
            ), 200

        if current['payment_status'] != 'paid':
            connection.execute(
                """
                UPDATE orders
                SET payment_status='paid',
                    payment_provider_ref=?,
                    payment_verified_name='Online Gateway',
                    payment_verified_at=?
                WHERE id=?
                """,
                (provider_payment_id, verified_at, current['id']),
            )
            actor_label = customer['full_name'] or customer['username']
            audit_log(
                connection,
                'customer',
                customer['id'],
                actor_label,
                'payment.verified',
                'order',
                str(current['id']),
                f"ref={provider_payment_id}",
            )

    return jsonify(
        ok=True,
        idempotent=False,
        payment_status='paid',
        payment_label=PAYMENT_LABELS.get('paid', 'Paid'),
        provider_ref=provider_payment_id,
    ), 200


@payments.post('/api/payments/webhook')
def payment_webhook():
    """Verify an HMAC-signed provider webhook and reconcile payment idempotently."""
    secret = webhook_secret()
    if not secret:
        return jsonify(error='Payment webhook is not configured.'), 503

    raw_body = request.get_data()
    signature = request.headers.get('X-Provider-Signature', '')
    if not verify_hmac_signature(raw_body, signature, secret):
        return jsonify(error='Invalid webhook signature.'), 401

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error='Invalid webhook payload.'), 400

    event_id = payload.get('event_id', '')
    order_reference = payload.get('order_reference', '')
    event_type = payload.get('event_type', 'payment.captured')
    provider_ref = payload.get('provider_payment_id') or event_id
    amount = payload.get('amount')
    currency = payload.get('currency')

    if (
        not isinstance(event_id, str)
        or not isinstance(order_reference, str)
        or not isinstance(event_type, str)
        or not isinstance(provider_ref, str)
    ):
        return jsonify(error='Invalid webhook fields.'), 400

    event_id = event_id.strip()
    order_reference = order_reference.strip()
    event_type = event_type.strip()
    provider_ref = provider_ref.strip()

    if (
        not _REF_RE.fullmatch(event_id)
        or not order_reference
        or len(order_reference) > 128
        or not event_type
        or len(event_type) > 64
        or not _REF_RE.fullmatch(provider_ref)
    ):
        return jsonify(error='Invalid webhook identifiers.'), 400
    if type(amount) is not int or currency != 'INR':
        return jsonify(error='Invalid payment amount or currency.'), 400

    verified_at = timestamp()
    connection = db()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        order = connection.execute('SELECT * FROM orders WHERE reference=?', (order_reference,)).fetchone()
        if order is None:
            return jsonify(error='Order not found.'), 404
        if order['deleted_at'] is not None:
            return jsonify(error='Order removed by canteen admin.', removed=True), 410
        if amount != order['total']:
            return jsonify(error='Payment amount mismatch.'), 400
        if order['status'] in ('Cancelled', 'Rejected'):
            return jsonify(error='Order is cancelled or rejected.'), 409

        try:
            connection.execute(
                """
                INSERT INTO payment_events(
                    provider_event_id, order_id, event_type, amount, currency, payload_summary, created_at
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    event_id,
                    order['id'],
                    event_type,
                    amount,
                    'INR',
                    f"ref={order['reference']} type={event_type}"[:200],
                    verified_at,
                ),
            )
        except sqlite3.IntegrityError:
            existing = connection.execute(
                'SELECT order_id FROM payment_events WHERE provider_event_id=?',
                (event_id,),
            ).fetchone()
            if existing and existing['order_id'] != order['id']:
                return jsonify(error='Duplicate event ID for another order.'), 409
            return jsonify(ok=True, idempotent=True, payment_status=order['payment_status']), 200

        if order['payment_status'] != 'paid':
            connection.execute(
                """
                UPDATE orders
                SET payment_status='paid',
                    payment_provider_ref=?,
                    payment_verified_name='Online Gateway',
                    payment_verified_at=?
                WHERE id=?
                """,
                (provider_ref, verified_at, order['id']),
            )
            audit_log(
                connection,
                'system',
                None,
                'payment_webhook',
                'payment.verified',
                'order',
                str(order['id']),
                f"event={event_id} ref={provider_ref}",
            )

    return jsonify(ok=True, idempotent=False, payment_status='paid'), 200
