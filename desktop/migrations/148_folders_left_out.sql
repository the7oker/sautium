-- 148: SCAN-ORDER-1 (2026-12-27, B-589, B-698): a folder no scan went into is
-- a row of library_left_out, `folder` its parent and `name` its own: one the
-- system does not open to the node, one that was gone when its turn came, one
-- whose listing failed, a link to a folder. The values of 001_initial.sql's
-- left_out_reason, in its order, for nodes that ran the earlier files.
-- Idempotent: a no-op on the schema 001 just created. Nothing here uses the
-- values: one that ADD VALUE makes cannot be used in its own transaction.
ALTER TYPE left_out_reason ADD VALUE IF NOT EXISTS 'folder_closed' BEFORE 'no_title';
ALTER TYPE left_out_reason ADD VALUE IF NOT EXISTS 'folder_gone' BEFORE 'no_title';
ALTER TYPE left_out_reason ADD VALUE IF NOT EXISTS 'folder_failed' BEFORE 'no_title';
ALTER TYPE left_out_reason ADD VALUE IF NOT EXISTS 'folder_link' BEFORE 'no_title';
