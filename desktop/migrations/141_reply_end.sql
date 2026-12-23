-- 141 — ASSIST-1 (2026-12-23): how an assistant's reply ended, the same DDL as
-- 001_initial.sql's blocks, for nodes that ran the earlier files. Idempotent:
-- a no-op on the schema 001 just created. A constant default: no rewrite.

DO $$ BEGIN
    CREATE TYPE reply_end AS ENUM ('whole', 'cut', 'declined', 'empty', 'failed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = 'public' AND table_name = 'chat_messages'
                     AND column_name = 'ended') THEN
        ALTER TABLE chat_messages ADD COLUMN ended reply_end NOT NULL DEFAULT 'whole';

        -- The replies kept before that tell their own end: a sign-out's words
        -- (routers/chat.SIGNED_OUT_REPLY), an empty row, and an error in the
        -- one form the router wrote it in — a line after the sign, and its
        -- link. A reply no such mark tells stays whole.
        UPDATE chat_messages m SET ended = told.ended
          FROM (SELECT id, CASE
                    WHEN content = 'Sign out › All other devices ended this reply. Ask again.'
                        THEN 'failed'::reply_end
                    WHEN content LIKE E'%\n\n— Sign out › All other devices ended this reply. Ask again.'
                        THEN 'cut'::reply_end
                    WHEN blocks_data IS NOT NULL OR tracks_data IS NOT NULL THEN NULL
                    WHEN content !~ '\S' THEN 'empty'::reply_end
                    WHEN content ~ E'^⚠️ [^\n]*(\n\n\\[[^]\n]+\\]\\(https?://[^)\n]+\\))?$'
                        THEN 'failed'::reply_end
                END AS ended
                FROM chat_messages WHERE role = 'assistant') told
         WHERE m.id = told.id AND told.ended IS NOT NULL;
    END IF;
END $$;
