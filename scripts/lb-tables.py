#!/usr/bin/env python3
"""Make the ready ListenBrainz tables every node loads (backend/lb_dump_load.py;
LB-READY-1, B-723).

    python3 scripts/lb-tables.py look
    python3 scripts/lb-tables.py make --archive <file> --dsn <an empty database> --out <folder>

What the dump is: ``listenbrainz-statistics-dump-<version>.tar.zst`` (20 to
25 GB) under ``fullexport/listenbrainz-dump-<id>-<version>-full/``, twice a
month. Inside, ``lbdump/statistics/{stat}_{range}.jsonl`` — one JSON document
per LB USER and stat, its ``data`` array being that user's TOP 1000 recordings
or artists. Per-recording totals are NOT in any public dump (ListenBrainz keeps
its ``popularity`` tables to itself), so they are derived here: SUM of the
users' listen counts and COUNT of users, over ``recordings_all_time.jsonl`` and
``artists_all_time.jsonl`` only. Both are LOWER BOUNDS of the true totals: a
listen outside a user's top 1000 never reaches the dump. CC0, and so are the
tables; no user, name or time is in them.

`make` checks the archive against MetaBrainz's own sum beside it
(<file>.sha256), COPYs the items of the two members into staging tables of the
database at --dsn, a throwaway one, and writes the two aggregates as COPY text:
the pack, and the pin beside it, lb_tables.json, that a node of the release
that ships it checks it by. The same archive gives the same two texts, byte
for byte, whatever the machine: their sums are in the pin for whoever makes
them again. The rows go in the order of the artists, who repeat, so a third
less is fetched than in the order of the recordings.

ListenBrainz makes a dump twice a month and the numbers in it when it can: from
2026-10-25 on every dump had the same ones. `look` says whether there are new
ones, by three small requests. A pack a tenth smaller than the last one is
refused: it is MetaBrainz's fault to look into, not a node's news.

Needs psycopg2 and zstandard. Nothing is published (docs/RELEASING.md
§ The listening statistics).
"""

import argparse
import hashlib
import io
import json
import re
import sys
import tarfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PIN = ROOT / "desktop" / "lb_tables.json"
RELEASE = "https://github.com/the7oker/sautium/releases/download/lb-tables-{version}/{name}"
STATUS = "https://api.listenbrainz.org/1/status/service-status"
_ARCHIVE = re.compile(r"listenbrainz-statistics-dump-(\d{8}-\d{6})\.tar\.zst")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

# What is left of the last package's rows and listens, at least
LEAST = 0.9
# Level 12 takes 0.1 % off, for half as long again
LEVEL = 3

NOTICE = """Listening counts per recording and per artist, summed by the Sautium project
(https://sautium.net) from the ListenBrainz statistics dump {version} of the
MetaBrainz Foundation, which is CC0 1.0:
https://data.metabrainz.org/pub/musicbrainz/listenbrainz/fullexport/

Lower bounds: each user's top 1000 only. Changed from the original. Sautium is
not connected with MetaBrainz or endorsed by it. These tables are CC0 1.0 too:
https://creativecommons.org/publicdomain/zero/1.0/

recordings.tsv.zst  recording MBID, listens, listeners, {{artist MBIDs}}
artists.tsv.zst     artist MBID, listens, listeners
"""


# ── the JSONL → COPY reader ──────────────────────────────────────────────────

def _counted(mbid, listens) -> Optional[int]:
    if not isinstance(mbid, str) or not _UUID_RE.match(mbid):
        return None
    try:
        n = int(listens or 0)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def _mbids(ids) -> str:
    return "{" + ",".join(i.lower() for i in ids if isinstance(i, str) and _UUID_RE.match(i)) + "}"


def recording_item(item: dict) -> Optional[tuple]:
    """(MBID, listens, its credit, the credit of its own field `artists` where
    it has no other) of a user's recording item, or None for an unmapped
    listen (no recording MBID — the dump keeps those too)."""
    mbid = item.get("recording_mbid")
    n = _counted(mbid, item.get("listen_count"))
    if n is None:
        return None
    credit = _mbids(item.get("artist_mbids") or ())
    return mbid.lower(), n, credit, (
        "{}" if credit != "{}" else _mbids(a.get("artist_mbid") for a in item.get("artists") or ()))


def artist_item(item: dict) -> Optional[tuple]:
    mbid = item.get("artist_mbid")
    n = _counted(mbid, item.get("listen_count"))
    return None if n is None else (mbid.lower(), n)


