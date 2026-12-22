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

MIT, see [LICENSE](LICENSE).
