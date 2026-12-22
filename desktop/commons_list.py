"""The list of artist pictures on Wikimedia Commons (PHOTO-FREE-2, B-560):
its file's format and a picture's address, the one copy the builder
(scripts/commons-list.py) and the node (backend/commons.py) share.

The file is gzipped UTF-8, a record a line, its fields tab-separated:

    #sautium-commons <TAB> format <TAB> date built <TAB> licences <TAB> pictures
    L <TAB> number <TAB> name <TAB> address of its text ('' for the public domain)
    P <TAB> artist MBID <TAB> file name <TAB> licence number <TAB> whom to credit <TAB> title

`whom to credit` is empty only where the licence asks for no credit; `title`
is empty where it is the file's name without its extension. A reader takes
its own format alone.
"""

import gzip
import hashlib
import re
from typing import Dict, Iterator, NamedTuple, Tuple
from urllib.parse import quote

FORMAT = 1
MAGIC = "#sautium-commons"

# Of the widths Wikimedia keeps its thumbnails at (20 … 330, 500, 960, 1280 …;
# a direct request for another is refused) the one the node fetches: an artist
# page's photo is up to 944 px wide, a phone's 390 at three pixels each.
WIDTH = 960

MBID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# What a picture may be: MediaWiki names a JPEG's, a PNG's and a WebP's
# thumbnail after the file itself
FILE = re.compile(r"[^\t\n\r/|#<>\[\]{}]{1,235}\.(?:jpe?g|png|webp)", re.IGNORECASE)
LICENCE_URL = re.compile(r"https://creativecommons\.org/[a-z]+/[a-z0-9./-]+/")


class Licence(NamedTuple):
    number: int
    name: str
    url: str


class Picture(NamedTuple):
    mbid: str
    file: str
    licence: int
    credit: str
    title: str


def picture_url(file: str) -> str:
    """Where Wikimedia serves the file at WIDTH: the store files it under the
    MD5 of its name, a space an underscore."""
    name = file.replace(" ", "_")
    md5 = hashlib.md5(name.encode()).hexdigest()
    path = quote(name, safe="")
    return f"https://upload.wikimedia.org/wikipedia/commons/thumb/{md5[0]}/{md5[:2]}/{path}/{WIDTH}px-{path}"


def page_url(file: str) -> str:
    """The file's page on Commons: its author, its licence, its history."""
    return "https://commons.wikimedia.org/wiki/File:" + quote(file.replace(" ", "_"), safe="")


def asks_credit(licence_url) -> bool:
    """CC BY and BY-SA: the author named, the change said. CC0's text and the
    public domain ask nothing."""
    return "/licenses/" in (licence_url or "")


def read(path) -> Tuple[Dict[int, Licence], Iterator[Picture]]:
    """The licences and, as they are read, the pictures. A file of another
    format, a line of no known shape or a count that does not agree raises
    ValueError: a list is taken whole or not at all."""
    f = gzip.open(path, "rt", encoding="utf-8", newline="\n")
    head = f.readline().rstrip("\n").split("\t")
    if len(head) != 5 or head[0] != MAGIC or head[1] != str(FORMAT):
        f.close()
        raise ValueError(f"no list of format {FORMAT}: {head[:2]}")
    licences: Dict[int, Licence] = {}
    for _ in range(int(head[3])):
        kind, number, name, url = f.readline().rstrip("\n").split("\t")
        if kind != "L" or not name or (url and not LICENCE_URL.fullmatch(url)):
            raise ValueError(f"no licence: {kind!r} {name!r} {url!r}")
        licences[int(number)] = Licence(int(number), name, url)

    def pictures() -> Iterator[Picture]:
        n = 0
        with f:
            for line in f:
                kind, mbid, file, number, credit, title = line.rstrip("\n").split("\t")
                licence = licences.get(int(number))
                if (kind != "P" or licence is None or not MBID.fullmatch(mbid) or not FILE.fullmatch(file)
                        or (asks_credit(licence.url) and not credit)):
                    raise ValueError(f"no picture: {line[:200]!r}")
                n += 1
                yield Picture(mbid, file, licence.number, credit, title)
        if n != int(head[4]):
            raise ValueError(f"{n} pictures where the list says {head[4]}")
    return licences, pictures()
