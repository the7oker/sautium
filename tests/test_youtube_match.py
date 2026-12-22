"""Which of YouTube's listings stands for a track (backend/streaming/youtube.py):
the title read word by word, the album resolved as one, the searches it costs.

fixtures/youtube_albums.json is a recording of 2026-12-22: nine whole albums,
every search the resolver made for them and the listings in it that are as long
as some track of the album, with the video each track resolved to — each read by
hand as the album's own recording. Channels of neither the artist nor a label
are renamed. Nothing here asks YouTube."""

import json
import sys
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
])
def test_another_recording_on_the_artists_channel_is_refused(title, listing):
    search = f"Band {title}"
    with pytest.raises(Refused):
        Recorded({search: [("v", listing, 206, "Band")]})._resolve(
            TrackQuery(artist="Band", title=title, duration=200))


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
    only_others = {s: c[:1] for s, c in searches.items()} | {f"Composer Album Section {n}": [] for n in (1, 2)}
    assert _resolve(only_others, *queries)[0] == [None, None]


@pytest.mark.parametrize("album, listed, picked", [
    # a concert whose title does not say so: its uploads do, and the studio's are refused
    ("At the Hall", ("{t} (Live at the Hall)", "{t}"), "take"),
    # the word in a studio album's title is only a word of its title
    ("Live Through It", ("{t} (Live)", "{t}"), "plain"),
])
def test_an_album_is_a_concert_when_its_own_uploads_say_so(album, listed, picked):
    live, plain = listed
    titles, searches = ("One", "Two", "Three"), {}
    for n, t in enumerate(titles):
        own_album = [(f"take{n}", live.format(t=t), 200 + n, "Band")]
        # the studio album's uploads fit in length for every row of the studio
        # album, for one of the concert's
        if picked == "plain" or n == 0:
            own_album.append((f"plain{n}", plain.format(t=t), 206 + n, "Band"))
        searches[f"Band {t}"] = own_album
    if picked == "plain":
        searches["Band Three"] = searches["Band Three"][1:]
    got, _ = _resolve(searches, *(_q(t, 200 + n, album=album) for n, t in enumerate(titles)))
    assert got == [f"{picked}{n}" for n in range(3)]


def test_another_evening_of_the_concert_is_refused():
    searches = {"Band One": [("other", "One (Live at Reading '92)", 200, "Band"),
                             ("own", "One (Live On Radio Unplugged, 1993 / Unedited)", 203, "Band")],
                "Band Two": [("two", "Two (Live On Radio Unplugged, 1993 / Unedited)", 300, "Band")]}
    got, _ = _resolve(searches, _q("One", 200, album="Radio Unplugged"), _q("Two", 300, album="Radio Unplugged"))
    assert got == ["own", "two"]


def test_the_artists_own_upload_comes_first_and_a_censored_one_last():
    got, _ = _resolve({"Band One": [("fan", "Band - One", 200, "Archive Of The Band"),
                                    ("clean", "One [Clean]", 200, "Band"), ("own", "One", 201, "Band")]},
                      _q("One", 200))
    assert got == ["own"]
