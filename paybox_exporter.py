#!/usr/bin/env python3
"""Read the payment history of the PayBox app (com.payboxapp) over adb into the local PostgreSQL db `paybox`.

Flow: open PayBox if needed -> History tab -> scroll the list, opening each new payment's detail screen for its
confirmation number, time, note and payment method -> close PayBox. Everything is parsed from `uiautomator dump`.

It only ever reads. The detail screen has a "cancel transfer" button, so every tap goes through tap(), which
checks the screen it was planned on is still the one in front and refuses the buttons' part of the screen.

Incremental: stops after --stop-after known payments in a row, unless the previous run didn't finish (then it
looks at the whole list, opening only what's missing). Exit codes: 0 done, 75 phone in use or gone (try later),
76 PayBox wants a login, 1 anything else.
"""
import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

PKG = 'com.payboxapp'
HISTORY = 'UserTransactionsActivity'
TZ = ZoneInfo('Asia/Jerusalem')
STATE = Path(__file__).with_name('.state.json')
CONFIRMATION, WHEN, NOTE, METHOD = 'מספר אישור', 'תאריך ושעה', 'הערה', 'אופן התשלום'


class Busy(Exception):
    """PayBox isn't in front any more (phone in use, locked) or the phone left adb."""


class NeedsLogin(Exception):
    pass


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


# ---------------------------------------------------------------- phone

def adb(*args):
    try:
        r = subprocess.run(['adb', *args], capture_output=True, text=True, timeout=40)
    except subprocess.TimeoutExpired:
        raise Busy('adb timed out')
    if r.returncode != 0:
        raise Busy(f'adb {args[0]} failed: {(r.stderr or r.stdout).strip()[:200]}')
    return r.stdout


def front():
    m = re.search(r'mCurrentFocus=Window\{\S+ \S+ ([^}\s]+)', adb('shell', 'dumpsys', 'window'))
    return m.group(1) if m else ''


def dump():
    for _ in range(8):
        out = adb('exec-out', 'uiautomator', 'dump', '/dev/tty')
        end = out.rfind('</hierarchy>')
        if end > 0:
            root = ET.fromstring(out[out.find('<'):end + 12])
            pkg = next((n.get('package') for n in root.iter('node') if n.get('package')), None)
            if pkg != PKG:
                raise Busy(f'{pkg} is in front')
            return root
        time.sleep(0.7)  # fails while the screen animates
    raise RuntimeError(f'uiautomator dump failed: {out[-200:]!r}')


def rid(n):
    return n.get('resource-id', '').rpartition('/')[2]


def find(root, name):
    return next((n for n in root.iter('node') if rid(n) == name), None)


def bounds(n):
    return tuple(map(int, re.findall(r'\d+', n.get('bounds'))))


def text(n):
    # drop the invisible direction marks and no-break spaces the app puts around names and numbers
    return re.sub(r'\s+', ' ', re.sub('[\u200e\u200f\u202a-\u202e\u2066-\u2069]', '', n.get('text', ''))).strip() \
        if n is not None else ''


def is_detail(r):
    return find(r, 'transaction_header_close') is not None


def is_list(r):
    return find(r, 'transactions_fragment_rv') is not None and not is_detail(r)


def tap(x, y, activity=HISTORY, limit=2300):
    """Tap, if `activity` is in front. Below `limit` lie the detail screen's share/cancel buttons."""
    if y >= limit:
        raise RuntimeError(f'refusing to tap at y={y}')
    now = front()
    if not now.startswith(PKG + '/') or activity not in now:
        raise Busy(f'{now or "nothing"} is in front')
    adb('shell', 'input', 'tap', str(x), str(y))


def wait_for(pred, what, timeout=10):
    t0 = time.time()
    while True:
        r = dump()
        if pred(r):
            return r
        if time.time() - t0 > timeout:
            raise RuntimeError(f'timed out waiting for {what} in {front()}')


# ---------------------------------------------------------------- list

def parse_amount(s):
    m = re.search(r'\d[\d,]*(?:\.\d+)?', s)
    return float(m.group().replace(',', '')) if m else None


