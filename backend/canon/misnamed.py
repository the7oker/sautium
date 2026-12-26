"""misnamed_albums_v1 (CANON-MEND-3, B-640): the one-time step that gives an
album named after another its own title back.

Until 2026-12-25 a release group took an album by its songs' titles whatever
their lengths said: a best-of stood under the name of a concert with the same
songs, another under the singer's first album. The canon refuses such a group
now, but it never takes back what it gave: where it finds no better one, the
album keeps the group and the name.

A copy leaves its album where the songs' titles alone put it there
(canon.confirm.by_titles_alone, the canon's own gate): a release of the group
holds them, and none does once their lengths and the takes both sides name are
asked, a bootleg's too, for MusicBrainz says it is of the group. One the
cascade gives a group is left to it: that group again, or a better one, which
it puts in its place itself. The copy goes to the album its files' tags name,
as canon.letters' copies do; the others of the album stay with the group. What
it is then is the canon's to say: its artists are due again, the recordings of
its files with them. Where a card of that title stands, another record's of
the same name, it stays as it is (canon.album_titles.leaving_in_turn).

Only a group of the cascade's own is asked: none a person, the AI canon,
another node, the positional pass or a pick of the seed's gave. Two are left
as they are, right or not: a tag that says it is an edition of the group
(release_groups.names_edition) and names no take the group has none of, which
the editions step would give the same group again; and a tag with a disc's
number, which would name an album of several discs by one of them.

It reads the MusicBrainz rows of this node alone, so a node fed by slices
weighs what it holds, and it touches no file. The albums of one wrong group
are put right in one transaction, their artists woken before it, so a run cut
short finds the rest at the next start; one put right is no longer asked.
"""

import logging
from typing import List

from sqlalchemy import text

import mb_backend as mb
from album_identity import _DISC_TAIL_RE
from canon import confirm
from canon.album_titles import leave, leaving_in_turn
from canon.content import WAKE_OWNED_SQL, _another_version, group_of_a_copy
from canon.identity import AUTHORED_ELSEWHERE
from database import get_db_context
from db_pool import db_query
from release_groups import names_edition

logger = logging.getLogger(__name__)

# The copies under a group of the cascade's, each with the artist of most of
# its files: whose songs the gate counts
_COPIES_SQL = f"""
    SELECT al.id::text AS album, al.title AS shown, av.id AS v, av.raw_title AS title, av.raw_artist AS credit,
           rg.gid::text AS rg, rg.name AS grp, pt.name AS type,
           (SELECT count(*) FROM owned_files f WHERE f.album_variant_id = av.id) AS songs,
           ARRAY(SELECT st.name FROM mb_release_group_secondary_type_join j
                   JOIN mb_release_group_secondary_type st ON st.id = j.secondary_type
                  WHERE j.release_group = rg.id) AS kinds,
           who.artist, who.name
      FROM albums al JOIN mb_release_group rg ON rg.gid = al.musicbrainz_id
      LEFT JOIN mb_release_group_primary_type pt ON pt.id = rg.type
      JOIN album_variants av ON av.album_id = al.id
      JOIN LATERAL (SELECT ar.id::text AS artist, ar.name FROM owned_files f
                      JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
                      JOIN artists ar ON ar.id = ta.artist_id
                     WHERE f.album_variant_id = av.id GROUP BY ar.id ORDER BY count(*) DESC, ar.id LIMIT 1) who ON TRUE
     WHERE al.mb_match_confidence = 'overlap_verified' AND NOT al.loose
       AND NOT {AUTHORED_ELSEWHERE.format(a='al')}
       AND NOT EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = al.id)
       AND NOT av.positional_bound AND av.raw_title IS NOT NULL AND av.raw_artist IS NOT NULL
     ORDER BY al.id, av.id"""

_WAKE = text(WAKE_OWNED_SQL + """ AND ar.id IN (
    SELECT ta.artist_id FROM album_variants av JOIN owned_files f ON f.album_variant_id = av.id
      JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
     WHERE av.album_id = ANY(CAST(:a AS uuid[])))""")


def _releases(c: dict) -> List[dict]:
    """The releases of the copy's group, as canon.confirm weighs one, the
    likeliest first: the first that bears the copy out ends the question."""
    group = {"title": c["grp"], "primary_type": c["type"], "secondary_types": c["kinds"]}
    return [{"title": r["name"], "group": group,
             "tracks": [{"title": t["title"], "length_ms": t["length_ms"], "recording": t["recording_mbid"],
                         "position": t["position"]}
                        for t in r["tracks"]]}
            for r in sorted(mb.fetch_release_tracklists(c["rg"]), key=lambda r: abs(len(r["tracks"]) - c["songs"]))]


def _misnamed(c: dict) -> bool:
    if _DISC_TAIL_RE.search(c["title"]):
        return False
    if names_edition(c["title"], c["grp"]) and not _another_version([c["title"]], c["rg"]):
        return False
    return (confirm.by_titles_alone(c["album"], c["artist"], c["v"], _releases(c))
            and group_of_a_copy(c["artist"], c["name"], c["album"], c["v"], c["title"]) is None)


def run() -> dict:
    """The step, once per node (db_migrate)."""
    copies = db_query(_COPIES_SQL)
    st = {"copies_asked": len(copies), "albums_renamed": 0, "artists_woken": 0}
    moved = {"files": 0, "tracks_settled": 0, "albums": set()}
    for leaving in leaving_in_turn([c for c in copies if _misnamed(c)]):
        with get_db_context() as db:
            st["artists_woken"] += db.execute(_WAKE, {"a": [album for album, *_ in leaving]}).rowcount
            db.commit()
        leave(leaving, moved)
        st["albums_renamed"] += len(leaving)
        for c in (c for _album, _held, _whole, going in leaving for c in going):
            logger.info("misnamed_albums_v1: %s: %r has its own title again, not %r: its songs are not that record's "
                        "by their lengths or takes", c["credit"], c["title"], c["shown"])
    return {**st, "files": moved["files"], "tracks_settled": moved["tracks_settled"]}
