-- 117 — AUTH-LOWS-1 (2026-12-13): the same DDL as 001_initial.sql's block,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.
--
-- sign_in_link_codes: the sign-in links paired browsers made, by digest, in
-- a record of their own (device_auth._record). In pairing_codes, every open
-- of Add a device pushed one of the host's older codes out, and those were
-- then told as guesses (B-427). The links made before this delta stay in
-- pairing_codes, where they age out under the host's keep.

CREATE TABLE IF NOT EXISTS sign_in_link_codes (
    digest BYTEA PRIMARY KEY,
    seq BIGINT GENERATED ALWAYS AS IDENTITY
);
