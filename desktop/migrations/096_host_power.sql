-- 096 — MORE-BUILD-1 (2026-12-08, B-302): the same DDL as 001_initial.sql's
-- host_requests and analysis_pace blocks, for nodes that ran the earlier
-- files. Idempotent: a no-op on the schema 001 just created. Two changes, one
-- delta (the design session's answer Q7, 2026-12-08):
--
-- host_verb 'power': the host agent's read of the power supply — a Raspberry
-- Pi 5's negotiated current, /proc/device-tree/chosen/power, which Docker
-- masks in every container. Added before anything else and used by nothing
-- in this file: a value added in a transaction cannot be used in it.
--
-- analysis_pace.share: the CPUs the background's model work ran on. A weak
-- supply narrows that share to one CPU (B-302 (a)), and a pace measured there
-- would pull the good supply's estimate under the same (device, cores): the
-- key takes the share. Rows kept before it take the share's width today —
-- half the cores, at least one, where the models run on the CPU; the cores
-- elsewhere. A pace forgets past ten hours of audio (WINDOW_AUDIO_SECONDS), so
-- a row measured under the team this release changes (a CPU profile's team is
-- now the share's width, MORE-BUILD-1 Q9) settles within ten hours analysed
-- under it. Where the platform hands no affinity on (the launcher on Windows
-- and macOS, B-294) the share is every core, which this SQL cannot tell: such
-- a row is keyed under a width that node never reads again, and its estimate
-- starts from the reference until its first batches.

ALTER TYPE host_verb ADD VALUE IF NOT EXISTS 'power';

ALTER TABLE analysis_pace ADD COLUMN IF NOT EXISTS share SMALLINT;
UPDATE analysis_pace SET share = CASE WHEN device = 'cpu' THEN GREATEST(1, cores / 2) ELSE cores END
 WHERE share IS NULL;
ALTER TABLE analysis_pace ALTER COLUMN share SET NOT NULL;

DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint c
          JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
         WHERE c.conrelid = 'analysis_pace'::regclass AND c.contype = 'p' AND a.attname = 'share') THEN
        ALTER TABLE analysis_pace DROP CONSTRAINT IF EXISTS analysis_pace_pkey;
        ALTER TABLE analysis_pace ADD CONSTRAINT analysis_pace_pkey PRIMARY KEY (pass, device, cores, share);
    END IF;
END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'analysis_pace'::regclass
                      AND conname = 'chk_analysis_pace' AND pg_get_constraintdef(oid) LIKE '%share%') THEN
        ALTER TABLE analysis_pace DROP CONSTRAINT IF EXISTS chk_analysis_pace;
        ALTER TABLE analysis_pace ADD CONSTRAINT chk_analysis_pace CHECK (cores > 0 AND share > 0 AND batches > 0
                                                                          AND audio_seconds > 0 AND wall_seconds >= 0);
    END IF;
END $$;
