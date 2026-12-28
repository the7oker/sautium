"""Two positions of one tracklist are two tracks (CANON-TRACKS-1 §2, B-135).

A track's id is its title and its primary artist (`song:{artist}:{title}`),
album-free, so two movements a copy or a release titles alike — a box's
"Pulses" and its closing "Pulses", eleven "[untitled]", a disc of three
concertos each with an "I. Allegro" — were one track, shown once and played
for every position. The rule: the k-th position of a title in one tracklist
is the track `song:{artist}:{title}#k` (uuid_utils.track_uuid's
`occurrence`, stored on the row). A tracklist is a copy's files — a position
is (disc, track number, cue start), and a copy is one folder of an album, or
the sibling disc folders ("CD1", "Disc 2") the folder rule makes one album
of, as a MusicBrainz release is all its media — or a release the mint reads
(a slot is (disc, position)). Files at one position stay one track; a file
with no track number has no position and is the first.

`ordinals` is the one rule; its callers:
  - the scanner's import mints each file of a batch at its place among the
    batch's files of its copy (`batch_places`), and its re-read re-homes a
    file whose tags changed to its place (`places_of`); `settle_copies` then
    puts right what a batch could not see — a file of the copy read in
    another batch, two positions of one copy on one track (the tracks minted
    before the rule), a place that changed — each file from the last
    position down, so a track a later position leaves is free for the
    earlier one that takes its place;
  - with `complete`, a copy held in part (the canon's pass, the data step):
    where its files are bound to a MusicBrainz medium, the positions it
    holds no file of are read from that medium's release, so a node without
    track 1 gives track 14 the id a node with the whole copy gives it;
  - the phantom mint (discography), and `settle_slots` over the tracklist
    slots minted or imported before the rule (the seed's and a share's
    import run it on what they insert).

A place only grows on a copy held in part: there the files alone may not
see an earlier position.

What a file's id is made from besides its place is `file_identity`
(CANON-SYNC-1, 2026-12-02): the file and MusicBrainz alone — its tag's
title less the remaster notes, spelt as the recording it is bound to is
named where the name says the same words (since 2026-12-04, CANON-SYNC-1B
M4), else as the release its copy is identified to prints it where the
binding is confident, and its tag's artist read at
the artist layer (`_ArtistReading`; a credit never names it) — so two nodes
holding the file reach one track whatever else each holds or decided
before; the AI canon's verdict (local) is read only where that reading is
left undecided. `settle_copies` is the one replay of it and the one writer
of a file's track: every file of a copy goes where its identity and its
place say, at the scanner's import and re-read, at the end of the canon's
pass over the artists it took (after a binding the current matcher no
longer states is gone), at a slice import naming a file's artist, at an AI
verdict and the end of an identity migration, and once at the start that
brought the rule (db_migrate's `file_identity_v1`). No other rule moves
an owned file between tracks for good: the folds of two copies
that read no single file (B-134's twins, the featuring-credit fold) are
retired, as their keeper was a function of the copies a node held."""

import itertools
import logging
import re
import unicodedata
from collections import defaultdict
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

import psycopg2.extras
from sqlalchemy import text
from sqlalchemy.orm import Session

from album_identity import dir_disc, group_key
from db_pool import id_batches
from transliterate import latinize
from uuid_utils import album_uuid, artist_uuid, normalize, song_key, track_uuid

logger = logging.getLogger(__name__)


def ordinals(pairs: Iterable[Tuple[tuple, tuple]]) -> Dict[Tuple[tuple, tuple], int]:
    """{(position, key): k} — the place of each position among the
    tracklist's positions that carry its key, in position order. One
    position with one key is one entry, however many files hold it."""
    seen: Dict[tuple, int] = defaultdict(int)
    out: Dict[Tuple[tuple, tuple], int] = {}
    for pos, key in sorted(set(pairs)):
        seen[key] += 1
        out[(pos, key)] = seen[key]
    return out


def folded(title: str) -> str:
    """A title as two copies' titles are compared: the identity's normalize
    over the accents taken off ("Gymnopédie" is "Gymnopedie")."""
    t = unicodedata.normalize("NFKD", title or "")
    return normalize("".join(ch for ch in t if not unicodedata.combining(ch)))


def _movement_of(name: str) -> str:
    """A classical title's movement: the part after the first `: `
    ("Music for 18 Musicians: Pulses" → "Pulses"), else the title."""
    return name.split(": ", 1)[1] if ": " in name else name


def titled_alike(a: str, b: str) -> bool:
    """Two titles of one thing once folded (accents, typography), or one a
    classical title whose movement is the other (the work prefix on one side
    only)."""
    fa, fb = folded(a), folded(b)
    return fa == fb or folded(_movement_of(a)) == fb or fa == folded(_movement_of(b))


# A title holds either litter or a distinction (the owner's word, CANON-SYNC-1
# Q2, variant E): the remaster family alone is litter — a bracketed note or a
# dash's tail that names remaster(ed) or digitally restored and nothing but
# "digitally", "version", "edition" and a year ("(2011 Remastered Version)",
# "- Remastered 2005", "(Digitally Restored)"). Live, remix, radio, single or
# album version, long, symphonic, edit, mix, mono, instrumental, acoustic,
# demo, feat., a year alone, bonus track are distinctions, and a note naming
# one ("(Live, Remastered)") stays whole.
_NOTE = re.compile(r"\s*(?:[\(\[][^\)\]]*[\)\]]|\s[-–—]\s*[^-–—]+$)")
_REMASTER = re.compile(r"\b(?:remaster(?:ed)?|digitally\s+restored)\b", re.IGNORECASE)
_REMASTER_FAMILY = re.compile(r"\b(?:remaster(?:ed)?|digitally|restored|version|edition|(?:19|20)\d\d)\b",
                              re.IGNORECASE)
# How close a file's length is to its MusicBrainz track's for that track's
# printed title to be the file's (a confident binding).
TRACK_LENGTH_FIT_S = 2.0


def without_remaster(title: str) -> str:
    """A title with its remaster notes off (above)."""
    out = title
    for m in reversed(list(_NOTE.finditer(title))):
        note = m.group(0)
        if _REMASTER.search(note) and not re.sub(r"[\W_]+", "", _REMASTER_FAMILY.sub("", note)):
            out = out[:m.start()] + out[m.end():]
    return out.strip()


def bound_title(tag: str, printed: Sequence[Tuple[str, str]], recording: Optional[str] = None) -> str:
    """A bound file's title: its tag's without the remaster notes, spelt as
    the recording it is bound to is named where that name says what the tag
    says, folded (case, accents, typography) — before any release's print:
    the binding is one recording on a node with the dump and on one fed by
    slices, the release each reads a print from is not (a node with the dump
    votes across its group's releases, one fed by slices reads the one
    release its copy is identified to), and two releases may spell one title
    apart by an accent ("Señorita" / "Senorita"; CANON-SYNC-1B, M4). Else
    spelt as MusicBrainz prints it where the binding is confident —
    `printed` is [(release MBID, title)] of the tracks at the file's
    position, of its recording and of a length within TRACK_LENGTH_FIT_S of
    the file's, on the release its copy is identified to (the variant's,
    else a release of its album's group) — and the printed title says what
    the tag says, folded. MusicBrainz moves "feat." into the credit and
    drops a live album's "(Live)": a name or a printed title that says less
    is not taken. Several releases print several spellings: the one most of
    them print, a tie to the smallest release MBID's."""
    own = without_remaster(tag)
    if recording and folded(recording) == folded(own):
        return recording
    alike = [(rel, t) for rel, t in printed if folded(t) == folded(own)]
    if not alike:
        return own
    votes: Dict[str, list] = defaultdict(list)
    for rel, t in alike:
        votes[t].append(rel)
    return min(votes, key=lambda t: (-len(votes[t]), min(votes[t])))


def minted_title(printed: str, recording: Optional[str]) -> str:
    """A minted slot's title: the print it mints from, spelt as its recording
    is named where that name says what the print says less its remaster
    notes, folded — bound_title's rule with the print for the tag, so a
    phantom slot and the owned file of one recording key alike, and two
    nodes whose picks print one recording apart by an accent mint one slot
    (CANON-SYNC-1C, L-c). A print the name does not bear out stays as
    printed, its notes included."""
    if recording and folded(recording) == folded(without_remaster(printed)):
        return recording
    return printed


class _Wait(Exception):
    """A decision of a node fed by slices rests on an answer of MusicBrainz's
    that is not here yet: the name read waits as its tag spells it."""


class Named(NamedTuple):
    """A name a file's tag or title gives, and whom MusicBrainz knows by it."""
    spelt: str
    name: str           # MusicBrainz's, where its artists of this name have one name between them; else as spelt
    gids: frozenset     # every artist of MusicBrainz's the name names


# The guests a title names: "Utopia (feat. Arca)". In brackets alone: after a
# bare "feat." a title goes on with its own words ("… feat. Arca Extended Mix").
_TITLE_GUESTS = re.compile(r"[\(\[]\s*(?:feat|ft|featuring)\.?\s+([^\)\]]+)", re.IGNORECASE)


