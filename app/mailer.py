import hashlib
import logging
import os
import secrets
import smtplib
import sqlite3
from datetime import timedelta
from email.message import EmailMessage

from flask import current_app, has_app_context

from . import now, timestamp

_MAIL_LOGGER = logging.getLogger('mit_bite.mailer')


def mail_mode():
    """Return active email delivery mode: 'outbox', 'smtp', or 'disabled'."""
    env_mode = (os.environ.get('MIT_BITE_MAIL_MODE') or '').strip().lower()
    cfg_mode = (current_app.config.get('MAIL_MODE') or '').strip().lower() if has_app_context() else ''
    explicit = env_mode or cfg_mode
    smtp_host = (os.environ.get('MIT_BITE_SMTP_HOST') or '').strip()

    if explicit == 'outbox':
        return 'outbox'
    if explicit == 'disabled':
        return 'disabled'
    if explicit == 'smtp' and smtp_host:
        return 'smtp'
    if smtp_host:
        return 'smtp'
    if has_app_context() and current_app.config.get('TESTING'):
        return 'outbox'
    return 'disabled'


def send_email(to_email, subject, body):
    """Send an email using the configured transport and return (sent, mode_or_error)."""
    mode = mail_mode()
    if mode == 'outbox':
        outbox = current_app.extensions.setdefault('mail_outbox', [])
        outbox.append({'to': to_email, 'subject': subject, 'body': body})
        return True, 'outbox'

    if mode == 'smtp':
        host = (os.environ.get('MIT_BITE_SMTP_HOST') or '').strip()
        try:
            port = int(os.environ.get('MIT_BITE_SMTP_PORT', '587') or '587')
        except ValueError:
            port = 587
        user = (os.environ.get('MIT_BITE_SMTP_USER') or '').strip()
        password = os.environ.get('MIT_BITE_SMTP_PASS') or ''
        use_tls = os.environ.get('MIT_BITE_SMTP_TLS', '1') == '1'
        mail_from = (os.environ.get('MIT_BITE_MAIL_FROM') or user or 'noreply@localhost').strip()

        message = EmailMessage()
        message['From'] = mail_from
        message['To'] = to_email
        message['Subject'] = subject
        message.set_content(body)

        try:
            if port == 465:
                with smtplib.SMTP_SSL(host, port, timeout=10) as client:
                    if user and password:
                        client.login(user, password)
                    client.send_message(message)
            else:
                with smtplib.SMTP(host, port, timeout=10) as client:
                    if use_tls:
                        client.starttls()
                    if user and password:
                        client.login(user, password)
                    client.send_message(message)
            return True, 'smtp'
        except (OSError, smtplib.SMTPException):
            _MAIL_LOGGER.warning('SMTP delivery failed for host=%s port=%s', host, port)
            return False, 'error'

    return False, 'disabled'


def issue_auth_token(connection, user_type, user_id, purpose, ttl_minutes=20):
    """Create a single-use auth token, store only its SHA-256 hash, and return the raw token."""
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    created_at = timestamp()
    expires_at = (now() + timedelta(minutes=ttl_minutes)).isoformat(timespec='seconds')

    def _insert():
        connection.execute(
            """
            INSERT INTO auth_tokens(user_type, user_id, purpose, token_hash, expires_at, created_at)
            VALUES(?,?,?,?,?,?)
            """,
            (user_type, user_id, purpose, token_hash, expires_at, created_at),
        )

    if connection.in_transaction:
        _insert()
    else:
        with connection:
            _insert()
    return raw_token


def consume_auth_token(connection, raw_token, user_type, purpose):
    """Atomically verify and consume a single-use token, returning user_id or None."""
    if not raw_token or not isinstance(raw_token, str):
        return None
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    current_ts = timestamp()

    def _consume():
        row = connection.execute(
            """
            SELECT id, user_id FROM auth_tokens
            WHERE token_hash=? AND user_type=? AND purpose=?
              AND used_at IS NULL AND expires_at > ?
            """,
            (token_hash, user_type, purpose, current_ts),
        ).fetchone()
        if not row:
            return None
        row_id = row['id'] if isinstance(row, sqlite3.Row) else row[0]
        user_id = row['user_id'] if isinstance(row, sqlite3.Row) else row[1]
        cursor = connection.execute(
            """
            UPDATE auth_tokens SET used_at=?
            WHERE id=? AND used_at IS NULL
            """,
            (current_ts, row_id),
        )
        if cursor.rowcount != 1:
            return None
        return user_id

    if connection.in_transaction:
        return _consume()
    with connection:
        connection.execute('BEGIN IMMEDIATE')
        return _consume()
