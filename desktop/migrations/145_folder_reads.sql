-- Each folder of the library says for itself what it was read under
-- (scanner.TAGS_READ_REV, folder_pictures.SEEN_REV): one number for the whole
-- library was written only by a walk of every folder at once, so a node no
-- file event reaches, with two folders or one away, walked its library at
-- every start. The number each node has is every folder's.
ALTER TABLE library_folders ADD COLUMN IF NOT EXISTS tags_read_rev SMALLINT;
ALTER TABLE library_folders ADD COLUMN IF NOT EXISTS pictures_seen_rev SMALLINT;

UPDATE library_folders SET tags_read_rev = CAST(s.value #>> '{}' AS smallint)
  FROM user_settings s WHERE s.key = 'scanner.tags_read_rev';
UPDATE library_folders SET pictures_seen_rev = CAST(s.value #>> '{}' AS smallint)
  FROM user_settings s WHERE s.key = 'library.pictures_seen_rev';
DELETE FROM user_settings WHERE key IN ('scanner.tags_read_rev', 'library.pictures_seen_rev');