class _ArtistReading:
    """A file's primary artist, read at the artist layer by fixed rules over
    its tags and MusicBrainz's rows alone (the owner's word, CANON-SYNC-1 Q9):
    a later layer — an album's group, a binding, a recording's credit — never
    names it, for the canon runs per artist and an artist read from what a
    pass decided chooses the next pass.

    The tag's name is read first: cleaned (canon.identity), a placeholder
    ("Various", "VA") MusicBrainz's Various Artists, a credit's first name
    (feat./vs./pres. …, canon.split: "feat." always, the others only where
    MusicBrainz registers no name around the word), a name MusicBrainz
    registers whole kept whole, else the first part of a compound every part
    of which MusicBrainz knows, a run of parts it registers whole one part
    (canon.content.name_parts) — each compared as spelt, then with accents,
    apostrophes and hyphens aside. That name is then resolved to one
    MusicBrainz artist and written as its name: by name (&↔and↔+, MB's punctuation, the unaccent fold), by alias where the name is
    no compound (a compound's alias is a credit's redirect onto a member),
    an inverted "Last, First" by sort name — and where none of these names
    anyone, by an alias that is the name but for its marks (name_key: ВИА
    «Хвиля» for "ВИА Хвиля"), one artist's alone. Several artists of different
    names: the one whose discography holds the file's own album, else the
    one whose recording of the file's title is of the file's length (within
    TRACK_LENGTH_FIT_S), or two or more of its copy's titles by that tag
    name are recordings of — while none of those titles is another's (one
    common title of no fitting length decides nothing). No such
    artist: the canon's looser candidates (a prefix stripped or added, a
    reordered or re-encoded name, the trigram search) only where the copy's
    album is one of the candidate's — the same album channel — and so is one
    of its titles: a similar name and an everyday album ("Live") are two
    artists' as often as one's. Namesakes of
    one name are one artist row as ever (the uuid is the name's), and are
    asked the same channels: none of them fitting leaves the name undecided
    too ("Jon" on "The Friends of Mr. Cairo"); a name that is one of several
    candidates' own MB name is that artist (a name beats another artist's
    alias). What is left undecided — no
    fit, an ambiguity, namesakes no channel fits — is the AI canon's residue
    (`undecided`): its verdict on that name (ai_artist_verdicts) is taken,
    else the name as read (the namesakes' MB name, else the tag's spelling). Nothing the canon decided is read (Q10, the design
    session's answer: this reading is the one writer of a file's artist)."""

    def __init__(self, db: Optional[Session] = None):
        # A settle's session: the verdicts are read in its transaction, so a
        # verdict written there settles with it or not at all (AI canon)
        self._db = db
        self._names: Dict[str, Tuple[str, Dict[str, Tuple[str, list]]]] = {}
        self._cuts: Dict[str, List[str]] = {}
        self._segments: Dict[str, List[str]] = {}
        self._whom: Dict[str, Named] = {}
        self._loose: Dict[str, Dict[str, Tuple[str, list]]] = {}
        self._nobodys: set = set()      # names a special-purpose artist bears
        self._by_alias: Dict[tuple, Optional[str]] = {}
        self._albums: Dict[frozenset, set] = {}
        self._recordings: Dict[frozenset, Dict[str, list]] = {}
        self._verdicts: Optional[Dict[str, str]] = None
        self._mark: Optional[str] = None
        # what the reading left to the AI canon: the name it wrote → the
        # candidates it could not choose among (canon.ai_canon's residue)
        self.undecided: Dict[str, Dict[str, Tuple[str, list]]] = {}
        # a node fed by slices (canon.confirm.required): the slice nominates,
        # MusicBrainz decides — what its answers must still say, per file
        self._checked: Optional[bool] = None
        self.asks: set = set()          # every answer this reading lacked or found old
        self.call_asks: set = set()     # … for the file read last
        self.waited = False             # the file read last waits on MusicBrainz
        self._confirmed: Dict[tuple, tuple] = {}
        self._targets: Dict[str, str] = {}
        self._titles: Dict[tuple, Tuple[bool, list]] = {}
        self._spelling: Dict[str, str] = {}
        self._waiting_reads: Dict[str, set] = {}

    def __call__(self, name: str, album: Optional[str], titles: Sequence[str],
                 title: Optional[str] = None, seconds: Optional[float] = None) -> str:
        before = set(self.call_asks)
        try:
            if name not in self._names:
                self._names[name] = self._read(name)
            if self._names[name] is None:       # its read waits (_read's asks are noted)
                raise _Wait
            spelling, artists = self._names[name]
            return self._choose(spelling, artists, album, titles, title, seconds)
        except _Wait:
            if name not in self._names:
                self._names[name] = None
                self._waiting_reads[name] = self.call_asks - before
            for item in self._waiting_reads.get(name, ()):
                self._ask(item)
            self.waited = True
            return self._spelling[name]

    def prints(self, f: dict) -> Sequence:
        """The prints a confident binding of `f` reads ((release gid, title),
        the rows held). On a node fed by slices, each as MusicBrainz answers
        its release: the track at the file's position, of the file's
        recording and of its length, under MusicBrainz's title — none while
        an answer is not here (the tag's title meanwhile)."""
        import mb_answers
        if not self.checked or not f["printed"]:
            return f["printed"] or ()
        # the merge target of the file's recording where MusicBrainz said it
        rec = mb_answers.answer("recording", f["rec"])
        recs = {f["rec"]} | ({rec.target} if rec is not None and rec.known else set())
        out = []
        for gid, _title in f["printed"]:
            a = self._answer("release", gid)
            data = mb_answers.release(a.target) if a is not None and a.known else None
            if a is None or (a.known and data is None):
                self._ask(("release", gid))
                self.waited = True
                return ()
            for t in (data or {}).get("tracks", ()):
                if (t["disc"] == (f["disc_number"] or 1) and t["position"] == f["n"]
                        and t["recording"] in recs and t["length_ms"] and f["duration_seconds"] is not None
                        and abs(t["length_ms"] / 1000.0 - float(f["duration_seconds"])) <= TRACK_LENGTH_FIT_S):
                    out.append((data["mbid"], t["title"]))
        return out

    def recording_name(self, f: dict) -> Optional[str]:
        """The name of the recording `f` is bound to, where it says what the
        file's tag says (folded, the remaster notes off): bound_title takes
        it before any print (M4). On a node fed by slices, as MusicBrainz
        answers the recording — a name the slice holds only nominates it,
        and the copy waits while the answer is not here. A slice's name that
        is the tag's word for word is asked nothing (CANON-SYNC-1C, L-b): the
        title is then the tag's whatever MusicBrainz answers, so the slice
        decides nothing; what goes unseen is a rename in MusicBrainz since the
        slice was made, every slice's staleness."""
        import mb_answers
        tag = without_remaster(f["title"] or "")
        own = folded(tag)
        if not f["rec_name"] or folded(f["rec_name"]) != own:
            return None
        if not self.checked or f["rec_name"] == tag:
            return f["rec_name"]
        a = self._answer("recording", f["rec"])
        data = mb_answers.recording(a.target) if a is not None and a.known else None
        if a is None or (a.known and data is None):
            self._ask(("recording", f["rec"]))
            self.waited = True
            return None
        return data["title"] if data is not None and folded(data["title"]) == own else None

    def _choose(self, spelling: str, artists: Dict[str, Tuple[str, list]], album: Optional[str],
                titles: Sequence[str], title: Optional[str], seconds: Optional[float]) -> str:
        from canon import confirm
        from canon.match import ANOTHERS_SONGS
        if self.checked:
            artists = self._confirm(spelling, artists, confirm.phantom_premise)
        if len(artists) == 1:
            mb_name, gids = next(iter(artists.values()))
            if len(gids) == 1 or self._fits(mb_name, gids, album, titles, title, seconds):
                return mb_name
            out = mb_name
        elif artists:
            out = self._decide(spelling, artists, album, titles, title, seconds)
            if out != spelling:
                return out
            own = artists.get(str(artist_uuid(spelling)))
            if own:
                return own[0]       # a name beats another artist's alias
        elif spelling not in self._nobodys:
            if spelling not in self._loose:
                self._loose[spelling] = self._candidates(spelling)
            artists = self._loose[spelling]
            if self.checked:
                artists = self._confirm(spelling, artists, confirm.name_premise)
            aliased = self._aliased(spelling, artists)
            if aliased:
                return aliased
            # an everyday title ("Live") is on another artist's shelf too: the
            # album alone does not make a similar name his — nor a tribute act's,
            # who plays the album whole, under its title
            if not ANOTHERS_SONGS.search(spelling):
                out = self._decide(spelling, artists, album, (), None, None)
                if out != spelling and self._holds_any(artists, out, {*titles, title}):
                    return out
            out = spelling
        else:
            return spelling
        self.undecided.setdefault(out, {}).update(artists)
        return self._verdict(out) or out

    def _aliased(self, spelling: str, artists: Dict[str, Tuple[str, list]]) -> Optional[str]:
        """The one of the looser candidates an alias of whose is the name but
        for its marks, case and accents (name_key) — none where another's
        name or alias reads so too, and none for a compound or by one (its
        alias is a credit's redirect onto a member). On a node fed by slices
        the aliases are those MusicBrainz answered."""
        from canon.match import _PHANTOM_SEP
        from db_pool import db_query
        from name_key import name_key
        memo = (spelling, frozenset(g for _n, gids in artists.values() for g in gids))
        if memo not in self._by_alias:
            own, named, aliased = name_key(spelling), {}, set()
            if not re.search(_PHANTOM_SEP, spelling, re.IGNORECASE):
                if self.checked:
                    import mb_answers
                    aliases = [(g, a["name"]) for g in memo[1]
                               for a in (mb_answers.artist(self._targets.get(g, g)) or {}).get("aliases", ())]
                else:
                    aliases = [(r["gid"], r["name"]) for r in db_query("""
                        SELECT a.gid::text AS gid, al.name FROM mb_artist a JOIN mb_artist_alias al ON al.artist = a.id
                         WHERE a.gid = ANY(%(g)s::uuid[])""", {"g": sorted(memo[1])})]
                aliased = {g for g, a in aliases if name_key(a) == own
                           and not re.search(_PHANTOM_SEP, a, re.IGNORECASE)}
                named = {g: n for n, gids in artists.values() for g in gids
                         if g in aliased or name_key(n) == own}
            self._by_alias[memo] = next(iter(named.values())) if len(named) == 1 and aliased else None
        return self._by_alias[memo]

    @property
    def checked(self) -> bool:
        if self._checked is None:
            from canon import confirm
            self._checked = confirm.required()
        return self._checked

    def _answer(self, kind: str, mbid: str):
        """MusicBrainz's answer for (kind, mbid), any age — one older than
        mb_answers.FRESH is asked again but read meanwhile, so a file does
        not leave its track while its premise is re-asked; None (noted in
        `asks`) while there is none."""
        import mb_answers
        a = mb_answers.answer(kind, mbid)
        if a is None or not a.fresh:
            self._ask((kind, str(mbid)))
        return a

    def _ask(self, item) -> None:
        self.asks.add(item)
        self.call_asks.add(item)

    def _confirm(self, spelling: str, artists: Dict[str, Tuple[str, list]],
                 premise) -> Dict[str, Tuple[str, list]]:
        """The slice's candidates MusicBrainz's own answers bear out: a gid
        MusicBrainz knows (a merged one: its target), not refuted for this
        name (mb_refuted_bindings), whose MusicBrainz strings name `spelling`
        the way it was nominated (`premise`, canon.confirm) — under
        MusicBrainz's name. _Wait while an answer is not here: every answer
        the decision lacks is asked at once."""
        import mb_answers
        from canon import confirm
        from canon.content import _VA_GID, _VA_NAME
        key = (spelling, premise.__name__, frozenset(g for _n, gids in artists.values() for g in gids))
        if key not in self._confirmed:
            out: Dict[str, Tuple[str, list]] = {}
            waits, mine = False, set()
            for _name, gids in artists.values():
                for g in gids:
                    if g == _VA_GID:
                        # MusicBrainz's constant, read off a placeholder alone
                        # (_read): a slice's alias onto it names nothing
                        if spelling == _VA_NAME:
                            out.setdefault(str(artist_uuid(_VA_NAME)), (_VA_NAME, []))[1].append(g)
                            self._targets[g] = g
                        continue
                    a = self._answer("artist", g)
                    data = mb_answers.artist(a.target) if a is not None and a.known else None
                    if a is None or (a.known and data is None):
                        self._ask(("artist", g))
                        mine.add(("artist", g))
                        waits = True
                    elif (data is not None and premise(spelling, data)
                          and not confirm.refuted(str(artist_uuid(spelling)), a.target)):
                        self._targets[g] = a.target
                        out.setdefault(str(artist_uuid(data["name"])), (data["name"], []))[1].append(g)
            self._confirmed[key] = (None, mine) if waits else (out, set())
        out, lacking = self._confirmed[key]
        if out is None:
            for item in lacking:
                self._ask(item)
            raise _Wait
        return out

    def _title(self, name: str, gids: list, key: str) -> Tuple[bool, list]:
        """Whether the candidate holds a recording titled `key` (folded), and
        their lengths (ms). On a node fed by slices, a recording the slice
        names counts only as MusicBrainz answers it: titled so, credited to
        the candidate."""
        import mb_answers
        from canon import confirm
        recs = self._recordings_of(gids).get(key, ())
        if not self.checked:
            return bool(recs), [ms for _g, ms in recs if ms]
        memo = (frozenset(gids), key)
        if memo in self._titles:
            return self._titles[memo]
        held, lengths, waits = False, [], False
        targets = [self._targets.get(g, g) for g in gids]
        for g, _ms in recs:
            a = self._answer("recording", g)
            data = mb_answers.recording(a.target) if a is not None and a.known else None
            if a is None or (a.known and data is None):
                self._ask(("recording", g))
                waits = True
            elif data and folded(data["title"]) == key and confirm.credited(data["credit"], targets):
                held = True
                if data["length_ms"]:
                    lengths.append(data["length_ms"])
        if waits:
            raise _Wait
        self._titles[memo] = (held, lengths)
        return held, lengths

    def _verdict(self, spelling: str) -> Optional[str]:
        """The MB artist's name the AI canon judged `spelling` names."""
        from db_pool import db_query
        if self._verdicts is None:
            sql = "SELECT name, mb_name FROM ai_artist_verdicts ORDER BY decided_at, name"
            rows = (db_query(sql) if self._db is None
                    else [dict(r._mapping) for r in self._db.execute(text(sql))])
            self._verdicts = {str(artist_uuid(r["name"])): r["mb_name"] for r in rows}
        return self._verdicts.get(str(artist_uuid(spelling)))

    def _cut(self, cleaned: str) -> List[str]:
        """The parts the reading cuts a cleaned tag name into, its head
        first — [the name] where it reads it whole: the names a credit joins
        (segments), else the name whole where MusicBrainz registers it so,
        else a compound's parts where MusicBrainz knows every one
        (canon.content.name_parts). _Wait while a node fed by slices lacks an
        answer the cut needs."""
        from canon import confirm
        from canon.content import name_parts
        from canon.match import match_whole_gids
        if cleaned in self._cuts:
            return self._cuts[cleaned]
        out = self.segments(cleaned)
        if len(out) < 2:
            out = [cleaned]
            whole = match_whole_gids(cleaned)
            # on a node fed by slices, a whole and a compound's parts are
            # MusicBrainz's as its answers bear them out: a slice's row alone
            # neither keeps a collaboration whole nor splits one
            if whole and self.checked:
                whole = self._confirm(cleaned, {"": (cleaned, whole)}, confirm.phantom_premise)
            if not whole:
                parts = name_parts(cleaned)
                if parts and self.checked and not all(
                        self._confirm(p, {"": (p, gids)}, confirm.part_premise) for p, gids in parts):
                    parts = []
                if parts:
                    out = [p for p, _gids in parts]
        self._cuts[cleaned] = out
        return out

    def registers(self, run: str, gids: list) -> bool:
        """Whether MusicBrainz registers `run` whole, as registered_whole
        found it under `gids`: on a node fed by slices as MusicBrainz's
        answers bear it out (confirm.part_premise, as _cut confirms a run of
        parts — by its name alone, its joining word in any spelling, a
        segment whole too, where _cut's phantom_premise would take more
        spellings). _Wait while an answer is not here."""
        from canon import confirm
        return not self.checked or bool(self._confirm(run, {"": (run, gids)}, confirm.part_premise))

    def segments(self, tag: str) -> List[str]:
        """A tag artist as the reading cuts it before MusicBrainz is asked of
        its "&" and commas: cleaned, the names a credit joins by feat./vs./
        pres. … (canon.split), else the name; a placeholder ("Various") none.
        A joining word cuts until MusicBrainz registers a name around it. A
        node without the dump asks the other nodes for those names
        (mb_slice_queries.pending_slice_names) and cuts until a slice brings
        one: most are nobody's, and the slice's arrival wakes the artist the
        file is on meanwhile, so the file ends where a node with the dump has
        it. _Wait while MusicBrainz's answer on the slice's row is not here."""
        from canon.content import _VA_NAMES
        from canon.identity import _clean_artist_name
        from canon.split import detect_compound_type
        if tag not in self._segments:
            cleaned = _clean_artist_name(tag) or tag
            if cleaned.strip().lower() in _VA_NAMES:
                self._segments[tag] = []
            else:
                safe = detect_compound_type(cleaned, self._registered)
                self._segments[tag] = safe[2] if safe else [cleaned]
        return self._segments[tag]

    def firsts(self, tag: str) -> set:
        """The rows a tag artist's file may have stood on while a joining word
        in it cut: each first name as spelt, as MusicBrainz names it or a
        looser candidate of it (_choose), and as the AI canon decided it."""
        from canon.identity import _clean_artist_name
        from desktop.p2p.mb_slice_queries import names_around
        name = _clean_artist_name(tag) or tag
        heads = {name[:at] for at, _names in names_around(name)}
        return ({str(artist_uuid(n)) for h in heads for n in (h, self._verdict(h)) if n}
                .union(*(self._named(h) or self._candidates(h) for h in heads)))

    def _registered(self, names: Iterable[str]) -> set:
        """Those of `names` MusicBrainz registers whole (registers). _Wait
        once every one was asked: what they all lack is asked at once."""
        from canon.match import registered_whole
        out, waits = set(), False
        for name, gids in registered_whole(names).items():
            try:
                if self.registers(name, gids):
                    out.add(name)
            except _Wait:
                waits = True
        if waits:
            raise _Wait
        return out

    def _read(self, name: str):
        from canon.identity import _clean_artist_name
        from canon.content import _VA_GID, _VA_NAME, _VA_NAMES
        cleaned = _clean_artist_name(name) or name
        self._spelling[name] = cleaned
        if cleaned.strip().lower() in _VA_NAMES:
            # a placeholder ("Various", "VA") is MusicBrainz's Various Artists
            return _VA_NAME, {str(artist_uuid(_VA_NAME)): (_VA_NAME, [_VA_GID])}
        cleaned = self._cut(cleaned)[0]
        return cleaned, self._named(cleaned)

    def head(self, tag: str) -> Optional[Named]:
        """The artist a tag names first, as _read cuts it; None for a
        placeholder ("Various"). _Wait as _cut."""
        segments = self.segments(tag)
        if not segments:
            return None
        return self._people([segments[0] if len(segments) > 1 else self._cut(segments[0])[0]])[0]

    def named_after(self, tag: str) -> List[Named]:
        """The names a tag gives after its first, each segment of a feat./
        vs./pres. cut at its own separators too ("A feat. B & C" names B and
        C). _Wait as _cut."""
        from canon.content import _COLLAB_RE
        segments = self.segments(tag)
        if len(segments) == 1:
            # no separator, no second name: nothing to ask MusicBrainz's rows
            return self._people(self._cut(segments[0])[1:]) if _COLLAB_RE.search(segments[0]) else []
        return self._people([p for s in segments[1:] for p in self._cut(s)])

    def title_guests(self, title: str) -> List[Named]:
        """The names a title gives in a bracketed "(feat. X)", those
        MusicBrainz knows alone: a bracket holds more than names ("feat. OMNI
        DARK dnb remix"). _Wait as _cut."""
        found = _TITLE_GUESTS.search(title or "")
        if not found:
            return []
        return [n for n in self._people([p for s in self.segments(found.group(1)) for p in self._cut(s)])
                if n.gids]

    def _people(self, names: List[str]) -> List[Named]:
        """Whom each of `names` names (_named), on a node fed by slices as
        MusicBrainz's answers bear it out. _Wait once every name was read:
        what they all lack is asked at once. Each cleaned as a whole tag is,
        or the canon's pass would clean the row the name makes."""
        from canon import confirm
        from canon.identity import _clean_artist_name
        names = [_clean_artist_name(n) or n for n in names]
        waits = False
        for name in names:
            if name in self._whom:
                continue
            known_as, artists = name, self._named(name)
            if not artists:
                # nobody's in MusicBrainz: the AI's word on the name, as _choose takes it
                known_as = self._verdict(name) or name
                artists = self._named(known_as)
            try:
                if self.checked:
                    artists = self._confirm(known_as, artists, confirm.phantom_premise)
            except _Wait:
                waits = True
                continue
            self._whom[name] = Named(
                name, next(iter(artists.values()))[0] if len(artists) == 1 else known_as,
                frozenset(self._targets.get(g, g) for _n, gids in artists.values() for g in gids))
        if waits:
            raise _Wait
        return [self._whom[name] for name in names]

    def _named(self, cleaned: str) -> Dict[str, Tuple[str, list]]:
        """The MusicBrainz artists a name names: by name (&↔and↔+, MB's
        punctuation, the unaccent fold of each: every whole registered_whole
        finds is named here too), by alias where the name is no compound, an
        inverted "Last, First" by sort name — {row id: (MB name, gids)}. Never
        a special-purpose artist: Various Artists is read off a placeholder
        alone, on every node, and "Unknown Artist", "Intro" or "n/a", aliases of
        [unknown] and his kin, are what a ripper writes. Such a word names an
        artist whose name it is, and nobody by an alias or as a looser
        candidate (_choose)."""
        from canon.match import _PHANTOM_SEP, _own_spellings
        from canon.positional import SPECIAL_PURPOSE_ARTISTS
        from db_pool import db_query
        from desktop.p2p.mb_slice_queries import name_spellings
        rows = named = db_query("""
            SELECT a.gid::text AS gid, a.name FROM mb_artist a
             WHERE lower(a.name) = ANY(ARRAY(SELECT lower(x) FROM unnest(%(s)s::text[]) x))
                OR f_unaccent(a.name) = ANY(ARRAY(SELECT f_unaccent(x) FROM unnest(%(s)s::text[]) x))""",
                        {"s": name_spellings(cleaned)})
        if not re.search(_PHANTOM_SEP, cleaned, re.IGNORECASE):
            rows = named + db_query("""
                SELECT a.gid::text AS gid, a.name FROM mb_artist a
                  JOIN mb_artist_alias al ON al.artist = a.id
                 WHERE lower(al.name) = ANY(ARRAY(SELECT lower(x) FROM unnest(%(s)s::text[]) x))
                    OR f_unaccent(al.name) = ANY(ARRAY(SELECT f_unaccent(x) FROM unnest(%(s)s::text[]) x))""",
                             {"s": _own_spellings(cleaned)})
        if not rows and ", " in cleaned:
            rows = db_query("SELECT gid::text AS gid, name FROM mb_artist WHERE lower(sort_name) = lower(%(q)s)",
                            {"q": cleaned})
        if any(r["gid"] in SPECIAL_PURPOSE_ARTISTS for r in rows):
            self._nobodys.add(cleaned)
            rows = [r for r in named if r["gid"] not in SPECIAL_PURPOSE_ARTISTS]
        artists: Dict[str, Tuple[str, list]] = {}
        for r in rows:
            u = str(artist_uuid(r["name"]))
            if u not in artists:
                artists[u] = (r["name"], [])
            if r["gid"] not in artists[u][1]:
                artists[u][1].append(r["gid"])
        return artists

    def _decide(self, spelling: str, artists: Dict[str, Tuple[str, list]], album: Optional[str],
                titles: Sequence[str], title: Optional[str], seconds: Optional[float]) -> str:
        from discography import release_match_key
        names = [n for n, _ in artists.values()]
        gids_of = {n: g for n, g in artists.values()}
        key = release_match_key(album) if album else None
        fit = [n for n in names if key and key in self._albums_of(gids_of[n])]
        if len(fit) == 1:
            return fit[0]
        names = fit or names
        keys = {folded(without_remaster(t)) for t in titles if t}
        held = {n: sum(self._title(n, gids_of[n], k)[0]
                       for k in keys & self._recordings_of(gids_of[n]).keys()) for n in names}
        own = folded(without_remaster(title)) if title else None
        timed = {n for n in names if own and seconds is not None and any(
            abs(ms / 1000.0 - seconds) <= TRACK_LENGTH_FIT_S for ms in self._title(n, gids_of[n], own)[1])}
        won = [n for n in names if n in timed or held[n] >= 2]
        if len(won) == 1 and not any(held[n] for n in names if n != won[0]):
            return won[0]
        return spelling

    def _fits(self, name: str, gids: list, album: Optional[str], titles: Sequence[str],
              title: Optional[str], seconds: Optional[float]) -> bool:
        """Whether namesakes of one name hold the file's album, its title at
        its length, or two of its copy's titles: the channels that decide
        among names, asked of one."""
        from discography import release_match_key
        if album and release_match_key(album) in self._albums_of(gids):
            return True
        own = folded(without_remaster(title)) if title else None
        if own and seconds is not None and any(
                abs(ms / 1000.0 - seconds) <= TRACK_LENGTH_FIT_S for ms in self._title(name, gids, own)[1]):
            return True
        keys = {folded(without_remaster(t)) for t in titles if t} & self._recordings_of(gids).keys()
        return sum(self._title(name, gids, k)[0] for k in keys) >= 2

    def _holds_any(self, artists: Dict[str, Tuple[str, list]], name: str, titles: Iterable[Optional[str]]) -> bool:
        """Whether the candidate `name` holds a recording titled as one of the
        copy's `titles`, its bracketed guests aside: MusicBrainz names them in
        the credit. On a node fed by slices his recordings are here only with
        his own slice, which nothing asks for by the tag's name: without it he
        is taken as if he held one, for the copy's album is his."""
        gids = next(gids for n, gids in artists.values() if n == name)
        keys = ({folded(without_remaster(v)) for t in titles if t for v in (t, _TITLE_GUESTS.sub("", t))}
                & self._recordings_of(gids).keys())
        return any(self._title(name, gids, k)[0] for k in sorted(keys)) or self.checked and not self._sliced(gids)

    @staticmethod
    def _sliced(gids: list) -> bool:
        """Whether each of the MBIDs is the subject of an answered slice whose
        rows are here."""
        from db_pool import db_query_one
        return db_query_one("""
            SELECT bool_and(EXISTS (
                       SELECT 1 FROM slice_index i
                         JOIN mb_slice_fetches sf ON sf.name_key = i.key AND NOT sf.void AND sf.matched_ids > 0
                                                 AND sf.payload_sha256 = i.payload_sha256
                        WHERE i.family = 'mb' AND i.subject_artists @> ARRAY[g]
                          AND NOT EXISTS (SELECT 1 FROM mb_slice_blobs b
                                           WHERE b.name_key = i.key AND b.contested
                                             AND b.payload_sha256 = i.payload_sha256))) AS here
              FROM unnest(%(g)s::uuid[]) AS g""", {"g": list(gids)})["here"]

    def _candidates(self, name: str) -> Dict[str, Tuple[str, list]]:
        """The canon's looser candidates of a name no MB artist bears
        (canon.match: the probe variants' exact hits, the trigram search
        above its score floor), by name, a special-purpose artist never. Kept
        under the MB rows' mark (artist_loose_candidates): the search is the
        settle's dearest read."""
        import mb_backend as mb
        from canon.match import _CAND_SCORE, _exact_mbids, _probe_variants
        from canon.positional import SPECIAL_PURPOSE_ARTISTS
        from db_pool import db_execute, db_query
        from uuid_utils import artist_uuid
        if self._mark is None:
            self._mark = db_query(mb.MB_DATA_MARK_SQL)[0]["v"]
        kept = db_query("SELECT gids::text[] AS gids FROM artist_loose_candidates "
                        "WHERE name = %(n)s AND data_mark = %(m)s", {"n": name, "m": self._mark})
        if kept:
            gids = kept[0]["gids"]
        else:
            gids = [c["mbid"] for c in mb.search_artist(name, limit=8) if (c.get("score") or 0) >= _CAND_SCORE]
            for v in _probe_variants(name):
                gids += _exact_mbids(v)
            gids = list(dict.fromkeys(str(g) for g in gids))
            db_execute("""INSERT INTO artist_loose_candidates (name, data_mark, gids)
                          VALUES (%(n)s, %(m)s, %(g)s::uuid[])
                          ON CONFLICT (name) DO UPDATE SET data_mark = EXCLUDED.data_mark, gids = EXCLUDED.gids""",
                       {"n": name, "m": self._mark, "g": gids})
        out: Dict[str, Tuple[str, list]] = {}
        for r in db_query("SELECT gid::text AS gid, name FROM mb_artist WHERE gid = ANY(%(g)s::uuid[])",
                          {"g": [g for g in gids if g not in SPECIAL_PURPOSE_ARTISTS]}):
            out.setdefault(str(artist_uuid(r["name"])), (r["name"], []))[1].append(r["gid"])
        return out

    def _albums_of(self, gids: list) -> set:
        """MB artists' albums (release_match_key of their groups' and
        releases' titles — on a node fed by slices, of the groups
        MusicBrainz's browse of each artist answers)."""
        memo = frozenset(gids)
        if memo not in self._albums:
            import mb_answers
            from canon.match import release_title_keys
            from discography import release_match_key
            if self.checked:
                albums, waits = set(), False
                for g in gids:
                    a = self._answer("artist_release_groups", self._targets.get(g, g))
                    if a is None:
                        waits = True
                    elif a.known:
                        albums |= {release_match_key(rg["title"])
                                   for rg in mb_answers.artist_release_groups(a.target)} - {None, ""}
                if waits:
                    raise _Wait
            else:
                albums = set().union(*release_title_keys(gids).values())
            self._albums[memo] = albums
        return self._albums[memo]

    def _recordings_of(self, gids: list) -> Dict[str, list]:
        """MB artists' recordings: folded title → [(gid, length ms)]. Read
        only where the album channel did not decide."""
        memo = frozenset(gids)
        if memo not in self._recordings:
            from db_pool import db_query
            titles: Dict[str, list] = defaultdict(list)
            for r in db_query("""
                SELECT DISTINCT r.gid::text AS gid, r.name, r.length FROM mb_artist a
                  JOIN mb_artist_credit_name cn ON cn.artist = a.id
                  JOIN mb_recording r ON r.artist_credit = cn.artist_credit
                 WHERE a.gid = ANY(%(g)s::uuid[])""", {"g": list(gids)}):
                titles[folded(r["name"])].append((r["gid"], r["length"]))
            self._recordings[memo] = titles
        return self._recordings[memo]


