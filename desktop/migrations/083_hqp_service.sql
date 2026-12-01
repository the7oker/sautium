-- 083 — HQP-SERVICE-1 (2026-12-01): the same DDL as 001_initial.sql's block,
-- for nodes that ran the earlier files. Idempotent: a no-op on the schema 001
-- just created.
--
-- host_verb: the host agent's verbs for HQPlayer on this machine — a look
-- (`hqplayer`), the acts on the one unit the host recorded (start, stop,
-- restart) and its settings written to its files (`hqplayer-set`, asked by
-- names of their own). Each keeps its last request and answer in
-- host_requests, its report what the host sees of HQPlayer.

ALTER TYPE host_verb ADD VALUE IF NOT EXISTS 'hqplayer';
ALTER TYPE host_verb ADD VALUE IF NOT EXISTS 'hqplayer-start';
ALTER TYPE host_verb ADD VALUE IF NOT EXISTS 'hqplayer-stop';
ALTER TYPE host_verb ADD VALUE IF NOT EXISTS 'hqplayer-restart';
ALTER TYPE host_verb ADD VALUE IF NOT EXISTS 'hqplayer-set';
