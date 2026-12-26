"""What an artist's cards are called and which copies are one (canon.card_names,
CARD-NAME-1): the rule alone, over copies, groups and releases made up here."""

import random
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
for p in (REPO, REPO / "backend"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

pytest.importorskip("sqlalchemy")

from canon import card_names as cn  # noqa: E402

BAND = "Oak Assembly"
SONGS = ["Overture", "Harbour", "Night Bus", "Wheat", "Tin Roof", "Nadia", "Salt", "Kingfisher", "Last Bus", "Low Water"]
MORE = ["Lantern", "Ferry", "Cinder", "Marl"]
OTHERS = ["Slate", "Quarry", "Ember", "Thaw", "Gale"]


def song(title, n, disc=1, key="", seconds=None):
    """A song; `key`: whose take of it."""
    seconds = seconds or 150 + sum(i * ord(c) for i, c in enumerate(title, 3)) % 211 + 7 * len(key)
    return cn.Song(disc, n, title.lower(), float(seconds), f"{key}/{title}", f"{key}/{title}")


def songs(titles, disc=1, key=""):
    return [song(t, n, disc, key) for n, t in enumerate(titles, 1)]


def discs_of(copies, group, weights):
    """{a copy: its disc}, or {(a copy, its files' own number): the disc} where it holds several."""
    return {(c.id, own) if len(c.discs) > 1 else c.id: disc
            for (c, own), disc in cn.disc_numbers(copies, group, weights).items()}


def ids(edition) -> tuple:
    return tuple(sorted(c.id for c in edition.copies))


class Shelf:
    """An artist's cards and what MusicBrainz has of them."""

    def __init__(self):
        self.cards, self.copies, self.groups, self.elsewhere = [], {}, {}, set()

    def group(self, name, releases, key="", comment=None, kind="Album", known=False):
        """`releases`: (its title, [the titles of each disc], its year)."""
        mbid = f"group {key or name}"
        made = [cn.Release(f"{mbid} {n} {title}", title, [s for d, disc in enumerate(discs, 1)
                                                         for s in songs(disc, d, key or name)], year)
                for n, (title, discs, year) in enumerate(releases)]
        self.groups[mbid] = cn.Group(mbid, name, comment, kind, min((r.year for r in made if r.year), default=None),
                                     made, known)
        return mbid

    def own(self, tag, titles, group=None, key="", card=None, disc=1, folder=None, tier="overlap_verified",
            year=None, given=False):
        """A copy, on a card of its own or on the `card` of another's tag;
        `titles` its songs, or {its files' number: the disc's songs}."""
        card = card or tag
        if card not in self.copies:
            self.cards.append(cn.Card(card, card, group, tier if group else None, tier == "ai", "artist", BAND, given))
            self.copies[card] = []
        n = sum(map(len, self.copies.values())) + 1
        key = key or (self.groups[group].name if group else "own")
        held = titles if isinstance(titles, dict) else {disc: titles}
        self.copies[card].append(cn.Copy(n, card, tag, BAND, folder or f"/music/{BAND}/{tag}",
                                         [s for d, listed in held.items() for s in songs(listed, d, key)], year))
        return n

    def weights(self):
        return cn._Weights(
            self.groups, lambda recordings, n, group: (group, tuple(recordings)) in self.elsewhere,
            lambda titles, group: any("(Live)" in t for t in titles),
            lambda said, group: {g: x for g, x in self.groups.items() if g != group
                                 and any(cn.names_edition(x.name, words) for words in said)})

    def deal(self, seed=0, **kw):
        cards = list(self.cards)
        random.Random(seed).shuffle(cards)
        return cn.deal(cards, self.copies, self.weights(), BAND, **kw)

    def named(self, **kw):
        """{the copies of a card: its name}, the same whatever comes first."""
        dealt = [{ids(e): e.name for e in self.deal(seed, **kw)} for seed in range(6)]
        assert all(d == dealt[0] for d in dealt)
        assert len(set(dealt[0].values())) == len(dealt[0])
        return dealt[0]


@pytest.fixture
def shelf():
    return Shelf()


@pytest.fixture
def tidewater(shelf):
    """A record MusicBrainz has in two editions."""
    return shelf.group("Tidewater", [("Tidewater", [SONGS], 2004), ("Tidewater (Anniversary Edition)", [SONGS + MORE], 2014)])


# -- the plain title, and the words of the others ----------------------------------

def test_the_plain_title_is_of_the_edition_whose_tag_is_the_title(shelf, tidewater):
    a = shelf.own("Tidewater", SONGS, tidewater)
    b = shelf.own("Tidewater [Box]", SONGS + MORE, tidewater)
    assert shelf.named() == {(a,): "Tidewater", (b,): "Tidewater (Anniversary Edition)"}


def test_an_edition_owned_alone_has_the_plain_title(shelf, tidewater):
    a = shelf.own("Tidewater (Promo)", SONGS, tidewater)
    assert shelf.named() == {(a,): "Tidewater"}


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("known", [False, True])
def test_a_record_s_only_edition_leaves_the_title_to_the_record_tagged_so(shelf, grouped, known):
    """The single beside its remixes, whether MusicBrainz knows the single or not."""
    remixes = shelf.group("Quarry", [("Quarry: The Remixes", [OTHERS], 2003)], known=known)
    single = shelf.group("Quarry", [("Quarry", [SONGS[:1]], 2004)], key="single", kind="Single") if grouped else None
    a = shelf.own("Quarry (Remixes)", OTHERS, remixes)
    b = shelf.own("Quarry", SONGS[:1], single)
    if known:
        assert shelf.named()[a,] == "Quarry"
    else:
        assert shelf.named() == {(a,): "Quarry (The Remixes)", (b,): "Quarry"}


@pytest.mark.parametrize("known", [False, True])
def test_a_title_no_tag_is_goes_to_nobody_unless_another_record_would_take_it(shelf, tidewater, known):
    shelf.groups[tidewater].known = known
    a = shelf.own("Tidewater (Promo)", SONGS, tidewater)
    b = shelf.own("Tidewater (Anniversary Edition)", SONGS + MORE, tidewater)
    assert shelf.named() == {(a,): "Tidewater (Promo)", (b,): "Tidewater" if known else "Tidewater (Anniversary Edition)"}


def test_a_release_s_words_that_two_editions_share_tell_nothing_apart(shelf):
    group = shelf.group("Tidewater", [("Tidewater", [SONGS], 2004), ("Tidewater: The Tapes", [SONGS[:5]], 2006),
                                      ("Tidewater: The Tapes", [SONGS[5:]], 2006)])
    a = shelf.own("Tidewater", SONGS, group)
    b = shelf.own("Tidewater (Reel to Reel)", SONGS[:5], group)
    c = shelf.own("Tidewater (Kitchen)", SONGS[5:], group)
    assert shelf.named() == {(a,): "Tidewater", (b,): "Tidewater (Reel to Reel)", (c,): "Tidewater (Kitchen)"}


@pytest.mark.parametrize("tag, words", [
    ("Tidewater", None), ("tidewater", None), ("Tidewater (CD 2)", None), ("2004 - Tidewater", None),
    ("Tidewater (2004)", None), ("Oak Assembly - Tidewater", None), ("Tidewater B", None),
    ("Tidewater (Deluxe Edition)", "Deluxe Edition"), ("Tidewater [Remastered] (Japan)", "Remastered, Japan"),
    ("Halo 7 - Tidewater", "Halo 7"), ("The Kitchen Tapes", "The Kitchen Tapes"),
    ("Tidewater (Promo) [CD1]", "Promo")])
def test_what_a_tag_says_beyond_the_title(tag, words):
    assert cn._words(tag, "Tidewater", BAND) == words


def test_words_in_brackets_hold_none(shelf, tidewater):
    a = shelf.own("Tidewater", SONGS, tidewater)
    b = shelf.own("Tidewater [Live (Late Set)]", SONGS[:4] + OTHERS[:1], tidewater, key="Tidewater")
    assert shelf.named() == {(a,): "Tidewater", (b,): "Tidewater (Live, Late Set)"}


@pytest.mark.parametrize("second", ["Dusk", "The Long Dusk Sessions"])
def test_a_set_is_called_by_its_first_disc_however_short_the_other_s_tag(shelf, second):
    """The release calls the set by the second; his album is tagged as the title."""
    group = shelf.group("Tidewater", [("Tidewater", [SONGS], 2004), ("Tidewater (Dusk Edition)", [SONGS, OTHERS], 2006)])
    a = shelf.own("Tidewater", SONGS, group)
    b = shelf.own(second, OTHERS, group, "Tidewater")
    c = shelf.own("Tidewater: Instrumentals", MORE, group)
    assert shelf.named() == {(a, b): "Tidewater", (c,): "Tidewater (Instrumentals)"}


@pytest.mark.parametrize("title, tags, name", [
    ("Tidewater", ("Tidewater: North", "Tidewater: South"), "Tidewater"),
    ("Tidewater", ("Tidewater - The Box - North", "Tidewater - The Box - South by West"), "Tidewater (The Box)"),
    ("Coast", ("North", "South"), "Coast (North)")])
def test_a_set_is_called_by_what_its_discs_tags_have_in_common(shelf, title, tags, name):
    group = shelf.group(title, [(title, [SONGS, OTHERS], 2004)])
    a, b = (shelf.own(tag, titles, group) for tag, titles in zip(tags, (SONGS, OTHERS)))
    c = shelf.own(f"{title} (Demos)", MORE, group)
    assert shelf.named() == {(a, b): name, (c,): f"{title} (Demos)"}


def test_alt_is_what_is_left(shelf):
    group = shelf.group("Tidewater", [("Tidewater", [SONGS], 2004)])
    a = shelf.own("Tidewater", SONGS, group, year=2004)
    b = shelf.own("Tidewater", SONGS[:6], group, card="b", year=2004)
    c = shelf.own("Tidewater", SONGS[3:], group, card="c", year=2004)
    named = shelf.named()
    # one tag is one edition: three copies of one card
    assert named == {(a, b, c): "Tidewater"}
    d = shelf.own("Tidewater (Promo)", SONGS[:6], group, year=2004)
    assert shelf.named()[(a, b, c, d)] == "Tidewater"           # and the very songs of one of them


# -- two records of one title -------------------------------------------------------

@pytest.mark.parametrize("comment, kind, years, name", [
    ("the harbour sessions", "Album", (2004, 2009), "Tidewater (the harbour sessions)"),
    (None, "Single", (2004, 2004), "Tidewater (Single)"),
    (None, "Album", (2004, 2009), "Tidewater (2009)"),
    (None, "Album", (2004, 2004), "Tidewater (Alt)")])
def test_the_second_record_of_a_title(shelf, comment, kind, years, name):
    one = shelf.group("Tidewater", [("Tidewater", [SONGS], years[0])])
    two = shelf.group("Tidewater", [("Tidewater", [OTHERS], years[1])], key="two", comment=comment, kind=kind)
    a = shelf.own("Tidewater", SONGS, one, card="a")
    b = shelf.own("Tidewater", OTHERS, two, key="two", card="b")
    assert shelf.named() == {(a,): "Tidewater", (b,): name}


def test_a_title_that_is_not_to_be_had(shelf, tidewater):
    a = shelf.own("Tidewater", SONGS, tidewater, year=2004)
    assert shelf.named(taken=["Tidewater"]) == {(a,): "Tidewater (2004)"}


def test_a_record_musicbrainz_does_not_know_keeps_its_name(shelf):
    a = shelf.own("Kitchen Tapes", SONGS, card="Tapes from the Kitchen")
    b = shelf.own("Cellar Tapes", OTHERS, card="Cellar Tapes (Alt 2)")
    assert shelf.named() == {(a,): "Tapes from the Kitchen", (b,): "Cellar Tapes"}


# -- whose a copy is ----------------------------------------------------------------

def test_songs_that_are_not_the_group_s_leave_it(shelf, tidewater):
    a = shelf.own("Tidewater", SONGS, tidewater)
    b = shelf.own("Quarry", OTHERS, tidewater, key="quarry", card="Tidewater (Alt)", tier=None)
    assert {ids(e): (e.name, e.group) for e in shelf.deal()} == {
        (a,): ("Tidewater", tidewater), (b,): ("Quarry", None)}


@pytest.mark.parametrize("tag", ["Tidewater (Bonus Tracks)", "Tidewater - Symphonic Version (Single Edit)"])
@pytest.mark.parametrize("beside", [False, True])
def test_songs_that_are_not_the_group_s_stay_where_their_tag_says(shelf, tidewater, tag, beside):
    """content._attach_to_group gives such a copy the group: one test for both."""
    a = shelf.own(tag, OTHERS, tidewater, tier=None)
    if beside:
        shelf.own("Tidewater", SONGS, tidewater)
    assert next(e.group for e in shelf.deal() if a in ids(e)) == tidewater
    assert shelf.weights().is_edition(shelf.copies[tag], tidewater)


def test_a_version_the_group_has_none_of_leaves_it(shelf, tidewater):
    a = shelf.own("Tidewater (Live)", OTHERS, tidewater, tier=None)
    b = shelf.own("Tidewater", SONGS, tidewater)
    assert {ids(e): (e.name, e.group) for e in shelf.deal()} == {
        (a,): ("Tidewater (Live)", None), (b,): ("Tidewater", tidewater)}


@pytest.mark.parametrize("tier", [None, "overlap_verified"])
@pytest.mark.parametrize("songs, leaves", [(OTHERS, True), (SONGS, False), (["Lamp", "Wick", "Oil"], False)])
def test_a_tag_that_says_another_group_s_title_is_of_it_with_its_songs(shelf, tidewater, tier, songs, leaves):
    shelf.group("Quarry", [("Quarry", [OTHERS], 2006)], key="quarry")
    a = shelf.own("Tidewater - Quarry", songs, tidewater, tier=tier)
    (e,) = shelf.deal()
    assert (ids(e), e.group) == ((a,), None if leaves else tidewater)


@pytest.mark.parametrize("tag, folder, songs, one", [
    ("Kitchen Tapes (Deluxe Edition)", None, OTHERS[:2] + MORE, False),
    ("Kitchen Tapes (Deluxe Edition)", None, OTHERS, True),
    ("Kitchen Tapes", None, MORE, True),
    ("Kitchen Tapes (CD2)", "/m/Kitchen Tapes/CD2", MORE, True)])
def test_what_leaves_a_group_joins_a_card_of_its_songs(shelf, tidewater, tag, folder, songs, one):
    a = shelf.own("Kitchen Tapes", OTHERS, tidewater, key="own", tier=None, folder="/m/Kitchen Tapes/CD1")
    b = shelf.own(tag, songs, card="card", folder=folder)
    assert sorted(map(ids, shelf.deal())) == ([(a, b)] if one else [(a,), (b,)])


@pytest.mark.parametrize("tag, tier, given, stands", [
    ("Quarry", "overlap_verified", False, False), ("Quarry", "positional", False, False),
    ("Quarry", "user", False, True), ("Quarry", "ai", False, True), ("Quarry", "overlap_verified", True, True),
    ("Tidewater", "overlap_verified", False, True)])
def test_a_tier_s_verdict_stands_under_the_group_s_own_name(shelf, tidewater, tag, tier, given, stands):
    """Under another it stands where a person or the AI canon gave it, or where
    the row is known elsewhere."""
    shelf.own(tag, OTHERS, tidewater, key="quarry", card="Tidewater (Alt)", tier=tier, given=given)
    (e,) = shelf.deal()
    assert (e.name, e.group) == ({"ai": "Tidewater (Alt)"}.get(tier, "Tidewater"), tidewater) if stands else (tag, None)


@pytest.mark.parametrize("tag, theirs, stands", [
    ("The Legendary Oak Assembly", 7, False), ("The Legendary Oak Assembly", 8, True),
    ("Oak Assembly", 1, True), ("Oak Assembly (Deluxe) [Disc 1]", 5, True), ("Oak Assembly - Oak Assembly", 5, True)])
def test_another_record_s_name_takes_four_songs_of_five(shelf, tag, theirs, stands):
    """Of ten songs, where MusicBrainz has them all and says how long each is."""
    group = shelf.group(BAND, [(BAND, [SONGS + MORE], 1999)])
    own = songs(SONGS[:theirs], key=BAND) + songs([f"Reel {n}" for n in range(10 - theirs)], disc=3, key="own")
    a = shelf.own(tag, [], group)
    shelf.copies[tag] = [cn.Copy(a, tag, tag, BAND, "/m", own)]
    (e,) = shelf.deal()
    assert (e.name, e.group) == ((BAND, group) if stands else (tag, None))
    # on a slice's few releases of the group nothing says no
    weights = shelf.weights()
    weights.whole = False
    assert [x.group for x in cn.deal(shelf.cards, shelf.copies, weights, BAND)] == [group]


@pytest.mark.parametrize("tag, group, release, so", [
    ("Ballads 1", "Ballads 1 & 2", None, True), ("Self Control CDS", "Self Control", None, True),
    ("Tidewater (Vinyl, ZL 37.391)", "Tidewater", None, True), ("Oak Assembly IV", "IV", None, True),
    ("IV", "Oak Assembly IV", None, True), ("Quarry", "Tidewater", "Quarry", True),
    ("Tidewater, Vol. 2 (CD1)", "Tidewater, Vol. 2", None, True), ("Ballads 1 CD1", "Ballads 1 & 2", None, True),
    ("CD1 - Tidewater", "Tidewater", None, True),
    ("", "Tidewater", None, True),
    ("The Very Best of Tidewater", "Tidewater", None, False), ("Quarry", "Tidewater", None, False),
    ("Quarry", "Oak Assembly", None, False), ("Tide", "Tidewater", None, False), ("CD 2", "Tidewater", None, False)])
def test_what_a_tag_calls_as_musicbrainz_does(shelf, tag, group, release, so):
    g = shelf.group(group, [(release or group, [SONGS], 2004)])
    shelf.own(tag, SONGS[:3], g, card="card")
    assert shelf.weights().called_so(shelf.copies["card"], g) == so


REELS = [f"Reel {n}" for n in range(1, 13)]
SMALL = [SONGS[i] for i in (6, 2, 8, 0, 4, 9, 1, 7, 3, 5)]       # his songs as a best-of has them


def own(titles, disc=1, first=1):
    return [s._replace(number=s.number + first - 1) for s in songs(titles, disc, "Tidewater")]


@pytest.mark.parametrize("what, discs, copies, stands", [
    ("bonus songs behind it", [SONGS], [own(SONGS + REELS[:5])], True),
    ("as many as it has", [SONGS], [own(SONGS + REELS[:10])], True),
    ("more than it has", [SONGS], [own(SONGS + REELS[:11])], False),
    ("a song before it, bonus songs behind", [SONGS], [own(REELS[:1] + SONGS + REELS[1:5])], True),
    ("a song in the middle of it", [SONGS], [own(SONGS[:5] + REELS[:1] + SONGS[5:] + REELS[1:5])], True),
    ("two of its songs moved", [SONGS], [own(SONGS[8:] + SONGS[:8] + REELS[:5])], True),
    ("three of its songs moved", [SONGS], [own(SONGS[7:] + SONGS[:7] + REELS[:5])], False),
    ("a song of it is not there", [SONGS], [own(SONGS[:9] + REELS[:5])], False),
    ("a folder of extras beside it", [SONGS], [own(SONGS), own(REELS[:4])], True),
    ("a rip of it twice, and extras", [SONGS], [own(SONGS), own(SONGS), own(REELS[:7])], True),
    ("half of it in each of two folders", [SONGS], [own(SONGS[:5]), own(SONGS[5:]), own(REELS[:5])], False),
    ("a small best-of in a larger one", [SONGS], [own(SMALL + REELS[:5])], False),
    ("a single at the head of an album", [SONGS[:2]], [own(SONGS[:2] + REELS[:2])], False),
    ("an EP at the head of a best-of", [SONGS[:4]], [own(SONGS[:4] + REELS[:5])], False),
    ("an EP and as many bonus songs", [SONGS[:3]], [own(SONGS[:3] + REELS[:3])], True),
    ("two discs and bonus songs", [SONGS[:5], SONGS[5:]], [own(SONGS[:5]) + own(SONGS[5:] + REELS[:5], 2)], True),
    ("its second disc first", [SONGS[:5], SONGS[5:]], [own(SONGS[5:]) + own(SONGS[:5] + REELS[:5], 2)], False),
    ("files with no number", [SONGS], [[s._replace(number=None) for s in own(SONGS + REELS[:5])]], False),
    ("one file with no number", [SONGS], [own(SONGS[:9] + REELS[:5]) + [own(SONGS[9:])[0]._replace(number=None)]], True),
])
def test_a_release_that_stands_whole_names_the_card(shelf, what, discs, copies, stands):
    """Called otherwise, with less than four of every five of its songs on the
    release: the songs beside a whole record are bonus songs, or extras."""
    group = shelf.group("Tidewater", [("Tidewater", discs, 2004)])
    shelf.own("Hochwasser", [], group)
    shelf.copies["Hochwasser"] = [cn.Copy(n, "Hochwasser", "Hochwasser", BAND, f"/m/{n}", listed)
                                  for n, listed in enumerate(copies, 1)]
    dealt = shelf.deal()
    assert {(e.name, e.group) for e in dealt} == {("Tidewater", group) if stands else ("Hochwasser", None)}


@pytest.mark.parametrize("folders", (("CD1", "CD2", "CD3"), ("CD9", "CD10", "CD11")))
def test_the_folders_of_a_set_are_one_copy_in_the_order_of_its_discs(shelf, folders):
    group = shelf.group("Tidewater", [("Tidewater", [SONGS[:5], SONGS[5:]], 2004)])
    shelf.own("Hochwasser", [], group)
    shelf.copies["Hochwasser"] = [cn.Copy(n, "Hochwasser", "Hochwasser", BAND, f"/m/{folder}", own(titles))
                                  for n, (folder, titles) in enumerate(zip(folders, (SONGS[:5], SONGS[5:], REELS[:5])), 1)]
    assert {(e.name, e.group) for e in shelf.deal()} == {("Tidewater", group)}


def test_of_two_copies_the_one_of_another_name_leaves_alone(shelf, tidewater):
    a = shelf.own("Tidewater", SONGS, tidewater)
    b = shelf.own("Harbour Songs", SONGS[:3] + ["Reel", "Spool"], tidewater, card="Tidewater")
    assert {ids(e): (e.name, e.group) for e in shelf.deal()} == {
        (a,): ("Tidewater", tidewater), (b,): ("Harbour Songs", None)}


def test_the_discs_of_a_set_are_asked_together(shelf):
    """Nine of ten songs are on the group, all but one of the second disc's three."""
    group = shelf.group("The Tidewater Years", [("The Tidewater Years", [SONGS[:7], SONGS[7:9]], 2004)])
    a = shelf.own("Harbour Songs (CD1)", SONGS[:7], group)
    b = shelf.own("Harbour Songs (CD2)", ["Reel", *SONGS[7:9]], group, card="other")
    assert {ids(e): (e.name, e.group) for e in shelf.deal()} == {(a, b): ("The Tidewater Years", group)}


def test_a_set_of_discs_is_asked_as_a_whole(shelf):
    """One disc fits a best-of of the same songs; the set is the album."""
    album = shelf.group("Tidewater", [("Tidewater", [SONGS[:5], SONGS[5:]], 2004)])
    best = shelf.group("The Best of Oak Assembly", [("The Best of Oak Assembly", [SONGS[:5] + OTHERS], 2010)])
    a = shelf.own("Tidewater (CD1)", SONGS[:5], best, key="Tidewater", tier=None)
    b = shelf.own("Tidewater (CD2)", SONGS[5:], album)
    assert {ids(e): (e.name, e.group) for e in shelf.deal()} == {(a, b): ("Tidewater", album)}


# -- which copies are one card --------------------------------------------------------

def test_the_discs_musicbrainz_knows_are_one_set(shelf):
    group = shelf.group("Tidewater", [("Tidewater", [SONGS, OTHERS], 2004)])
    a = shelf.own("Tidewater: North", SONGS, group)
    b = shelf.own("Tidewater: South", OTHERS, group)
    (e,) = shelf.deal()
    assert (ids(e), e.name) == ((a, b), "Tidewater")
    assert discs_of(e.copies, group, shelf.weights()) == {a: 1, b: 2}


def test_a_few_discs_of_a_big_box_are_no_set(shelf):
    discs = [[f"{w} {n}" for n in range(1, 7)] for w in ("Pine", "Elm", "Ash", "Yew", "Fir")]
    group = shelf.group("The Box", [("The Box", discs, 2011)])
    a = shelf.own("Pines", discs[0], group)
    b = shelf.own("Elms", discs[1], group)
    assert set(shelf.named()) == {(a,), (b,)}
    c = shelf.own("Ashes", discs[2], group)
    assert set(shelf.named()) == {(a, b, c)}


def test_a_disc_that_is_a_record_of_its_own_joins_no_set(shelf):
    group = shelf.group("Tidewater", [("Tidewater", [SONGS, OTHERS], 2004)])
    a = shelf.own("Tidewater", SONGS, group)
    b = shelf.own("Quarry", OTHERS, group)
    shelf.elsewhere.add((group, tuple(sorted(f"Tidewater/{t}" for t in OTHERS))))
    assert set(shelf.named()) == {(a,), (b,)}


def test_discs_that_share_a_take_are_no_set(shelf):
    group = shelf.group("Tidewater", [("Tidewater", [SONGS, SONGS[:1] + OTHERS], 2004)])
    a = shelf.own("Tidewater", SONGS, group)
    b = shelf.own("Tidewater (South)", SONGS[:1] + OTHERS, group)
    assert set(shelf.named()) == {(a,), (b,)}


# -- the discs of a card ----------------------------------------------------------------

@pytest.mark.parametrize("tags, folders, discs", [
    (("Tidewater (CD1)", "Tidewater (CD2)"), (None, None), (1, 2)),
    (("Tidewater", "Tidewater"), ("/m/Tidewater/CD1", "/m/Tidewater/CD2"), (1, 2)),
    (("Tidewater (Disc One)", "Tidewater (Disc Two)"), (None, None), (1, 2)),
    (("Tidewater (CD1)", "Tidewater (DVD)"), (None, None), (1, 2)),
    (("Tidewater", "Tidewater"), ("/m/Tidewater", "/m/Tidewater [Vinyl]"), (None, None)),
    (("Tidewater",), ("/m/Tidewater/CD2",), (None,))])
def test_which_disc_a_copy_is(shelf, tags, folders, discs):
    own = [shelf.own(tag, titles, card="card", folder=folder)
           for tag, folder, titles in zip(tags, folders, (SONGS, OTHERS))]
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == dict(zip(own, discs))


def test_a_second_rip_of_a_disc_has_its_number(shelf):
    whole = shelf.own("Tidewater", {1: SONGS, 2: OTHERS}, card="card")
    again = shelf.own("Tidewater", OTHERS, card="card", folder="/m/Tidewater bonus")
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {(whole, 1): 1, (whole, 2): 2, again: 2}


def test_one_disc_in_a_box_s_folder_and_by_itself_is_one_disc(shelf):
    box = shelf.own("Tidewater", SONGS[:7], card="card", folder="/m/The Works/CD 04 - Tidewater")
    alone = shelf.own("Tidewater", SONGS, card="card")
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {box: None, alone: None}


def test_the_files_own_numbers_come_before_musicbrainz_s(shelf):
    group = shelf.group("Tidewater", [("Tidewater", [SONGS, ["a"], ["b"], OTHERS], 2004)])
    one, two = (shelf.own("Tidewater", titles, group, card="card", disc=n, folder=f"/m/Tidewater/{n}")
                for n, titles in enumerate((SONGS, OTHERS), 1))
    assert discs_of(shelf.copies["card"], group, shelf.weights()) == {one: None, two: None}


# A concert's CD and its DVD have the same titles, each song in another take
@pytest.mark.parametrize("folders, tags", [
    (("/m/Tidewater/CD1", "/m/Tidewater/CD2"), ("Tidewater", "Tidewater")),
    (("/m/Tidewater CD", "/m/Tidewater DVD"), ("Tidewater (CD)", "Tidewater (DVD)")),
    (("/m/Tidewater/CD1", "/m/Quay"), ("Tidewater", "Tidewater (CD2)")),
    (("/m/a film", "/m/b"), ("Tidewater (DVD)", "Tidewater")),
    (("/m/b", "/m/a"), ("Tidewater (CD1)", "Tidewater (CD2)"))])
def test_the_folder_or_the_tag_tells_two_discs_musicbrainz_takes_for_one(shelf, folders, tags):
    group = shelf.group("Tidewater", [("Tidewater", [SONGS, OTHERS], 2004)])
    one, two = (shelf.own(tag, SONGS, group, key, card="card", folder=folder)
                for tag, folder, key in zip(tags, folders, ("Tidewater", "live, a good deal longer")))
    first, second = (one, two) if tags[0] != "Tidewater (DVD)" else (two, one)
    assert discs_of(shelf.copies["card"], group, shelf.weights()) == {first: 1, second: 2}


def test_what_no_source_tells_is_counted_on_from_what_one_does(shelf):
    a, b, c = (shelf.own("Tidewater", titles, card="card", folder=f"/m/Tidewater/{folder}")
               for titles, folder in ((SONGS, "CD3"), (OTHERS, "CD2"), (MORE, "Lost tapes")))
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {a: 3, b: 2, c: 1}


def test_two_discs_of_one_copy_are_two_whatever_is_on_them(shelf):
    """An album and its instrumentals under the same titles, and a bonus disc
    that has a song of it."""
    a = shelf.own("Tidewater", {1: SONGS, 2: SONGS}, card="card", folder="/m/Tidewater")
    b = shelf.own("Tidewater", OTHERS + SONGS[:1], card="card", folder="/m/Bonus")
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {(a, 1): 1, (a, 2): 2, b: 3}


def test_a_disc_whose_number_is_free_keeps_it(shelf):
    a, b, c = (shelf.own("Tidewater", titles, card="card", disc=disc, folder=f"/m/{disc} {titles[0]}")
               for titles, disc in ((SONGS, 1), (OTHERS + SONGS[:1], 1), (MORE, 2)))
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {a: 1, b: 3, c: 2}


def test_a_copy_whose_discs_are_one_to_another_s_keeps_its_numbers(shelf):
    """An album and its remaster with the same titles, the album by itself in
    another folder, and a third disc: nothing tells them apart as its files do."""
    a = shelf.own("Tidewater", {1: SONGS, 2: SONGS}, card="card", folder="/m/Tidewater")
    b = shelf.own("Tidewater", SONGS, card="card", folder="/m/Tidewater [Vinyl]")
    c = shelf.own("Tidewater", OTHERS, card="card", disc=3, folder="/m/Tidewater Demos")
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {(a, 1): None, (a, 2): None, b: None, c: None}


def test_two_discs_of_one_song_are_said_though_the_files_number_them(shelf):
    one = shelf.own("Tidewater", SONGS, card="card", folder="/m/Tidewater/Studio")
    two = shelf.own("Tidewater", SONGS[:1] + OTHERS, key="live, a good deal longer", card="card", disc=2,
                    folder="/m/Tidewater/Quay")
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {one: 1, two: 2}


def test_what_nothing_tells_apart_is_counted_on_where_a_song_is_on_both(shelf):
    one = shelf.own("Tidewater", SONGS, card="card", folder="/m/Tidewater")
    two = shelf.own("Tidewater", SONGS[:1] + OTHERS, key="live, a good deal longer", card="card",
                    folder="/m/Tidewater b")
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {one: 1, two: 2}


def test_the_sides_of_a_folder_s_record_are_its_disc(shelf):
    """Each folder's files number the sides, 1 and 2; the folder is the disc."""
    one = shelf.own("Tidewater", {1: SONGS[:5], 2: SONGS[5:]}, card="card", folder="/m/Tidewater/LP1")
    two = shelf.own("Tidewater", {1: OTHERS, 2: MORE}, card="card", folder="/m/Tidewater/LP2")
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {
        (one, 1): 1, (one, 2): 1, (two, 1): 2, (two, 2): 2}


def test_a_disc_ripped_again_under_a_number_of_its_own_is_that_disc(shelf):
    one = shelf.own("Tidewater (CD1)", SONGS, card="card", folder="/m/Tidewater/Left")
    two = shelf.own("Tidewater (CD2)", OTHERS, card="card", folder="/m/Tidewater/Right")
    again = shelf.own("Tidewater", OTHERS, card="card", disc=2, folder="/m/Tidewater/Right, complete")
    for copy in shelf.copies["card"]:
        copy.songs = [s._replace(recording=None) for s in copy.songs]
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {one: 1, two: 2, again: 2}


@pytest.mark.parametrize("what, tags, folders, other, one", [
    # a rip of one disc, whatever the folders number
    ("a bonus song", ("Tidewater", "Tidewater"), ("/m/Tidewater/CD1", "/m/Box/CD5"), lambda s: s, True),
    ("titles cut short", ("Tidewater", "Tidewater"), ("/m/a", "/m/b"),
     lambda s: s._replace(title=s.title[:1] + "…", recording=None), True),
    ("another master", ("Tidewater", "Tidewater"), ("/m/a", "/m/b"),
     lambda s: s._replace(seconds=s.seconds + 9, recording=None), True),
    # a concert of the same songs
    ("the folders say", ("Tidewater", "Tidewater"), ("/m/Tidewater/CD1", "/m/Box/CD2"),
     lambda s: s._replace(seconds=s.seconds + 40, recording=None), False),
    ("the tags say", ("Tidewater (CD1)", "Live from the Quay (CD2)"), ("/m/a", "/m/b"),
     lambda s: s._replace(seconds=s.seconds + 40, recording=None), False)])
def test_two_rips_of_one_disc_or_two_discs(shelf, what, tags, folders, other, one):
    a = shelf.own(tags[0], SONGS, card="card", folder=folders[0])
    b = shelf.own(tags[1], SONGS + ["Wake"] * (what == "a bonus song"), card="card", folder=folders[1])
    shelf.copies["card"][1].songs = [other(s) for s in shelf.copies["card"][1].songs]
    shelf.own("Tidewater", OTHERS + SONGS[:1], card="card", folder="/m/Tidewater Bonus")
    discs = discs_of(shelf.copies["card"], None, shelf.weights())
    assert None not in discs.values() and (discs[a] == discs[b]) == one


def test_musicbrainz_tells_a_disc_from_another_of_most_of_its_titles(shelf):
    live = SONGS[:4] + OTHERS[:2]
    group = shelf.group("Tidewater", [("Tidewater", [SONGS, live], 2004)])
    a = shelf.own("Tidewater", SONGS, group, card="card", folder="/m/a")
    b = shelf.own("Live from the Quay", live, group, card="card", folder="/m/b")
    shelf.copies["card"][1].songs = [s._replace(seconds=s.seconds + 40, recording=None) for s in shelf.copies["card"][1].songs]
    assert discs_of(shelf.copies["card"], group, shelf.weights()) == {a: 1, b: 2}


def test_a_whole_rip_beside_a_rip_of_each_disc_is_no_disc_of_them(shelf):
    """Another master: half its songs are of other lengths, and its recordings the same."""
    whole = shelf.own("Tidewater", SONGS + OTHERS, card="card", folder="/m/Tidewater [Vinyl]")
    left, right = (shelf.own(f"Tidewater (CD{n})", titles, card="card", folder=f"/m/Tidewater/CD{n}")
                   for n, titles in enumerate((SONGS, OTHERS), 1))
    held = shelf.copies["card"][0]
    held.songs = [s._replace(seconds=s.seconds + 9) if n % 2 else s for n, s in enumerate(held.songs)]
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {whole: None, left: None, right: None}
    # … and a concert of its songs is a disc beside them all
    film = shelf.own("Tidewater (DVD)", SONGS, key="live", card="card", folder="/m/Tidewater/DVD")
    held = shelf.copies["card"][-1]
    held.songs = [s._replace(seconds=s.seconds + 60) for s in held.songs]
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {whole: 1, left: 1, right: 1, film: 2}


def test_a_concert_s_film_in_two_sides_is_no_part_of_its_album(shelf):
    """The canon gives the film's songs the album's recordings; their lengths
    are its own, and an album's page that takes them for one lists one."""
    live = shelf.own("Tidewater (Disc 1)", SONGS, card="card", folder="/m/Tidewater/CD1")
    still = shelf.own("Tidewater (Disc 2)", OTHERS, card="card", folder="/m/Tidewater/CD2")
    film = shelf.own("Tidewater (DVD)", {1: SONGS[:5] + MORE[:1], 2: SONGS[5:] + MORE[1:2]}, card="card", folder="/m/Tidewater/DVD")
    held = shelf.copies["card"][-1]
    held.songs = [s._replace(seconds=s.seconds + 9) for s in held.songs]
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {live: 1, still: 2, (film, 1): 3, (film, 2): 4}


def test_a_record_cut_in_two_discs_and_whole_is_one_disc(shelf):
    lp = shelf.own("Tidewater", {1: SONGS[:5], 2: SONGS[5:]}, card="card", folder="/m/Tidewater [LP]")
    cd = shelf.own("Tidewater", SONGS, card="card", folder="/m/Tidewater [CD]")
    assert discs_of(shelf.copies["card"], None, shelf.weights()) == {(lp, 1): None, (lp, 2): None, cd: None}


@pytest.mark.parametrize("tags, names", [
    ({1: "Tidewater: North", 2: "Tidewater: South"}, {1: "North", 2: "South"}),
    ({1: "Tidewater", 2: "Tidewater (Bonus Disc)"}, {2: "Bonus Disc"}),
    ({1: "Tidewater (Deluxe Edition) [CD1]", 2: "Tidewater (Deluxe Edition) [CD2]"}, {}),
    ({1: "Tidewater - Box Edition - The Harbour", 2: "Tidewater - Box Edition - The Mill"},
     {1: "The Harbour", 2: "The Mill"}),
    ({1: "Tidewater Tapes Vol. 1 [LTD]", 2: "Tidewater Tapes Vol. 2 [LTD]"}, {}),
    ({1: "Tidewater, Side A", 2: "Tidewater, Side B"}, {}),
    ({1: "Disc 1", 2: None}, {}), ({}, {})])
def test_a_disc_s_own_name(tags, names):
    assert cn.disc_names("Tidewater", BAND, tags) == names


@pytest.mark.parametrize("mark, n", [("1", 1), ("012", 12), ("two", 2), ("iv", 4), ("xii", 12), ("dvd", None),
                                     ("2011", None), ("0", None), ("", None), (None, None)])
def test_a_mark_that_is_a_number(mark, n):
    assert cn._number(mark) == n