def file_identity(f: dict, read_artist) -> Tuple[str, str]:
    """(title, primary artist) a file's track id is made from (CANON-SYNC-1):
    a function of the file and MusicBrainz alone, so two nodes holding the
    file reach one track whatever else each holds or decided before. Its
    title: bound_title — the tag's less the remaster notes, spelt as its
    recording is named where the file is bound and the name says the same
    words (M4), else as MusicBrainz prints it only where the binding is
    confident (the file's recording the track at its position on the release
    its copy is identified to, of a length within TRACK_LENGTH_FIT_S of the
    file's: the owner's word, Q2). Its artist: the tag's, read by fixed rules
    (_ArtistReading), bound or not (Q9) — never a binding's credit: the
    canon runs per artist, so an artist read from what a pass decided (the
    album's group, the binding) chooses the next pass, which decides again,
    and the file went back and forth between two artists' tracks. The place
    in its copy is the occurrence's."""
    seconds = None if f["duration_seconds"] is None else float(f["duration_seconds"])
    return (bound_title(f["title"], f["printed"] or (), f["recording"]),
            read_artist(f["artist"], f["album"], f["kin"], f["title"], seconds))


def identify(files: list, read_artist) -> None:
    """Each file of one copy its identity (f["to"]): its kin are the copy's
    titles under its tag's artist, the title channel of an artist read."""
    kin: Dict[Optional[str], set] = defaultdict(set)
    for f in files:
        kin[f["artist"]].add(f["title"])
    for f in files:
        f["kin"] = sorted(t for t in kin[f["artist"]] if t)
        read_artist.call_asks, read_artist.waited = set(), False
        f["printed"] = read_artist.prints(f)
        f["recording"] = read_artist.recording_name(f)
        f["to"] = file_identity(f, read_artist)
        f["asks"], f["waits"] = read_artist.call_asks, read_artist.waited


