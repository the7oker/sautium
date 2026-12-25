"""General candidate-finding for canonicalization (Layer 2 — shared).

Name → MusicBrainz candidate MBIDs: exact name/alias probe, fuzzy search
score-gate, and name-variant (surname reorder / prefix strip / diacritic /
mojibake) probes; and the comparison of a whole and of a compound's part, as
spelt, then but for accents and punctuation (registered_whole, part_mbids).
Every specialized canon algorithm (content, phantom) draws its candidates from
here; the spellings of a name (its joining word &↔and↔+, MB's punctuation) are
the one copy the slice server shares, desktop/p2p/mb_slice_queries.name_spellings.
"""
import re
import unicodedata

import mb_backend as mb
from db_pool import db_query
from canon.identity import PLACEHOLDER_NAMES
from name_key import name_key
from streaming.base import norm_key
from desktop.p2p.mb_slice_queries import joiner_spellings, mb_spelling, name_spellings

_CAND_SCORE = 70   # candidate name-score floor — drops generic partial namesakes

# An act named as playing another's songs is not the one its name is near
ANOTHERS_SONGS = re.compile(r"\b(?:tribute|karaoke|cover band)\b", re.I)

# MusicBrainz's special-purpose artists: Various Artists, [anonymous],
# [data], [dialogue], [no artist], [traditional], [unknown] — the server's
# own list (SPECIAL_ARTIST_GIDS in musicbrainz-server's
# lib/MusicBrainz/Server/Constants.pm, read 2026-11-18; the style page
# "Special purpose artist" answered 404 that day). The dump carries no flag
# for them, so the list is the code's. None is anybody's candidate, in any tier:
# they stand for music nobody named, and their hundreds of aliases ("Unknown
# Artist", "Intro", "Chorus", "n/a") are what a ripper writes with no network
# (L1: an untagged disc took a stranger's tape, its group and its title).
SPECIAL_PURPOSE_ARTISTS = (
    "89ad4ac3-39f7-470e-963a-56509c546377",
    "f731ccc4-e22a-43af-a747-64213329e088",
    "33cf029c-63b0-41a0-9855-be2a3665fb3b",
    "314e1c25-dde7-4e4d-b2f4-0a7b9f7c56dc",
    "eec63d3c-3b81-4ad4-b1e4-7c147d4d2b61",
    "9be7f096-97ec-4615-8957-8d40b5dcbc41",
    "125ec42a-7229-4250-afc5-e057484327fe",
)


def names_nobody(name: str) -> bool:
    """A placeholder a ripper or a tagger writes where it knows no artist."""
    return name.strip().lower() in PLACEHOLDER_NAMES


def _exact_mbids(q: str) -> list:
    """All MB artists whose name or alias equals q (lower, indexed — ~1-2 ms)."""
    return [r["gid"] for r in db_query("""
        SELECT a.gid::text AS gid FROM mb_artist a WHERE lower(a.name) = lower(%(q)s)
        UNION
        SELECT a.gid::text FROM mb_artist a
        JOIN mb_artist_alias al ON al.artist = a.id WHERE lower(al.name) = lower(%(q)s)
    """, {"q": q})]


def match_whole_gids(name: str) -> list:
    """Distinct exact whole-entity MBIDs for `name` by mb_artist.NAME (not alias),
    separator-spelling aware (joiner_spellings). A non-empty result means MB
    holds this as a SINGLE registered entity (band/group/orchestra), so it must be
    kept whole rather than split into members.

    NAME-only on purpose: a collaboration 'X & Y' is frequently an ALIAS / credit-
    redirect on member X ('Vangelis and Irene Papas' aliases the Vangelis person),
    and matching that would collapse the collaboration onto one member. Registered
    bands carry the '&'/'and' form as their NAME (Jon and Vangelis, Gerry and the
    Pacemakers), so name-match keeps them whole without the trap. Shared by the
    content `_collab_members` guard and the phantom canon — the &↔and↔+ home."""
    return registered_whole([name]).get(name, [])


def registered_whole(names) -> dict:
    """match_whole_gids for many names at once: each name MusicBrainz
    registers whole → its MBIDs, a name it does not absent. The one
    comparison of a whole, for the whole name and for a run of a compound's
    parts (canon.content.compound_parts): as spelt, else but for accents and
    punctuation (part_mbids, whose rule this is for a whole)."""
    out = _by_spelling({n: joiner_spellings(n) for n in names}, "lower")
    out.update(_by_spelling({n: name_spellings(n) for n in names if n not in out}, "f_unaccent"))
    return out


