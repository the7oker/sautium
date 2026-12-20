-- 126 — RELAY-VOUCHER-1 (2026-12-20, B-460): the relay vouchers this node
-- signed, so that no more peer relays hold a live one of its key than a
-- relay's count lets carry it. The same DDL as 001_initial.sql's block, for
-- nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.

CREATE TABLE IF NOT EXISTS relay_vouchers (
    client_key BYTEA NOT NULL CHECK (octet_length(client_key) = 32),
    relay_key BYTEA NOT NULL CHECK (octet_length(relay_key) = 32),
    until TIMESTAMPTZ NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535),
    PRIMARY KEY (client_key, relay_key)
);

-- The relays held at the last recruiting pass, kept since phase D for "known
-- relays first": the table above is that fact over a voucher's life.
DELETE FROM user_settings WHERE key = 'p2p.relay_pubkeys';
