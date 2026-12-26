"""The files of the library that cannot be analysed as they are, and why
(UNREAD-FILES-1, 2026-12-26, B-673). Until then a file that was gone, or that
failed the same way each time, was tried at every run and counted as work
left, so the Library's figures never reached their totals.

A FILE THAT IS GONE from a copy that has others is marked by the walk that did
not find it (`media_files.absent_since`; scanner._set_aside). It keeps the
analysis it has.

A FILE THAT CANNOT BE READ is marked by the pass that could not read it
(`media_files.unread`, audio_analysis.refuse) with one of four reasons. It is
not the one last read (CHANGED): so much is seen at once. It decodes short of
the length it declares (SHORT), its decode fails (NO_DECODE), it decodes and
has no fingerprint (NO_ADDRESS): only when it failed so twice, and nothing
else was at fault in between (audio_analysis.decode_as_read, print_again,
file_at_fault) — never for a disk that stumbled, a missing tool, a folder
that does not answer, a decode stopped or past its deadline, memory or the
database. Such a file stays in the queue. The mark goes when the file changes
(scanner._REREAD_SQL).

A FILE TOO SHORT to analyse (provenance.MIN_MATERIAL_SECONDS) needs no mark.

None of them is an analysis source while its track has another file
(canon.identity.ANALYSIS_SOURCE_ORDER), in a queue, or in a count
(provenance.analysable_file_sql). The Library's page lists them by the reason
(`listed`), but for a copy that is away whole: that is the Away row's.
"""

from typing import Any, Dict, List

from db_pool import db_query

# What reads a file here: the decode (audio_analysis.load_full_track_48k) and
# the fingerprint (provenance.chromaprint_file), with the ffmpeg and the fpcalc
# a release brings. Raise it when a release reads a file an earlier one could
# not: each file an older reader marked is then in the queue and in the counts
# again, and is marked anew if it fails still. Nothing is migrated
READER_REV = 1

# media_files.unread
CHANGED, SHORT, NO_DECODE, NO_ADDRESS = "changed", "short", "no_decode", "no_address"
# Read off the row's other columns
GONE, TOO_SHORT = "gone", "too_short"
# As the Library's page shows them
REASONS = (GONE, CHANGED, SHORT, NO_DECODE, NO_ADDRESS, TOO_SHORT)


def readable_sql(file: str = "mf") -> str:
    """Whether nothing is said against reading the media_files row `file`: no
    mark, or one of an older reader's."""
    return f"({file}.unread IS NULL OR {file}.unread_rev < {READER_REV})"


def _files_sql() -> str:
    """Every file on the page, with its one reason; none of a copy away whole."""
    from provenance import MIN_MATERIAL_SECONDS
    return f"""
        SELECT * FROM (
            SELECT CASE WHEN mf.absent_since IS NOT NULL THEN '{GONE}'
                        WHEN NOT {readable_sql()} THEN mf.unread::text
                        WHEN mf.duration_seconds < {MIN_MATERIAL_SECONDS} THEN '{TOO_SHORT}' END AS reason,
                   false AS empty, regexp_replace(mf.file_path, '/[^/]*$', '') AS folder,
                   regexp_replace(mf.file_path, '^.*/', '')
                   || CASE WHEN mf.cue_start_seconds IS NULL THEN '' ELSE COALESCE(' · ' || mf.raw_track_name, '') END AS name
              FROM media_files mf JOIN album_variants av ON av.id = mf.album_variant_id
             WHERE av.absent_since IS NULL) f
         WHERE reason IS NOT NULL"""


def counts() -> Dict[str, int]:
    """How many files the page holds, by reason."""
    held = {r["reason"]: r["files"] for r in db_query(
        f"SELECT reason, count(*)::int AS files FROM ({_files_sql()}) x GROUP BY reason")}
    return {reason: held[reason] for reason in REASONS if reason in held}


def listed() -> List[Dict[str, Any]]:
    """The page: by reason, by folder, the names inside, as the files a scan
    did not add are listed (left_out.by_folder)."""
    from left_out import by_folder
    return sorted(by_folder(_files_sql()), key=lambda group: REASONS.index(group["reason"]))
