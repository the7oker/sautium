-- Sautium - Full Schema (Canonical + Physical entities)
-- ============================================================

-- Extensions
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS fuzzystrmatch;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS unaccent;

-- IMMUTABLE unaccent wrapper (pins the dictionary) so it can back an expression
-- index — bridges ASCII-tagged names to MB's accented canonical in canon matching
-- ('Tomas Dvorak' → 'Tomáš Dvořák'). See canon.match._unaccent_gids.
-- Function and dictionary are schema-qualified because PostgreSQL 17 builds
-- functional indexes under a restricted search_path (pg_catalog only); an
-- unqualified unaccent()/'unaccent' dictionary then fails to resolve at index
-- build time even though the extension lives in public. Qualifying keeps the
-- body inlinable (a SET search_path clause would disable inlining). PG15/16
-- tolerated the unqualified form; PG17 does not.
CREATE OR REPLACE FUNCTION f_unaccent(text) RETURNS text
  LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT AS
$$ SELECT lower(public.unaccent('public.unaccent'::regdictionary, $1)) $$;

-- The key two spellings of a genre or a tag are compared by, in every script
-- (KEY-SCRIPT-1, B-546; 132_compare_key.sql): the same answer as Python's
-- backend/compare_key.py, which holds its source — sql() there writes these
-- lines (tests/test_compare_key.py). genres.name_key and tags.name_key are
-- stored under it and do not follow a change of the body: a delta that states
-- it anew also rewrites the two columns (ALTER COLUMN … SET EXPRESSION).
CREATE OR REPLACE FUNCTION compare_key(text) RETURNS text
  LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT AS
$$ SELECT coalesce(nullif(btrim(regexp_replace(regexp_replace(normalize(
    replace(replace(replace(translate(regexp_replace(regexp_replace(regexp_replace(
    normalize(casefold(normalize(regexp_replace(regexp_replace($1 COLLATE "C",
    '[\u00AD\u034F\u061C\u115F-\u1160\u17B4-\u17B5\u180B-\u180F\u200B-\u200F\u202A-\u202E\u2060-\u206F'
    '\u3164\uFE00-\uFE0F\uFEFF\uFFA0\U000E0000-\U000E0FFF]+', '', 'g'),
    '[\u1C89\uA7CB-\uA7CC\uA7DA\uA7DC\U00010D50-\U00010D65\U00010EFD-\U00010EFF\U000113CE-\U000113D0'
    '\U00011F41-\U00011F42\U0001612F\U0001CCD6-\U0001CCF9\U0001E030-\U0001E06D\U0001E4EC-\U0001E4EE'
    '\U0001E5EF\u2120\u2122]+', ' ', 'g'),
    NFKC) COLLATE "pg_unicode_fast"), NFKD) COLLATE "C",
    '[\u0591-\u05BD\u05BF\u05C1-\u05C2\u05C4-\u05C5\u05C7\u0610-\u061A\u0640\u064B-\u065F\u0670\u06D6-'
    '\u06DC\u06DF-\u06E4\u06E7-\u06E8\u06EA-\u06ED]+', '', 'g'),
    '([a-z\u0131\u00E6\u0153\u00F8\u0111\u0142\u0127\u0167\u00FE\u00F0\u014B\u0259\u025B\u0254\u0251'
    '\u03B1-\u03C9])[\u0300-\u036F]+', '\1', 'g'),
    '\u0435\u0308+', chr(1077), 'g'),
    'ıøđłħŧðŋ', 'iodlhtdn'), 'æ', 'ae'), 'œ', 'oe'), 'þ', 'th'),
    NFC) COLLATE "C",
    '[\u0001-\u002F\u003A-\u0040\u005B-\u0060\u007B-\u00A9\u00AB-\u00B1\u00B4\u00B6-\u00B8\u00BB\u00BF'
    '\u00D7\u00F7\u02B9\u02BB-\u02BD\u02C2-\u02C5\u02D2-\u02DF\u02E5-\u02EB\u02ED\u02EF-\u02FF\u0375'
    '\u037E\u0384-\u0385\u0387\u03F6\u0482\u055A-\u055F\u0589-\u058F\u05BE\u05C0\u05C3\u05C6\u05F3-'
    '\u060F\u061B-\u061F\u066A-\u066D\u06D4\u06DD-\u06DE\u06E9\u06FD-\u06FE\u0700-\u070F\u07F6-\u07F9'
    '\u07FE-\u07FF\u0830-\u083E\u085E\u0888\u0890-\u0891\u08E2\u0964-\u0965\u0970\u09F2-\u09F3\u09FA-'
    '\u09FB\u09FD\u0A76\u0AF0-\u0AF1\u0B70\u0BF3-\u0BFA\u0C77\u0C7F\u0C84\u0D4F\u0D79\u0DF4\u0E3F\u0E4F'
    '\u0E5A-\u0E5B\u0F01-\u0F17\u0F1A-\u0F1F\u0F34\u0F36\u0F38\u0F3A-\u0F3D\u0F85\u0FBE-\u0FC5\u0FC7-'
    '\u0FDA\u104A-\u104F\u109E-\u109F\u10FB\u1360-\u1368\u1390-\u1399\u1400\u166D-\u166E\u1680\u169B-'
    '\u169C\u16EB-\u16ED\u1735-\u1736\u17D4-\u17D6\u17D8-\u17DB\u1800-\u180A\u1940-\u1945\u19DE-\u19FF'
    '\u1A1E-\u1A1F\u1AA0-\u1AA6\u1AA8-\u1AAD\u1B5A-\u1B6A\u1B74-\u1B7E\u1BFC-\u1BFF\u1C3B-\u1C3F\u1C7E-'
    '\u1C7F\u1CC0-\u1CC7\u1CD3\u1FBD\u1FBF-\u1FC1\u1FCD-\u1FCF\u1FDD-\u1FDF\u1FED-\u1FEF\u1FFD-\u205F'
    '\u207A-\u207E\u208A-\u208E\u20A0-\u20C0\u2100-\u2101\u2103-\u2106\u2108-\u2109\u2114\u2116-\u2118'
    '\u211E-\u2123\u2125\u2127\u2129\u212E\u213A-\u213B\u2140-\u2144\u214A-\u214D\u214F\u218A-\u244A'
    '\u249C-\u24E9\u2500-\u2775\u2794-\u2BFF\u2CE5-\u2CEA\u2CF9-\u2CFC\u2CFE-\u2CFF\u2D70\u2E00-\u2E2E'
    '\u2E30-\u3004\u3008-\u3020\u3030\u3036-\u3037\u303D-\u303F\u309B-\u309C\u30A0\u30FB\u3190-\u3191'
    '\u3196-\u319F\u31C0-\u31E3\u3200-\u321E\u322A-\u3247\u3250\u3260-\u327F\u328A-\u32B0\u32C0-\u33FF'
    '\u4DC0-\u4DFF\uA490-\uA4C6\uA4FE-\uA4FF\uA60D-\uA60F\uA673\uA67E\uA6F2-\uA716\uA720-\uA721\uA789-'
    '\uA78A\uA78C\uA828-\uA82B\uA836-\uA839\uA874-\uA877\uA8CE-\uA8CF\uA8F8-\uA8FA\uA8FC\uA92E-\uA92F'
    '\uA95F\uA9C1-\uA9CD\uA9DE-\uA9DF\uAA5C-\uAA5F\uAA77-\uAA79\uAADE-\uAADF\uAAF0-\uAAF1\uAB5B\uAB6A-'
    '\uAB6B\uABEB\uE000-\uF8FF\uFB29\uFBB2-\uFBC2\uFD3E-\uFD4F\uFDCF\uFDFC-\uFE19\uFE30-\uFE6B\uFF01-'
    '\uFF0F\uFF1A-\uFF20\uFF3B-\uFF40\uFF5B-\uFF65\uFFE0-\uFFFD\U00010100-\U00010102\U00010137-'
    '\U0001013F\U00010179-\U00010189\U0001018C-\U000101FC\U0001039F\U000103D0\U0001056F\U00010857'
    '\U00010877-\U00010878\U0001091F\U0001093F\U00010A50-\U00010A58\U00010A7F\U00010AC8\U00010AF0-'
    '\U00010AF6\U00010B39-\U00010B3F\U00010B99-\U00010B9C\U00010EAD\U00010F55-\U00010F59\U00010F86-'
    '\U00010F89\U00011047-\U0001104D\U000110BB-\U000110C1\U000110CD\U00011140-\U00011143\U00011174-'
    '\U00011175\U000111C5-\U000111C8\U000111CD\U000111DB\U000111DD-\U000111DF\U00011238-\U0001123D'
    '\U000112A9\U0001144B-\U0001144F\U0001145A-\U0001145D\U000114C6\U000115C1-\U000115D7\U00011641-'
    '\U00011643\U00011660-\U0001166C\U000116B9\U0001173C-\U0001173F\U0001183B\U00011944-\U00011946'
    '\U000119E2\U00011A3F-\U00011A46\U00011A9A-\U00011A9C\U00011A9E-\U00011AA2\U00011C41-\U00011C45'
    '\U00011C70-\U00011C71\U00011EF7-\U00011EF8\U00011FD5-\U00011FFF\U00012470-\U00012474\U00012FF1-'
    '\U00012FF2\U00013430-\U00013438\U00016A6E-\U00016A6F\U00016AF5\U00016B37-\U00016B3F\U00016B44-'
    '\U00016B45\U00016E97-\U00016E9A\U00016FE2\U0001BC9C\U0001BC9F-\U0001BCA3\U0001CF50-\U0001D164'
    '\U0001D16A-\U0001D16C\U0001D173-\U0001D17A\U0001D183-\U0001D184\U0001D18C-\U0001D1A9\U0001D1AE-'
    '\U0001D241\U0001D245\U0001D300-\U0001D356\U0001D6C1\U0001D6DB\U0001D6FB\U0001D715\U0001D735'
    '\U0001D74F\U0001D76F\U0001D789\U0001D7A9\U0001D7C3\U0001D800-\U0001D9FF\U0001DA37-\U0001DA3A'
    '\U0001DA6D-\U0001DA74\U0001DA76-\U0001DA83\U0001DA85-\U0001DA8B\U0001E14F\U0001E2FF\U0001E95E-'
    '\U0001E95F\U0001ECAC\U0001ECB0\U0001ED2E\U0001EEF0-\U0001F0F5\U0001F10D-\U0001FBCA\U000F0000-'
    '\U0010FFFD]+', ' ', 'g'),
    '(^| )[ \u0300-\u036F]*', ' ', 'g'), ' '), ''),
  btrim(regexp_replace(normalize(regexp_replace(regexp_replace($1 COLLATE "C",
    '[\u00AD\u034F\u061C\u115F-\u1160\u17B4-\u17B5\u180B-\u180F\u200B-\u200F\u202A-\u202E\u2060-\u206F'
    '\u3164\uFE00-\uFE0F\uFEFF\uFFA0\U000E0000-\U000E0FFF]+', '', 'g'),
    '[\u1C89\uA7CB-\uA7CC\uA7DA\uA7DC\U00010D50-\U00010D65\U00010EFD-\U00010EFF\U000113CE-\U000113D0'
    '\U00011F41-\U00011F42\U0001612F\U0001CCD6-\U0001CCF9\U0001E030-\U0001E06D\U0001E4EC-\U0001E4EE'
    '\U0001E5EF\u2120\u2122]+', ' ', 'g'),
    NFKC) COLLATE "C",
    '[\s\u0085\u00A0\u1680\u2000-\u200A\u2028\u2029\u202F\u205F\u3000\u001C-\u001F]+', ' ', 'g'), ' ')) $$;

-- ============================================================
-- Enum types (created before referencing tables)
-- ============================================================

DO $$ BEGIN
    CREATE TYPE artist_gender AS ENUM ('unknown', 'female', 'male', 'mixed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE artist_vocalist AS ENUM ('unknown', 'vocal', 'instrumental');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE session_origin AS ENUM ('album', 'track', 'radio', 'mix');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE listen_source AS ENUM ('sautium', 'lastfm', 'listenbrainz');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- A ListenBrainz export's state, as ListenBrainz names it (GET /1/export/{id})
DO $$ BEGIN
    CREATE TYPE listenbrainz_export_state AS ENUM ('waiting', 'in_progress', 'completed', 'failed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- The AI canon's confidence in a pick, and what became of a name it did not
-- decide (ai_artist_abstentions); `refused`: a pick the owner said the name
-- is not (AI-CANON-UNSURE-1)
DO $$ BEGIN
    CREATE TYPE ai_conf AS ENUM ('high', 'med', 'low');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE ai_abstention AS ENUM ('skip', 'unsure', 'guard', 'binding', 'refused');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
-- Who decided an AI canon verdict: a run (`model`), or the owner applying a
-- pick of the AI screen's "Not sure" list (`owner`, AI-CANON-UNSURE-1)
DO $$ BEGIN
    CREATE TYPE ai_decider AS ENUM ('model', 'owner');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Why the album residue tier left an owned album unbound (album_residue_asked)
DO $$ BEGIN
    CREATE TYPE album_residue_reason AS ENUM ('no_candidate', 'no_fit', 'weak_content', 'titled_group',
                                              'comp_partial', 'near_tie', 'unconfirmed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE artist_type AS ENUM ('unknown', 'solo', 'band', 'collaboration', 'orchestra', 'other');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE verification_status AS ENUM ('unverified', 'suspicious', 'verified_band', 'verified_split', 'verified_collab');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- How an MBID was matched (artist_mbids / albums.musicbrainz_id), ascending
-- confidence. MB-verified only — Last.fm is out of the MBID contour.
-- NULL = no MBID assigned.
DO $$ BEGIN
    CREATE TYPE mb_match_confidence AS ENUM ('phantom', 'name_fuzzy', 'alias_exact', 'name_exact', 'overlap_verified', 'positional', 'ai', 'user');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE credit_role AS ENUM ('primary', 'featured', 'member');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- A track's credits beyond its performers (track_credits): its own enum, so
-- no reader of track_artists — the engagement gate among them — sees one.
DO $$ BEGIN
    CREATE TYPE track_credit_role AS ENUM ('composer');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE track_credit_source AS ENUM ('tag', 'mb');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE musical_key AS ENUM ('C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE musical_mode AS ENUM ('major', 'minor');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE audio_file_format AS ENUM ('FLAC', 'APE', 'WAV', 'AIFF', 'WV', 'TTA', 'DSF', 'DFF', 'MP3', 'OGG', 'M4A');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Where an album variant's files live: on this node's disk, or in the library
-- of the HQPlayer the node drives (a disk on an HQPlayer Embedded box, a share
-- it mounts) — a copy this node holds no bytes of.
DO $$ BEGIN
    CREATE TYPE variant_location AS ENUM ('local', 'hqplayer');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- HQPlayer's CUDA offload ('full' = filters and convolution on the GPU,
-- 'convolution' = only convolution), where a DSP sample came from, how a
-- benchmark run ended ('interrupted' = the process died mid-run), and how
-- one of its points did ('unstarted' = HQPlayer still building it past the
-- run's build limit, answering all through, once a setting that started
-- earlier in the run started again: this host does not get it going;
-- 'slow_start' = silent past that limit: no start within it — between
-- rate families a build can take hours, and a long build and a stopped
-- HQPlayer answer alike: nothing).
DO $$ BEGIN
    CREATE TYPE hqp_cuda AS ENUM ('off', 'full', 'convolution');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE hqp_sample_source AS ENUM ('listen', 'benchmark', 'sitting');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE hqp_bench_outcome AS ENUM ('done', 'cancelled', 'failed', 'interrupted');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE hqp_point_result AS ENUM ('measured', 'unsettled', 'dropout', 'refused',
                                          'unstarted', 'slow_start', 'implied', 'failed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- How a slow start's silence ended, once the node saw it (BENCH-GUARD-1,
-- 2026-11-25): 'answered' = HQPlayer came out of the build by itself;
-- 'ended' = it did not — it went away or was restarted while it prepared
-- the point (the kernel ending it for memory, or a person out of the
-- build): too heavy here.
DO $$ BEGIN
    CREATE TYPE hqp_build_end AS ENUM ('answered', 'ended');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE cover_source_type AS ENUM ('external', 'embedded', 'sentinel');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE metadata_entity_type AS ENUM ('artist', 'album', 'track', 'genre');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE metadata_kind AS ENUM ('bio', 'info', 'stats', 'lyrics', 'description', 'reask');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE fetch_status AS ENUM ('success', 'error', 'not_found');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE chat_role AS ENUM ('user', 'assistant');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE reply_end AS ENUM ('whole', 'cut', 'declined', 'empty', 'failed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE message_direction AS ENUM ('in', 'out');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE gear_category AS ENUM ('headphones', 'iems', 'dac', 'amp', 'player',
        'streamer', 'power', 'cable', 'speakers', 'power_amp', 'preamp', 'integrated_amp',
        'turntable', 'cartridge', 'phono_stage');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE gear_polarity AS ENUM ('praise', 'criticism');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE spec_value_type AS ENUM ('number', 'string', 'enum', 'boolean');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- ============================================================
-- Embedding models (shared metadata)
-- ============================================================

CREATE TABLE IF NOT EXISTS embedding_models (
    id UUID PRIMARY KEY,
    name VARCHAR(100) NOT NULL UNIQUE,
    description TEXT,
    dimension INTEGER NOT NULL,
    -- CLAP's learned temperature, exp(logit_scale_a): the factor of the
    -- zero-shot softmax. Set with the model's labels (zero_shot_labels);
    -- NULL for a model no labels ship for.
    logit_scale DOUBLE PRECISION,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- ============================================================
-- Canonical entities (UUID PKs, shareable across users)
-- ============================================================

CREATE TABLE IF NOT EXISTS artists (
    id UUID PRIMARY KEY,
    name VARCHAR(500) NOT NULL UNIQUE,
    artist_type artist_type DEFAULT 'unknown',
    gender artist_gender DEFAULT 'unknown',  -- MusicBrainz's word (a Person's gender, a group's singers' voice), else bio_gender's (apply_mb_artist_facts)
    bio_gender artist_gender,               -- read off the Last.fm bio (bio_gender_reading); never travels; NULL: none, or a group's voice is held
    carried_gender artist_gender,           -- MusicBrainz's word a seed or a share carried from its exporter (seed_export), until this node's own; NULL: none
    is_vocalist artist_vocalist DEFAULT 'unknown',
    verification_status verification_status DEFAULT 'unverified',
    raw_name VARCHAR(500),
    name_latin TEXT,                        -- Latin transliteration of name for cross-script fuzzy search (Phase 0a); TEXT not VARCHAR(500) — transliteration can exceed the source length (CJK→romaji expands ~1.4x)
    -- MB identity lives in artist_mbids (1:N — name-UUID may conflate namesakes)
    last_album_sync TIMESTAMPTZ,            -- freshness gate for new-album discovery
    last_mb_sync TIMESTAMPTZ,              -- freshness gate for MB canonicalization pass
    last_similar_sync TIMESTAMPTZ,         -- freshness gate for Last.fm similar-artists backfill (incl. out-of-catalog phantoms)
    lastfm_mbid UUID,                      -- MB artist Last.fm treats as canonical for this name; disambiguates namesakes (gates photo/similar to the matching artist_mbids row)
    -- The credit-head canon's last abstention on this name, as the digest of
    -- what it was asked with (canon.phantom.canonize_engaged_credit_heads):
    -- asked again only when that changes.
    credit_head_asked TEXT,
    -- The revision of the reading rule the name_latin backfill last read this
    -- row under (transliterate.LATIN_RULE_REV) — a name with no Latin reading
    -- keeps name_latin NULL and is read once; and the alternate-readings
    -- backfill's (transliterate.ALT_FORMS_REV) for artist_name_aliases.
    latin_read_rev SMALLINT,
    alias_read_rev SMALLINT,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS albums (
    id UUID PRIMARY KEY,
    title VARCHAR(500) NOT NULL,
    title_latin TEXT,                       -- Latin transliteration of title for cross-script fuzzy search (Phase 0a); TEXT not VARCHAR(500) — transliteration can exceed the source length
    latin_read_rev SMALLINT,                -- the name_latin backfill's reading rule this row was last read under (artists.latin_read_rev)
    release_year INTEGER,
    label VARCHAR(200),
    catalog_number VARCHAR(100),
    total_tracks INTEGER,
    musicbrainz_id UUID,                    -- MusicBrainz release-GROUP MBID (canonical album)
    mb_match_confidence mb_match_confidence, -- how musicbrainz_id was matched (NULL = none)
    cover_url TEXT,                         -- external cover (Cover Art Archive) for phantom albums with no local files
    user_rating NUMERIC(3, 2) CHECK (user_rating >= 0 AND user_rating <= 5),
    -- The album's kind (SINGLES-1, B-400): an artist's loose tracks, the
    -- groups the folder rule would title by a folder that names no album —
    -- one album per artist (uuid_utils.loose_album_uuid), whose id holds no
    -- title. An input of the id as the title is: a rule that recomputes an
    -- album's id from its row takes it. It is no release, so no tier of the
    -- canon gives it a group (chk_albums_loose_ungrouped).
    loose BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_albums_loose_ungrouped CHECK (NOT loose OR musicbrainz_id IS NULL)
);

CREATE TABLE IF NOT EXISTS tracks (
    id UUID PRIMARY KEY,
    title VARCHAR(500) NOT NULL,
    title_latin TEXT,                       -- Latin transliteration of title for cross-script fuzzy search (Phase 0a); TEXT not VARCHAR(500) — transliteration can exceed the source length
    latin_read_rev SMALLINT,                -- the name_latin backfill's reading rule this row was last read under (artists.latin_read_rev)
    -- The place of this title among the positions of one tracklist that
    -- carry it (CANON-TRACKS-1 §2): an input of the id as the title is
    -- (uuid_utils.track_uuid — the k-th is `song:…#k`), so a rule that
    -- recomputes an id from the row (the identity re-normalization, an
    -- artist's rename) keeps two movements titled alike apart.
    occurrence SMALLINT NOT NULL DEFAULT 1 CHECK (occurrence >= 1),
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- name_key: the name's words in any script (compare_key), run together — the
-- key a Last.fm tag names a genre by ("nu-jazz" is "Nu Jazz", "musique
-- concrete" is "Musique concrète"; tags.name_key) — stored so the genre page
-- and the artist's chips find a genre's tags by an index, not by a function
-- over every tag (109_tag_name_key.sql, UI-READS-1).
CREATE TABLE IF NOT EXISTS genres (
    id UUID PRIMARY KEY,
    name VARCHAR(100) NOT NULL UNIQUE,
    name_key TEXT GENERATED ALWAYS AS (replace(public.compare_key(name), ' ', '')) STORED,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS tags (
    id UUID PRIMARY KEY,
    name VARCHAR(100) NOT NULL UNIQUE,
    name_key TEXT GENERATED ALWAYS AS (replace(public.compare_key(name), ' ', '')) STORED,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_tag_name_not_empty CHECK (LENGTH(TRIM(name)) > 0)
);

-- ============================================================
-- Association tables (canonical)
-- ============================================================

-- Both credit keys put role second: readers probe (track|album, role), and a
-- role behind artist_id is costed by PostgreSQL 18 as a skip scan over the
-- artists (022_credit_key_order.sql).
CREATE TABLE IF NOT EXISTS track_artists (
    track_id UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    role credit_role DEFAULT 'primary',
    -- Who says a featured credit of an owned track (136_track_artist_source.sql,
    -- TAG-CREDITS-2): 'mb' MusicBrainz's credit of a recording its files are
    -- bound to or of a slot it holds, 'tag' only a file's own artist tag or the
    -- "(feat. X)" of its title. Set on the rows credits.derive_featured writes, and on no other:
    -- NULL on a primary credit, and on the mint's, a share's and an earlier
    -- release's featured rows. A 'tag' row is this node's own knowledge: never
    -- in the share file or the seed.
    source track_credit_source,
    PRIMARY KEY (track_id, role, artist_id)
);

CREATE TABLE IF NOT EXISTS album_artists (
    album_id UUID NOT NULL REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    role credit_role DEFAULT 'primary',
    mbid UUID,  -- materialized MB artist MBID for THIS album (which namesake); NULL = MB unavailable
    PRIMARY KEY (album_id, role, artist_id)
);

CREATE TABLE IF NOT EXISTS artist_members (
    compound_artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    member_artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    role credit_role NOT NULL DEFAULT 'member',
    PRIMARY KEY (compound_artist_id, member_artist_id)
);

-- Who wrote the music, apart from who performs it (CREDITS-1, 2026-11-18): a
-- composer is a credit, never a track_artists role, so he engages nothing —
-- no similars, no slice, no announce fans out from him. A tag's credit is
-- what the file says (the floor); MusicBrainz's, from its work relations, is
-- the authority where it exists, and the tag's row stays beside it.
-- artist_id RESTRICTs: every DELETE FROM artists is a sweep or a merge, and
-- one that forgets this table fails instead of taking a credit silently.
CREATE TABLE IF NOT EXISTS track_credits (
    track_id UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    role track_credit_role NOT NULL,
    artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE RESTRICT ON UPDATE CASCADE,
    source track_credit_source NOT NULL,
    position SMALLINT NOT NULL,   -- the order the source names them in
    -- The name a 'tag' credit was derived from (written by the derive,
    -- credits._derive; COMPOSER-SORT-1, 2026-12-14): a derive keeps the
    -- credit's artist while the name it is written from stands, whatever the
    -- canon renamed or merged that artist into since — raw against raw, as a
    -- re-read keeps a file's links. NULL where no name was kept.
    written TEXT,
    PRIMARY KEY (track_id, role, artist_id, source)
);

-- What MusicBrainz credits an owned album to (ALBUM-CREDITS-1, B-278,
-- 2026-12-07): its release group's credit, name by name with the joins, and
-- the artist each name is here. A local derived fact (credits.
-- derive_album_credits; on a slice-fed node MusicBrainz's answer for the
-- group, never a slice's rows): no seal, no sync, not in the seed or the share.
-- It never names a file's identity — track_artists stays the reading's — and
-- an artist it names engages nothing, as a composer; it makes him owned
-- (ARTIST_OWNED) and lists the album on his page. Readers take the rows of the
-- album's current group (release_group = albums.musicbrainz_id): a derive
-- that raced a rebind wrote rows nobody reads, and the rebind's own event
-- writes the new group's. artist_id NULL: a special-purpose name (Various
-- Artists, [unknown] …), written as credited and naming no one. artist_id
-- RESTRICTs, as track_credits: every sweep and merge of artists names it.
CREATE TABLE IF NOT EXISTS album_credits (
    album_id UUID NOT NULL REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    release_group UUID NOT NULL,
    position SMALLINT NOT NULL,
    name TEXT NOT NULL,                    -- as credited
    join_phrase TEXT NOT NULL DEFAULT '',
    mbid UUID NOT NULL,                    -- MusicBrainz's artist: which namesake
    artist_id UUID REFERENCES artists(id) ON DELETE RESTRICT ON UPDATE CASCADE,
    PRIMARY KEY (album_id, position)
);
CREATE INDEX IF NOT EXISTS idx_album_credits_artist ON album_credits(artist_id)
    WHERE artist_id IS NOT NULL;

-- The tracks whose composer derive failed (credits._derive rolled back alone:
-- a race no lock covers): the next transaction that derives takes them with
-- its own, so no file row is touched to make them come again.
CREATE TABLE IF NOT EXISTS credits_due (
    track_id UUID PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    failed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- MB entities a name-derived Sautium artist maps to (1:N — the name-UUID
-- conflates namesakes/case-variants). mbid PK = one MB entity → one artist;
-- the inverse (one artist → many MBIDs) is the 1:N. Mostly MB-content-verified;
-- confidence='phantom' rows are name+genre-derived for out-of-catalog artists
-- (no owned tracks to verify) — re-verify before trusting over P2P.
CREATE TABLE IF NOT EXISTS artist_mbids (
    mbid UUID PRIMARY KEY,
    artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    confidence mb_match_confidence NOT NULL,
    name TEXT,    -- the MB-canonical name of THIS entity (denormalized per mbid): when one
                  -- name-derived Sautium artist maps to several MB entities (namesakes), this
                  -- is how to write each one; also gives dump-less / P2P nodes the spelling
                  -- without mb_artist. Auto-filled by fill_artist_mbid_meta().
    about TEXT,   -- namesake disambiguation caption: mb_artist comment, else type · area · year
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- The AI canon's verdicts (CANON-SYNC-1, 2026-12-02): a name the artist
-- layer read off a file's tag (canon.occurrence._ArtistReading) that its own
-- rules left with no fit or an undecided ambiguity, and the MB artist the AI
-- canon judged it names. The reading consults it there, and the settle puts
-- the files on that artist's name; nothing else names an artist from it.
-- Keyed by the name as read, so a change of the identity rule leaves it whole.
-- `decided_by`: a run's verdict, or the owner's Apply on a pick of the AI
-- screen's "Not sure" list (AI-CANON-UNSURE-1, 2026-12-19); its link is the
-- AI's ('ai') either way. Local only: no seal, no sync.
CREATE TABLE IF NOT EXISTS ai_artist_verdicts (
    name       TEXT PRIMARY KEY,
    mbid       UUID NOT NULL,
    mb_name    TEXT NOT NULL,   -- MusicBrainz's own name of it (a slice's row may differ)
    decided_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    decided_by ai_decider NOT NULL DEFAULT 'model'
);

-- The AI canon's memo of the names it did not decide (AI-CANON-2,
-- 2026-12-06): a name of its residue (keyed as ai_artist_verdicts is) the
-- model SKIPped, picked an artist the name guard refused, or picked at a
-- confidence the run did not apply (`unsure`: the artist in `mbid`, `conf`
-- its level — no run applies it: it waits on the AI screen's "Not sure" list
-- for the owner's Apply, AI-CANON-UNSURE-1), or picked an artist other than
-- the one the row is already linked to by another source (`binding`: held
-- for the owner's eye, never applied while the two disagree), or picked an
-- artist the owner said the name is not (`refused`, ai_artist_refusals). The
-- name is asked again only when `digest` — what the model would be shown of
-- it, under the mark of the MB rows — changes (canon.ai_canon._digest).
-- `approved_at`: the owner applied the pick — waiting, it lands at the run
-- MusicBrainz's answers wake whatever the digest; landed, the row stays as
-- what he applied (his Undo puts it back on the list). Derived and local: no
-- seal, no sync; a run's verdict on the name removes its row.
CREATE TABLE IF NOT EXISTS ai_artist_abstentions (
    name        TEXT PRIMARY KEY,
    digest      TEXT NOT NULL,
    kind        ai_abstention NOT NULL,
    conf        ai_conf NOT NULL,
    mbid        UUID,                 -- the pick of a guarded or unsure answer
    proposal    TEXT,                 -- the name the model proposed (no candidate), as it wrote it
    why         TEXT NOT NULL DEFAULT '',
    asked_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    approved_at TIMESTAMPTZ
);

-- The picks the owner said a residue name is not ("Not this one" on the AI
-- screen's "Not sure" list, AI-CANON-UNSURE-1, 2026-12-19): keyed by the name
-- and the pick, never by what the model was shown (a dump node's digest
-- holds the MB rows' mark), so a refused pick is never offered or applied
-- again, at any level. The model is told so (canon.ai_canon._item_text): a
-- refusal changes what it is shown of the name, and the name is asked again.
-- Local, no seal, no sync.
CREATE TABLE IF NOT EXISTS ai_artist_refusals (
    name       TEXT NOT NULL,
    mbid       UUID NOT NULL,
    refused_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- the asked_at of the memo row it took off the list: its Undo puts back
    -- that row alone, never one a run wrote since
    turned     TIMESTAMPTZ,
    PRIMARY KEY (name, mbid)
);

-- A name the AI canon proposed on a node fed by slices counts as one
-- MusicBrainz artist only once that name's own slice is here (a closed
-- world: every artist of the name): until then the name's slice is asked
-- (desktop/p2p/mb_slice_queries.pending_slice_names) and the residue artist
-- that proposed it waits; the slice's arrival wakes its run
-- (canon.ai_canon.wake_slices). Local, no seal, no sync.
CREATE TABLE IF NOT EXISTS ai_slice_asks (
    name_key  TEXT NOT NULL,      -- the slice's key (mb_slice_queries.name_key)
    artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    asked_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (name_key, artist_id)
);
CREATE INDEX IF NOT EXISTS idx_ai_slice_asks_artist ON ai_slice_asks(artist_id);

-- The artist layer's looser candidates of a name no MB artist bears
-- (canon.occurrence._ArtistReading._candidates: the probe variants' exact
-- hits and the trigram search), kept by the name as read under the mark of
-- the MB rows they were read from (mb_backend.MB_DATA_MARK_SQL): a dump load
-- or a slice import changes the mark and the name is read again. Derived and
-- local; a pass's end settle reads the same names every pass.
CREATE TABLE IF NOT EXISTS artist_loose_candidates (
    name      TEXT PRIMARY KEY,
    data_mark TEXT NOT NULL,
    gids      UUID[] NOT NULL
);

-- Denormalize the MB entity's name + disambiguation onto every artist_mbids row,
-- whatever canon tier inserted it (content / name_exact / split / phantom / ai) —
-- a single trigger so no insert site can forget it. Reads the local dump; on a
-- dump-less node it leaves the value the insert/sync supplied (the P2P-carried one).
CREATE OR REPLACE FUNCTION fill_artist_mbid_meta() RETURNS TRIGGER AS $$
DECLARE
    _name text; _comment text; _type int; _area text; _year int;
BEGIN
    SELECT m.name, m.comment, m.type, ar.name, m.begin_date_year
      INTO _name, _comment, _type, _area, _year
      FROM mb_artist m LEFT JOIN mb_area ar ON ar.id = m.area
     WHERE m.gid = NEW.mbid;
    IF FOUND THEN
        NEW.name  := _name;
        NEW.about := COALESCE(
            NULLIF(btrim(_comment), ''),
            NULLIF(concat_ws(' · ',
                CASE _type WHEN 1 THEN 'Person' WHEN 2 THEN 'Group' WHEN 3 THEN 'Other'
                           WHEN 4 THEN 'Character' WHEN 5 THEN 'Orchestra' WHEN 6 THEN 'Choir' END,
                _area, _year::text), ''));
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DO $$ BEGIN CREATE TRIGGER fill_artist_mbid_meta_trg
    BEFORE INSERT OR UPDATE OF mbid ON artist_mbids
    FOR EACH ROW EXECUTE FUNCTION fill_artist_mbid_meta();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- An MBID let go of — no row holds it any more (a binding withdrawn, a
-- collab split, a slice rebuild, its artist deleted, its row re-keyed to
-- another MBID) — may be the one a credit head's anchor was refused for: the
-- head keeps its digest (canon.phantom, "the same inputs meet the same
-- holder"), so every release moves this sequence, and the credit-head digest
-- reads its last value — every kept decision is asked again. A binding that
-- moves to another artist still holds its MBID and moves nothing. A sequence,
-- not a row the triggers update: no lock is taken inside the releasing
-- transaction, and a release between the canon's read and its write is seen
-- by the next read (BACKGROUND-COST-1).
CREATE SEQUENCE IF NOT EXISTS mbid_releases;

CREATE OR REPLACE FUNCTION credit_heads_ask_again() RETURNS trigger AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM released r
                WHERE NOT EXISTS (SELECT 1 FROM artist_mbids am WHERE am.mbid = r.mbid)) THEN
        PERFORM nextval('mbid_releases');
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_artist_mbids_released_del ON artist_mbids;
CREATE TRIGGER trg_artist_mbids_released_del
AFTER DELETE ON artist_mbids
REFERENCING OLD TABLE AS released
FOR EACH STATEMENT EXECUTE FUNCTION credit_heads_ask_again();

DROP TRIGGER IF EXISTS trg_artist_mbids_released_upd ON artist_mbids;
CREATE TRIGGER trg_artist_mbids_released_upd
AFTER UPDATE ON artist_mbids
REFERENCING OLD TABLE AS released
FOR EACH STATEMENT EXECUTE FUNCTION credit_heads_ask_again();

-- The numbers a title carries that tell one work or movement from another
-- (CANON-CLASSICAL-DESIGN §2.2), read from the raw title: 'c:<system>:<n>' a
-- catalogue number, 'n:<n>' a No., 'm:<n>' a movement numeral (a roman I.-XX.
-- after the start or a space, a colon, a comma or a dash; an arabic 1. only
-- after a colon, a comma or a dash — at the start it is a track number).
CREATE OR REPLACE FUNCTION title_numbers(t TEXT) RETURNS TEXT[]
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT coalesce(array_agg(DISTINCT x ORDER BY x), '{}') FROM (
        SELECT 'c:' || m[1] || ':' || m[2]
          FROM regexp_matches(lower(t), '\m(op|bwv|rv|kv|k|d|hob|hwv|wwv|woo)\.?\s*([0-9]+[a-z]?)', 'g') m
        UNION ALL
        SELECT 'n:' || m[1] FROM regexp_matches(lower(t), '\mno\.?\s*([0-9]+)', 'g') m
        UNION ALL
        SELECT 'm:' || array_position(ARRAY['i','ii','iii','iv','v','vi','vii','viii','ix','x','xi','xii',
                                            'xiii','xiv','xv','xvi','xvii','xviii','xix','xx'], m[1])
          FROM regexp_matches(lower(t), '(?:^|[\s:,\-–])([ivx]{1,5})\.(?:\s|$)', 'g') m
         WHERE m[1] = ANY(ARRAY['i','ii','iii','iv','v','vi','vii','viii','ix','x','xi','xii',
                                'xiii','xiv','xv','xvi','xvii','xviii','xix','xx'])
        UNION ALL
        SELECT 'm:' || m[1]::int FROM regexp_matches(lower(t), '(?:[:,]|\s[\-–])\s*([0-9]{1,2})\.(?:\s|$)', 'g') m
    ) q(x) $$;

-- Two titles disagree on their numbers (CANON-CLASSICAL-DESIGN §2.2): a
-- catalogue system both carry with no value in common (op 8 against rv 315 is
-- two systems, no disagreement); a No. on both where neither set holds the
-- other (No. 14 against No. 14 … No. 2 agrees); a movement numeral on both
-- with none in common.
CREATE OR REPLACE FUNCTION title_numbers_disagree(a TEXT[], b TEXT[]) RETURNS BOOLEAN
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT cardinality(a) > 0 AND cardinality(b) > 0 AND (
        EXISTS (SELECT 1 FROM (SELECT split_part(x, ':', 2) FROM unnest(a) x WHERE x LIKE 'c:%'
                               INTERSECT
                               SELECT split_part(y, ':', 2) FROM unnest(b) y WHERE y LIKE 'c:%') s(sys)
                 WHERE NOT EXISTS (SELECT 1 FROM unnest(a) x JOIN unnest(b) y ON y = x
                                    WHERE x LIKE 'c:' || s.sys || ':%'))
        OR (EXISTS (SELECT 1 FROM unnest(a) x WHERE x LIKE 'n:%')
            AND EXISTS (SELECT 1 FROM unnest(b) y WHERE y LIKE 'n:%')
            AND NOT (ARRAY(SELECT x FROM unnest(a) x WHERE x LIKE 'n:%') <@ b
                     OR ARRAY(SELECT y FROM unnest(b) y WHERE y LIKE 'n:%') <@ a))
        OR (EXISTS (SELECT 1 FROM unnest(a) x WHERE x LIKE 'm:%')
            AND EXISTS (SELECT 1 FROM unnest(b) y WHERE y LIKE 'm:%')
            AND NOT EXISTS (SELECT 1 FROM unnest(a) x JOIN unnest(b) y ON y = x WHERE x LIKE 'm:%'))) $$;

-- 1:N: our track (a song) → MB recordings it conflates (studio/live/remaster of
-- the same song). recording_mbid PK = one recording → one song; the inverse is
-- the 1:N. Per-file recording lives on media_files.recording_mbid (the concrete
-- performance for that file), aggregated here.
CREATE TABLE IF NOT EXISTS track_mbids (
    recording_mbid UUID PRIMARY KEY,
    track_id       UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    confidence     mb_match_confidence,
    -- the matcher's methodology that made the binding (record_sig.MATCHER_VERSION),
    -- signed with it: an imported row of an older one is replaced by a newer one
    matcher_version SMALLINT NOT NULL DEFAULT 1,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Genres live at ALBUM grain, not track: most albums are genre-homogeneous, so
-- per-track tags were ~8x bloat (a dup of the album genre on every track) with no
-- gain — artist/era genre evolution is already captured per-release by the album.
-- Real per-track multi-genre signal comes from audio (CLAP), not file tags.
--   source: 'filetag' (count = media-file occurrences of the tag in the album)
--         | 'mb'      (count = MusicBrainz release-group tag votes)
-- LOCAL-ONLY: albums don't sync over P2P (only tracks + artists do), so neither
-- do their genres — only genre entities + genre_descriptions propagate. Readers
-- dedup by genre_id across sources; ON UPDATE CASCADE carries genre-UUID rewrites
-- (normalize_genres renames) and album merges.
CREATE TABLE IF NOT EXISTS album_genres (
    album_id UUID NOT NULL REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    genre_id UUID NOT NULL REFERENCES genres(id) ON DELETE CASCADE ON UPDATE CASCADE,
    source   VARCHAR(20) NOT NULL,
    count    INTEGER,
    PRIMARY KEY (album_id, genre_id, source)
);

-- ============================================================
-- Physical entities (SERIAL PKs, per-user)
-- ============================================================

-- An HQPlayer whose own library this node holds as album variants, identified
-- by this row and not by its address (2026-09-28): a friend's streamer or the
-- Pi after a DHCP lease comes back at another host:port and is the same
-- library — the <LibraryGetHash/> the last complete sync saw recognises it.
CREATE TABLE IF NOT EXISTS hqp_endpoints (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,                     -- the owner's label; HQPlayer's own name at first sight
    host TEXT,                              -- the address last seen answering; NULL once another HQPlayer took it
    port INTEGER,
    product TEXT,                           -- <GetInfo product="…"/>
    hqp_name TEXT,                          -- <GetInfo name="…"/>
    library_hash TEXT,                      -- <LibraryGetHash/> the last COMPLETE sync saw; NULL = never imported, or an HQPlayer 5 (no hash in its protocol)
    -- the revision of what the sync reads of each file (hqp_library.LIBRARY_READ_REV):
    -- a library last read under an older one is read whole by its next sync
    library_read_rev SMALLINT NOT NULL DEFAULT 0,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_synced_at TIMESTAMPTZ,             -- the last COMPLETE sync; NULL = never imported
    hqp_version TEXT,                       -- <GetInfo version="…"/>: the product generation ("6", "5.17.3")
    hqp_engine TEXT,                        -- <GetInfo engine="…"/>: the build ("6.2.3") filter names and DSP costs hold for
    hqp_platform TEXT,                      -- <GetInfo platform="…"/>
    cuda hqp_cuda,                          -- CUDA offload: HQPlayer's settings.xml here, the owner's answer elsewhere; NULL = not known
    host_cpu TEXT,                          -- the machine it runs on — known only for an HQPlayer on this one
    host_cores SMALLINT,
    host_gpu TEXT,
    host_ram_gb REAL,
    CONSTRAINT chk_hqp_endpoints_address CHECK ((host IS NULL) = (port IS NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_hqp_endpoints_address ON hqp_endpoints(host, port) WHERE host IS NOT NULL;

-- What a DSP setting costs on an HQPlayer's host, measured (2026-10-02):
-- process_speed (processing speed over playback speed) from <Status/> — a
-- sample while the owner listens, and the benchmark's points. Settings are
-- kept by name (lists differ per mode and per build) with the build they
-- were measured on. Samples live 90 days; hqp_dsp_speed is the per-key
-- rollup the pickers badge from, refreshed by the writer of each sample.
CREATE TABLE IF NOT EXISTS hqp_benchmark_runs (
    id SERIAL PRIMARY KEY,
    hqp_endpoint_id INTEGER NOT NULL REFERENCES hqp_endpoints(id) ON DELETE CASCADE,
    hqp_engine TEXT NOT NULL,
    mode TEXT NOT NULL,                     -- the mode measured, by name
    started_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TIMESTAMPTZ,                -- NULL while it runs; NULL with no run going = the process died mid-run
    outcome hqp_bench_outcome,
    points_planned INTEGER NOT NULL,
    points_measured INTEGER NOT NULL DEFAULT 0,
    dropout_speed REAL,                     -- the fastest process_speed a point dropped out at; NULL = none did
    first_speed REAL,                       -- the owner's own setting, measured first ...
    last_speed REAL,                        -- ... and again last: the thermal drift check
    note TEXT,                              -- why it stopped short, and what could not be put back
    -- What the run puts back, as State indices: the mode HQPlayer was in, its
    -- selection there and its volume
    pre_mode INTEGER NOT NULL,
    pre_rate INTEGER NOT NULL,
    pre_filter INTEGER NOT NULL,            -- State filterNx
    pre_filter1x INTEGER NOT NULL,
    pre_shaper INTEGER NOT NULL,
    pre_matrix_profile TEXT,
    pre_volume REAL NOT NULL,
    mute_volume REAL,                       -- the level the run lowered HQPlayer to; NULL = it could not lower it
    -- The context it measured in: its points are covered in it only
    cuda hqp_cuda,
    matrix_profile TEXT,
    convolution BOOLEAN,
    -- The measured mode's own selection as the run found it, when the run
    -- switched HQPlayer to that mode (HQPlayer keeps one selection per
    -- mode); NULL = it measured the mode HQPlayer was in, pre_* holds it
    own_mode INTEGER,
    own_rate INTEGER,
    own_filter INTEGER,
    own_filter1x INTEGER,
    own_shaper INTEGER,
    -- The selection the run set last: an HQPlayer still on it is the run's
    -- mark like its lowered volume and its signals — in the mode the run
    -- measured too, read there only on an HQPlayer at rest
    -- (measured_unchecked_at) — and a run cut short is put back only while
    -- one remains (one that restarted under the run keeps its selection,
    -- maybe nothing else)
    last_rate INTEGER,
    last_filter INTEGER,
    last_filter1x INTEGER,
    last_shaper INTEGER,
    -- When the put-back of a run cut short was left to the owner — a
    -- person's DSP change, their switch away or another HQPlayer chosen, or
    -- a knob they set in HQPlayer's own window: HQPlayer was left on what
    -- the run set, and what of it still holds the run's test values is said
    -- until the person changed it all, or a new run opened its row (NULL
    -- again)
    left_at TIMESTAMPTZ,
    -- When HQPlayer went away under the run (it closed, reset or refused
    -- the connection as the restore tried it): the put-back owed goes whole
    -- once it answers again showing what it booted with — stopped, reading
    -- no other controller's entry — dated by `restored_at`, which the
    -- notice that says so stands on; `volume_left`: the level it came back
    -- at and was left at — the put-back raises only from the run's own
    -- level and lowers one louder than the owner's
    lost_at TIMESTAMPTZ,
    restored_at TIMESTAMPTZ,
    volume_left REAL,
    -- The URI the run handed HQPlayer for the owner's DSD file it measured:
    -- a lost run's put-back knows the run's own entry by it, never by the
    -- owner's newest DSD listen then; NULL = no DSD source, or a row from
    -- before it was kept (the newest listen is asked, as before)
    dsd_uri TEXT,
    -- When the put-back left the measured mode's own selection unchecked
    -- (HQPlayer busy, or not taking it back): State shows only the mode
    -- HQPlayer is in, and the mode is entered to read it only on an HQPlayer
    -- at rest — SetMode restarts its output. It is checked at HQPlayer's
    -- nearest rest (stopped, reading no other controller's entry) or at a
    -- new run's start (stopped by the run, on whatever entry), before that
    -- run reads the owner's selection; NULL once checked, or left as it is
    -- at the owner's word
    measured_unchecked_at TIMESTAMPTZ,
    -- When HQPlayer at rest did not let it be read (a SetMode refused or not
    -- shown, no State there, a selection or the way back refused, the lists
    -- of the mode it was found in not given): only a new run's start tries
    -- it again, or the owner leaves it as it is; NULL — busy so far, tried
    -- at HQPlayer's nearest rest — and NULL once checked or left
    measured_refused_at TIMESTAMPTZ,
    -- The return point of a check of the measured mode: the mode HQPlayer was
    -- found in when the check left it (the index SetMode takes) and that
    -- mode's selection by name, as HQPlayer lists it there, the rate in Hz.
    -- Written before the check's first SetMode; the next check or run start
    -- goes back there first. NULL once HQPlayer is back in that mode (the
    -- check's way back, a return, the owner's own switch), a person's
    -- change made HQPlayer theirs, or the owner left it as it is
    measured_from_mode INTEGER,
    measured_from_mode_name TEXT,
    measured_from_rate INTEGER,
    measured_from_filter TEXT,
    measured_from_filter1x TEXT,
    measured_from_shaper TEXT,
    -- When the return point was kept: the onset of the notice that HQPlayer
    -- stayed in the measured mode, its own — or HQPlayer at rest refusing
    -- it later, the newer; NULL with the point
    measured_from_at TIMESTAMPTZ,
    CONSTRAINT chk_hqp_benchmark_runs_finished CHECK ((finished_at IS NULL) = (outcome IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_hqp_benchmark_runs_endpoint
    ON hqp_benchmark_runs(hqp_endpoint_id, started_at DESC);

CREATE TABLE IF NOT EXISTS hqp_dsp_samples (
    id BIGSERIAL PRIMARY KEY,
    hqp_endpoint_id INTEGER NOT NULL REFERENCES hqp_endpoints(id) ON DELETE CASCADE,
    hqp_engine TEXT NOT NULL,
    cuda hqp_cuda,
    sampled_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    -- 'sitting': a comparison by ear's speed play (AB-3, 2026-12-08) — a
    -- benchmark point in all but its run, read wherever one is
    source hqp_sample_source NOT NULL,
    run_id INTEGER REFERENCES hqp_benchmark_runs(id) ON DELETE SET NULL,
    mode TEXT NOT NULL,                     -- <Status active_mode>: what ran, by name
    rate_out INTEGER NOT NULL,              -- <Status active_rate>, Hz
    filter TEXT NOT NULL,                   -- <Status active_filter>: the 1x or Nx one, whichever the source needs
    shaper TEXT NOT NULL,                   -- <Status active_shaper>: the modulator (SDM) or the dither (PCM)
    matrix_profile TEXT,                    -- NULL = none
    convolution BOOLEAN NOT NULL,
    adaptive BOOLEAN NOT NULL,
    src_rate INTEGER NOT NULL,              -- <Status><metadata samplerate>: what HQPlayer decodes
    src_bits SMALLINT,
    src_channels SMALLINT NOT NULL,
    src_sdm BOOLEAN NOT NULL,
    process_speed REAL NOT NULL,            -- a listen: one reading; a benchmark point: the p10 of its accepted readings
    input_fill REAL,                        -- -1 = HQPlayer reads a file it opened itself
    output_fill REAL,                       -- a benchmark point: the lowest seen
    dropout BOOLEAN,                        -- benchmark only: the output drained or playback stopped (speed = the one just before)
    settled BOOLEAN,                        -- benchmark only: FALSE = the readings never settled within 15 s, recorded anyway
    init_s REAL,                            -- benchmark only: Play until the position moved
    settle_s REAL,                          -- benchmark only: the position moving until the readings settled
    speed_lo REAL,                          -- benchmark only: the lowest and the highest of its readings
    speed_hi REAL,
    CONSTRAINT chk_hqp_dsp_samples_benchmark CHECK (
        source <> 'listen'
        OR (run_id IS NULL AND dropout IS NULL AND settled IS NULL
            AND init_s IS NULL AND settle_s IS NULL AND speed_lo IS NULL AND speed_hi IS NULL))
);
CREATE INDEX IF NOT EXISTS idx_hqp_dsp_samples_key
    ON hqp_dsp_samples(hqp_endpoint_id, hqp_engine, mode, rate_out, filter, shaper, src_rate);
CREATE INDEX IF NOT EXISTS idx_hqp_dsp_samples_sampled_at ON hqp_dsp_samples(sampled_at);

-- Each benchmark point by what was ASKED — the selected rate (0 = auto),
-- the filter and modulator by name, the source — and how it ended. A
-- repeat run skips what was asked before: a combination HQPlayer refuses,
-- or an adaptive rate that plays another one, never shows up as a sample
-- of the asked key. 'slow_start': HQPlayer answered nothing past the run's
-- build limit after its Play — never asked again on that engine, CUDA
-- state and mode; 'implied': a rung of a ladder never asked, a neighbour
-- answering for it, for the sheet (HQP-BENCH-63). A slow start's end, once
-- seen (BENCH-GUARD-1): `build_end` and `build_s`, the seconds from its Play
-- to that end — HQPlayer answering, or gone. Planning reads `result` alone;
-- the readers that show a point read 'ended' as "too heavy here".
CREATE TABLE IF NOT EXISTS hqp_benchmark_points (
    id BIGSERIAL PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES hqp_benchmark_runs(id) ON DELETE CASCADE,
    rate_hz INTEGER NOT NULL,
    filter TEXT NOT NULL,
    shaper TEXT NOT NULL,
    src_rate INTEGER NOT NULL,
    src_channels SMALLINT NOT NULL,
    result hqp_point_result NOT NULL,
    note TEXT,                              -- HQPlayer's refusal, or why it did not play
    sample_id BIGINT REFERENCES hqp_dsp_samples(id) ON DELETE SET NULL,
    at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    -- An implied rung (never asked: a neighbour on its ladder answers for
    -- it): the rate of that neighbour, and whether it keeps up — as this
    -- rung does (the neighbour above it keeps up) or does not (the one
    -- below it does not)
    implied_from INTEGER,
    implied_ok BOOLEAN,
    build_end hqp_build_end,
    build_s REAL,
    CONSTRAINT chk_hqp_benchmark_points_implied CHECK (
        (result::text = 'implied') = (implied_from IS NOT NULL AND implied_ok IS NOT NULL)),
    CONSTRAINT chk_hqp_benchmark_points_build_end CHECK (
        build_end IS NULL OR result::text = 'slow_start')
);
CREATE INDEX IF NOT EXISTS idx_hqp_benchmark_points_run ON hqp_benchmark_points(run_id);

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

CREATE TABLE IF NOT EXISTS hqp_dsp_speed (
    id SERIAL PRIMARY KEY,
    hqp_endpoint_id INTEGER NOT NULL REFERENCES hqp_endpoints(id) ON DELETE CASCADE,
    hqp_engine TEXT NOT NULL,
    cuda hqp_cuda,
    mode TEXT NOT NULL,
    rate_out INTEGER NOT NULL,
    filter TEXT NOT NULL,
    shaper TEXT NOT NULL,
    matrix_profile TEXT,
    convolution BOOLEAN NOT NULL,
    src_rate INTEGER NOT NULL,
    src_channels SMALLINT NOT NULL,
    n INTEGER NOT NULL,                     -- the samples since the key's newest benchmark point (all, without one)
    speed_p10 REAL NOT NULL,
    speed_median REAL NOT NULL,
    last_seen TIMESTAMPTZ NOT NULL,
    bench_at TIMESTAMPTZ,                   -- the newest benchmark point of the key, and what it saw
    bench_settled BOOLEAN,
    bench_init_s REAL,
    bench_settle_s REAL,
    bench_lo REAL,                          -- the newest benchmark point's lowest and highest reading
    bench_hi REAL,
    dropout BOOLEAN NOT NULL DEFAULT FALSE,
    CONSTRAINT uq_hqp_dsp_speed_key UNIQUE NULLS NOT DISTINCT
        (hqp_endpoint_id, hqp_engine, cuda, mode, rate_out, filter, shaper,
         matrix_profile, convolution, src_rate, src_channels)
);

-- Comparing filters by ear (AB-1, 2026-11-17): the person's own record of
-- what they picked — on this node, in the node backup (life data), never in
-- the sync, carry, the share export, the seed or a support bundle. A sitting
-- is kept under the three facts of the track it played (the mode, the slot
-- the source runs, a conversion across rate families) and the engine its
-- names belong to; a duel is one answer, in either form.
DO $$ BEGIN
    CREATE TYPE hqp_ab_form AS ENUM ('chain', 'pair');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE hqp_ab_mode AS ENUM ('pcm', 'sdm');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE hqp_ab_slot AS ENUM ('1x', 'nx');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE hqp_ab_axis AS ENUM ('phase', 'cutoff', 'ringing');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE hqp_ab_answer AS ENUM ('first', 'second', 'same');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE hqp_ab_end AS ENUM ('done', 'stopped', 'break', 'left', 'failed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS hqp_ab_sittings (
    id BIGSERIAL PRIMARY KEY,
    -- "Forget this library" removes its sittings with it (AB-1 Q15)
    hqp_endpoint_id INTEGER NOT NULL REFERENCES hqp_endpoints(id) ON DELETE CASCADE,
    engine TEXT NOT NULL,                   -- the build its filter names belong to
    mode hqp_ab_mode NOT NULL,
    slot hqp_ab_slot NOT NULL,              -- the slot the track's source runs, the one a swap writes
    fractional BOOLEAN NOT NULL,            -- the source and the output in different rate families
    form hqp_ab_form NOT NULL,
    track_id UUID REFERENCES tracks(id) ON UPDATE CASCADE ON DELETE SET NULL,
    from_s NUMERIC(9,3) NOT NULL,           -- the passage, in the track
    length_s NUMERIC(5,2) NOT NULL,
    lead_s NUMERIC(4,2),                    -- the cut's lead before it (its mark since AB-2); NULL: ended before its cut
    silence_s NUMERIC(5,2),                 -- the longest P it played (P is per step since AB-2), the chain's longest silence heard since 2026-12-08; NULL: none
    tolerance_s NUMERIC(3,2) NOT NULL,      -- how far a silence may miss P (0.15 s PCM, 0.3 s SDM)
    -- Fragments heard (learn plays, steps, replays) whose silence missed: played on
    -- since AB-3 (2026-12-08); before it, steps played again
    slipped SMALLINT NOT NULL DEFAULT 0,
    learn_plays SMALLINT NOT NULL DEFAULT 0,  -- "Play" of the passage before the test: no duels, no listens
    -- What is put back: the slots HQPlayer held before, by name, and the
    -- volume (the warm-up's level, `muted_to`; NULL: a fixed volume)
    before_filter_nx TEXT,
    before_filter_1x TEXT,
    before_volume NUMERIC(6,2),
    muted_to NUMERIC(6,2),
    last_set TEXT,                          -- the filter it set last: its mark, which a put-back after a crash stands on
    -- The filter whose SetFilter is going out, written before it is sent and
    -- cleared with last_set at its answer (AB-5): a sitting that died in
    -- between owes its removal as it does last_set's
    sending TEXT,
    -- A stopped HQPlayer at Auto: the output rate (HQPlayer's index) the
    -- person chose for the sitting, and the one it puts back (AB-4)
    set_rate SMALLINT,
    before_rate SMALLINT,
    -- "Start again": the context's earlier answers are not read from this
    -- sitting on, as hints neither (AB-4)
    fresh BOOLEAN NOT NULL DEFAULT FALSE,
    -- What a put-back after a crash writes: their own filter (the chain's
    -- champion of the moment before AB-5, 2026-12-10, when a step's answer
    -- wrote the slot; since then a sitting writes it only at its end, on
    -- "Make it my filter")
    champion TEXT,
    picked TEXT,                            -- the chain's champion at its end, the pair's winner; NULL: none
    started_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ended_at TIMESTAMPTZ,
    ended hqp_ab_end,                       -- NULL with no sitting going: the process died in it
    owed BOOLEAN NOT NULL DEFAULT FALSE,    -- ended, its put-back not taken by HQPlayer yet
    -- A put-back HQPlayer refused twice alike: closed as left, said once
    -- (the notice hqplayer.ab_refused) — the filter, the volume, or (AB-4)
    -- Auto in place of the output rate the sitting set, it would not take back
    refused_filter TEXT,
    refused_volume NUMERIC(6,2),
    refused_rate BOOLEAN NOT NULL DEFAULT FALSE,
    -- Another controller took HQPlayer (AB-1 §2.4: nothing written): the
    -- filter the sitting set there in place of his own, owed back on his
    -- tap alone (AB-4 O6, the notice hqplayer.ab_left_on)
    left_on TEXT,
    refused_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_hqp_ab_sittings_context
    ON hqp_ab_sittings(hqp_endpoint_id, engine, mode, slot, fractional);
-- A sitting's natural key: the node backup's merge unions by it (life_merge)
CREATE UNIQUE INDEX IF NOT EXISTS uq_hqp_ab_sittings_start
    ON hqp_ab_sittings(hqp_endpoint_id, started_at);

CREATE TABLE IF NOT EXISTS hqp_ab_duels (
    sitting_id BIGINT NOT NULL REFERENCES hqp_ab_sittings(id) ON DELETE CASCADE,
    n SMALLINT NOT NULL,
    -- The pair: first_name was heard first. The chain: first_name is the one
    -- to beat, second_name the candidate, whichever played first
    -- (second_first), so an answer reads alike whatever the order
    first_name TEXT NOT NULL,
    second_name TEXT NOT NULL,
    answer hqp_ab_answer NOT NULL,          -- the chain: better = second, worse = first
    -- The chain since AB-5 (2026-12-10), blind, its order drawn per step:
    -- second_name was heard first. FALSE on every row before, when the one
    -- to beat always played first, and in the pair
    second_first BOOLEAN NOT NULL DEFAULT FALSE,
    axis hqp_ab_axis,                       -- the chain: the axis probed; NULL in the pair and the replay
    -- After "worse": the champion heard again before AB-5; since, the same
    -- two again, their order drawn afresh
    check_step BOOLEAN NOT NULL DEFAULT FALSE,
    -- FALSE: the chain's, set aside by a failed focus check; the pair's (since
    -- AB-3), a round whose pauses came out uneven
    counted BOOLEAN NOT NULL DEFAULT TRUE,
    swapped BOOLEAN,                        -- the chain: the answer made it the one to beat (FALSE: kept)
    silence_s NUMERIC(5,2),                 -- the P its fragments were played at; NULL: before AB-2 (2026-11-23), or the chain's since 2026-12-08 (unaligned: gap_*_s)
    -- Since AB-3 (2026-12-08): how often each side was played again on demand
    -- ("Both again" counts on both), and the silence each was heard after at
    -- its first play, as the sitting read it (its P is silence_s); NULL before
    replays_first SMALLINT NOT NULL DEFAULT 0,
    replays_second SMALLINT NOT NULL DEFAULT 0,
    gap_first_s NUMERIC(5,2),
    gap_second_s NUMERIC(5,2),
    answered_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (sitting_id, n)
);

-- What read each slip (AB-2 §13 Q9, since 2026-11-24): 'late' the resume was
-- due before the pause answered or the build was over, 'check' the realised
-- silence off by more than the tolerance, 'mark' a marked frame of the lead
-- before the pause's zeros (the pause took hold inside the lead), 'music' the
-- music before the resume — so a sitting tells whether the meter reader's lag
-- makes slips at all
DO $$ BEGIN
    CREATE TYPE hqp_ab_slip_cause AS ENUM ('late', 'check', 'mark', 'music');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS hqp_ab_slips (
    sitting_id BIGINT NOT NULL REFERENCES hqp_ab_sittings(id) ON DELETE CASCADE,
    n SMALLINT NOT NULL,
    filter TEXT NOT NULL,                   -- the fragment's filter
    cause hqp_ab_slip_cause NOT NULL,
    warm BOOLEAN NOT NULL,                  -- a warm-up play tried again, not a step of the test
    slipped_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (sitting_id, n)
);

CREATE TABLE IF NOT EXISTS album_variants (
    id SERIAL PRIMARY KEY,
    album_id UUID NOT NULL REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    directory_path TEXT NOT NULL,          -- NOT unique: a box set is many albums in one folder, so the key is (directory_path, album_id, endpoint) below
    raw_title TEXT,                        -- original (pre-canon) album title for this variant — source of truth; makes album rename/merge reversible (albums are local, not synced)
    edition TEXT,                          -- named edition ("Super Deluxe Edition") extracted from a dirty title on canon; NULL = standard
    release_mbid UUID,                     -- MB release MBID (specific edition under albums.musicbrainz_id RG); best-effort, often NULL
    sample_rate INTEGER,
    bit_depth INTEGER,
    is_lossless BOOLEAN DEFAULT TRUE,
    -- 'local' = media_files rows on this node's disk; 'hqplayer' = rows in
    -- hqp_library_files held by the HQPlayer hqp_endpoint_id names — the same
    -- album copied to an HQPlayer Embedded box is one more variant, like a CD
    -- rip next to a vinyl rip. When that endpoint is the active output its
    -- variants outrank the local ones (sql_queries.owned_rank).
    location variant_location NOT NULL DEFAULT 'local',
    hqp_endpoint_id INTEGER REFERENCES hqp_endpoints(id) ON DELETE CASCADE,
    -- When the copy's files came onto the disk: the earliest arrival of its
    -- files (media_files.arrived_at, kept by FOR EACH STATEMENT triggers). A
    -- copy at an HQPlayer takes the moment the node first saw it
    -- (hqp_library.sync). The order of the copies ONE round made, on Home's
    -- "New in my collection" — between rounds entered_at decides — and the
    -- date on the album page's copy.
    arrived_at TIMESTAMPTZ,
    -- When the copy entered this library: the start of the scan round (one
    -- run of the scan queue's worker over one merged request) or of the
    -- HQPlayer library's sync that made the row — one instant for every copy
    -- a round makes, written at the INSERT and never after (a re-read in
    -- place, a canon move, files joining later do not make a copy new; a copy
    -- split off by a re-tag takes its source's). What was scanned later is
    -- newer, whatever its files say of themselves: a file system that keeps
    -- the day a stick was filled sorted that stick two days before one
    -- scanned sixteen minutes earlier (PI-NODE-2D, 2026-11-24). Not
    -- created_at: inside a long scan that runs in walk order.
    entered_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    -- A local copy whose files a Rescan found none of (a folder moved out, a
    -- drive or a nested mount gone): that walk's beginning, NULL again when any
    -- walk sees one of its files. Its media_files rows stay — the tracklist,
    -- the analysis link and the album with its own rows — and nothing reads
    -- its bytes while it is away. Only the owner's confirmed removal deletes
    -- it (ROOT-1, 2026-11-09).
    absent_since TIMESTAMPTZ,
    -- The album credit the scan minted the copy under, beside raw_title: the
    -- copy's raw group in its folder. A file whose tags assign it to that
    -- group joins this copy wherever the canon has moved its album since
    -- (scanner, the folder rule; LIBRARY-WATCH-DESIGN §3.4).
    raw_artist TEXT,
    -- The positional pass's last abstention on this copy, as the candidates
    -- it was asked with (canon.positional): asked again only when they change.
    -- 'owed' on a copy it bound, or one given its neighbour edition's group,
    -- until the pass has made its settle.
    positional_asked TEXT,
    -- The positional pass bound this copy: its positions chose its release
    -- and its files' recordings, which no other tier re-decides.
    positional_bound BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    -- The same directory string can name a local folder AND the folder an
    -- HQPlayer on this very box scans, so the endpoint is part of the key;
    -- local rows carry NULLs and NULLS NOT DISTINCT keeps them unique.
    CONSTRAINT album_variants_dir_album_endpoint_key
        UNIQUE NULLS NOT DISTINCT (directory_path, album_id, hqp_endpoint_id),
    CONSTRAINT chk_album_variants_location CHECK (
        (location = 'local' AND hqp_endpoint_id IS NULL)
        OR (location = 'hqplayer' AND hqp_endpoint_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_album_variants_hqp_endpoint
    ON album_variants(hqp_endpoint_id) WHERE hqp_endpoint_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_album_variants_absent
    ON album_variants(album_id) WHERE absent_since IS NOT NULL;

-- The album residue tier's abstentions (canon.content.distill_album_residue,
-- CANON-BIND-2, 2026-12-13): an owned album no tier gave a group, that the
-- rule was not sure of — the reason (no candidate release, none fitting its
-- lengths, a content-only candidate too weak, a group named like the album
-- that does not fit, a compilation that does not carry it whole, two groups
-- of different recordings too close to tell apart, MusicBrainz's answers
-- refuting the pick), the group it would have taken and its rival. Asked
-- again only when `digest` — the rule's version, the MB rows' mark, the
-- album's title, its artists' MBIDs, its files — changes. The list a later
-- tier (AI-CANON-ALBUM) reads. Derived and local: no seal, no sync; a bind
-- removes the row.
CREATE TABLE IF NOT EXISTS album_residue_asked (
    album_id    UUID PRIMARY KEY REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    digest      TEXT NOT NULL,
    reason      album_residue_reason NOT NULL,
    best_group  UUID,
    rival_group UUID,
    asked_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The AI canon's album tier (canon.ai_album, AI-CANON-ALBUM, 2026-12-14): an
-- album of album_residue_asked the model SKIPped, picked a group the guard
-- refused (`guard`: none of the candidates the residue's rule lets fit), or
-- picked at a confidence the run did not apply (`unsure`: the group in
-- `mbid`, `conf` its level — it waits on the AI screen's "Not sure" list for
-- the owner's Apply, AI-CANON-UNSURE-1); a group the owner said the album
-- is not (ai_album_refusals) is never among its candidates. Asked again only
-- when `digest` — what the model is shown of the album (canon.ai_album._digest)
-- — changes. `approved_at` as ai_artist_abstentions'. Derived and local: no
-- seal, no sync; a run's binding removes the row.
CREATE TABLE IF NOT EXISTS ai_album_abstentions (
    album_id    UUID PRIMARY KEY REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    digest      TEXT NOT NULL,
    kind        ai_abstention NOT NULL,
    conf        ai_conf NOT NULL,
    mbid        UUID,                 -- the group of a guarded or unsure pick
    why         TEXT NOT NULL DEFAULT '',
    asked_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    approved_at TIMESTAMPTZ
);

-- The groups the owner said an album is not (ai_artist_refusals' kin): left
-- out of the candidates the model is shown of the album, which asks it again.
-- Local, no seal, no sync.
CREATE TABLE IF NOT EXISTS ai_album_refusals (
    album_id   UUID NOT NULL REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    mbid       UUID NOT NULL,
    refused_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    turned     TIMESTAMPTZ,   -- as ai_artist_refusals.turned
    PRIMARY KEY (album_id, mbid)
);

-- Phantom-album tracklists (Phantom Discovery, Stage B). Owned albums keep
-- the authoritative albums → album_variants → media_files → tracks chain;
-- this junction links a PHANTOM album (no variants/files) to its canonical
-- MusicBrainz's tracklist of an album, and nothing else: a phantom's whole
-- tracklist, a seed pick's (owned or not, written whole), an owned album's
-- when it was minted before its copy came. An owned album's tracks are its
-- files' (album_variants → media_files); its copy's tags write no row here
-- (they did until 2026-12-08, CARRY-BY-ID-1: delta 093). A track is "owned"
-- iff it has media_files — a later rip of a phantom track collapses onto the
-- same UUID v5 row and simply gains files, no migration.
CREATE TABLE IF NOT EXISTS album_tracks (
    album_id UUID NOT NULL REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    track_id UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    disc INTEGER NOT NULL DEFAULT 1,
    position INTEGER NOT NULL,
    recording_mbid UUID,                   -- MB recording gid (dedup / future preview)
    length_ms INTEGER,                     -- MB track length (ms), stored at mint time so the
                                           -- phantom-preview YouTube timing-match reads it
                                           -- directly instead of re-joining the 39M-row
                                           -- mb_recording per request — the MB dump is an
                                           -- optional, refreshable layer that may be reloaded
                                           -- or removed after a phantom was minted. From the
                                           -- canonical release's mb_track.length.
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (album_id, disc, position)
);
CREATE INDEX IF NOT EXISTS idx_album_tracks_track ON album_tracks(track_id);

-- Files an HQPlayer holds in its own library (LibraryGet) for an album_variants
-- row located there — media_files' mirror without bytes: no analysis source, no
-- CUE slices, no cover extraction; HQPlayer opens file://<hqp_path> itself.
-- Analysis for these tracks comes from an earlier local scan (same UUID) or
-- from the network.
CREATE TABLE IF NOT EXISTS hqp_library_files (
    id SERIAL PRIMARY KEY,
    track_id UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    album_variant_id INTEGER NOT NULL REFERENCES album_variants(id) ON DELETE CASCADE ON UPDATE CASCADE,
    hqp_path TEXT NOT NULL,                 -- LibraryDirectory.path + LibraryFile.name, forward slashes; the file:// URI HQPlayer opens
    hqp_file_hash TEXT,                     -- LibraryFile.hash (an MD5 of the file name) — change detection only
    hqp_dir_hash TEXT,                      -- LibraryDirectory.hash (an MD5 of the directory path)
    file_format audio_file_format,
    is_lossless BOOLEAN DEFAULT TRUE,
    sample_rate INTEGER,
    bit_depth INTEGER,
    bitrate INTEGER,
    channels INTEGER,
    duration_seconds NUMERIC(10, 2),
    track_number INTEGER,
    disc_number INTEGER DEFAULT 1,
    disc SMALLINT,                          -- as media_files.disc
    -- Tags as HQPlayer reported them — the same ground truth media_files keeps
    raw_track_name TEXT,
    raw_artist TEXT,
    raw_album_artist TEXT,
    raw_album TEXT,
    album_key TEXT GENERATED ALWAYS AS (public.compare_key(raw_album)) STORED,
    raw_year TEXT,
    raw_composers TEXT[],                   -- LibraryFile composer, split; NULL = read before CREDITS-1
    recording_mbid UUID,                    -- materialised MB recording for THIS file, stamped by the canon like media_files'
    first_seen_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    last_seen_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_hqp_library_files_variant_path UNIQUE (album_variant_id, hqp_path),
    CONSTRAINT chk_hqp_library_files_duration CHECK (duration_seconds IS NULL OR duration_seconds >= 0)
);
CREATE INDEX IF NOT EXISTS idx_hqp_library_files_track_id ON hqp_library_files(track_id);
-- A queued slot held at an HQPlayer names its file by path: the queue's
-- re-bind reads each one by it (playback/queue.py, _REBIND_HQP_SQL; 103)
CREATE INDEX IF NOT EXISTS idx_hqp_library_files_path ON hqp_library_files(hqp_path);
CREATE INDEX IF NOT EXISTS idx_hqp_library_files_recording_mbid
    ON hqp_library_files(recording_mbid) WHERE recording_mbid IS NOT NULL;
-- Whether any file writes a name as its composer: evidence that an inverted
-- value turned is that person (credits._known_turned, at every derive that
-- holds one; COMPOSER-SORT-1)
CREATE INDEX IF NOT EXISTS idx_hqp_library_files_raw_composers ON hqp_library_files USING gin (raw_composers);

CREATE TABLE IF NOT EXISTS covers (
    id UUID PRIMARY KEY,                             -- uuid5(NS, 'cover:' || hash_hex)
    content_hash BYTEA NOT NULL UNIQUE,              -- BLAKE2b-256 of original bytes
    perceptual_hash BIGINT,                          -- pHash (64-bit), nullable
    source_type cover_source_type NOT NULL,
    source_path TEXT,                                -- fs path or 'flac:{path}#{idx}'
    source_mtime TIMESTAMPTZ,
    orig_width INTEGER,
    orig_height INTEGER,
    orig_format VARCHAR(16),                         -- 'jpeg' | 'png' | 'tiff' | 'webp' | 'bmp'
    orig_bytes INTEGER,
    width INTEGER NOT NULL,                          -- encoded WebP width
    height INTEGER NOT NULL,                         -- encoded WebP height
    data BYTEA NOT NULL,                             -- WebP q=85 bytes
    bytes INTEGER NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- Sentinel cover row. Referenced by media_files.cover_id when the file was
-- looked at and neither it nor its folder holds a picture (backend/covers.py;
-- a disk that did not answer keeps nothing). Required for FK integrity.
INSERT INTO covers (
    id, content_hash, source_type, source_path,
    width, height, data, bytes
) VALUES (
    '00000000-0000-0000-0000-000000000000'::uuid,
    decode(repeat('00', 32), 'hex'),
    'sentinel',
    '',
    0, 0,
    decode('', 'hex'),
    0
)
ON CONFLICT (id) DO NOTHING;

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
-- by their stored path: those that may be an artist's photo, and the albums'
-- sleeves (cover.*, folder.*, front.*), by which an album's cover follows its
-- folder. `cover_id`: a photo's picture, read when a page first shows the
-- artist it is of; NULL until then and once the file changed.
CREATE TABLE IF NOT EXISTS library_pictures (
    path       TEXT PRIMARY KEY,
    bytes      BIGINT NOT NULL,
    mtime_ns   BIGINT NOT NULL,
    cover_id   UUID REFERENCES covers(id) ON DELETE SET NULL,
    unreadable BOOLEAN NOT NULL DEFAULT FALSE   -- no picture this node decodes, as the file is now
);

-- The files a scan met and did not add, and why (SCAN-LEFT-1, 2026-12-23,
-- B-572, B-573; backend/left_out.py): the walk's word. A row goes once a file
-- of its path is in the library, or is gone from its folder. The folder and
-- the name as media_files.file_path spells them; a byte of a name that is no
-- UTF-8 is written //xE9 (no path holds //). `since`: the scan that put it
-- here, one instant for all it put. Local only: the owner's file names —
-- never synced, shared or seeded, nor in his backup (a scan makes it again).
-- `folder_*`: a folder no scan went into, `folder` its parent and `name` its
-- own (since 2026-12-27); the enum's order is the page's.
DO $$ BEGIN
    CREATE TYPE left_out_reason AS ENUM ('folder_closed', 'folder_gone', 'folder_failed', 'folder_link',
                                         'no_title', 'no_artist', 'too_long', 'unreadable', 'sheet',
                                         'sheet_empty', 'format', 'name', 'failed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
CREATE TABLE IF NOT EXISTS library_left_out (
    folder TEXT NOT NULL,
    name   TEXT NOT NULL,
    reason left_out_reason NOT NULL,
    since  TIMESTAMPTZ NOT NULL,
    -- the path's own hash: a btree entry holds 2,704 bytes, a path 4,096
    path_key UUID GENERATED ALWAYS AS (md5(folder || '/' || name)::uuid) STORED PRIMARY KEY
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

-- Idempotent column-adds for existing installs that pre-date phantom-album
-- discovery (Phantom Discovery, Phase 1: new albums for local artists).
ALTER TABLE artists ADD COLUMN IF NOT EXISTS last_album_sync TIMESTAMPTZ;
ALTER TABLE artists ADD COLUMN IF NOT EXISTS last_mb_sync TIMESTAMPTZ;
ALTER TABLE artists ADD COLUMN IF NOT EXISTS last_similar_sync TIMESTAMPTZ;
ALTER TABLE artists ADD COLUMN IF NOT EXISTS lastfm_mbid UUID;
ALTER TABLE albums  ADD COLUMN IF NOT EXISTS cover_url TEXT;
-- Discography moved from Deezer to the local MB dump (2026-06-12) — the
-- cached Deezer artist id is gone; converge installs that pre-date the move.
ALTER TABLE artists DROP COLUMN IF EXISTS deezer_id;

-- Why a file of the library has no analysis (backend/not_analysed.py)
DO $$ BEGIN
    CREATE TYPE unread_reason AS ENUM ('changed', 'short', 'no_decode', 'no_address');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS media_files (
    id SERIAL PRIMARY KEY,
    track_id UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    album_variant_id INTEGER NOT NULL REFERENCES album_variants(id) ON DELETE CASCADE ON UPDATE CASCADE,
    file_path TEXT NOT NULL,
    file_format audio_file_format DEFAULT 'FLAC',
    is_lossless BOOLEAN DEFAULT TRUE,
    file_size_bytes BIGINT,
    file_modified_at TIMESTAMPTZ,
    sample_rate INTEGER,
    bit_depth INTEGER,
    bitrate INTEGER,
    channels INTEGER,
    duration_seconds NUMERIC(10, 2),
    track_number INTEGER,
    disc_number INTEGER DEFAULT 1,
    -- Which disc of its album the file is on, where the album is several
    -- copies, or one folder's files of several tags (canon.card_names
    -- .disc_numbers): of `disc_number`, MusicBrainz's medium, the folder and
    -- the tag the first that tells its discs apart. Said of every file of an
    -- album or of none: NULL where `disc_number` is the word. An album's songs
    -- are in the order of this, else of that, a row for a song on a disc
    -- (sql_queries.song_order, song_place).
    disc SMALLINT,
    -- The totals the file's own tags declare (TRACKTOTAL / "n/N", DISCTOTAL):
    -- an album whose files declare positions that are not all here is
    -- arriving by its own words, and the canon waits for it (LIBRARY-WATCH).
    track_total INTEGER,
    disc_total INTEGER,
    -- CUE image slice: a classic EAC/XLD rip (one audio image + .cue) imports as
    -- N virtual rows sharing one file_path. [start, end) in seconds within the
    -- image; NULL start = a regular whole-file row; NULL end = to EOF (the
    -- image's last cue track). Span: INDEX 01 of track N -> INDEX 01 of N+1
    -- (the pregap rides at the previous track's tail; CD-linear gapless).
    cue_start_seconds DOUBLE PRECISION,
    cue_end_seconds DOUBLE PRECISION,
    is_analysis_source BOOLEAN DEFAULT FALSE,
    play_count INTEGER DEFAULT 0,
    last_played_at TIMESTAMPTZ,
    isrc VARCHAR(20),
    barcode TEXT,                                   -- BARCODE, else UPC, else EAN: digits (the positional tier's tie-break)
    -- the revision of what the reader took from the tags (scanner.TAGS_READ_REV):
    -- a row an older one read less of (_READ_BY_OLDER there) is read again in place by the next scan
    tags_read_rev SMALLINT NOT NULL DEFAULT 0,
    -- Original tags as read from the file — ground truth for re-normalization / correction
    raw_track_name TEXT,
    raw_artist TEXT,
    raw_album_artist TEXT,
    raw_album TEXT,
    album_key TEXT GENERATED ALWAYS AS (public.compare_key(raw_album)) STORED,  -- finds the album by its files' tag
    raw_year TEXT,
    raw_genre TEXT,                                 -- the genre tag as read; album_genres' filetag counts derive from it
    -- the composers the tags name, split, before naming (credits.split_names);
    -- NULL = read by a reader before CREDITS-1. track_credits' tag rows derive from it
    raw_composers TEXT[],
    recording_mbid UUID,                            -- materialized MB recording for THIS file (its concrete performance)
    cover_id UUID REFERENCES covers(id) ON DELETE SET NULL,  -- NULL = to look for at its next showing
    -- The file's stat at its last read (backend/file_stat.py: the change time
    -- is POSIX ctime / NTFS ChangeTime, which a tag editor that restores the
    -- mtime still moves). A scan reads a file again when its stat differs;
    -- NULL = read before the stat was recorded, so read again once.
    stat_mtime_ns BIGINT,
    stat_ctime_ns BIGINT,
    -- Why no analysis is made of this file (backend/not_analysed.py): it is out of the
    -- passes' queues and of the Library's counts until it changes, or until a
    -- release's reader is newer than the one that said so (`unread_rev`,
    -- not_analysed.READER_REV)
    unread unread_reason,
    unread_rev SMALLINT,
    -- A file of a copy that still has others, not found where its folder was
    -- walked (renamed by a tagger, deleted by hand): that walk's beginning,
    -- NULL again when one meets it. A copy none of whose files is found is away
    -- itself (album_variants.absent_since). The row stays, as an away copy's
    -- do, until the owner's confirmed removal (UNREAD-FILES-1, 2026-12-26).
    absent_since TIMESTAMPTZ,
    -- A CUE slice: the sheet's stat (size, mtime ns, ctime ns) at its last
    -- read — a sheet edited with the image untouched is read again. NULL for
    -- a plain file.
    cue_stat BIGINT[],
    -- When the file came into the library: its birth on this disk where the
    -- file system keeps one (a copy keeps its source's mtime, its birth is the
    -- copy's own), else the moment the scan first read it. Never the mtime.
    -- It orders the copies one scan round made on Home's "New in my
    -- collection" (album_variants.arrived_at, after entered_at).
    arrived_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    -- When the file's content last changed what the canon reads: its import,
    -- and a read again that moved it to another track or album. The canon's
    -- watermark (artists.last_mb_sync) is compared with it.
    content_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_media_files_path_cue
        UNIQUE NULLS NOT DISTINCT (file_path, cue_start_seconds),
    CONSTRAINT chk_mf_cue_span CHECK (
        (cue_start_seconds IS NULL AND cue_end_seconds IS NULL)
        OR (cue_start_seconds >= 0
            AND (cue_end_seconds IS NULL OR cue_end_seconds > cue_start_seconds))),
    CONSTRAINT chk_mf_file_size CHECK (file_size_bytes IS NULL OR file_size_bytes >= 0),
    CONSTRAINT chk_mf_duration CHECK (duration_seconds IS NULL OR duration_seconds >= 0),
    CONSTRAINT chk_mf_play_count CHECK (play_count >= 0),
    CONSTRAINT chk_mf_unread CHECK ((unread IS NULL) = (unread_rev IS NULL))
);

-- ============================================================
-- Embeddings & Analysis (linked to tracks)
-- ============================================================

-- Registered stream providers: the persisted snapshot of every provider
-- manifest the backend has loaded (the core YouTube provider and any
-- bring-your-own plugin), upserted at every start. analysis_sources rows
-- reference it, so an analysis outlives its plugin with the provider's name
-- and tier intact, and a provider core has never heard of needs no schema
-- change — the enum this replaced (2026-09-18) hardcoded a closed module's
-- id. Capabilities only, as the manifest declares them: the actual quality
-- of one fetch lives on the analysis_sources row, and playback order is
-- computed from the live manifests (streaming/service.providers_preferred).
CREATE TABLE IF NOT EXISTS stream_providers (
    id            VARCHAR(32) PRIMARY KEY,     -- ProviderManifest.id
    name          TEXT NOT NULL,               -- ProviderManifest.name (UI)
    lossless      BOOLEAN NOT NULL,
    demo_limited  BOOLEAN NOT NULL DEFAULT false,
    version       TEXT,
    registered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Provenance of one audio-analysis pass: the physical source material (local
-- file or streamed provider audio), content-addressed by the AcoustID
-- chromaprint of what was decoded (fpcalc — a public recording identity that
-- any node's decode of the material reproduces; a BLAKE2b PCM hash stood
-- beside it until 2026-09-18 and changed with every decoder build and lossy
-- decode). Registered AT ANALYSIS TIME by the analysis passes / stream
-- enricher; never recomputed after the fact. A row is one DECLARATION — the
-- fingerprint (chromaprint_key, the database's digest of the ~3 KB print,
-- too long for a btree row) and the duration, which a record's seal binds —
-- of one COPY of one origin: UNIQUE NULLS NOT DISTINCT (track_id,
-- chromaprint_key, duration_seconds, imported, copy_rank), copy_rank the
-- copy's place among the copies of one material (own file > lossless stream
-- > lossy stream, then CD > other lossless > lossy; every imported row
-- ranks as imported whatever its author claims). A row describes the copy
-- its records were made from, and nothing rewrites that: a registration of
-- another print, duration or copy is a row of its own, joined to its group,
-- and the passes replace their own kind at their saves by the rank. Only
-- media_file_id (an equal copy elected, a returned file re-linked),
-- material_of and track_id (the merge) are ever written to a row. This
-- node's registrations are first-hand, the sync import's rows imported,
-- and nothing turns one into the other (since 2026-11-10: a registration
-- used to flip an imported row first-hand, and the other author's records
-- linked to it became signable here). Unchanged material reuses its row;
-- media_file_id survives file deletion as NULL — the row remains the
-- durable statement of WHAT was analyzed. No fingerprint = no row = no
-- analysis saved.
--
-- material_of groups a track's rows that are one material without one
-- digest (desktop/p2p/material.py: a decoder that moved the print, a lossy
-- copy): NULL marks a group's root, a member points at its root, never at
-- another member, and rows of one print whose durations agree (within 2 s)
-- are one group with no comparison. A registration
-- joins its track's group; the passes skip what a row of the group already
-- holds at a rank no lower; never on the wire — each row keeps its own print
-- and its records their own seals. SET NULL on the root's delete makes its
-- members roots of their own: a split group costs at most another analysis.
CREATE TABLE IF NOT EXISTS analysis_sources (
    id            SERIAL PRIMARY KEY,
    track_id      UUID NOT NULL REFERENCES tracks(id) ON UPDATE CASCADE ON DELETE CASCADE,
    provider_id   VARCHAR(32) REFERENCES stream_providers(id),
                                          -- the stream provider that served
                                          -- the material. NULL for the node's
                                          -- own file AND for rows imported
                                          -- over P2P: the wire deliberately
                                          -- omits how a peer obtained its
                                          -- audio (file vs stream), since that
                                          -- turns "I analysed this" into "I
                                          -- hold this file". Only OUR OWN rows
                                          -- carry it, and only they need it
                                          -- (overwrite ranking by material:
                                          -- own file > lossless stream > lossy).
    media_file_id INTEGER REFERENCES media_files(id) ON DELETE SET NULL,
    chromaprint   TEXT NOT NULL,
    chromaprint_key BYTEA GENERATED ALWAYS AS (sha256(decode(chromaprint, 'escape'))) STORED,
                                          -- STORED, explicitly: PG18 defaults
                                          -- to VIRTUAL, which no index may
                                          -- cover. The fingerprint alphabet
                                          -- (record_sig._guard_chromaprint)
                                          -- has no backslash, so decode(…,
                                          -- 'escape') is the bytes of the text.
    duration_seconds INTEGER,             -- whole seconds; part of the signed
                                          -- material declaration (cheap
                                          -- no-decode import gate)
    grid_version  SMALLINT NOT NULL DEFAULT 1,
    sample_rate   INTEGER,
    bit_depth     INTEGER,                -- NULL for lossy sources
    is_lossless   BOOLEAN,
    imported      BOOLEAN NOT NULL DEFAULT false,  -- arrived over P2P sync:
                                          -- the sender's material, never
                                          -- signable here, and never made
                                          -- first-hand: this node's own
                                          -- registration of the declaration
                                          -- is its twin
    material_of   INTEGER REFERENCES analysis_sources(id) ON DELETE SET NULL,
    copy_rank     SMALLINT GENERATED ALWAYS AS (
                      CASE WHEN imported THEN -1000
                           ELSE CASE WHEN provider_id IS NULL THEN 2000
                                     WHEN is_lossless THEN 1000 ELSE 0 END
                              + CASE WHEN is_lossless AND bit_depth = 16 THEN 100
                                     WHEN is_lossless THEN 50 ELSE 10 END
                      END) STORED,
                                          -- provenance.copy_rank: the material
                                          -- rank, then the quality score
    computed_at   TIMESTAMPTZ DEFAULT now(),
    -- The provider's own id of the item it served (a video's) and the revision
    -- of the matcher that chose it (ProviderManifest.matcher_rev), so a later
    -- matcher can judge what an earlier one took. NULL where the provider
    -- names neither, and on every stream before 2026-12-23. This node's own
    -- knowledge, as provider_id is: never on the wire, in the share file, the
    -- seed or a support bundle.
    provider_ref  TEXT,
    matcher_rev   SMALLINT,
    CONSTRAINT chk_asrc_ref_streamed
        CHECK (provider_id IS NOT NULL OR (provider_ref IS NULL AND matcher_rev IS NULL)),
    CONSTRAINT chk_asrc_stream_no_file CHECK (provider_id IS NULL OR media_file_id IS NULL),
    CONSTRAINT chk_asrc_imported_anonymous CHECK (NOT (imported AND provider_id IS NOT NULL)),
    CONSTRAINT uq_asrc_track_declaration_copy
        UNIQUE NULLS NOT DISTINCT (track_id, chromaprint_key, duration_seconds, imported, copy_rank)
);
CREATE INDEX IF NOT EXISTS idx_analysis_sources_media_file ON analysis_sources(media_file_id);
CREATE INDEX IF NOT EXISTS idx_analysis_sources_material
    ON analysis_sources(material_of) WHERE material_of IS NOT NULL;

-- A stream found to be another title's audio (since 2026-12-23, WRONG-REC-1):
-- its print is that of a source held here under another track of the same
-- artist, whose own length it fits better (backend/provenance.py
-- _anothers_audio), so it was not analysed under this one. By the item the
-- provider served: the same item is not decoded and compared again for this
-- track. heard_source_id is the source it was found to be, and the refusal
-- goes with it: what is withdrawn or merged away refuses nothing. This
-- node's own state, never synced.
CREATE TABLE IF NOT EXISTS stream_refusals (
    track_id        UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    provider_id     VARCHAR(32) NOT NULL REFERENCES stream_providers(id),
    provider_ref    TEXT NOT NULL,
    heard_source_id INTEGER NOT NULL REFERENCES analysis_sources(id) ON DELETE CASCADE,
    refused_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (track_id, provider_id, provider_ref)
);
CREATE INDEX IF NOT EXISTS idx_stream_refusals_heard ON stream_refusals(heard_source_id);

CREATE TABLE IF NOT EXISTS embeddings (
    id SERIAL PRIMARY KEY,
    vector vector(512) NOT NULL,
    model_id UUID NOT NULL REFERENCES embedding_models(id) ON DELETE CASCADE ON UPDATE CASCADE,
    track_id UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    -- What material this analysis came from. SET NULL degrade = "stale, will
    -- re-analyze"; the enrichment pending-predicates key on this link.
    analysis_source_id INTEGER REFERENCES analysis_sources(id) ON DELETE SET NULL,
    -- Methodology version of the ANALYSIS that produced this row (not the
    -- model): v1 = random 10s crop of the middle 30s, v2 = normalized mean
    -- of canonical-grid segments (2026-07-05). Carried through P2P sync so
    -- peers re-pull rows whose methodology is older than the source's —
    -- existence-diff alone never delivers enrichment upgrades.
    analysis_version SMALLINT NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (track_id, model_id)
);

-- Windowed CLAP segment embeddings (Stage 2 of the analysis refactor).
-- segment_index addresses the CANONICAL 10s grid: window i covers
-- [i*10s, i*10s+10s) from the track start, so sampling strategies of any
-- density (economy/balanced/thorough, "deepen this artist") write
-- compatible, top-uppable subsets of the same grid. Keyed to the track's
-- embeddings row — track/model/provenance resolve through it, so segments
-- and their mean can never disagree about what material they came from.
-- Re-analysis DELETEs and re-inserts segments (fresh rows are unsigned by
-- construction — the seal-invalidation model for this table).
CREATE TABLE IF NOT EXISTS embedding_segments (
    id SERIAL PRIMARY KEY,
    vector vector(512) NOT NULL,
    embedding_id INTEGER NOT NULL REFERENCES embeddings(id) ON DELETE CASCADE,
    segment_index SMALLINT NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (embedding_id, segment_index)
);

-- Segment-level KNN is the text→audio retrieve channel: normalized track-MEAN
-- vectors collapse toward the corpus centroid (text-query cosines span ~0.05),
-- so text search retrieves AND scores against segments (MAX per track).
CREATE INDEX IF NOT EXISTS idx_embedding_segments_vector
    ON embedding_segments USING hnsw (vector vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- ============================================================
-- Zero-shot scores (2026-11-10): CLAP's moods, vocal score and
-- danceability are DERIVED from the segment embeddings a node holds, never
-- analysed or stored as analysis. Per segment: the softmax, within each label
-- set, of logit_scale × (segment · label); per embedding: the mean of those
-- over its segments. The label embeddings are constants of the release
-- (backend/zero_shot_labels/labels.json, loaded by db_migrate's
-- zero_shot_labels_v1 step); what a score MEANS — a mood present, danceable
-- — is a read-time threshold (backend/zero_shot.py). Two
-- holders of the same signed segments derive the same scores to ~1e-7, so
-- the scores never travel and are never signed.
-- ============================================================

DO $$ BEGIN
    CREATE TYPE zero_shot_set AS ENUM ('moods', 'vocal', 'dance');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Readers name a label by its key, never by its id. A model without rows
-- here gets no scores until labels for it ship.
CREATE TABLE IF NOT EXISTS zero_shot_labels (
    id SMALLSERIAL PRIMARY KEY,
    model_id UUID NOT NULL REFERENCES embedding_models(id) ON DELETE CASCADE ON UPDATE CASCADE,
    label_set zero_shot_set NOT NULL,
    key VARCHAR(64) NOT NULL,
    prompt TEXT NOT NULL,
    vector vector(512) NOT NULL,
    CONSTRAINT uq_zero_shot_labels_key UNIQUE (model_id, key)
);
-- In the row, not out of line: every derivation reads every label vector.
ALTER TABLE zero_shot_labels ALTER COLUMN vector SET STORAGE PLAIN;

-- A table of its own, not columns on embeddings: an update of an embeddings
-- row is non-HOT on its 2 KB vector and costs the HNSW index an entry.
-- embedding_id cascades, so a merge that re-points embeddings.track_id
-- carries the scores with no update.
CREATE TABLE IF NOT EXISTS zero_shot_scores (
    embedding_id INTEGER NOT NULL REFERENCES embeddings(id) ON DELETE CASCADE,
    label_id SMALLINT NOT NULL REFERENCES zero_shot_labels(id) ON DELETE CASCADE,
    score DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (embedding_id, label_id),
    CONSTRAINT chk_zss_score CHECK (score >= 0 AND score <= 1)
);
CREATE INDEX IF NOT EXISTS idx_zero_shot_scores_label_score
    ON zero_shot_scores (label_id, score);

-- The one derivation: the triggers below and the data step call it. It is
-- TOTAL over what a node may hold: a segment arrives from a peer under a
-- seal that says who made it, never that it is a unit vector, and exp()
-- raises on overflow and on underflow — a single vector of norm 40 would
-- abort its importer's transaction, and at the cutover the node's start. So
-- a bundle holding a segment whose norm is outside 0.99..1.01 derives NO
-- scores (the CASE keeps exp() from it, the HAVING drops the bundle), and so
-- does a model whose scale is not set. Inside the band |segment · label| is
-- at most 1.01 for the release's unit labels and the logit at most 19. The
-- band: every analyser normalizes in float32 (measured: within 1.5e-7 of 1
-- on CUDA bf16, x86 and ARM), and one that normalized in bf16 would stay
-- within 0.8 %; the import gate refuses what is outside it
-- (desktop/sync_client.py UNIT_NORM).
-- subvector() is a copy in memory: a stored segment vector is out of line,
-- and every `<#>` on the stored value would fetch it again, twelve times a
-- segment (the full fill of 494 000 segments: 35 s without the copy, 9 s
-- with it). The OFFSET 0 keep the planner from folding the copy, or its
-- norm, back into each use, and from carrying the vectors through the
-- window's sort.
CREATE OR REPLACE FUNCTION zero_shot_derive(ids INTEGER[])
RETURNS TABLE (embedding_id INTEGER, label_id SMALLINT, score DOUBLE PRECISION)
LANGUAGE sql STABLE AS $$
    SELECT p.embedding_id, p.label_id, avg(p.p)
    FROM (
        SELECT x.embedding_id, x.label_id, x.unit,
               x.w / sum(x.w) OVER (PARTITION BY x.segment_id, x.label_set) AS p
        FROM (
            SELECT s.segment_id, s.embedding_id, s.unit, l.id AS label_id, l.label_set,
                   CASE WHEN s.unit
                        THEN exp(s.logit_scale * -(s.vector <#> l.vector)) END AS w
            FROM (SELECT c.*, vector_norm(c.vector) BETWEEN 0.99 AND 1.01 AS unit
                  FROM (SELECT es.id AS segment_id, es.embedding_id, e.model_id, m.logit_scale,
                               subvector(es.vector, 1, 512) AS vector
                        FROM embedding_segments es
                        JOIN embeddings e ON e.id = es.embedding_id
                        JOIN embedding_models m ON m.id = e.model_id
                        WHERE es.embedding_id = ANY(ids) AND m.logit_scale IS NOT NULL
                        OFFSET 0) c
                  OFFSET 0) s
            JOIN zero_shot_labels l ON l.model_id = s.model_id
            OFFSET 0
        ) x
    ) p
    GROUP BY p.embedding_id, p.label_id
    HAVING bool_and(p.unit)
$$;

-- Whatever writes or removes segments — the analysis pass, a stream's
-- enrichment, an import on either surface, a seed or share file, a cascade
-- from embeddings — leaves each bundle it touched with the scores of the
-- segments it now has, with no code of its own: what the bundle derives to
-- is upserted, and a score it no longer derives (its last segment gone, a
-- segment outside the unit band added) is removed. One statement, one
-- recomputation: a bundle written in one INSERT is scored once. An embedding
-- already gone (the cascade) derives nothing. Only INSERT and DELETE fire:
-- a segment's vector is replaced, never updated, and the sealing UPDATEs
-- must not recompute.
-- The removal reads the scores as its statement finds them, so it relies
-- on one bundle's writers running one after another — and they do: every
-- writer of segments upserts the bundle's embeddings row first and holds
-- its row lock to its commit. Two transactions writing one bundle's
-- segments WITHOUT that lock could leave scores on a bundle that holds a
-- segment outside the unit band (neither sees the other's rows).
CREATE OR REPLACE FUNCTION zero_shot_scores_refresh() RETURNS trigger AS $$
DECLARE
    touched INTEGER[] := ARRAY(SELECT DISTINCT embedding_id FROM changed);
BEGIN
    WITH derived AS MATERIALIZED (
        SELECT d.embedding_id, d.label_id, d.score FROM zero_shot_derive(touched) d
    ), gone AS (
        DELETE FROM zero_shot_scores s
         WHERE s.embedding_id = ANY(touched)
           AND NOT EXISTS (SELECT 1 FROM derived d
                            WHERE d.embedding_id = s.embedding_id AND d.label_id = s.label_id)
    )
    INSERT INTO zero_shot_scores (embedding_id, label_id, score)
    SELECT embedding_id, label_id, score FROM derived
    ON CONFLICT (embedding_id, label_id) DO UPDATE SET score = EXCLUDED.score;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_embedding_segments_scores_ins ON embedding_segments;
CREATE TRIGGER trg_embedding_segments_scores_ins
AFTER INSERT ON embedding_segments
REFERENCING NEW TABLE AS changed
FOR EACH STATEMENT EXECUTE FUNCTION zero_shot_scores_refresh();

DROP TRIGGER IF EXISTS trg_embedding_segments_scores_del ON embedding_segments;
CREATE TRIGGER trg_embedding_segments_scores_del
AFTER DELETE ON embedding_segments
REFERENCING OLD TABLE AS changed
FOR EACH STATEMENT EXECUTE FUNCTION zero_shot_scores_refresh();

-- A track's scores in the shape the stored values had, for display and for
-- the assistant: the raw distribution, every mood included. Scalar
-- subqueries, not a GROUP BY, so a join on track_id reads only the rows and
-- the columns it asks for. The gates read zero_shot_scores itself:
-- danceable by (label_id, score), and so the mood gate's first arm (the
-- labels asked for at the lowest of their thresholds), each mood's own
-- threshold then a filter on what that arm found. One row per labelled
-- embedding: per track while one audio model has labels, as every reader
-- that joins it by track_id alone assumes (as the readers of embeddings
-- do) — labels for a second model make those readers name the model.
CREATE OR REPLACE VIEW track_zero_shot AS
SELECT e.track_id, e.model_id,
       (SELECT jsonb_object_agg(l.key, s.score)
          FROM zero_shot_scores s JOIN zero_shot_labels l ON l.id = s.label_id
         WHERE s.embedding_id = e.id AND l.label_set = 'moods') AS moods,
       (SELECT s.score
          FROM zero_shot_scores s JOIN zero_shot_labels l ON l.id = s.label_id
         WHERE s.embedding_id = e.id AND l.model_id = e.model_id AND l.key = 'vocal') AS vocal_score,
       (SELECT s.score
          FROM zero_shot_scores s JOIN zero_shot_labels l ON l.id = s.label_id
         WHERE s.embedding_id = e.id AND l.model_id = e.model_id AND l.key = 'danceable') AS danceability
FROM embeddings e
WHERE EXISTS (SELECT 1 FROM zero_shot_scores s WHERE s.embedding_id = e.id);

CREATE TABLE IF NOT EXISTS text_embeddings (
    id SERIAL PRIMARY KEY,
    vector vector(1024) NOT NULL,
    model_id UUID NOT NULL REFERENCES embedding_models(id) ON DELETE CASCADE ON UPDATE CASCADE,
    track_id UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    -- Its text carried the artist's Last.fm tags ("Artist style"): a value
    -- derived from Last.fm, which 9.3's step deletes (lastfm_layer.forget_all);
    -- NULL, made before the mark (121), is read as derived
    lastfm_tags BOOLEAN,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (track_id, model_id)
);

CREATE TABLE IF NOT EXISTS audio_features (
    id SERIAL PRIMARY KEY,
    track_id UUID NOT NULL UNIQUE REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    bpm DOUBLE PRECISION,
    key musical_key,
    mode musical_mode,
    key_confidence DOUBLE PRECISION,
    energy DOUBLE PRECISION,
    energy_db DOUBLE PRECISION,
    brightness DOUBLE PRECISION,
    dynamic_range_db DOUBLE PRECISION,
    zero_crossing_rate DOUBLE PRECISION,
    analysis_source_id INTEGER REFERENCES analysis_sources(id) ON DELETE SET NULL,
    -- Analysis methodology version (v1 = middle-30s features; v2 = the
    -- whole-track amplitude block, tempo and key from the middle 30 s,
    -- 2026-07-03). Synced so peers re-pull methodology upgrades. Until
    -- 2026-11-10 the row also held the zero-shot values (derived from the
    -- segments now, zero_shot_scores) and the instruments (a record of their
    -- own now, track_instruments).
    analysis_version SMALLINT NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_af_bpm CHECK (bpm IS NULL OR bpm > 0),
    CONSTRAINT chk_af_key_confidence CHECK (key_confidence IS NULL OR (key_confidence >= 0 AND key_confidence <= 1))
);

-- ============================================================
-- Enrichment signing (phase 1) — see docs/design/P2P-SYNC-INTEGRITY.md
-- Author signatures + Worker-timestamped batches over audio-derived records.
-- The signed/verifiable unit is the SEGMENT (deterministic per index), not the
-- mean vector (varies with the sampled K). The content-address a record signs
-- against is its LINKED analysis_sources row (registered at analysis time).
-- Signable material: every first-hand analysis with a known origin — a local
-- rip (the per-album signing whitelist was dropped 2026-07-07 — an unsigned
-- network breaks integrity testing and the sync verify chain) or a stream
-- (tier 3 — signs against the STREAM's fingerprint, claiming no possession of
-- any local rip; lossy streams sign too since 2026-09-02, is_lossless rides
-- in the provenance for ranking).
-- ============================================================

-- One row per Worker-timestamped signing batch (the daily notary root that
-- anchors authorship priority for every record proving inclusion in it).
CREATE TABLE IF NOT EXISTS signing_batches (
    batch_root    CHAR(64) PRIMARY KEY,
    author_pubkey CHAR(64) NOT NULL,
    worker_date   TIMESTAMPTZ NOT NULL,
    -- uuid5(NAMESPACE, "ip:"+ip) of the batch submitter, computed by the Worker
    -- (the only party that sees the client IP) and bound into the timestamp
    -- signature — accountability for who notarized the batch, not a claim about
    -- who analyzed the audio. NULL only for pre-v2 batches awaiting re-timestamp
    -- (sign_audio.py --resign).
    ip_hash       UUID,
    worker_sig    CHAR(128) NOT NULL,
    authority     CHAR(64) NOT NULL,
    created_at    TIMESTAMPTZ DEFAULT now(),
    -- The Worker payload format this batch was countersigned under
    -- (record_sig.timestamp_payload); travels with the batch on the sync
    -- wire so a format bump never invalidates stamps already issued.
    timestamp_version SMALLINT NOT NULL DEFAULT 2
);

-- Per-record author signature + Merkle inclusion in a timestamped batch.
-- NULL = unsigned (every existing and non-signable record).
ALTER TABLE embedding_segments
    ADD COLUMN IF NOT EXISTS author_pubkey CHAR(64),
    ADD COLUMN IF NOT EXISTS signature     CHAR(128),
    ADD COLUMN IF NOT EXISTS batch_root    CHAR(64) REFERENCES signing_batches(batch_root),
    ADD COLUMN IF NOT EXISTS merkle_proof  JSONB;

ALTER TABLE audio_features
    ADD COLUMN IF NOT EXISTS author_pubkey CHAR(64),
    ADD COLUMN IF NOT EXISTS signature     CHAR(128),
    ADD COLUMN IF NOT EXISTS batch_root    CHAR(64) REFERENCES signing_batches(batch_root),
    ADD COLUMN IF NOT EXISTS merkle_proof  JSONB;

CREATE INDEX IF NOT EXISTS idx_emb_segments_unsigned
    ON embedding_segments (embedding_id) WHERE signature IS NULL;
-- Sealing is two stages (sign_audio.py sign()/stamp(), driven by
-- notary.py): "signed, awaiting stamp" is an ordinary persistent state the
-- stamp pass discovers by scan. Partial on exactly that state, so the
-- indexes stay tiny and the scan never walks the gigabytes of vectors.
CREATE INDEX IF NOT EXISTS idx_emb_segments_unstamped
    ON embedding_segments (id) INCLUDE (signature)
    WHERE signature IS NOT NULL AND batch_root IS NULL;
CREATE INDEX IF NOT EXISTS idx_audio_features_unstamped
    ON audio_features (id) INCLUDE (signature)
    WHERE signature IS NOT NULL AND batch_root IS NULL;
-- "Owed a seal" is the notary's every wake (sign_audio._pending_tracks):
-- partial on that state, as idx_emb_segments_unsigned is for the segments,
-- so a node whose records are all sealed reads none of them (2026-12-11).
CREATE INDEX IF NOT EXISTS idx_audio_features_unsigned
    ON audio_features (track_id) WHERE signature IS NULL;

-- Seal invalidation at the data layer: any UPDATE that changes what a seal
-- binds without presenting a new signature loses the seal. This is the
-- invariant, not a convenience — writers (ORM, raw scripts, sync imports)
-- need no seal awareness and cannot silently break a sealed record.
-- sign_audio.py's UPDATE sets a new signature explicitly, so the guard leaves
-- it alone, and writes a record's seal only onto the row version it read
-- (xmin): a save between its read and its write leaves the record unsigned
-- for the next pass. A segment's link (embedding_id) is not payload: a
-- segment is replaced, never re-linked, and its bundle's material is its
-- embedding's source. A record's link is (since 2026-11-10): the features
-- and the instruments seals are over the declaration of the source row the
-- record links to, so a save from another copy, or the SET NULL of a
-- deleted source, sheds them — nothing moves a sealed record to another row
-- while its seal must hold: the identity merge sheds what it moves, and the
-- records' cutover moves a grid (sealed segments with their embedding) only
-- onto a row of the same declaration, every seal verified there. A record's
-- value counts in the form its hash reads it: a float bit for bit
-- (float8send — its shortest repr tells -0.0 from 0.0, which float8's
-- equality does not), a vector as its stored bytes (vector_send,
-- halfvec_send: pgvector's equality holds -0 = +0 too — SYNC-SEAL-2, B-466,
-- 2026-12-21), the instruments map as its text (JSONB's equality takes 1 and
-- 1.0 for one number).
CREATE OR REPLACE FUNCTION seal_guard_embedding_segments() RETURNS trigger AS $$
BEGIN
    IF (vector_send(NEW.vector) IS DISTINCT FROM vector_send(OLD.vector)
        OR NEW.segment_index IS DISTINCT FROM OLD.segment_index)
       AND NEW.signature IS NOT DISTINCT FROM OLD.signature THEN
        NEW.author_pubkey := NULL;
        NEW.signature     := NULL;
        NEW.batch_root    := NULL;
        NEW.merkle_proof  := NULL;
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_embedding_segments_seal_guard ON embedding_segments;
CREATE TRIGGER trg_embedding_segments_seal_guard
BEFORE UPDATE ON embedding_segments
FOR EACH ROW EXECUTE FUNCTION seal_guard_embedding_segments();

CREATE OR REPLACE FUNCTION seal_guard_audio_features() RETURNS trigger AS $$
BEGIN
    IF (float8send(NEW.bpm) IS DISTINCT FROM float8send(OLD.bpm)
        OR NEW.key IS DISTINCT FROM OLD.key
        OR NEW.mode IS DISTINCT FROM OLD.mode
        OR float8send(NEW.key_confidence) IS DISTINCT FROM float8send(OLD.key_confidence)
        OR float8send(NEW.energy) IS DISTINCT FROM float8send(OLD.energy)
        OR float8send(NEW.energy_db) IS DISTINCT FROM float8send(OLD.energy_db)
        OR float8send(NEW.brightness) IS DISTINCT FROM float8send(OLD.brightness)
        OR float8send(NEW.dynamic_range_db) IS DISTINCT FROM float8send(OLD.dynamic_range_db)
        OR float8send(NEW.zero_crossing_rate) IS DISTINCT FROM float8send(OLD.zero_crossing_rate)
        OR NEW.analysis_version IS DISTINCT FROM OLD.analysis_version
        OR NEW.analysis_source_id IS DISTINCT FROM OLD.analysis_source_id)
       AND NEW.signature IS NOT DISTINCT FROM OLD.signature THEN
        NEW.author_pubkey := NULL;
        NEW.signature     := NULL;
        NEW.batch_root    := NULL;
        NEW.merkle_proof  := NULL;
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_audio_features_seal_guard ON audio_features;
CREATE TRIGGER trg_audio_features_seal_guard
BEFORE UPDATE ON audio_features
FOR EACH ROW EXECUTE FUNCTION seal_guard_audio_features();

-- Each bundle's seal state (ANALYSED-SET-1, 2026-12-11): how many segments
-- an embedding holds, how many of them are unsigned, how many sealed and
-- stamped. Facts, never a rule: what a node HOLDS, what it may carry, what
-- its notary owes are read off them by the rules in
-- desktop/p2p/sync_queries.py (HELD_EMBEDDING, _FIRST_HAND_SEALED) and
-- backend/sign_audio.py, which until then counted the segments themselves —
-- an index probe and a heap visit per segment, the vectors' 1.1 GB on the
-- master, on every call. Keyed by the bundle, never by its track: a merge
-- or a rename re-points embeddings.track_id and these rows ride along
-- untouched; a per-track row would lock the writers of segments, features
-- and instruments together, where this one couples only the writers of one
-- bundle's segments. Whatever writes, seals, stamps, sheds or
-- removes segments — the analysis pass, a stream's enrichment, an import on
-- either surface, a seed or share file, the notary, the seal guard, a merge
-- or a cascade from embeddings — moves its bundle's counts here, by the
-- trigger below and no code of its own. A row lives from its bundle's
-- first segment until its embedding goes; counts move only by deltas,
-- which commute, each applied to a row its statement holds.
CREATE TABLE IF NOT EXISTS embedding_seals (
    -- no foreign key, on purpose: a cascade of its own would race the one
    -- through embedding_segments, in whichever order a restore re-created
    -- them, and could deadlock a notary's statement against an embedding's
    -- delete. The row goes by the statement trigger on embeddings below,
    -- which runs after every row's cascade: the delete waits at the
    -- notary's segment rows and holds none of these.
    embedding_id INTEGER PRIMARY KEY,
    segments INTEGER NOT NULL,
    unsigned INTEGER NOT NULL,
    stamped  INTEGER NOT NULL,
    -- a count that would go negative or past its bundle is drift: loud
    CONSTRAINT chk_embedding_seals_counts CHECK (
        unsigned >= 0 AND stamped >= 0 AND unsigned + stamped <= segments)
);

-- One recount per statement from its transition tables, never per row: a
-- seed import or a peer pull writes segments by the hundred thousand. The
-- rows are made first (a bundle's first segments; a row a delete would miss
-- is drift, and the CHECK says so) — and making one waits at a row another
-- open statement moved while holding none of this table — then locked in
-- embedding_id order, so two statements over overlapping bundles wait for
-- each other rather than deadlock (a statement firing one of these
-- triggers: an upsert, a MERGE or a writing CTE fires two, each ordered on
-- its own — no writer of segments has that shape); then moved by their deltas. A row whose
-- segments all went stays at zero until its embedding goes: taken from
-- under a statement that saw it, its delta would be lost. The row couples what never waited before:
-- two transactions writing disjoint segments of one bundle (the notary's
-- unsigned, a shed's signed) now hold it until commit, and two that meet
-- in opposite orders across bundles or tables deadlock — rare, and the
-- detector ends one.
CREATE OR REPLACE FUNCTION embedding_seals_shift() RETURNS trigger AS $$
DECLARE
    delta embedding_seals[];
    drifted integer;
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        DELETE FROM embedding_seals;
        RETURN NULL;
    END IF;
    IF TG_OP = 'INSERT' THEN
        delta := ARRAY(
            SELECT ROW(n.embedding_id, count(*),
                       count(*) FILTER (WHERE n.signature IS NULL),
                       count(*) FILTER (WHERE n.signature IS NOT NULL
                                          AND n.batch_root IS NOT NULL))::embedding_seals
              FROM new_rows n GROUP BY n.embedding_id);
    ELSIF TG_OP = 'DELETE' THEN
        delta := ARRAY(
            SELECT ROW(o.embedding_id, -count(*),
                       -count(*) FILTER (WHERE o.signature IS NULL),
                       -count(*) FILTER (WHERE o.signature IS NOT NULL
                                           AND o.batch_root IS NOT NULL))::embedding_seals
              FROM old_rows o GROUP BY o.embedding_id);
    ELSE
        delta := ARRAY(
            SELECT ROW(x.embedding_id, sum(x.n), sum(x.u), sum(x.s))::embedding_seals
              FROM (SELECT n.embedding_id, 1 AS n, (n.signature IS NULL)::int AS u,
                           (n.signature IS NOT NULL AND n.batch_root IS NOT NULL)::int AS s
                      FROM new_rows n
                    UNION ALL
                    SELECT o.embedding_id, -1, -(o.signature IS NULL)::int,
                           -(o.signature IS NOT NULL AND o.batch_root IS NOT NULL)::int
                      FROM old_rows o) x
             GROUP BY x.embedding_id
            HAVING sum(x.n) <> 0 OR sum(x.u) <> 0 OR sum(x.s) <> 0);
    END IF;
    IF cardinality(delta) = 0 THEN
        RETURN NULL;
    END IF;
    -- a bundle whose embedding this transaction deleted has no row to move:
    -- in a cascade this trigger fires after the one on embeddings
    INSERT INTO embedding_seals (embedding_id, segments, unsigned, stamped)
    SELECT d.embedding_id, 0, 0, 0 FROM unnest(delta) d
     WHERE EXISTS (SELECT 1 FROM embeddings e WHERE e.id = d.embedding_id)
     ORDER BY d.embedding_id
    ON CONFLICT (embedding_id) DO NOTHING;
    PERFORM 1 FROM embedding_seals z
     WHERE z.embedding_id IN (SELECT d.embedding_id FROM unnest(delta) d)
     ORDER BY z.embedding_id
       FOR NO KEY UPDATE;
    SELECT min(z.embedding_id) INTO drifted
      FROM embedding_seals z JOIN unnest(delta) d ON d.embedding_id = z.embedding_id
     WHERE z.unsigned + d.unsigned < 0 OR z.stamped + d.stamped < 0
        OR z.unsigned + d.unsigned + z.stamped + d.stamped > z.segments + d.segments;
    IF drifted IS NOT NULL THEN
        RAISE EXCEPTION 'embedding_seals: the counts of bundle % would leave its segments', drifted
            USING ERRCODE = 'check_violation',
                  HINT = 'they drifted (a write with the triggers off?): SELECT embedding_seals_recount()';
    END IF;
    UPDATE embedding_seals z
       SET segments = z.segments + d.segments,
           unsigned = z.unsigned + d.unsigned,
           stamped  = z.stamped + d.stamped
      FROM unnest(delta) d
     WHERE z.embedding_id = d.embedding_id;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

-- An embedding's delete takes its row. It fires after every row's
-- foreign-key action — so after the cascade has waited at, and taken, the
-- segment rows any notary held — and before the segments' own statement
-- trigger, which then finds the embedding gone and moves nothing. No
-- writer can add a segment to an embedding under delete (the key's lock).
CREATE OR REPLACE FUNCTION embedding_seals_drop() RETURNS trigger AS $$
BEGIN
    DELETE FROM embedding_seals z USING old_rows o WHERE z.embedding_id = o.id;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_embeddings_seals_del ON embeddings;
CREATE TRIGGER trg_embeddings_seals_del
AFTER DELETE ON embeddings
REFERENCING OLD TABLE AS old_rows
FOR EACH STATEMENT EXECUTE FUNCTION embedding_seals_drop();

DROP TRIGGER IF EXISTS trg_embedding_segments_seals_ins ON embedding_segments;
CREATE TRIGGER trg_embedding_segments_seals_ins
AFTER INSERT ON embedding_segments
REFERENCING NEW TABLE AS new_rows
FOR EACH STATEMENT EXECUTE FUNCTION embedding_seals_shift();

DROP TRIGGER IF EXISTS trg_embedding_segments_seals_upd ON embedding_segments;
CREATE TRIGGER trg_embedding_segments_seals_upd
AFTER UPDATE ON embedding_segments
REFERENCING OLD TABLE AS old_rows NEW TABLE AS new_rows
FOR EACH STATEMENT EXECUTE FUNCTION embedding_seals_shift();

DROP TRIGGER IF EXISTS trg_embedding_segments_seals_del ON embedding_segments;
CREATE TRIGGER trg_embedding_segments_seals_del
AFTER DELETE ON embedding_segments
REFERENCING OLD TABLE AS old_rows
FOR EACH STATEMENT EXECUTE FUNCTION embedding_seals_shift();

DROP TRIGGER IF EXISTS trg_embedding_segments_seals_trunc ON embedding_segments;
CREATE TRIGGER trg_embedding_segments_seals_trunc
AFTER TRUNCATE ON embedding_segments
FOR EACH STATEMENT EXECUTE FUNCTION embedding_seals_shift();

-- The one recount: the delta's backfill, and the repair after anything
-- that wrote segments with the triggers off (session_replication_role =
-- replica, ALTER TABLE … DISABLE TRIGGER — a hand backfill's speed-up):
-- such a write moves no count, and only this puts them right. Writers and
-- another recount wait for it (SHARE ROW EXCLUSIVE), readers do not.
CREATE OR REPLACE FUNCTION embedding_seals_recount() RETURNS void AS $$
BEGIN
    -- a snapshot older than the lock would miss what committed while it waited
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'embedding_seals_recount() counts under READ COMMITTED only, not %',
            current_setting('transaction_isolation');
    END IF;
    LOCK TABLE embedding_segments IN SHARE ROW EXCLUSIVE MODE;
    DELETE FROM embedding_seals;
    INSERT INTO embedding_seals (embedding_id, segments, unsigned, stamped)
    SELECT es.embedding_id, count(*),
           count(*) FILTER (WHERE es.signature IS NULL),
           count(*) FILTER (WHERE es.signature IS NOT NULL AND es.batch_root IS NOT NULL)
      FROM embedding_segments es
      JOIN embeddings e ON e.id = es.embedding_id   -- orphans a replica-mode delete left get no row
     GROUP BY es.embedding_id;
END $$ LANGUAGE plpgsql;

-- The notary's wake reads the bundles owing a seal, and none of the rest.
CREATE INDEX IF NOT EXISTS idx_embedding_seals_unsigned
    ON embedding_seals (embedding_id) WHERE unsigned > 0;

-- The instruments record (2026-11-10): the instrument tagger's raw score per
-- label (backend/ensemble_instruments.py), one row per track, signed as a
-- record of its own (record_sig.instruments_payload) under the same
-- whole-track content address as the features — the expensive pass, often
-- authored by another node, so a change of the features' format never takes
-- its seals with it. The whole map under one seal: readers threshold its
-- values per label (`?|`, `->>`), rows would need a parent row for the seal
-- anyway. analysis_version is the tagger's methodology
-- (ensemble_instruments.INSTRUMENTS_ANALYSIS_VERSION), not the features'.
-- Until 2026-11-10 the map was a column of audio_features, inside the
-- features seal (delta 056 moved it).
CREATE TABLE IF NOT EXISTS track_instruments (
    id SERIAL PRIMARY KEY,
    track_id UUID NOT NULL UNIQUE REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    instruments JSONB NOT NULL,
    analysis_source_id INTEGER REFERENCES analysis_sources(id) ON DELETE SET NULL,
    analysis_version SMALLINT NOT NULL,
    author_pubkey CHAR(64),
    signature     CHAR(128),
    batch_root    CHAR(64) REFERENCES signing_batches(batch_root),
    merkle_proof  JSONB,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_ti_map CHECK (jsonb_typeof(instruments) = 'object')
);
CREATE INDEX IF NOT EXISTS idx_track_instruments_instruments
    ON track_instruments USING gin (instruments);
CREATE INDEX IF NOT EXISTS idx_track_instruments_analysis_source
    ON track_instruments (analysis_source_id);
CREATE INDEX IF NOT EXISTS idx_track_instruments_unstamped
    ON track_instruments (id) INCLUDE (signature)
    WHERE signature IS NOT NULL AND batch_root IS NULL;
CREATE INDEX IF NOT EXISTS idx_track_instruments_unsigned
    ON track_instruments (track_id) WHERE signature IS NULL;

CREATE OR REPLACE FUNCTION seal_guard_track_instruments() RETURNS trigger AS $$
BEGIN
    IF (NEW.instruments::text IS DISTINCT FROM OLD.instruments::text
        OR NEW.analysis_version IS DISTINCT FROM OLD.analysis_version
        OR NEW.analysis_source_id IS DISTINCT FROM OLD.analysis_source_id)
       AND NEW.signature IS NOT DISTINCT FROM OLD.signature THEN
        NEW.author_pubkey := NULL;
        NEW.signature     := NULL;
        NEW.batch_root    := NULL;
        NEW.merkle_proof  := NULL;
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_track_instruments_seal_guard ON track_instruments;
CREATE TRIGGER trg_track_instruments_seal_guard
BEFORE UPDATE ON track_instruments
FOR EACH ROW EXECUTE FUNCTION seal_guard_track_instruments();

-- ============================================================
-- Sync refusals (2026-12-01, NODE-FIXES-2 B-212): a segment bundle a peer
-- offered that this node's import gate refused on what its seals cover alone
-- (off the grid, a segment's dimensions, the unit band) and whose every seal
-- checks out — its author's own, which any peer serving those seals serves
-- unchanged —, by what it is: its track and the digest of its seals (md5
-- over each segment's signature and batch root, in segment order:
-- desktop/p2p/sync_queries.seals_digest, the inventory's own column), and
-- the gate's rule revision that refused it (desktop/sync_client.GATE_REV).
-- The planner asks no peer for a bundle whose digest a refusal under this
-- revision names: "nothing pulled only to be dropped" holds for a refused
-- bundle too, asked again only when its seals change (another author, a
-- re-analysis, a re-stamp) or the gate does. Since 2026-12-15
-- (LYRIC-SEALS-1, B-463) a lyric vector set too: refused on its text rule, a
-- vector's dimensions or the unit sphere, every chunk's seal checking out,
-- by the same digest over its chunks (the inventory's fifth lyrics field).
-- A record whose seals do not check out is never remembered. State about
-- records, never about peers; never synced.
-- ============================================================

CREATE TABLE IF NOT EXISTS sync_refusals (
    track_id    UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    seal_digest CHAR(32) NOT NULL,
    gate_rev    SMALLINT NOT NULL,
    reason      TEXT NOT NULL,
    refused_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (track_id, seal_digest)
);

-- ============================================================
-- Analysis pace (2026-11-11): what each analysis pass costs on this
-- machine — the sonic pass (the fingerprint, the segment grid, CLAP,
-- librosa) and the instrument pass (the AST+PaSST tagger). Per pass, device
-- and core count (a GPU added is another machine), the batches it finished
-- here, their audio and their wall time summed: the pace is wall seconds per
-- minute of audio, the mean of the batches weighed by their audio. The
-- instrument pass's estimate on the Library screen reads it
-- (backend/analysis_pace.py). A fact about this machine: never synced,
-- never signed.
-- ============================================================

DO $$ BEGIN
    CREATE TYPE analysis_pass AS ENUM ('sonic', 'instruments');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE compute_device AS ENUM ('cuda', 'mps', 'cpu');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS analysis_pace (
    pass analysis_pass NOT NULL,
    device compute_device NOT NULL,
    cores SMALLINT NOT NULL,
    -- the CPUs the background's model work ran on (hardware_profile
    -- .share_width): a weak supply's one CPU is a pace of its own (097)
    share SMALLINT NOT NULL,
    batches INTEGER NOT NULL,
    audio_seconds DOUBLE PRECISION NOT NULL,
    wall_seconds DOUBLE PRECISION NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (pass, device, cores, share),
    CONSTRAINT chk_analysis_pace CHECK (cores > 0 AND share > 0 AND batches > 0
                                        AND audio_seconds > 0 AND wall_seconds >= 0)
);

-- -- Enrichment seals (Phase B) --------------------------------------------
--
-- The enrichment tables are defined further down; these columns and guards are
-- applied to them at the end of this file, where they exist. Kept as one block
-- so the seal story reads in one place.

-- ============================================================
-- Metadata tables (UUID FKs)
-- ============================================================

CREATE TABLE IF NOT EXISTS artist_bios (
    id SERIAL PRIMARY KEY,
    artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    source VARCHAR(50) NOT NULL,
    summary TEXT,
    content TEXT,
    url TEXT,
    listeners INTEGER,
    playcount BIGINT,
    -- How long each of Last.fm's three answers may be kept: the Worker's
    -- expires_at of getInfo, getTopTags and getSimilar (LASTFM-WORKER-2). A
    -- part past it is asked again by the top set and by a page or a show
    -- (sql_queries.ARTIST_LASTFM_EXPIRED); an unengaged artist's layer goes
    -- once all three passed and no page opened him within 30 days
    -- (lastfm_layer.keep_to_cap)
    info_expires_at TIMESTAMPTZ,
    tags_expires_at TIMESTAMPTZ,
    similar_expires_at TIMESTAMPTZ,
    -- When a person last opened his page (lastfm.ask_page), at most once a day
    opened_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_artist_bios UNIQUE (artist_id, source),
    CONSTRAINT chk_has_bio CHECK (summary IS NOT NULL OR content IS NOT NULL OR listeners IS NOT NULL OR playcount IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS artist_tags (
    id SERIAL PRIMARY KEY,
    artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    tag_id UUID NOT NULL REFERENCES tags(id) ON DELETE CASCADE ON UPDATE CASCADE,
    weight INTEGER NOT NULL CHECK (weight >= 0 AND weight <= 100),
    source VARCHAR(50) NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_artist_tags UNIQUE (artist_id, tag_id, source)
);

CREATE TABLE IF NOT EXISTS similar_artists (
    id SERIAL PRIMARY KEY,
    artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    similar_artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    match_score NUMERIC(5, 4) NOT NULL CHECK (match_score >= 0 AND match_score <= 1),
    source VARCHAR(50) NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_similar_artists UNIQUE (artist_id, similar_artist_id, source),
    CONSTRAINT chk_not_self_similar CHECK (artist_id != similar_artist_id)
);

CREATE TABLE IF NOT EXISTS genre_descriptions (
    id SERIAL PRIMARY KEY,
    genre_id UUID NOT NULL REFERENCES genres(id) ON DELETE CASCADE ON UPDATE CASCADE,
    source VARCHAR(50) NOT NULL,
    summary TEXT,
    content TEXT,
    url TEXT,
    -- The Worker's expires_at of the tag.getInfo answer, and when a person
    -- last opened the genre's page (as artist_bios, LASTFM-WORKER-2)
    expires_at TIMESTAMPTZ,
    opened_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_genre_descriptions UNIQUE (genre_id, source),
    CONSTRAINT chk_has_description CHECK (summary IS NOT NULL OR content IS NOT NULL)
);

-- Album prose, same shape as artist_bios / genre_descriptions. LOCAL-ONLY for
-- the same reason album_genres is: albums never sync by UUID, so this carries
-- no seal columns and stays out of the sync contour. Not embedded for search
-- either — it is display text, not a retrieval signal. Readers resolve it with
-- a release-group fallback (albums.musicbrainz_id) so a remaster shows the
-- description written against another edition of the same record.
--
-- summary/content follow artist_bios' contract, which the UI depends on:
-- content is the FULL text and MUST START with summary verbatim. The reader
-- renders summary and swaps in content in place behind "See more", so two
-- independently written texts read as the prose being replaced mid-sentence.
CREATE TABLE IF NOT EXISTS album_descriptions (
    id SERIAL PRIMARY KEY,
    album_id UUID NOT NULL REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    source VARCHAR(50) NOT NULL,
    summary TEXT,
    content TEXT,
    url TEXT,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_album_descriptions UNIQUE (album_id, source),
    CONSTRAINT chk_has_album_description CHECK (summary IS NOT NULL OR content IS NOT NULL)
);

-- Curated cold-start picks: the 52-album seed layer a fresh node imports at
-- first start (backend/seed_import.py) so Home has recommendations before
-- the first listen. LOCAL-ONLY like album_descriptions — albums never sync
-- by UUID. tier: 1 = list A (bridge gems), 2 = list B (taste palette),
-- 3 = honourable mentions, 4 = rotation pool. rank = global 1..52 curation
-- order. Emptied only by the explicit "Remove phantom layer" action, which
-- un-pins the layer from Home.
CREATE TABLE IF NOT EXISTS seed_picks (
    album_id UUID PRIMARY KEY REFERENCES albums(id) ON DELETE CASCADE ON UPDATE CASCADE,
    tier SMALLINT NOT NULL CHECK (tier BETWEEN 1 AND 4),
    rank SMALLINT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- The seed import's attempt, one row per bundle version (bundle.json's):
-- written open (ended_at NULL) before the bundle is read, closed at its end —
-- `complete` with the seed_v{N} marker, `incomplete` when it came short with
-- the process alive. One a start finds open was cut off (killed for memory, a
-- power cut): not run again at that start, said, and run by the owner's Load
-- again or once under another `release` (backend/seed_import.py). NULL
-- `release`: a tree stating none; NULL `memory_mib`: no reading.
DO $$ BEGIN
    CREATE TYPE seed_attempt_outcome AS ENUM ('complete', 'incomplete');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS seed_attempts (
    version SMALLINT PRIMARY KEY,
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    outcome seed_attempt_outcome,
    attempts SMALLINT NOT NULL,
    release TEXT,
    memory_mib INTEGER,
    by_owner BOOLEAN NOT NULL,
    CONSTRAINT chk_seed_attempt_closed CHECK ((ended_at IS NULL) = (outcome IS NULL))
);

-- Generic key/value store for app-level user preferences. Keys are
-- dotted strings (e.g. 'hqplayer.favorite_filters') and the value
-- carries whatever JSON the feature needs. Single-row-per-key by
-- design; no per-account isolation because the launcher is
-- single-user. Add new namespaces by inventing a key prefix.
CREATE TABLE IF NOT EXISTS user_settings (
    key TEXT PRIMARY KEY,
    value JSONB NOT NULL,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- ============================================================
-- What the node asked of the host agent and what the agent answered
-- (backend/host_channel.py, scripts/host_agent.py): one row per verb. A
-- request is an empty file named for the verb in the folder the agent
-- watches; its answer comes back signed with the channel's key through the
-- node's own API, and a page reads it here. A fact about this machine: never
-- synced, never signed.
-- ============================================================

DO $$ BEGIN
    -- hqplayer*: HQPlayer on this machine (HQP-SERVICE-1) — a look, the acts on
    -- the one unit the host recorded, and its settings written to its files;
    -- power: the supply's negotiated current, read by the host (MORE-BUILD-1);
    -- reboot, poweroff: the machine restarted or turned off, the node stopped
    -- first; stop: the node alone stopped, the machine left on (PI-POWER-1)
    CREATE TYPE host_verb AS ENUM ('check', 'update', 'diagnostics', 'hqplayer', 'hqplayer-start',
                                   'hqplayer-stop', 'hqplayer-restart', 'hqplayer-set', 'power',
                                   'reboot', 'poweroff', 'stop');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE host_outcome AS ENUM ('current', 'offered', 'rewrite', 'updated', 'undone',
                                      'done', 'refused', 'floor', 'failed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    -- An update's stages the host agent says while the node still runs
    -- (scripts/host_agent.verb_update): the release's signature checked, its
    -- image downloaded or built here, the node stopped for the database's copy
    CREATE TYPE host_update_stage AS ENUM ('verify', 'download', 'build', 'stop');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS host_requests (
    verb host_verb PRIMARY KEY,
    asked_at TIMESTAMPTZ,
    outcome host_outcome,
    detail TEXT,
    release TEXT,
    report TEXT,
    answered_at TIMESTAMPTZ,
    -- The checkout the agent ran from when it answered (SAUTIUM-WHERE-1,
    -- B-303): the folder the page's words say a `./sautium` command in
    root TEXT,
    -- The update's row alone (UPDATE-STAGES-1, B-412). The stage the agent
    -- said it entered, as it entered it, since the last ask (an ask clears
    -- it); `stage_bytes`, the download's size at most
    stage host_update_stage,
    stage_at TIMESTAMPTZ,
    stage_bytes BIGINT CHECK (stage_bytes > 0),
    -- What the agent measured of its last update on this machine: the
    -- database's copy (its size, its time) and the rest of the time the
    -- node was away (its stop, its start): the expected length of the next
    copied_bytes BIGINT CHECK (copied_bytes >= 0),
    copy_seconds REAL CHECK (copy_seconds >= 0),
    restart_seconds REAL CHECK (restart_seconds >= 0)
);

-- The pairing codes this node minted (device_auth.issue_pin; SEC-LOWS-1,
-- 2026-12-01): the SHA-256 of each, the newest _MINTED_KEEP kept — newest by
-- `seq`, the order they were minted in, never the clock (a board with no RTC
-- sets it back at its boot). A wrong code among them is the owner's own older
-- link — a QR in a photo, a tab left open across a restart — not a guess, and
-- not told. A table, not the process: before it a restart forgot them, and
-- the owner's older link was told as someone guessing. A digest of a 140-bit
-- code that expired says nothing of the code that pairs now.
CREATE TABLE IF NOT EXISTS pairing_codes (
    digest BYTEA PRIMARY KEY,
    seq BIGINT GENERATED ALWAYS AS IDENTITY
);

-- The sign-in links paired browsers made (device_auth.mint_link; AUTH-LOWS-1,
-- 2026-12-13): the same record as pairing_codes' for the links, with a keep of
-- its own (device_auth._LINKS_KEEP). Profile › Add a device makes a link at
-- every open, and in the host's record about 1 024 opens pushed the host's
-- older codes out, which were then told as guesses.
CREATE TABLE IF NOT EXISTS sign_in_link_codes (
    digest BYTEA PRIMARY KEY,
    seq BIGINT GENERATED ALWAYS AS IDENTITY
);

-- The library's folders (LIBRARY-FOLDERS-1, 2026-11-26): every folder the
-- person has given the library — picked under the roots in the Web UI, added
-- in the launcher's window, or named in the node's .env — several at once.
-- `path` is the folder as media_files.file_path spells it (forward slashes, no
-- trailing separator): the prefix of every file it holds, and its identity.
-- Under the folder disks are mounted in, the path carries the filesystem's
-- UUID (the automount's and the setup's own mount point), so a disk keeps its
-- folder whoever mounts it and wherever it is plugged; elsewhere it is the
-- path the person gave. No folder lies inside another (the one writer,
-- library_root.add, refuses the inner and merges the outer under a lock of
-- this table). Whether a folder answers now is the process's look, never
-- stored. `label`: the disk's label as it was last read (a stranger's text,
-- for the page alone) — the automount removes its own copy with the disk, and
-- the row of a disk that is out still names it.
CREATE TABLE IF NOT EXISTS library_folders (
    id SERIAL PRIMARY KEY,
    path TEXT NOT NULL,
    label TEXT,
    added_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    -- What the last walk of the whole folder read its files' tags under
    -- (scanner.TAGS_READ_REV) and handed its pictures in under
    -- (folder_pictures.SEEN_REV). NULL: no walk has, or it is to be read again.
    tags_read_rev SMALLINT,
    pictures_seen_rev SMALLINT,
    CONSTRAINT library_folders_path UNIQUE (path)
);

-- The settings rows the assistant's own queries read (assistant_queries.
-- active_hqp_endpoint). The assistant's login (desktop/db_init.ASSISTANT_ROLE)
-- reads this view, never the table, whose other rows hold keys and tokens.
-- A security barrier: a condition the reader adds sees only the rows it lets through.
CREATE OR REPLACE VIEW assistant_settings WITH (security_barrier = true) AS
    SELECT key, value FROM user_settings
     WHERE key IN ('output.type', 'hqplayer.host', 'hqplayer.port');

-- The agents' SQL tool runs its query here (mcp/postgres_server.py). The
-- caller's text is opened as a cursor (OPEN ... FOR EXECUTE), which
-- PostgreSQL does only for ONE statement that returns rows, and read one row
-- at a time (a FOR loop prefetches them by tens); the rows that fit come
-- back -- the array's brackets and commas counted -- and, when more matched,
-- one last row naming what cut them: 'rows' (the cap) or 'size' (the
-- budget). A row whose stored size is past eight times what is left of the
-- budget is cut before its JSON is made: no text renders that much smaller
-- than its storage. The schema's, run with the caller's rights: the tool's
-- login (desktop/db_init.ASSISTANT_ROLE) creates nothing, not even in pg_temp.
CREATE OR REPLACE FUNCTION sautium_query(q text, cap integer, budget integer)
RETURNS TABLE (answer_row text, cut text)
LANGUAGE plpgsql AS $$
DECLARE
    curs refcursor;
    r record;
    n integer := 0;
    used bigint := 2;
BEGIN
    OPEN curs FOR EXECUTE q;
    LOOP
        FETCH curs INTO r;
        EXIT WHEN NOT FOUND;
        IF n = cap THEN
            answer_row := NULL; cut := 'rows'; RETURN NEXT; RETURN;
        END IF;
        IF pg_column_size(r) > 8 * (budget - used) + 1024 THEN
            answer_row := NULL; cut := 'size'; RETURN NEXT; RETURN;
        END IF;
        answer_row := row_to_json(r)::text;
        used := used + length(answer_row) + CASE WHEN n > 0 THEN 1 ELSE 0 END;
        IF used > budget THEN
            answer_row := NULL; cut := 'size'; RETURN NEXT; RETURN;
        END IF;
        n := n + 1;
        cut := NULL;
        RETURN NEXT;
    END LOOP;
END
$$;

CREATE TABLE IF NOT EXISTS external_metadata (
    id SERIAL PRIMARY KEY,
    entity_type metadata_entity_type NOT NULL,
    entity_id TEXT NOT NULL,                          -- polymorphic: UUID for artist/album/track, int for genre
    source VARCHAR(50) NOT NULL,
    metadata_type metadata_kind NOT NULL,
    data JSONB NOT NULL,
    fetched_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    fetch_status fetch_status DEFAULT 'success',
    error_message TEXT,
    CONSTRAINT uq_external_metadata UNIQUE (entity_type, entity_id, source, metadata_type)
);

-- ============================================================
-- Chat / session history
-- ============================================================

CREATE TABLE IF NOT EXISTS chat_sessions (
    id SERIAL PRIMARY KEY,
    title VARCHAR(500),
    -- per-CLI-agent resume handles: each agent keeps its own thread,
    -- so switching providers mid-session resumes the right one
    claude_session_id VARCHAR(100),
    codex_thread_id VARCHAR(100),
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id SERIAL PRIMARY KEY,
    session_id INTEGER NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE ON UPDATE CASCADE,
    role chat_role NOT NULL,
    content TEXT NOT NULL,
    tracks_data JSONB,
    blocks_data JSONB,
    model VARCHAR(100),
    filters_detected JSONB,
    retrieval_log JSONB,
    tracks_retrieved INTEGER,
    is_not_relevant BOOLEAN DEFAULT FALSE,
    feedback_comment TEXT,
    feedback_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT now(),
    -- How an assistant's reply ended (backend/providers/base.ReplyEnd): the
    -- fact alone — which replies go back to the model as history is
    -- routers/chat._history's rule. A user's message is always 'whole'.
    ended reply_end NOT NULL DEFAULT 'whole'
);

-- Idempotent column-add for existing installs that pre-date blocks_data.
ALTER TABLE chat_messages
    ADD COLUMN IF NOT EXISTS blocks_data JSONB;

-- ============================================================
-- Listening history
-- ============================================================

CREATE TABLE IF NOT EXISTS listening_history (
    id SERIAL PRIMARY KEY,
    media_file_id INTEGER REFERENCES media_files(id) ON DELETE SET NULL,
    track_id UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    started_at TIMESTAMPTZ NOT NULL,
    ended_at TIMESTAMPTZ,
    duration_listened NUMERIC(10, 2) CHECK (duration_listened >= 0),
    percent_listened NUMERIC(5, 2) CHECK (percent_listened >= 0 AND percent_listened <= 100),
    completed BOOLEAN DEFAULT FALSE,
    skipped BOOLEAN DEFAULT FALSE,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    -- Who recorded the listen: this node's player, or the owner's imported
    -- history — Last.fm's (backend/lastfm_history.py) or ListenBrainz's
    -- (backend/listenbrainz_history.py). An imported listen is a completed
    -- scrobble bound to a canonical track; it gives way to the native row of
    -- the same listen (play_stats.same_listen), and of two imports of one
    -- listen the one placed first is kept. "Remove imported history" removes
    -- one source's.
    source listen_source NOT NULL DEFAULT 'sautium'
);

CREATE TABLE IF NOT EXISTS local_play_stats (
    track_id UUID PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    play_count INTEGER NOT NULL DEFAULT 0,
    skip_count INTEGER NOT NULL DEFAULT 0,
    total_listen_time NUMERIC(12, 2) NOT NULL DEFAULT 0,
    avg_percent_listened NUMERIC(5, 2) NOT NULL DEFAULT 0,
    last_played_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT chk_lps_play_count CHECK (play_count >= 0),
    CONSTRAINT chk_lps_skip_count CHECK (skip_count >= 0),
    CONSTRAINT chk_lps_listen_time CHECK (total_listen_time >= 0),
    CONSTRAINT chk_lps_avg_pct CHECK (avg_percent_listened >= 0 AND avg_percent_listened <= 100)
);

-- The canon's word that a track's uuid became another's, kept in the
-- rewrite's own transaction (canon.identity._update_track_uuid, the identity
-- migration's bulk rename). What holds a track's uuid of its own reads
-- through it: a streamed slot keeps the uuid its outputs know its stream by,
-- and its listen is written on the track that uuid is now (playback.tracker,
-- B-146); the stored queue is re-pointed at the backend's start, which drops
-- every row that re-point read — the map lives one process's life, no age
-- and no timer (playback.manager.repoint_stored_queue). No foreign key: the
-- old uuid is gone, and the new one may be rewritten in its turn — the next
-- row of the chain.
CREATE TABLE IF NOT EXISTS track_rewrites (
    old_id UUID PRIMARY KEY,
    new_id UUID NOT NULL,
    rewritten_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The demo channel (YouTube) streams a track in full at most ONCE: the row is
-- written the moment a listen passes 90 %, and from then on the track does
-- not stream from it again (no excerpt stands in since 2026-12-21,
-- PREVIEW-OUT-1). One row per track; on a life-data merge the earliest
-- listen wins. provider is VARCHAR, not an enum — provider ids are plugin ids.
CREATE TABLE IF NOT EXISTS demo_plays (
    track_id UUID PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    provider VARCHAR(32) NOT NULL,
    played_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ============================================================
-- Listening sessions (queue-lifetime snapshots for the Home shelf)
-- ============================================================
-- A session is one queue lifetime. Each destructive play endpoint
-- (play-track / play-album / play-similar / play-tracks / radio-start)
-- archives the previous queue as a snapshot and opens a new active session
-- — play-session, a Play from Listening history, makes the session it plays
-- the active one again, whose archive grows its snapshot and never shrinks
-- it (since 2026-12-20, B-503). ended_at IS NULL ⇔ active; the partial unique index
-- enforces at most one active session at a time. The card cover is
-- denormalised from the first snapshot track so the Home shelf renders
-- without a join: cover_id (owned art) OR cover_url (a phantom album's CAA
-- art, which is not a covers(id) row). origin records how the queue started
-- — the one fact HQPlayer (source of truth for the live queue) does not know.
-- seed_track_id is the logical seed (owned AND phantom); seed_media_file_id is
-- the owned-only physical file (mirrors listening_history's dual key).
-- origin_album_id is the album the queue was started FROM: the album itself
-- for an album session, the album the seed row was clicked on for a track
-- session (a canonical track sits on every album that lists it — the card's
-- cover must be that edition's, not an arbitrary one). NULL for radio/mix.
CREATE TABLE IF NOT EXISTS listening_sessions (
    id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    origin             session_origin NOT NULL,
    title              TEXT,
    subtitle           TEXT,
    cover_id           UUID REFERENCES covers(id) ON DELETE SET NULL,
    cover_url          TEXT,
    origin_album_id    UUID REFERENCES albums(id) ON DELETE SET NULL ON UPDATE CASCADE,
    seed_track_id      UUID REFERENCES tracks(id) ON DELETE SET NULL ON UPDATE CASCADE,
    seed_media_file_id INTEGER REFERENCES media_files(id) ON DELETE SET NULL,
    track_count        INTEGER NOT NULL DEFAULT 0,
    started_at         TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ended_at           TIMESTAMPTZ,
    created_at         TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    -- 'lastfm' / 'listenbrainz' = a card generated from imported listens (a
    -- projection of them, rebuilt with them — playback/sessions.
    -- rebuild_imported_sessions — its source the first listen's), not a queue
    -- this node played.
    source             listen_source NOT NULL DEFAULT 'sautium',
    -- The spans of time the session was the live queue, once a Play from
    -- Listening history went on with it (B-503, 2026-12-20): that session is
    -- the active one again — ended_at NULL, its last span open — and its
    -- archive grows the snapshot, so started_at is its first start and
    -- ended_at its last end. NULL for one never continued: its one span is
    -- started_at to ended_at (sql_queries.live_spans reads both).
    -- What a listen's time is read against (the radio and mix listens the
    -- artist kin's sittings leave out), and what the life merge unions.
    live_spans         TSTZMULTIRANGE,
    CONSTRAINT chk_listening_sessions_track_count CHECK (track_count >= 0)
);

-- Per-session track snapshot, written when the session is archived; a
-- session a Play from Listening history went on with keeps every slot it
-- had and gains the queue's new ones after them (B-503,
-- playback.sessions.grown_snapshot). Source-agnostic dual key (mirrors listening_history): track_id
-- (UUID, the logical identity, owned AND phantom) is the real key;
-- media_file_id is the owned-only physical file, NULL for streamed phantoms.
-- media_file_id ON DELETE SET NULL — a removed owned file must not erase
-- session history now that track_id carries identity (track_count is the
-- stored snapshot, intentionally not re-derived). album_id is the album the
-- slot was queued FROM (the canonical queue's QueueItem.album_id): a track
-- sits on every album that lists it, so the snapshot keeps the edition the
-- listener actually pressed — it is what groups a session's tracklist by
-- album and what a replay hands back to the streaming resolver.
CREATE TABLE IF NOT EXISTS session_tracks (
    session_id     UUID NOT NULL REFERENCES listening_sessions(id) ON DELETE CASCADE,
    position       INTEGER NOT NULL,
    track_id       UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    media_file_id  INTEGER REFERENCES media_files(id) ON DELETE SET NULL,
    album_id       UUID REFERENCES albums(id) ON DELETE SET NULL ON UPDATE CASCADE,
    -- Where the session's listen stopped: the second of this slot that last
    -- sounded (playback.tracker.stop_in), on one slot of a session at most;
    -- NULL on every slot when it was heard to its end, never played, or
    -- archived before 2026-11-25. On the slot, so the slot's deletion takes
    -- it along. Life data: the history page's blue dot and its Resume.
    stop_seconds   NUMERIC(10, 2) CHECK (stop_seconds >= 0),
    PRIMARY KEY (session_id, position)
);

-- ============================================================
-- Last.fm listening-history import (backend/lastfm_history.py,
-- backend/canon/scrobbles.py) — LOCAL-ONLY, like the rest of the Last.fm
-- layer: never synced, shared or seeded.
-- ============================================================

-- The walk over one Last.fm account's scrobbles (user.getRecentTracks,
-- newest → oldest, through the network's Worker). username is lowercased: a
-- different account is a fresh row, and the walk resumes from walk_cursor_at
-- after a restart. A walk reads at most the Worker's bound of listens (the
-- newest 5 000 at LASTFM-WORKER-1); older_left: how many it left on Last.fm,
-- summed over the walks, NULL for none — the import screen points to
-- ListenBrainz's own Last.fm importer for them.
-- watermark_at: every scrobble at or before it has been fetched.
-- walk_top_at: the fixed upper bound of the walk in progress (NULL when
-- idle); walk_cursor_at: how far down it has committed. reading_since: a
-- session is reading pages now (set when it starts, cleared when it stops and
-- at every backend start) — the waiting names stay out of the MB slice
-- stream meanwhile (mb_slice_queries.pending_slice_names), so no request is
-- drawn from the newest scrobbles alone.
CREATE TABLE IF NOT EXISTS lastfm_import (
    username       TEXT PRIMARY KEY,
    watermark_at   TIMESTAMPTZ,
    walk_top_at    TIMESTAMPTZ,
    walk_cursor_at TIMESTAMPTZ,
    walk_total     INTEGER,
    walk_fetched   INTEGER NOT NULL DEFAULT 0,
    last_sync_at   TIMESTAMPTZ,
    last_error     TEXT,
    reading_since  TIMESTAMPTZ,
    older_left     INTEGER CHECK (older_left > 0)
);

-- The Last.fm calls the network's Worker made for this node (LASTFM-LAZY-1,
-- 2026-12-09; statistics since LASTFM-WORKER-1, 2026-12-10 — the budget is
-- the Worker's, lastfm_shares): per calendar month (UTC) and lane, one for
-- each answer the Worker said it charged (backend/lastfm._heard). The lanes:
-- a person looking, the background's fill, the history import, the
-- scrobbles (and the connection's auth.getSession), the now-playing.
-- Node-local, never synced.
DO $$ BEGIN
    CREATE TYPE lastfm_lane AS ENUM ('person', 'background', 'history', 'scrobble', 'nowplaying');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS lastfm_calls (
    month  DATE        NOT NULL,          -- the month's first day, UTC
    lane   lastfm_lane NOT NULL,
    calls  INTEGER     NOT NULL DEFAULT 0 CHECK (calls >= 0),
    PRIMARY KEY (month, lane)
);

-- The Worker's last word on this node's share of each of its lanes
-- (LASTFM-WORKER-1, 2026-12-10; backend/lastfm._heard, _spent), about the key
-- whose birth certificate signed the request (`node_pubkey`): a word about
-- another key — the one this node held before a rotation — is never read, so
-- the new key's lanes are asked afresh. What the node spent of it in its 32
-- days and what it may (NULL where the word named none: the network's lane
-- full), when the word renews (the node's 32 days end and its count starts
-- over — or the next day, while it has spent nothing: the level its share is
-- read from moves with the others' spends), for a word at the share the first
-- instant before then the others' 32 days ending would carry it further (the
-- word renews then too), when the Worker last called Last.fm for it in the
-- lane — the scrobbles' even pace counts from it; a refusal, or a turn given
-- back unasked, makes no call — and after a refusal the time it frees, and
-- whose limit it was (`refused_own`: this node's share, or the network's
-- lane): nothing asks in that lane before it (lastfm.budget_left). Every
-- instant is this machine's: the Worker's, less its clock's lead on this
-- one's, which each of its answers says (`now`). This machine › Background
-- work says the lookups' (lastfm.share). Node-local.
DO $$ BEGIN
    CREATE TYPE lastfm_share_lane AS ENUM ('lookup', 'history', 'scrobble', 'connect', 'nowplaying');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS lastfm_shares (
    lane        lastfm_share_lane NOT NULL,
    node_pubkey TEXT        NOT NULL,
    spent       INTEGER     NOT NULL CHECK (spent >= 0),
    share       INTEGER     CHECK (share >= 0),
    renews_at   TIMESTAMPTZ,
    moves_at    TIMESTAMPTZ,
    frees_at    TIMESTAMPTZ,
    refused_own BOOLEAN,
    called_at   TIMESTAMPTZ,
    PRIMARY KEY (lane, node_pubkey)
);

-- Sautium's listens on their way to the person's Last.fm profile
-- (backend/lastfm_scrobbles.py, LASTFM-WORKER-1): written at the scrobble
-- rule's point for the account connected then, deleted once Last.fm answered
-- for it, sent through the Worker in batches of up to 50 by one consumer
-- woken by events (the listening paused or stopped, 50 waiting, a start, a
-- connection, the switch turned on), at the times the Worker's words name
-- (the lane's turn, a hold's end) and when plays set aside come back: a
-- batch's plays that Last.fm's word on a play (its error 6) left unresolved
-- once the batch's calls were spent wait until `next_try` — two of the lane's
-- turns, or as long again as they have waited — so the plays behind them go
-- first. A row past two weeks — what Last.fm takes a scrobble for — or of an
-- account no longer the one connected is dropped. LOCAL-ONLY.
CREATE TABLE IF NOT EXISTS lastfm_outbox (
    listened_at TIMESTAMPTZ PRIMARY KEY,
    username    TEXT NOT NULL,
    artist      TEXT NOT NULL,
    title       TEXT NOT NULL,
    album       TEXT,
    duration_s  INTEGER CHECK (duration_s BETWEEN 1 AND 86400),
    queued_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    next_try    TIMESTAMPTZ
);

-- Our own similar artists (ARTIST-KIN-1, 2026-12-09): for a seed artist, the
-- artists this node finds close to it, computed here from what the node holds
-- (backend/artist_kin.py) and read by radio's kin arm, Discovery's seed_kin
-- and the artist page ahead of Last.fm's similar_artists. A SCORED row
-- (score and position set) is one of the seed's ranked neighbours on a side:
-- 'library' among the owned artists (sound, MusicBrainz release-group tags,
-- release language, era, mood), 'outward' among the artists this node has a
-- row for (MusicBrainz genres, era, language) — those it does not own for an
-- owned seed, all of them for a seed asked for by its page; its reason is
-- the signal the pair shares most, its detail the words that line names (tags,
-- a language, a decade, instruments). An EDGE row (score NULL) is a stated
-- link of its own, never a score term and of no side: a shared MusicBrainz
-- credit, a membership, a composer played, artists played in the same
-- sittings; its position is its place among the seed's links of that reason,
-- the most attested first. Whether a neighbour is owned is read at the read,
-- never stored. One pair holds at most one scored row and any number of edge
-- rows. Derived and
-- node-local: never signed, synced, carried, in a share file or in the seed;
-- no Last.fm row is read to make it. artist_kin_seeds holds, per seed and
-- per part of its rows (the library list, the outward list, the links, the
-- sittings), the digest of the inputs that part was computed from (a part
-- whose mark is the node's current one is skipped; KIN-IDLE-1, 2026-12-12)
-- and whether a person asked for a not-owned seed by opening its page.
DO $$ BEGIN
    CREATE TYPE artist_kin_side AS ENUM ('library', 'outward');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE artist_kin_reason AS ENUM (
        'sound', 'genres', 'language', 'era', 'mood', 'instruments',
        'recorded_with', 'member', 'member_of', 'plays_songs_by',
        'songs_played_by', 'played_together');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS artist_kin (
    artist_id     UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    kin_artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    reason        artist_kin_reason NOT NULL,
    side          artist_kin_side,   -- the formula that made a scored row; NULL on an edge row
    score         REAL,              -- NULL on an edge row
    position      SMALLINT NOT NULL, -- place in the seed's list of that side, or among its links of that reason
    detail        TEXT[] NOT NULL DEFAULT '{}',
    PRIMARY KEY (artist_id, kin_artist_id, reason),
    CONSTRAINT chk_artist_kin_not_self CHECK (artist_id <> kin_artist_id),
    CONSTRAINT chk_artist_kin_scored CHECK (
        (score IS NULL) = (side IS NULL)
        AND (score IS NULL) = (reason IN ('recorded_with', 'member', 'member_of', 'plays_songs_by',
                                          'songs_played_by', 'played_together')))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_artist_kin_scored
    ON artist_kin (artist_id, kin_artist_id) WHERE score IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_artist_kin_kin ON artist_kin (kin_artist_id);

CREATE TABLE IF NOT EXISTS artist_kin_seeds (
    artist_id     UUID PRIMARY KEY REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    asked         BOOLEAN NOT NULL DEFAULT FALSE,
    computed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    library_mark  BYTEA,
    outward_mark  BYTEA,
    links_mark    BYTEA,
    sittings_mark BYTEA
);

-- One row per artist name the pending scrobbles carry: the canon decision is
-- per name, not per scrobble. name_key = lower(btrim(the credit's head)), the
-- same key mb_slice_fetches uses, so the slice cycle requests it as is.
-- artist_id is the canonical artist the name resolved to (follows canon
-- renames; a deleted artist sends the name back to resolution). touched_at
-- (new evidence) vs checked_at (last attempt) keeps a wake from re-deciding
-- names nothing changed for.
CREATE TABLE IF NOT EXISTS pending_scrobble_artists (
    name_key   TEXT PRIMARY KEY,
    artist_id  UUID REFERENCES artists(id) ON DELETE SET NULL ON UPDATE CASCADE,
    touched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    checked_at TIMESTAMPTZ
);

-- Scrobbles not yet bound to a track: raw strings, kept only while unbound
-- (a bound scrobble becomes a listening_history row and leaves). The key is
-- the scrobble's natural identity, so a re-fetch inserts nothing — and one
-- listen scrobbled to both services under the same strings waits once, under
-- the source that brought it first. `source` is the import it came from, the
-- source its listen is written with. The MBIDs are hints — compared only
-- inside a candidate artist's MB catalogue or against a track this node
-- holds, never stored as anchors: album_mbid is an MB release gid, track_mbid
-- (Last.fm's) often an MB track gid, recording_mbid (ListenBrainz's: the
-- client's own, else ListenBrainz's mapping) a recording gid.
CREATE TABLE IF NOT EXISTS pending_scrobbles (
    played_at   TIMESTAMPTZ NOT NULL,
    artist      TEXT NOT NULL,
    title       TEXT NOT NULL,
    album       TEXT,
    name_key    TEXT NOT NULL REFERENCES pending_scrobble_artists(name_key) ON DELETE CASCADE,
    artist_mbid UUID,
    album_mbid  UUID,
    track_mbid  UUID,
    source      listen_source NOT NULL DEFAULT 'lastfm',
    recording_mbid UUID,
    PRIMARY KEY (played_at, artist, title)
);

-- ListenBrainz listening-history import (backend/listenbrainz_history.py) —
-- LOCAL-ONLY like Last.fm's: never synced, shared or seeded. One row per
-- account (the user name the token validated as, lowercased). The history is
-- read once through ListenBrainz's export (export_*: the job ListenBrainz
-- runs, asked at the connection — export_top_at the moment it covers up to,
-- export_asked the status asks so far, which a restart's waiter resumes its
-- schedule from); every later sync walks /listens down from now to
-- watermark_at minus the late window (walk_*, as lastfm_import's).
-- watermark_at: every listen at or before it has been fetched.
CREATE TABLE IF NOT EXISTS listenbrainz_import (
    username       TEXT PRIMARY KEY,
    watermark_at   TIMESTAMPTZ,
    export_id      BIGINT,
    export_state   listenbrainz_export_state,
    export_top_at  TIMESTAMPTZ,
    export_asked   INTEGER NOT NULL DEFAULT 0,
    walk_top_at    TIMESTAMPTZ,
    walk_cursor_at TIMESTAMPTZ,
    walk_fetched   INTEGER NOT NULL DEFAULT 0,
    last_sync_at   TIMESTAMPTZ,
    last_error     TEXT,
    reading_since  TIMESTAMPTZ
);

-- Sautium's listens on their way to the person's ListenBrainz account
-- (backend/listenbrainz_submit.py): written at the scrobble rule's point,
-- deleted once ListenBrainz said 200, sent by one consumer woken by events.
-- What it would send, in columns: the listen's start, its names, the MBIDs
-- this node held for it, its length. LOCAL-ONLY; Disconnect empties it.
CREATE TABLE IF NOT EXISTS listenbrainz_outbox (
    listened_at    TIMESTAMPTZ PRIMARY KEY,
    artist         TEXT NOT NULL,
    title          TEXT NOT NULL,
    release        TEXT,
    recording_mbid UUID,
    release_mbid   UUID,
    artist_mbids   UUID[] NOT NULL DEFAULT '{}',
    duration_ms    INTEGER CHECK (duration_ms > 0),
    queued_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS track_lyrics (
    id SERIAL PRIMARY KEY,
    track_id UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    source VARCHAR(50) NOT NULL,
    plain_lyrics TEXT,
    synced_lyrics TEXT,
    instrumental BOOLEAN DEFAULT FALSE,
    external_id INTEGER,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(track_id, source)
);

-- The precision a lyric vector was computed at, as its sealed record names
-- it (record_sig.LYRICS_PRECISIONS): the recompute check's threshold
-- depends on it. NULL on a row: not recorded (a vector made before
-- 2026-12-12).
DO $$ BEGIN
    CREATE TYPE lyrics_precision AS ENUM ('fp32', 'bf16', 'fp16');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- A lyric's vectors, one a chunk of its prepared text
-- (lyrics_embeddings.prepare_lyrics_text). Made here from a text this node
-- holds (first-hand), or an author's sealed record the walk pulled
-- (`imported`; LYRICS-VEC-1, 2026-12-12, record_sig.lyrics_vector_payload):
-- what travels is the vector and the text's hash, never the text, a chunk of
-- it or the site's id for it. One author's set a track: a first-hand set
-- beats any imported one, the master's an imported one of another author's,
-- else the first kept stays; an author's newer set replaces its own.
-- halfvec: the record's precision on the wire; a cosine moves by under
-- 1e-4 against vector(1024) over the master's 26k (measured 2026-12-12).
CREATE TABLE IF NOT EXISTS lyrics_embeddings (
    id SERIAL PRIMARY KEY,
    track_id UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    model_id UUID NOT NULL REFERENCES embedding_models(id) ON DELETE CASCADE ON UPDATE CASCADE,
    vector halfvec(1024) NOT NULL,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    -- How many chunks the track's text made: a record names it, so a set
    -- missing one is none
    chunks SMALLINT NOT NULL,
    -- The text's source (track_lyrics.source) and the sha256 of its
    -- prepared form. An imported set's source is LRCLIB by its author's
    -- declaration: no other travels. NULL on a vector of before 2026-12-12
    -- whose text was gone: never signed nor served
    text_source VARCHAR(50),
    text_sha256 CHAR(64),
    -- record_sig.LYRICS_TEXT_RULE the chunks were cut by
    text_rule SMALLINT NOT NULL,
    precision lyrics_precision,
    -- The terms version the seal names (LEGAL-TERMS-1 § 4), set with it
    terms_version SMALLINT,
    imported BOOLEAN NOT NULL DEFAULT false,
    author_pubkey CHAR(64),
    signature     CHAR(128),
    batch_root    CHAR(64) REFERENCES signing_batches(batch_root),
    merkle_proof  JSONB,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(track_id, model_id, chunk_index),
    CONSTRAINT chk_le_chunk CHECK (chunk_index >= 0 AND chunk_index < chunks),
    CONSTRAINT chk_le_text_sha256 CHECK (text_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT chk_le_imported CHECK (NOT imported OR (text_sha256 IS NOT NULL
                                                       AND terms_version IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_lyrics_embeddings_unstamped
    ON lyrics_embeddings (id) INCLUDE (signature)
    WHERE signature IS NOT NULL AND batch_root IS NULL;
CREATE INDEX IF NOT EXISTS idx_lyrics_embeddings_unsigned
    ON lyrics_embeddings (track_id) WHERE signature IS NULL AND NOT imported;

CREATE OR REPLACE FUNCTION seal_guard_lyrics_embeddings() RETURNS trigger AS $$
BEGIN
    -- the track uuid is in the payload: a canon rename or merge sheds it too;
    -- the vector counts as its bytes (seal_guard_embedding_segments)
    IF (halfvec_send(NEW.vector) IS DISTINCT FROM halfvec_send(OLD.vector)
        OR NEW.track_id IS DISTINCT FROM OLD.track_id
        OR NEW.model_id IS DISTINCT FROM OLD.model_id
        OR NEW.chunk_index IS DISTINCT FROM OLD.chunk_index
        OR NEW.chunks IS DISTINCT FROM OLD.chunks
        OR NEW.text_sha256 IS DISTINCT FROM OLD.text_sha256
        OR NEW.text_rule IS DISTINCT FROM OLD.text_rule
        OR NEW.precision IS DISTINCT FROM OLD.precision
        OR NEW.terms_version IS DISTINCT FROM OLD.terms_version)
       AND NEW.signature IS NOT DISTINCT FROM OLD.signature THEN
        NEW.author_pubkey := NULL;
        NEW.signature     := NULL;
        NEW.batch_root    := NULL;
        NEW.merkle_proof  := NULL;
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_lyrics_embeddings_seal_guard ON lyrics_embeddings;
CREATE TRIGGER trg_lyrics_embeddings_seal_guard
BEFORE UPDATE ON lyrics_embeddings
FOR EACH ROW EXECUTE FUNCTION seal_guard_lyrics_embeddings();

-- The versions of the network's terms this node's owner accepted
-- (LEGAL-TERMS-1 § 4; desktop/p2p/terms.py): until one is, the node neither
-- signs, serves nor pulls a lyric vector. Written by the owner's Accept in
-- the Web UI (routers/settings.py, since 2026-12-13, TERMS-1).
CREATE TABLE IF NOT EXISTS terms_accepted (
    version SMALLINT PRIMARY KEY CHECK (version > 0),
    text_sha256 CHAR(64) NOT NULL CHECK (text_sha256 ~ '^[0-9a-f]{64}$'),
    accepted_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The records this node does not serve, by track and kind (since
-- 2026-12-13, TERMS-1): the maintainer's answer to a rightholder's letter
-- (TERMS.md clause 8), written by hand on his own nodes (`python -m
-- withhold`). Every serve path of the kind leaves the track out — the
-- walk's pull and inventory, the holdings filter, the carry's push, the
-- seed and the share file, which all read the pull handlers
-- (desktop/p2p/sync_queries.py WITHHELD). Nothing is deleted: the records
-- stay, signed and searchable here, and a removed row serves them again.
-- Local, never synced.
DO $$ BEGIN
    CREATE TYPE withheld_kind AS ENUM ('lyrics_vector', 'segments', 'audio_features', 'instruments');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS withheld_records (
    track_id    UUID NOT NULL REFERENCES tracks(id) ON DELETE CASCADE ON UPDATE CASCADE,
    kind        withheld_kind NOT NULL,
    -- the maintainer's own words: the letter it answers, its date
    note        TEXT,
    withheld_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (track_id, kind)
);

CREATE TABLE IF NOT EXISTS artist_bio_embeddings (
    id SERIAL PRIMARY KEY,
    artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    model_id UUID NOT NULL REFERENCES embedding_models(id) ON DELETE CASCADE ON UPDATE CASCADE,
    vector vector(1024) NOT NULL,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    -- The rule of the text the chunk was made from
    -- (enrichment_embeddings.BIO_TEXT_RULE; 088): a bio whose chunks are of
    -- an older rule is embedded again by the background pass
    text_rule SMALLINT NOT NULL,
    -- The digest of the stored text the chunks were made from
    -- (enrichment_embeddings.BIO_MD5): a bio is embedded again only when it
    -- differs, so one the layer's cap removed and a page brought back
    -- unchanged costs no forward; NULL, made before the digest (121), reads
    -- as the text stored now until a writer pins it (pin_bio_digests). No
    -- chunk's text is kept: it is Last.fm's (LASTFM-WORKER-2), while the
    -- vector, derived, stays with the cap
    text_md5 UUID,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (artist_id, model_id, chunk_index)
);

CREATE TABLE IF NOT EXISTS genre_desc_embeddings (
    id SERIAL PRIMARY KEY,
    genre_id UUID NOT NULL REFERENCES genres(id) ON DELETE CASCADE ON UPDATE CASCADE,
    model_id UUID NOT NULL REFERENCES embedding_models(id) ON DELETE CASCADE ON UPDATE CASCADE,
    vector vector(1024) NOT NULL,
    chunk_index INTEGER NOT NULL DEFAULT 0,
    -- As artist_bio_embeddings.text_md5 (enrichment_embeddings.GENRE_MD5)
    text_md5 UUID,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (genre_id, model_id, chunk_index)
);

-- ============================================================
-- Indexes
-- ============================================================

-- Embedding indexes (single-column indexes on leading PK/UNIQUE columns omitted — covered by constraint indexes)
CREATE INDEX IF NOT EXISTS idx_embeddings_model_id ON embeddings(model_id);
CREATE INDEX IF NOT EXISTS idx_embeddings_analysis_source ON embeddings(analysis_source_id);
CREATE INDEX IF NOT EXISTS idx_embeddings_vector ON embeddings
    USING hnsw (vector vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- Text embedding indexes
CREATE INDEX IF NOT EXISTS idx_text_embeddings_model_id ON text_embeddings(model_id);
CREATE INDEX IF NOT EXISTS idx_text_embeddings_vector ON text_embeddings
    USING hnsw (vector vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- Lyrics embedding indexes
CREATE INDEX IF NOT EXISTS idx_lyrics_embeddings_model_id ON lyrics_embeddings(model_id);
CREATE INDEX IF NOT EXISTS idx_lyrics_embeddings_vector ON lyrics_embeddings
    USING hnsw (vector halfvec_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- Artist bio embedding indexes
CREATE INDEX IF NOT EXISTS idx_artist_bio_emb_model ON artist_bio_embeddings(model_id);
CREATE INDEX IF NOT EXISTS idx_artist_bio_emb_vector ON artist_bio_embeddings
    USING hnsw (vector vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- Genre description embedding indexes
CREATE INDEX IF NOT EXISTS idx_genre_desc_emb_model ON genre_desc_embeddings(model_id);
CREATE INDEX IF NOT EXISTS idx_genre_desc_emb_vector ON genre_desc_embeddings
    USING hnsw (vector vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- Core table indexes
CREATE INDEX IF NOT EXISTS idx_artists_name_trgm ON artists USING gin (name gin_trgm_ops);
-- An artist by the slice key of its name (lower(btrim(name)), mb_slice_queries.name_key's SQL
-- form): what a fetched slice is for, read at the fetch (LOCAL_ONLY_SQL) and by the one-time
-- marking of the kept blobs.
CREATE INDEX IF NOT EXISTS idx_artists_name_key ON artists (lower(btrim(name)));
CREATE INDEX IF NOT EXISTS idx_artists_verification_status ON artists(verification_status);
CREATE INDEX IF NOT EXISTS idx_artists_artist_type ON artists(artist_type);
CREATE INDEX IF NOT EXISTS idx_artists_gender ON artists(gender);
CREATE INDEX IF NOT EXISTS idx_artists_is_vocalist ON artists(is_vocalist);
CREATE INDEX IF NOT EXISTS idx_artists_last_album_sync ON artists(last_album_sync);
CREATE INDEX IF NOT EXISTS idx_artists_last_mb_sync ON artists(last_mb_sync);
CREATE INDEX IF NOT EXISTS idx_artists_last_similar_sync ON artists(last_similar_sync);

-- Artist members indexes
CREATE INDEX IF NOT EXISTS idx_artist_members_member ON artist_members(member_artist_id);
CREATE INDEX IF NOT EXISTS idx_artist_mbids_artist ON artist_mbids(artist_id);
CREATE INDEX IF NOT EXISTS idx_track_mbids_track ON track_mbids(track_id);
CREATE INDEX IF NOT EXISTS idx_albums_title ON albums(title);
CREATE INDEX IF NOT EXISTS idx_albums_title_trgm ON albums USING gin (title gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_albums_release_year ON albums(release_year);
-- release-group MBID lookups: phantom upsert/reconcile and cross-artist
-- owned checks key on it (~70k phantom rows carry one)
CREATE INDEX IF NOT EXISTS idx_albums_mbid ON albums(musicbrainz_id) WHERE musicbrainz_id IS NOT NULL;
-- an artist's loose tracks: a few rows the canon's passes and the loose
-- rule's step look up among the albums
CREATE INDEX IF NOT EXISTS idx_albums_loose ON albums(id) WHERE loose;
CREATE INDEX IF NOT EXISTS idx_tracks_title ON tracks(title);
-- The sync walk asks a peer that had nothing new for the tracks written since
-- (sync_queries.get_incomplete_since).
CREATE INDEX IF NOT EXISTS idx_tracks_updated_at ON tracks(updated_at);
CREATE INDEX IF NOT EXISTS idx_tracks_title_trgm ON tracks USING gin (title gin_trgm_ops);

-- Latin transliteration indexes for cross-script fuzzy search (Phase 0a).
-- Population: write-time hooks + backfill; the same latinize() runs on the query.
CREATE INDEX IF NOT EXISTS idx_artists_name_latin_trgm ON artists USING gin (name_latin gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_albums_title_latin_trgm ON albums USING gin (title_latin gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_tracks_title_latin_trgm ON tracks USING gin (title_latin gin_trgm_ops);
-- An album is found by its files' own tags too (sql_queries.TypedAlbum)
CREATE INDEX IF NOT EXISTS idx_media_files_album_key_trgm ON media_files USING gin (album_key gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_hqp_library_files_album_key_trgm ON hqp_library_files USING gin (album_key gin_trgm_ops);

-- Phase 0b: CJK multi-form aliases — a second Latin reading for kana-less Han
-- (中森明菜 is stored as its pinyin reading in name_latin; its Japanese reading
-- is kept here) so the name is findable either way. Populated by the name_latin
-- backfill; searched alongside artists.name_latin in /discovery/artists.
CREATE TABLE IF NOT EXISTS artist_name_aliases (
    artist_id UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    alias_latin TEXT NOT NULL,
    source VARCHAR(20) NOT NULL DEFAULT 'cutlet',
    PRIMARY KEY (artist_id, alias_latin)
);
CREATE INDEX IF NOT EXISTS idx_artist_name_aliases_trgm ON artist_name_aliases USING gin (alias_latin gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_tags_name_lower ON tags(name text_pattern_ops);
CREATE INDEX IF NOT EXISTS idx_tags_name_key ON tags(name_key);
CREATE INDEX IF NOT EXISTS idx_genres_name_key ON genres(name_key);

-- Association indexes
CREATE INDEX IF NOT EXISTS idx_track_artists_artist_id ON track_artists(artist_id);
CREATE INDEX IF NOT EXISTS idx_album_artists_artist_id ON album_artists(artist_id);
CREATE INDEX IF NOT EXISTS idx_track_credits_artist ON track_credits(artist_id, role);
CREATE INDEX IF NOT EXISTS idx_album_artists_mbid ON album_artists(mbid) WHERE mbid IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_media_files_recording_mbid ON media_files(recording_mbid) WHERE recording_mbid IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_album_genres_genre_id ON album_genres(genre_id);

-- Physical entity indexes
CREATE INDEX IF NOT EXISTS idx_album_variants_album_id ON album_variants(album_id);
-- Home's "New in my collection" key, as the query orders by it: a page of
-- the shelf reads a page of this index.
CREATE INDEX IF NOT EXISTS idx_album_variants_entered_desc
    ON album_variants (entered_at DESC, (COALESCE(arrived_at, entered_at)) DESC, album_id DESC);
CREATE INDEX IF NOT EXISTS idx_media_files_track_id ON media_files(track_id);
CREATE INDEX IF NOT EXISTS idx_media_files_album_variant_id ON media_files(album_variant_id);
CREATE INDEX IF NOT EXISTS idx_media_files_play_count ON media_files(play_count);
-- as idx_hqp_library_files_raw_composers (credits._known_turned)
CREATE INDEX IF NOT EXISTS idx_media_files_raw_composers ON media_files USING gin (raw_composers);
-- One analysis source per track, enforced at the type level. Writers flip the
-- flag in two statements (clear losers, then set the winner) — a single
-- UPDATE can transiently hold two TRUE rows mid-statement and trip this.
CREATE UNIQUE INDEX IF NOT EXISTS uq_media_files_analysis_source
    ON media_files(track_id) WHERE is_analysis_source;
CREATE INDEX IF NOT EXISTS idx_media_files_cover_id ON media_files(cover_id);
CREATE INDEX IF NOT EXISTS idx_media_files_absent ON media_files(album_variant_id) WHERE absent_since IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_media_files_unread ON media_files(id) WHERE unread IS NOT NULL;

-- One definition of "this node holds the track" for the canon and the gates:
-- a file on this node's disk or a file the HQPlayer it drives holds.
-- Presence, coverage and "content newer than the artist's last canon" read
-- this view; the analysis source stays on media_files, the only rows with bytes.
-- The three quality columns serve the quality gate (sql_queries.QUALITY_GATE).
CREATE OR REPLACE VIEW owned_files AS
    SELECT track_id, album_variant_id, 'local'::variant_location AS location,
           duration_seconds, recording_mbid, arrived_at,
           is_lossless, sample_rate, bit_depth, content_at
    FROM media_files
    UNION ALL
    SELECT track_id, album_variant_id, 'hqplayer'::variant_location,
           duration_seconds, recording_mbid, first_seen_at,
           is_lossless, sample_rate, bit_depth, first_seen_at
    FROM hqp_library_files;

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

-- An album's release group set, changed or cleared (any writer: the cascade,
-- the positional pass, an edition split, the distill passes) is the event the
-- track layer waits on: its stamp gives a grouped album's file the group's own
-- recording (canon.content._TRACK_STAMP_SQL), so every artist with a file on
-- that album and no owned album of its own — none whose own tracks it is
-- primary album artist of; since 2026-12-14 the canon also routes to the
-- track layer an artist whose albums are only loose tracks, whom this does
-- not wake (B-451) — is due again (last_mb_sync cleared; canonicalize_pending takes it
-- by its watermark). The album artists are not woken: their own canon set the
-- group (CANON-COST-2, review rounds 1 M2 and 2). The stamp never reads a
-- group the AI canon gave ('ai', AI-CANON-ALBUM): the event is the group it
-- reads changing — the AI's bind is none, another tier's group replacing the
-- AI's (the same one too) is one. A row trigger on the two columns: an
-- UPDATE that leaves that group as it was costs nothing.
CREATE OR REPLACE FUNCTION albums_group_wakes_track_layer() RETURNS trigger AS $$
BEGIN
    UPDATE artists ar SET last_mb_sync = NULL
     WHERE ar.last_mb_sync IS NOT NULL
       AND ar.id IN (SELECT ta.artist_id FROM album_variants av
                       JOIN owned_files f ON f.album_variant_id = av.id
                       JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
                      WHERE av.album_id = NEW.id)
       AND NOT EXISTS (SELECT 1 FROM album_artists aa
                         JOIN album_variants av ON av.album_id = aa.album_id
                         JOIN owned_files f ON f.album_variant_id = av.id
                         JOIN track_artists ta2 ON ta2.track_id = f.track_id
                          AND ta2.artist_id = aa.artist_id AND ta2.role = 'primary'
                        WHERE aa.artist_id = ar.id AND aa.role = 'primary');
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_albums_group_wakes_track_layer ON albums;
CREATE TRIGGER trg_albums_group_wakes_track_layer
AFTER UPDATE OF musicbrainz_id, mb_match_confidence ON albums
FOR EACH ROW WHEN ((CASE WHEN OLD.mb_match_confidence = 'ai' THEN NULL ELSE OLD.musicbrainz_id END)
                   IS DISTINCT FROM
                   (CASE WHEN NEW.mb_match_confidence = 'ai' THEN NULL ELSE NEW.musicbrainz_id END))
EXECUTE FUNCTION albums_group_wakes_track_layer();

-- An owned album's credit is derived again when its group is set, changed or
-- cleared, and when an album gains or loses a copy (a variant inserted,
-- moved, removed): the NOTIFY wakes the derive (credits.AlbumCredits), whose sweep at
-- every (re)connect takes what was said while nobody listened. A group the AI
-- canon gave ('ai') is none to it (credits._OWNED_BOUND_SQL): the AI's bind is
-- no event, another tier's group replacing the AI's (the same one too) is one.
CREATE OR REPLACE FUNCTION album_credits_due() RETURNS trigger AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = NEW.id) THEN
        PERFORM pg_notify('sautium_album_credits', NEW.id::text);
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION album_credits_copy_due() RETURNS trigger AS $$
BEGIN
    IF TG_OP <> 'DELETE' THEN
        PERFORM pg_notify('sautium_album_credits', NEW.album_id::text);
    END IF;
    IF TG_OP <> 'INSERT' THEN
        PERFORM pg_notify('sautium_album_credits', OLD.album_id::text);
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_albums_group_credits_due ON albums;
CREATE TRIGGER trg_albums_group_credits_due
AFTER UPDATE OF musicbrainz_id, mb_match_confidence ON albums
FOR EACH ROW WHEN ((CASE WHEN OLD.mb_match_confidence = 'ai' THEN NULL ELSE OLD.musicbrainz_id END)
                   IS DISTINCT FROM
                   (CASE WHEN NEW.mb_match_confidence = 'ai' THEN NULL ELSE NEW.musicbrainz_id END))
EXECUTE FUNCTION album_credits_due();

DROP TRIGGER IF EXISTS trg_album_variants_credits_due ON album_variants;
CREATE TRIGGER trg_album_variants_credits_due
AFTER INSERT OR UPDATE OF album_id OR DELETE ON album_variants
FOR EACH ROW EXECUTE FUNCTION album_credits_copy_due();

-- Cover art indexes
CREATE INDEX IF NOT EXISTS idx_covers_phash ON covers(perceptual_hash)
    WHERE perceptual_hash IS NOT NULL;

-- External metadata indexes
CREATE INDEX IF NOT EXISTS idx_external_metadata_entity ON external_metadata(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_external_metadata_source ON external_metadata(source);
CREATE INDEX IF NOT EXISTS idx_external_metadata_type ON external_metadata(metadata_type);
CREATE INDEX IF NOT EXISTS idx_external_metadata_status ON external_metadata(fetch_status);
CREATE INDEX IF NOT EXISTS idx_external_metadata_data ON external_metadata USING gin (data);

-- Audio feature indexes
CREATE INDEX IF NOT EXISTS idx_audio_features_analysis_source ON audio_features(analysis_source_id);
CREATE INDEX IF NOT EXISTS idx_audio_features_bpm ON audio_features(bpm);
CREATE INDEX IF NOT EXISTS idx_audio_features_key ON audio_features(key, mode);
CREATE INDEX IF NOT EXISTS idx_audio_features_energy ON audio_features(energy_db);

-- Metadata indexes
CREATE INDEX IF NOT EXISTS idx_artist_bios_source ON artist_bios(source);
CREATE INDEX IF NOT EXISTS idx_artist_bios_listeners ON artist_bios(listeners) WHERE listeners IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_artist_bios_playcount ON artist_bios(playcount) WHERE playcount IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_artist_tags_tag ON artist_tags(tag_id);
CREATE INDEX IF NOT EXISTS idx_artist_tags_source ON artist_tags(source);
CREATE INDEX IF NOT EXISTS idx_artist_tags_weight ON artist_tags(weight);
CREATE INDEX IF NOT EXISTS idx_similar_artists_similar ON similar_artists(similar_artist_id);
CREATE INDEX IF NOT EXISTS idx_similar_artists_source ON similar_artists(source);
CREATE INDEX IF NOT EXISTS idx_similar_artists_match ON similar_artists(match_score);
CREATE INDEX IF NOT EXISTS idx_genre_descriptions_source ON genre_descriptions(source);
CREATE INDEX IF NOT EXISTS idx_album_descriptions_source ON album_descriptions(source);

-- Chat indexes (AI assistant sessions)
CREATE INDEX IF NOT EXISTS idx_chat_messages_session ON chat_messages(session_id);

-- Listening history indexes
CREATE INDEX IF NOT EXISTS idx_listening_history_media_file ON listening_history(media_file_id);
CREATE INDEX IF NOT EXISTS idx_listening_history_track ON listening_history(track_id);
CREATE INDEX IF NOT EXISTS idx_listening_history_started ON listening_history(started_at);
CREATE INDEX IF NOT EXISTS idx_listening_history_track_started ON listening_history(track_id, started_at DESC);
-- Imported listens (either import): the generated-card window, the Profile counts, Remove.
CREATE INDEX IF NOT EXISTS idx_listening_imported ON listening_history(source, started_at) WHERE source <> 'sautium';
CREATE INDEX IF NOT EXISTS idx_pending_scrobble_artists_artist ON pending_scrobble_artists(artist_id) WHERE artist_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_pending_scrobbles_name ON pending_scrobbles(name_key);

-- Local play stats indexes
CREATE INDEX IF NOT EXISTS idx_local_play_stats_last_played ON local_play_stats(last_played_at);
CREATE INDEX IF NOT EXISTS idx_local_play_stats_play_count ON local_play_stats(play_count);

-- Listening sessions indexes
-- At most one active session (ended_at IS NULL). Index a constant
-- expression over the partial set — UNIQUE(ended_at) WHERE ended_at IS
-- NULL would NOT work, since NULLs are distinct in a unique index.
CREATE UNIQUE INDEX IF NOT EXISTS idx_listening_sessions_one_active
    ON listening_sessions((ended_at IS NULL)) WHERE ended_at IS NULL;
-- Home shelf: archived sessions, newest first.
CREATE INDEX IF NOT EXISTS idx_listening_sessions_archived
    ON listening_sessions(ended_at DESC) WHERE ended_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_session_tracks_media_file
    ON session_tracks(media_file_id);
CREATE INDEX IF NOT EXISTS idx_session_tracks_track
    ON session_tracks(track_id);
CREATE INDEX IF NOT EXISTS idx_session_tracks_album
    ON session_tracks(album_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_session_tracks_one_stop
    ON session_tracks(session_id) WHERE stop_seconds IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_listening_sessions_seed_track
    ON listening_sessions(seed_track_id);

-- ============================================================
-- Trigger function for updated_at
-- ============================================================

CREATE OR REPLACE FUNCTION update_updated_at_column()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = CURRENT_TIMESTAMP;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- Create triggers (using DO block to avoid errors on re-run)
DO $$ BEGIN CREATE TRIGGER update_embedding_models_updated_at BEFORE UPDATE ON embedding_models
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER update_artists_updated_at BEFORE UPDATE ON artists
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER update_albums_updated_at BEFORE UPDATE ON albums
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER update_tracks_updated_at BEFORE UPDATE ON tracks
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER update_album_variants_updated_at BEFORE UPDATE ON album_variants
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER update_media_files_updated_at BEFORE UPDATE ON media_files
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Denormalise media_files.arrived_at onto album_variants so the Home
-- "New in my collection" sort uses an index on album_variants instead of MIN() +
-- GROUP BY across 30k media_files on every request. FOR EACH STATEMENT (not
-- FOR EACH ROW) so a bulk import inserting hundreds of files triggers one
-- recompute, not one per row. Postgres forbids combining REFERENCING ...
-- TABLE with AFTER UPDATE OF <columns>, so the UPDATE trigger fires on any
-- column change and filters affected variants inside the function — rows
-- where neither arrived_at nor album_variant_id changed produce an empty
-- array and skip the UPDATE entirely.
CREATE OR REPLACE FUNCTION refresh_av_arrived_at(p_av_ids INTEGER[])
RETURNS VOID AS $$
BEGIN
    UPDATE album_variants av
    SET arrived_at = (
        SELECT MIN(mf.arrived_at)
        FROM media_files mf
        WHERE mf.album_variant_id = av.id
    )
    WHERE av.id = ANY(p_av_ids) AND av.location = 'local';
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION trg_mf_av_arrival_ins() RETURNS TRIGGER AS $$
BEGIN
    PERFORM refresh_av_arrived_at(
        ARRAY(SELECT DISTINCT album_variant_id FROM new_table)
    );
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION trg_mf_av_arrival_upd() RETURNS TRIGGER AS $$
BEGIN
    PERFORM refresh_av_arrived_at(
        ARRAY(
            SELECT DISTINCT av_id FROM (
                SELECT n.album_variant_id AS av_id
                FROM new_table n
                JOIN old_table o ON o.id = n.id
                WHERE n.arrived_at IS DISTINCT FROM o.arrived_at
                   OR n.album_variant_id IS DISTINCT FROM o.album_variant_id
                UNION
                SELECT o.album_variant_id
                FROM new_table n
                JOIN old_table o ON o.id = n.id
                WHERE n.album_variant_id IS DISTINCT FROM o.album_variant_id
            ) affected
        )
    );
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION trg_mf_av_arrival_del() RETURNS TRIGGER AS $$
BEGIN
    PERFORM refresh_av_arrived_at(
        ARRAY(SELECT DISTINCT album_variant_id FROM old_table)
    );
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DO $$ BEGIN
    CREATE TRIGGER trg_media_files_av_arrival_ins
    AFTER INSERT ON media_files
    REFERENCING NEW TABLE AS new_table
    FOR EACH STATEMENT EXECUTE FUNCTION trg_mf_av_arrival_ins();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TRIGGER trg_media_files_av_arrival_upd
    AFTER UPDATE ON media_files
    REFERENCING NEW TABLE AS new_table OLD TABLE AS old_table
    FOR EACH STATEMENT EXECUTE FUNCTION trg_mf_av_arrival_upd();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TRIGGER trg_media_files_av_arrival_del
    AFTER DELETE ON media_files
    REFERENCING OLD TABLE AS old_table
    FOR EACH STATEMENT EXECUTE FUNCTION trg_mf_av_arrival_del();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- The Home Recommendations ranking is a function of the listening history
-- (backend/routers/home.py), rebuilt when it changes: every write — the play
-- tracker, the scrobble canon, a Last.fm history removal, a life-data merge
-- run from the CLI, a track id rewrite cascading in — wakes the backend's
-- listener. Per statement, so an import batch or a merge is one wake.
CREATE OR REPLACE FUNCTION notify_listens_changed() RETURNS TRIGGER AS $$
BEGIN
    PERFORM pg_notify('sautium_listens', '');
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DO $$ BEGIN
    CREATE TRIGGER trg_listening_history_notify
    AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON listening_history
    FOR EACH STATEMENT EXECUTE FUNCTION notify_listens_changed();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- The canonical play queue binds each owned slot to a media_files row, and a
-- row deleted under it — a rescan pruning a moved or deleted file, a CUE
-- image superseded, a track merge cascading — must not stay named there: its
-- id is written into session_tracks and listening_history, its path opened by
-- the output. Every deleter wakes the backend's listener, which re-binds such
-- slots to a live copy of their track (backend/playback/manager.py,
-- rebind_files). Per statement, and only when rows went.
CREATE OR REPLACE FUNCTION notify_files_removed() RETURNS TRIGGER AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM gone) THEN
        PERFORM pg_notify('sautium_files_removed', '');
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DO $$ BEGIN
    CREATE TRIGGER trg_media_files_removed_notify
    AFTER DELETE ON media_files
    REFERENCING OLD TABLE AS gone
    FOR EACH STATEMENT EXECUTE FUNCTION notify_files_removed();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- A slot held at an HQPlayer (`hqp`: a path in its own library) is stored with
-- the queue too: a rescan forgetting its path, or a forgotten endpoint, wakes
-- the same listener, which re-binds it to another copy of its track (B-357,
-- 103).
DO $$ BEGIN
    CREATE TRIGGER trg_hqp_library_files_removed_notify
    AFTER DELETE ON hqp_library_files
    REFERENCING OLD TABLE AS gone
    FOR EACH STATEMENT EXECUTE FUNCTION notify_files_removed();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_covers_updated_at BEFORE UPDATE ON covers
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- A cover is looked for when it is shown (/api/covers/by-media/<id>) — no
-- background worker, no LISTEN/NOTIFY plumbing.

DO $$ BEGIN CREATE TRIGGER update_embeddings_updated_at BEFORE UPDATE ON embeddings
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER update_genres_updated_at BEFORE UPDATE ON genres
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_artist_bios_updated_at BEFORE UPDATE ON artist_bios
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_artist_tags_updated_at BEFORE UPDATE ON artist_tags
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_similar_artists_updated_at BEFORE UPDATE ON similar_artists
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_genre_descriptions_updated_at BEFORE UPDATE ON genre_descriptions
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_album_descriptions_updated_at BEFORE UPDATE ON album_descriptions
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_user_settings_updated_at BEFORE UPDATE ON user_settings
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_tags_updated_at BEFORE UPDATE ON tags
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trigger_audio_features_updated_at BEFORE UPDATE ON audio_features
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trigger_track_instruments_updated_at BEFORE UPDATE ON track_instruments
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_lyrics_embeddings_updated_at BEFORE UPDATE ON lyrics_embeddings
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_artist_bio_emb_updated_at BEFORE UPDATE ON artist_bio_embeddings
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_genre_desc_emb_updated_at BEFORE UPDATE ON genre_desc_embeddings
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trigger_external_metadata_updated_at BEFORE UPDATE ON external_metadata
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_text_embeddings_updated_at BEFORE UPDATE ON text_embeddings
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_chat_sessions_updated_at BEFORE UPDATE ON chat_sessions
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_local_play_stats_updated_at BEFORE UPDATE ON local_play_stats
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_track_lyrics_updated_at BEFORE UPDATE ON track_lyrics
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- ============================================================
-- P2P Chat (friends + encrypted messaging)
-- ============================================================

CREATE TABLE IF NOT EXISTS friends (
    id SERIAL PRIMARY KEY,
    username VARCHAR(64) NOT NULL DEFAULT '',
    public_key_hex VARCHAR(128) NOT NULL UNIQUE,
    invite_code VARCHAR(96) NOT NULL,
    display_name VARCHAR(128) NOT NULL DEFAULT '',
    added_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    last_seen TIMESTAMPTZ,
    is_blocked BOOLEAN DEFAULT FALSE,
    previous_public_key_hex VARCHAR(128),
    -- Which of OUR keys this friend binds our invite code to, as far as we
    -- know: set when the friendship is made under it, advanced when the
    -- friend accepts a rotation notice. NULL = unknown (a row from before
    -- the column) — the notice chain is walked until one is accepted.
    bound_identity VARCHAR(128),
    -- A contact made from a long code, an accepted invite or an Add back
    -- waits for the key whose SHA-256 begins with these 16 bytes; NULL for one
    -- made from a short code, whose 48 bits the invite code carries alone
    -- (049, 2026-11-07).
    key_fingerprint BYTEA CONSTRAINT friends_key_fingerprint_len CHECK (octet_length(key_fingerprint) = 16),
    -- A contact made by accepting a mailed invite: that invite's id, until
    -- a nudge has reached its inviter (049).
    accepted_invite_id UUID
);

CREATE TABLE IF NOT EXISTS p2p_messages (
    id SERIAL PRIMARY KEY,
    friend_id INTEGER NOT NULL REFERENCES friends(id) ON DELETE CASCADE,
    direction message_direction NOT NULL,
    content TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    delivered BOOLEAN DEFAULT FALSE,
    read BOOLEAN DEFAULT FALSE,
    message_uuid UUID DEFAULT gen_random_uuid(),
    -- A received message's sender's signature over who wrote it to whom,
    -- its uuid, time and text (chat_wire.message_statement), and the time
    -- it signed — `timestamp` may be clamped to the arrival — so the row
    -- can go back to its sender in a history export and stand there as
    -- theirs. NULL on outgoing rows (this node signs its own as it boxes
    -- them) and on rows from before (049, 2026-11-07).
    sender_sig BYTEA CONSTRAINT p2p_messages_sender_sig_len CHECK (octet_length(sender_sig) = 64),
    sent_at TIMESTAMPTZ,
    -- An outgoing message to the master handed to its Worker mailbox
    -- (Ф16): kept for it, not yet proven at the master — `delivered` stays
    -- the one proof (chat_client._mailbox_deposit; 064, 2026-11-17, B-92).
    parked_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS pending_key_rotations (
    id SERIAL PRIMARY KEY,
    friend_id INTEGER NOT NULL UNIQUE REFERENCES friends(id) ON DELETE CASCADE,
    old_public_key_hex VARCHAR(128) NOT NULL,
    new_public_key_hex VARCHAR(128) NOT NULL,
    new_invite_code VARCHAR(96) NOT NULL,
    rotation_message BYTEA NOT NULL,
    signature BYTEA NOT NULL,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

-- An invite this node mailed: the address, and the invite's id (the hash of
-- the single-use token its mail carried, which the Worker keeps the invite
-- under); `taken_at` once a pickup has added whoever accepted it. A row
-- without an id never matches an acceptance: one that predates the token
-- (049, 2026-11-07), or since 2026-12-21 (B-457) an invite reserved under
-- the token that asked for it and still being sent, or one whose process
-- stopped between the Worker's send and the id's write.
CREATE TABLE IF NOT EXISTS sent_invites (
    id SERIAL PRIMARY KEY,
    to_email VARCHAR(255) NOT NULL,
    sent_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    invite_id UUID,
    taken_at TIMESTAMPTZ
);
CREATE UNIQUE INDEX IF NOT EXISTS sent_invites_invite_id ON sent_invites (invite_id);

-- An add of this node's code by plain code that a pickup brought, waiting
-- for the person's "Add back": the adder's short code, the key its signed
-- statement verified under, when it added last (`requested_at`), when the
-- person dismissed it, and the add a contact of ours answered
-- (`answered_at`: the Worker keeps an add 30 days, so an answered row stays,
-- and only a later repeat opens it again). Not a contact: no right reads
-- this table (050, 2026-11-07).
CREATE TABLE IF NOT EXISTS friend_requests (
    id SERIAL PRIMARY KEY,
    invite_code VARCHAR(96) NOT NULL UNIQUE,
    public_key_hex VARCHAR(128) NOT NULL,
    username VARCHAR(64) NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL,
    ignored_at TIMESTAMPTZ,
    answered_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_friends_invite_code ON friends(invite_code);
CREATE INDEX IF NOT EXISTS idx_friends_username ON friends(username);
-- A thread is ordered by SEND time (the sender's own stamp travels with an
-- incoming message), so late arrivals — a relay catching up, a history pull
-- landing a week at once — read in the order the conversation happened.
DROP INDEX IF EXISTS idx_p2p_messages_friend;
CREATE INDEX IF NOT EXISTS idx_p2p_messages_thread
    ON p2p_messages(friend_id, timestamp DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_p2p_messages_unread
    ON p2p_messages(friend_id) WHERE direction = 'in' AND read = FALSE;
CREATE INDEX IF NOT EXISTS idx_p2p_messages_pending
    ON p2p_messages(friend_id) WHERE direction = 'out' AND delivered = FALSE;
CREATE UNIQUE INDEX IF NOT EXISTS idx_p2p_messages_uuid
    ON p2p_messages(message_uuid) WHERE message_uuid IS NOT NULL;

-- ============================================================
-- P2P Invite Tokens (mirrored in 002_invite_tokens.sql — keep in step)
-- ============================================================

DO $$ BEGIN
    CREATE TYPE p2p_right AS ENUM ('can_message', 'can_search');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE friend_source AS ENUM ('manual', 'token', 'master');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Issuer side: tokens this node minted. The UUID id doubles as the bearer
-- secret — crypto-random v4, NOT the project's v5 convention, because a
-- secret must not be derivable from public data.
CREATE TABLE IF NOT EXISTS invite_tokens (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    label VARCHAR(128) NOT NULL DEFAULT '',
    max_uses INTEGER,
    use_count INTEGER NOT NULL DEFAULT 0,
    expires_at TIMESTAMPTZ,
    revoked_at TIMESTAMPTZ,
    require_birth_cert BOOLEAN NOT NULL DEFAULT FALSE,
    welcome_message TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS invite_token_rights (
    token_id UUID NOT NULL REFERENCES invite_tokens(id) ON DELETE CASCADE,
    p2p_right p2p_right NOT NULL,
    PRIMARY KEY (token_id, p2p_right)
);

-- Rights snapshot at accept time: editing or revoking a token affects
-- FUTURE uses only, existing friendships keep what they were granted.
CREATE TABLE IF NOT EXISTS friend_rights (
    friend_id INTEGER NOT NULL REFERENCES friends(id) ON DELETE CASCADE,
    p2p_right p2p_right NOT NULL,
    PRIMARY KEY (friend_id, p2p_right)
);

-- Guest side: the issuer-signed grant — the contact-recovery document.
-- Its fields are a cryptographic unit re-canonicalized for signature
-- verification (birth-certificate pattern), hence a table of their own.
CREATE TABLE IF NOT EXISTS friend_grants (
    friend_id INTEGER PRIMARY KEY REFERENCES friends(id) ON DELETE CASCADE,
    token_id UUID NOT NULL,
    issuer_pubkey_hex VARCHAR(128) NOT NULL,
    issued_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ,
    signature BYTEA NOT NULL
);

CREATE TABLE IF NOT EXISTS friend_grant_rights (
    friend_id INTEGER NOT NULL REFERENCES friend_grants(friend_id) ON DELETE CASCADE,
    p2p_right p2p_right NOT NULL,
    PRIMARY KEY (friend_id, p2p_right)
);

-- The master's voucher for its Worker mailbox, as this node keeps it
-- (SUPPORT-FIRST §2.4, chat_wire.make_mail_voucher): one per key it is
-- for — the key it signs with now is the one a drop carries, a retired key's
-- never — the newest kept. The master's word, renewed at its next handshake
-- or stream: out of the life-data merge and the share export.
CREATE TABLE IF NOT EXISTS mail_vouchers (
    public_key_hex VARCHAR(64) PRIMARY KEY,
    issued_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    signature BYTEA NOT NULL
);

-- The relay vouchers this node signed (RELAY-VOUCHER-1, B-460; chat_client
-- ._vouch): which peer relays hold a live voucher of the key it signs with,
-- until when — the voucher's `until` and an hour, which a counting relay's
-- clock (within the subscription's 60 s of ours) never outlives. A re-dial
-- is handed the `until` its relay holds and writes nothing; only a renewal,
-- after its stream carried the node an hour, moves it. At most
-- relay_admit.MAX_OTHERS peer relays a key at once, the master's place
-- apart: no relay's count can find the key carried past its bound, whatever
-- another relay does with the voucher it was given. `host`/`port`: where the
-- relay was last dialled, so a restart dials it again whether or not the
-- DHT's sample names it. A row lapses with its place, another key's too (an
-- account switched back finds its book). Node-local: out of the life-data
-- merge and the share export; a backup carries it (a voucher signed before
-- a restore still lives at its relay).
CREATE TABLE IF NOT EXISTS relay_vouchers (
    client_key BYTEA NOT NULL CHECK (octet_length(client_key) = 32),
    relay_key BYTEA NOT NULL CHECK (octet_length(relay_key) = 32),
    until TIMESTAMPTZ NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL CHECK (port BETWEEN 1 AND 65535),
    PRIMARY KEY (client_key, relay_key)
);

ALTER TABLE friends ADD COLUMN IF NOT EXISTS source friend_source NOT NULL DEFAULT 'manual';
ALTER TABLE friends ADD COLUMN IF NOT EXISTS source_token_id UUID
    REFERENCES invite_tokens(id) ON DELETE SET NULL;
ALTER TABLE friends ADD COLUMN IF NOT EXISTS join_token_id UUID;
ALTER TABLE friends ADD COLUMN IF NOT EXISTS favorite BOOLEAN NOT NULL DEFAULT FALSE;

-- The Friends list is a message list: the row a message just landed on
-- belongs on top. MAX(timestamp) per friend cannot be indexed and the
-- keyset page needs a stable key, so recency is denormalized onto the row
-- and maintained by the message trigger below. Seeded from added_at, so a
-- friend who never wrote still sorts somewhere honest instead of last.
ALTER TABLE friends ADD COLUMN IF NOT EXISTS last_activity_at TIMESTAMPTZ
    NOT NULL DEFAULT CURRENT_TIMESTAMP;
UPDATE friends f
   SET last_activity_at = COALESCE(
       (SELECT MAX(m.timestamp) FROM p2p_messages m WHERE m.friend_id = f.id),
       f.added_at, f.last_activity_at);

-- A contact is blocked or it is not; NULL never meant anything here, and
-- the list order below reads the flag on every row.
UPDATE friends SET is_blocked = FALSE WHERE is_blocked IS NULL;
ALTER TABLE friends ALTER COLUMN is_blocked SET DEFAULT FALSE;
ALTER TABLE friends ALTER COLUMN is_blocked SET NOT NULL;

-- Keyset pagination over the non-pinned list; favorites are fetched whole
-- (user-curated, small by definition). Blocked contacts sink to the bottom,
-- written as `NOT is_blocked DESC` so all three keys share a direction and
-- the cursor stays a single tuple comparison.
DROP INDEX IF EXISTS idx_friends_page;
CREATE INDEX IF NOT EXISTS idx_friends_recent
    ON friends ((NOT is_blocked) DESC, last_activity_at DESC, id DESC)
    WHERE favorite = FALSE;

-- Live-DB drift repair: 001 declares DEFAULT gen_random_uuid() on
-- p2p_messages.message_uuid, but drifted databases lack it — and a raw
-- psql INSERT (the maintainer's reply path on the master) then produces
-- NULL-uuid rows that break history-import dedup on every guest.
ALTER TABLE p2p_messages ALTER COLUMN message_uuid SET DEFAULT gen_random_uuid();
UPDATE p2p_messages SET message_uuid = gen_random_uuid() WHERE message_uuid IS NULL;

-- NOTIFY on message insert lives in a trigger so EVERY writer wakes the
-- SSE listeners — chat_service, the backend routers, and raw psql INSERTs
-- (maintainer replies via Claude Code on the master node) alike. The
-- recency bump rides along for the same reason: one writer-agnostic place,
-- and it only ever moves forward, so importing old history cannot demote
-- an active chat.
CREATE OR REPLACE FUNCTION notify_p2p_message() RETURNS trigger AS $$
BEGIN
    UPDATE friends
       SET last_activity_at = NEW.timestamp
     WHERE id = NEW.friend_id
       AND last_activity_at < NEW.timestamp;
    PERFORM pg_notify('sautium_chat', 'msg:' || NEW.friend_id || ':' || NEW.direction::text);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DO $$ BEGIN
    CREATE TRIGGER trg_p2p_messages_notify AFTER INSERT ON p2p_messages
        FOR EACH ROW EXECUTE FUNCTION notify_p2p_message();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- A message's state moved (delivered, or kept for the master): the chat on
-- screen repaints. One notice per friend and transaction (pg_notify folds
-- equal payloads), so an export that marks a page delivered says it once.
CREATE OR REPLACE FUNCTION notify_p2p_message_state() RETURNS trigger AS $$
BEGIN
    PERFORM pg_notify('sautium_chat', 'state:' || NEW.friend_id);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DO $$ BEGIN
    CREATE TRIGGER trg_p2p_messages_state AFTER UPDATE OF delivered, parked_at ON p2p_messages
        FOR EACH ROW WHEN (OLD.delivered IS DISTINCT FROM NEW.delivered
                           OR OLD.parked_at IS DISTINCT FROM NEW.parked_at)
        EXECUTE FUNCTION notify_p2p_message_state();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- ============================================================
-- Support diagnostics (mirror of 004_support_diagnostics.sql)
-- ============================================================
-- diag_* = the node's own incident log + the per-warrant state machine
-- that makes a support warrant single-use; support_* = what user nodes
-- send the master (reports, issued warrants, boxed bundles). Same
-- schema on every node; only the master writes support_* rows.

CREATE TABLE IF NOT EXISTS diag_events (
    id BIGSERIAL PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    kind TEXT NOT NULL,
    detail JSONB NOT NULL DEFAULT '{}'::jsonb,
    reported_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_diag_events_unreported
    ON diag_events (ts) WHERE reported_at IS NULL;

CREATE OR REPLACE FUNCTION notify_diag_event() RETURNS trigger AS $$
BEGIN
    PERFORM pg_notify('sautium_diag', NEW.id::text);
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DO $$ BEGIN
    CREATE TRIGGER trg_diag_events_notify AFTER INSERT ON diag_events
        FOR EACH ROW EXECUTE FUNCTION notify_diag_event();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS diag_warrants (
    id UUID PRIMARY KEY,
    issuer TEXT NOT NULL,
    issued_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    scopes TEXT[] NOT NULL,
    since TIMESTAMPTZ,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    collected_at TIMESTAMPTZ,
    uploaded_at TIMESTAMPTZ,
    size_bytes BIGINT,
    error TEXT,
    -- A warrant naming a content scope waits for the person's own decision:
    -- when they sent it, and the content scopes they ticked
    decided_at TIMESTAMPTZ,
    granted TEXT[]
);

CREATE TABLE IF NOT EXISTS support_warrants (
    id UUID PRIMARY KEY,
    node_pubkey TEXT NOT NULL,
    scopes TEXT[] NOT NULL,
    since TIMESTAMPTZ,
    note TEXT,
    issued_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    dispatched_at TIMESTAMPTZ,
    fulfilled_at TIMESTAMPTZ,
    bundle_id UUID          -- no FK: support_bundles references this table
);
CREATE INDEX IF NOT EXISTS idx_support_warrants_node
    ON support_warrants (node_pubkey, issued_at DESC);
CREATE INDEX IF NOT EXISTS idx_support_warrants_open
    ON support_warrants (node_pubkey) WHERE fulfilled_at IS NULL;

CREATE TABLE IF NOT EXISTS support_bundles (
    id UUID PRIMARY KEY,
    warrant_id UUID NOT NULL REFERENCES support_warrants(id) ON DELETE CASCADE,
    node_pubkey TEXT NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    size_bytes BIGINT NOT NULL,
    sha256 TEXT NOT NULL,
    ciphertext BYTEA NOT NULL,
    opened_at TIMESTAMPTZ,
    extract_path TEXT
);
CREATE INDEX IF NOT EXISTS idx_support_bundles_node
    ON support_bundles (node_pubkey, received_at DESC);

CREATE TABLE IF NOT EXISTS support_reports (
    id BIGSERIAL PRIMARY KEY,
    node_pubkey TEXT NOT NULL,
    kind TEXT NOT NULL,
    ts TIMESTAMPTZ NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    detail JSONB NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS idx_support_reports_node
    ON support_reports (node_pubkey, ts DESC);
CREATE INDEX IF NOT EXISTS idx_support_reports_kind
    ON support_reports (kind, ts DESC);

-- A new node's first steps (diag_events.reached, FIRST-RUN-MILESTONES-1): the
-- first music folder added, the first scan finished, the first track played.
-- The PRIMARY KEY makes each once in the node's life — a restart, a Rescan, a
-- folder forgotten and another added never take it again — and its row is
-- the node's fact whatever the support switch says, so a step taken while
-- diagnostics were off is never reported later as a first. Only a fresh row
-- records the event `first_run.<milestone>` for support. A step a node took
-- before the release that reports them is marked with no event
-- (db_migrate's first_run_milestones_v1): its reached_at is when that
-- step ran, not when the node took it.
DO $$ BEGIN
    CREATE TYPE first_run_milestone AS ENUM ('folder_added', 'scan_done', 'first_play');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS first_run_milestones (
    milestone first_run_milestone PRIMARY KEY,
    reached_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ============================================================
-- Profile + Audio chain (single-user appliance)
-- ============================================================

DO $$ BEGIN
    CREATE TYPE gear_research_state AS ENUM ('queued', 'researching', 'cached', 'failed');
    CREATE TYPE gear_caveat_severity AS ENUM ('info', 'warn');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE user_gear_status AS ENUM ('own', 'want', 'sell', 'previously_owned');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Profile of the launcher's owner. Single-row table — Sautium is a
-- single-user appliance per launcher install. NULL on display_name/
-- city/country/bio/avatar means "not set" (Codd-style). The id=1
-- CHECK keeps the row count at exactly one.
CREATE TABLE IF NOT EXISTS user_profile (
    id              INTEGER PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    display_name    VARCHAR(128),
    city            VARCHAR(128),
    country         CHAR(2),                       -- ISO 3166-1 alpha-2
    bio             TEXT,
    avatar_cover_id UUID REFERENCES covers(id) ON DELETE SET NULL,
    public_gear     BOOLEAN NOT NULL DEFAULT FALSE,
    open_to_meet    BOOLEAN NOT NULL DEFAULT FALSE,
    -- True once the user's *current* identity email has been verified
    -- on the Worker. Reset to FALSE whenever the email changes or the
    -- password changes (a new password derives a new Ed25519 key and
    -- therefore a new invite_code that the Worker has no record of).
    -- See feedback memory on the reset-trigger rules.
    email_verified  BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

INSERT INTO user_profile (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
ALTER TABLE user_profile ADD COLUMN IF NOT EXISTS email_verified BOOLEAN NOT NULL DEFAULT FALSE;

-- Peer profile fields, populated from the sync handshake. Avatar is
-- referenced into the covers table — same blob-cache pattern as
-- artist photos, so it survives peer offline and stays under our TLS.
ALTER TABLE friends ADD COLUMN IF NOT EXISTS city            VARCHAR(128);
ALTER TABLE friends ADD COLUMN IF NOT EXISTS bio             TEXT;
ALTER TABLE friends ADD COLUMN IF NOT EXISTS avatar_cover_id UUID
    REFERENCES covers(id) ON DELETE SET NULL;

-- Canonical brand catalog. UUID v5 from normalised name so two nodes
-- adding "Sennheiser" collapse to the same row — same pattern as
-- artists/genres. Brand-level metadata (website, country of origin)
-- is optional, populated by the research worker when adding a model.
CREATE TABLE IF NOT EXISTS gear_brands (
    id           UUID PRIMARY KEY,
    name         VARCHAR(200) NOT NULL UNIQUE,
    website      TEXT,
    country      CHAR(2),
    founded_year INTEGER,
    created_at   TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at   TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_gear_brands_name_lower ON gear_brands(LOWER(name));

DO $$ BEGIN CREATE TRIGGER trg_gear_brands_updated_at BEFORE UPDATE ON gear_brands
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Canonical model catalog. UUID v5 from (brand.name, model, category)
-- so the same model on two nodes collapses to the same id. Sentiment
-- score / sample size are top-level aggregate columns (no JSON);
-- detailed praise / criticism terms live in gear_sentiment_terms.
CREATE TABLE IF NOT EXISTS gear_models (
    id                     UUID PRIMARY KEY,
    brand_id               UUID NOT NULL REFERENCES gear_brands(id) ON UPDATE CASCADE ON DELETE RESTRICT,
    model                  VARCHAR(300) NOT NULL,
    category               gear_category NOT NULL,
    research_state         gear_research_state NOT NULL DEFAULT 'queued',
    research_summary       TEXT,
    researched_at          TIMESTAMPTZ,
    sentiment_score        NUMERIC(3, 1),
    sentiment_sample_size  INTEGER,
    sentiment_updated_at   TIMESTAMPTZ,
    created_at             TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at             TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (brand_id, model, category)
);

CREATE INDEX IF NOT EXISTS idx_gear_models_brand        ON gear_models(brand_id);
CREATE INDEX IF NOT EXISTS idx_gear_models_model_lower  ON gear_models(LOWER(model));
CREATE INDEX IF NOT EXISTS idx_gear_models_category     ON gear_models(category);
CREATE INDEX IF NOT EXISTS idx_gear_models_research_state
    ON gear_models(research_state) WHERE research_state IN ('queued', 'researching');

DO $$ BEGIN CREATE TRIGGER trg_gear_models_updated_at BEFORE UPDATE ON gear_models
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- The launcher owner's audio chain. NULL notes = "not written"; we
-- don't collapse that to ''.
CREATE TABLE IF NOT EXISTS user_gear (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    gear_model_id   UUID NOT NULL REFERENCES gear_models(id)
                          ON DELETE CASCADE ON UPDATE CASCADE,
    status          user_gear_status NOT NULL DEFAULT 'own',
    notes           TEXT,
    added_at        TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    -- Soft-delete: NULL = in the chain, set = hidden. We never hard-delete
    -- gear — the row carries the user's notes/status and re-adding restores
    -- it, and a tombstone flag merges cleanly under P2P sync where a vanished
    -- row would resurrect. The deterministic gear_model_id keeps the shared
    -- research reachable regardless.
    removed_at      TIMESTAMPTZ,
    UNIQUE (gear_model_id)
);

CREATE INDEX IF NOT EXISTS idx_user_gear_status ON user_gear(status);

DO $$ BEGIN CREATE TRIGGER trg_user_profile_updated_at BEFORE UPDATE ON user_profile
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN CREATE TRIGGER trg_user_gear_updated_at BEFORE UPDATE ON user_gear
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- EAV "schema" side — canonical attribute catalog. UUID v5 from key
-- so two nodes adding "impedance_ohm" converge. Hand-curated seed
-- (seeded=TRUE) is the reuse-first target the research worker must
-- map to; AI-proposed additions land with seeded=FALSE and may
-- be promoted after human review.
CREATE TABLE IF NOT EXISTS gear_spec_attributes (
    id           UUID PRIMARY KEY,
    key          VARCHAR(60) UNIQUE NOT NULL,
    label        VARCHAR(100) NOT NULL,
    description  TEXT NOT NULL,
    unit         VARCHAR(20),
    value_type   spec_value_type NOT NULL,
    enum_values  TEXT[],
    applies_to   TEXT[] NOT NULL,
    seeded       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at   TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_gear_spec_attributes_applies_to ON gear_spec_attributes USING GIN(applies_to);

DO $$ BEGIN CREATE TRIGGER trg_gear_spec_attributes_updated_at BEFORE UPDATE ON gear_spec_attributes
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Canonical spec-attribute seed (regenerated by scripts/regen_attr_seed.py
-- from the live curated catalog; AI additions land seeded=FALSE pending review).
INSERT INTO gear_spec_attributes (id, key, label, description, unit, value_type, enum_values, applies_to, seeded) VALUES
    ('2b40923e-7db0-5918-b88f-7e5ad0b94181', 'amplifier_class', 'Amplifier Class', 'The output stage operating class of the amplifier (e.g. Class A, Class AB, Class D). Strongly influences heat output, efficiency, and is often associated (rightly or wrongly) with particular subjective sonic characters.', NULL, 'enum'::spec_value_type, ARRAY['Class A','Class AB','Class B','Class D','Class G','Class H'], ARRAY['amp'], TRUE),
    ('132dee98-6bf6-50f9-93e5-f7bc8d19644d', 'amp_topology', 'Amplifier Topology', 'The headline output-stage design at a glance: solid-state (optionally its operating class, e.g. Class A), Class D, tube/valve, a tube/solid-state hybrid, an OTL tube stage, or an electrostatic energizer. This single descriptor names the amp''s fundamental character; the finer operating class also lives in amplifier_class.', NULL, 'enum'::spec_value_type, ARRAY['solid_state','solid_state_class_a','class_d','tube','tube_hybrid','otl','energizer','hybrid'], ARRAY['amp'], TRUE),
    ('7060400b-c8cd-52df-9c8b-a20a1aa24f98', 'awg_gauge', 'AWG Gauge', 'American Wire Gauge rating expressing the conductor''s cross-sectional area on a standardized scale. Lower numbers indicate thicker conductors with less resistance, relevant for signal integrity and current-carrying capacity.', 'AWG', 'number'::spec_value_type, NULL, ARRAY['cable'], TRUE),
    ('d90ff658-0e4f-5f2e-9eec-8fa617b6a962', 'battery_capacity_mah', 'Battery Capacity', 'Capacity of the internal rechargeable battery in milliamp-hours. Combined with amplifier efficiency, determines runtime between charges.', 'mAh', 'number'::spec_value_type, NULL, ARRAY['player'], TRUE),
    ('b4c95ab1-3778-5994-8583-781fcf487d2c', 'battery_life_hours', 'Battery Life', 'Approximate continuous playback time on a full charge under typical conditions, a key practical consideration for a portable player.', 'hours', 'string'::spec_value_type, NULL, ARRAY['player'], TRUE),
    ('a3688bd7-4a66-58f4-900f-b0a05402aca4', 'bearing_type', 'Main Bearing Design', 'Construction of the platter''s main spindle bearing, i.e. the material pairing between shaft, sleeve and ball/thrust point. Bearing precision and material choice directly affect rumble, longevity and long-term speed stability.', NULL, 'string'::spec_value_type, NULL, ARRAY['turntable'], TRUE),
    ('ab068033-a60b-5536-b783-ca5b260fcf54', 'cable_type', 'Cable Type', 'The role the cable plays in the chain: analog interconnect (RCA/XLR line level), digital (S/PDIF coax, AES/EBU, I2S, optical), USB data, power/mains cord, headphone/IEM cable, or speaker cable. Determines where it belongs in the signal path and which connector and impedance conventions apply.', NULL, 'enum'::spec_value_type, ARRAY['interconnect','digital','usb','power','headphone','speaker'], ARRAY['cable'], TRUE),
    ('a362ab61-5ad7-5821-80b4-e2bae9572160', 'cantilever_material', 'Cantilever Material', 'Material of the rod connecting the stylus tip to the coil/magnet generator. Affects rigidity, resonance behavior, and effective moving mass, which in turn shape high-frequency extension and transient response.', NULL, 'enum'::spec_value_type, ARRAY['aluminum','boron','beryllium','sapphire','diamond','duralumin','other'], ARRAY['cartridge'], TRUE),
    ('ad314029-e678-5ea0-bd84-a1b29a5b3fba', 'cartridge_mass_g', 'Cartridge Mass', 'Cartridge body weight; part of the resonant mass on the tonearm.', 'g', 'number'::spec_value_type, NULL, ARRAY['cartridge'], TRUE),
    ('4994617d-16a8-5249-9f19-025689879da1', 'cartridge_type', 'Cartridge Type', 'Generator type: mm (moving magnet, ~3-6 mV), mc_low (low-output moving coil, ~0.2-0.6 mV), mc_high (high-output MC, ~2+ mV). Decides which phono input domain the cartridge needs.', NULL, 'enum'::spec_value_type, ARRAY['mm','mc_low','mc_high'], ARRAY['cartridge'], TRUE),
    ('8e2be0b8-22f1-575a-8912-d25211a976a0', 'channel_matching_db', 'Channel Gain Matching', 'Maximum deviation in gain between left and right channels across the volume range. Tighter matching preserves accurate stereo imaging at all listening levels, particularly at low volumes with sensitive IEMs.', 'dB', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('df50a963-cefa-5a06-97ea-bc6cd338148e', 'channel_separation_db', 'Channel Separation', 'Isolation between left and right channels at a reference frequency (typically 1kHz), in dB. Higher separation improves stereo image precision and reduces crosstalk smearing.', 'dB', 'number'::spec_value_type, NULL, ARRAY['cartridge'], TRUE),
    ('0bc4f892-6c39-5c48-91cf-e83a72fd7458', 'cmrr_db', 'Common-Mode Rejection Ratio', 'A balanced amplifier''s ability to reject noise/interference common to both phases of a differential signal. Higher CMRR yields lower noise and crosstalk when operated in balanced mode.', 'dB', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('7ef8972c-5f50-5503-a5ad-421f48b04ffe', 'compliance_cu', 'Dynamic Compliance', 'Dynamic compliance in cu (um/mN) at 10 Hz. CAUTION: Japanese makers spec at 100 Hz — multiply by ~1.7 for the 10 Hz figure before storing. Sets the tonearm resonance together with effective mass.', 'cu', 'number'::spec_value_type, NULL, ARRAY['cartridge'], TRUE),
    ('514b332e-a55e-57f6-8f98-ec6bf7310e45', 'conductor_cross_section_mm2', 'Conductor Cross-Section', 'The cross-sectional area of each individual conductor strand bundle, measured in square millimeters. Larger cross-sections lower DC resistance and can improve current delivery and bass control in interconnects and speaker cables.', 'mm2', 'number'::spec_value_type, NULL, ARRAY['cable'], TRUE),
    ('d288cab1-7704-5668-87de-5f92e42e9395', 'conductor_material', 'Conductor Material', 'The metal and purity grade used for the signal-carrying conductor. Higher-purity copper (e.g. 5N/99.999%) has fewer grain-boundary impurities, which proponents claim reduces micro-distortion and oxidation over time.', NULL, 'string'::spec_value_type, NULL, ARRAY['cable'], TRUE),
    ('bcfa9c0a-9423-5293-8536-484432380264', 'connector_plating', 'Connector Plating', 'The metal plating applied to connector contact pins/barrels. Gold plating resists oxidation and corrosion, maintaining low contact resistance over time compared to bare or nickel-plated contacts.', NULL, 'string'::spec_value_type, NULL, ARRAY['cable'], TRUE),
    ('bbdc9b18-b27e-56db-929e-4199567af3d5', 'connector_type', 'Connector Type', 'The physical interface standard used at each end of the cable, determining balanced or unbalanced operation and compatibility with source/amplifier equipment.', NULL, 'enum'::spec_value_type, ARRAY['XLR','RCA','TRS','Speakon','Banana','Spade','BNC'], ARRAY['cable'], TRUE),
    ('781aea87-c455-51d3-bda6-f6f8d9269438', 'crossover_frequencies_hz', 'Crossover Frequencies', 'The frequency point(s) at which signal handoff occurs between drivers in a multi-way speaker. Affects driver integration, off-axis coloration, and how cleanly voices/instruments transition across the crossover region.', 'Hz', 'string'::spec_value_type, NULL, ARRAY['speakers'], TRUE),
    ('356fbd8e-0a05-5d76-b72a-749961a9ad71', 'crossover_type', 'Crossover', 'Electrical crossover topology of a multi-driver transducer (e.g. 3-way passive). Multi-BA crossovers shape the impedance curve, which drives output-impedance sensitivity.', NULL, 'string'::spec_value_type, NULL, ARRAY['iems','headphones'], TRUE),
    ('11eba206-3c18-5acf-89f7-5023ab54a406', 'dac_architecture', 'DAC Architecture', 'The digital-to-analog conversion topology: delta-sigma, discrete R2R resistor ladder, FPGA-based, NOS (non-oversampling), or a hybrid. Distinct from the DAC chip — it describes how conversion is performed and strongly shapes tonal character and the measured-vs-musical tradeoff.', NULL, 'enum'::spec_value_type, ARRAY['delta_sigma','r2r','fpga','nos','hybrid'], ARRAY['dac'], TRUE),
    ('a191518c-9874-5d54-8e07-18687ebdfdd4', 'dac_chip', 'DAC Chip', 'The digital-to-analog converter IC used to decode the digital audio stream into analog signal. Determines native format support (PCM/DSD resolution ceilings) and contributes to the tonal character and measured noise floor of the player.', NULL, 'string'::spec_value_type, NULL, ARRAY['player','dac'], TRUE),
    ('bcd94c19-4913-50a8-a315-92af04346f23', 'damping_factor', 'Damping Factor', 'Ratio of load impedance to amplifier output impedance (ref 8 ohm). Above ~50 the audible effect on bass control is settled; single digits interact with the speaker impedance curve.', NULL, 'number'::spec_value_type, NULL, ARRAY['power_amp','integrated_amp'], TRUE),
    ('93373fe2-5189-5eb5-9082-249eda13bd6c', 'dc_offset_filtering_v', 'DC Offset Filtering Capacity', 'The maximum DC voltage offset the device can strip from the AC mains line before passing power downstream. Uncorrected DC offset causes toroidal/EI transformer cores in connected amplifiers and sources to saturate, producing audible mechanical hum and reduced dynamic headroom; this spec indicates how much offset the blocker can neutralize.', 'V', 'number'::spec_value_type, NULL, ARRAY['power'], TRUE),
    ('43c3b7c9-626b-588a-9055-b83ad41c8536', 'dielectric_material', 'Dielectric/Insulation Material', 'The insulating material surrounding the conductor. Its dielectric absorption and constant influence capacitance and how much energy is stored/released by the insulation, which some listeners associate with timing smear or coloration.', NULL, 'string'::spec_value_type, NULL, ARRAY['cable'], TRUE),
    ('a81ea8bb-98f7-5d19-aa38-55acf98476ef', 'digital_output_types', 'Digital Outputs', 'Digital audio outputs available (e.g. ''USB, optical''). Presence enables the transport role: feeding an external DAC instead of using the internal one.', NULL, 'string'::spec_value_type, NULL, ARRAY['player','streamer'], TRUE),
    ('87d5d2a6-c92b-5f91-aa77-b8c01a176512', 'dimensions_mm', 'Dimensions (LxWxH)', 'Physical outer dimensions of the unit in millimeters, length by width by height. Relevant for fitting within equipment racks or behind furniture.', 'mm', 'string'::spec_value_type, NULL, ARRAY['power'], TRUE),
    ('47748c1d-a66b-5478-a6cb-20d87605fca4', 'display_size_in', 'Display Size', 'Diagonal size of the built-in screen used for navigation and album art, affecting usability of the on-device UI.', 'in', 'number'::spec_value_type, NULL, ARRAY['player'], TRUE),
    ('4d8a8da3-6e34-591f-96b9-2400ed603c55', 'driver_configuration', 'Driver Configuration', 'Describes how the balanced-armature drivers in a multi-driver IEM are allocated across frequency bands (e.g. infra-low, low, medium, high). It indicates tonal balance strategy and complexity of the internal acoustic design.', NULL, 'string'::spec_value_type, NULL, ARRAY['iems'], TRUE),
    ('b8e18aa6-6564-5211-a73d-0a6741681512', 'driver_type', 'Driver Type', 'The fundamental transducer technology used to generate sound, such as dynamic, planar magnetic, electrostatic, or balanced armature. Fundamentally shapes distortion behavior, transient speed, and typical frequency response shape.', NULL, 'enum'::spec_value_type, ARRAY['dynamic','planar_magnetic','electrostatic','balanced_armature','hybrid','ribbon'], ARRAY['headphones','iems'], TRUE),
    ('0fdaf0af-ce4d-5d2b-93e8-f586a0ccbb5b', 'drive_type', 'Drive Type', 'Mechanism used to transfer motor torque to the platter. Belt and string drives mechanically decouple motor vibration from the platter for lower rumble; direct drive couples the motor directly for higher torque and speed accuracy; idler drive uses a rubber wheel for higher torque at the cost of more noise.', NULL, 'enum'::spec_value_type, ARRAY['belt','string','direct','idler','rim'], ARRAY['turntable'], TRUE),
    ('81b111b1-5987-5e9f-afb3-1d19b3a79973', 'dsd_max_rate', 'Max Native DSD Rate', 'The highest native (non-DoP) DSD sample rate the DAC can accept and convert, expressed as a DSD multiple (e.g. DSD256, DSD1024). Affects compatibility with high-rate DSD source files.', NULL, 'string'::spec_value_type, NULL, ARRAY['dac'], TRUE),
    ('7662776c-518b-5223-a976-1aa8d60f9f13', 'dynamic_range_db', 'Dynamic Range', 'The ratio between the loudest undistorted signal and the noise floor, expressed in dB. Higher values allow finer resolution of quiet passages and lower audible hiss.', 'dB', 'number'::spec_value_type, NULL, ARRAY['dac'], TRUE),
    ('6aaca1fd-bbfe-56bc-a301-907d25693c40', 'effective_mass_g', 'Tonearm Effective Mass', 'Effective mass of the (integrated) tonearm. With cartridge compliance and mass it sets the low-frequency resonance — target 8-12 Hz.', 'g', 'number'::spec_value_type, NULL, ARRAY['turntable'], TRUE),
    ('50c9ae9e-a33b-56ee-8193-d5531573ad1f', 'electrostatic_bias_v', 'Electrostatic Bias Voltage', 'DC bias an energizer supplies to an electrostatic diaphragm (e.g. 580V STAX PRO). Presence marks the amp as an energizer: it drives electrostats and nothing else.', 'V', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('e67dc87c-500b-5636-80c9-4dcfe97bbfc8', 'enclosure_material', 'Enclosure Material', 'The material of the outer chassis housing the mains block internals. Metal enclosures like aluminum can provide shielding against ambient RFI/EMI compared to plastic housings.', NULL, 'enum'::spec_value_type, ARRAY['aluminum','steel','plastic','wood'], ARRAY['power'], TRUE),
    ('803e8d2a-58cd-5951-a4dc-360c7681cffd', 'external_storage_gb_max', 'Maximum External Storage', 'Total additional storage supported via removable memory cards (e.g. microSD slots), extending the library size beyond internal storage.', 'GB', 'number'::spec_value_type, NULL, ARRAY['player'], TRUE),
    ('050f7908-593e-5404-b3ec-b2409c541aab', 'feedback_topology', 'Feedback Topology', 'Whether the amplifier''s gain stages use global negative feedback, local/nested feedback only, or none at all. Zero-feedback designs are prized by some listeners for a more ''natural'' transient character at the cost of raw measured linearity.', NULL, 'enum'::spec_value_type, ARRAY['zero_feedback','local_feedback','global_feedback','nested_feedback'], ARRAY['amp'], TRUE),
    ('87d68b50-d9bb-586d-af32-bd23fb585457', 'filtered_socket_count', 'Filtered Socket Count', 'Number of outlets on the unit that pass through the internal RFI/EMI noise filtering stage, as opposed to raw unfiltered outlets typically reserved for current-hungry amplifiers. Affects how a system is partitioned between noise-sensitive source components and high-current power amps.', NULL, 'number'::spec_value_type, NULL, ARRAY['power'], TRUE),
    ('03f6bc31-23d2-53f0-b40b-6bfb8312ae47', 'form_factor', 'Form Factor', 'Physical form of the source device: a battery-powered portable player (DAP), a mains-powered desktop unit, or a pure digital transport feeding an external DAC. Sets portability and the typical use context.', NULL, 'enum'::spec_value_type, ARRAY['portable','desktop','transport'], ARRAY['player','streamer'], TRUE),
    ('55500c3b-144a-525e-9320-767815086860', 'freq_response_high_hz', 'Frequency Response Upper Bound (Hz)', 'The highest frequency the driver is specified to reproduce. Affects perceived air, sparkle, and treble extension, though audibility above ~20 kHz is debated.', 'Hz', 'number'::spec_value_type, NULL, ARRAY['headphones','iems'], TRUE),
    ('76bcb4c5-5aff-5eac-ad15-0acf4e0d1988', 'freq_response_low_hz', 'Frequency Response Lower Bound (Hz)', 'The lowest frequency the driver is specified to reproduce, as measured or claimed by the manufacturer. Influences perceived sub-bass extension and rumble.', 'Hz', 'number'::spec_value_type, NULL, ARRAY['headphones','iems'], TRUE),
    ('f8512c0e-3873-5796-b442-5ea4c3bb84c6', 'frequency_response', 'Frequency Response', 'The output level deviation across the audible band (typically 20Hz-20kHz), stated with a tolerance. Reflects how flat/neutral the electronics are before headphone-specific coloration.', NULL, 'string'::spec_value_type, NULL, ARRAY['amp','dac','player'], TRUE),
    ('e69bdb94-e2b0-5677-8886-5a81cb81970a', 'frequency_response_range', 'Frequency Response Range', 'Manufacturer-specified frequency range at the stated tolerance (e.g. ±3dB), indicating the low- and high-frequency extension of the speaker. Bounds achievable tonal balance and whether a subwoofer is needed for deep bass.', 'Hz', 'string'::spec_value_type, NULL, ARRAY['speakers'], TRUE),
    ('dd84c353-15c0-562e-bee0-3fb90cbacf4d', 'fuse_rating_a', 'Fuse Rating', 'Current rating of the internal protective fuse, in amps. Protects connected equipment and wiring from overcurrent faults; a blown fuse typically indicates a downstream fault or exceeded load.', 'A', 'number'::spec_value_type, NULL, ARRAY['power'], TRUE),
    ('0a568632-8d32-5cc5-8a6a-8c36438de80f', 'fuse_type', 'Fuse Type', 'The physical/electrical characteristic of the internal fuse (e.g. ceramic slow-blow vs fast-blow). Slow-blow fuses tolerate momentary inrush current from transformers without nuisance-tripping.', NULL, 'enum'::spec_value_type, ARRAY['ceramic_slow_blow','ceramic_fast_blow','glass_fast_blow','resettable_breaker'], ARRAY['power'], TRUE),
    ('50e079f6-a17d-5999-b95e-f8901538c394', 'headphone_output_connectors', 'Headphone Output Connectors', 'The set of physical headphone output jacks provided (single-ended and/or balanced). Determines cable/connector compatibility with a user''s existing headphones.', NULL, 'string'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('d77a34a0-e3da-5f12-b7e7-e5542bb3b612', 'hp_out_vrms_max_bal', 'Max HP Output Voltage (Balanced)', 'Maximum voltage swing on the balanced headphone output at highest gain.', 'Vrms', 'number'::spec_value_type, NULL, ARRAY['player','amp'], TRUE),
    ('bbf3ef77-bb35-5a1a-98eb-dbe0da43c8f3', 'hp_out_vrms_max_se', 'Max HP Output Voltage (SE)', 'Maximum voltage swing on the single-ended headphone output at highest gain. With load impedance this bounds achievable SPL.', 'Vrms', 'number'::spec_value_type, NULL, ARRAY['player','amp'], TRUE),
    ('8aab202f-ade8-5fb2-8e10-072357600dec', 'imd_db', 'Intermodulation Distortion (SMPTE)', 'Level of intermodulation distortion products generated when two closely-spaced test tones are amplified together, measured per the SMPTE standard. Lower values indicate less added artificial harshness or grain on complex musical material.', 'dB', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('1391e96b-5882-5022-8e89-8d47ecc420f4', 'impedance_min_ohm', 'Minimum Impedance', 'Lowest point of the impedance curve. Amplifier load compatibility is judged against THIS, not the nominal — a nominal 8-ohm speaker dipping to 2.9 ohm is a 4-ohm-class load.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['speakers'], TRUE),
    ('4a0aba61-1587-5fdd-9962-81def281b9a3', 'impedance_ohm', 'Impedance (Ohms)', 'The electrical resistance the driver presents to an amplifier, measured in ohms. Lower impedance headphones are easier to drive to loud volumes from portable sources but can draw more current; higher impedance often pairs with more consistent damping across amplifiers.', 'Ω', 'number'::spec_value_type, NULL, ARRAY['headphones'], TRUE),
    ('7fc55caf-8dce-512f-81dd-b36d1105bfdc', 'input_impedance_ohm', 'Input Impedance', 'The impedance the amplifier presents to an upstream source (preamp, DAC). Affects gain-staging compatibility and how much the source''s own output impedance or cable capacitance can roll off treble or add noise.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['integrated_amp','amp'], TRUE),
    ('5640622d-fe0d-5387-9000-8fd7b025613a', 'input_sensitivity_vrms', 'Input Sensitivity (full power)', 'Input voltage that drives the amplifier to full rated power. Gain staging: the preamp/DAC must reach this (with margin) for the amp to deliver its rating.', 'Vrms', 'number'::spec_value_type, NULL, ARRAY['power_amp','integrated_amp'], TRUE),
    ('05e2686f-a468-583e-a8fe-532ad608a95d', 'interface_load_ohm', 'Bundled Interface Load', 'Input impedance of the transducer''s BUNDLED domain interface (ribbon current-drive box, transformer). When present, an amplifier pairs against THIS load, never the raw motor — the sub-ohm ribbon figure is what the interface sees, not the amp.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['headphones','iems'], TRUE),
    ('c99b6358-81c3-522b-8449-ba5585c09144', 'internal_impedance_ohm', 'Internal Impedance', 'Coil DC resistance/impedance. MC loading rule of thumb: resistive load 10-25x this value.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['cartridge'], TRUE),
    ('daa52f53-bb6c-541f-bd60-ec3fe6b34716', 'internal_storage_gb', 'Internal Storage', 'Built-in non-expandable flash storage capacity available for music files.', 'GB', 'number'::spec_value_type, NULL, ARRAY['player'], TRUE),
    ('0ceccfa2-8c80-5d7d-b107-38aba15f0ec1', 'internal_wire_gauge_mm2', 'Internal Wire Gauge', 'Cross-sectional area of the internal conductors connecting inlet to outlets, in square millimeters. Larger gauge reduces resistive loss and voltage drop under high current draw, particularly relevant for power amplifiers.', 'mm2', 'number'::spec_value_type, NULL, ARRAY['power'], TRUE),
    ('19927306-9009-5b07-adfc-0a510513d28a', 'line_input_impedance_bal_ohm', 'Line Input Impedance (Balanced)', 'Input impedance of the balanced (XLR) line input. Bridging rule: source line out-Z x10 must not exceed it.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('391f6b46-f132-5647-a3e5-fbad55abb2a1', 'line_input_impedance_ohm', 'Line Input Impedance', 'Input impedance presented to an upstream source (e.g. DAC or preamp) on the analog line inputs. Affects gain-staging and interaction with the source''s output impedance.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('ad89300f-6520-5e47-ab77-6c2ef33d9cf4', 'line_output_impedance_ohm', 'Line Output Impedance', 'Output impedance of the unit''s preamp/line-level outputs feeding a downstream power amp or active speakers. Lower values minimize interaction with cable capacitance and downstream input impedance.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['amp','dac'], TRUE),
    ('ebaf3248-4422-552d-b6d0-f6f38ec13413', 'line_out_vrms_bal', 'Line Out Voltage (Balanced)', 'Fixed line-level output voltage on the balanced (XLR/4.4mm) output. Activates the device''s source role for balanced chains.', 'Vrms', 'number'::spec_value_type, NULL, ARRAY['player','dac'], TRUE),
    ('a1920145-ba4d-5931-849f-4798f982bfce', 'line_out_vrms_se', 'Line Out Voltage (SE)', 'Fixed line-level output voltage on the single-ended (RCA/3.5mm) output. Activates the device''s source role and drives gain-staging checks into a downstream amplifier.', 'Vrms', 'number'::spec_value_type, NULL, ARRAY['player','dac'], TRUE),
    ('173e7a70-11bd-5bbb-a78b-a1f0a9dc7bee', 'max_current_a', 'Maximum Current', 'The maximum continuous current rating of the inlet/outlets and internal wiring, expressed in amps. Sets the ceiling for total connected load and interacts with the fuse rating for protection.', 'A', 'number'::spec_value_type, NULL, ARRAY['power'], TRUE),
    ('2e7a7f80-c2b1-5dec-b569-23b3a027a253', 'max_gain_db', 'Maximum Gain', 'The highest available gain setting on the volume control, expressed in dB. Defines the ceiling of amplification available for low-sensitivity, high-impedance headphones.', 'dB', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('78b2c705-5667-5c21-bbd8-0e8f6afc9f01', 'max_input_vrms_bal', 'Max Input Level (Balanced)', 'Maximum balanced line input level before the input stage clips.', 'Vrms', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('b541bcf4-adbf-56a6-a9ac-ec21895626ff', 'max_input_vrms_se', 'Max Input Level (SE)', 'Maximum single-ended line input level before the input stage clips. Gain-staging ceiling for the source.', 'Vrms', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('26a65bb8-a482-5278-badc-9abbd7ad240b', 'max_power_w', 'Maximum Continuous Power', 'The rated continuous power the mains block can deliver across all outlets combined before the fuse trips, expressed in watts. Determines whether the unit can safely support power amplifiers or high-draw components.', 'W', 'number'::spec_value_type, NULL, ARRAY['power'], TRUE),
    ('d8b26191-d208-5482-991c-cc99b2c63595', 'max_spl_db', 'Maximum SPL (dB)', 'The maximum sound pressure level the driver can produce before significant distortion or damage, indicating dynamic headroom for loud transients.', 'dB SPL', 'number'::spec_value_type, NULL, ARRAY['headphones','iems'], TRUE),
    ('24e4ab03-fac0-5718-8dee-3ceaae127bf7', 'mc_gain_db', 'MC Gain', 'Gain of the MC input (typically 55-70 dB). Absent = no MC support: a low-output MC cartridge domain-fails here.', 'dB', 'number'::spec_value_type, NULL, ARRAY['phono_stage'], TRUE),
    ('078e7d93-9f2d-5c5e-b699-240eb9835d23', 'mc_input', 'MC Input Present', 'Whether the stage has a moving-coil input at all — distinct from the MC gain figure. Absence of a gain NUMBER must never be read as absence of the INPUT.', NULL, 'boolean'::spec_value_type, NULL, ARRAY['phono_stage'], TRUE),
    ('815ac3bd-0f64-56b2-b66f-b14a766d635e', 'mc_load_capacitance_max_pf', 'MC Load Capacitance Max', 'Highest selectable capacitive loading applied to the MC input, switchable via rear DIP switches on the Aria MK3. Provides fine-tuning of MC input stability/response alongside resistive loading.', 'pF', 'number'::spec_value_type, NULL, ARRAY['phono_stage'], TRUE),
    ('00bf18c7-f823-52a5-84ad-12072873fa0c', 'mc_load_capacitance_min_pf', 'MC Load Capacitance Min', 'Lowest selectable capacitive loading applied to the MC input. Unlike MM cartridges, most MC designs are largely insensitive to capacitance, but Rega''s Aria line exposes a switchable range that can subtly affect high-frequency stability with certain low-inductance MC coils.', 'pF', 'number'::spec_value_type, NULL, ARRAY['phono_stage'], TRUE),
    ('15f18854-4704-51cd-855f-f819d403d725', 'mc_load_max_ohm', 'MC Load Max', 'Highest selectable MC resistive load.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['phono_stage'], TRUE),
    ('4bf2239d-35c5-5e75-80f4-cb8cef90cb88', 'mc_load_min_ohm', 'MC Load Min', 'Lowest selectable MC resistive load.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['phono_stage'], TRUE),
    ('f7db4e85-6da3-5efa-9b92-ee294b9b5eec', 'mc_sensitivity_mv', 'MC Input Sensitivity', 'The input voltage at the MC terminal required to reach the phono stage''s rated output level; a lower number means higher effective gain. Manufacturers sometimes publish this instead of a dB gain figure, and it directly determines noise-floor/headroom compatibility with very low-output MC cartridges.', 'mV', 'number'::spec_value_type, NULL, ARRAY['phono_stage'], TRUE),
    ('cccd6729-f370-5dc1-b4b8-b3a9ffdeed8d', 'min_gain_db', 'Minimum Gain / Maximum Attenuation', 'The lowest (most attenuated) gain setting available on the volume control, expressed in dB relative to unity. Defines how low the amplifier can be turned down, important for very sensitive IEMs to avoid channel imbalance at usable listening levels.', 'dB', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('82757cd1-2933-504d-8063-25ae2493d318', 'mm_gain_db', 'MM Gain', 'Gain of the MM input (typically ~40 dB).', 'dB', 'number'::spec_value_type, NULL, ARRAY['phono_stage'], TRUE),
    ('29ce0653-570b-5ec7-ba0b-b0e29d4f2140', 'mm_input_capacitance_pf', 'MM Input Capacitance', 'Input capacitance of the MM stage (add tonearm-cable capacitance). Sets the MM electrical HF resonance; mismatch tilts the top octave.', 'pF', 'number'::spec_value_type, NULL, ARRAY['phono_stage'], TRUE),
    ('827ad31d-b211-503b-bc27-b66da394efc8', 'mm_input_impedance_ohm', 'MM Input Impedance', 'The resistive loading presented to a moving-magnet cartridge, conventionally standardized around 47 kOhm. Combined with mm_input_capacitance_pf and tonearm-cable capacitance, it sets the cartridge''s electrical high-frequency resonance and top-octave tonal balance.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['phono_stage'], TRUE),
    ('3a0975db-7158-555f-94a3-a5d84bdfacd7', 'mm_sensitivity_mv', 'MM Input Sensitivity', 'The input voltage at the MM terminal required to reach the phono stage''s rated output level. Lower values indicate higher gain; used alongside mm_gain_db when a manufacturer quotes sensitivity rather than a dB figure.', 'mV', 'number'::spec_value_type, NULL, ARRAY['phono_stage'], TRUE),
    ('3cf21bce-d304-5dbd-818e-e6cca035c804', 'motor_type', 'Motor Type', 'Electrical design of the turntable''s drive motor. Synchronous AC motors lock to a generated reference frequency for stable speed; DC servo motors use electronic feedback control; direct-drive motors integrate the platter into the motor rotor.', NULL, 'enum'::spec_value_type, ARRAY['synchronous_ac','dc_servo','direct_drive_motor','ac_induction'], ARRAY['turntable'], TRUE),
    ('f3bb8b05-4c3c-5c45-bde7-c292862743dd', 'negative_feedback_db', 'Negative Feedback', 'The amount of global negative feedback (in dB) applied around the output stage, sometimes user-switchable. More feedback tightens damping and lowers distortion/output impedance; less feedback is often described as more open or ''tube-like'' but with looser bass control.', 'dB', 'string'::spec_value_type, NULL, ARRAY['integrated_amp','amp'], TRUE),
    ('adc40f13-0a90-52fb-840c-e823a2ecd4b8', 'noise_floor_uvrms', 'Residual Noise', 'Wideband (20Hz-20kHz) RMS noise voltage measured at the output with no signal present. Lower values mean lower audible hiss through sensitive headphones or efficient speakers.', 'µVrms', 'number'::spec_value_type, NULL, ARRAY['amp','dac'], TRUE),
    ('bf956203-f2ee-5e13-a449-ef55927e755b', 'output_impedance_ohm', 'Output Impedance', 'Output impedance of the HEADPHONE output. Line-out impedance lives in line_output_impedance_ohm / output_impedance_rca_ohm / output_impedance_xlr_ohm.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['amp','player'], TRUE),
    ('28e0dc55-06be-5872-b35b-6b606eb7d9df', 'output_impedance_rca_ohm', 'RCA Output Impedance', 'The source impedance seen at the single-ended output. Low values ensure the DAC drives long cables and low-impedance amplifier inputs without frequency response loss.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['dac'], TRUE),
    ('e046f9e2-67f3-507c-b928-2d28d16aa62f', 'output_impedance_xlr_ohm', 'XLR Output Impedance', 'The source impedance seen at the balanced output. Low values ensure the DAC drives long cables and low-impedance amplifier inputs without frequency response loss.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['dac'], TRUE),
    ('96703b31-1e1e-506a-8211-776e3d46a7f9', 'output_mv', 'Output Level', 'Nominal output at 5 cm/s. With the phono stage gain this sets the line level and the noise margin — 0.3 mV into an MM-gain input is a hiss bath, not a pairing.', 'mV', 'number'::spec_value_type, NULL, ARRAY['cartridge'], TRUE),
    ('20c4c775-9e1f-579b-9e8d-8911405cf415', 'output_power_150ohm_mw', 'Output Power @ 150 Ω', 'Continuous headphone-output power into a 150-ohm load.', 'mW', 'number'::spec_value_type, NULL, ARRAY['amp','player'], TRUE),
    ('21552789-af57-536f-ba91-44b4eb93885c', 'output_power_300ohm_mw', 'Output Power @ 300 Ω', 'Continuous headphone-output power into a 300-ohm load (HD650/ZMF-class dynamics).', 'mW', 'number'::spec_value_type, NULL, ARRAY['amp','player'], TRUE),
    ('a16f258c-f6d6-543d-a744-3b97499ec774', 'output_power_32ohm_mw', 'Output Power @ 32 Ω', 'Continuous headphone-output power into a 32-ohm load. Load-specific power points are the canonical form; unqualified power figures are meaningless for pairing.', 'mW', 'number'::spec_value_type, NULL, ARRAY['amp','player'], TRUE),
    ('6e8c1630-c8e5-54b1-8591-fc689263c0e0', 'output_power_4ohm_w', 'Output Power @ 4 Ohm', 'Continuous output power into a 4-ohm load. Should roughly double the 8-ohm figure in a current-capable design; a small increase signals a supply-limited amp on hard loads.', 'W', 'number'::spec_value_type, NULL, ARRAY['power_amp','integrated_amp'], TRUE),
    ('3c5e9db1-5f1f-5d07-b475-c8723394c184', 'output_power_60ohm_mw', 'Output Power @ 60 Ω', 'Continuous headphone-output power into a 60-ohm load (Susvara-class planars).', 'mW', 'number'::spec_value_type, NULL, ARRAY['amp','player'], TRUE),
    ('90773b44-ad82-54d3-8eac-c32bba5f8c74', 'output_power_8ohm_w', 'Output Power @ 8 Ohm', 'Continuous output power into an 8-ohm load, both channels driven.', 'W', 'number'::spec_value_type, NULL, ARRAY['power_amp','integrated_amp'], TRUE),
    ('7dbee578-3d8e-5153-84cd-84504193bb49', 'output_power_mw', 'Headphone Output Power', 'Maximum power delivered into a reference load (commonly 32Ω), determining how loud and well-controlled a given headphone can be driven, particularly relevant for harder-to-drive full-size headphones.', 'mW', 'number'::spec_value_type, NULL, ARRAY['amp','player'], TRUE),
    ('514480ba-4c2a-5f74-bf9f-3ebaca198359', 'output_transformer_impedance_ohm', 'Output Transformer Impedance', 'The nominal secondary tap impedance of a transformer-coupled tube amplifier''s output stage. It sets the speaker load for optimal power transfer, bass damping and distortion; a single low tap (e.g. 6 ohm) is a compromise chosen to reasonably match both 4 ohm and 8 ohm speakers.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['integrated_amp','amp'], TRUE),
    ('bbb06d89-0ff7-5f16-8128-d3e0a699589b', 'output_voltage_rca_vrms', 'RCA Output Voltage', 'Maximum single-ended (RCA) analog output level in volts RMS at full scale. Determines gain-staging needs with downstream amplifiers.', 'Vrms', 'number'::spec_value_type, NULL, ARRAY['dac'], TRUE),
    ('607b9107-fee0-5b93-bf2c-23443c769b75', 'output_voltage_xlr_vrms', 'XLR Output Voltage', 'Maximum balanced (XLR) analog output level in volts RMS at full scale, typically double the RCA output. Determines gain-staging needs with balanced amplifier inputs.', 'Vrms', 'number'::spec_value_type, NULL, ARRAY['dac'], TRUE),
    ('38d6421e-f647-59e3-ab7b-f9c7868c04e0', 'pcm_max_bit_depth', 'Max PCM Bit Depth', 'The maximum PCM word length (bit depth) supported by the DAC chain, affecting theoretical dynamic range headroom.', 'bit', 'number'::spec_value_type, NULL, ARRAY['dac'], TRUE),
    ('412ec438-5816-58a9-afad-fd9eefb1b679', 'pcm_max_khz', 'Max PCM Sample Rate', 'The highest PCM sample rate the DAC''s digital inputs can decode, expressed in kHz. Higher values indicate support for higher-resolution PCM source material over USB/I2S.', 'kHz', 'number'::spec_value_type, NULL, ARRAY['dac'], TRUE),
    ('1d589880-c764-534c-a9a8-8ae16e95baa9', 'platter_mat_material', 'Platter Mat Material', 'Material(s) of the mat supplied between the platter surface and the record. Affects record coupling/damping, static buildup and how readily platter-borne resonance is transmitted into the vinyl.', NULL, 'string'::spec_value_type, NULL, ARRAY['turntable'], TRUE),
    ('50d73c35-ec52-514d-8579-7d7eb5ac7724', 'platter_thickness_mm', 'Platter Thickness', 'Thickness of the turntable''s platter through its main mass. Thicker platters generally add rotational inertia and mechanical damping, helping stabilize speed and reduce audible resonance.', 'mm', 'number'::spec_value_type, NULL, ARRAY['turntable'], TRUE),
    ('1aca21c6-9663-5709-9330-e06bc8d14c0a', 'platter_weight_kg', 'Platter Weight', 'Mass of the rotating platter alone, excluding plinth and motor. Higher platter mass increases flywheel effect, improving speed stability and reducing the audible impact of motor/bearing noise.', 'kg', 'number'::spec_value_type, NULL, ARRAY['turntable'], TRUE),
    ('645ee5db-9235-5331-be85-5345801b0555', 'plinth_thickness_mm', 'Plinth Thickness', 'Thickness of the main chassis/plinth body that houses the bearing and mounts the tonearm. A thicker, denser plinth resists flexing and resonance, improving isolation from external vibration.', 'mm', 'number'::spec_value_type, NULL, ARRAY['turntable'], TRUE),
    ('31ac572f-5166-52a8-b350-31f6a591d098', 'power_consumption_w', 'Power Consumption', 'Typical operating power draw in watts, relevant for running cost and heat output in an equipment rack.', 'W', 'number'::spec_value_type, NULL, ARRAY['amp','dac'], TRUE),
    ('de8d7078-bc0d-51f5-a7b0-9bc2bbc45fcd', 'powered_speaker', 'Powered (Active)', 'Whether the speaker has built-in amplification and takes line level directly — pairs with preamp/DAC outputs instead of a power amplifier.', NULL, 'boolean'::spec_value_type, NULL, ARRAY['speakers'], TRUE),
    ('dff115bd-f4cc-58c5-a931-53dd2b5be893', 'power_handling_continuous_w', 'Continuous Power Handling', 'Manufacturer-rated continuous (thermal) power handling of the speaker, distinct from recommended amplifier power. Exceeding it risks driver/voice-coil damage from sustained heat rather than transient clipping.', 'W', 'number'::spec_value_type, NULL, ARRAY['speakers'], TRUE),
    ('34766f5a-e5ab-5590-a4f0-bd43babc5d07', 'power_handling_peak_w', 'Peak Power Handling', 'Manufacturer-rated short-term peak (transient) power handling before mechanical or thermal damage risk, relevant to dynamic passages and headroom.', 'W', 'number'::spec_value_type, NULL, ARRAY['speakers'], TRUE),
    ('d0365d2e-5c81-5e20-8310-9f4424c2a174', 'power_output_w', 'Power Output', 'Maximum RMS power the amplifier can deliver into a specified load impedance. Determines whether the amp can adequately drive low-sensitivity planar magnetic or electrostatic-class headphones without clipping.', 'W', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('42fde960-aa5c-591c-9899-f3361f2a0a7b', 'power_type', 'Power Device Type', 'The functional role of the mains device: a filtering conditioner, a passive distributor, a DC blocker, a voltage stabilizer/regulator, an AC regenerator, or an isolation transformer. Names which mains problem it solves (RFI/EMI, DC-offset transformer hum, voltage sag).', NULL, 'enum'::spec_value_type, ARRAY['conditioner','distributor','dc_blocker','voltage_stabilizer','regenerator','isolation_transformer'], ARRAY['power'], TRUE),
    ('e4878e9b-f005-5917-aa25-70a915466883', 'preamp_out_vrms_max_bal', 'Preamp Out Max (Balanced)', 'Maximum balanced (XLR) preamp output level.', 'Vrms', 'number'::spec_value_type, NULL, ARRAY['amp','preamp','dac'], TRUE),
    ('9df14cb8-6283-5c81-a46e-93623f726698', 'preamp_out_vrms_max_se', 'Preamp Out Max (SE)', 'Maximum single-ended (RCA) preamp output level. With the power amp input sensitivity this decides whether full power is reachable.', 'Vrms', 'number'::spec_value_type, NULL, ARRAY['amp','preamp','dac'], TRUE),
    ('b6866a97-cf3c-5ae1-89b7-0a42d7ed01c1', 'price_usd', 'Price (USD)', 'Manufacturer or authorized-dealer retail price in US dollars. Reflects positioning within the market and value relative to measured performance.', 'USD', 'number'::spec_value_type, NULL, ARRAY['amp','dac','headphones','iems'], TRUE),
    ('4a53668d-da35-5499-9de2-6c12b44d8af1', 'recommended_load_ohm', 'Recommended Load', 'Manufacturer-recommended resistive load or range (e.g. "100-500"). Checked against the phono stage load options.', 'ohm', 'string'::spec_value_type, NULL, ARRAY['cartridge'], TRUE),
    ('e66045dd-a1cc-55a5-8bcc-f3426a00eb02', 'recommended_power_w', 'Recommended Amplifier Power', 'Manufacturer-recommended amplifier power (upper figure when a range is given). Advisory tier — the SPL math is the real check.', 'W', 'number'::spec_value_type, NULL, ARRAY['speakers'], TRUE),
    ('5d660801-7c23-5995-946c-eef72b8eafc1', 'rfi_damping_db', 'RFI Damping', 'The maximum attenuation, in decibels, the internal filter applies to radio-frequency interference riding on the mains line. Higher values indicate stronger suppression of noise that can otherwise couple into sensitive analog and digital audio circuits.', 'dB', 'number'::spec_value_type, NULL, ARRAY['power'], TRUE),
    ('eacc113c-ee6f-54f5-a4fe-cbeae024d2e9', 'riaa_accuracy_db', 'RIAA Accuracy', 'Maximum deviation from the ideal RIAA equalization curve across the audio band (commonly 20Hz-20kHz). Tighter tolerance means more accurate tonal balance reproduction of vinyl recordings.', 'dB', 'number'::spec_value_type, NULL, ARRAY['phono_stage'], TRUE),
    ('ce589253-eb2a-50a1-9350-e58857ef9989', 'ribbon_surface_area_cm2', 'Ribbon Surface Area (cm²)', 'The total radiating surface area of all ribbon diaphragm segments combined, measured in square centimeters. Larger ribbon surface area increases achievable SPL and low-frequency output for ribbon transducers, playing a role analogous to diaphragm area in dynamic or planar drivers.', 'cm2', 'number'::spec_value_type, NULL, ARRAY['headphones'], TRUE),
    ('41b1778e-891d-5e1a-95e8-71a1a82447e1', 'sensitivity_db_100v', 'Sensitivity (dB/100Vrms)', 'Electrostatic sensitivity: SPL produced at 100 Vrms input. Electrostats live in a hundreds-of-volts domain — never comparable with dB/mW figures of dynamic/planar headphones.', 'dB SPL', 'number'::spec_value_type, NULL, ARRAY['headphones'], TRUE),
    ('7149a115-569b-52c4-a91d-9d217a2e6dc0', 'sensitivity_db_mw', 'Sensitivity (dB SPL/mW)', 'Sound pressure level produced per milliwatt of input power at 1 kHz. Higher values mean the headphone reaches a given loudness with less amplifier power, affecting how easy it is to drive from portable sources.', 'dB SPL/mW', 'number'::spec_value_type, NULL, ARRAY['headphones'], TRUE),
    ('08d47779-32b4-5889-974d-ddeae65faafa', 'sensitivity_db_v', 'Sensitivity (dB SPL/V)', 'Sound pressure level produced per 1 volt RMS of input at 1 kHz. High-impedance dynamic-driver headphones (notably Sennheiser''s HD6XX/HD8XX lines) are rated this way rather than in dB/mW because voltage sensitivity is independent of impedance; it should not be compared directly to dB/mW figures without converting through the headphone''s impedance.', 'dB SPL', 'number'::spec_value_type, NULL, ARRAY['headphones','iems'], TRUE),
    ('b1b74abb-3512-5f64-810a-9b3ad5dcd1a0', 'shielding_type', 'Shielding Type', 'The construction used to block electromagnetic and radio-frequency interference from reaching the signal conductors. Foil shielding gives full coverage against high-frequency noise, while braid adds mechanical durability and low-frequency rejection.', NULL, 'enum'::spec_value_type, ARRAY['foil','braid','foil_and_braid','none'], ARRAY['cable'], TRUE),
    ('9ec8a827-701c-5686-8b11-2d0dbb1f4958', 'signal_to_noise_db', 'Signal-to-Noise Ratio', 'Ratio between the maximum output signal level and the amplifier''s residual noise floor. Higher values indicate a blacker background, which is critical for resolving low-level detail with sensitive IEMs.', 'dB', 'number'::spec_value_type, NULL, ARRAY['amp','dac'], TRUE),
    ('24678976-28f3-5cdc-8540-d8f68813cae1', 'sinad_db', 'SINAD', 'Signal-to-noise-and-distortion ratio in dB, a composite figure widely used to rank DAC measured fidelity. Higher is generally better, though R2R designs are sometimes preferred despite lower SINAD than delta-sigma competitors.', 'dB', 'number'::spec_value_type, NULL, ARRAY['dac'], TRUE),
    ('6c6a51d8-155f-5a30-9a1c-0982bc297162', 'socket_count', 'Socket Count', 'Total number of AC output receptacles on the mains block. Determines how many downstream components (amp, DAC, source) can be connected to a single unit without daisy-chaining.', NULL, 'number'::spec_value_type, NULL, ARRAY['power'], TRUE),
    ('a4de84df-33a3-5e1d-8725-e403412f4589', 'speaker_sensitivity_db_2v83', 'Sensitivity (dB/2.83V/1m)', 'SPL at 1 m for 2.83 Vrms input (1 W into 8 ohm). The speaker-domain analog of headphone sensitivity; with amplifier power and listening distance it bounds achievable SPL.', 'dB SPL', 'number'::spec_value_type, NULL, ARRAY['speakers'], TRUE),
    ('68a426f6-8eee-57db-b1ad-213518818105', 'speed_options', 'Supported Speeds', 'Rotational speeds (in RPM) the turntable can play back, typically switched electronically or by manually moving a belt. Determines compatibility with standard LP (33 1/3), single (45) and vintage (78) records.', 'rpm', 'string'::spec_value_type, NULL, ARRAY['turntable'], TRUE),
    ('ea7d80d7-ca5c-5804-bda9-6cc0c78c1765', 'stable_to_ohm', 'Stable Into (min load)', 'Minimum load impedance the amplifier is specified stable into. Compared against the SPEAKER MINIMUM impedance, not nominal.', 'ohm', 'number'::spec_value_type, NULL, ARRAY['power_amp','integrated_amp'], TRUE),
    ('0e206ee8-dfdd-5bed-beee-ebc3a1711ba6', 'stylus_profile', 'Stylus Tip Profile', 'Geometric profile of the diamond stylus tip (e.g. conical, elliptical, line-contact, microridge, Shibata). Determines groove contact area and high-frequency tracing ability, and influences record/stylus wear rates.', NULL, 'enum'::spec_value_type, ARRAY['conical','elliptical','line_contact','microridge','shibata','fine_line','other'], ARRAY['cartridge'], TRUE),
    ('ccabca25-e3f6-58f4-81fe-458fd1b395cd', 'thd_n_db', 'THD+N Level', 'Total harmonic distortion plus noise expressed in dB relative to the fundamental at a stated output level and load. Lower (more negative) values indicate a cleaner, more linear amplification stage with fewer added harmonics.', 'dB', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('4897b47a-535d-5014-90b6-137cc210899e', 'total_harmonic_distortion_pct', 'THD+N', 'Total harmonic distortion plus noise as a percentage, measured at 1kHz full-scale under stated conditions. Lower values indicate a cleaner, less colored analog output.', '%', 'number'::spec_value_type, NULL, ARRAY['amp','dac'], TRUE),
    ('9837b612-8b20-5ec3-9646-4fe94a6a0139', 'total_weight_kg', 'Total Weight', 'Overall mass of the assembled turntable (plinth, platter, motor pod and feet), excluding tonearm and cartridge. Heavier designs typically resist external vibration and footfall better.', 'kg', 'number'::spec_value_type, NULL, ARRAY['turntable'], TRUE),
    ('5ec7d6fe-6e26-53a4-a83e-b93e860df6a0', 'tracking_force_g', 'Vertical Tracking Force', 'Recommended downforce applied to the stylus by the tonearm, in grams. Affects tracking ability, groove/stylus wear, and how the New-Angle-type damper alignment (where applicable) settles into optimal coil geometry.', 'g', 'number'::spec_value_type, NULL, ARRAY['cartridge'], TRUE),
    ('aa8b9b0d-98f1-5144-ba4c-a666c2c7179d', 'tube_complement', 'Valve/Tube Complement', 'The specific vacuum tube types and quantities used in the preamp/driver and output stages. Determines available tube-rolling options and contributes strongly to the amplifier''s tonal character.', NULL, 'string'::spec_value_type, NULL, ARRAY['integrated_amp','amp'], TRUE),
    ('d573a812-5bed-51e3-8a91-e80a4818eb60', 'usb_dac_mode', 'USB DAC Mode', 'Whether the device can act as a USB DAC for an upstream computer or phone. Multifunction players expose this as a separate role in pair analysis.', NULL, 'boolean'::spec_value_type, NULL, ARRAY['player'], TRUE),
    ('b86b3f19-11ce-541f-9d17-9f5fb841f0fc', 'volume_steps', 'Volume Control Steps', 'Number of discrete gain steps provided by the volume control mechanism (e.g. relay-switched resistor ladder). More steps allow finer-grained level matching, especially valuable with highly sensitive IEMs.', 'steps', 'number'::spec_value_type, NULL, ARRAY['amp'], TRUE),
    ('e697b0cd-a94c-5a43-8eef-ef1d001e1747', 'weight_g', 'Weight', 'Device weight in grams. Stored in grams for all categories; render layer may convert to kg for electronics.', 'g', 'number'::spec_value_type, NULL, ARRAY['headphones','iems','dac','amp','player','power'], TRUE),
    ('2591a25b-9f50-540d-a89a-4809ef2356aa', 'wire_material', 'Internal Wire Material', 'The conductor metal/purity used for internal wiring, such as oxygen-free copper. Affects conductivity and long-term oxidation resistance, which some audiophiles associate with sonic transparency.', NULL, 'enum'::spec_value_type, ARRAY['oxygen_free_copper','silver_plated_copper','standard_copper','silver'], ARRAY['cable','power'], TRUE),
    ('1c0460cb-1565-51c9-b31a-5aa9fc776dfc', 'wow_and_flutter_pct', 'Wow and Flutter', 'Short-term speed variation of the platter expressed as a percentage, measured with a test record and analyzer. Lower values indicate steadier pitch with less audible pitch wavering (wow) or fine flutter on sustained notes.', '%', 'number'::spec_value_type, NULL, ARRAY['turntable'], TRUE)
ON CONFLICT (key) DO NOTHING;

-- EAV "value" side. value_text holds the canonicalised value (numbers
-- as text so unit / value_type from the attribute remain authoritative);
-- raw_value preserves the AI's original string for audit.
CREATE TABLE IF NOT EXISTS gear_specs (
    gear_model_id  UUID NOT NULL REFERENCES gear_models(id) ON UPDATE CASCADE ON DELETE CASCADE,
    attribute_id   UUID NOT NULL REFERENCES gear_spec_attributes(id) ON DELETE CASCADE,
    value_text     TEXT NOT NULL,
    raw_value      TEXT,
    source_url     TEXT,
    PRIMARY KEY (gear_model_id, attribute_id)
);

CREATE INDEX IF NOT EXISTS idx_gear_specs_attribute ON gear_specs(attribute_id);

-- Brand-IP / proprietary technology catalog. Distinct from specs:
-- Ring Radiator / OSPF / WTA filter are nominal brand assets, often
-- patented. brand_id is nullable for industry-wide tech (I²S, S/PDIF).
CREATE TABLE IF NOT EXISTS gear_technologies (
    id                UUID PRIMARY KEY,
    key               VARCHAR(80) UNIQUE NOT NULL,
    label             VARCHAR(150) NOT NULL,
    description       TEXT NOT NULL,
    brand_id          UUID REFERENCES gear_brands(id) ON UPDATE CASCADE ON DELETE SET NULL,
    patent_or_source  TEXT,
    introduced_year   INTEGER,
    applies_to        TEXT[] NOT NULL,
    seeded            BOOLEAN NOT NULL DEFAULT TRUE,
    created_at        TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    updated_at        TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_gear_technologies_brand      ON gear_technologies(brand_id);
CREATE INDEX IF NOT EXISTS idx_gear_technologies_applies_to ON gear_technologies USING GIN(applies_to);

DO $$ BEGIN CREATE TRIGGER trg_gear_technologies_updated_at BEFORE UPDATE ON gear_technologies
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS gear_model_technologies (
    gear_model_id  UUID NOT NULL REFERENCES gear_models(id) ON UPDATE CASCADE ON DELETE CASCADE,
    technology_id  UUID NOT NULL REFERENCES gear_technologies(id) ON DELETE CASCADE,
    PRIMARY KEY (gear_model_id, technology_id)
);

CREATE INDEX IF NOT EXISTS idx_gear_model_technologies_tech ON gear_model_technologies(technology_id);

-- Praise / criticism tags from research worker, deduplicated per
-- (model, polarity, term). Searchable across catalog ("which gear
-- gets 'organic timbre' praise?").
CREATE TABLE IF NOT EXISTS gear_sentiment_terms (
    gear_model_id  UUID NOT NULL REFERENCES gear_models(id) ON UPDATE CASCADE ON DELETE CASCADE,
    polarity       gear_polarity NOT NULL,
    term           VARCHAR(80) NOT NULL,
    weight         REAL,
    PRIMARY KEY (gear_model_id, polarity, term)
);

CREATE INDEX IF NOT EXISTS idx_gear_sentiment_term_lookup ON gear_sentiment_terms(polarity, term);

-- Measurement-sourced behavioral caveats the spec sheet hides:
-- "clips into low-Z loads at high gain", "driver bottoms out at
-- 114 dB". Distinct from sentiment terms (community opinion) --
-- these come from measurement-tier sources only and gate pair
-- verdicts in the deterministic engine. role: hp_out | line_out |
-- transducer | NULL (model-wide).
CREATE TABLE IF NOT EXISTS gear_measured_caveats (
    id             UUID PRIMARY KEY,
    gear_model_id  UUID NOT NULL REFERENCES gear_models(id) ON UPDATE CASCADE ON DELETE CASCADE,
    role           VARCHAR(20),
    severity       gear_caveat_severity NOT NULL DEFAULT 'warn',
    -- optional machine-readable condition: caveat applies only when
    -- the partner load impedance is below this (ohms)
    load_z_below   REAL,
    -- optional condition: applies only when the pairing needs more
    -- than this many Vrms (i.e. high-gain territory)
    only_above_vrms REAL,
    text           TEXT NOT NULL,
    source_url     TEXT,
    created_at     TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (gear_model_id, text)
);
CREATE INDEX IF NOT EXISTS idx_gear_caveats_model ON gear_measured_caveats(gear_model_id);

-- Community pair-synergy notes: how a specific combination SOUNDS
-- per aggregated owner experience. Third knowledge type after model
-- facts and pair physics; researched strictly on demand (combinatorics
-- forbid "research everything"), cached forever, P2P-mergeable via
-- deterministic id. model_a/model_b are canonically ordered (a < b).
CREATE TABLE IF NOT EXISTS gear_pair_notes (
    id              UUID PRIMARY KEY,
    model_a         UUID NOT NULL REFERENCES gear_models(id) ON UPDATE CASCADE ON DELETE CASCADE,
    model_b         UUID NOT NULL REFERENCES gear_models(id) ON UPDATE CASCADE ON DELETE CASCADE,
    research_state  gear_research_state NOT NULL DEFAULT 'queued',
    summary         TEXT,
    terms           TEXT[],
    sample_size     INTEGER,
    source_urls     TEXT[],
    researched_at   TIMESTAMPTZ,
    created_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (model_a, model_b),
    CHECK (model_a < model_b)
);
CREATE INDEX IF NOT EXISTS idx_gear_pair_notes_state
    ON gear_pair_notes(research_state) WHERE research_state IN ('queued','researching');

-- Measurement-registry entries: models known from public FR databases
-- (AutoEq mirrors of oratory1990/...), imported WITHOUT minting
-- gear_models rows -- the research worker must never see thousands of
-- queued models. An entry links to the catalog when the same model
-- exists there (normalized-name match) or when the user promotes it
-- to 'want'. source encodes the measurer (= the rig): band deltas are
-- comparable ONLY within one source.
CREATE TABLE IF NOT EXISTS gear_registry_entries (
    id               UUID PRIMARY KEY,
    source           VARCHAR(60) NOT NULL,
    category         gear_category NOT NULL,
    model_name       TEXT NOT NULL,
    gear_model_id    UUID REFERENCES gear_models(id) ON UPDATE CASCADE ON DELETE SET NULL,
    dev_sub_bass_db  REAL,
    dev_bass_db      REAL,
    dev_mids_db      REAL,
    dev_presence_db  REAL,
    dev_treble_db    REAL,
    -- loudspeaker aggregates (spinorama sources): CEA-2034 Olive
    -- preference score, score with ideal sub, LFX bass extension
    pref_score       REAL,
    pref_score_wsub  REAL,
    lfx_hz           REAL,
    sens_db          REAL,
    price_usd        REAL,
    shape            VARCHAR(30),
    quality          VARCHAR(12),
    active_speaker   BOOLEAN,
    imported_at      TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    UNIQUE (source, model_name)
);
CREATE INDEX IF NOT EXISTS idx_gear_registry_model ON gear_registry_entries(gear_model_id);
CREATE INDEX IF NOT EXISTS idx_gear_registry_cat ON gear_registry_entries(category);

-- ============================================================
-- MusicBrainz data-dump subset (Etap 1: artist + album canon)
-- ============================================================
-- Loaded from the fullexport mbdump.tar.bz2 by backend/mb_dump_load.py. These
-- are read-only reference tables: the MB internal `id` is kept as the join key
-- (no sequences), and column order mirrors the dump's headerless TSV (= MB
-- CreateTables.sql order) so a default COPY round-trips it. Empty on a fresh
-- install until the loader runs; the canonicalization layer degrades to the MB
-- API when they are empty.

CREATE TABLE IF NOT EXISTS mb_artist (
    id              INTEGER PRIMARY KEY,
    gid             UUID,
    name            TEXT,
    sort_name       TEXT,
    begin_date_year SMALLINT, begin_date_month SMALLINT, begin_date_day SMALLINT,
    end_date_year   SMALLINT, end_date_month   SMALLINT, end_date_day   SMALLINT,
    type            INTEGER,
    area            INTEGER,
    gender          INTEGER,
    comment         TEXT,
    edits_pending   INTEGER,
    last_updated    TIMESTAMPTZ,
    ended           BOOLEAN,
    begin_area      INTEGER,
    end_area        INTEGER
);

-- An artist's type and gender as MusicBrainz states them (LASTFM-LAZY-1): read
-- through every MBID the artist holds, a value only where each of them has a
-- row here and they all agree — a name conflating namesakes takes none, nor
-- does one whose other MBID this node holds no row for. Gender only for a
-- Person, and only male or female: MusicBrainz's other values have no
-- honest place in artist_gender. A group's is its singers' voice
-- (mb_artist_voice, VOICE-BUILD). On a dump-less node mb_artist holds the
-- rows the MB slices brought. Before LASTFM-LAZY-1 the gender was read off
-- the Last.fm bio alone, which an artist outside the top set may never have.
CREATE OR REPLACE FUNCTION mb_artist_gender(_artist uuid) RETURNS artist_gender
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN bool_and(coalesce(m.type = 1 AND m.gender IN (1, 2), FALSE))
                     AND count(DISTINCT m.gender) = 1
                THEN CASE min(m.gender) WHEN 1 THEN 'male' ELSE 'female' END::artist_gender END
      FROM artist_mbids am LEFT JOIN mb_artist m ON m.gid = am.mbid
     WHERE am.artist_id = _artist
$$;

-- MusicBrainz's artist type id the artist's MBIDs agree on (1 Person, 2
-- Group, 3 Other, 4 Character, 5 Orchestra, 6 Choir), NULL where one has no
-- row here or they differ.
CREATE OR REPLACE FUNCTION mb_artist_type_id(_artist uuid) RETURNS integer
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN bool_and(m.type IS NOT NULL) AND count(DISTINCT m.type) = 1 THEN min(m.type) END
      FROM artist_mbids am LEFT JOIN mb_artist m ON m.gid = am.mbid
     WHERE am.artist_id = _artist
$$;

CREATE OR REPLACE FUNCTION mb_artist_type(_artist uuid) RETURNS artist_type
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN t IS NULL THEN NULL WHEN t = 1 THEN 'solo' WHEN t = 2 THEN 'band'
                WHEN t = 5 THEN 'orchestra' ELSE 'other' END::artist_type
      FROM (SELECT mb_artist_type_id(_artist) AS t) x
$$;

-- female, male or mixed by the share of recordings whose counted singers are
-- women only (f), men only (m) or both (b, half each way): female at two
-- thirds or more, male at one third or less.
CREATE OR REPLACE FUNCTION mb_voice_share(f bigint, m bigint, b bigint) RETURNS artist_gender
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN 3 * (2 * f + b) >= 4 * (f + m + b) THEN 'female'
                WHEN 3 * (2 * f + b) <= 2 * (f + m + b) THEN 'male'
                ELSE 'mixed' END::artist_gender
$$;

-- A Group's or a Choir's voice: its OWN singers' (the group itself and anyone
-- MusicBrainz names a member of the band, past members included; a guest is
-- never one), as MusicBrainz credits them (VOICE-GENDER-1 § 2.2, the owner's
-- word of 2026-12-10: a group's Gender is its lead singer's voice). MusicBrainz
-- ids it reads, all stable: link types 149 (artist–recording "vocal") and 103
-- ("member of band"); the vocal attribute tree under 3, with its branches 4
-- (lead vocals, the voice types beneath it), 12 (background), 13 (choir) and
-- 461 (other: spoken, whistling).
-- 1. Over the recordings the group's credits name: on each, its own singers'
--    lead credits if it has one, else their credits with no background,
--    choir or other attribute; each recording is female, male or both by the
--    singers' gender. At least 5 such recordings → mb_voice_share.
-- 2. Else its members' own "member of band" attributes: those with lead
--    vocals, then those with plain vocals (attribute 3 alone), Persons with a
--    gender, by mb_voice_share of their number.
-- 3. Else 'unknown': MusicBrainz names no singer of its own (an instrumental
--    act, a producer act with guest singers).
-- NULL while the node holds no voice facts for the artist — the window in
-- which apply_mb_artist_facts keeps the bio's word: on a node with the dump,
-- until its four loaded voice tables are (mb_dump_load.missing_tables); on
-- one without, until every MBID of the artist is a subject of an answered v4
-- slice whose rows landed (its ledger row, matched and not void, that
-- payload's index row, and no contested blob of it: the wipe of the delta
-- that brought these tables left only v4 answers in the ledger).
CREATE OR REPLACE FUNCTION mb_artist_voice(_artist uuid) RETURNS artist_gender
LANGUAGE plpgsql STABLE AS $$
DECLARE
    f bigint; m bigint; b bigint;
    lf bigint; lm bigint; sf bigint; sm bigint;
BEGIN
    IF EXISTS (SELECT 1 FROM user_settings WHERE key = 'musicbrainz.db_version') THEN
        IF NOT (EXISTS (SELECT 1 FROM mb_link) AND EXISTS (SELECT 1 FROM mb_link_attribute)
                AND EXISTS (SELECT 1 FROM mb_l_artist_artist)
                AND EXISTS (SELECT 1 FROM mb_l_artist_recording)) THEN
            RETURN NULL;
        END IF;
    ELSIF EXISTS (SELECT 1 FROM artist_mbids am
                   WHERE am.artist_id = _artist AND NOT EXISTS (
                         SELECT 1 FROM slice_index i
                           JOIN mb_slice_fetches sf ON sf.name_key = i.key AND NOT sf.void
                                                   AND sf.matched_ids > 0
                                                   AND sf.payload_sha256 = i.payload_sha256
                          WHERE i.family = 'mb' AND i.subject_artists @> ARRAY[am.mbid]
                            AND NOT EXISTS (SELECT 1 FROM mb_slice_blobs bl
                                             WHERE bl.name_key = i.key AND bl.contested
                                               AND bl.payload_sha256 = i.payload_sha256))) THEN
        RETURN NULL;
    END IF;

    -- One set over every MBID of the artist: a recording two of them are
    -- credited on together counts once.
    WITH g AS (
        SELECT m.id FROM artist_mbids am JOIN mb_artist m ON m.gid = am.mbid
         WHERE am.artist_id = _artist
    ), own AS (
        SELECT g.id AS singer FROM g
        UNION
        SELECT aa.entity0 FROM g
          JOIN mb_l_artist_artist aa ON aa.entity1 = g.id
          JOIN mb_link l ON l.id = aa.link AND l.link_type = 103
    ), rec AS (
        SELECT DISTINCT r.id AS rec FROM g
          JOIN mb_artist_credit_name acn ON acn.artist = g.id
          JOIN mb_recording r ON r.artist_credit = acn.artist_credit
    ), counted AS (
        SELECT rec.rec, v.entity0 AS singer, coalesce(k.lead, FALSE) AS lead
          FROM rec
          JOIN mb_l_artist_recording v ON v.entity1 = rec.rec
          JOIN own o ON o.singer = v.entity0
          JOIN mb_link l ON l.id = v.link AND l.link_type = 149
          CROSS JOIN LATERAL (
                SELECT bool_or(4 IN (t.id, t.parent)) AS lead,
                       bool_or(t.id IN (12, 13, 461) OR coalesce(t.parent, 0) IN (12, 13, 461)) AS aside
                  FROM mb_link_attribute la JOIN mb_link_attribute_type t ON t.id = la.attribute_type
                 WHERE la.link = v.link) k
         WHERE coalesce(k.lead, FALSE) OR NOT coalesce(k.aside, FALSE)
    ), voiced AS (
        SELECT c.rec,
               CASE WHEN bool_or(c.lead) THEN bool_or(s.gender = 2) FILTER (WHERE c.lead)
                    ELSE bool_or(s.gender = 2) END AS f,
               CASE WHEN bool_or(c.lead) THEN bool_or(s.gender = 1) FILTER (WHERE c.lead)
                    ELSE bool_or(s.gender = 1) END AS m
          FROM counted c LEFT JOIN mb_artist s ON s.id = c.singer
         GROUP BY c.rec
    )
    SELECT count(*) FILTER (WHERE voiced.f AND NOT voiced.m),
           count(*) FILTER (WHERE voiced.m AND NOT voiced.f),
           count(*) FILTER (WHERE voiced.f AND voiced.m)
      INTO f, m, b FROM voiced;
    IF f + m + b >= 5 THEN
        RETURN mb_voice_share(f, m, b);
    END IF;

    SELECT count(DISTINCT x.member) FILTER (WHERE x.lead AND x.gender = 2),
           count(DISTINCT x.member) FILTER (WHERE x.lead AND x.gender = 1),
           count(DISTINCT x.member) FILTER (WHERE (x.lead OR x.plain) AND x.gender = 2),
           count(DISTINCT x.member) FILTER (WHERE (x.lead OR x.plain) AND x.gender = 1)
      INTO lf, lm, sf, sm
      FROM (SELECT aa.entity0 AS member, s.gender, coalesce(k.lead, FALSE) AS lead,
                   coalesce(k.vocal AND NOT k.aside, FALSE) AS plain
              FROM artist_mbids am
              JOIN mb_artist g ON g.gid = am.mbid
              JOIN mb_l_artist_artist aa ON aa.entity1 = g.id
              JOIN mb_link l ON l.id = aa.link AND l.link_type = 103
              JOIN mb_artist s ON s.id = aa.entity0 AND s.type = 1 AND s.gender IN (1, 2)
              CROSS JOIN LATERAL (
                    SELECT bool_or(4 IN (t.id, t.parent)) AS lead,
                           bool_or(t.id IN (12, 13, 461) OR coalesce(t.parent, 0) IN (12, 13, 461)) AS aside,
                           bool_or(t.id = 3) AS vocal
                      FROM mb_link_attribute la JOIN mb_link_attribute_type t ON t.id = la.attribute_type
                     WHERE la.link = aa.link) k
             WHERE am.artist_id = _artist) x;
    IF lf + lm > 0 THEN
        RETURN mb_voice_share(lf, lm, 0);
    ELSIF sf + sm > 0 THEN
        RETURN mb_voice_share(sf, sm, 0);
    END IF;
    RETURN 'unknown';
END;
$$;

-- MusicBrainz's word on an artist's gender, by the type its MBIDs agree on: a
-- Person's gender (mb_artist_gender), a Group's or a Choir's voice
-- (mb_artist_voice), none for an Orchestra, an Other or a Character
-- ('unknown'); NULL where it gives none (no agreed type, a Person without a
-- gender, a group whose voice facts are not held yet). CC0, so it alone of an
-- artist's gender travels in the seed and the share export.
CREATE OR REPLACE FUNCTION mb_artist_word(_artist uuid) RETURNS artist_gender
LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN t = 1 THEN mb_artist_gender(_artist)
                WHEN t IN (2, 6) THEN mb_artist_voice(_artist)
                WHEN t IS NOT NULL THEN 'unknown'::artist_gender END
      FROM (SELECT mb_artist_type_id(_artist) AS t) x
$$;

-- The Last.fm bio's reading of a gender (F1, GENDER-READ-1 § 5.1; the one
-- rule, LastFmService._update_artist_gender writes it): she/her against
-- he/his, a clear lead only. NULL for a page about several artists of the
-- name (Last.fm's disambiguation forms: "There are … artists" but "there is
-- no …", "1)…", "X is the name of at least…", "Several artists share this
-- name", a count of artists and "this name" anywhere) and for a text under
-- 200 characters; never 'mixed' — "they"
-- says a group, a type MusicBrainz states. Never read for a Group or a Choir:
-- their gender is their singers' voice.
CREATE OR REPLACE FUNCTION bio_gender_reading(_content text) RETURNS artist_gender
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN _content IS NULL OR length(_content) < 200 THEN NULL
                WHEN h ~ '^\W*(1\s*[\).:\]]|\(1\)|\[1\])'
                  OR h ~ '^\W*(\*?note:\s*)?(there (are|is|were|have been)|there(''|’)s|the are)\s+(also\s+)?(?!(no|not|none|nobody|few|little|only)\M)(\S+\s+){0,3}(different\s+)?(music\s+)?(artists?|bands?|acts?|musicians?|groups?|projects?|djs?|producers?|people|entities)\M'
                  OR h ~ '^\W*(more than one|several|multiple|many|a couple of|at least \w+|two|three|four|five|six|seven|eight|nine|ten|\d+)\s+(different\s+)?(music\s+)?(artists?|bands?|acts?|musicians?|groups?|projects?|djs?|producers?|entities)\M.{0,40}(\m(this|the|same|that) name\M|\mnamed\M|\mcalled\M|\mshare\M|\msharing\M|\mgo(es)? by\M)'
                  OR h ~ '\m(more than one|several|multiple|many|a couple of|at least \w+|two|three|four|five|six|seven|eight|nine|ten|\d+)\s+(different\s+)?(music\s+)?(artists?|bands?|acts?|musicians?|groups?|projects?|djs?|producers?|people|entities)\M.{0,40}(\m(this|the|same|that) name\M|\mshare (this|the|a|that) name\M|\msharing (this|the|a|that) name\M|\mgo(es)? by (this|the|that) name\M)'
                  OR h ~ '\mname of (at least \w+|several|multiple|many|two|three|\d+) '
                THEN NULL
                WHEN fe >= 2 AND fe > ma * 2 AND (ma = 0 OR fe - ma >= 4) THEN 'female'
                WHEN ma >= 2 AND ma > fe * 2 AND (fe = 0 OR ma - fe >= 4) THEN 'male'
                ELSE 'unknown' END::artist_gender
      FROM (SELECT lower(left(regexp_replace(_content, '\s+', ' ', 'g'), 300)) AS h,
                   regexp_count(lower(_content), '\y(she|her)\y') AS fe,
                   regexp_count(lower(_content), '\y(he|his)\y') AS ma) x
$$;

-- `artist_type` and `gender` of `_artists`, derived again from their inputs
-- alone — MusicBrainz's word (mb_artist_word), else the word a seed or a
-- share carried from its exporter's MusicBrainz rows (`carried_gender`),
-- else the bio's (`bio_gender`) — never from the value they hold, so a word
-- MusicBrainz withdraws (a namesake bound later, a binding removed, a dump
-- that says otherwise) goes with it. A collaboration (canon.split) keeps its
-- type and the bio's gender: a member's MBID is not the act's. A Group or a Choir whose voice facts are
-- held loses its bio's word for good (`bio_gender` NULL): the bio's reading
-- of a group's story was never its voice, and no old reading outlives the
-- window. Called where the inputs change: a binding (the triggers below), a
-- dump load or its removal (mb_dump_load), a slice's rows (mb_slice_client,
-- slice_rebuild), the bio's reading (lastfm.LastFmService.
-- _update_artist_gender), a split or a demotion (canon.split,
-- canon.migrations). Its artists' rows are locked first, in id order, and
-- their values derived after, by a statement of its own: under READ
-- COMMITTED that statement reads what a writer it waited for committed (a
-- bio's reading, a binding), never a snapshot from before the wait; two
-- applies over overlapping artists queue instead of deadlocking. Only the
-- rows whose values move are written. Returns the rows changed.
CREATE OR REPLACE FUNCTION apply_mb_artist_facts(_artists uuid[]) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    n integer;
BEGIN
    PERFORM 1 FROM artists WHERE id = ANY(_artists) ORDER BY id FOR NO KEY UPDATE;
    WITH x AS (
        SELECT a.id, c.collab, a.bio_gender, a.carried_gender,
               mb_artist_type_id(a.id) AS t,
               CASE WHEN NOT c.collab THEN mb_artist_word(a.id) END AS word
          FROM artists a
          CROSS JOIN LATERAL (SELECT a.artist_type IS NOT DISTINCT FROM 'collaboration' AS collab) c
         WHERE a.id = ANY(_artists)
    ), f AS (
        SELECT x.id,
               CASE WHEN x.collab THEN 'collaboration'::artist_type
                    ELSE coalesce(mb_artist_type(x.id), 'unknown') END AS artist_type,
               CASE WHEN x.collab THEN coalesce(x.bio_gender, 'unknown')
                    ELSE coalesce(x.word, x.carried_gender, x.bio_gender, 'unknown') END AS gender,
               CASE WHEN NOT x.collab AND x.t IN (2, 6) AND x.word IS NOT NULL THEN NULL
                    ELSE x.bio_gender END AS bio_gender
          FROM x
    ), changed AS (
        UPDATE artists a
           SET artist_type = f.artist_type, gender = f.gender, bio_gender = f.bio_gender,
               updated_at = now()
          FROM f
         WHERE a.id = f.id
           AND (a.artist_type, a.gender, a.bio_gender)
               IS DISTINCT FROM (f.artist_type, f.gender, f.bio_gender)
        RETURNING 1
    )
    SELECT count(*)::int INTO n FROM changed;
    RETURN n;
END;
$$;

-- Every canon tier binds an MBID here, so no insert site can forget it. Once
-- a statement, over the artists whose bindings it changed: a bulk bind (the
-- phantom canon, the seed) makes one apply, not one a row, and a statement
-- that touches no binding's pair (a confidence, a name) makes none.
CREATE OR REPLACE FUNCTION artist_mbids_apply_facts() RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        PERFORM apply_mb_artist_facts(ARRAY(SELECT DISTINCT artist_id FROM bound));
    ELSIF TG_OP = 'DELETE' THEN
        PERFORM apply_mb_artist_facts(ARRAY(SELECT DISTINCT artist_id FROM unbound));
    ELSE
        PERFORM apply_mb_artist_facts(ARRAY(
            SELECT n.artist_id FROM bound n
             WHERE NOT EXISTS (SELECT 1 FROM unbound o
                                WHERE o.mbid = n.mbid AND o.artist_id = n.artist_id)
            UNION
            SELECT o.artist_id FROM unbound o
             WHERE NOT EXISTS (SELECT 1 FROM bound n
                                WHERE n.mbid = o.mbid AND n.artist_id = o.artist_id)));
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE TRIGGER apply_mb_artist_facts_ins AFTER INSERT ON artist_mbids
    REFERENCING NEW TABLE AS bound
    FOR EACH STATEMENT EXECUTE FUNCTION artist_mbids_apply_facts();
CREATE OR REPLACE TRIGGER apply_mb_artist_facts_upd AFTER UPDATE ON artist_mbids
    REFERENCING OLD TABLE AS unbound NEW TABLE AS bound
    FOR EACH STATEMENT EXECUTE FUNCTION artist_mbids_apply_facts();
CREATE OR REPLACE TRIGGER apply_mb_artist_facts_del AFTER DELETE ON artist_mbids
    REFERENCING OLD TABLE AS unbound
    FOR EACH STATEMENT EXECUTE FUNCTION artist_mbids_apply_facts();

CREATE TABLE IF NOT EXISTS mb_artist_credit (
    id            INTEGER PRIMARY KEY,
    name          TEXT,
    artist_count  SMALLINT,
    ref_count     INTEGER,
    created       TIMESTAMPTZ,
    edits_pending INTEGER,
    gid           UUID
);

CREATE TABLE IF NOT EXISTS mb_artist_credit_name (
    artist_credit INTEGER,
    position      SMALLINT,
    artist        INTEGER,
    name          TEXT,
    join_phrase   TEXT,
    PRIMARY KEY (artist_credit, position)
);

CREATE TABLE IF NOT EXISTS mb_release_group (
    id            INTEGER PRIMARY KEY,
    gid           UUID,
    name          TEXT,
    artist_credit INTEGER,
    type          INTEGER,
    comment       TEXT,
    edits_pending INTEGER,
    last_updated  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS mb_release_group_primary_type (
    id          INTEGER PRIMARY KEY,
    name        TEXT,
    parent      INTEGER,
    child_order INTEGER,
    description TEXT,
    gid         UUID
);

CREATE TABLE IF NOT EXISTS mb_release_group_secondary_type (
    id          INTEGER PRIMARY KEY,
    name        TEXT,
    parent      INTEGER,
    child_order INTEGER,
    description TEXT,
    gid         UUID
);

CREATE TABLE IF NOT EXISTS mb_release_group_secondary_type_join (
    release_group  INTEGER,
    secondary_type INTEGER,
    created        TIMESTAMPTZ,
    PRIMARY KEY (release_group, secondary_type)
);

CREATE TABLE IF NOT EXISTS mb_release (
    id            INTEGER PRIMARY KEY,
    gid           UUID,
    name          TEXT,
    artist_credit INTEGER,
    release_group INTEGER,
    status        INTEGER,
    packaging     INTEGER,
    language      INTEGER,
    script        INTEGER,
    barcode       TEXT,
    comment       TEXT,
    edits_pending INTEGER,
    quality       SMALLINT,
    last_updated  TIMESTAMPTZ
);

-- Release dates (the release-group's first_year for missing-album discovery
-- = MIN over both). In the dump since 2026-06-12 — empty until the next
-- "Update MB data" run; consumers must tolerate NULL first_year meanwhile.
CREATE TABLE IF NOT EXISTS mb_release_country (
    release    INTEGER,
    country    INTEGER,
    date_year  SMALLINT,
    date_month SMALLINT,
    date_day   SMALLINT,
    PRIMARY KEY (release, country)
);

CREATE TABLE IF NOT EXISTS mb_release_unknown_country (
    release    INTEGER PRIMARY KEY,
    date_year  SMALLINT,
    date_month SMALLINT,
    date_day   SMALLINT
);

CREATE TABLE IF NOT EXISTS mb_artist_alias (
    id                 INTEGER PRIMARY KEY,
    artist             INTEGER,
    name               TEXT,
    locale             TEXT,
    edits_pending      INTEGER,
    last_updated       TIMESTAMPTZ,
    type               INTEGER,
    sort_name          TEXT,
    begin_date_year    SMALLINT, begin_date_month SMALLINT, begin_date_day SMALLINT,
    end_date_year      SMALLINT, end_date_month   SMALLINT, end_date_day   SMALLINT,
    primary_for_locale BOOLEAN,
    ended              BOOLEAN
);

CREATE TABLE IF NOT EXISTS mb_area (
    id              INTEGER PRIMARY KEY,
    gid             UUID,
    name            TEXT,
    type            INTEGER,
    edits_pending   INTEGER,
    last_updated    TIMESTAMPTZ,
    begin_date_year SMALLINT, begin_date_month SMALLINT, begin_date_day SMALLINT,
    end_date_year   SMALLINT, end_date_month   SMALLINT, end_date_day   SMALLINT,
    ended           BOOLEAN,
    comment         TEXT
);

-- Etap 2: tracklist (release-ID by content + track normalization).
-- Column order MUST match MB CreateTables.sql exactly (positional COPY).
CREATE TABLE IF NOT EXISTS mb_recording (
    id            INTEGER PRIMARY KEY,
    gid           UUID,
    name          TEXT,
    artist_credit INTEGER,
    length        INTEGER,
    comment       TEXT,
    edits_pending INTEGER,
    last_updated  TIMESTAMPTZ,
    video         BOOLEAN
);

-- MusicBrainz's word that a recording MBID was merged into another recording
-- (the dump's recording_gid_redirect, one hop: MusicBrainz re-points the
-- older redirects at a merge). A file stamped with a gid since merged reads
-- its recording through it (canon.occurrence._FILES_SQL, B-265).
CREATE TABLE IF NOT EXISTS mb_recording_gid_redirect (
    gid     UUID,
    new_id  INTEGER,
    created TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS mb_track (
    id            INTEGER,
    gid           UUID,
    recording     INTEGER,
    medium        INTEGER,
    position      INTEGER,
    number        TEXT,
    name          TEXT,
    artist_credit INTEGER,
    length        INTEGER,
    edits_pending INTEGER,
    last_updated  TIMESTAMPTZ,
    is_data_track BOOLEAN
);

CREATE TABLE IF NOT EXISTS mb_medium (
    id            INTEGER PRIMARY KEY,
    release       INTEGER,
    position      INTEGER,
    format        INTEGER,
    name          TEXT,
    edits_pending INTEGER,
    last_updated  TIMESTAMPTZ,
    track_count   INTEGER,
    gid           UUID
);

CREATE TABLE IF NOT EXISTS mb_medium_format (
    id            INTEGER PRIMARY KEY,
    name          TEXT,
    parent        INTEGER,
    child_order   INTEGER,
    year          SMALLINT,
    has_discids   BOOLEAN,
    description   TEXT,
    gid           UUID
);

CREATE TABLE IF NOT EXISTS mb_release_label (
    id             INTEGER,
    release        INTEGER,
    label          INTEGER,
    catalog_number TEXT,
    last_updated   TIMESTAMPTZ
);

-- URL relationships, BANDCAMP ONLY. The Buy affordance on a phantom album
-- (docs/design/PHANTOM-DISCOVERY.md D5) resolves through them offline: the
-- album's release group → its releases → their Bandcamp page, else a credited
-- artist's page. The loader keeps a url row only when it points at
-- *.bandcamp.com and a link row only when its url survived — ~1/25 of MB's
-- url table (mb_dump_load._ROW_FILTERS). Column order mirrors the dump. MB's
-- link/link_type tables are not needed: the domain is the store. Empty on a
-- dump loaded before 2026-09-17 until the next update adds them.
CREATE TABLE IF NOT EXISTS mb_url (
    id            INTEGER PRIMARY KEY,
    gid           UUID,
    url           TEXT,
    edits_pending INTEGER,
    last_updated  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS mb_l_artist_url (
    id             INTEGER PRIMARY KEY,
    link           INTEGER,
    entity0        INTEGER,        -- mb_artist.id
    entity1        INTEGER,        -- mb_url.id
    edits_pending  INTEGER,
    last_updated   TIMESTAMPTZ,
    link_order     INTEGER,
    entity0_credit TEXT,
    entity1_credit TEXT
);

CREATE TABLE IF NOT EXISTS mb_l_release_url (
    id             INTEGER PRIMARY KEY,
    link           INTEGER,
    entity0        INTEGER,        -- mb_release.id
    entity1        INTEGER,        -- mb_url.id
    edits_pending  INTEGER,
    last_updated   TIMESTAMPTZ,
    link_order     INTEGER,
    entity0_credit TEXT,
    entity1_credit TEXT
);

-- The voice facts (VOICE-BUILD, 2026-12-10): who sings on a recording, who is
-- in a band, and the attributes that say lead, background or choir —
-- mb_artist_voice reads a Group's or a Choir's voice from them. Column order
-- mirrors the dump; the loader keeps only the rows the rule reads
-- (mb_dump_load._ROW_FILTERS): links of type 149 (artist–recording "vocal")
-- and 103 ("member of band"), their relations and attributes. A slice
-- carries a matched group's subtree of them (mb_slice_queries.get_slice_one).
-- Empty on a dump loaded before 2026-12-10 until the next update adds them.
-- The vocal attribute tree (mb_link_attribute_type, root 3) is not loaded
-- and never travels: it is the rows below, as MusicBrainz states them — no
-- slice author can move a voice type from lead to background on every node.
-- A voice type MusicBrainz adds later is a plain vocal credit until a delta
-- adds its row.
CREATE TABLE IF NOT EXISTS mb_link (
    id               INTEGER PRIMARY KEY,
    link_type        INTEGER,
    begin_date_year  SMALLINT, begin_date_month SMALLINT, begin_date_day SMALLINT,
    end_date_year    SMALLINT, end_date_month   SMALLINT, end_date_day   SMALLINT,
    attribute_count  INTEGER,
    created          TIMESTAMPTZ,
    ended            BOOLEAN
);

CREATE TABLE IF NOT EXISTS mb_link_attribute (
    link           INTEGER,        -- mb_link.id
    attribute_type INTEGER,        -- mb_link_attribute_type.id
    created        TIMESTAMPTZ,
    PRIMARY KEY (link, attribute_type)
);

CREATE TABLE IF NOT EXISTS mb_link_attribute_type (
    id           INTEGER PRIMARY KEY,
    parent       INTEGER,
    root         INTEGER,
    child_order  INTEGER,
    gid          UUID,
    name         TEXT,
    description  TEXT,
    last_updated TIMESTAMPTZ
);

INSERT INTO mb_link_attribute_type (id, parent, root, child_order, gid, name) VALUES
    (3,    NULL, 3, 2, 'd92884b7-ee0c-46d5-96f3-918196ba8c5b', 'vocal'),
    (4,    3,    3, 0, '8e2a3255-87c2-4809-a174-98cb3704f1a5', 'lead vocals'),
    (12,   3,    3, 3, '75052401-7340-4e5b-a71d-ea024a128849', 'background vocals'),
    (13,   3,    3, 2, '43427f08-837b-46b8-bc77-483453af6a7b', 'choir vocals'),
    (461,  3,    3, 3, 'c359be96-620a-435c-bd25-2eb0ce81a22e', 'other vocals'),
    (5,    4,    3, 0, '9f63c4ba-b76f-40d5-9e99-2fb08bd4c286', 'alto vocals'),
    (6,    4,    3, 1, 'a40b43ed-2722-4b4a-98a5-478283cdf8df', 'baritone vocals'),
    (7,    4,    3, 2, '1bfdb77e-f339-4e8e-9627-331ca9d9e920', 'bass vocals'),
    (8,    4,    3, 3, '435a19f5-55dc-4a08-8c59-4257680b4217', 'countertenor vocals'),
    (9,    4,    3, 4, 'f81325d7-593c-4197-b776-4f8a62c67a8e', 'mezzo-soprano vocals'),
    (10,   4,    3, 5, 'e88f0be8-a07e-4c0d-bd06-e938eea4d5f6', 'soprano vocals'),
    (11,   4,    3, 6, '122c11da-651f-46cc-9118-c523a14afa1d', 'tenor vocals'),
    (230,  4,    3, 0, '80d94f2e-e38f-4561-add2-c866f083d276', 'contralto vocals'),
    (231,  4,    3, 0, '629763ee-3dc7-4225-b209-0ebb6d49bfab', 'bass-baritone vocals'),
    (834,  4,    3, 0, '433631a2-68b7-49e6-90b4-5af19e26fc75', 'treble vocals'),
    (1060, 4,    3, 7, 'a31bdea5-7ef5-4a35-81c9-2abed9850d6d', 'meane vocals'),
    (561,  461,  3, 0, 'd3a36e62-a7c4-4eb9-839f-adfebe87ac12', 'spoken vocals'),
    (1151, 461,  3, 0, 'ed220196-6250-456d-ab7b-465bee605b16', 'whistling')
ON CONFLICT (id) DO UPDATE SET parent = EXCLUDED.parent, root = EXCLUDED.root,
    child_order = EXCLUDED.child_order, gid = EXCLUDED.gid, name = EXCLUDED.name;

CREATE TABLE IF NOT EXISTS mb_l_artist_recording (
    id             INTEGER PRIMARY KEY,
    link           INTEGER,
    entity0        INTEGER,        -- mb_artist.id: the singer
    entity1        INTEGER,        -- mb_recording.id
    edits_pending  INTEGER,
    last_updated   TIMESTAMPTZ,
    link_order     INTEGER,
    entity0_credit TEXT,
    entity1_credit TEXT
);

CREATE TABLE IF NOT EXISTS mb_l_artist_artist (
    id             INTEGER PRIMARY KEY,
    link           INTEGER,
    entity0        INTEGER,        -- mb_artist.id: the member
    entity1        INTEGER,        -- mb_artist.id: the band
    edits_pending  INTEGER,
    last_updated   TIMESTAMPTZ,
    link_order     INTEGER,
    entity0_credit TEXT,
    entity1_credit TEXT
);

-- Folksonomy tags (mb_tag, mb_artist_tag) come from the mbdump-derived archive
-- (column order MIRRORS the MB dump exactly — default COPY round-trips). The
-- curated genre vocabulary (mb_genre) is NOT in the streamed archives; it's
-- populated name-only from the MB API (mb_dump_load.load_genre_list). Genres are
-- the curated subset of tags: an artist's genres = artist_tag ⋈ tag ⋈ genre on
-- lower(name), count > 0 — raw folksonomy tags (e.g. "uk") never participate.
CREATE TABLE IF NOT EXISTS mb_genre (
    id            INTEGER,
    gid           UUID,
    name          TEXT,
    comment       TEXT,
    edits_pending INTEGER,
    last_updated  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS mb_tag (
    id        INTEGER,
    name      TEXT,
    ref_count INTEGER
);

CREATE TABLE IF NOT EXISTS mb_artist_tag (
    artist       INTEGER,
    tag          INTEGER,
    count        INTEGER,
    last_updated TIMESTAMPTZ
);

-- Release-group tags = the album-genre source (release_group ⋈ tag ⋈ genre).
-- Same mbdump-derived archive and column order as the other *_tag tables.
CREATE TABLE IF NOT EXISTS mb_release_group_tag (
    release_group INTEGER,
    tag           INTEGER,
    count         INTEGER,
    last_updated  TIMESTAMPTZ
);

-- One row per MBID. A slice's artist or group row under an MBID another row
-- holds under another id is a clash, as is a row whose id another row holds
-- under another MBID: none of the slice's rows land until MusicBrainz's answers
-- settle it (desktop/mb_slice_client.py).
CREATE UNIQUE INDEX IF NOT EXISTS uq_mb_artist_gid         ON mb_artist(gid);
CREATE INDEX IF NOT EXISTS idx_mb_artist_name_trgm      ON mb_artist     USING gin (lower(name) gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mb_artist_sortname_trgm  ON mb_artist     USING gin (lower(sort_name) gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mb_artist_alias_artist   ON mb_artist_alias(artist);
CREATE INDEX IF NOT EXISTS idx_mb_artist_alias_name_trgm ON mb_artist_alias USING gin (lower(name) gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mb_artist_name_lower      ON mb_artist(lower(name));
CREATE INDEX IF NOT EXISTS idx_mb_artist_alias_name_lower ON mb_artist_alias(lower(name));
-- P2P search prefix arm: trigram GIN cannot serve LIKE 'xy%' (no complete
-- trigram in a 2-char pattern -> seqscan, measured ~1.4s), and the plain
-- lower() btree can't do LIKE under a non-C collation. text_pattern_ops
-- makes any-length prefixes an index range scan.
CREATE INDEX IF NOT EXISTS idx_mb_artist_name_prefix      ON mb_artist(lower(name) text_pattern_ops);
CREATE INDEX IF NOT EXISTS idx_mb_artist_alias_name_prefix ON mb_artist_alias(lower(name) text_pattern_ops);
CREATE INDEX IF NOT EXISTS idx_mb_artist_unaccent        ON mb_artist(f_unaccent(name));
CREATE INDEX IF NOT EXISTS idx_mb_artist_alias_unaccent  ON mb_artist_alias(f_unaccent(name));
CREATE INDEX IF NOT EXISTS idx_mb_artist_sortname_lower  ON mb_artist(lower(sort_name));
-- A composer value the dump knows whole by its sort name stays one name
-- (credits._known_whole), compared accent-folded as names are.
CREATE INDEX IF NOT EXISTS idx_mb_artist_sortname_unaccent ON mb_artist(f_unaccent(sort_name));
-- The AI canon's candidates held by an alias's sort name (canon/ai_canon._SORT_SQL).
CREATE INDEX IF NOT EXISTS idx_mb_artist_alias_sortname_lower ON mb_artist_alias(lower(sort_name));
CREATE INDEX IF NOT EXISTS idx_mb_artist_alias_sortname_unaccent ON mb_artist_alias(f_unaccent(sort_name));
CREATE INDEX IF NOT EXISTS idx_mb_track_credit           ON mb_track(artist_credit);
CREATE INDEX IF NOT EXISTS idx_mb_acn_artist            ON mb_artist_credit_name(artist);
CREATE INDEX IF NOT EXISTS idx_mb_rg_credit             ON mb_release_group(artist_credit);
-- A release group is looked up by its gid from the album row: every album a
-- discography mint materializes reads its releases' tracklists that way.
CREATE UNIQUE INDEX IF NOT EXISTS uq_mb_release_group_gid  ON mb_release_group(gid);
CREATE INDEX IF NOT EXISTS idx_mb_rg_type               ON mb_release_group(type);
CREATE INDEX IF NOT EXISTS idx_mb_rg_name_trgm          ON mb_release_group USING gin (lower(name) gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_mb_release_rg            ON mb_release(release_group);
-- the positional pass's candidates: the releases a candidate artist's credit names
CREATE INDEX IF NOT EXISTS idx_mb_release_credit        ON mb_release(artist_credit);
CREATE INDEX IF NOT EXISTS idx_mb_release_country_rel   ON mb_release_country(release);
CREATE INDEX IF NOT EXISTS idx_mb_rgstj_secondary       ON mb_release_group_secondary_type_join(secondary_type);
CREATE INDEX IF NOT EXISTS idx_mb_track_medium          ON mb_track(medium);
CREATE INDEX IF NOT EXISTS idx_mb_medium_release        ON mb_medium(release);
CREATE INDEX IF NOT EXISTS idx_mb_release_label_rel     ON mb_release_label(release);
CREATE INDEX IF NOT EXISTS idx_mb_recording_ac          ON mb_recording(artist_credit);
-- A recording is looked up by its MBID from the files and slots bound to it
-- (the credit-head canon, the content path's credit, the fold's keeper, the
-- occurrence completion): one MBID is one row (BACKGROUND-COST-1).
CREATE UNIQUE INDEX IF NOT EXISTS uq_mb_recording_gid      ON mb_recording(gid);
CREATE UNIQUE INDEX IF NOT EXISTS uq_mb_recording_gid_redirect ON mb_recording_gid_redirect(gid);
CREATE INDEX IF NOT EXISTS idx_mb_track_recording       ON mb_track(recording);
CREATE INDEX IF NOT EXISTS idx_mb_artist_tag_artist     ON mb_artist_tag(artist);
CREATE INDEX IF NOT EXISTS idx_mb_tag_id                ON mb_tag(id);
CREATE INDEX IF NOT EXISTS idx_mb_rg_tag_rg             ON mb_release_group_tag(release_group);
CREATE INDEX IF NOT EXISTS idx_mb_genre_name_lower      ON mb_genre(lower(name));
CREATE INDEX IF NOT EXISTS idx_mb_l_artist_url_artist   ON mb_l_artist_url(entity0);
CREATE INDEX IF NOT EXISTS idx_mb_l_release_url_release ON mb_l_release_url(entity0);
CREATE INDEX IF NOT EXISTS idx_mb_l_artist_recording_recording ON mb_l_artist_recording(entity1);
CREATE INDEX IF NOT EXISTS idx_mb_l_artist_recording_artist    ON mb_l_artist_recording(entity0);
CREATE INDEX IF NOT EXISTS idx_mb_l_artist_artist_band         ON mb_l_artist_artist(entity1);
CREATE INDEX IF NOT EXISTS idx_mb_l_artist_artist_member       ON mb_l_artist_artist(entity0);

-- P2P MB slices land via INSERT ... ON CONFLICT DO NOTHING, which needs a
-- conflict target on every shipped table — these four have no PK in the dump
-- schema. (idx_mb_tag_id above is redundant with uq_mb_tag_id but kept: live
-- DBs already have it and 001 must stay idempotent against them.)
CREATE UNIQUE INDEX IF NOT EXISTS uq_mb_track_id           ON mb_track(id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_mb_tag_id             ON mb_tag(id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_mb_artist_tag         ON mb_artist_tag(artist, tag);
CREATE UNIQUE INDEX IF NOT EXISTS uq_mb_release_group_tag  ON mb_release_group_tag(release_group, tag);

-- Provenance of P2P-fetched MB slices (dump-less nodes). One row per queried
-- artist name, including zero-match (matched_ids = 0): the slice is a closed
-- world per name, so "no such artist" is an answer, not a retry. A later full
-- dump load supersedes slice rows (TRUNCATE+COPY) but this log stays — it only
-- gates re-asking peers, which the VERSION marker disables anyway.
-- Authorship: slice content is public MB data and is NOT signed per row; the
-- serving node signs the whole response (Ed25519 over the canonical payload
-- hash, see mb_slice_queries.receipt_message). source_pubkey + receipt +
-- payload_sha256 are the verified, durable evidence of who produced the batch
-- this name arrived in.
CREATE TABLE IF NOT EXISTS mb_slice_fetches (
    name_key       TEXT PRIMARY KEY,           -- lower(trim(name))
    source_node    TEXT,
    dump_version   TEXT,
    matched_ids    INTEGER NOT NULL DEFAULT 0,
    source_pubkey  TEXT,                       -- hex Ed25519, verified before import
    receipt        TEXT,                       -- hex signature over payload_sha256
    payload_sha256 TEXT,
    source_addr    UUID,                       -- uuid5(NS, 'node_addr:{host}') — pseudonymized, ban correlation
    fetched_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    relay          CHAR(64),                   -- the node that passed it, by the key its TLS channel proved
    -- The answer counts for nothing (its blob lost a clash, or a rebuild left
    -- it out): the name is asked again, of another author first.
    void           BOOLEAN NOT NULL DEFAULT FALSE
);

-- Local ban list for P2P slice sources. Ban anchor is the PUBKEY (proven by
-- receipts); addr is the secondary net: it catches a banned key returning
-- under a fresh identity from the same address. The address id is
-- uuid5(NS, 'node_addr:{host}') — deterministic on every node (cross-node
-- evidence correlation), enumerable back to an IPv4 by design
-- (pseudonymization for uniform storage, not privacy). Bans are LOCAL
-- (no global blacklist — see P2P-SYNC-INTEGRITY); rows are inserted manually
-- or by the future spot-check/flag flow.
CREATE TABLE IF NOT EXISTS p2p_node_bans (
    id          SERIAL PRIMARY KEY,
    pubkey      TEXT,
    addr        UUID,
    reason      TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (pubkey IS NOT NULL OR addr IS NOT NULL)
);

-- Identity registry: every CERTIFIED peer identity this node has met
-- (identity certificate v2 fields, the witnessed-age anchor first_seen_at,
-- the proof-of-work verification status). Local: the rows are never shared;
-- a verified identity's certificate and proof travel beside the slices and
-- sealed payloads it authored (desktop/p2p/slice_trust.py). Verification
-- is lazy — the one-time ~2 GiB Argon2id check runs when the identity first
-- claims something identity-gated (token accept today); a forged proof marks
-- the row failed AND inserts a p2p_node_bans row (deterministic evidence).
-- Registry rules live in desktop/p2p/identity_registry.py (issued_at anchor
-- must match, method only pow -> email, first_seen_at survives, and verified
-- does unless a pow certificate is signed anew).
DO $$ BEGIN
    CREATE TYPE p2p_cert_method AS ENUM ('pow', 'email');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE p2p_email_class AS ENUM ('major', 'other', 'disposable');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE p2p_identity_status AS ENUM ('unverified', 'verified', 'failed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS p2p_identities (
    pubkey          TEXT PRIMARY KEY,               -- hex Ed25519
    cert_v          SMALLINT NOT NULL,
    method          p2p_cert_method NOT NULL,
    issued_at       TIMESTAMPTZ NOT NULL,           -- authority anchor (first issuance)
    difficulty      BIGINT NOT NULL,                -- expected PoW attempts pinned in the cert
    params_version  SMALLINT NOT NULL,
    email_token     TEXT,                           -- HMAC under the Worker pepper; equality = same mailbox
    email_class     p2p_email_class,
    email_domain_token TEXT,                        -- HMAC of the mailbox DOMAIN; a rare shared domain = cluster axis
    issuer          TEXT NOT NULL,
    cert_sig        TEXT NOT NULL,                  -- the PoW challenge
    proof_nonce     TEXT,
    status          p2p_identity_status NOT NULL DEFAULT 'unverified',
    fail_reason     TEXT,
    first_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),   -- WITNESSED age anchor, never issued_at
    verified_at     TIMESTAMPTZ,
    last_seen_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    contacts        BIGINT NOT NULL DEFAULT 1,
    first_addr      UUID,                           -- uuid5(NS, 'node_addr:{host}')
    last_addr       UUID,
    predecessor     TEXT,                           -- cert v4: the key that held the mailbox before (notary-named)
    succeeded_by    TEXT,                           -- the current holder, set here when the successor is observed
    first_subnet    UUID,                           -- uuid5(NS, 'node_subnet:{/24|/48}') — the subnet axis of similarity
    last_subnet     UUID
);
CREATE INDEX IF NOT EXISTS idx_p2p_identities_email_token
    ON p2p_identities (email_token) WHERE email_token IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_p2p_identities_first_addr ON p2p_identities (first_addr) WHERE first_addr IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_p2p_identities_last_addr ON p2p_identities (last_addr) WHERE last_addr IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_p2p_identities_first_subnet ON p2p_identities (first_subnet) WHERE first_subnet IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_p2p_identities_last_subnet ON p2p_identities (last_subnet) WHERE last_subnet IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_p2p_identities_email_domain
    ON p2p_identities (email_domain_token) WHERE email_domain_token IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_p2p_identities_last_seen ON p2p_identities (last_seen_at);
CREATE INDEX IF NOT EXISTS idx_p2p_identities_issued ON p2p_identities (issued_at);

-- Witness records: what this node saw of other identities — the first
-- sighting of each certificate of each foreign identity, per channel
-- (desktop/p2p/witness.py). Witnessed age can count only what was recorded,
-- and the identity registry (p2p_identities) is no record: it is mutable,
-- evicted past its cap, rewritten by succession and filled only on the side
-- that was contacted.
-- A row keeps the certificate exactly as the authority signed it
-- (cert_payload + cert_sig; the other certificate columns are its fields,
-- for queries), how it came (via = the deliverer of a carried one), this
-- node's clock, and the notary's seal: this node's signature over the
-- statement, then a SELF-CONTAINED copy of the Worker stamp of the batch it
-- rode. No foreign key at all: signing_batches is emptied by an identity-rule
-- migration (canon/migrations._shed_all_seals), and a registry row is
-- evicted. Append-only, enforced below: a recorded sighting never changes —
-- only its seal fills, once — unlike the analysis tables, whose seal_guard
-- sheds a seal when content changes (there content may change; here it is a
-- past observation), and no row is ever deleted. Growth is bounded where
-- rows come in (per-channel daily ceilings), never by deletion. Life data,
-- local only: never in the sync protocol, a share export or the seed as a
-- row; only a certificate it holds travels, alone, in the `authors` map of
-- the sealed payloads its author's records ride (desktop/p2p/slice_trust.py).
DO $$ BEGIN
    CREATE TYPE p2p_witness_channel AS ENUM ('introduced', 'handshake', 'probe', 'carried');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS p2p_witness (
    id                  BIGSERIAL PRIMARY KEY,
    witness_v           SMALLINT NOT NULL DEFAULT 1,   -- the statement's payload version (witness.py)
    subject             TEXT NOT NULL,                 -- hex Ed25519 of the identity seen
    cert_payload        TEXT NOT NULL,                 -- 'sautium-birth:v4:…', exactly as signed
    cert_sig            TEXT NOT NULL,
    issuer              TEXT NOT NULL,
    cert_v              SMALLINT NOT NULL,
    issued_at           TIMESTAMPTZ NOT NULL,
    method              p2p_cert_method NOT NULL,
    difficulty          BIGINT NOT NULL,
    params_version      SMALLINT NOT NULL,
    email_token         TEXT,
    email_class         p2p_email_class,
    email_domain_token  TEXT,
    predecessor         TEXT,
    channel             p2p_witness_channel NOT NULL,
    via                 TEXT,                          -- the deliverer of a carried certificate
    seen_at             TIMESTAMPTZ NOT NULL DEFAULT date_trunc('second', now()),
    author_pubkey       CHAR(64),                      -- the seal: the witness's key and signature …
    signature           CHAR(128),
    batch_root          CHAR(64),                      -- … then the batch and a copy of its stamp
    merkle_proof        JSONB,
    worker_date         TIMESTAMPTZ,
    worker_ip_hash      UUID,
    worker_sig          CHAR(128),
    worker_authority    CHAR(64),
    timestamp_version   SMALLINT,
    UNIQUE (subject, cert_sig, channel),
    -- One spelling of each key and signature, the authority's: hex parsers
    -- take upper case and spaced pairs, and each spelling would be a row.
    CONSTRAINT p2p_witness_hex CHECK (subject ~ '^[0-9a-f]{64}$' AND cert_sig ~ '^[0-9a-f]{128}$'
                                      AND (via IS NULL OR via ~ '^[0-9a-f]{64}$')),
    CONSTRAINT p2p_witness_via_carried CHECK ((channel = 'carried') = (via IS NOT NULL)),
    CONSTRAINT p2p_witness_signed_whole CHECK ((author_pubkey IS NULL) = (signature IS NULL)),
    CONSTRAINT p2p_witness_stamped_signed CHECK (batch_root IS NULL OR signature IS NOT NULL),
    CONSTRAINT p2p_witness_stamp_whole CHECK (
        num_nulls(batch_root, merkle_proof, worker_date, worker_ip_hash,
                  worker_sig, worker_authority, timestamp_version) IN (0, 7))
);
CREATE INDEX IF NOT EXISTS idx_p2p_witness_unsigned
    ON p2p_witness (id) WHERE signature IS NULL;
-- Signed, awaiting a stamp: what a stamp picks up (by author), and the oldest
-- of them, which the notary's backstop is armed from on every pass.
CREATE INDEX IF NOT EXISTS idx_p2p_witness_unstamped
    ON p2p_witness (id) INCLUDE (author_pubkey, signature)
    WHERE signature IS NOT NULL AND batch_root IS NULL;
CREATE INDEX IF NOT EXISTS idx_p2p_witness_waiting
    ON p2p_witness (seen_at) WHERE signature IS NOT NULL AND batch_root IS NULL;
CREATE INDEX IF NOT EXISTS idx_p2p_witness_channel_seen ON p2p_witness (channel, seen_at);

-- The notary signs a row the moment it lands: one wake per statement that
-- inserted anything, heard by the backend's listener on both runtimes (the
-- launcher records from its own process, not its backend's).
CREATE OR REPLACE FUNCTION notify_witness_recorded() RETURNS TRIGGER AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM added) THEN
        PERFORM pg_notify('sautium_witness', '');
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

DO $$ BEGIN
    CREATE TRIGGER trg_p2p_witness_notify
    AFTER INSERT ON p2p_witness
    REFERENCING NEW TABLE AS added
    FOR EACH STATEMENT EXECUTE FUNCTION notify_witness_recorded();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Evidence that can be changed or deleted is not evidence, and a loud error
-- is the right failure. The seal columns are the only ones that move: the
-- signature once, then the stamp once; a stamped row is final.
CREATE OR REPLACE FUNCTION p2p_witness_guard_update() RETURNS TRIGGER AS $$
DECLARE
    seal CONSTANT text[] := ARRAY['author_pubkey', 'signature', 'batch_root', 'merkle_proof',
                                  'worker_date', 'worker_ip_hash', 'worker_sig',
                                  'worker_authority', 'timestamp_version'];
BEGIN
    IF to_jsonb(NEW) - seal IS DISTINCT FROM to_jsonb(OLD) - seal
       OR (OLD.signature IS NOT NULL
           AND ROW(NEW.author_pubkey, NEW.signature) IS DISTINCT FROM ROW(OLD.author_pubkey, OLD.signature))
       OR (OLD.batch_root IS NOT NULL AND to_jsonb(NEW) IS DISTINCT FROM to_jsonb(OLD)) THEN
        RAISE EXCEPTION 'p2p_witness is evidence: a recorded sighting never changes — only its seal fills, once'
            USING HINT = 'docs/design/P2P-SYNC-INTEGRITY.md § "Witness records"';
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION p2p_witness_guard_delete() RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'p2p_witness is evidence: a witness record is never deleted (%)', TG_OP
        USING HINT = 'docs/design/P2P-SYNC-INTEGRITY.md § "Witness records"';
END $$ LANGUAGE plpgsql;

DO $$ BEGIN
    CREATE TRIGGER trg_p2p_witness_guard_update
    BEFORE UPDATE ON p2p_witness
    FOR EACH ROW EXECUTE FUNCTION p2p_witness_guard_update();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TRIGGER trg_p2p_witness_guard_delete
    BEFORE DELETE ON p2p_witness
    FOR EACH STATEMENT EXECUTE FUNCTION p2p_witness_guard_delete();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TRIGGER trg_p2p_witness_guard_truncate
    BEFORE TRUNCATE ON p2p_witness
    FOR EACH STATEMENT EXECUTE FUNCTION p2p_witness_guard_delete();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Contact log — the measurement layer (P2P-SYNC-INTEGRITY.md "measure
-- before you arm"): one row per served peer request (who / what / how much),
-- 30-day retention under a row cap, plus the per-endpoint cost EMA that will
-- become base(action) of the pricing formula. Local, never shared. Written
-- off the request path by desktop/p2p/contact_log.py.
DO $$ BEGIN
    CREATE TYPE p2p_lane AS ENUM ('anonymous', 'stranger', 'identity');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS p2p_contact_events (
    id          BIGSERIAL PRIMARY KEY,
    ts          TIMESTAMPTZ NOT NULL DEFAULT now(),
    pubkey      TEXT,                               -- signed requests only
    addr        UUID,                               -- uuid5(NS, 'node_addr:{host}')
    subnet      UUID,                               -- uuid5(NS, 'node_subnet:{/24 | /48}')
    endpoint    TEXT NOT NULL,                      -- route family: sync.pull, mb.search, chat.handshake…
    lane        p2p_lane,                           -- NULL outside identity-bound routes
    status      SMALLINT NOT NULL,
    bytes_in    INTEGER NOT NULL DEFAULT 0,
    bytes_out   INTEGER NOT NULL DEFAULT 0,
    wall_ms     REAL NOT NULL,
    cpu_ms      REAL NOT NULL,                      -- process-wide CPU delta (over-attributes under concurrency)
    items       INTEGER,                            -- request size in ids/names when known, never what they are
    gate_price  SMALLINT,                           -- would-be admission price (shadow) / charged (enforce)
    gate_status TEXT                                -- ok | required | failed | replay | expired | busy | invalid
);
CREATE INDEX IF NOT EXISTS idx_p2p_contact_events_ts ON p2p_contact_events (ts);
CREATE INDEX IF NOT EXISTS idx_p2p_contact_events_pubkey_ts
    ON p2p_contact_events (pubkey, ts) WHERE pubkey IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_p2p_contact_events_addr_ts ON p2p_contact_events (addr, ts);
CREATE INDEX IF NOT EXISTS idx_p2p_contact_events_endpoint_ts ON p2p_contact_events (endpoint, ts);

CREATE TABLE IF NOT EXISTS p2p_action_costs (
    endpoint      TEXT PRIMARY KEY,
    ema_cpu_ms    REAL NOT NULL,
    ema_wall_ms   REAL NOT NULL,
    ema_bytes_out REAL NOT NULL,
    samples       BIGINT NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- libtorrent DHT routing-table snapshot (session_params dht_state): saved
-- at every key re-announce cycle and on shutdown, loaded when the session
-- is created, so the node rejoins the DHT from its last known neighbours
-- instead of the public bootstrap routers — seconds instead of a 30 s
-- bootstrap, and a way in where UDP to those routers is throttled. One row
-- per node; both runtimes keep theirs in their own database
-- (desktop/p2p/dht_state.py).
CREATE TABLE IF NOT EXISTS p2p_dht_state (
    id        SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    state     BYTEA NOT NULL,
    saved_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Every reachable peer this node has met, by node key — the ledger the
-- network-size estimate is taken against (desktop/p2p/network_size.py:
-- capture-recapture between a run's DHT sample and the nodes met before).
-- Host as dialed (a compressed IP or a lowercased name), the port beside it;
-- rows unseen for the sighting window are dropped by the estimator.
CREATE TABLE IF NOT EXISTS p2p_nodes_seen (
    pubkey         TEXT PRIMARY KEY,              -- hex Ed25519: the TLS-verified /health node_id
    host           TEXT NOT NULL,
    port           INTEGER NOT NULL,
    first_seen_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    sightings      INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_p2p_nodes_seen_addr ON p2p_nodes_seen (host, port);

-- Admission-gate pool (Mode B): first-party truths (gold) and unchecked
-- claims (silver) minted as by-products of gate verification, leased into
-- future packets — gold as an O(1) memcmp prefilter, silver as quorum probes.
-- Retire-on-use, abandoned leases retire, never reissued to a recipient
-- sharing a hard axis with anyone who held it (recipient_keys), 7-day TTL,
-- row cap. Local. Logic in desktop/p2p/gate_pool.py + gate_service.py.
DO $$ BEGIN
    CREATE TYPE p2p_pool_class AS ENUM ('gold', 'silver');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE p2p_pool_origin AS ENUM ('sample', 'audit', 'garbage', 'claim', 'seed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS p2p_gate_pool (
    id              BIGSERIAL PRIMARY KEY,
    task_input      BYTEA NOT NULL,                 -- 32-byte task
    answer          BYTEA NOT NULL,                 -- gold: truth; silver: the claim
    class           p2p_pool_class NOT NULL,
    origin          p2p_pool_origin NOT NULL,       -- promoted silver keeps origin 'claim'; 'seed' = idle-minted, authorless
    params_version  SMALLINT NOT NULL,
    source_pubkey   TEXT NOT NULL,
    source_nonce    TEXT NOT NULL,
    votes           SMALLINT NOT NULL DEFAULT 0,
    use_count       INTEGER NOT NULL DEFAULT 0,
    recipient_keys  TEXT[] NOT NULL DEFAULT '{}',   -- pubkey / subnet:… / domain:… of everyone who held it
    leased_nonce    TEXT,
    leased_at       TIMESTAMPTZ,
    lease_deadline  TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ NOT NULL,
    retired_at      TIMESTAMPTZ,
    retire_reason   TEXT
);
CREATE INDEX IF NOT EXISTS idx_p2p_gate_pool_free
    ON p2p_gate_pool (class, expires_at) WHERE retired_at IS NULL AND leased_nonce IS NULL;
CREATE INDEX IF NOT EXISTS idx_p2p_gate_pool_lease
    ON p2p_gate_pool (leased_nonce) WHERE leased_nonce IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_p2p_gate_pool_recipients ON p2p_gate_pool USING GIN (recipient_keys);


-- Persistent rate-limit cooldown for external APIs (Last.fm error 29,
-- Deezer 429/quota). One row per source; the backend arms a row with
-- exponential backoff (30m→24h) on a rate-limit and honors cooldown_until
-- before every call, so a restart mid-cooldown doesn't resume hammering a
-- still-banning source. A source the node cannot reach at all (Last.fm,
-- MusicBrainz) arms it too; Last.fm's outage holds 30m alone and leaves the
-- strikes, which count refusals. See backend/api_cooldown.py.
CREATE TABLE IF NOT EXISTS external_api_cooldown (
    source          TEXT PRIMARY KEY,
    cooldown_until  TIMESTAMP WITH TIME ZONE NOT NULL,
    reason          TEXT,
    strikes         INTEGER NOT NULL DEFAULT 1,
    updated_at      TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ============================================================
-- Views
-- ============================================================

CREATE OR REPLACE VIEW library_stats AS
SELECT
    -- artists in the catalogue: primary on >=1 track with an owned file — a
    -- file here or one held in an HQPlayer's library (owned_files). The join
    -- drops phantom artists (similar-artist and missing-album discovery rows
    -- with no owned files) — same presence rule as total_albums/total_tracks
    -- below. role = 'primary' also drops split markers (verified_split/
    -- verified_collab compounds, 0 tracks) and featured-only members:
    -- bookkeeping rows whose count diverges across nodes with each node's
    -- split/merge history while track identity converges.
    (SELECT COUNT(*) FROM artists a
      WHERE EXISTS (SELECT 1 FROM track_artists ta
                    JOIN owned_files f ON f.track_id = ta.track_id
                    WHERE ta.artist_id = a.id AND ta.role = 'primary')) as total_artists,
    -- owned albums/tracks only: phantom rows (MB missing-album discovery,
    -- no variants/files) are discovery data, not library contents
    (SELECT COUNT(*) FROM albums al
      WHERE EXISTS (SELECT 1 FROM album_variants av
                    JOIN owned_files f ON f.album_variant_id = av.id
                    WHERE av.album_id = al.id)) as total_albums,
    (SELECT COUNT(*) FROM tracks t
      WHERE EXISTS (SELECT 1 FROM owned_files f
                    WHERE f.track_id = t.id)) as total_tracks,
    (SELECT COUNT(*) FROM media_files) as total_media_files,
    -- The coverage counters carry the SAME presence rule as the totals they
    -- are read against. Counting whole tables instead made the numerator
    -- describe a different library from the denominator: phantoms carry
    -- embeddings, and a synced node holds analysis for tracks it has no
    -- file for, so "977 / 442 (221%)" was an honest report of two unrelated
    -- numbers. Per-track counts, not row counts — a second embedding model
    -- would otherwise double the figure on its own. (The audio figures the
    -- Library screen shows come from /stats, read against the tracks with
    -- bytes here — a copy held only at the HQPlayer is never analysed here.)
    (SELECT COUNT(*) FROM tracks t
      WHERE EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = t.id)
        AND EXISTS (SELECT 1 FROM embeddings e WHERE e.track_id = t.id)
    ) as tracks_with_embeddings,
    (SELECT COUNT(*) FROM tracks t
      WHERE EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = t.id)
        AND EXISTS (SELECT 1 FROM track_lyrics tl WHERE tl.track_id = t.id)
    ) as tracks_with_lyrics,
    -- bytes and playing time of the files on THIS node's disk
    (SELECT SUM(duration_seconds) FROM media_files) as total_duration_seconds,
    (SELECT SUM(file_size_bytes) FROM media_files) as total_file_size_bytes,
    -- Genres present in the owned library, not every genre name the node has
    -- ever heard of — a synced node knows thousands it owns no track in.
    (SELECT COUNT(DISTINCT ag.genre_id) FROM album_genres ag
      WHERE EXISTS (SELECT 1 FROM album_variants av
                    JOIN owned_files f ON f.album_variant_id = av.id
                    WHERE av.album_id = ag.album_id)) as unique_genres;


-- The Last.fm-fetched layer — artist_bios, artist_tags, similar_artists,
-- genre_descriptions — is node-local (2026-09-19, migration 019): no seal
-- columns, no import flag, never on the wire, in a share file or in the
-- seed bundle. Last.fm's API terms do not allow redistributing its answers;
-- every node fetches its own by name. album_descriptions is local for a
-- different reason (albums never sync by UUID). Track listening statistics
-- left Last.fm on 2026-09-20 (migration 020): they come from the
-- ListenBrainz statistics dump (CC0), so the lb_* layer below IS
-- redistributable — as signed per-artist slices, never in the sync.


-- The recording bindings are a sealed category (carry v4). Albums and
-- tracklist rows were sealed too until 2026-12-08 (CARRY-BY-ID-1, delta 093):
-- no node verified those seals, and the carry's album condition, their one
-- reader, is gone. `imported` stays on them: another node's row (the seed's,
-- a share's), which a derivation of this node's never rewrites.

-- album_tracks has a composite PK; a surrogate identity column names one row
-- (canon.occurrence's settle re-points slots by it).
ALTER TABLE album_tracks ADD COLUMN IF NOT EXISTS id BIGINT
    GENERATED ALWAYS AS IDENTITY;
CREATE UNIQUE INDEX IF NOT EXISTS uq_album_tracks_id ON album_tracks (id);

ALTER TABLE albums
    ADD COLUMN IF NOT EXISTS imported      BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE album_tracks
    ADD COLUMN IF NOT EXISTS imported      BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE track_mbids
    ADD COLUMN IF NOT EXISTS author_pubkey CHAR(64),
    ADD COLUMN IF NOT EXISTS signature     CHAR(128),
    ADD COLUMN IF NOT EXISTS batch_root    CHAR(64) REFERENCES signing_batches(batch_root),
    ADD COLUMN IF NOT EXISTS merkle_proof  JSONB,
    ADD COLUMN IF NOT EXISTS imported      BOOLEAN NOT NULL DEFAULT FALSE;

-- MB slice replication (phase-E replacement): verified per-name blobs kept
-- verbatim with the ORIGINAL dump node's signature. One table, three roles:
-- a dump node's hot cache (a prolific artist is computed and signed once
-- per dump version), a replica's re-serve inventory, and the wire payload
-- itself (the gzip bytes travel as-is, so byte-exactness is structural).
CREATE TABLE IF NOT EXISTS mb_slice_blobs (
    name_key      TEXT PRIMARY KEY,
    dump_version  TEXT NOT NULL,
    author_pubkey CHAR(64) NOT NULL,
    sig           CHAR(128) NOT NULL,
    blob_gz       BYTEA NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    -- On a dump node, the key of what its own build covers (the matched
    -- artist ids, mb_slice_queries.match_key): one subtree is built per
    -- match set and a few spellings kept. NULL for a blob a replica keeps.
    match_key     TEXT,
    -- The node that passed it here (its channel's key; the author's for its
    -- own answer, NULL for this node's own build), when this node last
    -- checked it against MusicBrainz before passing it on, whether a check
    -- found a suspected fabrication in it, and whether one of its rows clashes
    -- with a row held under another MBID (desktop/p2p/slice_checks.py).
    relay         CHAR(64),
    checked_at    TIMESTAMPTZ,
    suspect       BOOLEAN NOT NULL DEFAULT FALSE,
    contested     BOOLEAN NOT NULL DEFAULT FALSE,
    -- The blob's hash, and the MBIDs of its artist, group, release and
    -- recording rows: which kept blob carries a row a clash proved false.
    payload_sha256 CHAR(64),
    mbids         UUID[] NOT NULL DEFAULT '{}',
    -- Fetched for this node's imported history or its owner's own lookup
    -- (mb_slice_queries.LOCAL_ONLY_SQL, read at the fetch): passed on to no
    -- other node, so none learns by asking that this node fetched it.
    local_only    BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS idx_mb_slice_blobs_match
    ON mb_slice_blobs (match_key, dump_version) WHERE match_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_mb_slice_blobs_mbids ON mb_slice_blobs USING gin (mbids);

-- ListenBrainz listening statistics (CC0, the listenbrainz.org statistics
-- dump — backend/lb_dump_load.py). Per recording: SUM/COUNT over every LB
-- user's all-time TOP-1000 list, so both counts are LOWER BOUNDS of the true
-- totals (a listen outside a user's top 1000 is not in the dump). A dump node
-- holds the whole table (TRUNCATE + reload per dump version); every other
-- node holds per-artist slices (desktop/p2p/lb_slice_queries.py) and
-- lb_slice_fetches is its closed-world ledger per artist MBID, versioned.
-- dump_version rides on every row because a slice node mixes versions:
-- imports move a row forward only, never back.
CREATE TABLE IF NOT EXISTS lb_recording (
    recording_mbid UUID    PRIMARY KEY,
    listen_count   BIGINT  NOT NULL,
    user_count     INTEGER NOT NULL,
    artist_mbids   UUID[]  NOT NULL DEFAULT '{}',
    dump_version   TEXT    NOT NULL            -- YYYYMMDD-HHMMSS: lexical order = chronological
);
CREATE INDEX IF NOT EXISTS idx_lb_recording_artists ON lb_recording USING gin (artist_mbids);

CREATE TABLE IF NOT EXISTS lb_artist (
    artist_mbid  UUID    PRIMARY KEY,
    listen_count BIGINT  NOT NULL,
    user_count   INTEGER NOT NULL,
    dump_version TEXT    NOT NULL
);

-- One row per artist MBID ever asked of the network: the version INSIDE the
-- signed blob, the author (verified before import) and the peer that relayed
-- it. recordings = 0 is a signed zero-match — "unknown to ListenBrainz at
-- that version" — and is re-asked like any row once a reachable source
-- advertises a newer dump.
CREATE TABLE IF NOT EXISTS lb_slice_fetches (
    artist_mbid    UUID PRIMARY KEY,
    dump_version   TEXT NOT NULL,
    recordings     INTEGER NOT NULL DEFAULT 0,
    source_node    TEXT,
    source_pubkey  TEXT,
    receipt        TEXT,
    payload_sha256 TEXT,
    source_addr    UUID,
    fetched_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    relay          CHAR(64)
);

-- Verified per-artist blobs kept verbatim with the ORIGINAL dump node's
-- signature (the mb_slice_blobs pattern): a dump node's cache, a replica's
-- re-serve inventory and the wire payload itself.
CREATE TABLE IF NOT EXISTS lb_slice_blobs (
    artist_mbid   UUID PRIMARY KEY,
    dump_version  TEXT NOT NULL,
    author_pubkey CHAR(64) NOT NULL,
    sig           CHAR(128) NOT NULL,
    blob_gz       BYTEA NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    relay         CHAR(64),                 -- as mb_slice_blobs
    checked_at    TIMESTAMPTZ,
    suspect       BOOLEAN NOT NULL DEFAULT FALSE,
    local_only    BOOLEAN NOT NULL DEFAULT FALSE   -- as mb_slice_blobs (lb_slice_queries.LOCAL_ONLY_SQL)
);

-- The on-demand lane: an artist page opened on a slice node. The row is the
-- durable request (served first by the slice cycle); the NOTIFY that
-- accompanies it is only the wake.
CREATE TABLE IF NOT EXISTS lb_slice_requests (
    artist_id    UUID PRIMARY KEY REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The MBID set grew (canon, AI canon, mint, seed import, carry — a dozen
-- insert sites): one wake for the slice cycle from the table itself.
CREATE OR REPLACE FUNCTION notify_lb_pending() RETURNS trigger AS $$
BEGIN
    PERFORM pg_notify('sautium_lb_pending', '');
    RETURN NULL;
END $$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS trg_artist_mbids_lb_pending ON artist_mbids;
CREATE TRIGGER trg_artist_mbids_lb_pending AFTER INSERT ON artist_mbids
    FOR EACH STATEMENT EXECUTE FUNCTION notify_lb_pending();

-- MusicBrainz's own answers (backend/mb_answers.py), on a node that has
-- catalogue slices and no MusicBrainz database. Any node's signed slice may
-- nominate what the canon merges, renames or mints; MusicBrainz decides: the
-- entities involved are asked of its web service by MBID — never by name —
-- and the decision is re-made on these rows (backend/canon/confirm.py). Kept
-- normalized by MBID and reused for 30 days. `unknown` is a definitive 404
-- only (a timeout or a 5xx is no answer); `forwarded` names the entity a
-- merged MBID now leads to, whose rows are stored under its own MBID.
-- mbws_queue is what is still to ask, mbws_waiters the subjects that wait on
-- each answer: one consumer thread asks at MusicBrainz's pace and wakes them.
-- One item has no MBID: the genre vocabulary (`genre_list`, under the nil
-- uuid), which every node with MusicBrainz rows asks — a dump node too.
DO $$ BEGIN
    CREATE TYPE mbws_kind AS ENUM ('artist', 'release_group', 'release', 'recording',
                                   'artist_release_groups', 'genre_list', 'recording_vocals');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE mbws_status AS ENUM ('found', 'forwarded', 'unknown');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE mbws_credit_owner AS ENUM ('release_group', 'release', 'track', 'recording');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE mbws_subject AS ENUM ('owned_artist', 'discography', 'phantom', 'credit_head',
                                      'scrobble_name', 'slice_check', 'ai_canon', 'album_credit',
                                      'album_residue', 'ai_album');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS mbws_answers (
    kind        mbws_kind   NOT NULL,
    mbid        UUID        NOT NULL,
    status      mbws_status NOT NULL,
    target      UUID,
    answered_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, mbid)
);

CREATE TABLE IF NOT EXISTS mbws_artists (
    mbid           UUID PRIMARY KEY,
    name           TEXT NOT NULL,
    sort_name      TEXT,
    disambiguation TEXT,
    type           TEXT,
    area           TEXT
);
CREATE TABLE IF NOT EXISTS mbws_artist_aliases (
    artist    UUID     NOT NULL REFERENCES mbws_artists(mbid) ON DELETE CASCADE,
    ord       SMALLINT NOT NULL,
    name      TEXT     NOT NULL,
    sort_name TEXT,
    locale    TEXT,
    PRIMARY KEY (artist, ord)
);
CREATE TABLE IF NOT EXISTS mbws_artist_genres (
    artist UUID    NOT NULL REFERENCES mbws_artists(mbid) ON DELETE CASCADE,
    genre  TEXT    NOT NULL,
    count  INTEGER NOT NULL,
    PRIMARY KEY (artist, genre)
);
CREATE TABLE IF NOT EXISTS mbws_artist_members (
    artist      UUID NOT NULL REFERENCES mbws_artists(mbid) ON DELETE CASCADE,
    group_mbid  UUID NOT NULL,
    member_mbid UUID NOT NULL,
    PRIMARY KEY (artist, group_mbid, member_mbid)
);
CREATE TABLE IF NOT EXISTS mbws_artist_urls (
    artist UUID NOT NULL REFERENCES mbws_artists(mbid) ON DELETE CASCADE,
    url    TEXT NOT NULL,
    PRIMARY KEY (artist, url)
);

CREATE TABLE IF NOT EXISTS mbws_release_groups (
    mbid               UUID PRIMARY KEY,
    title              TEXT NOT NULL,
    primary_type       TEXT,
    first_release_date TEXT,
    comment            TEXT            -- its disambiguation, '' for none; NULL = an answer of before it was kept
);
CREATE TABLE IF NOT EXISTS mbws_release_group_types (
    release_group  UUID NOT NULL REFERENCES mbws_release_groups(mbid) ON DELETE CASCADE,
    secondary_type TEXT NOT NULL,
    PRIMARY KEY (release_group, secondary_type)
);
-- browsed_at: the start of the browse that listed the group; the browse's
-- last page removes what an earlier one listed and it did not.
CREATE TABLE IF NOT EXISTS mbws_artist_release_groups (
    artist        UUID        NOT NULL,
    release_group UUID        NOT NULL,
    browsed_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (artist, release_group)
);

CREATE TABLE IF NOT EXISTS mbws_releases (
    mbid          UUID PRIMARY KEY,
    title         TEXT NOT NULL,
    status        TEXT,
    barcode       TEXT,
    release_group UUID,
    date          TEXT
);
CREATE INDEX IF NOT EXISTS idx_mbws_releases_group ON mbws_releases (release_group);
CREATE TABLE IF NOT EXISTS mbws_release_urls (
    release UUID NOT NULL REFERENCES mbws_releases(mbid) ON DELETE CASCADE,
    url     TEXT NOT NULL,
    PRIMARY KEY (release, url)
);
CREATE TABLE IF NOT EXISTS mbws_tracks (
    release      UUID     NOT NULL REFERENCES mbws_releases(mbid) ON DELETE CASCADE,
    disc         SMALLINT NOT NULL,
    position     SMALLINT NOT NULL,
    mbid         UUID,
    title        TEXT     NOT NULL,
    length_ms    INTEGER,
    recording    UUID,
    media_format TEXT,
    -- a data track of an enhanced CD (MusicBrainz's "data-tracks"): no
    -- position of the audio a copy holds (canon.positional)
    is_data      BOOLEAN  NOT NULL DEFAULT false,
    PRIMARY KEY (release, disc, position)
);
CREATE INDEX IF NOT EXISTS idx_mbws_tracks_recording ON mbws_tracks (recording);

CREATE TABLE IF NOT EXISTS mbws_recordings (
    mbid      UUID PRIMARY KEY,
    title     TEXT NOT NULL,
    length_ms INTEGER
);

CREATE TABLE IF NOT EXISTS mbws_credits (
    owner_kind  mbws_credit_owner NOT NULL,
    owner       UUID     NOT NULL,
    position    SMALLINT NOT NULL,
    artist      UUID     NOT NULL,
    artist_name TEXT     NOT NULL,
    credited_as TEXT     NOT NULL,
    join_phrase TEXT     NOT NULL DEFAULT '',
    PRIMARY KEY (owner_kind, owner, position)
);
CREATE INDEX IF NOT EXISTS idx_mbws_credits_artist ON mbws_credits (artist);

-- A recording's vocal credits as MusicBrainz's web service states them (kind
-- 'recording_vocals', its artist-rels): the singer and the names of the
-- relation's attributes ("lead vocals", "soprano vocals"…, none for plain
-- "vocals"). A slice check sets a group's vocal credits against them
-- (slice_checks, VOICE-BUILD). Kept under the MBID MusicBrainz answered with.
CREATE TABLE IF NOT EXISTS mbws_recording_vocals (
    recording  UUID   NOT NULL,
    singer     UUID   NOT NULL,
    attributes TEXT[] NOT NULL,
    PRIMARY KEY (recording, singer, attributes)
);

-- attempts, not_before: an item whose own request failed is asked again
-- only after not_before, while the rest of the queue goes on. browse_*: how
-- far a browse of an artist's groups got (the artist it is for, when it
-- began, the next page's offset), so a page is a step and a failure resumes.
CREATE TABLE IF NOT EXISTS mbws_queue (
    kind           mbws_kind   NOT NULL,
    mbid           UUID        NOT NULL,
    priority       SMALLINT    NOT NULL,
    author         TEXT,
    queued_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    attempts       SMALLINT    NOT NULL DEFAULT 0,
    not_before     TIMESTAMPTZ,
    browse_target  UUID,
    browse_started TIMESTAMPTZ,
    browse_offset  INTEGER     NOT NULL DEFAULT 0,
    PRIMARY KEY (kind, mbid)
);
-- the order the consumer takes them in (mb_answers._NEXT_SQL)
CREATE INDEX IF NOT EXISTS idx_mbws_queue_turns
    ON mbws_queue (priority, (coalesce(author, '')), queued_at, kind, mbid);
CREATE TABLE IF NOT EXISTS mbws_waiters (
    kind        mbws_kind    NOT NULL,
    mbid        UUID         NOT NULL,
    subject     mbws_subject NOT NULL,
    subject_key TEXT         NOT NULL,
    PRIMARY KEY (kind, mbid, subject, subject_key),
    FOREIGN KEY (kind, mbid) REFERENCES mbws_queue (kind, mbid) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_mbws_waiters_subject ON mbws_waiters (subject, subject_key);

-- A binding MusicBrainz's answers refuted — the MBID does not name what the
-- local artist is — is withdrawn and remembered here, so that a slice still
-- carrying the old claim cannot bind the pair again (every tier writes
-- artist_mbids; the trigger is the one place that refuses it).
CREATE TABLE IF NOT EXISTS mb_refuted_bindings (
    artist_id  UUID NOT NULL REFERENCES artists(id) ON DELETE CASCADE ON UPDATE CASCADE,
    mbid       UUID NOT NULL,
    refuted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (artist_id, mbid)
);

CREATE OR REPLACE FUNCTION artist_mbids_refuted() RETURNS trigger AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM mb_refuted_bindings r
                WHERE r.artist_id = NEW.artist_id AND r.mbid = NEW.mbid) THEN
        RETURN NULL;
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DO $$ BEGIN CREATE TRIGGER artist_mbids_refuted_trg
    BEFORE INSERT OR UPDATE OF mbid, artist_id ON artist_mbids
    FOR EACH ROW EXECUTE FUNCTION artist_mbids_refuted();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Catalogue slices from any author: what each kept slice carried and who
-- passed it on (slice_index — appended at every import, never overwritten:
-- a fact is attributed only through it), what MusicBrainz's answers proved
-- about a slice (slice_evidence: P1 a dump version from the future, P2 rows
-- outside its own subtree, S1–S2 suspected fabrications — one row per event),
-- how many facts each author and relay had checked a day (slice_tally: the
-- rates' denominators), and the penalties of the slice lanes alone
-- (slice_penalties: a convicted author, a quarantined relay — kept apart from
-- p2p_node_bans, which every lane's admission reads). A blob passes on only
-- once its check ran (mb_slice_blobs.checked_at, suspect, contested).
DO $$ BEGIN
    CREATE TYPE slice_family AS ENUM ('mb', 'lb');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE slice_evidence_kind AS ENUM ('P1', 'P2', 'S1', 'S2');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE slice_entity AS ENUM ('dump_version', 'subtree', 'artist', 'release_group',
                                      'release', 'recording');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
DO $$ BEGIN
    CREATE TYPE slice_party AS ENUM ('author', 'relay');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

CREATE TABLE IF NOT EXISTS slice_index (
    id              BIGSERIAL PRIMARY KEY,
    family          slice_family NOT NULL,
    key             TEXT         NOT NULL,
    author          CHAR(64)     NOT NULL,
    relay           CHAR(64)     NOT NULL,
    relay_addr      UUID,
    payload_sha256  CHAR(64)     NOT NULL,
    dump_version    TEXT         NOT NULL,
    subject_artists UUID[]       NOT NULL DEFAULT '{}',
    subject_groups  UUID[]       NOT NULL DEFAULT '{}',
    imported_at     TIMESTAMPTZ  NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_slice_index_key ON slice_index (family, key);
CREATE INDEX IF NOT EXISTS idx_slice_index_author ON slice_index (author);
CREATE INDEX IF NOT EXISTS idx_slice_index_relay ON slice_index (relay);
CREATE INDEX IF NOT EXISTS idx_slice_index_payload ON slice_index (payload_sha256);
CREATE INDEX IF NOT EXISTS idx_slice_index_artists ON slice_index USING gin (subject_artists);
CREATE INDEX IF NOT EXISTS idx_slice_index_groups ON slice_index USING gin (subject_groups);

CREATE TABLE IF NOT EXISTS slice_evidence (
    id             BIGSERIAL PRIMARY KEY,
    family         slice_family        NOT NULL,
    key            TEXT                NOT NULL,
    author         CHAR(64)            NOT NULL,
    relay          CHAR(64)            NOT NULL,
    kind           slice_evidence_kind NOT NULL,
    entity         slice_entity        NOT NULL,
    mbid           UUID,
    dump_version   TEXT                NOT NULL,
    payload_sha256 CHAR(64)            NOT NULL,
    seen_at        TIMESTAMPTZ         NOT NULL DEFAULT now(),
    -- Found through one of the blob's subject artists when it has no more
    -- than the check draws (slice_checks.SUBJECTS_PER_CHECK): any node's
    -- check of the blob saw it, the node that passed the blob on included.
    covered        BOOLEAN             NOT NULL DEFAULT FALSE
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_slice_evidence_event
    ON slice_evidence (payload_sha256, kind, entity, mbid) NULLS NOT DISTINCT;
CREATE INDEX IF NOT EXISTS idx_slice_evidence_author ON slice_evidence (author, seen_at);
CREATE INDEX IF NOT EXISTS idx_slice_evidence_relay ON slice_evidence (relay, seen_at);

CREATE TABLE IF NOT EXISTS slice_tally (
    day    DATE         NOT NULL,
    party  slice_party  NOT NULL,
    pubkey CHAR(64)     NOT NULL,
    family slice_family NOT NULL,
    facts  INTEGER      NOT NULL DEFAULT 0,
    events INTEGER      NOT NULL DEFAULT 0,
    PRIMARY KEY (day, party, pubkey, family)
);

CREATE TABLE IF NOT EXISTS slice_penalties (
    pubkey      CHAR(64)    PRIMARY KEY,
    party       slice_party NOT NULL,
    email_token TEXT,
    evidence    BIGINT      REFERENCES slice_evidence(id) ON DELETE SET NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_slice_penalties_token ON slice_penalties (email_token)
    WHERE email_token IS NOT NULL;
-- What a pending check of a kept blob drew at random (slice_checks.py), so
-- that its verdict reads exactly the facts it asked MusicBrainz about.
CREATE TABLE IF NOT EXISTS slice_check_plans (
    family     slice_family NOT NULL,
    key        TEXT         NOT NULL,
    subjects   UUID[]       NOT NULL DEFAULT '{}',
    releases   UUID[]       NOT NULL DEFAULT '{}',
    recordings UUID[]       NOT NULL DEFAULT '{}',
    planned_at TIMESTAMPTZ  NOT NULL DEFAULT now(),
    PRIMARY KEY (family, key)
);
-- A kept blob one of whose artist, group, release or recording rows
-- contradicts the row held here under its id (another MBID), or whose artist
-- or group row carries an MBID held here under another id: none of its rows
-- land until MusicBrainz's answers settle it. Keyed by the
-- blob's payload: a later blob of the name is judged on its own rows.
-- Settles nothing else: MusicBrainz never reuses a row id, so in the other
-- tables the held row stays and the rest of a blob lands.
DO $$ BEGIN
    CREATE TYPE mb_slice_table AS ENUM ('mb_artist', 'mb_release_group', 'mb_release', 'mb_recording');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;
CREATE TABLE IF NOT EXISTS slice_clashes (
    family         slice_family   NOT NULL,
    key            TEXT           NOT NULL,
    payload_sha256 CHAR(64)       NOT NULL,
    entity         mb_slice_table NOT NULL,
    incoming       UUID           NOT NULL,
    held           UUID           NOT NULL,
    -- One MBID under two ids (incoming = held): the two rows' names, which
    -- MusicBrainz's answer for the MBID tells apart.
    incoming_name  TEXT,
    held_name      TEXT,
    noted_at       TIMESTAMPTZ    NOT NULL DEFAULT now(),
    PRIMARY KEY (family, key, payload_sha256, entity, incoming, held)
);
-- A winning author's clash wins a day: past a few, its blob loses instead
-- (desktop/p2p/slice_checks.CLASH_WINS_A_DAY).
CREATE TABLE IF NOT EXISTS slice_clash_wins (
    day    DATE     NOT NULL,
    author CHAR(64) NOT NULL,
    wins   INTEGER  NOT NULL,
    PRIMARY KEY (day, author)
);
CREATE TABLE IF NOT EXISTS slice_burned_mailboxes (
    email_token TEXT        PRIMARY KEY,
    burned_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);


-- Carry v4: the offer round speaks recording MBIDs — the carrier matches
-- them against its phantom tracklist layer (3.5M rows) per offer.
CREATE INDEX IF NOT EXISTS idx_album_tracks_recording
    ON album_tracks (recording_mbid) WHERE recording_mbid IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_track_mbids_unsigned
    ON track_mbids (track_id) WHERE signature IS NULL;

-- Payload columns per kind — an UPDATE that changes any without presenting
-- a new signature sheds the seal (same invariant as every sealed table).
CREATE OR REPLACE FUNCTION seal_guard_track_mbids() RETURNS trigger AS $$
BEGIN
    IF (NEW.track_id IS DISTINCT FROM OLD.track_id
        OR NEW.confidence IS DISTINCT FROM OLD.confidence
        OR NEW.matcher_version IS DISTINCT FROM OLD.matcher_version)
       AND NEW.signature IS NOT DISTINCT FROM OLD.signature THEN
        NEW.author_pubkey := NULL; NEW.signature := NULL;
        NEW.batch_root := NULL;    NEW.merkle_proof := NULL;
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_track_mbids_seal_guard ON track_mbids;
CREATE TRIGGER trg_track_mbids_seal_guard
BEFORE UPDATE ON track_mbids
FOR EACH ROW EXECUTE FUNCTION seal_guard_track_mbids();

-- Autovacuum per table (DB-MAINT-1, 2026-12-11): the product tables whose
-- rows churn are vacuumed and analyzed at a share of their rows that their
-- churn reaches between two crash recoveries, which start autovacuum's count
-- again; the values' reasons are in 106_db_maint.sql.
ALTER TABLE track_artists SET (autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_insert_scale_factor = 0.01, autovacuum_analyze_scale_factor = 0.005);
ALTER TABLE tracks SET (autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_insert_scale_factor = 0.01, autovacuum_analyze_scale_factor = 0.005);
ALTER TABLE album_tracks SET (autovacuum_vacuum_scale_factor = 0.01,
    autovacuum_vacuum_insert_scale_factor = 0.01, autovacuum_analyze_scale_factor = 0.005);
ALTER TABLE albums SET (autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_insert_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02);
ALTER TABLE album_genres SET (autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_insert_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02);
ALTER TABLE media_files SET (autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_insert_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02);
ALTER TABLE embeddings SET (autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_insert_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02);
ALTER TABLE listening_history SET (autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_insert_scale_factor = 0.05, autovacuum_analyze_scale_factor = 0.02);
ALTER TABLE embedding_segments SET (autovacuum_vacuum_scale_factor = 0.1,
    autovacuum_vacuum_insert_scale_factor = 0.1, autovacuum_analyze_scale_factor = 0.05);
