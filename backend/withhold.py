"""The records this node does not serve — the maintainer's answer to a
rightholder's letter (TERMS.md clause 8: "The maintainer stops his nodes
serving that record while he looks into it"; TERMS-1, 2026-12-13).

    docker exec sautium-backend python -m withhold find <words>
    docker exec sautium-backend python -m withhold add <track uuid> <kind|all> [--note "…"]
    docker exec sautium-backend python -m withhold remove <track uuid> <kind|all>
    docker exec sautium-backend python -m withhold list

On a launcher's node the same module runs on the backend's interpreter in
the backend folder, as `python -m backup` does (desktop/backup_task.py).

A kind is `lyrics_vector`, `segments`, `audio_features` or `instruments`
(withheld_records). A withheld track is left out of every serve path of
that kind (desktop/p2p/sync_queries.not_withheld): the walk's pull and
inventory, the holdings filter, the carry's offer and push, the seed and the
share file. Nothing is deleted — the records stay, signed and searchable
here — and `remove` serves them again. It stops this node alone: each of
the maintainer's nodes is told on its own, and a copy another node already
holds is that node's.

Two runtimes, one module, as backup.py: under the launcher the backend's
generated environment (`<data_dir>/backend.env`) is loaded before `config`
reads it; in a container compose has set it. Outside a container with no
such file it refuses: `config`'s default database would be another node's
on a host running both (the Docker node's), and it would say it stopped
serving there.
"""

import argparse
import os
import sys
import unicodedata
import uuid
from pathlib import Path
from typing import List, Optional


def _bootstrap_launcher_env() -> None:
    """A hand-run CLI under the launcher: the backend's generated environment
    (its DSN), applied before `config` reads it. Values already in the
    environment win; a container has no such file."""
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return
    from desktop.config_manager import get_data_dir, load_env_file
    path = get_data_dir() / "backend.env"
    if not path.exists():
        raise SystemExit(f"No launcher node here: {path} is missing. On a Docker node run "
                         "`docker exec sautium-backend python -m withhold …`.")
    for key, value in load_env_file(path).items():
        os.environ.setdefault(key, value)


_bootstrap_launcher_env()

import psycopg2  # noqa: E402

from config import settings  # noqa: E402
from desktop.p2p.sync_queries import WITHHELD_KINDS  # noqa: E402

# How each kind is said
KIND_WORDS = {"lyrics_vector": "lyric vectors", "segments": "sound segments",
              "audio_features": "audio features", "instruments": "instruments"}

# The sealed records of a kind this node holds for a track, `%(t)s` its uuid
_SEALED = {
    "lyrics_vector": "SELECT 1 FROM lyrics_embeddings WHERE track_id = %(t)s AND batch_root IS NOT NULL",
    "segments": """SELECT 1 FROM embeddings e JOIN embedding_seals z ON z.embedding_id = e.id
                    WHERE e.track_id = %(t)s AND z.stamped > 0""",
    "audio_features": "SELECT 1 FROM audio_features WHERE track_id = %(t)s AND batch_root IS NOT NULL",
    "instruments": "SELECT 1 FROM track_instruments WHERE track_id = %(t)s AND batch_root IS NOT NULL",
}

_TRACK_NAME = """
    SELECT t.id::text, t.title,
           (SELECT string_agg(a.name, ', ' ORDER BY a.name) FROM track_artists ta
              JOIN artists a ON a.id = ta.artist_id
             WHERE ta.track_id = t.id AND ta.role = 'primary') AS artist
      FROM tracks t"""


def _kinds(given: str) -> List[str]:
    return list(WITHHELD_KINDS) if given == "all" else [given]


def _plain(name: str) -> str:
    """A name as tags or other nodes' catalogue slices wrote it, with no
    character a terminal would act on (an escape sequence, a direction mark)."""
    return "".join("\ufffd" if unicodedata.category(ch)[0] == "C" else ch for ch in name)


def _named(row) -> str:
    return f"{_plain(row[2] or 'unknown artist')} — {_plain(row[1] or 'untitled')} ({row[0]})"


def _track(cur, given: str):
    try:
        track = str(uuid.UUID(given))
    except ValueError:
        return None
    cur.execute(_TRACK_NAME + " WHERE t.id = %s", (track,))
    return cur.fetchone()