def _by_spelling(spellings: dict, fold: str) -> dict:
    """Of {name: its spellings}, the names an MB artist bears one of by NAME,
    both sides under the SQL function `fold` (indexed) → the MBIDs, those of
    its first spelling first."""
    probes = sorted({v for vs in spellings.values() for v in vs})
    if not probes:
        return {}
    by_spelling: dict = {}
    for r in db_query(f"""
            SELECT v.s, a.gid::text AS gid FROM unnest(%(v)s::text[]) v(s)
              JOIN mb_artist a ON {fold}(a.name) = {fold}(v.s)
             ORDER BY a.gid""", {"v": probes}):
        by_spelling.setdefault(r["s"], []).append(r["gid"])
    out = {}
    for n, vs in spellings.items():
        gids = list(dict.fromkeys(g for v in vs for g in by_spelling.get(v, ())))
        if gids:
            out[n] = gids
    return out


def part_mbids(part: str) -> list:
    """The MB artists one part of a compound names, by name or alias: those
    that bear it as it is spelt (case aside), else those that bear it but for
    accents, apostrophes and hyphens — a tag's "Sinéad O'Connor" is MB's
    "Sinéad O’Connor" (B-540, NAME-SPELL-1). The spelling first, so a part
    one artist bears never turns ambiguous for another's accent. On a node fed
    by slices "nobody bears it as spelt" is the slices' word, as every absence
    there is."""
    return sorted(_exact_mbids(part) or _unaccent_gids(*_own_spellings(part)))


def respelt_whole(name: str, members: list) -> bool:
    """Whether `name` is an alias, accents and punctuation aside, of an MB
    artist that is none of its parts `members` [(part, gids)]: the whole
    under another name ("Lil' Jon & The East Side Boyz" of "Lil Jon & The East
    Side Boyz", "Antonio Carlos & Jocafi" of "Antônio Carlos e Jocáfi"),
    where a collaboration's alias is redirected onto a member. It outweighs
    parts known but for an accent alone (canon.content.name_parts); parts
    known as they are spelt are cut whatever it says. On a node fed by slices
    the slice's row is enough: it only leaves the name as it was read."""
    held = {r["gid"] for r in db_query("""
        SELECT a.gid::text AS gid FROM mb_artist_alias al JOIN mb_artist a ON a.id = al.artist
         WHERE f_unaccent(al.name) = ANY(ARRAY(SELECT f_unaccent(x) FROM unnest(%(q)s::text[]) x))""",
        {"q": _own_spellings(name)})}
    return bool(held) and bool(held - {g for part, gids in members
                                       for g in [*gids, *_unaccent_gids(*_own_spellings(part))]})


def _probe_variants(name: str) -> list:
    """Cheap deterministic query transforms — the candidate-generation layer.
    Each output is exact-probed against mb_artist/alias; hits only ADD candidates,
    content verification still gates everything, so recall grows while precision
    stays content-bound. Covers: "Surname, First" reorder, DJ/The/ВИА prefix
    strip & add, diacritic fold (owned-accented → MB-plain), cp1251↔latin1
    mojibake round-trips ('Andrй Sobota' → 'André Sobota')."""
    n = name.strip()
    out = []
    if n.count(",") == 1 and not re.search(r" & | and | with | / ", n, re.IGNORECASE):
        a, b = (p.strip() for p in n.split(","))
        if a and b:
            out.append(f"{b} {a}")
    m = re.match(r"(?i)^(dj|the|via|виа|віа)\s+(.+)$", n)
    if m:
        out.append(m.group(2))
    else:
        out.extend((f"DJ {n}", f"The {n}"))
    folded = "".join(c for c in unicodedata.normalize("NFKD", n)
                     if not unicodedata.combining(c))
    if folded != n:
        out.append(folded)
    for enc, dec in (("cp1251", "latin1"), ("latin1", "cp1251")):
        try:
            v = n.encode(enc).decode(dec)
            if v != n and v.isprintable():
                out.append(v)
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return out