def rows_of(r):
    """The complete rows on screen, top to bottom."""
    rv = find(r, 'transactions_fragment_rv')
    if rv is None:
        return []
    _, _, _, bottom = bounds(rv)
    out = []
    for item in rv:
        date, desc, amount, div = (find(item, 'tran_item_' + k) for k in ('date', 'desc', 'amount', 'divider'))
        if any(x is None for x in (date, desc, amount, div)) or bounds(div)[3] > bottom:
            continue
        x0, y0, x1, y1 = bounds(date)
        out.append({'date': text(date), 'title': text(desc), 'amount_text': amount.get('content-desc', ''),
                    'h': y1 - y0, 'at': (600, sum(bounds(desc)[1::2]) // 2),
                    'raw': [{k: v for k, v in n.attrib.items() if v and v != 'false' and k in
                             ('resource-id', 'text', 'content-desc', 'bounds')} for n in item.iter('node')]})
    full = max((o['h'] for o in out), default=0)
    return [o for o in out if o['h'] == full]  # the top row may be cut off


def key(row):
    return row['date'], row['title'], row['amount_text']


def scroll_rows(r):
    """Yield each row once. The caller must be back on the list before asking for the next one."""
    prev = []
    while True:
        rows = rows_of(r)
        keys = [key(x) for x in rows]
        # rows still visible from the previous screen: the longest suffix of it that starts this one
        overlap = next((n for n in range(min(len(prev), len(keys)), 0, -1) if prev[-n:] == keys[:n]), 0)
        if prev and not overlap:
            raise RuntimeError('lost the position in the list')
        yield from rows[overlap:]
        prev = keys
        for attempt in range(3):  # the list loads older payments when its end is reached
            if HISTORY not in front():
                raise Busy('PayBox history is not in front')
            if len(rows) > 2:
                y0, y1 = rows[-2]['at'][1], rows[0]['at'][1]  # keeps two rows of the old screen
                steps = [y0 + (y1 - y0) * i // 4 for i in range(1, 5)]
                adb('shell', '; '.join([f'input motionevent DOWN 600 {y0}']
                                       + [f'input motionevent MOVE 600 {y}' for y in steps]
                                       + ['sleep 0.4', f'input motionevent MOVE 600 {y1}',
                                          f'input motionevent UP 600 {y1}']))
            time.sleep(0.6 + attempt)
            r = wait_for(is_list, 'the list', 6)
            if [key(x) for x in rows_of(r)] != keys:
                break
        else:
            return


# ---------------------------------------------------------------- detail screen

def parse_detail(r):
    fields, names, values = {}, [], []
    for n in r.iter('node'):
        if rid(n) == 'transaction_param_name':
            names.append((bounds(n), text(n)))
        elif rid(n) == 'transaction_param_value':
            values.append((bounds(n), text(n)))
    for (_, y0, _, y1), name in names:  # name and value share a line
        mid = (y0 + y1) / 2
        fields[name] = next((v for (_, a, _, b), v in values if a <= mid <= b), '')
    amount = find(r, 'transaction_amount')
    return {'title': text(find(r, 'transaction_header')), 'fields': fields,
            'amount_text': amount.get('content-desc', '') if amount is not None else ''}


def close_detail(r):
    for _ in range(3):
        x = find(r, 'transaction_header_close')
        if x is None:
            return
        x0, y0, x1, y1 = bounds(x)
        tap((x0 + x1) // 2, (y0 + y1) // 2)
        time.sleep(0.8)
        r = dump()
    if is_detail(r):
        raise RuntimeError('could not close the detail screen')


def open_detail(row):
    tap(*row['at'])
    time.sleep(0.8)
    r = wait_for(is_detail, 'the detail screen')
    try:
        t0 = time.time()
        while CONFIRMATION not in (d := parse_detail(r))['fields'] and time.time() - t0 < 6:
            r = dump()
        if (d['title'], d['amount_text']) != (row['title'], row['amount_text']):
            raise RuntimeError(f"opened the wrong payment: {d['title']!r}, wanted {row['title']!r}")
    finally:
        close_detail(r)
    when = d['fields'].get(WHEN, '')
    m, dm = re.search(r'\d\d:\d\d', when), re.search(r'\d\d/\d\d/\d{4}', when)
    d['tx_at'] = datetime.strptime(f'{dm.group()} {m.group()}', '%d/%m/%Y %H:%M').replace(tzinfo=TZ) if m and dm else None
    if dm and dm.group().replace('/', '.') != row['date']:
        raise RuntimeError(f"opened the wrong payment: dated {dm.group()}, wanted {row['date']}")
    d['ref'] = d['fields'].get(CONFIRMATION) or 'noref-' + hashlib.sha256(
        '|'.join([*key(row), when, d['fields'].get(NOTE, '')]).encode()).hexdigest()[:20]
    return d


def counterparty(title):
    m = re.match(r'העברה [למ](קבוצת )?(.+)', title)
    return (m.group(2).strip(), 'group' if m.group(1) else 'person') if m else (title, 'other')


# ---------------------------------------------------------------- database

def known(cur, row, claimed):
    """The stored ref of a list row, without opening it: only if exactly one payment not matched yet fits."""
    cur.execute("""select ref from transactions where title = %s and tx_date = %s and amount = %s and direction = %s
                   and not (ref = any(%s))""", (row['title'], tx_date(row), parse_amount(row['amount_text']),
                                                direction(row), list(claimed)))
    refs = cur.fetchall()
    return refs[0][0] if len(refs) == 1 else None


def tx_date(row):
    return datetime.strptime(row['date'], '%d.%m.%Y').date()


def direction(row):
    return 'sent' if '-' in row['amount_text'] else 'received'


def save(cur, row, d):
    who, kind = counterparty(row['title'])
    cur.execute("""insert into transactions (ref, title, counterparty, kind, direction, amount, note, method, tx_date,
                       tx_at, list_row, detail) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                   on conflict (ref) do update set title = excluded.title, counterparty = excluded.counterparty,
                       kind = excluded.kind, direction = excluded.direction, amount = excluded.amount,
                       note = excluded.note, method = excluded.method, tx_date = excluded.tx_date,
                       tx_at = excluded.tx_at, list_row = excluded.list_row, detail = excluded.detail,
                       last_seen_at = now()
                   returning xmax = 0""",
                (d['ref'], row['title'], who, kind, direction(row), parse_amount(row['amount_text']),
                 d['fields'].get(NOTE) or None, d['fields'].get(METHOD) or None, tx_date(row), d['tx_at'],
                 json.dumps(row['raw'], ensure_ascii=False), json.dumps(d['fields'], ensure_ascii=False)))
    return cur.fetchone()[0]


# ---------------------------------------------------------------- run

def open_history():
    if not front().startswith(PKG + '/'):
        log('opening PayBox')
        adb('shell', 'monkey', '-p', PKG, '-c', 'android.intent.category.LAUNCHER', '1')
        time.sleep(4)
    for _ in range(12):
        r = dump()
        if is_detail(r):
            close_detail(r)
        elif is_list(r):
            return scroll_to_top(r)
        else:
            # the History tab of the bottom bar; it is where the detail screen has its buttons, so only by label
            tab = next((n for n in r.iter('node') if n.get('text') == 'היסטוריה'), None)
            if tab is not None:
                x0, y0, x1, y1 = bounds(tab)
                tap((x0 + x1) // 2, (y0 + y1) // 2, activity='', limit=10**6)
            elif any(n.get('password') == 'true' for n in r.iter('node')):
                raise NeedsLogin()
        time.sleep(1.5)
    raise NeedsLogin(f'no way to the history from {front()}: {sorted({text(n) for n in r.iter("node")} - {""})[:15]}')


def scroll_to_top(r):
    for _ in range(60):
        before = [key(x) for x in rows_of(r)]
        if HISTORY not in front():
            raise Busy('PayBox history is not in front')
        adb('shell', 'input', 'swipe', '600', '900', '600', '2100', '150')
        time.sleep(1)
        r = wait_for(is_list, 'the list', 6)
        if [key(x) for x in rows_of(r)] == before:
            return r
    raise RuntimeError('could not get to the top of the list')


def run(a, cur):
    try:
        resume = json.loads(STATE.read_text()).get('unfinished', False)
    except (FileNotFoundError, ValueError):
        resume = False
    if resume:
        log('the previous run did not finish: looking at the whole list')
    STATE.write_text(json.dumps({'unfinished': True}))
    claimed, new, seen, streak = set(), 0, 0, 0
    for row in scroll_rows(open_history()):
        seen += 1
        ref = known(cur, row, claimed)
        inserted = False
        if ref:
            cur.execute('update transactions set last_seen_at = now() where ref = %s', (ref,))
        else:
            d = open_detail(row)
            ref, inserted = d['ref'], save(cur, row, d)
        claimed.add(ref)
        new += inserted
        streak = 0 if inserted else streak + 1
        log(f"  {'NEW ' if inserted else 'seen'} {row['date']} {row['amount_text']:>10} {row['title']}")
        if a.max and seen >= a.max:
            log(f'stopping at --max {a.max}')
            return  # stays "unfinished"
        if a.stop_after and streak >= a.stop_after and not resume:
            break
    STATE.write_text(json.dumps({'unfinished': False, 'last_finished': datetime.now(TZ).isoformat(timespec='seconds')}))
    total = cur.execute('select count(*) from transactions').fetchone()[0]
    log(f'done: {new} new, {seen} looked at, {total} stored')


def main():
    import psycopg
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--stop-after', type=int, default=3, help='known payments in a row that end a run (0: whole list)')
    ap.add_argument('--max', type=int, help='look at no more than this many payments (testing)')
    ap.add_argument('--keep-open', action='store_true', help="don't close PayBox at the end")
    a = ap.parse_args()
    code = 0
    with psycopg.connect('dbname=paybox', autocommit=True) as conn, conn.cursor() as cur:
        try:
            run(a, cur)
        except Busy as e:
            log(f'stopped: {e}; the next run continues')
            return 75
        except NeedsLogin as e:
            log(f'PayBox wants a login or shows an unknown screen {e}')
            code = 76
        if not a.keep_open:
            ours = front().startswith(PKG + '/')
            adb('shell', 'am', 'force-stop', PKG)
            if ours:  # else whatever lay under PayBox stays in front, e.g. an invisible Play Store screen
                adb('shell', 'input', 'keyevent', 'KEYCODE_HOME')
            log('closed PayBox')
    return code


if __name__ == '__main__':
    sys.exit(main())
