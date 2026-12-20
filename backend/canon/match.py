"""General candidate-finding for canonicalization (Layer 2 — shared).

Name → MusicBrainz candidate MBIDs: exact name/alias probe, fuzzy search
score-gate, and name-variant (surname reorder / prefix strip / diacritic /
mojibake) probes. The one place future match-whole improvements (&↔and,
alias-aware, unaccent) should land — every specialized canon algorithm
(content, phantom) draws its candidates from here.
"""
import re
import unicodedata

import mb_backend as mb
from db_pool import db_query
from uuid_utils import normalize

_CAND_SCORE = 70   # candidate name-score floor — drops generic partial namesakes


def _exact_mbids(q: str) -> list:
    """All MB artists whose name or alias equals q (lower, indexed — ~1-2 ms)."""
    return [r["gid"] for r in db_query("""
        SELECT a.gid::text AS gid FROM mb_artist a WHERE lower(a.name) = lower(%(q)s)
        UNION
        SELECT a.gid::text FROM mb_artist a
        JOIN mb_artist_alias al ON al.artist = a.id WHERE lower(al.name) = lower(%(q)s)
    """, {"q": q})]


def _whole_variants(name: str) -> list:
    """`name` plus separator-spelling variants that denote the SAME entity:
    ' & ' <-> ' and ' <-> ' + '. MB registers many bands under the 'and'
    spelling ('Jon and Vangelis', 'Gerry and the Pacemakers', 'Nelson Riddle
    and His Orchestra') and some under '+' ('Florence + the Machine', 'Mike +
    The Mechanics') while libraries and Last.fm tag them with '&' or 'and'.
    Whole-entity matching must see through that so a REGISTERED band is kept
    whole, never mis-split into its tokens ("+" since 2026-12-20, CANON-WITH-1:
    a title-cased "Florence And The Machine" is split since then). Mirrored by
    desktop/p2p/mb_slice_queries._name_variants."""
    n = " ".join(name.split())
    out = [n]
    for v in (re.sub(r"\s+&\s+", " and ", n),
              re.sub(r"\s+and\s+", " & ", n, flags=re.IGNORECASE),
              re.sub(r"\s+(?:&|and)\s+", " + ", n, flags=re.IGNORECASE),
              re.sub(r"\s+\+\s+", " and ", n),
              re.sub(r"\s+\+\s+", " & ", n)):
        if v not in out:
            out.append(v)
    return out