def _candidates(name: str) -> list:
    """Candidate mbids for content verification: the primary search (exact-first
    + trgm fuzzy) plus exact hits of the probe variants. None for a name that
    says nobody ("Unknown Artist"): MusicBrainz has artists really called so,
    and "Track 1" to "Track 12" are titles anybody's disc verifies by."""
    from canon import confirm
    if names_nobody(name):
        return []
    cands = [c for c in mb.search_artist(name, limit=8) if c["mbid"] not in SPECIAL_PURPOSE_ARTISTS]
    strong = [c["mbid"] for c in cands if (c.get("score") or 0) >= _CAND_SCORE]
    if not strong and cands and not confirm.required():
        # The top candidate whatever its score, content alone deciding. Not on
        # a node without the dump: no name of MusicBrainz's would confirm it
        # (canon.confirm.name_premise), so the binding could only be refuted.
        strong = [cands[0]["mbid"]]
    return list(dict.fromkeys(g for g in (*strong, *_respelt_gids(name)) if g not in SPECIAL_PURPOSE_ARTISTS))


def _respelt_gids(name: str) -> list:
    """Who bears `name` written another way: a probe variant, MB's sort form,
    another joining word, or but for the accents."""
    gids = [g for v in _probe_variants(name) for g in _exact_mbids(v)]
    # comma-named artists: mb_artist.sort_name IS the "Surname, First" form
    # ("Kaji, Meiko" exactly) — indexed exact probe
    if "," in name:
        gids += [r["gid"] for r in db_query(
            "SELECT gid::text AS gid FROM mb_artist WHERE lower(sort_name) = lower(%(q)s)", {"q": name.strip()})]
    # &↔and↔+ whole-entity variants (registered bands spelled with another separator)
    gids += match_whole_gids(name)
    # unaccent bridge: ASCII-tagged name → MB's accented canonical (content gates it)
    return gids + _unaccent_gids(name)


def bearers(name: str, of) -> set:
    """Those of the MB artists `of` that `name` is a name of, however it is
    written: its marks, spaces, case and accents aside. The rest of _candidates
    only bear one near it: "Bonnie Tylor" says Bonnie Tyler, "Adele Tribute"
    does not say Adele, and the search cannot tell the two apart — the files
    must (canon.content._borne_out)."""
    def letters(n: str) -> str:
        return norm_key(n) or name_key(n)

    of = {str(g) for g in of}
    his = of & {*_exact_mbids(name), *_exact_mbids(mb_spelling(name)), *_respelt_gids(name)}
    if of - his:
        his |= {r["gid"] for r in db_query("""
            SELECT a.gid::text AS gid, n.name FROM mb_artist a
             CROSS JOIN LATERAL (SELECT a.name UNION ALL SELECT al.name FROM mb_artist_alias al WHERE al.artist = a.id) n
             WHERE a.gid = ANY(%(g)s::uuid[])""", {"g": sorted(of - his)})
                if letters(r["name"]) == letters(name)}
    return his


# MB's style guide stores apostrophes as U+2019 and hyphens as U+2010, while
# library/Last.fm names use ASCII (and assorted apostrophe stand-ins: backtick,
# acute accent) — so 'Anita O'Day' / 'Lab`s Cloud' / 'Aphrodite´s Child' / 'VC-118A'
# miss the exact index against the MB spelling. mb_spelling re-spells to MB's form
# so they match off the existing lower(name) index — no fuzzy, no new index.
# Oracle-justified (canon.eval punct-bucket misses).
def _own_spellings(name: str) -> list:
    """`name` as it is spelt and in MB's punctuation — the spellings an alias
    is probed by. Never its joining word respelt (joiner_spellings): MB keeps
    a collaboration's "X and Y" as an alias redirected onto a member, so the
    respellings are probed by NAME alone (CANON-WITH-1, 2026-12-20)."""
    return list(dict.fromkeys((" ".join(name.split()), mb_spelling(name))))


def _name_exact_gids(name: str) -> list:
    """Identity-preserving deterministic matches for the name_exact tier: the name
    spelled exactly (name or alias), in MB's punctuation, or unaccent-folded — all
    'same entity, different spelling', NOT structural guesses (no reorder/prefix/
    fuzzy). The caller assigns name_exact only when this is UNIQUE, so a namesake
    collision or an accent-collapse onto two entities is skipped, not guessed
    (André Sobota, Basil O'Glue → 1 each; Tomas Dvorak → several Dvořáks → skip).
    A placeholder names nobody, and a name a special-purpose artist bears too
    ("Anonymous", "Intro") may: none, however few others bear it."""
    if names_nobody(name):
        return []
    gids = set(_exact_mbids(name))
    gids |= set(_exact_mbids(mb_spelling(name)))
    gids |= set(_unaccent_gids(name))
    return [] if gids & set(SPECIAL_PURPOSE_ARTISTS) else list(gids)


