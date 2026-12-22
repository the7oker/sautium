"""Which of YouTube's listings stands for a track (backend/streaming/youtube.py):
the title read word by word, the album resolved as one, the searches it costs.

fixtures/youtube_albums.json is a recording of 2026-12-22: nine whole albums,
every search the resolver made for them and the listings in it that are as long
as some track of the album, with the video each track resolved to — each read by
hand as the album's own recording. Channels of neither the artist nor a label
are renamed. Nothing here asks YouTube."""

import json
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

from streaming.base import ProviderUnavailable, Refused, TrackQuery  # noqa: E402
from streaming.youtube import YouTubeProvider  # noqa: E402

ALBUMS = json.loads((Path(__file__).parent / "fixtures" / "youtube_albums.json").read_text("utf-8"))


class Recorded(YouTubeProvider):
    """The provider over a recording: {search: [(id, title, seconds, channel)]}.
    A search it does not hold is a fault of the test, or raises what it holds."""

    def __init__(self, searches):
        super().__init__()
        self.searches, self.asked = searches, []

    def _flat_search(self, search):
        self.asked.append(search)
        found = self.searches[search]
        if isinstance(found, Exception):
            raise found
        return [dict(zip(("id", "title", "duration", "channel"), c)) for c in found]


def _q(title, seconds, artist="Band", album="Album", **kw):
    return TrackQuery(artist=artist, title=title, album=album, duration=seconds,
                      album_id="album", track_id=title, **kw)


def _ids(results):
    return [r.source_id if r else None for r in results]


def _resolve(searches, *queries, wanted=None):
    p = Recorded(searches)
    return _ids(p.resolve_batch(list(queries), list(wanted or range(len(queries))))), p


@pytest.mark.parametrize("album", ALBUMS, ids=lambda a: a["album"])
def test_a_recorded_album_resolves_to_its_own_recordings(album):
    queries = [TrackQuery(artist=artist, title=title, album=album["album"], duration=seconds,
                          album_id="album", track_id=str(i),
                          artist_alts=tuple(a for a in album["alts"] if a != artist))
               for i, (artist, title, seconds, _video) in enumerate(album["rows"])]
    got, _ = _resolve(album["searches"], *queries)
    assert got == [video for *_, video in album["rows"]]


@pytest.mark.parametrize("title, listing", [
    ("Movement 1", "Movement 1"),
    ("Movement 1", "Band - Movement 1 (Official Audio)"),
    ("Satori, Part 2", "Band - Satori Part II"),
    ("Écailles de lune (Part I)", "Ecailles de lune, Pt. 1"),
    ("Us and Them", "Us & Them (2023 Remaster)"),
    ("Lacker Boo", "Laker Boo"),
    ("Karina (Domingo no Grajaú)", "Karina"),
    ("Kulunmanqueleshi", "Kulunmanqueleshi (Mono Master)"),
    ("Wind(terludeOne)", "Wind(terlude)"),
    ("Free Ride (live)", "Free Ride (Live)"),
    ("Tokai", "都会"),
    ("[Cliffs]", "#1"),
    ("I Love the Lord; He Heard Me Cry, Parts I & II", "I Love the Lord, He Heard My Cry (Pts. I & II)"),
    # a work's title, told in the many ways classical catalogs tell it
    ("Symphony no. 5 in C minor, op. 67: I. Allegro con brio",
     "Beethoven: Symphony No.5 In C Minor, Op.67 - 1. Allegro con brio"),
    ("Partita no. 2 in D minor, BWV 1004: V. Ciaccona",
     "Partita for Violin Solo No. 2 in D Minor, BWV 1004: V. Ciaccona"),
    ("Suite for Solo Cello no. 1 in G major, BWV 1007: I. Prélude",
     "(Unaccompanied) Cello Suite No. 1 in G Major, BWV 1007: I. Prélude"),
    ("Piano Sonata no. 14 in C-sharp minor, op. 27 no. 2: I. Adagio sostenuto",
     "Sonata No. 14 \"Moonlight\" in C-Sharp Minor, Op. 27 No. 2: I. Adagio sostenuto"),
    ("Suite no. 1, S. 1007: I. Prélude", "Unaccompanied Cello Suite No. 1 in G Major, BWV 1007: I. Prélude"),
    ("Suite no. 2, S. 1008: V. Menuett", "Cello Suite No. 2 in D Minor, BWV 1008: V. Menuets I & II"),
    ("Goldberg Variations, BWV 988: V. Variation 4", "Bach's Goldberg Variations BWV 988: Variation No 4"),
    ("Cantus in Memory of Benjamin Britten", "Band: Cantus in memoriam Benjamin Britten"),
    # a year beside a number is no day
    ("7 Seconds", "Band - 7 Seconds 1994"),
    ("Symphony no. 5", "Symphony No. 5 Remastered 2009"),
])
def test_a_title_stands_for_the_track(title, listing):
    got, _ = _resolve({f"Band {title}": [("v", listing, 200, "Band")]},
                      TrackQuery(artist="Band", title=title, duration=200))
    assert got == ["v"]