def match_whole_gids(name: str) -> list:
    """Distinct exact whole-entity MBIDs for `name` by mb_artist.NAME (not alias),
    separator-spelling aware (see _whole_variants). A non-empty result means MB
    holds this as a SINGLE registered entity (band/group/orchestra), so it must be
    kept whole rather than split into members.

    NAME-only on purpose: a collaboration 'X & Y' is frequently an ALIAS / credit-
    redirect on member X ('Vangelis and Irene Papas' aliases the Vangelis person),
    and matching that would collapse the collaboration onto one member. Registered
    bands carry the '&'/'and' form as their NAME (Jon and Vangelis, Gerry and the
    Pacemakers), so name-match keeps them whole without the trap. Shared by the
    content `_collab_members` guard and the phantom canon — the &↔and↔+ home."""
    seen = []
    for v in _whole_variants(name):
        for r in db_query("SELECT gid::text AS gid FROM mb_artist "
                          "WHERE lower(name) = lower(%(q)s)", {"q": v}):
            if r["gid"] not in seen:
                seen.append(r["gid"])
    return seen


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
    + trgm fuzzy) plus exact hits of the probe variants."""
    from canon import confirm
    cands = mb.search_artist(name, limit=8)
    strong = [c["mbid"] for c in cands if (c.get("score") or 0) >= _CAND_SCORE]
    if not strong and cands and not confirm.required():
        # The top candidate whatever its score, content alone deciding. Not on
        # a node without the dump: no name of MusicBrainz's would confirm it
        # (canon.confirm.name_premise), so the binding could only be refuted.
        strong = [cands[0]["mbid"]]
    seen = set(strong)
    for v in _probe_variants(name):
        for g in _exact_mbids(v):
            if g not in seen:
                seen.add(g)
                strong.append(g)
    # comma-named artists: mb_artist.sort_name IS the "Surname, First" form
    # ("Kaji, Meiko" exactly) — indexed exact probe
    if "," in name:
        for r in db_query(
                "SELECT gid::text AS gid FROM mb_artist WHERE lower(sort_name) = lower(%(q)s)",
                {"q": name.strip()}):
            if r["gid"] not in seen:
                seen.add(r["gid"])
                strong.append(r["gid"])
    # &↔and↔+ whole-entity variants (registered bands spelled with another separator)
    for g in match_whole_gids(name):
        if g not in seen:
            seen.add(g)
            strong.append(g)
    # unaccent bridge: ASCII-tagged name → MB's accented canonical (content gates it)
    for g in _unaccent_gids(name):
        if g not in seen:
            seen.add(g)
            strong.append(g)
    return strong


# MB's style guide stores apostrophes as U+2019 and hyphens as U+2010, while
# library/Last.fm names use ASCII (and assorted apostrophe stand-ins: backtick,
# acute accent) — so 'Anita O'Day' / 'Lab`s Cloud' / 'Aphrodite´s Child' / 'VC-118A'
# miss the exact index against the MB spelling. _mb_spelling re-spells to MB's form
# (+ collapses whitespace) so they match off the existing lower(name) index — no
# fuzzy, no new index. Oracle-justified (canon.eval punct-bucket misses).
_MB_PUNCT = str.maketrans({"'": "’", "`": "’", "´": "’", "-": "‐"})


def _mb_spelling(name: str) -> str:
    return " ".join(name.translate(_MB_PUNCT).split())


def _name_exact_gids(name: str) -> list:
    """Identity-preserving deterministic matches for the name_exact tier: the name
    spelled exactly (name or alias), in MB's punctuation, or unaccent-folded — all
    'same entity, different spelling', NOT structural guesses (no reorder/prefix/
    fuzzy). The caller assigns name_exact only when this is UNIQUE, so a namesake
    collision or an accent-collapse onto two entities is skipped, not guessed
    (André Sobota, Basil O'Glue → 1 each; Tomas Dvorak → several Dvořáks → skip)."""
    gids = set(_exact_mbids(name))
    gids |= set(_exact_mbids(_mb_spelling(name)))
    gids |= set(_unaccent_gids(name))
    return list(gids)


def _unaccent_gids(name: str) -> list:
    """MBIDs whose name or alias unaccent-folds equal to `name` — bridges an
    ASCII-tagged owned/Last.fm name to MB's accented canonical ('Tomas Dvorak' →
    'Tomáš Dvořák', 'Manuel Gottsching' → 'Göttsching') where there is no ASCII
    alias and a query-side NFKD fold can't help (the accents are on the MB side).
    Indexed via f_unaccent. Latin-only — CJK/Cyrillic pass through unchanged and
    are served by the alias path instead."""
    return [r["gid"] for r in db_query("""
        SELECT a.gid::text AS gid FROM mb_artist a
        WHERE f_unaccent(a.name) = f_unaccent(%(q)s)
        UNION
        SELECT a.gid::text FROM mb_artist a
        JOIN mb_artist_alias al ON al.artist = a.id
        WHERE f_unaccent(al.name) = f_unaccent(%(q)s)
    """, {"q": name})]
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
    name + &↔and + MB-punctuation respelling + surname/prefix/diacritic/mojibake
    probes + sort_name; PLUS exact ALIAS for NON-compound names (a non-Latin act's
    romanization is stored as an alias — 윈터플레이→Winterplay — recovering it safely,
    while a collaboration's 'X and Y' alias would be a credit-redirect onto a
    member, so alias is gated to non-compounds). The phantom canon feeds the result
    through the same 1-namesake / genre-disambiguation logic."""
    compound = bool(re.search(_PHANTOM_SEP, name, re.IGNORECASE))
    out, seen = [], set()

    def add(gids):
        for g in gids:
            if g not in seen:
                seen.add(g)
                out.append(g)

    for v in set(_whole_variants(name)) | {_mb_spelling(name)}:
        if compound:   # name-only: a compound's alias is a member credit-redirect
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


