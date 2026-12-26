-- Which disc of its album a file is on, where its own tags are not the word:
-- two discs in two folders whose tags both say disc 1, or in one folder under
-- two album tags, or two discs of the same songs (canon.card_names.disc_numbers).
ALTER TABLE media_files ADD COLUMN IF NOT EXISTS disc SMALLINT;
ALTER TABLE hqp_library_files ADD COLUMN IF NOT EXISTS disc SMALLINT;

-- What MusicBrainz tells one release group of a name from another by: a card's
-- name on a node with no dump (canon.card_names). An answer kept from before
-- says nothing of it (NULL, not ''), and is asked nothing anew for it.
ALTER TABLE mbws_release_groups ADD COLUMN IF NOT EXISTS comment TEXT;

-- An album is found by its files' own tags too (sql_queries.TypedAlbum): their
-- key stored, as tags.name_key is, for a trigram index asks each file it finds
-- again, word by word. Each ADD COLUMN rewrites its table once.
ALTER TABLE media_files ADD COLUMN IF NOT EXISTS album_key TEXT GENERATED ALWAYS AS (public.compare_key(raw_album)) STORED;
ALTER TABLE hqp_library_files ADD COLUMN IF NOT EXISTS album_key TEXT GENERATED ALWAYS AS (public.compare_key(raw_album)) STORED;
CREATE INDEX IF NOT EXISTS idx_media_files_album_key_trgm ON media_files USING gin (album_key gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_hqp_library_files_album_key_trgm ON hqp_library_files USING gin (album_key gin_trgm_ops);