@pytest.mark.parametrize("title, listing", [
    ("Movement 1", "Movement 10"),                              # a word, not a run of letters
    ("Satori, Part 4", "Satori Part V"),                        # alike, but for the number
    ("August Twelve", "August Twelve ii"),                      # the sequel
    ("Heartbeat", "Dust to Dust"),                              # the artist's own, of the same length
    ("Glory Box", "Band - Roads (Live From The Roseland Ballroom, NYC)"),
    ("Dern Kala", "Dern Kala (Live at RBC Echo Beach)"),
    ("Cold Hearted", "Band - Cold Hearted Instrumental"),
    ("Raid", "Raid (Four Tet Remix)"),
    ("Fifty-Fifty Clown", "Fifty-fifty Clown (Robert Elms BBC Session)"),
    ("Battery", "Band - Battery (Uncasville, CT, USA - November 19, 2026) [Multicam]"),
    ("Last Dance", "Band - Last Dance (St. Goarshausen 1989)"), # a bracket nothing explains
    ("Oh Daddy", "Band \"Oh Daddy\" performed by Somebody Else"),
    ("Song", "Song (Alternate Take)"),
    ("Song", "Song (Somebody's Version)"),
    ("Live Forever", "Live Forever (Live at the Park)"),
    # one letter or one word tells two pieces of one work apart
    ("Journey Into Sound, Part One", "Journey Into Sound, Part Two"),
    ("Journey Into Sound, Part A", "Journey Into Sound, Part B"),
    ("Prelude in C major", "Prelude in C minor"),
    ("Suite no. 2: I. Allegro", "Suite no. 2: V. Allegro"),
    ("Suite no. 1, S. 1007: I. Prélude", "Cello Suite No. 1 in G Major, BWV 1007: II. Allemande"),
    ("Goldberg Variations, BWV 988: II. Variation 1", "Goldberg Variations, BWV 988: Variation 2 a 1 Clav."),
    ("Goldberg Variations, BWV 988: XXVII. Variation 26", "Goldberg Variations, BWV 988: Variation No. 27"),
    ("Music for 18 Musicians: Section VI", "Band: Music for 18 Musicians: Section IIIA"),
    ("Квітка", "Квітка (акустика)"),
    ("Квітка", "Квітка (нова версія)"),
    ("Canción", "Canción (en vivo)"),
    # letters no decomposition folds are Latin all the same; two numbers are two titles
    ("Hoppípolla", "Sæglópur"),
    ("Obok", "Miłość"),
    ("22", "33"),
])
def test_another_recording_on_the_artists_channel_is_refused(title, listing):
    search = f"Band {title}"
    with pytest.raises(Refused):
        Recorded({search: [("v", listing, 206, "Band")]})._resolve(
            TrackQuery(artist="Band", title=title, duration=200))


def test_a_like_title_never_beats_the_tracks_own():
    """Two halves of one work, each listed two seconds off: the nearest length
    of the first is the other half's."""
    halves = [("one", "Journey, Part One", 302, "Band - Topic"), ("two", "Journey, Part Two", 306, "Band - Topic")]
    got, _ = _resolve({"Band Journey, Part One": halves, "Band Journey, Part Two": halves},
                      _q("Journey, Part One", 300), _q("Journey, Part Two", 304))
    assert got == ["one", "two"]
    spelt = [("near", "Lacker Bow", 200, "Band"), ("own", "Lacker Boo", 203, "Band")]
    assert _resolve({"Band Lacker Boo": spelt}, _q("Lacker Boo", 200))[0] == ["own"]