def copy_root(directory_path: str) -> str:
    """The folder a copy is: a disc folder's parent ("Box/CD2" → "Box"),
    else the folder itself."""
    path = (directory_path or "").replace("\\", "/").rstrip("/")
    return path.rsplit("/", 1)[0] if dir_disc(path) and "/" in path else path


def _position(disc, number, cue_start) -> tuple:
    return (disc or 1, number, float(cue_start) if cue_start is not None else -1.0)


def batch_places(entries, dir_albums) -> Dict[Tuple[str, float], int]:
    """{(file path, cue start or -1): its place among the batch's positions
    of its copy that carry its title} — a CUE image's slices share their
    image's path. A copy is the folder's album as the folder rule groups it
    (its group key), a disc folder's with its siblings'."""
    copies: Dict[tuple, list] = defaultdict(list)
    for dir_path, md in entries:
        title = md.get("title")
        artist = md.get("artist") or md.get("album_artist")
        album_title, album_artist, track_ov, disc_ov = dir_albums.get(
            md.get("file_path"), (None, None, None, None))
        number = track_ov if track_ov is not None else md.get("track_number")
        if not title or not artist or number is None or album_title is None:
            continue
        disc = disc_ov if disc_ov is not None else md.get("disc_number")
        pos = _position(disc, number, md.get("cue_start_seconds"))
        copies[(copy_root(dir_path), group_key(album_title, album_artist))].append(
            ((md["file_path"], pos[2]), pos, song_key(title, artist)))
    out: Dict[Tuple[str, float], int] = {}
    for files in copies.values():
        places = ordinals((pos, key) for _f, pos, key in files)
        for f, pos, key in files:
            out[f] = places[(pos, key)]
    return out


# The files of the copies of the albums asked, with what their ids are
# made from (file_identity): the file's own tags, as the scanner's import reads
# them (the track credit, else the album's), the name of the recording it is
# bound to (`rec_name`) and the titles MusicBrainz prints for that recording
# where the binding is confident (`printed`: on the copy's release, else on a
# release of the album's group — never a group the AI canon gave, a judgment
# that shapes no id); the track each is on, with its title, its occurrence
# and its primary credit with that artist's MBIDs.
_FILES_SQL = """
    WITH f AS (
        SELECT 'media_files' AS tbl, mf.id, mf.album_variant_id AS v, mf.track_id,
               mf.disc_number, mf.track_number AS n, mf.cue_start_seconds,
               mf.raw_track_name AS title,
               coalesce(nullif(mf.raw_artist, ''), mf.raw_album_artist) AS artist, mf.raw_album AS album,
               mf.recording_mbid::text AS rec, mf.track_total, mf.disc_total, mf.duration_seconds
          FROM media_files mf
        UNION ALL
        SELECT 'hqp_library_files', hf.id, hf.album_variant_id, hf.track_id,
               hf.disc_number, hf.track_number, NULL, hf.raw_track_name,
               coalesce(nullif(hf.raw_artist, ''), hf.raw_album_artist), hf.raw_album, hf.recording_mbid::text,
               NULL, NULL, hf.duration_seconds
          FROM hqp_library_files hf)
    SELECT f.*, f.track_id::text AS track, av.album_id::text AS album_id, av.directory_path,
           av.hqp_endpoint_id, t.title AS track_title, t.occurrence,
           pa.name AS track_artist, pa.id AS track_artist_id, pa.mbids AS track_artist_mbids,
           r.name AS rec_name,
           (SELECT array_agg(ARRAY[rl.gid::text, mt.name] ORDER BY rl.gid)
              FROM mb_track mt JOIN mb_medium md ON md.id = mt.medium
              JOIN mb_release rl ON rl.id = md.release
              JOIN mb_release_group rg ON rg.id = rl.release_group
             WHERE mt.recording = r.id AND mt.position = f.n AND md.position = coalesce(f.disc_number, 1)
               AND mt.length IS NOT NULL AND f.duration_seconds IS NOT NULL
               AND abs(mt.length / 1000.0 - f.duration_seconds) <= :fit
               AND (rl.gid = av.release_mbid
                    OR (av.release_mbid IS NULL AND rg.gid = al.musicbrainz_id
                        AND al.mb_match_confidence IS DISTINCT FROM 'ai'))) AS printed
      FROM f JOIN album_variants av ON av.id = f.v JOIN albums al ON al.id = av.album_id
      JOIN tracks t ON t.id = f.track_id
      LEFT JOIN LATERAL (
           SELECT a.id::text AS id, a.name, (SELECT array_agg(am.mbid::text) FROM artist_mbids am
                            WHERE am.artist_id = a.id) AS mbids
             FROM track_artists ta JOIN artists a ON a.id = ta.artist_id
            WHERE ta.track_id = t.id AND ta.role = 'primary' ORDER BY a.id LIMIT 1) pa ON true
      -- a gid MusicBrainz merged since the file was stamped reads the
      -- recording it went into: a dump holds the target alone (B-265)
      LEFT JOIN mb_recording r ON r.id = coalesce(
           (SELECT r0.id FROM mb_recording r0 WHERE r0.gid = CAST(f.rec AS uuid)),
           (SELECT g.new_id FROM mb_recording_gid_redirect g WHERE g.gid = CAST(f.rec AS uuid)))
     WHERE CAST(:v AS int[]) IS NULL OR av.album_id IN (
           SELECT album_id FROM album_variants WHERE id = ANY(CAST(:v AS int[])))
"""


def _copies(db: Session, variant_ids: Optional[List[int]]) -> Dict[tuple, list]:
    """{copy: its files} — every copy (variant_ids None), or the copies that
    hold one of `variant_ids`, a disc folder's sibling folders with it."""
    copies: Dict[tuple, list] = defaultdict(list)
    files = text(_FILES_SQL)
    # a part reads every file of its variants' albums: an album an earlier
    # part read whole is not taken twice
    read: set = set()
    for part in [None] if variant_ids is None else id_batches(variant_ids):
        albums = set()
        for f in db.execute(files, {"v": part, "fit": TRACK_LENGTH_FIT_S}).mappings():
            if f["album_id"] in read:
                continue
            albums.add(f["album_id"])
            f = dict(f)
            # a file with no track number has no position (the first of its
            # title); with no title tag, the scanner named it from its file name
            f["loose"] = f["n"] is None or f["title"] is None
            f["title"] = f["title"] or f["track_title"]
            f["artist"] = f["artist"] or f["track_artist"]
            f["pos"] = _position(f["disc_number"], 0 if f["loose"] else f["n"], f["cue_start_seconds"])
            f["key"] = song_key(f["title"], f["artist"])
            copies[(f["album_id"], copy_root(f["directory_path"]), f["hqp_endpoint_id"])].append(f)
        read |= albums
    if variant_ids is not None:
        wanted = set(variant_ids)
        copies = {c: fs for c, fs in copies.items() if any(f["v"] in wanted for f in fs)}
    return copies


def places_of(db: Session, variant_ids: Sequence[int], read: Dict[int, tuple]) -> Dict[int, int]:
    """{media file id: its place in its copy} for the rip files of `read`
    ({id: (disc, track number, title, artist)} — what a re-read now reads),
    among their copies' other files as they stand."""
    out: Dict[int, int] = {}
    for files in _copies(db, sorted(set(variant_ids))).values():
        for f in files:
            if f["tbl"] == "media_files" and f["id"] in read:
                disc, number, title, artist = read[f["id"]]
                f["loose"] = number is None or not title
                f["pos"] = _position(disc, 0 if f["loose"] else number, f["cue_start_seconds"])
                f["key"] = song_key(title or f["title"], artist or f["artist"])
        placed = [f for f in files if not f["loose"]]
        places = ordinals((f["pos"], f["key"]) for f in placed)
        for f in placed:
            if f["tbl"] == "media_files" and f["id"] in read:
                out[f["id"]] = places[(f["pos"], f["key"])]
    return out


def _first_lacking(files: list) -> Optional[Tuple[int, int]]:
    """The first (disc, position) a copy lacks: below the highest position
    held or the count the tags declare on a disc it holds, or the first of a
    disc below the highest held or the count declared that it lacks whole.
    None: the copy is held whole. Found in as many steps as the copy has
    files, whatever their tags declare."""
    if not files:
        return None
    by_disc: Dict[int, set] = defaultdict(set)
    totals: Dict[int, int] = defaultdict(int)
    disc_total = 0
    for f in files:
        by_disc[f["pos"][0]].add(f["n"])
        totals[f["pos"][0]] = max(totals[f["pos"][0]], f["track_total"] or 0)
        disc_total = max(disc_total, f["disc_total"] or 0)
    for d in range(1, max(max(by_disc), disc_total) + 1):
        if d not in by_disc:
            return d, 1
        n = next(n for n in itertools.count(1) if n not in by_disc[d])
        if n <= max(max(by_disc[d]), totals[d]):
            return d, n
    return None


def _completion(db: Session, partial: List[Tuple[tuple, list]]) -> Dict[int, int]:
    """{id(file dict): how many earlier positions of its copy the node holds
    no file of carry its title}, read off MusicBrainz: per disc of a copy
    held in part, the medium every bound file of it sits on at its own
    position (the smallest such medium's id where several do); the earlier
    positions are that medium's before the file's, and — where the copy's
    disc is that medium's position on its release and the copy holds another
    disc — the release's earlier media whole (a copy of one disc alone is
    that disc's tracklist: a box's disc kept as an album of its own, and the
    residue, a copy holding the second disc of two alone). A position
    counts when titled alike (titled_alike) and credited as the file's own
    track is. Only files above a position the
    node lacks are read, and the recordings' rows by their MBIDs, a part at a time."""
    asked = []
    for _copy, files in partial:
        lacking = _first_lacking(files)
        asked.extend((files, f) for f in files
                     if f["rec"] and lacking is not None and lacking < f["pos"][:2])
    gids = sorted({f["rec"] for _fs, f in asked})
    if not gids:
        return {}
    on = defaultdict(set)   # recording gid → {(medium, position, credit)}
    for part in id_batches(gids):
        for r in db.execute(text("""
                SELECT x.gid::text AS gid, mt.medium, mt.position, mt.artist_credit
                  FROM unnest(CAST(:g AS uuid[])) x(gid)
                  JOIN mb_track mt ON mt.recording = coalesce(
                       (SELECT r.id FROM mb_recording r WHERE r.gid = x.gid),
                       (SELECT g.new_id FROM mb_recording_gid_redirect g WHERE g.gid = x.gid))"""),
                {"g": part}):
            on[r.gid].add((r.medium, r.position, r.artist_credit))
    picked: Dict[tuple, int] = {}
    for _copy, files in partial:
        for disc in {f["pos"][0] for f in files}:
            media = None
            for f in files:
                if f["pos"][0] == disc and f["rec"] in on:
                    here = {m for m, p, _c in on[f["rec"]] if p == f["n"]}
                    media = here if media is None else media & here
            if media:
                picked[(id(files), disc)] = min(media)
    if not picked:
        return {}
    medium_of = {}
    for part in id_batches(sorted(set(picked.values()))):
        for r in db.execute(text("""
                SELECT md.id AS medium, md.release, md.position AS mpos FROM mb_medium md
                 WHERE md.id = ANY(CAST(:m AS int[]))"""), {"m": part}):
            medium_of[r.medium] = (r.release, r.mpos)
    tracklist = defaultdict(list)   # release → [((medium position, position), name, credit)]
    for part in id_batches(sorted({rel for rel, _p in medium_of.values()})):
        for r in db.execute(text("""
                SELECT md.release, md.position AS mpos, mt.position, mt.name, mt.artist_credit
                  FROM mb_medium md JOIN mb_track mt ON mt.medium = md.id
                 WHERE md.release = ANY(CAST(:r AS int[]))"""), {"r": part}):
            tracklist[r.release].append(((r.mpos, r.position), r.name, r.artist_credit))
    out: Dict[int, int] = {}
    for files, f in asked:
        medium = picked.get((id(files), f["pos"][0]))
        if medium not in medium_of:
            continue
        release, mpos = medium_of[medium]
        own = {c for m, p, c in on.get(f["rec"], ()) if m == medium and p == f["n"]}
        # the copy's discs are the release's media only where the copy holds
        # another disc of that release: one disc of a box kept as an album of
        # its own is that disc's tracklist alone
        whole = f["pos"][0] == mpos and len({fl["pos"][0] for fl in files}) > 1
        held = {fl["pos"][:2] for fl in files}
        here = (mpos, f["n"])
        before = 0
        for (mp, p), name, credit in tracklist[release]:
            if (mp, p) >= here or (mp != mpos and not whole) or credit not in own:
                continue
            if ((mp, p) if whole else (f["pos"][0], p)) in held:
                continue
            before += titled_alike(name, f["title"])
        if before:
            out[id(f)] = before
    return out


