create table transactions (
    ref           text primary key,              -- PayBox's confirmation number; 'noref-<hash>' if it shows none
    title         text not null,                 -- the list row's text
    counterparty  text not null,                 -- title without "transfer to/from (group)"
    kind          text not null,                 -- person | group | other
    direction     text not null,                 -- sent | received
    amount        numeric(14,2) not null,
    currency      text not null default 'ILS',
    note          text,
    method        text,                          -- paid with / paid into, as shown (card + last 4, PayBox balance, ...)
    tx_date       date not null,                 -- the date in the list
    tx_at         timestamptz,                   -- date and time from the detail screen
    list_row      jsonb not null,
    detail        jsonb not null,
    created_at    timestamptz not null default now(),
    last_seen_at  timestamptz not null default now()
);
create index transactions_tx_at_idx on transactions (tx_at);
comment on table transactions is 'PayBox payments read from the app''s history (paybox_exporter.py)';
