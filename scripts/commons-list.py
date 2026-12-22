#!/usr/bin/env python3
"""Build the list of artist pictures on Wikimedia Commons every node reads
(PHOTO-FREE-2, B-560; the format: desktop/commons_list.py).

    python3 scripts/commons-list.py --work <folder>

Two sources, no name of anybody's library: Wikidata's whole list of items
with a MusicBrainz artist id (P434) and an image (P18), and for every such
file its author and licence from Commons. A file stays out whose licence is
not the public domain, CC0, CC BY or CC BY-SA, that Commons calls non-free,
that is no JPEG, PNG or WebP (a drawn logo is an SVG), or whose licence asks
for a credit and names nobody.

Serial, a request a second, `Retry-After` honoured. Every answer is kept in
<folder>/commons.sqlite, so a run cut short goes on where it stopped, and a
later one asks Commons only about files it does not know or last asked about
more than --max-age days ago. It writes commons-<date>.tsv.gz and the pin
beside it; nothing is published (docs/RELEASING.md § The Commons list).

Standard library only: it runs wherever Python 3.11 does.
"""

import argparse
import datetime
import gzip
import hashlib
import html
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from desktop import commons_list, tls_trust  # noqa: E402

USER_AGENT = "Sautium-commons-list/1.0 (https://sautium.net)"
SPARQL = "https://query.wikidata.org/sparql"
API = "https://commons.wikimedia.org/w/api.php"
PACE = 1.0
TITLES = 50                     # the API's bound for one question
CREDIT_MAX = 200                # longer is a text about the picture, not whom to credit
RELEASE = "https://github.com/the7oker/sautium/releases/download/commons-{day}/{name}"

_last = 0.0


def ask(url: str, form: dict, accept: str) -> bytes:
    """One question, at the pace. What is refused or broken is asked again,
    later each time; the tenth failure ends the run (it goes on where it
    stopped when it is started again)."""
    global _last
    body = urllib.parse.urlencode(form).encode()
    for attempt in range(10):
        time.sleep(max(0.0, _last + PACE - time.monotonic()))
        wait = 15 * (attempt + 1)
        try:
            req = urllib.request.Request(url, data=body, headers={
                "User-Agent": USER_AGENT, "Accept": accept, "Accept-Encoding": "gzip"})
            with urllib.request.urlopen(req, timeout=180, context=tls_trust.context()) as r:
                data = r.read()
                return gzip.decompress(data) if r.headers.get("Content-Encoding") == "gzip" else data
        except urllib.error.HTTPError as e:
            why = f"HTTP {e.code}"
            after = e.headers.get("Retry-After") or ""
            wait = max(wait, int(after)) if after.isdigit() else wait
        except (OSError, EOFError) as e:
            why = f"{type(e).__name__}: {e}"
        finally:
            _last = time.monotonic()
        print(f"  {why} — asked again in {wait} s", file=sys.stderr, flush=True)
        time.sleep(wait)
    raise SystemExit("gave up: start it again later, it goes on from here")


# ── Wikidata: MBID → file ────────────────────────────────────────────────────

def sparql(query: str):
    """The answer's rows, or None for one cut short: Wikidata ends those with
    HTTP 200 and no error (seen twice on 2026-12-22), a whole one in a newline."""
    raw = ask(SPARQL, {"query": query}, "text/tab-separated-values").decode()
    return [line.split("\t") for line in raw.split("\n")[1:-1]] if raw.endswith("\n") else None