def _shared_track(db: Session, f: dict) -> bool:
    """Whether another file is on the file's track."""
    return db.execute(text("""
        SELECT EXISTS (SELECT 1 FROM media_files WHERE track_id = :t AND NOT (:local AND id = :id))
            OR EXISTS (SELECT 1 FROM hqp_library_files WHERE track_id = :t AND (:local OR id <> :id))"""),
        {"t": f["track_id"], "id": f["id"], "local": f["tbl"] == "media_files"}).scalar()


def _stood_for_two(files: list) -> Dict[str, list]:
    """{track: the files of a copy on it one recording of which stands at two
    of the copy's positions} — two positions are two takes, or one said
    twice, and nothing here tells which of the two it is of."""
    at: Dict[tuple, list] = defaultdict(list)
    for f in files:
        if f["rec"]:
            at[str(f["track_id"]), f["rec"]].append(f)
    out: Dict[str, list] = defaultdict(list)
    for (track, _rec), of in at.items():
        if len({f["pos"] for f in of}) > 1:
            out[track].extend(of)
    return out


def _move(db: Session, f: dict, new: str, k: int, title: str, artist: str,
          collapsed: bool, stood: Sequence[dict], parts: bool, st: dict) -> None:
    """One file to the track of its place: a rip by rehome_file_track's split
    (its analysis and its own listens go with it), a file at an HQPlayer by
    its row; the tracklist slot the old track held at its position follows,
    the primary credit is the file's artist, the composers are derived again
    (derive_composers) and both tracks' artists' canon is woken. A renamed
    or merged track brings the old track's other credits along, which named
    the old key: the settle derives who else is on both tracks by their files
    once every one is in its place (credits.derive_featured), and takes off
    the rows of no file's that today's reading contradicts on MusicBrainz's
    evidence (settle_featured).
    A file takes this node's binding of its own recording along where no
    other file of the old track carries it (a peer's is its author's: the
    node's own binding replaces it). Of a track two positions of its copy
    shared (`collapsed`) the bindings no file on it speaks for go, and the
    stamps of `stood`, the files whose one recording stood for both
    positions, wrong for all but one and arbitrary for that one: the canon
    binds each on its own evidence. The phantom
    slots of other recordings a whole move carries are the settle's to send
    on (slots_off_owned), once every file is in its place."""
    from canon.identity import _ensure_artist, _update_track_uuid, carry_stops, rehome_file_track
    from credits import derive_composers, lock_credits
    # the credits' lock before any row: the order every writer of credits
    # takes (credits.CREDITS_LOCK_KEY)
    lock_credits(db)
    if stood:
        for table in ("media_files", "hqp_library_files"):
            db.execute(text(f"UPDATE {table} SET recording_mbid = NULL WHERE id = ANY(:ids)"),
                       {"ids": [s["id"] for s in stood if s["tbl"] == table]})
        db.execute(text("""UPDATE album_variants SET positional_bound = FALSE, release_mbid = NULL,
                                  positional_asked = NULL
                            WHERE positional_bound AND id = ANY(:vs)"""),
                   {"vs": sorted({s["v"] for s in stood})})
        for s in stood:
            s["rec"] = None
    old = str(f["track_id"])
    p = {"old": old, "new": new, "id": f["id"], "rec": f["rec"], "v": f["v"]}
    if f["tbl"] == "media_files":
        got = rehome_file_track(db, f["id"], old, title, artist, split=parts, occurrence=k)
        assert got == new, (got, new)
        db.execute(text("UPDATE media_files SET content_at = now() WHERE id = :id"), p)
    else:
        # the HQPlayer's file as rehome_file_track moves a rip: the last file
        # of its track takes the track whole (listens, slots, analysis)
        a = str(_ensure_artist(db, artist))
        keeps = parts or db.execute(text("""
            SELECT EXISTS (SELECT 1 FROM media_files WHERE track_id = :old)
                OR EXISTS (SELECT 1 FROM hqp_library_files WHERE track_id = :old AND id <> :id)"""),
            p).scalar()
        if keeps:
            db.execute(text("""INSERT INTO tracks (id, title, title_latin, occurrence)
                               VALUES (:id, :t, :tl, :k) ON CONFLICT (id) DO NOTHING"""),
                       {"id": new, "t": title, "tl": latinize(title), "k": k})
            db.execute(text("UPDATE hqp_library_files SET track_id = :new WHERE id = :id"), p)
            carry_stops(db, old, new)
        else:
            existed = db.execute(text("SELECT 1 FROM tracks WHERE id = :new"), p).first()
            _update_track_uuid(db, old, new)
            if not existed:
                db.execute(text("UPDATE tracks SET title = :t, title_latin = :tl, occurrence = :k "
                                "WHERE id = :id"),
                           {"id": new, "t": title, "tl": latinize(title), "k": k})
        db.execute(text("""DELETE FROM track_artists
                            WHERE track_id = :t AND role = 'primary' AND artist_id <> :a"""),
                   {"t": new, "a": a})
        db.execute(text("""INSERT INTO track_artists (track_id, artist_id, role)
                           VALUES (:t, :a, 'primary') ON CONFLICT DO NOTHING"""), {"t": new, "a": a})
    if f["rec"]:
        db.execute(text("""
            UPDATE track_mbids SET track_id = :new
             WHERE recording_mbid = CAST(:rec AS uuid) AND track_id = :old AND NOT imported
               AND NOT EXISTS (SELECT 1 FROM owned_files o
                                WHERE o.track_id = :old AND o.recording_mbid = CAST(:rec AS uuid))"""), p)
    if collapsed:
        db.execute(text("""
            DELETE FROM track_mbids tm WHERE tm.track_id = :old
               AND NOT EXISTS (SELECT 1 FROM owned_files o
                                WHERE o.track_id = :old AND o.recording_mbid = tm.recording_mbid)"""), p)
    db.execute(text("""
        UPDATE album_tracks at SET track_id = :new
          FROM album_variants av
         WHERE av.id = :v AND at.album_id = av.album_id AND at.disc = :d
           AND at.position = :n AND at.track_id = :old"""), {**p, "d": f["pos"][0], "n": f["n"]})
    db.execute(text("""UPDATE artists SET last_mb_sync = NULL
                        WHERE id IN (SELECT artist_id FROM track_artists
                                      WHERE role = 'primary' AND track_id IN (:old, :new))"""), p)
    derive_composers(db, [old, new])
    st["moved"] += 1


# The phantom slots (an album with no copy) of a recording on a track every
# owned file of which is bound to another: a slot of a recording spelt
# otherwise keyed on the track of one title ("Azure‐té" / "Azure‐te"), or
# carried along when a file took its track whole. A file bound to no
# recording tells no slot apart, and a slot with none is told from nothing.
_OFF_OWNED_SQL = """
    SELECT atr.track_id::text AS track_id, atr.album_id::text AS album_id, atr.disc, atr.position,
           rn.name AS recording
      FROM album_tracks atr
      LEFT JOIN {names} rn ON rn.gid = atr.recording_mbid
     WHERE atr.track_id IN (SELECT o.track_id FROM owned_files o {scope})
       AND atr.recording_mbid IS NOT NULL
       AND NOT EXISTS (SELECT 1 FROM album_variants av WHERE av.album_id = atr.album_id)
       AND NOT EXISTS (SELECT 1 FROM owned_files o WHERE o.track_id = atr.track_id
                        AND (o.recording_mbid IS NULL OR NOT {same_not}))
     ORDER BY 1, 2, 3, 4"""


def slots_off_owned(db: Session, tracks: Optional[Sequence[str]] = None) -> Dict[str, int]:
    """The phantom slots of other recordings on owned tracks (all, or those of
    `tracks`), each to its own key (B-267 (d)): the mint's
    (discography.slot_keys) off the release the node holds for its album,
    else the track's credit and place under the title the mint takes from the
    slot's recording's name. A state, not a move: the settle sends on what its
    moves carried, the start (`slots_off_owned_v1`) what any earlier release
    left, and both read the track as it stands, so a node reaches one state
    whichever way it came. A track with no primary credit keeps such a slot
    where its release is not held. Idempotent: a slot on its key is not one."""
    from canon import confirm
    from credits import lock_credits
    from discography import held_slot_keys, move_slots
    if tracks is not None and not tracks:
        return {**move_slots(db, []), "fallback": 0}
    # the credits' lock before the read: the order every writer of credits
    # takes, and no import lays an unbound file on a track between the read
    # and the move
    lock_credits(db)
    names = ("(SELECT mbid AS gid, title AS name FROM mbws_recordings)" if confirm.required()
             else "mb_recording")
    off_owned = text(_OFF_OWNED_SQL.format(
        names=names,
        scope="WHERE o.track_id = ANY(CAST(:tracks AS uuid[]))" if tracks is not None else "",
        same_not=_SAME_RECORDING_NOT.format(a="atr.recording_mbid", b="o.recording_mbid")))
    if tracks is None:
        rows = db.execute(off_owned).mappings().all()
    else:
        # a slot is read off its own track alone: the parts' rows, in the
        # parts' order, are the whole set's
        rows = [r for part in id_batches(sorted(set(tracks)))
                for r in db.execute(off_owned, {"tracks": part}).mappings().all()]
    held: Dict[str, object] = {}
    parts: Dict[str, Optional[dict]] = {}
    moves = []
    fallback = 0
    for r in rows:
        t = r["track_id"]
        if t not in parts:
            parts[t] = _key_parts(db, t)
        if r["album_id"] not in held:
            held[r["album_id"]] = held_slot_keys(r["album_id"], db)
        keys = held[r["album_id"]]
        key = keys.get((r["disc"], r["position"])) if keys else None
        if key is None and parts[t] is not None:
            # the slot's own key where its release is not held: the track it
            # is on, its title as the mint takes it (its recording's name
            # where that says what the title says)
            pt = parts[t]
            title = minted_title(pt["title"], r["recording"])[:500]
            key = {"track_id": str(track_uuid(title, pt["head"]["name"], pt["occurrence"])),
                   "title": title, "occurrence": pt["occurrence"], "head_id": pt["head"]["id"],
                   "head": pt["head"]["name"], "featured": pt["featured"]}
            fallback += key["track_id"] != t
        if key is not None and key["track_id"] != t:
            moves.append((t, r["album_id"], r["disc"], r["position"], key))
    return {**move_slots(db, moves), "fallback": fallback}


# A slot MusicBrainz wrote on an album with a copy, whose recording the
# copies' files hold — on tracks none of which is the slot's: those tracks;
# and whether the album's tracklist holds that recording (by the same
# sameness: a merged MBID is one) at another place too.
_ONTO_COPIES_SQL = """
    SELECT s.track_id::text AS track_id, s.album_id::text AS album_id, s.disc, s.position,
           array_agg(DISTINCT o.track_id::text ORDER BY o.track_id::text) AS onto,
           bool_or(EXISTS (SELECT 1 FROM album_tracks s2
                            WHERE s2.album_id = s.album_id
                              AND s2.recording_mbid IS NOT NULL
                              AND (s2.disc, s2.position) <> (s.disc, s.position)
                              AND (s2.recording_mbid = s.recording_mbid OR NOT {same_slot}))) AS repeated
      FROM album_tracks s
      JOIN album_variants av ON av.album_id = s.album_id
      JOIN owned_files o ON o.album_variant_id = av.id AND o.recording_mbid IS NOT NULL
       AND (o.recording_mbid = s.recording_mbid OR NOT {same_not})
     WHERE s.recording_mbid IS NOT NULL {scope}
     GROUP BY 1, 2, 3, 4
    HAVING NOT bool_or(o.track_id = s.track_id)
     ORDER BY 2, 3, 4, 1"""


