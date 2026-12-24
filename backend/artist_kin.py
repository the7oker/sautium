"""Our own similar artists (ARTIST-KIN-1, 2026-12-09): for a seed artist, the
artists this node finds close to it, computed here from what the node holds.
Nothing new travels, and no Last.fm table is read to make a row.

`artist_kin` (node-local, derived, never signed) holds three kinds of rows:

  library   a seed's ranked neighbours among the OWNED artists: a blend of
            sound (CLAP track neighbours voting for artists), MusicBrainz
            release-group tags, release language, era and zero-shot mood;
  outward   its ranked neighbours among the artists this node has a row for
            — those not owned for an owned seed, all of them for a seed
            asked for by its page: MusicBrainz artist genres, era, language;
  edges     stated links, each a row of its own and never a score term: a
            shared credit, a membership, a composer played, artists played
            in the same sittings.

The formula is SIMILAR-OWN-1's (the research record of 2026-12; § numbers
below are its): each signal's similarity becomes a z-score against the seed's
own candidates, and a pair's score is the weighted mean of the z-scores it
has. The weights were fitted there on ListenBrainz's answers (CC0, two
folds). NO CONSTANT HERE WAS FITTED, TUNED OR CHOSEN ON A LAST.FM ROW: its
terms (4.3.5) forbid developing a model with its data, and this module reads
none of its tables. `artists.is_vocalist`, which a bio may have set, decides
only whether a line may say "sung in", never a score.

The table is a function of the node's data and the constants (D1 of the
slice's record): a round computes the whole pool, so two rounds over the same
data write the same rows. It is four parts — the library lists, the outward
lists, the links, the sittings — and a seed holds a mark for each, a digest
of that part's own inputs and the constants (PARTS): a part is computed for
the seeds whose mark is not the node's current one, and a round with every
mark current computes nothing (KIN-IDLE-1, 2026-12-12). The numeric core
(`build_library`, `library_list`, `build_outward`, `outward_list`) takes
arrays and returns indices, so the research's harness runs it as it is.
"""

from __future__ import annotations

import logging
import math
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

from sql_queries import ARTIST_OWNED_SET, live_spans

logger = logging.getLogger(__name__)

# ── the constants: one place, each with its source ──────────────────────────

# The code's rules as a number: a change that alters a stored row bumps it,
# and every seed is computed again at the next round (it is part of the mark).
RULES = 1

# SIMILAR-OWN-1 § 3.3, the closed blend's weights (fitted on ListenBrainz's
# similar-artists answers over the owned pool, two folds; "genres" is the
# release-group tag rollup, its T3).
W_LIBRARY = {"sound": 0.7, "genres": 1.0, "language": 0.6, "era": 0.4, "mood": 0.3}
# § 3.3, the open blend ("genres" is MusicBrainz's artist genres, its T1).
W_OUTWARD = {"genres": 0.7, "era": 0.7, "language": 0.2}
# § 2.4, C4: a track votes for the artists of its 50 nearest tracks.
KNN_K = 50
# § 2.4, E1: exp(-|years apart| / 10).
ERA_TAU_YEARS = 10.0
# § 2.2 (the closed pool) and § 3.8.4: a neighbour needs three analysed
# tracks, which keeps compilation-like names out of the lists. A SEED needs
# one (the design session's answer Q2, 2026-12-09).
POOL_MIN_TRACKS = 3
# § 2.6 (evaluate.Blend): a signal counts for a seed once twenty of its
# candidates have it; under that its z-score is noise.
Z_MIN_SAMPLE = 20
# § 3.9 (the re-rank's 50); § 2.6 (a signal's 200 best); 20 is the page's
# length under Last.fm.
LIBRARY_KEPT = 50
OUTWARD_KEPT = 20
OUTWARD_FROM = 200
# The instruments' knob is a re-rank of the library top, never a score term:
# prior(rank) + beta * z(instrument similarity within the top). 0 until the
# owner's grades (the design session, 2026-12-09; § 3.9 suggests 0.5-1).
INSTRUMENT_RERANK_BETA = 0.0
# The line "same instruments" may be a pair's reason at the weight of moods,
# the weakest scored signal (fixed in advance, the design session's Q6) ...
INSTRUMENT_LINE_WEIGHT = 0.3
# ... and names only a label both artists show on a third of their tracks
# above its read threshold (ensemble_instruments.threshold_for) ...
INSTRUMENT_LINE_SHARE = 0.30
# ... never these two until their thresholds are fixed: theremin fires on
# drones, accordion on synth pads (the design session, 2026-12-09).
INSTRUMENT_LINE_NEVER = frozenset({"theremin", "accordion"})
# "same era" is said of two artists within half the era's own scale.
ERA_LINE_YEARS = 5
# A line names at most this many tags, moods or instruments.
DETAIL_NAMES = 2
# How many of a seed's neighbours of each side, and of its links of each
# reason, radio's kin arm and Discovery's seed_kin take: Last.fm's width (it
# gave at most 20), so the arm changed its source and not its breadth. Wider
# is a listen test's to decide, not a probe's.
KIN_ARM_NEIGHBOURS = 20
# A seed's links kept of each reason, the most attested first: an artist of
# fifty years has recorded with hundreds.
LINKS_KEPT = 50
# Last.fm's similar_artists rows answer for a seed ours has no scored row
# for. Set in advance, never fitted; False when that source goes
# (LASTFM-EXIT-1).
LASTFM_FILLS = True
# § 2.4, P1: a sitting ends at a 30-minute gap; a pair counts from two
# sittings; a sitting of more than sixty artists says little per pair.
SITTING_GAP_S = 1800
SITTING_PAIR_MIN = 2
SITTING_MAX_ARTISTS = 60
# "recorded with" needs the pair's shared MusicBrainz credits used this many
# times between them (tracks, recordings, releases): a mashup's or a megamix's
# one-off credit ("2Pac feat. Big Stretch & Pink Floyd", 2 uses) is no
# collaboration. Set by eye on MusicBrainz's own counts, 2026-12-09.
CREDIT_USES_MIN = 5

# The cells of one block of the track-by-track similarity matrix: what bounds
# the neighbour step's memory (16 MB of similarities and 32 MB of their
# order at a time, whatever the library's size).
KNN_CELLS = 4_000_000
# Seeds computed between two looks at the listening switch, and written in
# one transaction.
SEEDS_PER_WRITE = 200

# MusicBrainz's language ids (its `language` table, CC0; the dump's copy is
# not loaded) for the line "sung in ...": each checked against the titles of
# the releases that carry it, 2026-12-09. A language not here is not named.
LANGUAGE_NAMES = {
    18: "Arabic", 62: "Bulgarian", 68: "Catalan", 76: "Chinese", 98: "Czech", 100: "Danish",
    113: "Dutch", 120: "English", 123: "Estonian", 131: "Finnish", 134: "French", 145: "German",
    159: "Greek", 167: "Hebrew", 171: "Hindi", 176: "Hungarian", 195: "Italian", 198: "Japanese",
    224: "Korean", 232: "Kurdish", 243: "Lithuanian", 309: "Norwegian", 338: "Polish",
    340: "Portuguese", 353: "Russian", 393: "Spanish", 403: "Swedish", 414: "Tagalog",
    441: "Ukrainian",
}


def _formula() -> str:
    """Everything the rows are a function of besides the data."""
    from ensemble_instruments import DEFAULT_THRESHOLD, INSTRUMENT_THRESHOLDS
    return repr((RULES, sorted(W_LIBRARY.items()), sorted(W_OUTWARD.items()), KNN_K, ERA_TAU_YEARS,
                 POOL_MIN_TRACKS, Z_MIN_SAMPLE, LIBRARY_KEPT, OUTWARD_KEPT, OUTWARD_FROM,
                 INSTRUMENT_RERANK_BETA, INSTRUMENT_LINE_WEIGHT, INSTRUMENT_LINE_SHARE,
                 sorted(INSTRUMENT_LINE_NEVER), ERA_LINE_YEARS, DETAIL_NAMES, sorted(LANGUAGE_NAMES.items()),
                 DEFAULT_THRESHOLD, sorted(INSTRUMENT_THRESHOLDS.items()),
                 SITTING_GAP_S, SITTING_PAIR_MIN, SITTING_MAX_ARTISTS, CREDIT_USES_MIN, LINKS_KEPT))


# ── the numeric core ────────────────────────────────────────────────────────

