-- 105 — AB-5b (2026-12-11): the live sitting of that day met a filter HQPlayer
-- built in silence for 153 s; the comparison ended, and with no mark left
-- every later one met it again. A comparison's speed play now waits a build
-- out as a benchmark point does, and past the limit keeps the answer here.
-- Idempotent.

-- A start HQPlayer was silent in past a comparison's bound (AB-5b,
-- 2026-12-11) — its speed play's, the benchmark's build limit, or its
-- timing play's first frame: the answer a benchmark point's 'slow_start'
-- is, at the same key, asked outside any run — a comparison has none. Read
-- beside the points (hqp_load.headroom's `refused`, priors' `heavy`), so
-- the filter is not asked again at this key. build_end as a point's: how
-- that silence ended, once the comparison saw it (NULL: a Stop came first).
CREATE TABLE IF NOT EXISTS hqp_ab_slow_starts (
    id BIGSERIAL PRIMARY KEY,
    hqp_endpoint_id INTEGER NOT NULL REFERENCES hqp_endpoints(id) ON DELETE CASCADE,
    hqp_engine TEXT NOT NULL,
    cuda hqp_cuda,
    mode TEXT NOT NULL,
    matrix_profile TEXT,
    convolution BOOLEAN NOT NULL,
    rate_hz INTEGER NOT NULL,
    filter TEXT NOT NULL,
    shaper TEXT NOT NULL,
    src_rate INTEGER NOT NULL,
    src_channels SMALLINT NOT NULL,
    build_end hqp_build_end,
    build_s REAL,
    at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_hqp_ab_slow_starts_key
    ON hqp_ab_slow_starts(hqp_endpoint_id, src_rate, rate_hz);