def test_a_listing_that_names_another_track_of_the_album_is_that_track():
    got, _ = _resolve({"Band Sunrise": [("x", "Sunrises", 200, "Band")], "Band Sunrises": [],
                       "Band Album Sunrise": [], "Band Album Sunrises": []}, _q("Sunrise", 200), _q("Sunrises", 260))
    assert got[0] is None


def test_two_tracks_of_one_title_take_a_listing_each():
    listed = [("piano", "Fratres", 689, "Band"), ("cellos", "Fratres", 712, "Band")]
    twins = [TrackQuery(artist="Band", title="Fratres", album="Tabula Rasa", duration=s, album_id="album", track_id=str(s))
             for s in (692, 719)]
    assert _resolve({"Band Fratres": listed}, *twins)[0] == ["piano", "cellos"]
    assert _resolve({"Band Fratres": listed[:1], "Band Tabula Rasa Fratres": []}, *twins)[0] == ["piano", None]


def test_the_channel_not_the_title_says_whose_recording_it_is():
    cover = [("cover", "Musica Nuda - Lunedì", 200, "Duo Diamanti"),
             ("own", "Lunedì", 204, "Musica Nuda - Topic")]
    query = TrackQuery(artist="Musica Nuda", title="Lunedì", duration=200)
    assert Recorded({"Musica Nuda Lunedì": cover})._resolve(query).source_id == "own"
    with pytest.raises(Refused):
        Recorded({"Musica Nuda Lunedì": cover[:1]})._resolve(query)


def test_an_artist_named_channel_with_another_piece_leaves_the_albums_evidence_standing():
    """Promises: a channel "DG and Floating Points" answered every movement
    with a piece of another work, and the label's own uploads were never asked."""
    def listed(n):
        return [(f"other{n}", f"Movement {n}: Hope", 46, "Label Two and Band"),
                (f"own{n}", f"Band & Orchestra - Promises [Movement {n}]", 150 + n * 50, "Label One")]
    queries = [_q(f"Promises: Movement {n}", 150 + n * 50, album="Promises") for n in (1, 2, 3)]
    got, _ = _resolve({f"Band Promises: Movement {n}": listed(n) for n in (1, 2, 3)}, *queries)
    assert got == ["own1", "own2", "own3"]


def test_what_one_rows_search_found_answers_its_neighbour():
    one = [("a", "One", 100, "Band"), ("b", "Two", 200, "Band")]
    got, p = _resolve({"Band One": one, "Band Two": [("x", "Two", 260, "Band")]}, _q("One", 100), _q("Two", 200))
    assert got == ["a", "b"] and sorted(p.asked) == ["Band One", "Band Two"]


def test_a_title_that_names_nothing_is_asked_again_with_its_album():
    got, p = _resolve({"Band Peace": [("x", "Peace of Mind", 300, "Another")],
                       "Band Love": [("l", "Love", 170, "Band")],
                       "Band Album Peace": [("p", "Peace", 112, "Band")]}, _q("Peace", 112), _q("Love", 170))
    assert got == ["p", "l"]
    assert p.asked.count("Band Album Peace") == 1 and "Band Album Love" not in p.asked


def test_a_row_its_own_search_answers_costs_one_search():
    queries = [_q("One", 100), _q("Two", 200), _q("Three", 300)]
    got, p = _resolve({"Band One": [("a", "One", 100, "Band")]}, *queries, wanted=[0])
    assert got == ["a"] and p.asked == ["Band One"]


def test_a_search_that_gave_no_answer_is_no_miss():
    silent = ProviderUnavailable("youtube search timeout")
    p = Recorded({"Band One": silent, "Band Two": [("b", "Two", 200, "Band")], "Band Album One": []})
    one, two = p.resolve_batch([_q("One", 100), _q("Two", 200)], [0, 1])
    assert one is silent and two.source_id == "b"


