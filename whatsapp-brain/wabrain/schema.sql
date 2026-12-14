-- whatsapp-brain schema. Applied by wabrain.db.migrate into one schema (default: public).
-- Reads go through the wabrain_reader role, which gets SELECT and nothing else (wabrain/db.py).

create table if not exists approved_chats (
    chat_id text primary key,                 -- a group id ending in @g.us
    label   text not null
);

create table if not exists messages (
    msg_id      text primary key,             -- WAHA payload.id, the idempotency key
    chat_id     text not null,
    sender_id   text,                         -- payload.participant for a group; null when WAHA did not send one
    sender_name text,                         -- as delivered (payload._data.notifyName), never rewritten
    from_me     boolean not null,
    body        text not null,                -- as delivered; empty for a media message without a caption
    has_media   boolean not null default false,
    ts_raw      double precision not null,    -- payload.timestamp exactly as delivered (seconds)
    sent_at     timestamptz not null,         -- the same instant, stored in UTC; the owner's zone is applied at read time
    stored_at   timestamptz not null default now(),
    source      text not null check (source in ('webhook', 'backfill')),
    tsv         tsvector generated always as (to_tsvector('simple', coalesce(body, ''))) stored
);
create index if not exists messages_tsv_gin on messages using gin (tsv);
create index if not exists messages_chat_time on messages (chat_id, sent_at);

create table if not exists session_state (
    session       text primary key,
    status        text not null,              -- WORKING, FAILED, STOPPED, STARTING, SCAN_QR_CODE ...
    status_at     timestamptz not null,       -- when WAHA said the status changed
    last_event_at timestamptz not null        -- the last time anything arrived for this session
);

create table if not exists session_events (
    id      bigserial primary key,
    session text not null,
    status  text not null,
    at      timestamptz not null,
    seen_at timestamptz not null default now()
);

-- One row per stretch of time the data may be incomplete. Open until the back-fill has finished.
create table if not exists gaps (
    id                bigserial primary key,
    session           text not null,
    started_at        timestamptz not null,
    reason            text not null,
    reconnected_at    timestamptz,
    backfill_started_at timestamptz,
    backfilled_at     timestamptz,
    fetched           integer,
    inserted          integer,
    duplicates        integer,
    last_error        text
);
create unique index if not exists gaps_one_open on gaps (session) where backfilled_at is null;