def slots_onto_copies(db: Session, albums: Optional[Sequence[str]] = None) -> Dict[str, int]:
    """Each slot MusicBrainz wrote on an album with a copy (all, or those of
    `albums`), onto the track the copy's file of its recording is on (B-299):
    one recording of one album is one track, whatever words its print and
    its file's tag use. The file's track is `file_identity`'s and stays as
    it is; the slot comes to it — the slot's own track merged in where the
    slot alone held it (its listens, analysis and spent demo play with it),
    else the slot re-pointed (discography.move_slots). Within the album, at
    whatever position the copy numbers it: a copy may be another edition.
    A recording the copies hold on several tracks, or the tracklist at
    several places (two positions are two tracks: which one the file is
    is no one's to say here; a merged MBID is the same recording), leaves
    its slots where they are (`ambiguous`). The file's track keeps its
    credits (its primaries are the file's). A moved slot another node
    gave stays `imported`: its place and recording are its author's, its
    track the file's. The mirror of
    `slots_off_owned`, and a state as it is: idempotent, a slot on its
    file's track is not one."""
    from credits import lock_credits
    from discography import move_slots
    if albums is not None and not albums:
        return {**move_slots(db, []), "ambiguous": 0}
    lock_credits(db)
    onto_copies = text(_ONTO_COPIES_SQL.format(
        scope="AND s.album_id = ANY(CAST(:albums AS uuid[]))" if albums is not None else "",
        same_not=_SAME_RECORDING_NOT.format(a="s.recording_mbid", b="o.recording_mbid"),
        same_slot=_SAME_RECORDING_NOT.format(a="s2.recording_mbid", b="s.recording_mbid")))
    if albums is None:
        rows = db.execute(onto_copies).mappings().all()
    else:
        # a slot is read within its own album alone: the parts' rows are the
        # whole set's
        rows = [r for part in id_batches(sorted(set(albums)))
                for r in db.execute(onto_copies, {"albums": part}).mappings().all()]
    parts: Dict[str, Optional[dict]] = {}
    moves = []
    ambiguous = 0
    for r in rows:
        if len(r["onto"]) > 1 or r["repeated"]:
            ambiguous += 1
            logger.debug("slot %s %s/%s: its recording on %d tracks of the copies%s, left where it is",
                         r["album_id"], r["disc"], r["position"], len(r["onto"]),
                         " and at another place of the tracklist" if r["repeated"] else "")
            continue
        onto = r["onto"][0]
        if onto not in parts:
            parts[onto] = _key_parts(db, onto)
        pt = parts[onto]
        if pt is None:
            continue
        moves.append((r["track_id"], r["album_id"], r["disc"], r["position"],
                      {"track_id": onto, "title": pt["title"], "occurrence": pt["occurrence"],
                       "head_id": pt["head"]["id"], "head": pt["head"]["name"],
                       "primaries": pt["primaries"], "featured": pt["featured"]}))
    st = {**move_slots(db, moves), "ambiguous": ambiguous}
    if st["slots"]:
        logger.info("MusicBrainz's slots onto their copies' tracks: %s", st)
    return st


def _key_parts(db: Session, track: str) -> Optional[dict]:
    """A track's title, place and credit, as a slot's key reads them (None
    without a primary credit) — its guests less those only a file's tag names,
    who are on no other track than the file's, and less its first artist, whom
    a move that made him so may have left a guest till the settle's derive."""
    t = db.execute(text("SELECT title, occurrence FROM tracks WHERE id = :t"), {"t": track}).mappings().one()
    credits = db.execute(text("""
        SELECT ta.role::text AS role, a.id::text AS id, a.name FROM track_artists ta
          JOIN artists a ON a.id = ta.artist_id
         WHERE ta.track_id = :t AND ta.source IS DISTINCT FROM 'tag'
         ORDER BY ta.role, a.id"""), {"t": track}).mappings().all()
    head = next((dict(c) for c in credits if c["role"] == "primary"), None)
    if head is None:
        return None
    primaries = [c["id"] for c in credits if c["role"] == "primary"]
    return {"title": t["title"], "occurrence": t["occurrence"], "head": head, "primaries": primaries,
            "featured": [(c["id"], c["name"]) for c in credits
                         if c["role"] == "featured" and c["id"] not in primaries]}


# Two MBIDs that are not one recording: neither merged into the other nor
# both into a third — by the dump's redirect (B-265), or on a node fed by
# slices by MusicBrainz's forward it answered (mbws_answers).
_SAME_RECORDING_NOT = """NOT (
    coalesce((SELECT r.id FROM mb_recording r WHERE r.gid = {a}),
             (SELECT g.new_id FROM mb_recording_gid_redirect g WHERE g.gid = {a}), -1)
    = coalesce((SELECT r.id FROM mb_recording r WHERE r.gid = {b}),
               (SELECT g.new_id FROM mb_recording_gid_redirect g WHERE g.gid = {b}), -2)
    OR coalesce((SELECT w.target FROM mbws_answers w WHERE w.kind = 'recording' AND w.mbid = {a}
                    AND w.status = 'forwarded'), {a})
       = coalesce((SELECT w.target FROM mbws_answers w WHERE w.kind = 'recording' AND w.mbid = {b}
                      AND w.status = 'forwarded'), {b}))"""


def settle_copies(db: Session, variant_ids: Optional[Sequence[int]] = None,
                  complete: bool = False, fresh: frozenset = frozenset(), recredit: bool = False,
                  parted: frozenset = frozenset(), vacated: Iterable[str] = (),
                  credited: Optional[Set[str]] = None) -> dict:
    """Every file of each copy (all, or those holding `variant_ids`) on the
    track its identity (file_identity) and its place name — a place shrunk
    only in a copy held whole (in part, the files alone may not see an
    earlier position). A track whose files all go to one track goes whole
    (its listens with it); one whose files part goes file by file, each
    with its own listens. From the last position down, until nothing moves:
    a track a later position leaves is free for the one that takes its
    place. `complete` reads the positions a copy held in part lacks off
    MusicBrainz (_completion). Idempotent.

    `fresh` names the files ((table, id)) the caller wrote — an import's,
    across its commits: two positions on one track are a collapse to undo,
    the bindings no file of it speaks for gone (_move), only where two of
    them are older than the import; a fresh file at a position its copy held
    already on that track is no collapse.

    `parted` names the copies another album's files just left
    (canon.album_titles): the positions a place was counted from were that
    album's, so it shrinks though the copy is held in part; and a file of
    theirs takes its own listens along from a track other files keep.

    Once every file is in its place, who else is on each track of the copies
    is derived from its files again (credits.derive_featured: their
    recordings' credits, which the canon's pass before this settle bound, and
    their tags), as on each a file left — `vacated` names those the caller's
    own moves left (a re-read's). A move carries the credits of the track its
    file left (renamed, or merged into the one it reaches): the tracks moves
    left or reached lose the featured credits of no file's that today's
    reading contradicts on MusicBrainz's evidence (settle_featured) — with
    `recredit` (a re-read, compound_case_v1) every track of the copies, moved
    or not. `credited` takes the albums that are another artist's now
    (_album_credit_follows)."""
    from credits import derive_featured
    st = {"copies": 0, "moved": 0}
    read = _ArtistReading(db)
    left: Dict[str, set] = defaultdict(set)     # an artist its files left → the artists they went to
    moved_on: set = {str(t) for t in vacated}   # the tracks files left or reached
    vs = None if variant_ids is None else sorted({int(v) for v in variant_ids})
    if vs == []:
        return st
    for _round in range(4):
        moved = st["moved"]
        copies = _copies(db, vs)
        partial = [(c, [f for f in fs if not f["loose"]]) for c, fs in copies.items()
                   if _first_lacking([f for f in fs if not f["loose"]])]
        extra = _completion(db, partial) if complete else {}
        part = {c for c, _fs in partial}
        waiting: Dict[str, set] = defaultdict(set)
        for files in copies.values():
            identify(files, read)
            for f in files:
                if f["waits"]:
                    waiting[str(f["track_artist_id"] or artist_uuid(f["to"][1]))] |= f["asks"]
        # an old track every file of which goes to one track follows them whole
        # (rehome_file_track: listens, sessions, lyrics with it); one whose
        # files part goes file by file, each with its own listens
        dest: Dict[str, set] = defaultdict(set)
        planned = []
        for c, files in copies.items():
            placed = [f for f in files if not f["loose"]]
            if any(f["waits"] for f in files):
                # a copy any file of which waits on MusicBrainz stays as it is
                # — a file's place is read off its copy's other files: the
                # answers' wake settles the copy once, never twice
                for f in files:
                    f["k"], f["new"] = f["occurrence"], str(f["track_id"])
                    dest[str(f["track_id"])].add(f["new"])
                planned.append((c, files))
                continue
            places = ordinals((f["pos"], song_key(*f["to"])) for f in placed)
            for f in files:
                title, artist = f["to"]
                if f["loose"]:
                    # a file at no position keeps the place it was read at
                    # while its identity does (a tag editor cleared its number)
                    same = (normalize(title) == normalize(f["track_title"])
                            and normalize(artist) == normalize(f["track_artist"] or ""))
                    k = f["occurrence"] if same else 1
                else:
                    k = places[(f["pos"], song_key(title, artist))] + extra.get(id(f), 0)
                # a copy held in part never shrinks a place the files alone
                # may not see the start of
                if (k < f["occurrence"] and c in part and f["v"] not in parted
                        and normalize(title) == normalize(f["track_title"])
                        and normalize(artist) == normalize(f["track_artist"] or "")):
                    k = f["occurrence"]
                f["k"], f["new"] = k, str(track_uuid(title, artist, k))
                dest[str(f["track_id"])].add(f["new"])
            planned.append((c, files))
        for c, files in planned:
            on: Dict[str, set] = defaultdict(set)
            older: Dict[str, set] = defaultdict(set)
            for f in files:
                on[str(f["track_id"])].add(f["pos"])
                if (f["tbl"], f["id"]) not in fresh:
                    older[str(f["track_id"])].add(f["pos"])
            stood = _stood_for_two(files)
            touched = False
            for f in sorted(files, key=lambda f: f["pos"], reverse=True):
                t, new = str(f["track_id"]), f["new"]
                if new == t:
                    continue
                # a track merge earlier in the round (the last file of a track
                # takes it whole) may have carried this file already
                now = str(db.execute(text(f"SELECT track_id FROM {f['tbl']} WHERE id = :id"),
                                     {"id": f["id"]}).scalar())
                if now == new:
                    continue
                f["track_id"] = now
                if f["track_artist_id"]:
                    left[f["track_artist_id"]].add(str(artist_uuid(f["to"][1])))
                collapsed = len(on[t]) > 1 and f["pos"] != min(on[t]) and len(older[t]) > 1
                _move(db, f, new, f["k"], *f["to"], collapsed, stood.pop(t, ()) if collapsed else (),
                      len(dest[t]) > 1 or f["v"] in parted and _shared_track(db, f), st)
                moved_on |= {t, new}
                on[t].discard(f["pos"])
                on[new].add(f["pos"])
                touched = True
            st["copies"] += touched
        if st["moved"] == moved:
            break
    _hand_on_facts(db, left)
    their = _album_credit_follows(db, copies, read)
    if credited is not None:
        credited |= their
    # every track of the settled copies, and those their files left: a stamp
    # the pass before this settle wrote tells a slot apart only now, and the
    # artists' facts the hand-on moved are what a key's head is read by
    if vs is None:
        slots_off_owned(db)
        st["slots_onto_copies"] = slots_onto_copies(db)["slots"]
    else:
        # the copies' own files (a copy is its album's folders and their
        # sibling discs, not only the variants named)
        slots_off_owned(db, sorted(moved_on | {str(f["track_id"]) for fs in copies.values() for f in fs}))
        st["slots_onto_copies"] = slots_onto_copies(
            db, sorted({str(f["album_id"]) for fs in copies.values() for f in fs}))["slots"]
    # after the slots' merges, which bring MusicBrainz's credits along: the
    # files' own rows first, which take over a row they also name, then what
    # is left of no file's
    of_copies = {f["new"] for fs in copies.values() for f in fs}
    st["featured"] = derive_featured(db, moved_on | of_copies, read, waiting)
    st["featured_gone"] = settle_featured(db, moved_on | (of_copies if recredit else set()), read)
    # the reading's asks, those of the names a guest's credit waits for too
    _ask_musicbrainz(read.asks, waiting)
    if st["moved"]:
        logger.info("tracks of a copy at their places: %s", st)
    return st


def _given(a: str) -> str:
    """An album whose id is known elsewhere: another node gave the row, or the
    seed picked it."""
    from canon.identity import AUTHORED_ELSEWHERE
    return f"({AUTHORED_ELSEWHERE.format(a=a)} OR EXISTS (SELECT 1 FROM seed_picks sp WHERE sp.album_id = {a}.id))"


# The primary artists the files of the albums' copies credit
_CREDITED = """
    SELECT DISTINCT v.album_id, ta.artist_id FROM album_variants v
      JOIN owned_files f ON f.album_variant_id = v.id
      JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'"""

# A primary artist (aa) of an album (a) whose files credit another of its, and not him
_OF_NO_FILE = """(NOT EXISTS (SELECT 1 FROM credited c WHERE c.album_id = a.id AND c.artist_id = aa.artist_id)
                  AND EXISTS (SELECT 1 FROM album_artists o JOIN credited c USING (album_id, artist_id)
                               WHERE o.album_id = a.id AND o.role = 'primary'))"""

