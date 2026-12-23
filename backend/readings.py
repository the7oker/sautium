"""The key and tempo another node of the owner's read from the same files
(KEY-TEMPO-2, the owner's case of 2026-12-23: the files are on his laptop, the
records on his master).

    docker exec sautium-backend python -m readings give <file>
    docker exec sautium-backend python -m readings take <file> --from <node id>

(on a launcher's node the backend's interpreter in the backend folder runs it,
as `python -m withhold`).

`give` writes what this node read by this release's method, from its own files:
each print, its length, the key and the tempo. The re-read of old tracks
(reread.py) makes such readings on the node that has the files. `take` puts
them where this node's own record of that material is of the older method; the
node then signs the record itself, as any it made.

A node signs only what it heard, and here it takes another's word. So no
route and no screen leads here: a person on the node names the one node whose
file he takes, and that node's key must have signed the file. An imported
record, a stream's, one of this release's method or a track with no record is
never touched, and nothing is added. Of a record only the key and the tempo
change: its loudness is this node's measurement, by a method that has not
changed since LOUDNESS_SINCE.
"""

import argparse
import gzip
import sys
import zlib
from pathlib import Path
from typing import Dict, List, Optional

# The command's own run alone, as withhold.py
if __name__ == "__main__":
    from desktop.config_manager import bootstrap_launcher_env
    bootstrap_launcher_env("readings")

import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

import share  # noqa: E402
from config import settings  # noqa: E402
from desktop.node_backup import BackupError  # noqa: E402
from desktop.p2p import material  # noqa: E402
from desktop.sync_client import _well_formed  # noqa: E402
from library_counts import FIGURES_MOVED  # noqa: E402
from notary import SIGNABLE_CHANNEL  # noqa: E402
from record_sig import FEATURES_ANALYSIS_VERSION  # noqa: E402

FORMAT = "sautium-readings"
# The features method whose loudness this release still computes: a record of
# an older one is measured anew whole or not at all
LOUDNESS_SINCE = 2

_OWN = "NOT s.imported AND s.provider_id IS NULL"
_GIVEN = f"""
    SELECT af.track_id::text, s.chromaprint, s.duration_seconds,
           af.bpm, af.key::text, af.mode::text, af.key_confidence
      FROM audio_features af JOIN analysis_sources s ON s.id = af.analysis_source_id
     WHERE {_OWN} AND af.analysis_version = {FEATURES_ANALYSIS_VERSION}
     ORDER BY af.id"""

_OLDER = f"af.analysis_version >= {LOUDNESS_SINCE} AND af.analysis_version < {FEATURES_ANALYSIS_VERSION}"
# The older records of this node's own files, and the readings of the very
# print and length; of two such, the one read under the record's own track
_BY_PRINT = f"""
    SELECT DISTINCT ON (af.id) af.id, s.id, r.id
      FROM audio_features af JOIN analysis_sources s ON s.id = af.analysis_source_id
      JOIN reading r ON r.chromaprint = s.chromaprint AND r.duration_seconds = s.duration_seconds
     WHERE {_OWN} AND {_OLDER}
     ORDER BY af.id, (r.track_id = af.track_id) DESC, r.id"""
_BY_TRACK = f"""
    SELECT af.id, s.id, r.id, s.chromaprint, s.duration_seconds, r.chromaprint, r.duration_seconds
      FROM audio_features af JOIN analysis_sources s ON s.id = af.analysis_source_id
      JOIN reading r ON r.track_id = af.track_id
     WHERE {_OWN} AND {_OLDER}"""
# Asked again at the write: a record made anew meanwhile, or from another
# copy, is not the one that was matched
_WRITE = f"""
    UPDATE audio_features af
       SET bpm = r.bpm, key = r.key, mode = r.mode, key_confidence = r.key_confidence,
           analysis_version = {FEATURES_ANALYSIS_VERSION}
      FROM unnest(%s::int[], %s::int[], %s::int[]) AS m(record, source, reading)
      JOIN reading r ON r.id = m.reading
     WHERE af.id = m.record AND af.analysis_source_id = m.source AND {_OLDER}"""


def give(conn, path: Path, exporter: Dict[str, str], sign) -> int:
    """This node's readings into `path`, signed; how many."""
    count = 0
    with conn, conn.cursor("readings") as cur, gzip.open(path, "wt", encoding="utf-8", newline="\n") as fp:
        file = share.ExportWriter(fp, {"exporter": {**exporter, "created_at": share._now_iso()},
                                       "analysis_version": FEATURES_ANALYSIS_VERSION}, sign, FORMAT)
        cur.execute(_GIVEN)
        while rows := cur.fetchmany(share.ROWS_PER_LINE):
            file.section("readings", [
                {"track_uuid": track, "provenance": {"chromaprint": fp_, "duration_seconds": seconds},
                 "bpm": bpm, "key": key, "mode": mode, "key_confidence": confidence}
                for track, fp_, seconds, bpm, key, mode, confidence in rows])
            count += len(rows)
        file.finish({"readings": count})
    return count