def _states(cur, track: str) -> str:
    cur.execute("SELECT kind::text FROM withheld_records WHERE track_id = %s", (track,))
    withheld = {r[0] for r in cur.fetchall()}
    said = []
    for kind in WITHHELD_KINDS:
        cur.execute(_SEALED[kind] + " LIMIT 1", {"t": track})
        state = "withheld" if kind in withheld else "sealed" if cur.fetchone() else "none"
        said.append(f"{KIND_WORDS[kind]}: {state}")
    return " · ".join(said)


def find(cur, words: str) -> int:
    pattern = f"%{words}%"
    cur.execute(_TRACK_NAME + """
         WHERE t.title ILIKE %(p)s
            OR EXISTS (SELECT 1 FROM track_artists ta JOIN artists a ON a.id = ta.artist_id
                        WHERE ta.track_id = t.id AND ta.role = 'primary' AND a.name ILIKE %(p)s)
         ORDER BY 3, 2 LIMIT 50""", {"p": pattern})
    rows = cur.fetchall()
    if not rows:
        print(f"No track here has “{words}” in its title or its artist's name.")
        return 1
    for row in rows:
        print(_named(row))
        print(f"    {_states(cur, row[0])}")
    if len(rows) == 50:
        print("The first 50 — narrow the words to see the rest.")
    return 0


def add(cur, given: str, kind: str, note: Optional[str]) -> int:
    row = _track(cur, given)
    if row is None:
        print(f"No track {given} on this node. `python -m withhold find <words>` names them.",
              file=sys.stderr)
        return 1
    kinds = _kinds(kind)
    cur.execute("""INSERT INTO withheld_records (track_id, kind, note)
                   SELECT %s, k::withheld_kind, %s FROM unnest(%s::text[]) k
                   ON CONFLICT (track_id, kind) DO NOTHING""", (row[0], note, kinds))
    print(f"Withheld from serving: {', '.join(KIND_WORDS[k] for k in kinds)} of {_named(row)}.")
    print("This node no longer serves them to any other node, nor puts them in a carry, the seed or a "
          "share file. Nothing was deleted: they stay here, signed and searchable.")
    print("This stops this node alone — run the same command on each of your nodes. "
          f"`python -m withhold remove {row[0]} {kind}` serves them again.")
    print(f"    {_states(cur, row[0])}")
    return 0


def remove(cur, given: str, kind: str) -> int:
    row = _track(cur, given)
    if row is None:
        print(f"No track {given} on this node.", file=sys.stderr)
        return 1
    kinds = _kinds(kind)
    cur.execute("DELETE FROM withheld_records WHERE track_id = %s AND kind::text = ANY(%s)",
                (row[0], kinds))
    if not cur.rowcount:
        print(f"Nothing of {_named(row)} was withheld for {', '.join(KIND_WORDS[k] for k in kinds)}.")
        return 0
    print(f"Served again: {', '.join(KIND_WORDS[k] for k in kinds)} of {_named(row)}, "
          "wherever this node serves them.")
    print(f"    {_states(cur, row[0])}")
    return 0


def list_withheld(cur) -> int:
    cur.execute(f"""SELECT x.id, x.title, x.artist, w.kind::text, w.note,
                           to_char(w.withheld_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI "UTC"')
                      FROM withheld_records w
                      JOIN ({_TRACK_NAME}) x ON x.id = w.track_id::text
                     ORDER BY w.withheld_at, x.id, w.kind""")
    rows = cur.fetchall()
    if not rows:
        print("This node withholds nothing: it serves every record it holds.")
        return 0
    for row in rows:
        note = f" — {row[4]}" if row[4] else ""
        print(f"{row[5]}  {KIND_WORDS[row[3]]} of {_named(row)}{note}")
    return 0


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="withhold", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)
    f = sub.add_parser("find", help="tracks whose title or artist has these words, with what is sealed or withheld")
    f.add_argument("words")
    kinds = [*WITHHELD_KINDS, "all"]
    a = sub.add_parser("add", help="stop serving a kind of a track's records")
    a.add_argument("track")
    a.add_argument("kind", choices=kinds)
    a.add_argument("--note", help="what it answers: the letter, its date")
    r = sub.add_parser("remove", help="serve a withheld kind again")
    r.add_argument("track")
    r.add_argument("kind", choices=kinds)
    sub.add_parser("list", help="every withheld kind, oldest first")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = parser().parse_args(argv)
    conn = psycopg2.connect(settings.database_url)
    try:
        with conn, conn.cursor() as cur:
            if args.command == "find":
                return find(cur, args.words)
            if args.command == "add":
                return add(cur, args.track, args.kind, args.note)
            if args.command == "remove":
                return remove(cur, args.track, args.kind)
            return list_withheld(cur)
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
