-- 131 — PHOTO-FREE-2 (2026-12-22, B-560): artist photos without Deezer. What
-- an artist wears is a photo the owner set, a picture in his own folders or
-- one from Wikimedia Commons, by one order (artist_photo_choices); the list
-- of Commons' pictures, the pictures a scan saw and what the owner refused
-- beside it. The same DDL as 001_initial.sql's blocks, for nodes that ran the
-- earlier files. Idempotent: a no-op on the schema 001 just created. The
-- tables of before (122, 129: artist_photo_bindings, artist_photo_picks) are
-- counted and dropped by db_migrate's data step photo_free_v1.

-- What an artist wears in his round place (PHOTO-FREE-2, 2026-12-22, B-560;
-- backend/artist_photo.py). Local only: the pictures are the owner's or
-- their authors' — never synced, sealed, carried, shared or seeded; the
-- owner's backup holds them.
--
-- The sources, in the order they are worn: a photo the owner set by hand, a
-- picture in his own folders, Wikimedia Commons. The enum's order IS that
-- order (artist_photo_choices sorts by it).
DO $$ BEGIN
    CREATE TYPE artist_photo_source AS ENUM ('owner', 'folder', 'commons');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- The published list of artist pictures on Wikimedia Commons, whole
-- (backend/commons.py; the file's format: desktop/commons_list.py): whose
-- picture, by whom, under what licence. `url` NULL: the public domain.
CREATE TABLE IF NOT EXISTS commons_licences (
    id   SMALLINT PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    url  TEXT
);
CREATE TABLE IF NOT EXISTS commons_pictures (
    mbid       UUID PRIMARY KEY,        -- the MusicBrainz artist
    file       TEXT NOT NULL,           -- the file's name on Commons, its whole address
    licence_id SMALLINT NOT NULL REFERENCES commons_licences(id),
    credit     TEXT,                    -- whom to credit; NULL: nobody asks to be
    title      TEXT,                    -- NULL: the file's name
    gone       BOOLEAN NOT NULL DEFAULT FALSE,  -- Wikimedia answered that it has no such file
    CONSTRAINT commons_pictures_file UNIQUE (mbid, file)
);

-- The pictures a scan saw in the library's folders (backend/folder_pictures.py),
-- by their stored path, but those every player reads as an album's sleeve
-- (cover.*, folder.*, front.*). `cover_id`: its picture, read when a page
-- first shows the artist it is of; NULL until then and once the file changed.
CREATE TABLE IF NOT EXISTS library_pictures (
    path       TEXT PRIMARY KEY,
    bytes      BIGINT NOT NULL,
    mtime_ns   BIGINT NOT NULL,
    cover_id   UUID REFERENCES covers(id) ON DELETE SET NULL,
    unreadable BOOLEAN NOT NULL DEFAULT FALSE   -- no picture this node decodes, as the file is now
);

-- Every picture an artist may wear. One of his folders is derived again
-- whenever the library's word comes; `place` ranks several from one source.
-- A picture from Commons cannot be here without its row in the list — the
-- credit it is shown with — and goes with that row.
CREATE TABLE IF NOT EXISTS artist_photos (
    artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    source    artist_photo_source NOT NULL,
    place     SMALLINT NOT NULL DEFAULT 0,
    cover_id  UUID REFERENCES covers(id) ON DELETE CASCADE,
    path      TEXT REFERENCES library_pictures(path) ON DELETE CASCADE,
    mbid      UUID,
    file      TEXT,
    PRIMARY KEY (artist_id, source, place),
    CONSTRAINT artist_photos_of_source CHECK (CASE source
        WHEN 'folder'  THEN path IS NOT NULL AND cover_id IS NULL AND mbid IS NULL AND file IS NULL
        WHEN 'commons' THEN path IS NULL AND cover_id IS NOT NULL AND mbid IS NOT NULL AND file IS NOT NULL
        ELSE path IS NULL AND cover_id IS NOT NULL AND mbid IS NULL AND file IS NULL END),
    CONSTRAINT artist_photos_credited FOREIGN KEY (mbid, file)
        REFERENCES commons_pictures (mbid, file) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_artist_photos_path ON artist_photos(path) WHERE path IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_artist_photos_credit ON artist_photos(mbid, file) WHERE file IS NOT NULL;

-- "Not this photo": the picture the owner refused for an artist, named — one
-- of his folders by its bytes (covers.id is their hash, so it stays refused
-- wherever the file goes), one from Commons by its file — so another may be
-- worn, and a file put in its place may too.
CREATE TABLE IF NOT EXISTS artist_photo_refusals (
    artist_id  UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    cover_id   UUID,
    file       TEXT,
    refused_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT artist_photo_refusals_one CHECK ((cover_id IS NULL) <> (file IS NULL)),
    CONSTRAINT artist_photo_refusals_once UNIQUE NULLS NOT DISTINCT (artist_id, cover_id, file)
);

-- The one order of what an artist may wear, the refused left out: the first
-- row by (source, place) is his photo. `cover_id` NULL: a picture of his
-- folders not read yet. One that is a sleeve of his is none: the same bytes
-- as a cover of a file of his, or its likeness, 10 of the perceptual hash's 64
-- bits or fewer apart (of 379 pictures in a real library one sleeve lay at 0
-- and no photo nearer than 14) — asked of the covers as they are known now,
-- which are read when an album is first shown.
CREATE OR REPLACE VIEW artist_photo_choices AS
    SELECT p.artist_id, p.source, p.place, COALESCE(p.cover_id, lp.cover_id) AS cover_id,
           p.path, p.mbid, p.file
      FROM artist_photos p
      LEFT JOIN library_pictures lp ON lp.path = p.path
     WHERE lp.unreadable IS NOT TRUE
       AND NOT EXISTS (SELECT 1 FROM artist_photo_refusals r
                        WHERE r.artist_id = p.artist_id
                          AND (r.file = p.file OR (r.cover_id = lp.cover_id)))
       AND NOT (p.source = 'folder' AND EXISTS (
               SELECT 1
                 FROM (SELECT track_id FROM track_artists WHERE artist_id = p.artist_id
                       UNION
                       SELECT track_id FROM track_credits WHERE artist_id = p.artist_id) his
                 JOIN media_files mf ON mf.track_id = his.track_id
                 JOIN covers sleeve ON sleeve.id = mf.cover_id
                 JOIN covers picture ON picture.id = lp.cover_id
                WHERE sleeve.id = picture.id
                   OR bit_count((sleeve.perceptual_hash # picture.perceptual_hash)::bit(64)) <= 10));