def test_a_miss_while_a_neighbours_search_was_silent_is_no_answer():
    silent = ProviderUnavailable("youtube search timeout")
    p = Recorded({"Band One": [("x", "Other", 300, "Band")], "Band Two": silent, "Band Album One": []})
    assert p.resolve_batch([_q("One", 100), _q("Two", 200)], [0]) == [silent]


def test_the_alternate_name_is_a_round_of_its_own_and_answers_the_whole_album():
    """Its searches go out together, a silent row's not at all, and what they
    find counts as the album's evidence."""
    silent = ProviderUnavailable("youtube search timeout")
    titles = {"One": 100, "Two": 200, "Three": 300}
    queries = [_q(t, s, artist="大貫妙子", artist_alts=("Kana",)) for t, s in titles.items()]
    searches = {f"大貫妙子 {t}": [] for t in titles} | {f"Kana {t}": [] for t in titles} | {
        "Kana One": [(t, t, s, "Taeko Ohnuki - Topic") for t, s in titles.items()]}
    assert _resolve(searches, *queries)[0] == list(titles)
    p = Recorded({f"大貫妙子 {t}": silent for t in titles})
    assert p.resolve_batch(queries, [0, 1, 2]) == [silent] * 3 and len(p.asked) == 3


@pytest.mark.parametrize("artist, channel", [("Boyz II Men", "BoyzIIMenVEVO"),
                                             ("Simon & Garfunkel", "SimonGarfunkelVEVO")])
def test_a_name_run_together_in_the_channel_is_the_artists(artist, channel):
    query = TrackQuery(artist=artist, title="One", duration=100)
    assert Recorded({f"{artist} One": [("v", "One", 100, channel)]})._resolve(query).source_id == "v"


def test_the_page_of_one_of_a_duo_carries_their_album():
    queries = [_q(t, s, artist="Ann Lee & Bob Ray") for t, s in (("One", 100), ("Two", 200))]
    listed = [("One", "One", 100, "Bob Ray - Topic"), ("Two", "Two", 200, "Bob Ray - Topic")]
    assert _resolve({"Ann Lee & Bob Ray One": listed, "Ann Lee & Bob Ray Two": listed}, *queries)[0] == ["One", "Two"]


def test_another_artists_topic_page_never_vouches_for_a_work_he_plays():
    """Erik Hall's Music for 18 Musicians: title for title, near the same lengths."""
    def page(channel):
        return {f"Composer Section {n}": [(f"v{n}", f"Section {n}", 200 + n * 20, channel)] for n in (1, 2)} | {
            f"Composer Album Section {n}": [] for n in (1, 2)}
    queries = [_q(f"Section {n}", 200 + n * 20, artist="Composer") for n in (1, 2)]
    assert _resolve(page("Somebody Else - Topic"), *queries)[0] == [None, None]
    assert _resolve(page("Release - Topic"), *queries)[0] == ["v1", "v2"]


def test_a_performed_work_takes_its_performers_channel_alone():
    def listed(n):
        return [(f"other{n}", f"Composer - Section {n}", 200 + n, "Another Ensemble"),
                (f"own{n}", f"Section {n}", 204 + n, "The Ensemble - Topic")]
    queries = [_q(f"Section {n}", 200 + n, artist="Composer", performers=("The Ensemble",)) for n in (1, 2)]
    searches = {f"Composer Section {n}": listed(n) for n in (1, 2)}
    assert _resolve(searches, *queries)[0] == ["own1", "own2"]
    # his composer's page holds every ensemble's reading: to the second, or not at all
    page = {f"Composer Section {n}": [(f"page{n}", f"Section {n}", 200 + n + off, "Composer - Topic")]
            for n, off in ((1, 1), (2, 6))} | {"Composer Album Section 2": []}
    assert _resolve(page, *queries)[0] == ["page1", None]
    only_others = {s: c[:1] for s, c in searches.items()} | {f"Composer Album Section {n}": [] for n in (1, 2)}
    assert _resolve(only_others, *queries)[0] == [None, None]