# The albums (all, or those of `:copies`) that are under one artist, those of
# no file left out (_artists_of_files takes them off), and their group (the
# evidence's, not the AI canon's). No given one, and none of a special-purpose
# artist (Various Artists), who is nobody.
_CREDITED_ALBUMS_SQL = f"""
    WITH its AS MATERIALIZED (
        SELECT DISTINCT album_id FROM album_variants
         WHERE CAST(:copies AS int[]) IS NULL OR id = ANY(CAST(:copies AS int[]))),
    credited AS MATERIALIZED ({_CREDITED} WHERE v.album_id IN (SELECT album_id FROM its))
    SELECT a.id::text AS album, a.title, min(ar.name) AS name,
           CASE WHEN a.mb_match_confidence IS DISTINCT FROM 'ai' THEN a.musicbrainz_id::text END AS grp
      FROM albums a
      JOIN album_artists aa ON aa.album_id = a.id AND aa.role = 'primary' AND NOT {_OF_NO_FILE}
      JOIN artists ar ON ar.id = aa.artist_id
     WHERE a.id IN (SELECT album_id FROM its) AND NOT a.loose AND NOT {{given}}
     GROUP BY a.id
    HAVING count(*) = 1 AND NOT bool_or(EXISTS (SELECT 1 FROM artist_mbids am
                                WHERE am.artist_id = ar.id AND am.mbid = ANY(CAST(:nobody AS uuid[]))))
     ORDER BY a.id"""


def ids_of_a_tag(db: Session, copies: Optional[Sequence[int]] = None) -> List[Tuple[str, str]]:
    """(album, the id its title and artist make) of the albums (all, or those
    of `copies`) whose id is not that one: it is still made with their tags'
    credit though they are under another artist. An album's id is its title
    and its first artist's name (uuid_utils.album_uuid), the scanner has only
    the tag's, and a reading that puts the files under a name inside it ("X,
    Y & Z" → X) or MusicBrainz's own (_album_credit_follows) leaves the id
    behind. Only a row of the same release group is this album: one of
    another group, or of none, keeps the id, and the album its own. One with
    no group itself is no record MusicBrainz's evidence knows and keeps the
    tag's id, by which its next copy finds it — unless the copies of that
    very tag are at the other row already, which it joins as it would have by
    the id they had."""
    from canon.match import SPECIAL_PURPOSE_ARTISTS
    due = [(r["album"], str(album_uuid(r["title"], r["name"])), r["grp"]) for r in db.execute(
        text(_CREDITED_ALBUMS_SQL.format(given=_given("a"))),
        {"copies": None if copies is None else list(copies),
         "nobody": list(SPECIAL_PURPOSE_ARTISTS)}).mappings()]
    due = [d for d in due if d[0] != d[1]]
    if not due:
        return []
    there: Dict[str, Optional[str]] = {}
    of_tag: Set[Tuple[str, str]] = set()
    for r in db.execute(text("""
            SELECT a.id::text AS id, a.title, a.musicbrainz_id::text AS grp,
                   ARRAY(SELECT DISTINCT v.raw_artist FROM album_variants v
                          WHERE v.album_id = a.id AND v.raw_artist IS NOT NULL) AS tags
              FROM albums a WHERE a.id = ANY(CAST(:ids AS uuid[]))"""),
            {"ids": [new for _album, new, _group in due]}).mappings():
        there[r["id"]] = r["grp"]
        of_tag |= {(r["id"], str(album_uuid(r["title"], t))) for t in r["tags"]}
    got = []
    for album, new, group in sorted(due, key=lambda d: (d[2] is None, d[0])):
        # (the first of two such albums of one id is the row the second meets)
        if group is not None and there.setdefault(new, group) == group:
            of_tag.add((new, album))
        elif group is not None or (new, album) not in of_tag:
            continue
        got.append((album, new))
    return got


def _artists_of_files(db: Session, albums: Sequence[str]) -> List[str]:
    """An owned album's artists are its files' (discography.fold_group_rows):
    of these albums, those left without a primary artist no file of theirs
    credits, where another is one a file does. A copy that comes to the id of
    its group's phantom, or goes into it, finds MusicBrainz's others there:
    they are its album_credits, and the album would be the first of them by
    id to every pick (card_names._BY_ARTIST dealt it a name's id of his).
    Never a given album's."""
    return sorted(set(db.execute(text(f"""
        WITH credited AS ({_CREDITED} WHERE v.album_id = ANY(CAST(:albums AS uuid[])))
        DELETE FROM album_artists aa USING albums a
         WHERE a.id = aa.album_id AND a.id = ANY(CAST(:albums AS uuid[])) AND aa.role = 'primary'
           AND NOT a.loose AND NOT {_given("a")} AND {_OF_NO_FILE}
        RETURNING aa.album_id::text"""), {"albums": list(albums)}).scalars()))


def ids_follow_artists(db: Session, copies: Sequence[int], credited: Iterable[str] = ()) -> Tuple[int, Set[str]]:
    """The albums of `copies` whose id is a tag's (ids_of_a_tag) take the id
    their artist makes, as an artist's rename re-keys his albums
    (canon.identity.recanonicalize_artist), into the row of that id where one
    stands: the group's phantom, a seed pick, another copy's card. Left apart
    the two were one record twice on the artist's page, owned and missing, and
    nothing folds a pick into the copy's (discography.fold_group_rows). The
    merged album's slots go onto its copies' tracks. First, the albums'
    artists are their files' (_artists_of_files). Returns how many took an
    id, and the artists of the files of every album changed, of `credited`
    too (settle_copies): due again, for a card that took another's copies in,
    or is another artist's now, is to be dealt with its fellows. The caller
    commits."""
    from canon.identity import _update_album_uuid
    from credits import lock_credits
    lock_credits(db)
    changed = set(credited) | set(_artists_of_files(db, db.execute(text(
        "SELECT DISTINCT album_id::text FROM album_variants WHERE id = ANY(CAST(:c AS int[]))"),
        {"c": list(copies)}).scalars().all()))
    due = ids_of_a_tag(db, copies)
    for album, new in due:
        _update_album_uuid(db, album, new)
    if due:
        taken = sorted({new for _album, new in due})
        slots_onto_copies(db, taken)
        logger.info("albums under the id their artist makes, no longer the tag's: %d", len(due))
        changed = changed - {album for album, _new in due} | set(taken)
    if not changed:
        return 0, set()
    return len(due), set(db.execute(text("""
        SELECT DISTINCT ta.artist_id::text FROM album_variants v
          JOIN owned_files f ON f.album_variant_id = v.id
          JOIN track_artists ta ON ta.track_id = f.track_id AND ta.role = 'primary'
         WHERE v.album_id = ANY(CAST(:a AS uuid[]))"""), {"a": sorted(changed)}).scalars())


# A track's featured credits of no file's (the mint's, a share's, an earlier
# release's), where an owned file is on it; its files' tag artists.
_FEATURED_SQL = """
    SELECT ta.track_id::text AS track, ta.artist_id::text AS artist FROM track_artists ta
     WHERE ta.role = 'featured' AND ta.source IS NULL AND ta.track_id = ANY(CAST(:t AS uuid[]))
       AND EXISTS (SELECT 1 FROM owned_files o WHERE o.track_id = ta.track_id)"""
_TAG_ARTISTS_SQL = """
    SELECT track_id::text AS track, coalesce(nullif(raw_artist, ''), raw_album_artist) AS artist
      FROM media_files WHERE track_id = ANY(CAST(:t AS uuid[]))
    UNION
    SELECT track_id::text, coalesce(nullif(raw_artist, ''), raw_album_artist)
      FROM hqp_library_files WHERE track_id = ANY(CAST(:t AS uuid[]))"""


def settle_featured(db: Session, tracks: Iterable[str], read: Optional[_ArtistReading] = None) -> int:
    """The featured credits of `tracks` with no source — the mint's, a
    share's, an earlier release's — that today's reading contradicts on
    MusicBrainz's evidence, gone; every other stays, and none is added: who a
    file names beside its artist is credits.derive_featured's, which writes
    and lets go its own rows alone (`track_artists.source`, TAG-CREDITS-2,
    2026-12-23). The tag artist of each of a track's
    files is cut as the reading cuts it before its "&" and commas
    (_ArtistReading.segments, each segment then at its separators); a
    row is contradicted where the tag spells it as a span (_places) that
    overlaps, without containing it, a part of today's cut MusicBrainz
    registers whole — inside it ("Levan" of "Michael & Levan & Stiven
    Rivic", "Like Mike" of "Dimitri Vegas & Like Mike, Diplo & Fatboy Slim
    feat. …", "The Hurricanes" of "Johnny And The Hurricanes") or across
    its edge ("Eli, Sean Doron" of "Jos & Eli, Sean Doron & Jenia"), unless
    MusicBrainz registers the straddling span whole too (two of its names
    that disagree on the cut are no evidence against either). A row
    goes where every span any tag of its track spells it as is contradicted
    so and MusicBrainz's credit of no slot on the track names it (the mint's
    key, discography.held_slot_keys). A row no tag spells stays ("Wisdome"
    on Earth, Wind & Fire's "Let's Groove"), and so does a
    part a reading leaves undecided ("Archie Belov" of "John Noir & Archie
    Belov", John Noir unknown to MusicBrainz) or reads on its own
    ("Diplo"). A track a contradicting part's answer waits for (a node fed
    by slices), or its tag's cut, or a slot of which this node holds no key
    for, keeps its rows until a later move or re-read reaches it. Only a track an owned
    file is on. Returns the rows gone.

    The writer behind a move (settle_copies: a renamed or merged track
    carries the old track's rows, which named the old key) and behind a
    re-read (`recredit`) — CANON-WITH-3, 2026-12-21: on the master the rows
    of 0.3.14's cut stayed on the tracks compound_case_v1 moved. On positive
    evidence alone since CANON-WITH-4 (the same day, before a release
    carried the step): a row went for no reading naming it, and of the 45
    the third rehearsal's step took off nothing contradicts 25, right
    credits among them."""
    from canon.content import compound_runs
    from canon.match import registered_whole
    from credits import lock_credits, slot_guests
    ids = sorted({str(t) for t in tracks if t})
    if not ids:
        return 0
    # the credits' lock before the read: the order every writer of credits takes
    lock_credits(db)
    featured: Dict[str, set] = defaultdict(set)
    for part in id_batches(ids):
        for r in db.execute(text(_FEATURED_SQL), {"t": part}):
            featured[r.track].add(r.artist)
    if not featured:
        return 0
    read = read or _ArtistReading(db)
    tags: Dict[str, set] = defaultdict(set)
    for part in id_batches(sorted(featured)):
        for r in db.execute(text(_TAG_ARTISTS_SQL), {"t": part}):
            if r.artist:
                tags[r.track].add(r.artist)
    segments: Dict[str, List[str]] = {}
    for a in sorted(set().union(*tags.values())):
        try:
            segments[a] = read.segments(a)
        except _Wait:
            for t in [t for t in featured if a in tags[t]]:
                del featured[t]
    registered = registered_whole({r for ss in segments.values() for s in ss for r in compound_runs(s) | {s}})
    places = {s: _places(s, registered) for ss in segments.values() for s in ss}
    crossed_on = {t: _crossed(featured[t], [places[s] for a in sorted(tags[t]) for s in segments[a]])
                  for t in sorted(featured)}
    crossed_on = {t: crossed for t, crossed in crossed_on.items() if crossed}
    named, unkeyed = slot_guests(db, list(crossed_on))
    gone = []
    for t, crossed in crossed_on.items():
        if t in unkeyed:
            continue
        rows = sorted(crossed.keys() - named[t])
        # every answer the track lacks asked at once; it keeps its rows while
        # one is not here
        held: Dict[str, Optional[bool]] = {}
        for p, gids in sorted({(p, tuple(g)) for a in rows for c in crossed[a] for p, g in c}):
            try:
                held[p] = read.registers(p, list(gids))
            except _Wait:
                held[p] = None
        if None not in held.values():
            gone += [(t, a) for a in rows if all(any(held[p] for p, _g in c) for c in crossed[a])]
    if gone:
        db.execute(text("""
            DELETE FROM track_artists ta
             USING unnest(CAST(:t AS uuid[]), CAST(:a AS uuid[])) AS x(track_id, artist_id)
             WHERE ta.track_id = x.track_id AND ta.artist_id = x.artist_id AND ta.role = 'featured'"""),
                   {"t": [t for t, _a in gone], "a": [a for _t, a in gone]})
        logger.info("featured credits today's reading contradicts, gone: %d on %d tracks",
                    len(gone), len({t for t, _a in gone}))
    return len(gone)


def _places(segment: str, registered: dict) -> Tuple[Dict[str, set], list, set]:
    """A segment's spans — each run i..j-1 of the pieces its separators cut
    it into (canon.content._cut), one piece and the whole too — by the rows
    they spell, keyed as the reading keys a part as written (artist_uuid,
    its joining word in any spelling): {row id: {(i, j)}}; the parts of
    today's cut MusicBrainz registers whole, [((i, j), part, gids)]: the
    segment itself, else the runs compound_parts takes; and every run
    MusicBrainz registers whole, {(i, j)} (`registered`, registered_whole's
    answer for the segment and its runs)."""
    from canon.content import _cut, compound_parts_at
    from desktop.p2p.mb_slice_queries import joiner_spellings
    pieces, runs = _cut(segment)
    spans: Dict[str, set] = defaultdict(set)
    for i in range(len(pieces)):
        for j in range(i + 1, len(pieces) + 1):
            for v in joiner_spellings(segment[pieces[i][0]:pieces[j - 1][1]]):
                spans[str(artist_uuid(v))].add((i, j))
    whole = registered.get(segment)
    parts = ([((0, len(pieces)), segment, whole)] if whole
             else [p for p in compound_parts_at(segment, registered) if p[2]])
    return spans, parts, {at for at, run in runs.items() if run in registered}