def _unaccent_gids(*names: str) -> list:
    """MBIDs whose name or alias unaccent-folds equal to one of `names` — bridges
    an ASCII-tagged owned/Last.fm name to MB's accented canonical ('Tomas Dvorak' →
    'Tomáš Dvořák', 'Manuel Gottsching' → 'Göttsching') where there is no ASCII
    alias and a query-side NFKD fold can't help (the accents are on the MB side).
    Indexed via f_unaccent. Latin-only — CJK/Cyrillic pass through unchanged and
    are served by the alias path instead."""
    return [r["gid"] for r in db_query("""
        SELECT a.gid::text AS gid FROM mb_artist a
        WHERE f_unaccent(a.name) = ANY(ARRAY(SELECT f_unaccent(x) FROM unnest(%(q)s::text[]) x))
        UNION
        SELECT a.gid::text FROM mb_artist a
        JOIN mb_artist_alias al ON al.artist = a.id
        WHERE f_unaccent(al.name) = ANY(ARRAY(SELECT f_unaccent(x) FROM unnest(%(q)s::text[]) x))
    """, {"q": list(names)})]


def release_title_keys(gids: list) -> dict:
    """gid → the release_match_keys of every release group and release the MB
    artist is credited on. The album channel of a name decision: an album the
    owner holds or heard belongs to exactly one namesake's discography.
    Release titles too, not just RG names — a provider's or a scrobbler's
    album title often matches a regional/alternate release."""
    from collections import defaultdict
    from discography import release_match_key
    keys = defaultdict(set)
    if not gids:
        return {}
    for r in db_query("""
        SELECT a.gid::text AS gid, rg.name AS title
        FROM mb_artist a
        JOIN mb_artist_credit_name acn ON acn.artist = a.id
        JOIN mb_release_group rg ON rg.artist_credit = acn.artist_credit
        WHERE a.gid = ANY(%(g)s::uuid[])
        UNION
        SELECT a.gid::text, rel.name
        FROM mb_artist a
        JOIN mb_artist_credit_name acn ON acn.artist = a.id
        JOIN mb_release rel ON rel.artist_credit = acn.artist_credit
        WHERE a.gid = ANY(%(g)s::uuid[])
    """, {"g": list(gids)}):
        k = release_match_key(r["title"])
        if k:
            keys[r["gid"]].add(k)
    return dict(keys)


# collaboration separators — for phantom matching, alias is trusted ONLY for
# non-compounds (a compound's 'X and Y' alias is a credit-redirect onto a member).
_PHANTOM_SEP = r'\s+&\s+|\s+and\s+|\s+with\s+|\s*/\s*|\s*,\s*|;'


def phantom_candidate_gids(name: str) -> list:
    """Deterministic MB candidate MBIDs for a phantom (no owned content to verify)
    — NO trgm fuzzy, precision over recall like the rest of canon. Gathers: exact
    name + &↔and↔+ + MB-punctuation respelling + surname/prefix/diacritic/mojibake
    probes + sort_name; PLUS exact ALIAS for a NON-compound name's own spellings
    (a non-Latin act's romanization is stored as an alias — 윈터플레이→Winterplay —
    recovering it safely, while a collaboration's 'X and Y' alias would be a
    credit-redirect onto a member, so alias is gated to non-compounds and never
    probed by a joining word respelt, as a "+" name's "and"/"&" form). The
    phantom canon feeds the result through the same 1-namesake /
    genre-disambiguation logic."""
    if names_nobody(name):
        return []
    compound = bool(re.search(_PHANTOM_SEP, name, re.IGNORECASE))
    out, seen = [], set(SPECIAL_PURPOSE_ARTISTS)

    def add(gids):
        for g in gids:
            if g not in seen:
                seen.add(g)
                out.append(g)

    own = [] if compound else _own_spellings(name)
    for v in set(joiner_spellings(name)) | {mb_spelling(name)}:
        if v not in own:   # name-only: a compound's alias is a member credit-redirect
            add(r["gid"] for r in db_query(
                "SELECT gid::text AS gid FROM mb_artist WHERE lower(name) = lower(%(q)s)",
                {"q": v}))
        else:
            add(_exact_mbids(v))                    # name + alias
    if not compound:
        add(_exact_mbids(name))                     # raw-name alias (romanizations)
        add(_unaccent_gids(name))                   # ASCII → MB-accented (Dvorak→Dvořák)
    for v in _probe_variants(name):
        add(_exact_mbids(v))
    if "," in name:
        add(r["gid"] for r in db_query(
            "SELECT gid::text AS gid FROM mb_artist WHERE lower(sort_name) = lower(%(q)s)",
            {"q": name.strip()}))
    return out


