# paybox-exporter

Export your own payment history from the Israeli **PayBox** app (`com.payboxapp`) into PostgreSQL, by driving the
app on your Android phone over `adb` and reading its screens (`uiautomator dump`). It only reads: it never taps
anything that sends, requests or cancels money.

For **your own** data on **your own** phone. Check PayBox's terms of service first; not affiliated with PayBox.

## Setup

Needs `adb` with the phone authorised, PayBox logged in and in Hebrew, Python 3.10+ with `psycopg` 3, PostgreSQL.

```sh
createdb paybox && psql -d paybox -f sql/schema.sql
./paybox_exporter.py
```

Each payment is one row of `transactions`: confirmation number (`ref`), who, person or group, direction, amount,
note, payment method (with the card's last 4 digits) and time. About 7 s per new payment; known ones aren't opened,
and a run stops after 3 known ones in a row (`--stop-after`, 0 = whole list).

If someone uses the phone the run stops at once (exit 75) and the next one completes the list. Exit 76: PayBox wants
a login.

## Web server for other apps

`paybox_feed.py` serves the stored transactions, read-only, to an app on the same machine (e.g. a personal-finance app).

```sh
./paybox_feed.py                  # http://127.0.0.1:8792; creates .paybox-feed/ next to it (mode 700)
touch .paybox-feed/enabled        # it answers 503 until you do this
```

It listens on 127.0.0.1 only. `PAYBOX_FEED_PORT` changes the port, `PAYBOX_FEED_STATE` the folder with the logins.

**Set a password.** The app that reads the data makes its own random password (32+ bytes); the server only gets
its sha256, so the password never leaves the app. If your app doesn't do this for you:

```sh
( umask 077; python3 -c 'import secrets; print(secrets.token_urlsafe(32), end="")' > feed-password )   # for the app
./paybox_feed.py add myapp@myhost "$(sha256sum < feed-password | cut -d' ' -f1)" "personal finance"
./paybox_feed.py list             # who has access, since when, last used
./paybox_feed.py revoke myapp@myhost
```

Use a random password, not one you remember: a plain sha256 only protects long random ones. Logins expire after a
year; `add` again renews them. Delete `feed-password` once the app has it.

**Read the data.** `POST /login` with `{"password": "..."}` (JSON or form) returns `{"token": "..."}`, valid for
24 hours; log in again on a 401. `GET /paybox/transactions` with `Authorization: Bearer <token>` returns a JSON array
with everything stored, newest first:

| field | |
|---|---|
| `id` | PayBox's confirmation number, or `noref-<hash>` without one; the same on every read |
| `ts` | date and time, ISO 8601 with time zone |
| `direction` | `send` or `receive` |
| `amount`, `currency` | positive number; `ILS` |
| `counterparty` | the other person, or the group's name |
| `memo` | the note, or null |
| `status` | always null (the history shows none) |
| `kind` | `person`, `group` or `other` |
| `funding` | how it was paid as PayBox shows it (card with its last 4 digits, PayBox balance), null for received payments |

An error is an HTTP error code, never an empty list.

## License

MIT, see [LICENSE](LICENSE).