class ItemRows:
    """A COPY source over a statistics member: each JSONL line is one user's
    document, and each recording or artist of its ``data`` becomes one staging
    row. A user has some of them twice, under two spellings of a name: one
    listener, the listens summed, the credit the first that is one. A returned
    chunk always ends on a row boundary and may exceed ``size`` (one document
    is up to 1000 rows) — COPY accepts both, only an empty result ends it."""

    def __init__(self, fh, parse):
        self._fh, self._parse = fh, parse
        self.docs = self.seen = self.kept = self.rows = 0
        self.computed = 0               # when ListenBrainz last made one of them

    def read(self, size: int = -1) -> bytes:
        out: list = []
        got = 0
        while size < 0 or got < size:
            line = self._fh.readline()
            if not line:
                break
            self.docs += 1
            doc = json.loads(line)
            self.computed = max(self.computed, int(doc.get("last_updated") or 0))
            his: Dict[str, tuple] = {}
            for item in doc.get("data") or ():
                self.seen += 1
                parsed = self._parse(item)
                if parsed is None:
                    continue
                self.kept += 1
                mbid, n, *credits = parsed
                held = his.get(mbid)
                his[mbid] = (n, *credits) if held is None else (
                    held[0] + n, *(a if a != "{}" else b for a, b in zip(held[1:], credits)))
            self.rows += len(his)
            for mbid, row in his.items():
                out.append("\t".join((mbid, *map(str, row))) + "\n")
                got += len(out[-1])
        return "".join(out).encode()


# ── the tables ───────────────────────────────────────────────────────────────

# The dump's member: its reader, its staging table, the text it becomes and the
# aggregate. A recording's credit is the one most of its listeners' lists have,
# the smallest of those that tie: a list keeps the credit of the day it was
# made of, and one of tens of thousands without any must not take it from all.
# Where no list has one, what the items name in `artists`, chosen the same way
MEMBERS = {
    "artists_all_time.jsonl": (
        artist_item, "lb_stage_artist", "artist_mbid uuid NOT NULL, listen_count bigint NOT NULL", "artists.tsv.zst",
        "SELECT artist_mbid, SUM(listen_count), COUNT(*)::int FROM lb_stage_artist "
        "GROUP BY artist_mbid ORDER BY artist_mbid"),
    "recordings_all_time.jsonl": (
        recording_item, "lb_stage_recording",
        "recording_mbid uuid NOT NULL, listen_count bigint NOT NULL, artist_mbids uuid[] NOT NULL, "
        "named uuid[] NOT NULL",
        "recordings.tsv.zst",
        "SELECT recording_mbid, SUM(listen_count), COUNT(*)::int, COALESCE("
        "mode() WITHIN GROUP (ORDER BY artist_mbids) FILTER (WHERE artist_mbids <> '{}'), "
        "mode() WITHIN GROUP (ORDER BY named) FILTER (WHERE named <> '{}'), '{}') "
        "FROM lb_stage_recording GROUP BY recording_mbid ORDER BY 4, 1"),
}


def sha256_file(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def stage(conn, archive: Path) -> str:
    """Stream the archive once and COPY the two useful members into staging
    tables; what is behind the last of them is never decompressed. Returns the
    day the numbers are of."""
    import zstandard
    left, computed = dict(MEMBERS), 0
    with open(archive, "rb") as raw, zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True) as z:
        with tarfile.open(fileobj=z, mode="r|") as tar:
            for member in tar:
                known = left.pop(Path(member.name).name, None)
                if known is None:
                    continue
                parse, table, columns, _, _ = known
                t0, rows = time.monotonic(), ItemRows(tar.extractfile(member), parse)
                with conn.cursor() as cur:
                    cur.execute(f"DROP TABLE IF EXISTS {table}")
                    cur.execute(f"CREATE UNLOGGED TABLE {table} ({columns})")
                    cur.copy_expert(f"COPY {table} FROM STDIN", rows)
                print(f"{member.name}: {rows.docs} users, {rows.kept} of {rows.seen} items kept, "
                      f"{rows.kept - rows.rows} of them a user's second of one, in {time.monotonic() - t0:.0f} s",
                      flush=True)
                computed = max(computed, rows.computed)
                if not left:
                    break
    if left:
        sys.exit(f"the archive lacks {sorted(left)}")
    return datetime.fromtimestamp(computed, timezone.utc).date().isoformat()


class _Text:
    """Where a COPY writes a text: under zstd into a file, counted and summed."""

    def __init__(self, path: Path):
        import zstandard
        self._file = open(path, "wb")
        self._zstd = zstandard.ZstdCompressor(level=LEVEL).stream_writer(self._file)
        self._sum = hashlib.sha256()
        self.rows = self.listens = 0
        self._cut = b""

    def write(self, chunk: bytes) -> None:
        self._sum.update(chunk)
        self._zstd.write(chunk)
        *whole, self._cut = (self._cut + chunk).split(b"\n")
        self.rows += len(whole)
        self.listens += sum(int(line.split(b"\t", 2)[1]) for line in whole)

    def close(self) -> Dict:
        self._zstd.close()              # and its file
        return {"rows": self.rows, "listens": self.listens, "sha256": self._sum.hexdigest()}


def export(conn, out: Path) -> Dict[str, Dict]:
    """The two texts in `out`, each {rows, listens, sha256 of the text}."""
    said = {}
    for _, _, _, name, query in MEMBERS.values():
        text = _Text(out / name)
        with conn.cursor() as cur:
            # Each process of a parallel plan may take twice work_mem for its
            # own hash of all the recordings, whose items lie scattered over
            # the users: three of them ended a server of 4 GB
            cur.execute("SET max_parallel_workers_per_gather = 0")
            cur.execute("SET work_mem = '512MB'")
            cur.copy_expert(f"COPY ({query}) TO STDOUT", text)
        said[name.split(".")[0]] = text.close()
    return said


