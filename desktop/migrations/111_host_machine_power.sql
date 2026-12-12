-- 111 — PI-POWER-1 (2026-12-11, B-361): the same DDL as 001_initial.sql's
-- host_verb, for nodes that ran the earlier files. Idempotent: a no-op on the
-- schema 001 just created.
--
-- host_verb 'reboot', 'poweroff', 'stop': More › This machine's Restart,
-- Turn off and Stop Sautium. The node stops its playback where it is kept,
-- the host agent stops the node within each container's grace, then asks
-- logind for the machine's act — or, for Stop Sautium, leaves the machine on
-- for a person to power by hand (scripts/host_agent.park_and_go). Used by
-- nothing in this file: a value added in a transaction cannot be used in it.

ALTER TYPE host_verb ADD VALUE IF NOT EXISTS 'reboot';
ALTER TYPE host_verb ADD VALUE IF NOT EXISTS 'poweroff';
ALTER TYPE host_verb ADD VALUE IF NOT EXISTS 'stop';