def _concert(album, listed, titles=("One", "Two", "Three", "Four"), wanted=None):
    """Resolve an album whose every row n (200, 300, … s) has `listed(n, title)`
    on the artist's channel."""
    queries = [_q(t, 200 + 100 * n, album=album) for n, t in enumerate(titles)]
    searches = {f"Band {t}": [(f"{kind}{n}", title, 200 + 100 * n + off, "Band")
                              for kind, title, off in listed(n, t)] for n, t in enumerate(titles)}
    return _resolve(searches | {f"Band {album} {t}": [] for t in titles}, *queries, wanted=wanted)


@pytest.mark.parametrize("wanted", [None, [1]], ids=["the album", "one row alone"])
@pytest.mark.parametrize("album, listed, kind", [
    # a concert whose title does not say so: its uploads do, though the studio's are as near
    ("At the Hall", lambda n, t: [("live", f"{t} (Live at the Hall)", 3), ("plain", t, 6)], "live"),
    # ... by a day each
    ("Europe '72", lambda n, t: [("live", f"{t} (Live at the Lyceum, London, May {20 + n}, 1972)", 1)], "live"),
    # ... each from another city of the tour, which the year alone ties to the album
    ("Europe '72", lambda n, t: [("live", f"{t} (Live in City {'ABCD'[n]}, 1972) [2001 Remaster]", 4)], "live"),
    # a concert by its title, its studio versions no nearer than a song's always are
    ("Live in Tokyo", lambda n, t: [("live", f"{t} (Live in Tokyo)", 0), ("plain", t, 6)], "live"),
    # the word in a studio album's title is only a word of its title
    ("Live Through It", lambda n, t: [("live", f"{t} (Live)", 3), ("plain", t, 1)], "plain"),
])
def test_an_album_is_a_concert_when_its_own_uploads_say_so(album, listed, kind, wanted):
    got, _ = _concert(album, listed, wanted=wanted)
    assert got == [f"{kind}{n}" for n in (wanted or range(4))]


def test_a_studio_version_is_no_concerts_even_where_the_concert_is_missing():
    got, _ = _concert("Live in Tokyo", lambda n, t: [("plain", t, 6)] + [("live", f"{t} (Live in Tokyo)", 0)] * (n < 2))
    assert got == ["live0", "live1", None, None]


def test_another_evening_of_the_concert_is_refused():
    searches = {"Band One": [("other", "One (Live at Reading '92)", 200, "Band"),
                             ("own", "One (Live On Radio Unplugged, 1993 / Unedited)", 203, "Band")],
                "Band Two": [("two", "Two (Live On Radio Unplugged, 1993 / Unedited)", 300, "Band")]}
    got, _ = _resolve(searches, _q("One", 200, album="Radio Unplugged"), _q("Two", 300, album="Radio Unplugged"))
    assert got == ["own", "two"]


@pytest.mark.parametrize("title", ["Ones (Four Tet remix)", "Ones (live at Budokan)"])
def test_a_bracket_the_tracks_own_title_carries_is_explained(title):
    listed = {f"Band {title}": [("v", f"Band - {title.title()}", 200, "The Label")],
              "Band Twos": [("w", "Band - Twos", 300, "The Label")]}
    assert _resolve(listed, _q(title, 200), _q("Twos", 300))[0] == ["v", "w"]


def test_a_box_sets_album_is_read_in_seconds():
    """Rows times every listing their searches found: 100 of them, 20 each."""
    titles = [f"Sonata no. {n} in C minor, op. {n + 20} no. {n % 3 + 1}: II. Allegro ma non troppo" for n in range(100)]
    searches = {}
    for n, t in enumerate(titles):
        searches[f"Band {t}"] = [(f"{n}-{k}", f"{titles[(n + k) % 100]} (Remastered {1990 + k})", 200 + (n + k) % 100,
                                  "Band - Topic") for k in range(20)]
    start = time.process_time()
    got, _ = _resolve(searches, *(_q(t, 200 + n) for n, t in enumerate(titles)))
    assert got == [f"{n}-0" for n in range(100)] or all(got)
    assert time.process_time() - start < 10


def test_the_artists_own_upload_comes_first_and_a_censored_one_last():
    got, _ = _resolve({"Band One": [("fan", "Band - One", 200, "Archive Of The Band"),
                                    ("clean", "One [Clean]", 200, "Band"), ("own", "One", 201, "Band")]},
                      _q("One", 200))
    assert got == ["own"]