def wikidata(db: sqlite3.Connection, day: str) -> None:
    """The pairs, a part by the MBID's first digit — each question reads every
    MBID Wikidata holds, half a minute, so they are few — and a part whose
    answer came short by the next digit too. The sum is held to the count
    Wikidata itself gives."""
    def kept() -> set:
        return {r[0] for r in db.execute("SELECT part FROM parts WHERE day = ?", (day,))}

    pairs = "{ ?i wdt:P434 ?m ; wdt:P18 ?p"
    if "all" in kept():
        return
    todo = list("0123456789abcdef")
    while todo:
        part = todo.pop(0)
        if part in kept():
            continue
        rows = None if part + "0" in kept() else sparql(
            f'SELECT ?m ?p WHERE {pairs} . FILTER(STRSTARTS(?m, "{part}")) }}')
        if rows is None:
            print(f"  part {part} came short: by the next digit", flush=True)
            todo = [part + d for d in "0123456789abcdef"] + todo
            continue
        found = []
        for mbid, url in rows:
            mbid = mbid.strip('"').lower()
            file = urllib.parse.unquote(url.strip("<>").rsplit("/", 1)[1]).replace("_", " ")
            found.append((part, mbid, file))
        with db:
            db.execute("DELETE FROM pairs WHERE substr(mbid, 1, ?) = ?", (len(part), part))
            db.executemany("INSERT OR IGNORE INTO pairs VALUES (?, ?, ?)", found)
            db.execute("INSERT OR REPLACE INTO parts VALUES (?, ?)", (part, day))
        print(f"  part {part}: {len(rows)}", flush=True)
    held = db.execute("SELECT count(*) FROM pairs").fetchone()[0]
    said = sparql(f"SELECT (COUNT(*) AS ?n) WHERE {pairs} }}")
    count = int(re.search(r"\d+", said[0][0]).group()) if said else 0
    if abs(held - count) > max(50, count // 1000):      # edits while it was asked, never a lost part
        raise SystemExit(f"{held} pairs where Wikidata counts {count}: a part was lost, start again")
    with db:
        db.execute("INSERT OR REPLACE INTO parts VALUES ('all', ?)", (day,))
    print(f"Wikidata: {held} pairs ({count} by its own count), "
          f"{db.execute('SELECT count(DISTINCT mbid) FROM pairs').fetchone()[0]} artists, "
          f"{db.execute('SELECT count(DISTINCT file) FROM pairs').fetchone()[0]} files", flush=True)


# ── Commons: file → author, licence ──────────────────────────────────────────

FIELDS = "Artist|Attribution|LicenseShortName|LicenseUrl|NonFree|ObjectName"


def commons(db: sqlite3.Connection, max_age: int) -> None:
    since = (datetime.date.today() - datetime.timedelta(days=max_age)).isoformat()
    todo = [r[0] for r in db.execute(
        "SELECT DISTINCT file FROM pairs WHERE file NOT IN (SELECT file FROM files WHERE asked >= ?) "
        "ORDER BY file", (since,))]
    print(f"Commons: {len(todo)} files to ask about, about {len(todo) // TITLES // 60 + 1} min", flush=True)
    for at in range(0, len(todo), TITLES):
        names = todo[at:at + TITLES]
        while True:
            answer = json.loads(ask(API, {
                "action": "query", "format": "json", "formatversion": "2", "maxlag": "5", "redirects": "1",
                "prop": "imageinfo", "iiprop": "extmetadata|mime|size", "iiextmetadatalanguage": "en",
                "iiextmetadatafilter": FIELDS, "titles": "|".join("File:" + n for n in names)},
                "application/json"))
            if answer.get("error", {}).get("code") != "maxlag" and "query" in answer:
                break
            print(f"  {answer.get('error')}", file=sys.stderr, flush=True)
            time.sleep(10)
        q = answer["query"]
        # a title as it was asked → as it is filed now: normalized, then a renamed file's redirect
        now = {m["from"]: m["to"] for k in ("normalized", "redirects") for m in q.get(k, [])}
        pages = {p["title"]: p for p in q.get("pages", [])}
        rows = []
        day = datetime.date.today().isoformat()
        for name in names:
            title = "File:" + name
            while title in now:
                title = now.pop(title)
            info = (pages.get(title, {}).get("imageinfo") or [None])[0]
            meta = {k: v.get("value") for k, v in (info or {}).get("extmetadata", {}).items()} if info else None
            rows.append((name, day, title.removeprefix("File:"), info and info.get("mime"),
                         json.dumps(meta, ensure_ascii=False) if info else None))
        with db:
            db.executemany("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?, ?)", rows)
        if at // TITLES % 100 == 0:
            print(f"  {at + len(names)} of {len(todo)}", flush=True)


# ── what a file asks for ─────────────────────────────────────────────────────

_HIDDEN = re.compile(r"<(\w+)[^>]*display:\s*none[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_NOBODY = re.compile(r"(?:unknown|anonymous|unbekannt|inconnu|desconocido|not (?:provided|given|stated|known)|n/a|"
                     r"see (?:below|source|description)|various)\b", re.IGNORECASE)
_CC = re.compile(r"CC (BY|BY-SA) (\d\.\d)(?: ([a-z]{2}|igo|scotland))?", re.IGNORECASE)
_PUBLIC = re.compile(r"public domain|pd\b.*|no restrictions", re.IGNORECASE)


def plain(value) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", _HIDDEN.sub(" ", str(value or ""))))
    text = re.sub(r"[\s\u200e\u200f\u202a-\u202e\u2066-\u2069]+", " ", text).strip()
    half = len(text) // 2           # a template's two languages of the same words
    if text and text[:half] == text[half + 1:] and text[half] == " ":
        text = text[:half]
    text = re.sub(r" ([,.;:)])", r"\1", text.replace("( ", "("))
    # a wiki signature's links beside the name: not part of it
    return re.sub(r" ?\((?:talk|contribs|discussion|diskussion|discuter)(?: ?[·|•,] ?(?:talk|contribs))*\)", "", text).strip()


def licence(name: str):
    """(name, address of its text) of a licence the app can satisfy, or None."""
    name = plain(name)
    if re.fullmatch(r"CC0(?: 1\.0)?", name, re.IGNORECASE):
        return "CC0", "https://creativecommons.org/publicdomain/zero/1.0/"
    if _PUBLIC.fullmatch(name):
        return "public domain", ""
    m = _CC.fullmatch(name)
    if m is None:
        return None
    kind, version, place = m.group(1).upper(), m.group(2), (m.group(3) or "").lower()
    return (f"CC {kind} {version}" + (f" {place.upper()}" if place else ""),
            f"https://creativecommons.org/licenses/{kind.lower()}/{version}/" + (f"{place}/" if place else ""))


def judged(mime, meta):
    """(licence, credit, title) of a file the app may show, or the reason it may not."""
    if meta is None:
        return "gone from Commons"
    if mime not in ("image/jpeg", "image/png", "image/webp"):
        return f"no photograph's format ({mime})"
    if plain(meta.get("NonFree")):
        return "non-free"
    terms = licence(meta.get("LicenseShortName"))
    if terms is None:
        return "a licence of another kind"
    # The author's own line of attribution is the credit he asks for
    credit = plain(meta.get("Attribution")) or plain(meta.get("Artist"))
    if not credit or _NOBODY.match(credit) or len(credit) > CREDIT_MAX:
        if "/licenses/" in terms[1]:
            return "a credit is asked for, and nobody is named"
        credit = ""
    title = plain(meta.get("ObjectName"))
    return terms, credit, title if len(title) <= CREDIT_MAX else ""


def write(db: sqlite3.Connection, out: Path) -> None:
    files = {name: (now, judged(mime, meta and json.loads(meta)))
             for name, now, mime, meta in db.execute("SELECT file, now, mime, meta FROM files")}
    of: dict = {}
    for mbid, file in db.execute("SELECT mbid, file FROM pairs ORDER BY mbid, file"):
        if commons_list.MBID.fullmatch(mbid):
            of.setdefault(mbid, []).append(file)
    rows, licences, out_for = [], {}, {}
    for mbid, names in of.items():
        # the first by name of those the app may show: the same at every build
        verdict = next((files[n] for n in names if n in files and not isinstance(files[n][1], str)), None)
        if verdict is None or not commons_list.FILE.fullmatch(verdict[0]):
            why = files[names[0]][1] if names[0] in files else "not asked"
            why = why if isinstance(why, str) else "a name of no usual shape"
            out_for[why] = out_for.get(why, 0) + 1
            continue
        file, (terms, credit, title) = verdict
        if title.replace("_", " ").casefold() == file.rsplit(".", 1)[0].casefold():
            title = ""
        number = licences.setdefault(terms, len(licences) + 1)
        rows.append((mbid, file, number, credit, title))
    day = datetime.date.today().isoformat()
    name = f"commons-{day}.tsv.gz"
    path = out / name
    # mtime=0 and no file name inside: the same list is the same bytes
    with open(path, "wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as f:
        f.write(f"{commons_list.MAGIC}\t{commons_list.FORMAT}\t{day}\t{len(licences)}\t{len(rows)}\n".encode())
        for (lname, url), number in licences.items():
            f.write(f"L\t{number}\t{lname}\t{url}\n".encode())
        for r in rows:
            f.write(("P\t" + "\t".join(str(v).replace("\t", " ") for v in r) + "\n").encode())
    _, pictures = commons_list.read(path)       # read back as a node reads it
    assert sum(1 for _ in pictures) == len(rows)
    pin = {"built": day, "url": RELEASE.format(day=day, name=name),
           "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "size": path.stat().st_size,
           "pictures": len(rows)}
    (out / "commons_list.json").write_text(json.dumps(pin, indent=2) + "\n", encoding="utf-8")
    print(f"{len(rows)} artists of {len(of)} have a picture the app may show; left out: "
          + ", ".join(f"{n} {why}" for why, n in sorted(out_for.items(), key=lambda x: -x[1])))
    for (lname, _), number in sorted(licences.items(), key=lambda x: x[1])[:200]:
        print(f"  {sum(r[2] == number for r in rows):7} {lname}")
    print(f"{path} ({pin['size']} bytes, sha256 {pin['sha256']}); its pin: {out / 'commons_list.json'}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--work", type=Path, required=True, help="the folder the answers and the list are kept in")
    ap.add_argument("--max-age", type=int, default=30, metavar="DAYS",
                    help="ask Commons again about files last asked longer ago (default 30)")
    args = ap.parse_args()
    args.work.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(args.work / "commons.sqlite")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS parts (part TEXT PRIMARY KEY, day TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS pairs (part TEXT NOT NULL, mbid TEXT NOT NULL, file TEXT NOT NULL,
                                          PRIMARY KEY (mbid, file));
        CREATE TABLE IF NOT EXISTS files (file TEXT PRIMARY KEY, asked TEXT NOT NULL, now TEXT NOT NULL,
                                          mime TEXT, meta TEXT);""")
    started = time.monotonic()
    wikidata(db, datetime.date.today().isoformat())
    commons(db, args.max_age)
    write(db, args.work)
    print(f"{(time.monotonic() - started) / 60:.0f} min")


if __name__ == "__main__":
    main()