def shrunk(last: Dict, now: Dict) -> Optional[str]:
    """What fell by more than a tenth against the last package, if anything."""
    for text in ("recordings", "artists"):
        for what in ("rows", "listens"):
            if now[text][what] < LEAST * last[text][what]:
                return f"{text}: {now[text][what]} {what} against {last[text][what]} in {last['version']}"
    return None


def pack(out: Path, version: str) -> Path:
    """The texts and the notice in one tar, its every byte the version's."""
    path = out / f"listenbrainz-statistics-tables-{version}.tar"
    made = int(datetime.strptime(version, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc).timestamp())
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as tar:
        def add(name: str, size: int, fh) -> None:
            info = tarfile.TarInfo(name)
            info.size, info.mtime = size, made
            tar.addfile(info, fh)
        notice = NOTICE.format(version=version).encode()
        add("NOTICE", len(notice), io.BytesIO(notice))
        for _, _, _, name, _ in MEMBERS.values():
            with open(out / name, "rb") as fh:
                add(name, (out / name).stat().st_size, fh)
            (out / name).unlink()
    return path


def make(archive: Path, dsn: str, out: Path, last: Optional[Dict], smaller_is_right: bool = False) -> Dict:
    """The pack and its pin in `out`; the pin's own words."""
    import psycopg2
    named = _ARCHIVE.fullmatch(archive.name)
    if not named:
        sys.exit(f"{archive.name} is not named as a statistics dump is")
    version = named.group(1)
    expected = Path(f"{archive}.sha256").read_text().split()[0].lower()
    if sha256_file(archive) != expected:
        sys.exit(f"{archive} is not MetaBrainz's: its SHA-256 is not {expected}")
    out.mkdir(parents=True, exist_ok=True)
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    try:
        computed = stage(conn, archive)
        texts = export(conn, out)
    finally:
        conn.close()
    fell = shrunk(last, texts) if last and not smaller_is_right else None
    if fell:
        sys.exit(f"refused, a tenth is gone: {fell}. Find out why; --smaller-is-right once it is")
    path = pack(out, version)
    pin = {"version": version, "computed": computed, "url": RELEASE.format(version=version, name=path.name),
           "size": path.stat().st_size, "sha256": sha256_file(path), "archive_sha256": expected, **texts}
    (out / PIN.name).write_text(json.dumps(pin, indent=2) + "\n", encoding="utf-8")
    return pin


# ── whether there is anything to make ────────────────────────────────────────

def look(last: Optional[Dict]) -> str:
    """What MetaBrainz offers against what the tree has."""
    from urllib.request import Request, urlopen
    from desktop import tls_trust
    from desktop.p2p import published

    def text(url: str) -> str:
        with urlopen(Request(url, headers={"User-Agent": published.USER_AGENT}), timeout=30.0,
                     context=tls_trust.context()) as r:
            return r.read().decode()
    root = published.LB_FULLEXPORT
    for _, folder in published.parse_listing(text(f"{root}/")):
        found = published.parse_directory(text(f"{root}/{folder}/"))
        if found:
            break
    else:
        return "MetaBrainz lists no whole statistics dump"
    version, archive = found
    status = json.loads(text(STATUS))
    ages = [s["age"] for s in status["stats"] if s["name"] in ("artists_all_time", "recordings_all_time")]
    computed = datetime.fromtimestamp(status["time"] - max(ages), timezone.utc)
    return "\n".join([
        f"MetaBrainz's newest dump: {version}  {root}/{folder}/{archive}",
        f"its all-time numbers were last made on {computed.date()}, as ListenBrainz says",
        f"the tree's package: {last['version']}, with the numbers of {last['computed']}" if last else
        "the tree has no package",
        verdict(last, version, computed)])


def verdict(last: Optional[Dict], version: str, computed: datetime) -> str:
    if last and computed.date().isoformat() <= last["computed"]:
        return "Nothing to make: the numbers are the package's."
    if computed.strftime("%Y%m%d-%H%M%S") > version:
        return "Not yet: the numbers are new, and no dump has them so far."
    return "MAKE a package: the dump has numbers the package has not."


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    does = ap.add_subparsers(dest="does", required=True)
    does.add_parser("look", help="are there new numbers?")
    m = does.add_parser("make", help="the package and its pin, from an archive on the disk")
    m.add_argument("--archive", type=Path, required=True, help="MetaBrainz's archive, its .sha256 beside it")
    m.add_argument("--dsn", required=True, help="a throwaway database: some 6 GB go into it")
    m.add_argument("--out", type=Path, required=True)
    m.add_argument("--smaller-is-right", action="store_true", help="for a dump whose loss is explained")
    args = ap.parse_args()
    last = json.loads(PIN.read_text(encoding="utf-8")) if PIN.exists() else None
    if args.does == "look":
        print(look(last))
    else:
        print(json.dumps(make(args.archive, args.dsn, args.out, last, args.smaller_is_right), indent=2))


if __name__ == "__main__":
    main()