def _crossed(rows: set, places: list) -> Dict[str, list]:
    """Of a track's featured `rows`, those its tags spell (`places`, _places
    of each of their segments) only as spans that each overlap a part
    MusicBrainz registers whole without containing it — inside the part, or
    across its edge where MusicBrainz does not register the span whole too
    (two of its names that disagree on the cut are no evidence against
    either): {row: per span, the [(part, gids)] it so overlaps}."""
    out: Dict[str, list] = defaultdict(list)
    for spans, parts, held in places:
        for row in rows & spans.keys():
            out[row] += [[(p, gids) for (k, l), p, gids in parts
                          if max(i, k) < min(j, l) and not (i <= k and l <= j)
                          and (k <= i and j <= l or (i, j) not in held)]
                         for i, j in spans[row]]
    return {row: crossed for row, crossed in out.items() if all(crossed)}


def _hand_on_facts(db: Session, left: Dict[str, set]) -> None:
    """An artist row every owned file left, all for one other row: the facts
    the canon wrote on it (its MBIDs: the canon binds the row the tag names,
    the reading names the files MusicBrainz's way) go with them to that row,
    where it holds none of its own. Never between rows of different files.
    A binding names an artist, so an MBID goes only to a row MusicBrainz
    names that artist by, as the row is keyed (artist_uuid): its name (the
    binding's own, the catalogue's or MusicBrainz's answer's), or an alias
    where the row's name is no compound — as the reading reads one (a
    collaboration's "X and Y" is an alias MusicBrainz redirects onto a
    member). The head of a compound the reading cut otherwise, or the artist
    the files were re-tagged as, is someone else: the MBID stays on the row
    the canon bound, and the new row's own pass binds it by its own evidence
    (CANON-WITH-2, 2026-12-21: the MBID of the band "Flowers and Sea
    Creatures" went on to the row "Flowers")."""
    from canon.content import _VA_GID, _VA_NAME
    from canon.match import _PHANTOM_SEP
    to = {old: next(iter(new)) for old, new in left.items() if len(new) == 1 and old not in new}
    if not to:
        return
    compound = {r.id for r in db.execute(text("SELECT id::text AS id, name FROM artists "
                                              "WHERE id = ANY(CAST(:ids AS uuid[]))"),
                                         {"ids": sorted(set(to.values()))})
                if re.search(_PHANTOM_SEP, r.name, re.IGNORECASE)}
    named: Dict[str, list] = defaultdict(list)
    # Various Artists is named as the reading names it, whatever a slice says
    for r in db.execute(text("""
            SELECT am.artist_id::text AS old, am.mbid::text AS mbid,
                   ARRAY(SELECT am.name WHERE am.name IS NOT NULL
                         UNION SELECT CAST(:va_name AS text) WHERE am.mbid = CAST(:va AS uuid)
                         UNION SELECT m.name FROM mb_artist m WHERE m.gid = am.mbid
                         UNION SELECT w.name FROM mbws_artists w WHERE w.mbid = am.mbid) AS names,
                   ARRAY(SELECT al.name FROM mb_artist m JOIN mb_artist_alias al ON al.artist = m.id
                          WHERE m.gid = am.mbid
                         UNION SELECT wa.name FROM mbws_artist_aliases wa WHERE wa.artist = am.mbid) AS aliases
              FROM artist_mbids am
             WHERE am.artist_id = ANY(CAST(:olds AS uuid[]))"""),
                        {"olds": list(to), "va": _VA_GID, "va_name": _VA_NAME}):
        new = to[r.old]
        names = r.names if new in compound else r.names + r.aliases
        if any(str(artist_uuid(n)) == new for n in names):
            named[r.old].append(r.mbid)
    for old, new in to.items():
        if not named[old]:
            continue
        db.execute(text("""
            UPDATE artist_mbids SET artist_id = CAST(:new AS uuid)
             WHERE artist_id = CAST(:old AS uuid) AND mbid = ANY(CAST(:mbids AS uuid[]))
               AND NOT EXISTS (SELECT 1 FROM artist_mbids WHERE artist_id = CAST(:new AS uuid))
               AND NOT EXISTS (SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                                WHERE ta.artist_id = CAST(:old AS uuid) AND ta.role = 'primary')"""),
                   {"old": old, "new": new, "mbids": named[old]})


def _album_credit_follows(db: Session, copies: Dict[tuple, list], read: _ArtistReading) -> Set[str]:
    """An album credited to its files' own tag artist (the credit the scanner
    minted from the album artist tag, the spelling of every file's artist)
    is credited to the row the reading put those files on: the canon's album
    layer runs per album artist, so an album left under the tag's spelling
    while its tracks went to MusicBrainz's name was never bound ("Kimiko
    Ishizaka" → "Kimiko Douglass-Ishizaka"): only a credit row that names no
    owned file's track. So does one credited to the first name of its own
    credit tag, cut at a joining word until a slice brought the name it stands
    inside ("Boy" → "Boy Meets Girl"), under the tag's spelling or as
    MusicBrainz names him ("Bjork vs. …" → "Björk"): the album came to that row
    by this same rule, so there only the album's own files hold it, whatever
    else he owns, and his MBID does not go along. Never a copy that waits.
    Returns the albums that are another's now."""
    albums: Dict[str, Tuple[set, set]] = {}
    for files in copies.values():
        if any(f["waits"] for f in files):
            continue
        for f in files:
            ys, raws = albums.setdefault(f["album_id"], (set(), set()))
            ys.add(str(artist_uuid(f["to"][1])))
            raws.add(normalize(f["artist"] or ""))
    one = {a: (next(iter(ys)), raws) for a, (ys, raws) in albums.items() if len(ys) == 1}
    followed: Set[str] = set()
    if not one:
        return followed
    rows = [r for part in id_batches(sorted(one)) for r in db.execute(text("""
        SELECT aa.album_id::text AS album, aa.artist_id::text AS artist, a.name,
               ARRAY(SELECT DISTINCT av.raw_artist FROM album_variants av
                      WHERE av.album_id = aa.album_id AND av.raw_artist IS NOT NULL) AS tags
          FROM album_artists aa JOIN artists a ON a.id = aa.artist_id
         WHERE aa.album_id = ANY(CAST(:ids AS uuid[])) AND aa.role = 'primary'"""),
                      {"ids": part}).mappings().all()]
    for r in rows:
        y, raws = one[r["album"]]
        tags = {normalize(t): t for t in r["tags"]}
        if r["artist"] == y:
            continue
        spelt = raws == {normalize(r["name"])}
        if not spelt and not (len(tags) == 1 and tags.keys() <= raws
                              and r["artist"] in read.firsts(next(iter(tags.values())))):
            continue
        followed |= set(db.execute(text("""
            UPDATE album_artists aa SET artist_id = CAST(:y AS uuid), mbid = CASE WHEN :spelt THEN aa.mbid END
             WHERE aa.album_id = CAST(:al AS uuid) AND aa.role = 'primary' AND aa.artist_id = CAST(:x AS uuid)
               AND EXISTS (SELECT 1 FROM artists WHERE id = CAST(:y AS uuid))
               AND NOT EXISTS (SELECT 1 FROM album_artists o WHERE o.album_id = aa.album_id
                                  AND o.role = 'primary' AND o.artist_id = CAST(:y AS uuid))
               AND NOT EXISTS (SELECT 1 FROM track_artists ta JOIN owned_files f ON f.track_id = ta.track_id
                                WHERE ta.artist_id = CAST(:x AS uuid) AND ta.role = 'primary'
                                  AND (:spelt OR f.album_variant_id IN (
                                       SELECT id FROM album_variants WHERE album_id = aa.album_id)))
            RETURNING aa.album_id::text"""),
                   {"y": y, "al": r["album"], "x": r["artist"], "spelt": spelt}).scalars())
    return followed


def _ask_musicbrainz(asks: set, waiting: Dict[str, set]) -> None:
    """A node fed by slices: what MusicBrainz must answer before a file's
    artist or title counts, queued for the artist the file is on meanwhile —
    its answers wake that artist's canon, whose pass ends by settling the
    copy (main._register_mb_wakers: "owned_artist") —, and an answer found
    old asked again for nobody."""
    import mb_answers
    if not asks:
        return
    for artist, items in waiting.items():
        mb_answers.enqueue(sorted(items), mb_answers.PRIORITY_OWNED, "owned_artist", artist)
    rest = asks - set().union(*waiting.values()) if waiting else asks
    if rest:
        mb_answers.enqueue(sorted(rest), mb_answers.PRIORITY_OWNED)


def settle_slots(conn, album_ids: Optional[Sequence[str]] = None) -> dict:
    """Within each album (all, or `album_ids`), the tracklist slots of one
    track at two positions or more: each later slot moves to its title's
    place in the album's tracklist — the track minted for it (title, its
    credits, `occurrence`) where none is. A slot is re-pointed in place.
    Set-based for the phantom layer's size; idempotent. On `conn`'s
    transaction; the caller commits."""
    st = {"albums": 0, "slots": 0, "tracks": 0}
    ids = None if album_ids is None else sorted({str(a) for a in album_ids})
    if ids == []:
        return st
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        return _settle_slots(cur, ids, st)


# The (album, track) pairs of one track at two slots or more whose album
# holds no copy with a file of it: an owned copy's positions are its files'
# (settle_copies), and two copies of one recording at two positions (one
# identity, file_identity) hold one track at two slots by design.
_SHARED_SLOTS_SQL = """
    SELECT at.album_id, at.track_id FROM album_tracks at
     WHERE (CAST(%(a)s AS uuid[]) IS NULL OR at.album_id = ANY(CAST(%(a)s AS uuid[])))
     GROUP BY at.album_id, at.track_id HAVING count(*) > 1
       AND NOT EXISTS (SELECT 1 FROM owned_files f JOIN album_variants av ON av.id = f.album_variant_id
                        WHERE av.album_id = at.album_id AND f.track_id = at.track_id)
"""


def _settle_slots(cur, ids, st: dict) -> dict:
    # the albums read a part at a time (db_pool.ID_BATCH, MEM-BOUND-1), in
    # their order: a slot's group is its album's, and what moves is decided
    # once over them all
    by_album: Dict[str, list] = defaultdict(list)
    for part in [None] if ids is None else id_batches(ids):
        cur.execute(f"""
            WITH g AS ({_SHARED_SLOTS_SQL})
            SELECT at.id, at.album_id::text AS album_id, at.disc, at.position,
                   at.track_id::text AS track_id, t.title,
                   gs.track_id IS NOT NULL AS shared,
                   (SELECT a.name FROM track_artists ta JOIN artists a ON a.id = ta.artist_id
                     WHERE ta.track_id = t.id AND ta.role = 'primary' ORDER BY a.id LIMIT 1) AS artist
              FROM album_tracks at JOIN (SELECT DISTINCT album_id FROM g) ga ON ga.album_id = at.album_id
              LEFT JOIN g gs ON gs.album_id = at.album_id AND gs.track_id = at.track_id
              JOIN tracks t ON t.id = at.track_id
             ORDER BY at.album_id, at.disc, at.position""", {"a": part})
        for r in cur.fetchall():
            by_album[r["album_id"]].append(r)
    moves: List[tuple] = []
    new_tracks: Dict[str, tuple] = {}
    for album, slots in by_album.items():
        st["albums"] += 1
        named = [s for s in slots if s["artist"]]
        places = ordinals(((s["disc"], s["position"]), song_key(s["title"], s["artist"]))
                          for s in named)
        seen = set()
        for s in named:
            if not s["shared"]:
                continue
            if s["track_id"] not in seen:
                seen.add(s["track_id"])
                continue
            k = places[((s["disc"], s["position"]), song_key(s["title"], s["artist"]))]
            target = str(track_uuid(s["title"], s["artist"], k))
            if k == 1 or target == s["track_id"]:
                continue
            moves.append((s["id"], target))
            new_tracks.setdefault(target, (s["track_id"], s["title"], k))
    if not moves:
        return st
    rows = [(t, title, latinize(title), k) for t, (_old, title, k) in new_tracks.items()]
    st["tracks"] = len(psycopg2.extras.execute_values(cur, """
        INSERT INTO tracks (id, title, title_latin, occurrence) VALUES %s
        ON CONFLICT (id) DO NOTHING RETURNING id""", rows,
        template="(%s::uuid, %s, %s, %s)", page_size=500, fetch=True))
    psycopg2.extras.execute_values(cur, """
        INSERT INTO track_artists (track_id, artist_id, role)
        SELECT x.new, ta.artist_id, ta.role
          FROM (VALUES %s) AS x(new, old) JOIN track_artists ta ON ta.track_id = x.old
         WHERE ta.source IS DISTINCT FROM 'tag'      -- a tag's guest is on its file's track alone
        ON CONFLICT DO NOTHING""",
        [(t, old) for t, (old, _title, _k) in new_tracks.items()],
        template="(%s::uuid, %s::uuid)", page_size=500)
    psycopg2.extras.execute_values(cur, """
        UPDATE album_tracks at SET track_id = x.track_id
          FROM (VALUES %s) AS x(id, track_id) WHERE at.id = x.id""",
        moves, template="(%s::bigint, %s::uuid)", page_size=500)
    st["slots"] = len(moves)
    logger.info("tracklist slots of one track at two positions split: %s", st)
    return st