def _unit_rows(X: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(X, axis=1, keepdims=True)
    return np.divide(X, norms, out=np.zeros_like(X), where=norms > 0)


def _unit_sparse(X):
    import scipy.sparse as sp
    norms = np.sqrt(np.asarray(X.multiply(X).sum(axis=1)).ravel())
    return (sp.diags(np.divide(1.0, norms, out=np.zeros_like(norms), where=norms > 0)) @ X).tocsr()


def _counts(triples: Sequence[Tuple[int, int, float]], rows: int):
    """(row, key, count) triples as a csr matrix and its columns' keys."""
    import scipy.sparse as sp
    keys = sorted({k for _, k, _ in triples})
    col = {k: j for j, k in enumerate(keys)}
    if not triples:
        return sp.csr_matrix((rows, 0), dtype=np.float64), keys
    r, c, v = zip(*((a, col[k], n) for a, k, n in triples))
    return sp.coo_matrix((v, (r, c)), shape=(rows, len(keys)), dtype=np.float64).tocsr(), keys


def vote_graph(T: np.ndarray, art: np.ndarray, track: np.ndarray, n: int, ends=lambda: False):
    """Sound (§ 2.4, C4): every track votes for the artists of its KNN_K
    nearest tracks by centred cosine, a vote weighing its similarity;
    votes(a, b) = (a's for b + b's for a) / sqrt(tracks of a * tracks of b).
    `T` (track means, float32) is centred and normalised IN PLACE; `art` is
    each row's artist, `track` its analysed track: one two artists are
    primarily by is a row of each, and the two never vote for each other —
    that they share it is a link's fact, never a sound. The one step
    quadratic in tracks: it goes in blocks of KNN_CELLS similarities, so its
    memory does not grow with the library, and `ends()` is asked before each
    (ten minutes of them at 200,000 tracks on a fast laptop): None where it
    says so."""
    import scipy.sparse as sp
    rows = len(T)
    votes = sp.csr_matrix((n, n), dtype=np.float64)
    k = min(KNN_K, rows - 1)
    if k < 1:
        return votes
    T -= T.mean(axis=0)
    T /= np.maximum(np.linalg.norm(T, axis=1, keepdims=True), 1e-12)
    step = max(1, KNN_CELLS // rows)
    cast: List[Tuple[np.ndarray, np.ndarray, np.ndarray]] = []
    _, of, shared = np.unique(track, return_inverse=True, return_counts=True)
    by_track: Dict[int, List[int]] = {}
    for r in np.flatnonzero(shared[of] > 1):
        by_track.setdefault(int(of[r]), []).append(int(r))
    twins = np.array([(a, b) for same in by_track.values() for a in same for b in same if a != b],
                     dtype=np.int64).reshape(-1, 2)

    def counted():
        a, b, v = (np.concatenate(part) for part in zip(*cast))
        cast.clear()
        return votes + sp.coo_matrix((v, (a, b)), shape=(n, n)).tocsr()

    for lo in range(0, rows, step):
        if ends():
            return None
        S = T[lo:lo + step] @ T.T
        here = np.arange(len(S))
        S[here, lo + here] = -np.inf
        mine = twins[(twins[:, 0] >= lo) & (twins[:, 0] < lo + len(S))]
        S[mine[:, 0] - lo, mine[:, 1]] = -np.inf
        near = np.argpartition(S, rows - k, axis=1)[:, rows - k:]
        sims = np.take_along_axis(S, near, axis=1)
        a, b = np.repeat(art[lo:lo + step], k), art[near.ravel()]
        keep = a != b
        cast.append((a[keep], b[keep], np.maximum(sims.ravel()[keep], 0).astype(np.float64)))
        if sum(len(part[0]) for part in cast) >= KNN_CELLS // 4:
            votes = counted()
    if cast:
        votes = counted()
    scale = sp.diags(1.0 / np.sqrt(np.maximum(np.bincount(art, minlength=n), 1)))
    return (scale @ (votes + votes.T) @ scale).tocsr()


def tfidf(C, over: np.ndarray):
    """Counts (csr, artists x tags) as unit log-tf x idf rows (§ 2.4, T3),
    the document frequency counted over the rows `over` alone: the pool's
    own artists, so the table is a function of this library."""
    C = C.tocsr().astype(np.float64)
    sub = C[np.flatnonzero(over)]
    docs = int((np.diff(sub.indptr) > 0).sum())
    idf = np.log((1 + docs) / (1 + np.bincount(sub.indices, minlength=C.shape[1]))) + 1
    X = C.copy()
    X.data = np.log1p(X.data) * idf[X.indices]
    return _unit_sparse(X)


def _z(v: np.ndarray, ref: np.ndarray) -> Optional[np.ndarray]:
    """`v` as z-scores against its values over `ref` (NaN: no signal), or
    None when fewer than Z_MIN_SAMPLE of them have one."""
    r = v[ref]
    r = r[~np.isnan(r)]
    if r.size < Z_MIN_SAMPLE:
        return None
    return (v - r.mean()) / (r.std() + 1e-9)


def _blend(z: Dict[str, np.ndarray], weights: Dict[str, float], n: int) -> np.ndarray:
    """score = sum w z / sum w over the signals a pair has (NaN: none)."""
    num, den = np.zeros(n), np.zeros(n)
    for name, zs in z.items():
        ok = ~np.isnan(zs)
        num[ok] += weights[name] * zs[ok]
        den[ok] += weights[name]
    return np.divide(num, den, out=np.full(n, np.nan), where=den > 0)


def _top(score: np.ndarray, among: np.ndarray, kept: int) -> np.ndarray:
    """The `kept` best of `among` by score, ties in index order."""
    return among[np.argsort(-score[among], kind="stable")[:kept]]


def _era_sims(years: np.ndarray, i: int) -> Optional[np.ndarray]:
    if np.isnan(years[i]):
        return None
    return np.exp(-np.abs(years - years[i]) / ERA_TAU_YEARS)


def _cos_sparse(X, has: np.ndarray, i: int) -> Optional[np.ndarray]:
    if not has[i]:
        return None
    v = np.asarray((X @ X[i].T).todense()).ravel()
    v[~has] = np.nan
    return v


def _cos_dense(X: np.ndarray, has: np.ndarray, i: int) -> Optional[np.ndarray]:
    if not has[i]:
        return None
    v = X @ X[i]
    v[~has] = np.nan
    return v


def _shared(a_idx, a_val, b_idx, b_val, allowed: np.ndarray) -> List[int]:
    """The columns two sparse rows share among `allowed`, by the smaller of
    the two weights, heaviest first (ties by column)."""
    common, ia, ib = np.intersect1d(a_idx, b_idx, assume_unique=True, return_indices=True)
    if not common.size:
        return []
    ok = allowed[common]
    common, weight = common[ok], np.minimum(a_val[ia], b_val[ib])[ok]
    return [int(c) for c in common[np.argsort(-weight, kind="stable")][:DETAIL_NAMES]]


def _row(X, i: int) -> Tuple[np.ndarray, np.ndarray]:
    return X.indices[X.indptr[i]:X.indptr[i + 1]], X.data[X.indptr[i]:X.indptr[i + 1]]


def _decade(year: float) -> str:
    return f"{int(year) // 10 * 10}s"


def _language_line(shares, sings: np.ndarray, lang_ids: Sequence[int], i: int, k: int) -> Optional[List[str]]:
    """The language two artists who sing share most, where it has a name."""
    if not (sings[i] and sings[k]):
        return None
    col = _shared(*_row(shares, i), *_row(shares, k), np.ones(len(lang_ids), dtype=bool))[:1]
    name = LANGUAGE_NAMES.get(lang_ids[col[0]]) if col else None
    return [name] if name else None


def _era_line(years: np.ndarray, i: int, k: int) -> Optional[List[str]]:
    if np.isnan(years[i]) or np.isnan(years[k]) or abs(years[i] - years[k]) > ERA_LINE_YEARS:
        return None
    # the decade of the two together: 1968 and 1972 are of the 1970s on both pages
    return [_decade((years[i] + years[k]) / 2)]


@dataclass
class Library:
    """The library side's arrays, one index per owned artist with an
    analysed track of its own (primary artist): the seeds."""
    ids: List[str]
    tracks: np.ndarray
    sings: np.ndarray
    pool: np.ndarray                 # a neighbour: POOL_MIN_TRACKS analysed tracks
    votes: Any
    tags: Any                        # unit tf-idf rows
    has_tags: np.ndarray
    tag_names: List[Optional[str]]   # a column's name where MusicBrainz lists the tag as a genre
    tag_named: np.ndarray
    langs: Any                       # unit rows of release counts by language
    lang_shares: Any
    has_lang: np.ndarray
    lang_ids: List[int]
    years: np.ndarray                # NaN: unknown
    mood: np.ndarray                 # unit rows of the per-label standardised means
    mood_z: np.ndarray
    has_mood: np.ndarray
    mood_names: List[str]
    instr: np.ndarray                # unit rows of mean score x idf (§ 3.9, I4)
    instr_share: np.ndarray          # the share of an artist's tracks showing the label
    instr_idf: np.ndarray
    has_instr: np.ndarray
    instr_labels: List[str]


def build_library(ids: List[str], tracks: np.ndarray, sings: np.ndarray,
                  T: np.ndarray, art: np.ndarray, track: np.ndarray,
                  tags: Sequence[Tuple[int, int, float]], tag_genres: Dict[int, str],
                  langs: Sequence[Tuple[int, int, float]], years: np.ndarray,
                  moods: Sequence[Tuple[int, str, float]],
                  instruments: Sequence[Tuple[int, str, float, int]], instrument_rows: Dict[int, int],
                  ends=lambda: False) -> Optional[Library]:
    """The library side from its inputs: `T`/`art`/`track` the track means,
    each one's artist index and its track; `tags` (artist, MusicBrainz tag, votes) with
    `tag_genres` naming the tags that are genres; `langs` (artist, language,
    releases); `moods` (artist, mood, mean score); `instruments` (artist,
    label, the sum of its scores, the tracks showing it) over
    `instrument_rows` tracks with a row per artist. None where `ends()` said
    so meanwhile (vote_graph)."""
    n = len(ids)
    votes = vote_graph(T, art, track, n, ends)
    if votes is None:
        return None
    pool = tracks >= POOL_MIN_TRACKS
    C, tag_ids = _counts(tags, n)
    L, lang_ids = _counts(langs, n)
    import scipy.sparse as sp
    totals = np.asarray(L.sum(axis=1)).ravel()
    shares = (sp.diags(np.divide(1.0, totals, out=np.zeros_like(totals), where=totals > 0)) @ L).tocsr()

    mood_names = sorted({label for _, label, _ in moods})
    lcol = {l: j for j, l in enumerate(mood_names)}
    M = np.zeros((n, len(mood_names)))
    has_mood = np.zeros(n, dtype=bool)
    for a, label, v in moods:
        M[a, lcol[label]] = v
        has_mood[a] = True
    # § 2.4, Z1: each label standardised across the pool's artists
    over = has_mood & pool
    if over.any():
        mood_z = np.where(has_mood[:, None], (M - M[over].mean(axis=0)) / (M[over].std(axis=0) + 1e-9), 0.0)
    else:
        mood_z = np.zeros_like(M)

    labels = sorted({label for _, label, _, _ in instruments})
    icol = {l: j for j, l in enumerate(labels)}
    mean, share = np.zeros((n, len(labels))), np.zeros((n, len(labels)))
    has_instr = np.zeros(n, dtype=bool)
    for a, rows in instrument_rows.items():
        has_instr[a] = rows > 0
    for a, label, total, shown in instruments:
        mean[a, icol[label]] = total / instrument_rows[a]
        share[a, icol[label]] = shown / instrument_rows[a]
    # § 3.9, I4: idf = ln(N / df) over the artists with a profile, df the
    # artists any of whose tracks shows the label
    idf = np.log(max(int(has_instr.sum()), 1) / np.maximum((share[has_instr] > 0).sum(axis=0), 1))

    return Library(
        ids=ids, tracks=tracks, sings=sings, pool=pool,
        votes=votes,
        tags=tfidf(C, pool), has_tags=np.diff(C.indptr) > 0,
        tag_names=[tag_genres.get(t) for t in tag_ids],
        tag_named=np.array([t in tag_genres for t in tag_ids], dtype=bool),
        langs=_unit_sparse(L), lang_shares=shares, has_lang=np.diff(L.indptr) > 0, lang_ids=lang_ids,
        years=years,
        mood=_unit_rows(mood_z), mood_z=mood_z, has_mood=has_mood, mood_names=mood_names,
        instr=_unit_rows(mean * idf), instr_share=share, instr_idf=idf, has_instr=has_instr,
        instr_labels=labels)


# A scored neighbour as the core returns it: (index, score, reason, detail).
Scored = Tuple[int, float, str, List[str]]


def _library_line(lib: Library, reason: str, i: int, k: int) -> Optional[List[str]]:
    """What a reason's line names for a pair, or None when it has nothing
    true to name."""
    if reason == "sound":
        return []
    if reason == "genres":
        cols = _shared(*_row(lib.tags, i), *_row(lib.tags, k), lib.tag_named)
        return [lib.tag_names[c] for c in cols] or None
    if reason == "language":
        return _language_line(lib.lang_shares, lib.sings, lib.lang_ids, i, k)
    if reason == "era":
        return _era_line(lib.years, i, k)
    if reason == "mood":
        # the one mood both lean to most: two standardised labels above the
        # pool's mean can name a pair nobody hears ("aggressive, happy")
        both = np.minimum(lib.mood_z[i], lib.mood_z[k])
        c = int(np.argmax(both))
        return [lib.mood_names[c]] if both[c] > 0 else None
    if reason == "instruments":
        both = np.minimum(lib.instr_share[i], lib.instr_share[k])
        # the rarest first: a shared cello says more than a shared guitar
        cols = [c for c in np.argsort(-lib.instr_idf, kind="stable")
                if both[c] >= INSTRUMENT_LINE_SHARE
                and lib.instr_labels[c] not in INSTRUMENT_LINE_NEVER][:DETAIL_NAMES]
        return [lib.instr_labels[c] for c in cols] or None
    raise ValueError(reason)


def _reason(parts: List[Tuple[float, str]], line) -> Tuple[str, List[str]]:
    """The signal with the largest weighted z that has something true to
    name. Every line but sound's names a fact that holds whatever its z
    (shared genres, a decade, a language both sing in); "similar in sound"
    is true only of a pair nearer in sound than the seed's average
    candidate. A pair none of whose signals has a line keeps its strongest
    one and names nothing."""
    ordered = sorted(parts, key=lambda p: -p[0])
    for weighted, reason in ordered:
        if reason == "sound" and weighted <= 0:
            continue
        detail = line(reason)
        if detail is not None:
            return reason, detail
    return ordered[0][1], []


def library_scores(lib: Library, i: int) -> Tuple[np.ndarray, Dict[str, np.ndarray], Optional[np.ndarray]]:
    """A seed's score against every artist (NaN outside its candidates: the
    pool without itself), the z-scores it is made of, and the instruments'."""
    n = len(lib.ids)
    ref = lib.pool.copy()
    ref[i] = False
    sims = {
        "sound": np.asarray(lib.votes[i].todense()).ravel(),
        "genres": _cos_sparse(lib.tags, lib.has_tags, i),
        "language": _cos_sparse(lib.langs, lib.has_lang, i),
        "era": _era_sims(lib.years, i),
        "mood": _cos_dense(lib.mood, lib.has_mood, i),
    }
    z = {name: zs for name, v in sims.items() if v is not None and (zs := _z(v, ref)) is not None}
    score = _blend(z, W_LIBRARY, n)
    score[~ref] = np.nan
    v = _cos_dense(lib.instr, lib.has_instr, i)
    return score, z, None if v is None else _z(v, ref)


def library_list(lib: Library, i: int) -> List[Scored]:
    """A seed's library neighbours, best first: the pool's artists nearer to
    it than its average candidate, LIBRARY_KEPT at most."""
    score, z, zi = library_scores(lib, i)
    with np.errstate(invalid="ignore"):
        order = _top(score, np.flatnonzero(score > 0), LIBRARY_KEPT)
    if INSTRUMENT_RERANK_BETA and zi is not None and len(order) > 1:
        # § 3.9 (instr.py's rerank): the rank's prior and the instrument
        # similarity, each standardised within the top
        prior = 1.0 / np.log2(np.arange(len(order)) + 2)
        s = np.where(np.isnan(zi[order]), np.nanmean(zi[order]) if not np.isnan(zi[order]).all() else 0.0,
                     zi[order])
        mix = (prior - prior.mean()) / prior.std() + INSTRUMENT_RERANK_BETA * (s - s.mean()) / (s.std() + 1e-9)
        order = order[np.argsort(-mix, kind="stable")]
    out = []
    for k in order:
        parts = [(W_LIBRARY[name] * zs[k], name) for name, zs in z.items() if not np.isnan(zs[k])]
        if zi is not None and not np.isnan(zi[k]):
            parts.append((INSTRUMENT_LINE_WEIGHT * zi[k], "instruments"))
        reason, detail = _reason(parts, lambda r: _library_line(lib, r, i, int(k)))
        out.append((int(k), float(score[k]), reason, detail))
    return out


@dataclass
class Outward:
    """The outward side's arrays, one index per artist with a MusicBrainz
    row. Its years and languages are given for the artists a list needs
    (`give_facts`): all of them in a round, a shortlist for one page."""
    ids: List[str]
    owned: np.ndarray
    sings: np.ndarray
    genres: Any                      # csr, MusicBrainz's votes per genre
    genres_by: Any                   # the same, csc
    totals: np.ndarray
    idf: np.ndarray
    genre_names: List[str]
    years: np.ndarray
    lang_rows: Dict[int, Dict[int, float]] = field(default_factory=dict)


def build_outward(ids: List[str], owned: np.ndarray, sings: np.ndarray,
                  genres: Sequence[Tuple[int, int, float]], genre_names: Dict[int, str]) -> Outward:
    n = len(ids)
    G, tag_ids = _counts(genres, n)
    df = np.bincount(G.indices, minlength=G.shape[1])
    return Outward(ids=ids, owned=owned, sings=sings, genres=G, genres_by=G.tocsc(),
                   totals=np.asarray(G.sum(axis=1)).ravel(),
                   idf=np.log((1 + n) / (1 + df)) + 1,
                   genre_names=[genre_names[t] for t in tag_ids],
                   years=np.full(n, np.nan))


def outward_shortlist(out: Outward, i: int) -> Tuple[np.ndarray, np.ndarray]:
    """The OUTWARD_FROM candidates sharing most genres with a seed (weighted
    Jaccard, § 2.4, T1: today's W_TAG formula) and each one's value. An owned
    seed's candidates are the artists not owned; another's, every artist. A
    pair must share a genre: era and language alone would name strangers of
    the same year."""
    idx, val = _row(out.genres, i)
    if not idx.size:
        return np.empty(0, dtype=np.int64), np.empty(0)
    least = np.zeros(len(out.ids))
    by = out.genres_by
    for t, w in zip(idx, val):
        lo, hi = by.indptr[t], by.indptr[t + 1]
        least[by.indices[lo:hi]] += np.minimum(by.data[lo:hi], w)
    j = least / (out.totals[i] + out.totals - least + 1e-12)
    ok = least > 0
    ok[i] = False
    if out.owned[i]:
        ok &= ~out.owned
    short = _top(j, np.flatnonzero(ok), OUTWARD_FROM)
    return short, j[short]


def outward_list(out: Outward, i: int, short: np.ndarray, jaccard: np.ndarray) -> List[Scored]:
    """A seed's outward neighbours, best first, from its shortlist (whose
    years and languages are filled): each signal a z-score within the
    shortlist, the blend's OUTWARD_KEPT best."""
    if not short.size:
        return []
    z = {"genres": (jaccard - jaccard.mean()) / (jaccard.std() + 1e-9)}
    everyone = np.ones(len(short), dtype=bool)
    era = _era_sims(out.years, i)
    if era is not None and (zs := _z(era[short], everyone)) is not None:
        z["era"] = zs
    mine = out.lang_rows.get(i)
    if mine:
        norm = math.sqrt(sum(v * v for v in mine.values()))
        cos = np.full(len(short), np.nan)
        for pos, k in enumerate(short):
            theirs = out.lang_rows.get(int(k))
            if theirs:
                dot = sum(v * theirs.get(lang, 0.0) for lang, v in mine.items())
                cos[pos] = dot / (norm * math.sqrt(sum(v * v for v in theirs.values())))
        if (zs := _z(cos, everyone)) is not None:
            z["language"] = zs
    score = _blend(z, W_OUTWARD, len(short))
    rows = []
    for pos in _top(score, np.arange(len(short)), OUTWARD_KEPT):
        k = int(short[pos])
        parts = [(W_OUTWARD[name] * zs[pos], name) for name, zs in z.items() if not np.isnan(zs[pos])]
        reason, detail = _reason(parts, lambda r: _outward_line(out, r, i, k))
        rows.append((k, float(score[pos]), reason, detail))
    return rows


def _outward_line(out: Outward, reason: str, i: int, k: int) -> Optional[List[str]]:
    if reason == "genres":
        a_idx, a_val = _row(out.genres, i)
        b_idx, b_val = _row(out.genres, k)
        # by the smaller share of each one's votes, a rare genre ahead
        cols = _shared(a_idx, a_val / out.totals[i] * out.idf[a_idx], b_idx, b_val / out.totals[k] * out.idf[b_idx],
                       np.ones(len(out.genre_names), dtype=bool))
        return [out.genre_names[c] for c in cols] or None
    if reason == "era":
        return _era_line(out.years, i, k)
    if reason == "language":
        mine, theirs = out.lang_rows.get(i) or {}, out.lang_rows.get(k) or {}
        if not (out.sings[i] and out.sings[k]):
            return None
        a, b = sum(mine.values()), sum(theirs.values())
        both = {lang: min(v / a, theirs[lang] / b) for lang, v in mine.items() if lang in theirs}
        if not both:
            return None
        name = LANGUAGE_NAMES.get(min(both, key=lambda lang: (-both[lang], lang)))
        return [name] if name else None
    raise ValueError(reason)


# ── the node's data, read in one snapshot ───────────────────────────────────

# An artist's MusicBrainz rows: through every MBID it holds, whatever the
# binding's confidence (leaving an owned artist's `phantom` ones out cost the
# library side 0.009 nDCG on the research's sample: they are most of what
# binds a small artist), never MusicBrainz's special-purpose artists (Various
# Artists' "profile" is every compilation there is). A name that conflates
# namesakes has a profile mixed of them; its pages show no list of ours.
# `kin_nobody`: the rows that are no artist — one bound to a special-purpose
# MBID, or holding the id the identity rule gives one of their names (a
# compilation's tracks filed under "Various Artists"): nobody's neighbour and
# nobody's link, on either side.
_NOBODY_SQL = """CREATE TEMP TABLE kin_nobody ON COMMIT DROP AS
                  SELECT artist_id FROM artist_mbids WHERE mbid = ANY(%(special)s::uuid[])
                  UNION
                  SELECT id FROM artists WHERE id = ANY(%(named)s::uuid[])"""
_SPACES_SQL = (
    f"CREATE TEMP TABLE kin_owned ON COMMIT DROP AS SELECT o.artist_id FROM ({ARTIST_OWNED_SET}) o",
    "CREATE UNIQUE INDEX ON kin_owned (artist_id)",
    "ANALYZE kin_owned",
    # the library side's artists: the owned ones that are somebody
    """CREATE TEMP TABLE kin_library ON COMMIT DROP AS
       SELECT artist_id FROM kin_owned EXCEPT SELECT artist_id FROM kin_nobody""",
    "CREATE UNIQUE INDEX ON kin_library (artist_id)",
    "ANALYZE kin_library",
    """CREATE TEMP TABLE kin_mb ON COMMIT DROP AS
       SELECT DISTINCT am.artist_id, ma.id AS mb
         FROM artist_mbids am
         JOIN mb_artist ma ON ma.gid = am.mbid
        WHERE am.mbid <> ALL(%(special)s::uuid[])
          AND am.artist_id NOT IN (SELECT artist_id FROM kin_nobody)""",
    "CREATE INDEX ON kin_mb (artist_id)",
    "CREATE INDEX ON kin_mb (mb)",
    "ANALYZE kin_mb",
)

# The analysed tracks and the artist each is primarily by ...
_TRACKS_FROM = """FROM embeddings e
  JOIN track_artists ta ON ta.track_id = e.track_id AND ta.role = 'primary'"""
# ... and those of the library side: every analysed track of an OWNED artist,
# on a file or not. A stream once heard or a peer's analysis of an owned
# artist's track is that artist's sound as this node knows it — an artist
# owned through a guest spot is often known by nothing else (on the master's
# copy Anita Baker: 23 analysed tracks, none on a file, and Sade's neighbour
# by them) — so it is an input, and its arrival a round. A track of an artist
# nobody owns is no part of the library's sound and moves nothing.
_LIBRARY_TRACKS_FROM = _TRACKS_FROM + """
  JOIN kin_library o ON o.artist_id = ta.artist_id"""

_LIBRARY_ARTISTS_SQL = f"""
SELECT x.artist_id::text AS id, x.n, (a.is_vocalist = 'vocal') AS sings
  FROM (SELECT ta.artist_id, count(DISTINCT e.track_id) AS n
          {_LIBRARY_TRACKS_FROM}
         GROUP BY ta.artist_id) x
  JOIN artists a ON a.id = x.artist_id
 ORDER BY x.artist_id"""

_OUTWARD_ARTISTS_SQL = """
SELECT a.id::text AS id, (o.artist_id IS NOT NULL) AS owned, (a.is_vocalist = 'vocal') AS sings
  FROM artists a
  LEFT JOIN kin_owned o ON o.artist_id = a.id
 WHERE a.id IN (SELECT artist_id FROM kin_mb)
 ORDER BY a.id"""

# The artists a MusicBrainz profile is read for: `kin_for` (artist_id). The
# tags of an artist's groups, each group once (`kin_groups`, which load_facts
# made of every artist in the same transaction).
_TAGS_SQL = """
SELECT g.artist_id::text AS id, rgt.tag, sum(rgt.count)::float8 AS n
  FROM kin_for w
  JOIN kin_groups g ON g.artist_id = w.artist_id
  JOIN mb_release_group_tag rgt ON rgt.release_group = g.rg
 WHERE rgt.count > 0
 GROUP BY g.artist_id, rgt.tag"""

_GENRE_TAGS_SQL = """
SELECT t.id, min(g.name) AS name FROM mb_tag t JOIN mb_genre g ON lower(g.name) = lower(t.name)
 WHERE t.id = ANY(%(tags)s) GROUP BY t.id"""

_GENRES_SQL = """
SELECT k.artist_id::text AS id, at.tag, sum(at.count)::float8 AS n
  FROM kin_mb k
  JOIN mb_artist_tag at ON at.artist = k.mb
 WHERE at.count > 0
   AND at.tag IN (SELECT t.id FROM mb_tag t JOIN mb_genre g ON lower(g.name) = lower(t.name))
 GROUP BY k.artist_id, at.tag"""

_LANGS_SQL = """
SELECT k.artist_id::text AS id, r.language, count(DISTINCT r.id)::float8 AS n
  FROM kin_for w
  JOIN kin_mb k ON k.artist_id = w.artist_id
  JOIN mb_artist_credit_name acn ON acn.artist = k.mb
  JOIN mb_release r ON r.artist_credit = acn.artist_credit
 WHERE r.language IS NOT NULL
 GROUP BY k.artist_id, r.language"""

# An artist's year (§ 2.4, E1): the median first-release year of its studio
# albums — the groups of primary type Album with no secondary type whose
# credit names it — else of every group, else the year it began. The
# research's 09_mb_artists.sql took every group: reissues, live sets and
# compilations then date Led Zeppelin to 2001 and Dinah Washington to 1994,
# and "same era" named the wrong decade (the albums' median: 1979, 1961; on
# the research's sample the change is within its interval, -0.003).
# `kin_groups` is a table of its own, analysed, so that a round's million
# groups are dated by three sequential reads and a page's few hundred by
# index (one statement with the groups in a CTE took the index for both: 39 s
# against 16 on the master's size).
_GROUPS_SQL = (
    "DROP TABLE IF EXISTS kin_groups",
    """CREATE TEMP TABLE kin_groups ON COMMIT DROP AS
       SELECT DISTINCT k.artist_id, rg.id AS rg,
              (rg.type = 1 AND NOT EXISTS (SELECT 1 FROM mb_release_group_secondary_type_join j
                                            WHERE j.release_group = rg.id)) AS studio
         FROM kin_for w
         JOIN kin_mb k ON k.artist_id = w.artist_id
         JOIN mb_artist_credit_name acn ON acn.artist = k.mb
         JOIN mb_release_group rg ON rg.artist_credit = acn.artist_credit""",
    "ANALYZE kin_groups",
)
_YEARS_SQL = """
WITH dated AS (
    SELECT r.release_group AS rg, min(d.date_year) AS y
      FROM (SELECT DISTINCT rg FROM kin_groups) g
      JOIN mb_release r ON r.release_group = g.rg
      JOIN (SELECT release, date_year FROM mb_release_country
            UNION ALL
            SELECT release, date_year FROM mb_release_unknown_country) d ON d.release = r.id
     WHERE d.date_year IS NOT NULL
     GROUP BY r.release_group),
era AS (
    SELECT g.artist_id,
           coalesce(percentile_disc(0.5) WITHIN GROUP (ORDER BY d.y) FILTER (WHERE g.studio),
                    percentile_disc(0.5) WITHIN GROUP (ORDER BY d.y)) AS y
      FROM kin_groups g JOIN dated d ON d.rg = g.rg
     GROUP BY g.artist_id),
began AS (
    SELECT k.artist_id, min(ma.begin_date_year) AS y
      FROM kin_for w
      JOIN kin_mb k ON k.artist_id = w.artist_id
      JOIN mb_artist ma ON ma.id = k.mb
     GROUP BY k.artist_id)
SELECT b.artist_id::text AS id, coalesce(e.y, b.y) AS y
  FROM began b LEFT JOIN era e ON e.artist_id = b.artist_id
 WHERE coalesce(e.y, b.y) IS NOT NULL"""

# § 2.4, Z1, over the moods alone: the research's profile also held the
# vocal and dance pairs, which change nothing measurable (-0.001) and are no
# moods.
_MOODS_SQL = f"""
SELECT ta.artist_id::text AS id, zl.key, avg(zs.score) AS v
  FROM zero_shot_scores zs
  JOIN zero_shot_labels zl ON zl.id = zs.label_id AND zl.label_set = 'moods'
  JOIN (SELECT e.id, ta.artist_id {_LIBRARY_TRACKS_FROM}) ta ON ta.id = zs.embedding_id
 GROUP BY ta.artist_id, zl.key"""

_INSTRUMENTS_SQL = f"""
SELECT ta.artist_id::text AS id, lower(j.key) AS label, sum(j.value::float8) AS total,
       count(*) FILTER (WHERE j.value::float8 >=
                              coalesce((%(thresholds)s::jsonb ->> lower(j.key))::float8, %(threshold)s)) AS shown
  FROM track_instruments ti
  JOIN (SELECT e.track_id, ta.artist_id {_LIBRARY_TRACKS_FROM}) ta ON ta.track_id = ti.track_id
 CROSS JOIN LATERAL jsonb_each_text(ti.instruments) j
 GROUP BY ta.artist_id, lower(j.key)"""

_INSTRUMENT_ROWS_SQL = f"""
SELECT ta.artist_id::text AS id, count(*) AS n
  FROM track_instruments ti
  JOIN (SELECT e.track_id, ta.artist_id {_LIBRARY_TRACKS_FROM}) ta ON ta.track_id = ti.track_id
 GROUP BY ta.artist_id"""


class _VectorSink:
    """COPY's binary stream of (artist uuid, embedding id, vector) tuples,
    parsed as it arrives into arrays made once: the track means are never
    held twice."""

    _HEADER = 19    # the signature, the flags, an empty header extension

    def __init__(self, rows: int) -> None:
        self.rows, self.read = rows, 0
        self.artists = np.empty((rows, 16), dtype=np.uint8)
        self.tracks = np.empty(rows, dtype=np.int64)
        self.T: Optional[np.ndarray] = None
        self._buf = bytearray()
        self._header = True
        self._tuple: Optional[np.dtype] = None

    def write(self, data: bytes) -> int:
        self._buf += data
        if self._header:
            if len(self._buf) < self._HEADER:
                return len(data)
            del self._buf[:self._HEADER]
            self._header = False
        if self._tuple is None:
            if len(self._buf) < 38:
                return len(data)
            # a tuple: its field count; the uuid's length and bytes; the
            # int4's; the vector's length, dimension, a spare word and its
            # float4s
            dim = int.from_bytes(self._buf[34:36], "big")
            self._tuple = np.dtype([("fields", ">i2"), ("id_len", ">i4"), ("id", np.uint8, (16,)),
                                    ("e_len", ">i4"), ("e", ">i4"),
                                    ("v_len", ">i4"), ("dim", ">i2"), ("spare", ">i2"), ("v", ">f4", (dim,))])
            self.T = np.empty((self.rows, dim), dtype=np.float32)
        whole = min(len(self._buf) // self._tuple.itemsize, self.rows - self.read)
        if whole:
            size = whole * self._tuple.itemsize
            block = np.frombuffer(bytes(self._buf[:size]), dtype=self._tuple)
            self.artists[self.read:self.read + whole] = block["id"]
            self.tracks[self.read:self.read + whole] = block["e"]
            self.T[self.read:self.read + whole] = block["v"]
            self.read += whole
            del self._buf[:size]
        return len(data)


def _temp_for(cur, ids: Optional[Iterable[str]]) -> None:
    """`kin_for`: the artists the next MusicBrainz profile reads are for
    (None: every artist with MusicBrainz rows)."""
    from psycopg2.extras import execute_values
    cur.execute("DROP TABLE IF EXISTS kin_for")
    cur.execute("CREATE TEMP TABLE kin_for (artist_id uuid PRIMARY KEY) ON COMMIT DROP")
    if ids is None:
        cur.execute("INSERT INTO kin_for (artist_id) SELECT DISTINCT artist_id FROM kin_mb")
    else:
        execute_values(cur, "INSERT INTO kin_for (artist_id) VALUES %s", [(i,) for i in ids], page_size=500)
    cur.execute("ANALYZE kin_for")


# The names of MusicBrainz's special-purpose artists
# (canon.positional.SPECIAL_PURPOSE_ARTISTS, the same list by MBID).
_NOBODY_NAMES = ("Various Artists", "[anonymous]", "[data]", "[dialogue]", "[no artist]", "[traditional]",
                 "[unknown]")


def _spaces(cur, nobody_only: bool = False) -> None:
    """The round's temp tables: `kin_nobody` alone for the sittings, whose
    one statement reads no profile."""
    from canon.positional import SPECIAL_PURPOSE_ARTISTS
    from uuid_utils import artist_uuid
    params = {"special": list(SPECIAL_PURPOSE_ARTISTS), "named": [str(artist_uuid(n)) for n in _NOBODY_NAMES]}
    cur.execute(_NOBODY_SQL, params)
    if not nobody_only:
        for sql in _SPACES_SQL:
            cur.execute(sql, params)


@dataclass
class Facts:
    """What MusicBrainz says of an artist that both sides read: its year,
    and its releases counted by language."""
    years: Dict[str, float]
    langs: Dict[str, Dict[int, float]]


def load_facts(cur, ids: Optional[Iterable[str]] = None) -> Facts:
    """The facts of `ids` (None: of every artist with MusicBrainz rows;
    `_spaces` made). Read once a round: the years are its dearest read."""
    _temp_for(cur, ids)
    for sql in _GROUPS_SQL:
        cur.execute(sql)
    cur.execute(_YEARS_SQL)
    years = {r["id"]: float(r["y"]) for r in cur.fetchall()}
    cur.execute(_LANGS_SQL)
    langs: Dict[str, Dict[int, float]] = {}
    for r in cur.fetchall():
        langs.setdefault(r["id"], {})[r["language"]] = r["n"]
    return Facts(years, langs)


def load_library(cur, facts: Optional[Facts]) -> tuple:
    """The library side's rows as the transaction's snapshot holds them
    (`_spaces` made; `facts` every artist's from load_facts, or None to read
    the library's own): what build_library takes. Read here and built after
    the transaction's end — the vote graph is a minute and more of
    arithmetic on a small machine, and a snapshot held open through it holds
    every table it read against a TRUNCATE or a load's DDL."""
    from ensemble_instruments import DEFAULT_THRESHOLD, INSTRUMENT_THRESHOLDS
    from psycopg2.extras import Json
    cur.execute(_LIBRARY_ARTISTS_SQL)
    artists = cur.fetchall()
    ids = [r["id"] for r in artists]
    index = {a: i for i, a in enumerate(ids)}
    if facts is None:
        facts = load_facts(cur, ids)

    cur.execute(f"SELECT count(*) AS n {_LIBRARY_TRACKS_FROM}")
    sink = _VectorSink(cur.fetchone()["n"])
    cur.copy_expert(f"COPY (SELECT ta.artist_id, e.id, e.vector {_LIBRARY_TRACKS_FROM} ORDER BY e.id, ta.artist_id) "
                    "TO STDOUT (FORMAT binary)", sink)
    if sink.read != sink.rows:
        raise RuntimeError(f"artist kin: {sink.read} track means read of {sink.rows}")
    T = sink.T if sink.T is not None else np.empty((0, 1), dtype=np.float32)
    art = np.array([index[str(uuid.UUID(bytes=row.tobytes()))] for row in sink.artists], dtype=np.int64)
    track = sink.tracks
    del sink

    _temp_for(cur, ids)
    cur.execute(_TAGS_SQL)
    tags = [(index[r["id"]], r["tag"], r["n"]) for r in cur.fetchall()]
    cur.execute(_GENRE_TAGS_SQL, {"tags": sorted({t for _, t, _ in tags})})
    tag_genres = {r["id"]: r["name"] for r in cur.fetchall()}
    langs = [(i, lang, n) for i, a in enumerate(ids) for lang, n in facts.langs.get(a, {}).items()]
    years = np.array([facts.years.get(a, np.nan) for a in ids])

    cur.execute(_MOODS_SQL)
    moods = [(index[r["id"]], r["key"], r["v"]) for r in cur.fetchall()]
    cur.execute(_INSTRUMENT_ROWS_SQL)
    instrument_rows = {index[r["id"]]: r["n"] for r in cur.fetchall()}
    cur.execute(_INSTRUMENTS_SQL, {"thresholds": Json(INSTRUMENT_THRESHOLDS), "threshold": DEFAULT_THRESHOLD})
    instruments = [(index[r["id"]], r["label"], r["total"], r["shown"]) for r in cur.fetchall()]

    return (ids, np.array([r["n"] for r in artists], dtype=np.int64),
            np.array([r["sings"] for r in artists], dtype=bool), T, art, track,
            tags, tag_genres, langs, years, moods, instruments, instrument_rows)


def load_outward(cur) -> tuple:
    """The outward side's artists and genres (`_spaces` made): what
    build_outward takes; its years and languages come with `give_facts`."""
    cur.execute(_OUTWARD_ARTISTS_SQL)
    artists = cur.fetchall()
    ids = [r["id"] for r in artists]
    index = {a: i for i, a in enumerate(ids)}
    cur.execute(_GENRES_SQL)
    genres = [(index[r["id"]], r["tag"], r["n"]) for r in cur.fetchall()]
    cur.execute(_GENRE_TAGS_SQL, {"tags": sorted({t for _, t, _ in genres})})
    return (ids, np.array([r["owned"] for r in artists], dtype=bool),
            np.array([r["sings"] for r in artists], dtype=bool),
            genres, {r["id"]: r["name"] for r in cur.fetchall()})


def give_facts(out: Outward, facts: Facts) -> None:
    """The years and release languages of the artists `facts` holds."""
    for i, a in enumerate(out.ids):
        if a in facts.years:
            out.years[i] = facts.years[a]
        if a in facts.langs:
            out.lang_rows[i] = facts.langs[a]


# ── what is current: the marks ──────────────────────────────────────────────

def _digest(sql: str) -> str:
    return f"coalesce(({sql}), '')"


# Each input of the table as a digest of its own, read in one statement. An
# input is what a part's rows are computed from, and no more (KIN-IDLE-1,
# 2026-12-12): a whole-table digest moved with every MBID the phantom canon
# bound for an artist nobody owns and computed every library list again,
# minutes of a small machine's pause in every background cycle.
_INPUTS = {
    # the library's analysed tracks — an OWNED artist's (an embedding, when it
    # was written, its track's primary artists: a merge that moves a track
    # moves it). An analysis of a track by an artist nobody owns (a stream's,
    # a peer's) is no input.
    "analysis": f"""SELECT md5(string_agg(e.id || ':' || extract(epoch FROM e.updated_at) || ':' || ta.artist_id,
                                          ',' ORDER BY e.id, ta.artist_id))
                      {_TRACKS_FROM} JOIN owned o ON o.artist_id = ta.artist_id""",
    "instruments": f"""SELECT count(*) || ':' || coalesce(max(ti.updated_at)::text, '')
                         FROM track_instruments ti
                        WHERE ti.track_id IN (SELECT e.track_id {_TRACKS_FROM}
                                                JOIN owned o ON o.artist_id = ta.artist_id)""",
    "labels": """SELECT md5(string_agg(id || ':' || key || ':' || label_set || ':' || md5(prompt) || ':'
                                       || md5(vector::text), ',' ORDER BY id)) FROM zero_shot_labels""",
    # Whether an artist NOT owned sings is left out on purpose: it decides only
    # if a line may say "sung in" of it, and a bio that arrives for one opened
    # page is no reason to compute every seed again — the line follows at the
    # next round another input asks for.
    "singers": """SELECT md5(string_agg(a.id::text, ',' ORDER BY a.id)) FROM artists a
                    JOIN owned o ON o.artist_id = a.id WHERE a.is_vocalist = 'vocal'""",
    # the owned artists' MBIDs (the library side's MusicBrainz profiles, and
    # which owned rows are nobody), and every MBID (who the outward side and
    # the credits know). Who is owned is in no part as a set: an owned artist
    # with no analysis and no MBID is a seed of its own and nobody's input.
    "owned_mbids": """SELECT md5(string_agg(am.mbid || ':' || am.artist_id, ',' ORDER BY am.mbid))
                        FROM artist_mbids am JOIN owned o ON o.artist_id = am.artist_id""",
    "mbids": "SELECT md5(string_agg(mbid || ':' || artist_id, ',' ORDER BY mbid)) FROM artist_mbids",
    "nobody": """SELECT md5(string_agg(artist_id::text, ',' ORDER BY artist_id)) FROM artist_mbids
                  WHERE mbid = ANY(%(special)s::uuid[])""",
    # the vocabulary that says which tags are genres: asked of MusicBrainz
    # after a load, in no dump and no slice, so in no version of theirs
    "genre_names": "SELECT md5(string_agg(name, ',' ORDER BY name)) FROM mb_genre",
    "musicbrainz": "SELECT v FROM mb",
    # MusicBrainz's rows as the library side reads them: the owned artists'
    # own, their credits, the groups and releases on those (a year, a
    # language), the groups' secondary types, countries and tags. A dump's
    # rows are its version's (a dump node takes no slices); a node with no
    # dump holds only slices, whose rows are never updated (ON CONFLICT DO
    # NOTHING) and go only all at once (delete_dump), so each table's count
    # and id sum say what it holds of these. A slice for an artist nobody
    # owns moves the outward side and the links, never this.
    "owned_musicbrainz": """
        SELECT CASE WHEN d.v <> '' THEN d.v ELSE (
            WITH a AS (SELECT DISTINCT ma.id, ma.begin_date_year FROM artist_mbids am
                         JOIN owned o ON o.artist_id = am.artist_id
                         JOIN mb_artist ma ON ma.gid = am.mbid),
                 c AS (SELECT DISTINCT artist_credit FROM mb_artist_credit_name
                        WHERE artist IN (SELECT id FROM a)),
                 g AS (SELECT id FROM mb_release_group WHERE artist_credit IN (SELECT artist_credit FROM c)),
                 r AS (SELECT id FROM mb_release WHERE release_group IN (SELECT id FROM g)
                                                    OR artist_credit IN (SELECT artist_credit FROM c))
            SELECT concat_ws('|',
                (SELECT count(*) || ':' || coalesce(sum(id), 0) || ':' || coalesce(sum(begin_date_year), 0) FROM a),
                (SELECT count(*) || ':' || coalesce(sum(artist_credit), 0) FROM c),
                (SELECT count(*) || ':' || coalesce(sum(id), 0) FROM g),
                (SELECT count(*) || ':' || coalesce(sum(secondary_type), 0)
                   FROM mb_release_group_secondary_type_join WHERE release_group IN (SELECT id FROM g)),
                (SELECT count(*) || ':' || coalesce(sum(id), 0) FROM r),
                (SELECT count(*) || ':' || coalesce(sum(country), 0)
                   FROM mb_release_country WHERE release IN (SELECT id FROM r)),
                (SELECT count(*) FROM mb_release_unknown_country WHERE release IN (SELECT id FROM r)),
                (SELECT count(*) || ':' || coalesce(sum(t.id), 0)
                   FROM mb_release_group_tag rgt JOIN mb_tag t ON t.id = rgt.tag
                  WHERE rgt.release_group IN (SELECT id FROM g)))) END
          FROM (SELECT coalesce((SELECT value::text FROM user_settings
                                  WHERE key = 'musicbrainz.db_version'), '') AS v) d""",
    "file_credits": """SELECT md5(string_agg(f.track_id || ':' || ta.role || ':' || ta.artist_id, ','
                                             ORDER BY f.track_id, ta.role, ta.artist_id))
                         FROM (SELECT DISTINCT track_id FROM owned_files) f
                         JOIN track_artists ta ON ta.track_id = f.track_id""",
    # Left to the next move of any input of the links: a composer's first
    # track as a performer where no file of it is owned, a compound credit
    # renamed. A composer's credit with its track's performers: the links
    # read both.
    "composers": """SELECT md5(string_agg(tc.track_id || ':' || tc.artist_id || ':' || coalesce(p.artist_id::text, ''),
                                          ',' ORDER BY tc.track_id, tc.artist_id, p.artist_id))
                      FROM track_credits tc
                      LEFT JOIN track_artists p ON p.track_id = tc.track_id AND p.role = 'primary'
                     WHERE tc.role = 'composer'""",
    # an album's credits of its current group, the ones the link reads (a
    # former group's wait for MusicBrainz's answer, read by nobody)
    "album_credits": """SELECT md5(string_agg(x.album_id || ':' || x.position || ':' || x.release_group || ':'
                                              || coalesce(x.artist_id::text, '') || ':' || x.join_phrase, ','
                                              ORDER BY x.album_id, x.position))
                          FROM album_credits x
                          JOIN albums al ON al.id = x.album_id AND al.musicbrainz_id = x.release_group""",
    "compounds": """SELECT md5(string_agg(compound_artist_id || ':' || member_artist_id, ','
                                          ORDER BY compound_artist_id, member_artist_id)) FROM artist_members""",
    "members": """SELECT md5(string_agg(group_mbid || ':' || member_mbid, ',' ORDER BY group_mbid, member_mbid))
                    FROM mbws_artist_members""",
    # the owner's own listens as the sittings read them (their times, their
    # tracks' primary artists), and the radio and mix sessions that take
    # listens out of them, once archived — by the spans each was the live
    # queue (B-503: a session a Play from Listening history went on with was
    # more than once, the last span open while it plays again)
    "listens": """SELECT md5(string_agg(lh.id || ':' || extract(epoch FROM lh.started_at) || ':'
                                        || coalesce(extract(epoch FROM lh.ended_at)::text, '') || ':' || ta.artist_id,
                                        ',' ORDER BY lh.id, ta.artist_id))
                    FROM listening_history lh
                    JOIN track_artists ta ON ta.track_id = lh.track_id AND ta.role = 'primary'
                   WHERE lh.source = 'sautium' AND lh.completed AND NOT lh.skipped""",
    "sessions": f"""SELECT md5(string_agg(ls.id || ':' || {live_spans('ls')}::text, ',' ORDER BY ls.id))
                      FROM listening_sessions ls
                     WHERE ls.origin IN ('radio', 'mix') AND ls.source = 'sautium'
                       AND (ls.ended_at IS NOT NULL OR ls.live_spans IS NOT NULL)""",
}

# The table's four parts, each a mark of its own on every seed and the
# inputs it is a function of besides the formula. A part is a whole-pool
# function (the library's z-scores are over the owned pool, the outward
# genre idf over every artist with MusicBrainz rows, a sitting's
# expectation over all of them): an input that moved computes the part for
# every seed, and a seed whose mark is still the part's — new, asked, or
# left by a round the music cut — is computed alone.
PARTS = {
    "library": ("analysis", "instruments", "labels", "singers", "owned_mbids", "genre_names", "owned_musicbrainz"),
    "outward": ("mbids", "owned_mbids", "singers", "genre_names", "musicbrainz"),
    "links": ("file_credits", "composers", "album_credits", "compounds", "members", "mbids", "musicbrainz"),
    "sittings": ("listens", "sessions", "nobody"),
}


def _read_inputs(cur, parts: Iterable[str] = PARTS) -> Dict[str, str]:
    """The digests of the inputs of `parts`, and the formula's."""
    import mb_backend
    from canon.positional import SPECIAL_PURPOSE_ARTISTS
    names = sorted({name for part in parts for name in PARTS[part]})
    cur.execute(f"WITH mb AS ({mb_backend.MB_DATA_MARK_SQL}), owned AS MATERIALIZED ({ARTIST_OWNED_SET}) SELECT "
                + ", ".join(f"{_digest(_INPUTS[name])} AS {name}" for name in names),
                {"special": list(SPECIAL_PURPOSE_ARTISTS)})
    return {"formula": _formula(), **cur.fetchone()}


def _marks(inputs: Dict[str, str], parts: Iterable[str] = PARTS) -> Dict[str, bytes]:
    import hashlib
    return {part: hashlib.md5("|".join(inputs[name] for name in ("formula",) + PARTS[part]).encode()).digest()
            for part in parts}


# ── the writes ──────────────────────────────────────────────────────────────

# The seeds are the owned artists and the not-owned ones a person asked for
# by opening their page. One that is neither any more leaves with its rows.
_SYNC_SEEDS_SQL = (
    f"""INSERT INTO artist_kin_seeds (artist_id)
        SELECT o.artist_id FROM ({ARTIST_OWNED_SET}) o
        ON CONFLICT (artist_id) DO NOTHING""",
    f"""WITH gone AS (
            DELETE FROM artist_kin_seeds s
             WHERE NOT s.asked
               AND NOT EXISTS (SELECT 1 FROM ({ARTIST_OWNED_SET}) o WHERE o.artist_id = s.artist_id)
            RETURNING s.artist_id)
        DELETE FROM artist_kin k USING gone g WHERE k.artist_id = g.artist_id""",
)


def _alone(cur) -> None:
    """The rest of this transaction writes the rows alone (a page's ask
    claims its seed in one statement of its own, outside it), and no artist
    is merged or deleted under it: the derives' lock (credits.lock_credits),
    which every merge and every sweep of artists holds. A write here
    deletes a seed's rows and inserts others, whose foreign keys wait for a
    merge that is deleting the artist while its cascade waits for this
    write — one of the two would be aborted, and it could be the merge.
    Taken after the reads, before the first row is touched."""
    from credits import CREDITS_LOCK_KEY
    cur.execute("SELECT pg_advisory_xact_lock(%s)", (CREDITS_LOCK_KEY,))


_NEW_ROWS_DDL = """CREATE TEMP TABLE kin_new (
    artist_id uuid, kin_artist_id uuid, reason artist_kin_reason, side artist_kin_side,
    score real, position smallint, detail text[]) ON COMMIT DROP"""

# A seed's scored rows of the sides computed become the computed ones: what
# is no longer a row goes, what differs is rewritten, what is the same is
# not touched. An artist merged away since the snapshot is in no row (the
# join). A pair holds one scored row (uq_artist_kin_scored), and the two
# sides' lists never share an artist (the library's are owned, an owned
# seed's outward ones are not, and a seed not owned has no library list): a
# row of the other side naming a new row's artist is one an ownership that
# changed left, whose side is due too, and it goes.
_REPLACE_SCORED_SQL = (
    """DELETE FROM artist_kin k
        WHERE k.artist_id = ANY(%(seeds)s::uuid[]) AND k.side = ANY(%(sides)s::artist_kin_side[])
          AND NOT EXISTS (SELECT 1 FROM kin_new n
                           WHERE n.artist_id = k.artist_id AND n.kin_artist_id = k.kin_artist_id
                             AND n.reason = k.reason)""",
    """DELETE FROM artist_kin k USING kin_new n
        WHERE k.artist_id = n.artist_id AND k.kin_artist_id = n.kin_artist_id AND k.side <> n.side""",
    """INSERT INTO artist_kin (artist_id, kin_artist_id, reason, side, score, position, detail)
       SELECT n.artist_id, n.kin_artist_id, n.reason, n.side, n.score, n.position, n.detail
         FROM kin_new n
         JOIN artists a ON a.id = n.artist_id
         JOIN artists b ON b.id = n.kin_artist_id
           ON CONFLICT (artist_id, kin_artist_id, reason) DO UPDATE
          SET side = EXCLUDED.side, score = EXCLUDED.score, position = EXCLUDED.position,
              detail = EXCLUDED.detail
        WHERE (artist_kin.side, artist_kin.score, artist_kin.position, artist_kin.detail)
              IS DISTINCT FROM (EXCLUDED.side, EXCLUDED.score, EXCLUDED.position, EXCLUDED.detail)""",
)

# A part's mark on the seeds it was computed for (the column is a part's
# name, never a caller's text)
_STAMP_SQL = """INSERT INTO artist_kin_seeds (artist_id, {part}_mark, computed_at)
                SELECT a.id, %(mark)s, now() FROM artists a WHERE a.id = ANY(%(seeds)s::uuid[])
                    ON CONFLICT (artist_id) DO UPDATE SET {part}_mark = EXCLUDED.{part}_mark, computed_at = now()"""


def _write_scored(seeds: List[str], rows: list, marks: Dict[str, bytes]) -> None:
    """`rows`: (seed, neighbour, reason, side, score, position, detail) of
    the sides `marks` names, each stamped with its mark."""
    from db_pool import transaction
    from psycopg2.extras import execute_values
    with transaction() as cur:
        cur.execute(_NEW_ROWS_DDL)
        execute_values(cur, "INSERT INTO kin_new VALUES %s", rows,
                       template="(%s::uuid, %s::uuid, %s, %s, %s, %s, %s::text[])", page_size=500)
        _alone(cur)
        for sql in _REPLACE_SCORED_SQL:
            cur.execute(sql, {"seeds": seeds, "sides": list(marks)})
        for side, mark in marks.items():
            cur.execute(_STAMP_SQL.format(part=side), {"seeds": seeds, "mark": mark})


# The edges of each part, each a SELECT of (artist_id, kin_artist_id,
# reason, the times the link is attested there) for the seeds in
# `kin_seeds_now`; kin_mb as _spaces makes it. The links: what credits,
# memberships and composers state.
_LINKS_SQL = (
    # A MusicBrainz credit of two or more names that both artists are in:
    # they recorded together. A credit one of whose join phrases is "/", "vs"
    # or "vs." sets two acts side by side on a split, a mix or a mashup
    # (SIMILAR-OWN-1's 11b_cocredit_collab.sql): it counts against the pair,
    # which is linked where its joint credits are used CREDIT_USES_MIN times
    # and more than its side-by-side ones ("Eric Prydz vs. Floyd", 294 uses,
    # against "Eric Prydz & Pink Floyd", 7).
    """SELECT c.artist_id, c.kin, 'recorded_with'::artist_kin_reason,
              sum(c.ref_count) FILTER (WHERE NOT c.side_by_side)
         FROM (SELECT s.artist_id, kb.artist_id AS kin, ac.id, ac.ref_count,
                      EXISTS (SELECT 1 FROM mb_artist_credit_name x
                               WHERE x.artist_credit = ac.id
                                 AND lower(btrim(x.join_phrase)) IN ('/', 'vs', 'vs.')) AS side_by_side
                 FROM kin_seeds_now s
                 JOIN kin_mb ka ON ka.artist_id = s.artist_id
                 JOIN mb_artist_credit_name a ON a.artist = ka.mb
                 JOIN mb_artist_credit ac ON ac.id = a.artist_credit AND ac.artist_count > 1
                 JOIN mb_artist_credit_name b ON b.artist_credit = ac.id AND b.artist <> a.artist
                 JOIN kin_mb kb ON kb.mb = b.artist AND kb.artist_id <> s.artist_id
                GROUP BY s.artist_id, kb.artist_id, ac.id, ac.ref_count) c
        GROUP BY c.artist_id, c.kin
       HAVING coalesce(sum(c.ref_count) FILTER (WHERE NOT c.side_by_side), 0)
              >= greatest(%(uses)s, 1 + coalesce(sum(c.ref_count) FILTER (WHERE c.side_by_side), 0))""",
    # A featured artist beside a primary one on a file the node owns.
    """SELECT s.artist_id, y.artist_id, 'recorded_with'::artist_kin_reason, count(DISTINCT x.track_id)
         FROM kin_seeds_now s
         JOIN track_artists x ON x.artist_id = s.artist_id
         JOIN track_artists y ON y.track_id = x.track_id AND y.artist_id <> x.artist_id
                             AND y.role IN ('primary', 'featured')
        WHERE x.role IN ('primary', 'featured')
          AND EXISTS (SELECT 1 FROM owned_files f WHERE f.track_id = x.track_id)
        GROUP BY s.artist_id, y.artist_id""",
    # The parts of one compound credit ("A feat. B", artist_members), the
    # same side-by-side rule read off its name.
    r"""SELECT s.artist_id, y.member_artist_id, 'recorded_with'::artist_kin_reason, count(DISTINCT c.id)
         FROM kin_seeds_now s
         JOIN artist_members x ON x.member_artist_id = s.artist_id
         JOIN artist_members y ON y.compound_artist_id = x.compound_artist_id
                              AND y.member_artist_id <> x.member_artist_id
         JOIN artists c ON c.id = x.compound_artist_id
        WHERE c.name !~* '(\s/\s|\mvs\.?(\s|$))'
        GROUP BY s.artist_id, y.member_artist_id""",
    # An owned album MusicBrainz credits to both (album_credits, its
    # current group's credit).
    """SELECT s.artist_id, y.artist_id, 'recorded_with'::artist_kin_reason, count(DISTINCT x.album_id)
         FROM kin_seeds_now s
         JOIN album_credits x ON x.artist_id = s.artist_id
         JOIN albums al ON al.id = x.album_id AND al.musicbrainz_id = x.release_group
         JOIN album_credits y ON y.album_id = x.album_id AND y.release_group = x.release_group
                             AND y.artist_id <> x.artist_id
        WHERE NOT EXISTS (SELECT 1 FROM album_credits j
                           WHERE j.album_id = x.album_id AND j.release_group = x.release_group
                             AND lower(btrim(j.join_phrase)) IN ('/', 'vs', 'vs.'))
        GROUP BY s.artist_id, y.artist_id""",
    # MusicBrainz's "member of band", where the node holds its answers.
    """SELECT s.artist_id, m.artist_id, 'member'::artist_kin_reason, 1
         FROM kin_seeds_now s
         JOIN artist_mbids g ON g.artist_id = s.artist_id
         JOIN mbws_artist_members w ON w.group_mbid = g.mbid
         JOIN artist_mbids m ON m.mbid = w.member_mbid AND m.artist_id <> s.artist_id""",
    """SELECT s.artist_id, g.artist_id, 'member_of'::artist_kin_reason, 1
         FROM kin_seeds_now s
         JOIN artist_mbids m ON m.artist_id = s.artist_id
         JOIN mbws_artist_members w ON w.member_mbid = m.mbid
         JOIN artist_mbids g ON g.mbid = w.group_mbid AND g.artist_id <> s.artist_id""",
    # A track's composer who performs himself (§ 2.4, R3).
    """SELECT s.artist_id, tc.artist_id, 'plays_songs_by'::artist_kin_reason, count(DISTINCT p.track_id)
         FROM kin_seeds_now s
         JOIN track_artists p ON p.artist_id = s.artist_id AND p.role = 'primary'
         JOIN track_credits tc ON tc.track_id = p.track_id AND tc.role = 'composer'
                              AND tc.artist_id <> p.artist_id
        WHERE EXISTS (SELECT 1 FROM track_artists q WHERE q.artist_id = tc.artist_id AND q.role = 'primary')
        GROUP BY s.artist_id, tc.artist_id""",
    """SELECT s.artist_id, p.artist_id, 'songs_played_by'::artist_kin_reason, count(DISTINCT p.track_id)
         FROM kin_seeds_now s
         JOIN track_credits tc ON tc.artist_id = s.artist_id AND tc.role = 'composer'
         JOIN track_artists p ON p.track_id = tc.track_id AND p.role = 'primary'
                             AND p.artist_id <> tc.artist_id
        WHERE EXISTS (SELECT 1 FROM track_artists q WHERE q.artist_id = s.artist_id AND q.role = 'primary')
        GROUP BY s.artist_id, p.artist_id""",
)
_SITTINGS_SQL = (
    # The owner's own listens (never an imported history), split into
    # sittings at a gap between one's end and the next's start; those inside
    # an archived radio or mix session — a span it was the live queue: its
    # start to its end, or the spans of one gone on with (B-503) — left out
    # (the kin arm drew them itself); over
    # the sittings of two to SITTING_MAX_ARTISTS artists, a pair in
    # SITTING_PAIR_MIN of them that meets more often than its artists' own
    # counts give (§ 2.4, P1n).
    """SELECT s.artist_id, p.b, 'played_together'::artist_kin_reason, p.n
         FROM kin_seeds_now s
         JOIN (WITH heard AS (
                   SELECT lh.started_at AS t, coalesce(lh.ended_at, lh.started_at) AS until, ta.artist_id AS a
                     FROM listening_history lh
                     JOIN track_artists ta ON ta.track_id = lh.track_id AND ta.role = 'primary'
                    WHERE lh.source = 'sautium' AND lh.completed AND NOT lh.skipped
                      AND NOT EXISTS (SELECT 1 FROM listening_sessions ls
                                       WHERE ls.origin IN ('radio', 'mix') AND ls.source = 'sautium'
                                         AND (lh.started_at <@ ls.live_spans
                                              OR ls.live_spans IS NULL AND ls.ended_at IS NOT NULL
                                                 AND lh.started_at BETWEEN ls.started_at AND ls.ended_at))),
               gaps AS (
                   SELECT t, a, CASE WHEN t - lag(until) OVER (ORDER BY t) > make_interval(secs => %(gap)s)
                                     THEN 1 ELSE 0 END AS fresh
                     FROM heard),
               sat AS (SELECT DISTINCT sum(fresh) OVER (ORDER BY t) AS sitting, a FROM gaps),
               sized AS (SELECT sitting FROM sat GROUP BY sitting HAVING count(*) BETWEEN 2 AND %(most)s),
               often AS (SELECT a, count(*) AS n FROM sat JOIN sized USING (sitting) GROUP BY a),
               pairs AS (
                   SELECT x.a, y.a AS b, count(*) AS n
                     FROM sat x
                     JOIN sat y ON y.sitting = x.sitting AND y.a <> x.a
                     JOIN sized z ON z.sitting = x.sitting
                    GROUP BY x.a, y.a
                   HAVING count(*) >= %(pair)s)
               SELECT p.a, p.b, p.n
                 FROM pairs p
                 JOIN often oa ON oa.a = p.a
                 JOIN often ob ON ob.a = p.b
                WHERE p.n * (SELECT count(*) FROM sized) > oa.n * ob.n) p ON p.a = s.artist_id""",
)

_EDGES = {"links": (_LINKS_SQL, ["recorded_with", "member", "member_of", "plays_songs_by", "songs_played_by"]),
          "sittings": (_SITTINGS_SQL, ["played_together"])}

_REPLACE_EDGES_SQL = (
    """DELETE FROM artist_kin k USING kin_seeds_now s
        WHERE k.artist_id = s.artist_id AND k.score IS NULL AND k.reason = ANY(%(reasons)s::artist_kin_reason[])
          AND NOT EXISTS (SELECT 1 FROM kin_edges e
                           WHERE e.artist_id = k.artist_id AND e.kin_artist_id = k.kin_artist_id
                             AND e.reason = k.reason)""",
    """INSERT INTO artist_kin (artist_id, kin_artist_id, reason, position)
       SELECT e.artist_id, e.kin_artist_id, e.reason, e.position
         FROM kin_edges e
         JOIN artists a ON a.id = e.artist_id
         JOIN artists b ON b.id = e.kin_artist_id
           ON CONFLICT (artist_id, kin_artist_id, reason) DO UPDATE SET position = EXCLUDED.position
        WHERE artist_kin.position IS DISTINCT FROM EXCLUDED.position""",
    """UPDATE artist_kin_seeds k SET {part}_mark = %(mark)s
          FROM kin_seeds_now s WHERE s.artist_id = k.artist_id AND k.{part}_mark IS DISTINCT FROM %(mark)s""",
)


def _write_edges(cur, part: str, mark: bytes) -> None:
    """The `part` edges ("links" or "sittings") of the seeds in
    `kin_seeds_now`, as a diff (`_spaces` made, in the transaction that read
    them)."""
    statements, reasons = _EDGES[part]
    cur.execute("CREATE TEMP TABLE kin_attested (artist_id uuid, kin_artist_id uuid, reason artist_kin_reason, "
                "n bigint) ON COMMIT DROP")
    params = {"gap": SITTING_GAP_S, "pair": SITTING_PAIR_MIN, "most": SITTING_MAX_ARTISTS,
              "uses": CREDIT_USES_MIN, "kept": LINKS_KEPT, "mark": mark, "reasons": reasons}
    for sql in statements:
        cur.execute(f"INSERT INTO kin_attested {sql}", params)
    # A pair's link of a reason once, whatever says it; a seed's LINKS_KEPT
    # most attested of each reason, in that order
    cur.execute("""CREATE TEMP TABLE kin_edges ON COMMIT DROP AS
                   SELECT artist_id, kin_artist_id, reason, position
                     FROM (SELECT artist_id, kin_artist_id, reason,
                                  row_number() OVER (PARTITION BY artist_id, reason
                                                     ORDER BY sum(n) DESC, kin_artist_id) AS position
                             FROM kin_attested
                            WHERE artist_id NOT IN (SELECT artist_id FROM kin_nobody)
                              AND kin_artist_id NOT IN (SELECT artist_id FROM kin_nobody)
                            GROUP BY artist_id, kin_artist_id, reason) e
                    WHERE position <= %(kept)s""", params)
    _alone(cur)
    for sql in _REPLACE_EDGES_SQL:
        cur.execute(sql.format(part=part), params)


# ── a round ─────────────────────────────────────────────────────────────────

_SIDES = ("library", "outward")


@dataclass
class Round:
    """What a round did: the seeds it computed in each part; the inputs it
    read and those of them that moved since the round it was told of (None
    when it was told of none); whether it ended at a seam for the music or
    the hours (the rest is the next round's)."""
    computed: Dict[str, int] = field(default_factory=lambda: dict.fromkeys(PARTS, 0))
    inputs: Dict[str, str] = field(default_factory=dict)
    moved: Optional[List[str]] = None
    held: bool = False

    def said(self) -> Optional[str]:
        """The log's line, None when nothing was computed."""
        parts = [f"{part} {n}" for part, n in self.computed.items() if n]
        if not parts:
            return None
        why = ("their marks are not the current ones" if self.moved is None
               else f"moved: {', '.join(self.moved)}" if self.moved
               else "seeds new, asked or left by a round cut short")
        return (f"artist kin: {', '.join(parts)} seed(s) computed ({why})"
                + ("; held, the rest follows" if self.held else ""))


def _library_rows(seed: str, lib: Library, index: Dict[str, int]) -> list:
    i = index.get(seed)
    if i is None:
        return []
    return [(seed, lib.ids[k], reason, "library", round(score, 3), position, detail)
            for position, (k, score, reason, detail) in enumerate(library_list(lib, i), start=1)]


def _outward_rows(seed: str, out: Outward, index: Dict[str, int]) -> list:
    j = index.get(seed)
    if j is None:
        return []
    return [(seed, out.ids[k], reason, "outward", round(score, 3), position, detail)
            for position, (k, score, reason, detail)
            in enumerate(outward_list(out, j, *outward_shortlist(out, j)), start=1)]


def _snapshot():
    """A cursor whose every read sees one state of the database: the track
    count sizes the arrays the track means are then copied into."""
    from contextlib import contextmanager
    from db_pool import transaction
    from psycopg2.extras import RealDictCursor

    @contextmanager
    def cursor():
        with transaction(RealDictCursor) as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            yield cur
    return cursor()


def _stale(cur, part: str, mark: bytes) -> List[str]:
    cur.execute(f"""SELECT artist_id::text AS id FROM artist_kin_seeds
                     WHERE {part}_mark IS DISTINCT FROM %(mark)s ORDER BY artist_id""", {"mark": mark})
    return [r["id"] for r in cur.fetchall()]


def run_round(force: bool = False, ends=lambda: False, since: Optional[Dict[str, str]] = None) -> Round:
    """Bring the table to the node's data: the seeds are those owned or
    asked for; in each part (PARTS), the seeds whose mark is not the part's
    current one get it computed again — the lists in chunks, each written as
    a diff with its mark, the links in one statement each. A round with
    every mark current reads the inputs' digests and computes nothing.
    `ends()` is asked between chunks and parts, and between the blocks of
    the library's vote graph: True ends the round there, its arrays given
    back. `force`: every seed again, whatever its marks.
    `since`: the inputs of an earlier round, to name what moved."""
    from db_pool import transaction
    from psycopg2.extras import RealDictCursor
    with transaction() as cur:
        _alone(cur)
        for sql in _SYNC_SEEDS_SQL:
            cur.execute(sql)
        if force:
            cur.execute("UPDATE artist_kin_seeds SET " + ", ".join(f"{part}_mark = NULL" for part in PARTS))
    with transaction(RealDictCursor) as cur:
        inputs = _read_inputs(cur)
        marks = _marks(inputs)
        cur.execute("SELECT " + ", ".join(f"count(*) FILTER (WHERE {part}_mark IS DISTINCT FROM %({part})s) AS {part}"
                                          for part in PARTS) + " FROM artist_kin_seeds", marks)
        due = cur.fetchone()
    done = Round(inputs=inputs, moved=None if since is None else [n for n in inputs if inputs[n] != since.get(n)])

    sides = [side for side in _SIDES if due[side]]
    if sides:
        with _snapshot() as cur:
            # The marks are the snapshot's own: rows are never stamped with a
            # mark newer than the data they were computed from
            marks = _marks(_read_inputs(cur, sides), sides)
            stale = {side: _stale(cur, side, marks[side]) for side in sides}
            sides = [side for side in sides if stale[side]]
            if sides:
                _spaces(cur)
                # every artist's facts for the outward side; the library's
                # own when it is computed alone
                facts = load_facts(cur) if "outward" in sides else None
                library = load_library(cur, facts) if "library" in sides else None
                outward = load_outward(cur) if "outward" in sides else None
        for side in sides:
            if side == "library":
                built = build_library(*library, ends=ends)
                del library
                if built is None:
                    done.held = True
                    return done
                rows = _library_rows
            else:
                built = build_outward(*outward)
                give_facts(built, facts)
                del outward, facts
                rows = _outward_rows
            index = {a: i for i, a in enumerate(built.ids)}
            for lo in range(0, len(stale[side]), SEEDS_PER_WRITE):
                if ends():
                    done.held = True
                    return done
                chunk = stale[side][lo:lo + SEEDS_PER_WRITE]
                _write_scored(chunk, [row for seed in chunk for row in rows(seed, built, index)],
                              {side: marks[side]})
                done.computed[side] += len(chunk)
            del built

    for part in ("links", "sittings"):
        if not due[part]:
            continue
        if ends():
            done.held = True
            return done
        with transaction(RealDictCursor) as cur:
            # Read before the edges are: at worst a mark older than its rows,
            # which the next round reads again
            mark = _marks(_read_inputs(cur, [part]), [part])[part]
            cur.execute(f"""CREATE TEMP TABLE kin_seeds_now ON COMMIT DROP AS
                            SELECT artist_id FROM artist_kin_seeds WHERE {part}_mark IS DISTINCT FROM %(mark)s""",
                        {"mark": mark})
            done.computed[part] = cur.rowcount
            if done.computed[part]:
                cur.execute("ANALYZE kin_seeds_now")
                _spaces(cur, nobody_only=part == "sittings")
                _write_edges(cur, part, mark)
    return done


# ── a not-owned artist's opened page ────────────────────────────────────────

_ask_lock = threading.Lock()
_asking: set = set()
# One list at a time: each holds the outward side's arrays while it runs, on
# a thread nothing holds back, beside whatever else the machine is doing.
_one_answer = threading.Lock()


def ask_page(artist_id: str) -> bool:
    """A not-owned artist's page was opened: a person asks for its list.
    The first time, the outward formula over the artists this node has rows
    for runs on a thread of the request's own — a person's wait, held by
    neither the music nor the hours — and stores its rows; the artist is a
    seed from then on, which the rounds keep current. True while that first
    list is on its way: the page shows without it, and its end tells that
    page to read again."""
    import psycopg2.errors
    from db_pool import db_query_one, transaction
    # read without a lock of the row: a round stamping every seed's mark
    # holds them for the length of its write
    asked = db_query_one("SELECT 1 AS x FROM artist_kin_seeds WHERE artist_id = %(a)s::uuid AND asked",
                         {"a": artist_id})
    with _ask_lock:
        if artist_id in _asking:
            return True
        if asked:
            return False
        # The ask is the seed's own committed fact, and the one request that
        # makes it starts the list: a list that fails is then the rounds' to
        # compute (its mark is not the current one), never this page's to
        # ask for again
        try:
            with transaction() as cur:
                cur.execute("""INSERT INTO artist_kin_seeds (artist_id, asked) VALUES (%(a)s::uuid, TRUE)
                               ON CONFLICT (artist_id) DO UPDATE SET asked = TRUE
                                WHERE NOT artist_kin_seeds.asked
                               RETURNING 1""", {"a": artist_id})
                if not cur.fetchone():
                    return False
        except psycopg2.errors.ForeignKeyViolation:
            # merged away between the page's read and this: nobody to ask for
            return False
        _asking.add(artist_id)

    def run() -> None:
        try:
            with _one_answer:
                _answer_page(artist_id)
        except Exception:
            logger.error("artist kin: the list of opened page %s failed", artist_id, exc_info=True)
            kin.wake()
        finally:
            with _ask_lock:
                _asking.discard(artist_id)
            from routers.artists import wake_artist_clients
            wake_artist_clients([artist_id])

    threading.Thread(target=run, daemon=True, name="artist-kin-ask").start()
    return True


def _answer_page(artist_id: str) -> None:
    """One not-owned seed's outward list and links, as a round would write
    them: read in one snapshot, written after it."""
    from db_pool import transaction
    from psycopg2.extras import RealDictCursor
    with _snapshot() as cur:
        marks = _marks(_read_inputs(cur, _SIDES), _SIDES)
        _spaces(cur)
        cur.execute("SELECT 1 FROM kin_owned WHERE artist_id = %(a)s::uuid", {"a": artist_id})
        if cur.fetchone():
            # owned since its page was read: a library seed, the rounds' to compute whole
            kin.wake()
            return
        rows = []
        # a page of a bare name (no MusicBrainz row) has no outward list: nothing to load for it
        cur.execute("SELECT 1 FROM kin_mb WHERE artist_id = %(a)s::uuid LIMIT 1", {"a": artist_id})
        if cur.fetchone():
            out = build_outward(*load_outward(cur))
            i = out.ids.index(artist_id)
            short, jaccard = outward_shortlist(out, i)
            give_facts(out, load_facts(cur, [artist_id, *(out.ids[int(k)] for k in short)]))
            rows = [(artist_id, out.ids[k], reason, "outward", round(score, 3), position, detail)
                    for position, (k, score, reason, detail)
                    in enumerate(outward_list(out, i, short, jaccard), start=1)]
    # both sides: a seed owned until lately still holds its library rows (its
    # files went, the next round has not run), and a neighbour of both lists
    # is one ranked row (uq_artist_kin_scored)
    _write_scored([artist_id], rows, marks)
    for part in ("links", "sittings"):
        with transaction(RealDictCursor) as cur:
            mark = _marks(_read_inputs(cur, [part]), [part])[part]
            _spaces(cur, nobody_only=part == "sittings")
            cur.execute("CREATE TEMP TABLE kin_seeds_now ON COMMIT DROP AS SELECT %(a)s::uuid AS artist_id",
                        {"a": artist_id})
            _write_edges(cur, part, mark)
    logger.info("artist kin: opened page %s, %d neighbour(s)", artist_id, len(rows))


# ── the worker ──────────────────────────────────────────────────────────────

# What the table is a function of changes with: a sync's end, a scan's, files
# removed or an artist merged (canon.identity says it on the same channel),
# a MusicBrainz dump loaded or deleted.
_CHANNELS = ("sautium_sync_done", "sautium_scan_done", "sautium_files_removed", "sautium_mb_dump")


def _settled() -> bool:
    """No writer of this pass's inputs is mid-way: no heavy pass holds the
    accelerator or waits for it (an analysis run holds it for its whole
    audio half), and no algorithmic canon run — a scan's, a load's, the
    background loop's step — binds and merges (each merge says "files
    removed", which would start a round on half of them). The end of each
    is an event of this worker's, so a round asked for meanwhile starts
    then, once, on what they wrote. The background loop's other steps write
    nothing the lists read: a round does not wait out its drain, which on a
    new library is hours. Nor does a round start while the database
    maintenance pass's rebuild is due or under way: the round's snapshot is
    the start's longest, and a REINDEX CONCURRENTLY waits for every snapshot
    older than it, past the pass's lock_timeout (B-405). The rebuild is
    seconds, and its stage's end is this worker's event too; the pass's
    analyses and vacuums after it wait on no snapshot, and are not waited
    for."""
    import canon
    import db_migrate
    import device
    return device.idle() and not canon.ai_should_yield() and not db_migrate.rebuild_due()


class ArtistKin:
    """The table's one background writer: a thread that sleeps on its event
    and runs a round when something the table is a function of changed —
    the database's word (_CHANNELS, and every (re)connect of its listener:
    what was said while nobody listened, the first round after the delta),
    the accelerator falling idle (an analysis run ended), the last
    algorithmic canon run letting go (canon.on_algo_released), the
    maintenance pass's rebuild over (db_migrate.on_rebuild_over), album
    credits derived again, MusicBrainz's genre list stored. Nothing polls.
    A word is no round: a round with every seed's marks current is the
    seeds' sync and the inputs' digests, about a second, and computes
    nothing; one that does says which inputs moved since the last whole
    round of this worker's.
    Background work (HARDWARE-TIERS § 7): in the share on a CPU node, held
    while HQPlayer plays here, in the quiet hours and through the wait after
    the music (since 2026-12-12, LISTEN-YIELD-2) — before a round, between
    its chunks and between the vote graph's blocks (since 2026-12-24), never
    in a transaction; a round held mid-way gives
    its arrays back, and the next takes the seeds it left."""

    def __init__(self) -> None:
        self._wake = threading.Event()
        self._stopped = False
        self._thread: Optional[threading.Thread] = None
        self._listener = None
        self._off_idle = None
        # the inputs of the last round that was not cut: what a round names
        # as moved
        self._inputs: Optional[Dict[str, str]] = None

    def start(self) -> None:
        import device
        from db_pool import Listener
        self._thread = threading.Thread(target=self._run, daemon=True, name="artist-kin")
        self._thread.start()
        self._listener = Listener("artist-kin-listen", _CHANNELS,
                                  on_notify=lambda _notifies: self.wake(), on_connect=self.wake)
        self._listener.start()
        self._off_idle = device.on_idle(self.wake)

    def stop(self) -> None:
        """No round starts after this. One under way ends at its next chunk
        and is not waited for: its load is a minute and more on a small
        machine, every write of it a transaction of its own, and the thread
        a daemon the process leaves behind."""
        if self._listener is None:
            return
        from desktop.p2p import load_meter
        self._listener.stop()
        self._listener = None
        self._off_idle()
        self._stopped = True
        self._wake.set()
        load_meter.listening.interrupt()

    def wake(self) -> None:
        self._wake.set()

    def _ends(self) -> bool:
        from desktop.p2p import load_meter
        return self._stopped or load_meter.listening.holds(quiet=True, tail=True)

    def _run(self) -> None:
        import hardware_profile
        from desktop.p2p import load_meter
        hardware_profile.into_the_share()
        while True:
            self._wake.wait()
            self._wake.clear()
            if self._stopped:
                return
            try:
                load_meter.listening.hold(quiet=True, tail=True, stop=lambda: self._stopped)
                if self._stopped or not _settled():
                    continue
                done = run_round(ends=self._ends, since=self._inputs)
                if not done.held:
                    self._inputs = done.inputs
                said = done.said()
                if said is None:
                    logger.debug("artist kin: nothing changed, nothing to do")
                else:
                    logger.info(said)
                    # a round answers no one page: every open page that
                    # waits reads again
                    from routers.artists import EVERY_PAGE, wake_artist_clients
                    wake_artist_clients(EVERY_PAGE)
            except Exception:
                # The round failed whole (the database restarts, the web
                # server's loop is closing): the next event's round takes
                # it, or the listener's when it connects again
                logger.exception("artist kin: a round failed; taken again with the next")
                continue
            if done.held and not self._stopped:
                self._wake.set()


kin = ArtistKin()


# ── the readers' one fragment ───────────────────────────────────────────────

# The artists a seed's kin arm draws from, for a relation `seed_artists`
# (artist_id) the reader defines: the seeds themselves; ours first — the
# nearest KIN_ARM_NEIGHBOURS of each side and the first as many links of
# each reason; and Last.fm's similar_artists only for a seed ours has no
# scored row for (the gap-filler, at the weight it always had: a member of
# the arm).
KIN_SQL = f"""SELECT s.artist_id FROM seed_artists s
            UNION
            SELECT k.kin_artist_id FROM artist_kin k
              JOIN seed_artists s ON s.artist_id = k.artist_id
             WHERE k.position <= {KIN_ARM_NEIGHBOURS}""" + ("""
            UNION
            SELECT sa.similar_artist_id FROM similar_artists sa
              JOIN seed_artists s ON s.artist_id = sa.artist_id
             WHERE NOT EXISTS (SELECT 1 FROM artist_kin k
                                WHERE k.artist_id = s.artist_id AND k.score IS NOT NULL)""" if LASTFM_FILLS else "")
