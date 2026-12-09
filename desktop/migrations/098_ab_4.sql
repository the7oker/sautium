-- 098 — AB-4 (2026-12-09): Compare by ear stops blocking. A stopped
-- HQPlayer at Auto may compare at an output rate the person chooses, which
-- the sitting sets and puts back (its row keeps both, for a put-back after a
-- crash; refused twice alike, the notice says so: refused_rate); "Start
-- again" marks the sitting from which the context's earlier answers are no
-- longer read, as hints neither. Idempotent.

ALTER TABLE hqp_ab_sittings ADD COLUMN IF NOT EXISTS set_rate SMALLINT;
ALTER TABLE hqp_ab_sittings ADD COLUMN IF NOT EXISTS before_rate SMALLINT;
ALTER TABLE hqp_ab_sittings ADD COLUMN IF NOT EXISTS fresh BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE hqp_ab_sittings ADD COLUMN IF NOT EXISTS refused_rate BOOLEAN NOT NULL DEFAULT FALSE;