def _load(cur, path: Path, maker: str) -> int:
    """The file's readings into the table `reading` of this transaction, or
    ShareError: the caller writes nothing before the file's end is read, where
    its signature stands."""
    lines = share.read_export(path, FORMAT)
    header = next(lines)
    if header["exporter"]["pubkey"] != maker:
        raise share.ShareError(f"the file was made by the node {header['exporter']['pubkey']}, "
                               "not by the one named")
    if header.get("analysis_version") != FEATURES_ANALYSIS_VERSION:
        raise share.ShareError("the file's readings are of another method than this Sautium's: "
                               "both nodes must run the same version")
    cur.execute("""CREATE TEMP TABLE reading (
                       id INTEGER GENERATED ALWAYS AS IDENTITY, track_id UUID, chromaprint TEXT,
                       duration_seconds INTEGER, bpm DOUBLE PRECISION, key musical_key,
                       mode musical_mode, key_confidence DOUBLE PRECISION) ON COMMIT DROP""")
    count = 0
    for line in lines:
        rows = []
        for item in line.get("rows", ()):
            wrong = _well_formed(item, "features")
            if wrong:
                raise share.ShareError(f"a reading in the file has {wrong}")
            p = item["provenance"]
            rows.append((item["track_uuid"], p["chromaprint"], p["duration_seconds"], item.get("bpm"),
                         item.get("key"), item.get("mode"), item.get("key_confidence")))
        if rows:
            psycopg2.extras.execute_values(
                cur, "INSERT INTO reading (track_id, chromaprint, duration_seconds, bpm, key, mode, "
                     "key_confidence) VALUES %s", rows, page_size=500)
        count += len(rows)
    cur.execute("ANALYZE reading")
    return count


def take(conn, path: Path, maker: str) -> Dict[str, int]:
    """The file's readings into this node's own older records: `readings` in
    the file, records taken `by_print` (the very print and length) and
    `by_track` (the track's, whose print another decoder moved: the material
    rule decides), and own older records `left` as they are. One transaction."""
    out: Dict[str, int] = {}
    with conn, conn.cursor() as cur:
        out["readings"] = _load(cur, path, maker)

        def write(matched: list) -> int:
            cur.execute(_WRITE, tuple(map(list, zip(*matched))) or ([], [], []))
            return cur.rowcount
        cur.execute(_BY_PRINT)
        out["by_print"] = write(cur.fetchall())
        cur.execute(_BY_TRACK)
        out["by_track"] = write([r[:3] for r in cur.fetchall() if material.same_material(*r[3:])])
        cur.execute(f"""SELECT count(*) FROM audio_features af
                          JOIN analysis_sources s ON s.id = af.analysis_source_id
                         WHERE {_OWN} AND {_OLDER}""")
        out["left"] = cur.fetchone()[0]
        if out["by_print"] or out["by_track"]:
            cur.execute(f"NOTIFY {SIGNABLE_CHANNEL}")
            cur.execute(f"NOTIFY {FIGURES_MOVED}")
    return out


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m readings", description=(
        "Carry the key and tempo of the same files from one of your nodes to another."))
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("give", help="write this node's readings to a file")
    one.add_argument("file", type=Path)
    one = commands.add_parser("take", help="put a file's readings on this node's older records")
    one.add_argument("file", type=Path)
    one.add_argument("--from", dest="maker", required=True, metavar="NODE_ID",
                     help="the id of your node that made the file, as `give` said it")
    args = parser.parse_args(argv)
    conn = psycopg2.connect(settings.database_url)
    try:
        if args.command == "give":
            from backup import _share_exporter
            exporter, sign = _share_exporter()
            count = give(conn, args.file, exporter, sign)
            print(f"{count:,} readings written to {args.file}. On your other node:")
            print(f"    python -m readings take <the file> --from {exporter['pubkey']}")
            return 0
        said = take(conn, args.file, args.maker)
        print(f"{said['readings']:,} readings in the file. Key and tempo taken for "
              f"{said['by_print'] + said['by_track']:,} records ({said['by_print']:,} by their print, "
              f"{said['by_track']:,} by their track and a print that moved); "
              f"{said['left']:,} records of this node's files stay as they were.")
        return 0
    except (share.ShareError, BackupError, psycopg2.Error, OSError, EOFError, zlib.error) as e:
        print(f"Nothing was changed: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
