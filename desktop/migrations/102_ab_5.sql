-- 102 — AB-5 (2026-12-10): Find my filter is blind — each step plays the
-- one to beat and a candidate as A and B, in an order drawn per step. A
-- duel's names stay by role (first_name the one to beat, second_name the
-- candidate), so every reader of an answer reads it as before; second_first
-- says the candidate was heard first. FALSE on every earlier row, when the
-- one to beat always played first, and in the pair. Idempotent.

ALTER TABLE hqp_ab_duels ADD COLUMN IF NOT EXISTS second_first BOOLEAN NOT NULL DEFAULT FALSE;

-- The filter whose SetFilter is going out, on the row before it is sent: a
-- sitting that died between the send and its answer puts its own filter
-- back over it (hqp_ab._put_row_back), the first set of a sitting included.
ALTER TABLE hqp_ab_sittings ADD COLUMN IF NOT EXISTS sending TEXT;
