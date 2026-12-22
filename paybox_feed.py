#!/usr/bin/env python3
"""A small read-only web server for the PayBox payments this project stores, for a personal-finance app or similar.

  POST /login  {"password": ...} (JSON or form; other fields ignored) -> {"token": ...}, valid 24 h
  GET  /paybox/transactions  Authorization: Bearer <token>
               -> JSON array, full history, newest first

Listens on 127.0.0.1 only (port 8792, or $PAYBOX_FEED_PORT). The raw screens are not served, and the database
session is read-only. Every consumer has its own login: it makes its own random password and this side stores only
the sha256, in .paybox-feed/logins.json (or under $PAYBOX_FEED_STATE). Answers 503 until the file `enabled` exists
there. A revoked or expired login's tokens stop working at once.

  paybox_feed.py                                run the server
  paybox_feed.py add NAME@HOST SHA256 PURPOSE   register a login (again: replaces its password)
  paybox_feed.py revoke NAME@HOST | list
"""
import fcntl
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import psycopg

PORT = int(os.environ.get('PAYBOX_FEED_PORT', 8792))
STATE = Path(os.environ.get('PAYBOX_FEED_STATE', Path(__file__).resolve().parent / '.paybox-feed'))
HOSTS = {f'127.0.0.1:{PORT}', f'localhost:{PORT}'}  # any other Host: a web page using DNS rebinding
TTL = 24 * 3600
SQL = """select ref, coalesce(tx_at, tx_date::timestamp at time zone 'Asia/Jerusalem'), direction, amount, currency,
                counterparty, note, kind, method
         from transactions order by 2 desc, ref"""


def now():
    return datetime.now(timezone.utc)


def logins():
    try:
        return json.loads((STATE / 'logins.json').read_text())
    except FileNotFoundError:
        return {}


@contextmanager
def register():
    """The register, locked, written back at the end."""
    with open(STATE / 'logins.lock', 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        reg = logins()
        yield reg
        tmp = STATE / 'logins.tmp'
        tmp.write_text(json.dumps(reg, indent=1) + '\n')
        tmp.replace(STATE / 'logins.json')


def active(entry):
    return bool(entry) and not entry['revoked_at'] and datetime.fromisoformat(entry['expires_at']) > now()


def find_login(password):
    digest = hashlib.sha256(password.encode()).hexdigest()
    return next((n for n, e in logins().items() if active(e) and hmac.compare_digest(digest, e['sha256'])), None)


def sign(body):
    return hmac.new((STATE / 'key').read_bytes(), body.encode(), hashlib.sha256).hexdigest()


def make_token(name):
    # bound to this password's hash: re-registering a consumer ends its old tokens
    iat = int(time.time())
    body = f'{name}:{iat}:{iat + TTL}:{logins()[name]["sha256"][:12]}'
    return f'{body}:{sign(body)}'


def token_login(token):
    """The consumer a valid token belongs to, or None."""
    body, _, sig = token.rpartition(':')
    if not hmac.compare_digest(sig.encode(), sign(body).encode()):
        return None
    name, _, expires, digest = body.split(':')
    entry = logins().get(name)
    return name if active(entry) and entry['sha256'].startswith(digest) and int(expires) > time.time() else None


def records():
    with psycopg.connect('dbname=paybox', options='-c default_transaction_read_only=on', connect_timeout=5) as conn:
        rows = conn.execute(SQL).fetchall()
    return [{'id': ref, 'ts': ts.isoformat(), 'direction': {'sent': 'send', 'received': 'receive'}[direction],
             'amount': float(amount), 'currency': currency, 'counterparty': name, 'memo': note,
             'status': None, 'kind': kind, 'funding': method}
            for ref, ts, direction, amount, currency, name, note, kind, method in rows]


class Handler(BaseHTTPRequestHandler):
    timeout = 15

    def answer(self, code, body):
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def refused(self):
        if self.headers.get('Host') not in HOSTS:
            self.answer(403, {'error': 'bad host'})
        elif not (STATE / 'enabled').exists():
            self.answer(503, {'error': 'feed not enabled yet'})
        else:
            return False
        return True

    def do_POST(self):
        size = self.headers.get('Content-Length', '')
        if not size.isdigit() or int(size) > 4096:
            self.close_connection = True
            return self.answer(400, {'error': 'bad body'})
        raw = self.rfile.read(int(size)).decode(errors='replace')
        if self.refused():
            return
        if self.path != '/login':
            return self.answer(404, {'error': 'not found'})
        try:
            given = json.loads(raw).get('password')
        except (ValueError, AttributeError):
            given = parse_qs(raw).get('password', [None])[0]
        name = find_login(given) if isinstance(given, str) else None
        if not name:
            time.sleep(1)
            return self.answer(401, {'error': 'wrong password'})
        with register() as reg:
            reg[name]['last_used_at'] = now().isoformat(timespec='seconds')
        self.log_message('login %s', name)
        self.answer(200, {'token': make_token(name)})

    def do_GET(self):
        if self.refused():
            return
        auth = self.headers.get('Authorization', '')
        if not auth.startswith('Bearer ') or not token_login(auth[7:]):
            return self.answer(401, {'error': 'log in first'})
        if self.path != '/paybox/transactions':
            return self.answer(404, {'error': 'not found'})
        try:
            rows = records()
        except psycopg.Error as e:  # an error, never an empty list: the reader replaces its table
            self.log_message('database error: %s', type(e).__name__)
            return self.answer(500, {'error': 'database error'})
        self.answer(200, rows)


def admin(cmd, *args):
    if cmd == 'add' and len(args) == 3:
        name, digest, purpose = args
        if not re.fullmatch(r'[\w-]+@[\w-]+', name) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            sys.exit('need NAME@HOST and a lowercase sha256 hex')
        with register() as reg:
            reg[name] = {'sha256': digest, 'purpose': purpose, 'kind': 'login', 'issued_by': getpass.getuser(),
                         'issued_at': now().isoformat(timespec='seconds'),
                         'expires_at': (now() + timedelta(days=365)).isoformat(timespec='seconds'),
                         'last_used_at': None, 'revoked_at': None}
    elif cmd == 'revoke' and len(args) == 1:
        with register() as reg:
            reg[args[0]]['revoked_at'] = now().isoformat(timespec='seconds')
    elif cmd != 'list':
        sys.exit('usage: add NAME@HOST SHA256 PURPOSE | revoke NAME@HOST | list')
    for name, e in logins().items():
        print(name, {k: v for k, v in e.items() if k != 'sha256'})


def main():
    os.umask(0o077)
    STATE.mkdir(mode=0o700, exist_ok=True)
    if len(sys.argv) > 1:
        return admin(*sys.argv[1:])
    if not (STATE / 'key').exists():
        (STATE / 'key').write_bytes(secrets.token_bytes(32))
    print(f'paybox-feed on 127.0.0.1:{PORT}', 'enabled' if (STATE / 'enabled').exists() else 'NOT enabled', flush=True)
    ThreadingHTTPServer(('127.0.0.1', PORT), Handler).serve_forever()


if __name__ == '__main__':
    main()
