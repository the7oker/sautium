"""Which of YouTube's listings stands for a track (backend/streaming/youtube.py,
video_title.py): every word of a title accounted for, the album read as one, the
searches it costs.

fixtures/youtube_albums.json is a recording of 2026-12-22: nine whole albums,
every search the resolver made for them and the listings in it that are as long
as some track of the album, with the video each track resolved to — each read by
hand as the album's own recording. Channels of neither the artist nor a label
are renamed. Every other case is invented. Nothing here asks YouTube."""

import json
import random
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO / "backend") not in sys.path:
    sys.path.insert(0, str(REPO / "backend"))

from streaming import video_title as vt  # noqa: E402
from streaming import youtube  # noqa: E402
from streaming.base import FetchedAudio, ProviderUnavailable, Refused, TrackQuery  # noqa: E402
from streaming.youtube import YouTubeProvider  # noqa: E402

ALBUMS = json.loads((Path(__file__).parent / "fixtures" / "youtube_albums.json").read_text("utf-8"))


class Recorded(YouTubeProvider):
    """The provider over a recording: {search: [(id, title, seconds, channel)]}.
    A search it does not hold found nothing, or raises what it holds."""

    def __init__(self, searches):
        super().__init__()
        self.searches, self.asked = searches, []

    def _flat_search(self, search):
        self.asked.append(search)
        found = self.searches.get(search, ())
        if isinstance(found, Exception):
            raise found
        return [dict(zip(("id", "title", "duration", "channel"), c)) for c in found]


def _q(title, seconds, artist="Band", album="Lanterns", **kw):
    return TrackQuery(artist=artist, title=title, album=album, duration=seconds,
                      album_id="album", track_id=title, **kw)


def _ids(results):
    return [r.source_id if r else None for r in results]


def _resolve(searches, *queries, wanted=None):
    p = Recorded(searches)
    return _ids(p.resolve_batch(list(queries), list(wanted or range(len(queries))))), p


def _picks(rows, *listings, wanted=None, **kw):
    """What each of an album's `rows` (title, seconds) takes when every search
    of it finds the same `listings` (id, title, seconds, channel)."""
    queries = [_q(t, s, **kw) for t, s in rows]
    return _resolve({f"{q.artist} {q.title}": listings for q in queries}, *queries, wanted=wanted)[0]


def _taken(title, listing, off=0, channel="Band", **kw):
    """Whether a 200 s track by itself takes a lone listing `off` seconds away."""
    q = _q(title, 200, **kw)
    try:
        return Recorded({f"{q.artist} {title}": [("v", listing, 200 + off, channel)]})._resolve(q).source_id == "v"
    except Refused:
        return False


def test_a_fetch_that_chose_its_own_video_names_it(monkeypatch):
    """The chain's last link resolves inside fetch(): the bytes say which video
    they are, and the manifest by which revision of these rules (contract 5)."""
    p = Recorded({"Band Lanterns at Sea": [("v1", "Band - Lanterns at Sea", 200, "Band")]})
    monkeypatch.setattr(p, "_download", lambda video: FetchedAudio(data=b"flac", mime="audio/flac"))
    audio = p.fetch(_q("Lanterns at Sea", 200))
    assert (audio.source_id, audio.data) == ("v1", b"flac")
    assert p.manifest.matcher_rev == youtube.MATCHER_REV


@pytest.mark.parametrize("album", ALBUMS, ids=lambda a: a["album"])
def test_a_recorded_album_resolves_to_its_own_recordings(album):
    queries = [TrackQuery(artist=artist, title=title, album=album["album"], duration=seconds,
                          album_id="album", track_id=str(i),
                          artist_alts=tuple(a for a in album["alts"] if a != artist))
               for i, (artist, title, seconds, _video) in enumerate(album["rows"])]
    got, _ = _resolve(album["searches"], *queries)
    assert got == [video for *_, video in album["rows"]]


# ---- the title: every word of it accounted for ----------------------------------

@pytest.mark.parametrize("title, listing", [
    # what an uploader and a catalog write on any release
    ("Harbour", "Band - Harbour (Official Audio)"),
    ("Harbour", "HARBOUR [Official HD Remastered Video]"),
    ("Harbour", "Band | Harbour | Official Lyric Video"),
    ("Harbour", "Harbour (Official Music Video) (with lyrics)"),
    ("Harbour", "Harbour (Studio Version) [Official Visualiser]"),
    ("Harbour", "Harbour (Official Clip)"),
    ("Harbour", "Harbour (Audio Only)"),
    ("Harbour", "Harbour (Visualizer) [HQ]"),
    ("Harbour", "Harbour (Remastered in 4K)"),
    ("Harbour", "Harbour - 2011 Remastered Version"),
    ("Harbour", "Harbour (Original Mix)"),
    ("Harbour", "Band - Harbour 1973 [24bit 96khz]"),
    ("Harbour (Mono Master)", "Harbour"),
    # a credit, a guest the track names, the players before the dash
    ("Harbour", "Harbour (feat. Guest) [Prod. by Somebody]"),
    ("Harbour (feat. Guest)", "Band - Harbour"),
    ("Harbour", "Band, Guest & Orchestra - Harbour"),
    ("Harbour", "Band- Harbour"),
    ("Harbour", "Band \"Harbour\" (Official Video)"),
    ("Harbour", "Band Trio - Harbour"),
    # the album's name, whole or in a part of its own, and the uploader's count
    ("Harbour", "Band - Lanterns - 03 Harbour"),
    ("Harbour", "Harbour (from Lanterns)"),
    ("Harbour", "Band - Lanterns 03 Harbour"),
    ("Harbour", "Band \"Lanterns\" 1973 *3* Harbour (Vinyl Rip)"),
    ("Lanterns: Movement 1", "Movement I"),
    ("Harbour", "Harbour (Video Oficial)"),
    # one word, however a catalog writes it
    ("Dream (Part 1)", "Dream (Part One)"),
    ("Dream, Part 2", "Dream pt2"),
    ("Dream (Parts I & II)", "Dream, Pts. 1 & 2"),
    ("Section IIIA", "Section 3A"),
    ("Volume One", "Vol. 1"),
    ("Rock 'n' Roll", "Rock and Roll"),
    ("Us and Them", "Us & Them"),
    ("Blackbird", "Black Bird"),
    ("Écailles de lune", "Ecailles de Lune"),
    ("Smørrebrød", "Smorrebrod"),
    ("Lacker Boo", "Laker Boo"),
    ("?", "Band - ? (Official Audio)"),
    # a work's title, told in the many ways classical catalogs tell it
    ("Symphony no. 5 in C minor, op. 67: I. Allegro con brio",
     "Band: Symphony No.5 In C Minor, Op.67 - 1. Allegro con brio"),
    ("Symphonie Nr. 5 c-Moll, op. 67: II. Andante con moto", "Symphony No. 5 in C Minor, Op. 67: II. Andante con moto"),
    ("Symphonie Nr. 3 Es-Dur, op. 55: IV. Finale", "Symphony No. 3 in Es Major, Op. 55: IV. Finale"),
    ("Nocturne in C-sharp minor", "Nocturne in C# Minor"),
    ("Partita no. 2 in D minor, BWV 1004: V. Ciaccona",
     "Partita for Violin Solo No. 2 in D Minor, BWV 1004: V. Ciaccona"),
    ("Suite for Solo Cello no. 1 in G major, BWV 1007: I. Prélude",
     "(Unaccompanied) Cello Suite No. 1 in G Major, BWV 1007: I. Prélude"),
    ("Suite no. 2, S. 1008: V. Menuett", "Cello Suite No. 2 in D Minor, BWV 1008: V. Menuets I & II"),
    ("Goldberg Variations, BWV 988: V. Variation 4", "Bach's Goldberg Variations BWV 988: Variation No 4"),
    ("Nocturnes, Op. 15: No. 1 in F Major", "Nocturnes, Op. 15: No. 1 in F Major, Andante cantabile"),
])
def test_a_title_stands_for_the_track(title, listing):
    assert _taken(title, listing, off=1)


@pytest.mark.parametrize("title, listing", [
    # a word left over: another piece, or another recording nobody listed
    ("Home", "Coming Home"), ("Sour Times", "Sour Sour Times"), ("Harbour", "Harbour for Anna"),
    ("Harbour", "Harbour / Fire"), ("Harbour", "Harbour (8D Audio)"), ("Harbour", "Harbour (slowed + reverb)"),
    ("Harbour", "Harbour (isolated vocals)"), ("Harbour", "Harbour | Piano Version"), ("Harbour", "Harbour (432 Hz)"),
    ("Harbour", "Harbour (in the style of Band)"), ("Harbour", "Harbour [1 Hour]"), ("Harbour", "Harbour (Radio Edit)"),
    ("Harbour", "Harbour (Alternate Take)"), ("Harbour", "Harbour (Somebody's Version)"), ("Harbour", "How to play Harbour"),
    ("Harbour", "Harbour (Hill Town 1998)"), ("Harbour", "Harbour 1998-05-04"), ("Harbour", "Harbour (From the Basement)"),
    ("Harbour", "Harbour performed by Somebody Else"), ("Harbour", "Harbour (Музика)"),
    ("Harbour", "Harbour (Japanese Version)"), ("Harbour", "Harbour (Original Version)"),
    ("Harbour", "Dream feat. Harbour"), ("Dream", "Dream feat. Guest Part 2"),
    ("Квітка", "Квітка (New Version)"),
    ("?", "Where Are You?"), ("雨", "雨上がり"), ("Harbour", "Harbour, Lanterns Outtake"),
    # who stands before the dash is no licence for what he plays
    ("Harbour", "Band (8D) - Harbour"),
    # a take
    ("Harbour", "Harbour (Live)"), ("Harbour", "Harbour feat. Guest Live at Hall One"), ("Harbour", "Harbour (Demo)"),
    ("Harbour", "Harbour (en vivo)"), ("Live Forever", "Live Forever (Live at the Park)"),
    # a word of ours not said
    ("Dream (Part 1)", "Dream"), ("Dream II", "Dream"), ("Sour Sour Times", "Sour Times"), ("Lanterns at Sea", "Sea"),
    ("Harbour (live)", "Harbour"), ("Harbour (piano version)", "Harbour"), ("Harbour (dub)", "Harbour"),
    ("Harbour (Night Owl rework)", "Harbour"),
    # a number
    ("Movement 1", "Movement 10"), ("Dream (Part 1)", "Dream (Part 2)"), ("Harbour (take 1)", "Harbour (Take 2)"),
    ("Harbour (Version 1)", "Harbour (Version 2)"), ("Dream", "Dream Pt. 2"), ("Dream", "Dream II"), ("22", "33"),
    ("Dream, Part A", "Dream, Part B"), ("Seconds", "7 Seconds"), ("Years", "2000 Years"), ("Magic", "24K Magic"),
    # letters that a mark makes others
    ("ガラス", "カラス"), ("दिल", "दाल"), ("Nocturne in C minor", "Nocturne in C# minor"),
    # a slip changes neither a word's first letter nor its ending, and only beside a word that is right
    ("Angel", "Angels"), ("Night Train", "Night Rain"), ("I Can Wait", "I Can't Wait"), ("She's Gone", "He's Gone"),
    ("Hold On", "Hold One"), ("Stone", "Store"), ("Cold Stone Harbour", "Code Store Harbour"),
    # two pieces of one long work
    ("Sonata no. 1 in G minor, BWV 1001: I. Adagio", "Sonata No. 1 in G minor, BWV 1001: Presto"),
    ("Suite no. 1 in G major, BWV 1007: V. Menuet I", "Suite No. 1 in G Major, BWV 1007: VI. Menuet II"),
    ("Prelude no. 1 in C major, BWV 846", "Fugue No. 1 in C major, BWV 846"),
    ("Prelude and Fugue no. 1 in C major, BWV 846: Prelude", "Prelude and Fugue No. 1 in C Major, BWV 846: Fugue"),
    ("Suite no. 1 in G major, BWV 1007: I. Prélude", "Cello Suite No. 1 in G Major, BWV 1007: I. Prélude (Arr. for Guitar)"),
    ("Goldberg Variations, BWV 988: II. Variation 1", "Goldberg Variations, BWV 988: Variation 2 a 1 Clav."),
    ("Violin Sonata in G minor, op. 9: Allegro molto", "Violin Sonata in G major, op. 9: Allegro molto"),
    ("Music for 9 Players: Section II", "Music for 9 Players: Section IIIA"),
    ("Messe in h-Moll, BWV 232: Kyrie eleison", "Mass in B Minor, BWV 232: Kyrie II, Cum Sancto Spiritu"),
    ("The Long Way Down to the Old Harbour Wall", "The Long Way Down to the New Harbour Wall"),
    ("Harbour Suite, op. 9: I. Dawn", "Anchor Songs for Strings and Horn, op. 9: I. Dawn"),
    ("Blue Harbour (2009 digital remaster version)", "Blue Anchor (2009 Digital Remaster Version)"),
])
def test_a_word_left_over_or_left_out_is_another_recording(title, listing):
    assert not _taken(title, listing) and not _taken(title, listing, off=6)


@pytest.mark.parametrize("title, listing", [("Lacker Boo", "Laker Boo"), ("Lanterns: Movement 1", "Movement 1"),
                                            ("Harbour (Single Version)", "Harbour")])
def test_a_title_that_says_less_than_ours_is_held_closer(title, listing):
    assert _taken(title, listing, off=2) and not _taken(title, listing, off=4)
    assert _taken(title, title, off=6)
    work = "Suite no. 1 in G major, BWV 1007: I. Prélude"
    assert _taken(work, "Cello Suite No. 1 in G Major, BWV 1007: I. Prélude", off=6)       # a work's name is told in full


def test_the_albums_name_explains_a_part_of_its_own_and_never_our_title():
    assert _taken("Harbour", "Band - Harbour (Lanterns)", album="Lanterns at Sea")
    assert not _taken("Harbour", "Harbour Lanterns", album="Lanterns at Sea")
    assert not _taken("Home", "Coming Home", album="Coming Home")
    assert not _taken("Blue Train", "Train", album="Blue Train")


def test_the_track_s_own_words_explain_the_same_words_there():
    assert _taken("Harbour (Night Owl remix)", "Band - Harbour (Night Owl Remix)")
    assert _taken("Harbour (live at Hall One)", "Harbour [Live at Hall One]")
    assert _taken("Harbour", "Live - Harbour", artist="Live", channel="Live")          # a band may be called so
    assert not _taken("Harbour", "Live - Harbour (Live)", artist="Live", channel="Live")


def test_a_title_cut_short_at_youtubes_cap_is_read_no_further():
    title = "The Harbour Master's Long Account of the Night the Lanterns Went Out over the Water and Nobody Came to Light One"
    assert not _taken(title, title[:100])


def test_a_like_title_never_beats_the_tracks_own():
    halves = [("one", "Journey, Part One", 302, "Band - Topic"), ("two", "Journey, Part Two", 306, "Band - Topic")]
    assert _picks([("Journey, Part One", 300), ("Journey, Part Two", 304)], *halves) == ["one", "two"]
    assert _picks([("Lacker Boo", 200)], ("near", "Lacker Bow", 200, "Band"), ("own", "Lacker Boo", 203, "Band")) == ["own"]
    assert _picks([("Lacker Boo", 200)], ("near", "Laker Boo", 200, "Band"), ("own", "Lacker Boo", 206, "Band")) == ["own"]


@pytest.mark.parametrize("row, sibling, listing", [
    ("Harbour Lane", "Harbour Lone", "Harbour Lone"), ("Harbour", "Harbour (Japanese Version)", "Harbour (Japanese Version)"),
    ("Summer", "Summer 2003", "Summer 2003"), ("Harbour", "Harbour (Mono)", "Band - Harbour (Mono) [Official Audio]"),
    ("Дощ", "Winter Sun", "Winter Sun (Official Video)"),
])
def test_a_listing_that_names_another_track_of_the_album_is_that_track(row, sibling, listing):
    others = [("Місто", 300, "City"), ("Ранок", 330, "Morning"), ("Зима", 360, "Frost")]
    rows = [(row, 200), (sibling, 260), *((t, s) for t, s, _n in others)]
    assert _picks(rows, ("x", listing, 200, "Band"), *[(n, n, s, "Band") for _t, s, n in others])[:2] == [None, None]


def test_the_rows_of_one_song_each_take_what_says_the_same():
    """Mono and stereo, with a guest and without, a second apart the wrong way round."""
    for one, two in ((" (mono)", " (stereo)"), ("", " (feat. Guest)")):
        rows = [(f"Harbour{one}", 200), (f"Harbour{two}", 201)]
        listed = [("two", f"Harbour{two}", 200, "Band"), ("one", f"Harbour{one}", 201, "Band")]
        assert _picks(rows, *listed) == ["one", "two"]
        assert _picks(rows, *listed[:1]) == [None, "two"]


# ---- whose channel -----------------------------------------------------------------

@pytest.mark.parametrize("artist, channel, owner", [
    ("Boyz II Men", "BoyzIIMenVEVO", vt.PAGE), ("Simon & Garfunkel", "SimonGarfunkelVEVO", vt.PAGE),
    ("Air", "Air - Topic", vt.PAGE), ("The Cure", "The Cure Official", vt.PAGE),
    ("The Cure", "ArchiveOfTheCure", vt.CARRIES), ("Air", "Air & Somebody - Topic", vt.CARRIES),
    ("Air", "Fairground Songs", vt.NOBODYS), ("Low", "Slow Motion", vt.NOBODYS), ("Blu", "Chicago Blues", vt.NOBODYS),
    ("Air", "Air Supply - Topic", vt.NOBODYS), ("Musica Nuda", "Duo Diamanti", vt.NOBODYS),
    ("The Cure", "The Cure Covers", vt.NOBODYS), ("The Cure", "Karaoke The Cure", vt.NOBODYS),
    ("Live", "Live Archive", vt.CARRIES), ("!!!", "Somebody Else", vt.NOBODYS), ("Various Artists", "Various Artists - Topic", vt.NOBODYS),
])
def test_a_channel_is_the_artists_by_whole_words(artist, channel, owner):
    assert vt.Context(TrackQuery(artist=artist, title="One")).owner(channel) == owner


def test_the_channel_not_the_title_says_whose_recording_it_is():
    cover, own = ("cover", "Band - Harbour", 200, "Somebody Else"), ("own", "Harbour", 204, "Band - Topic")
    assert _picks([("Harbour", 200)], cover, own) == ["own"]
    assert _picks([("Harbour", 200)], cover) == [None]


def test_a_channel_with_two_of_the_albums_titles_in_two_videos_holds_the_album():
    rows = [("Harbour", 200), ("Anchor", 300), ("Tide", 400)]
    a, b, c = ("a", "Band - Harbour", 209, "Archive"), ("b", "Band - Anchor", 309, "Archive"), ("c", "Tide", 409, "Archive")
    assert _picks(rows, a, b, c) == ["a", "b", "c"]
    assert _picks(rows, a) == _picks(rows, a, ("b", "Band - Anchor (8D Audio)", 302, "Archive")) == [None] * 3
    assert _picks(rows, a, ("b", "Band - Anchor", None, "Archive")) == [None] * 3       # no length to say so
    assert _picks(rows, a, b, ("c", "Tide", None, "Archive")) == ["a", "b", None]


def test_one_video_or_one_title_vouches_for_nothing():
    twice = [("Harbour", 200), ("Harbour", 201)]
    assert _picks(twice, ("a", "Band - Harbour", 200, "Stranger")) == [None, None]
    assert _picks(twice, ("a", "Band - Harbour", 200, "Stranger"), ("b", "Band - Harbour", 201, "Stranger")) == [None, None]
    aria = "Goldberg Variations, BWV 988: Aria"             # one listing that may be either of two rows
    assert _picks([(aria, 200), (f"{aria} da capo", 201)], ("a", f"Band - {aria} da Capo e fine", 200, "Stranger")) == [None, None]


def test_an_artist_of_signs_alone_has_no_channel_of_his_own_but_an_album():
    rows = [("Harbour", 200), ("Anchor", 300)]
    listed = [(t, t, s, "Somebody - Topic") for t, s in rows]
    assert _picks(rows, *listed[:1], artist="!!!") == [None, None]
    assert _picks(rows, *listed, artist="!!!") == ["Harbour", "Anchor"]


def test_a_strangers_own_songs_are_no_album_of_ours():
    rows = [("Home", 200), ("Intro", 60)]
    for title in ("Other Act - {}", "{}"):
        assert _picks(rows, *[(t, title.format(t), s + 6, "Other Act") for t, s in rows]) == [None, None]
    assert _picks(rows, *[(t, f"Band - {t}", s + 6, "Other Act") for t, s in rows]) == ["Home", "Intro"]
    assert _picks(rows, *[(t, f"Band - {t}", s, "Karaoke Nights") for t, s in rows]) == [None, None]


@pytest.mark.parametrize("listing", ["Band - {} [Label One]", "Band - {} (Official Audio) | Label One"])
def test_a_label_signs_its_uploads(listing):
    rows = [("Harbour", 200), ("Anchor", 300)]
    listed = [(t, listing.format(t), s, "Label One") for t, s in rows]
    assert _picks(rows, *listed) == ["Harbour", "Anchor"]
    assert _picks(rows, *[(i, t, s, "Somebody") for i, t, s, _c in listed]) == [None, None]
    assert _picks(rows, *[(t, f"Band - {t} [8D Audio]", s, "8D Audio") for t, s in rows]) == [None, None]
    assert _picks(rows, *[(t, f"Band - {t} (Isolated Vocals)", s, "Isolated Vocals") for t, s in rows]) == [None, None]


def test_an_artist_named_channel_with_another_piece_leaves_the_albums_evidence_standing():
    """Promises: a channel "DG and Floating Points" answered every movement
    with a piece of another work, and the label's own uploads were never asked."""
    rows = [(f"Promises: Movement {n}", 150 + n * 50) for n in (1, 2, 3)]
    listed = [x for n in (1, 2, 3) for x in (
        (f"other{n}", f"Movement {n}: Hope", 46, "Label Two and Band"),
        (f"own{n}", f"Band, Guest & Orchestra - Promises [Movement {n}]", 150 + n * 50, "Label One"))]
    assert _picks(rows, *listed, album="Promises") == ["own1", "own2", "own3"]


def test_the_players_page_carries_their_album_and_a_strangers_never_vouches():
    """Erik Hall's Music for 18 Musicians: title for title, near the same lengths."""
    rows = [("Harbour", 200), ("Anchor", 300)]

    def page(channel):
        return [(t, t, s, channel) for t, s in rows]
    assert _picks(rows, *page("Bob Ray - Topic"), artist="Ann Lee & Bob Ray") == ["Harbour", "Anchor"]
    assert _picks(rows, *page("Release - Topic")) == ["Harbour", "Anchor"]
    assert _picks(rows, *page("Somebody Else - Topic")) == [None, None]
    assert _picks(rows, *page("Kana - Topic"), artist="大貫妙子") == ["Harbour", "Anchor"]
    assert _picks(rows, *page("大貫妙子 - Topic"), artist="Kana") == ["Harbour", "Anchor"]
    assert _picks(rows, *page("Bob Archive"), artist="Bob Ray & Exile") == ["Harbour", "Anchor"]
    assert _picks(rows, *page("Bob Archive"), artist="Ann Lee") == [None, None]


def test_a_performed_work_takes_its_performers_channel_alone():
    rows = [(f"Section {n}", 200 + n) for n in (1, 2)]
    kw = {"artist": "Composer", "performers": ("The Ensemble",)}
    others = [(f"other{n}", f"Composer - Section {n}", 200 + n, "Another Ensemble") for n in (1, 2)]
    own = [(f"own{n}", f"Section {n}", 204 + n, "The Ensemble - Topic") for n in (1, 2)]
    assert _picks(rows, *others, *own, **kw) == ["own1", "own2"]
    assert _picks(rows, *others, **kw) == [None, None]
    # his composer's page holds every ensemble's reading: to the second, or not at all
    page = [(f"page{n}", f"Section {n}", 200 + n + off, "Composer - Topic") for n, off in ((1, 1), (2, 6))]
    assert _picks(rows, *page, **kw) == ["page1", None]


# ---- the album read as one ------------------------------------------------------------

def test_one_video_is_one_rows():
    """Two tracks of one title and nearly one length: two uploads of one channel
    are both of them, two channels' may be one; and where there is one, one row
    goes without."""
    rows = [("Exchange", 251.2), ("Exchange", 250.4)]
    assert _picks(rows, ("a", "Exchange", 251, "Band"), ("b", "Exchange", 250, "Band")) == ["a", "b"]
    assert _picks(rows, ("a", "Exchange", 251, "Band"), ("b", "Exchange", 250, "Band - Topic")) == ["a", None]
    assert _picks(rows, ("a", "Exchange", 251, "Band")) == ["a", None]
    assert _picks(rows, ("a", "Exchange", 250, "Band"), wanted=[0]) == [None]


def test_of_two_lengths_of_one_title_a_listing_is_the_nearer_ones():
    rows = [("Fratres", 692), ("Fratres", 719)]
    piano, cellos = ("piano", "Fratres", 689, "Band"), ("cellos", "Fratres", 712, "Band - Topic")
    assert _picks(rows, piano, cellos) == ["piano", "cellos"]
    assert _picks(rows, cellos, ("again", "Fratres", 713, "Band - Topic")) == [None, "again"]


def test_a_number_after_a_title_the_album_has_twice_says_which():
    rows = [("Pulses", 300), ("Anchor", 200), ("Pulses", 303)]
    assert _picks(rows, ("one", "Pulses", 300, "Band"), ("two", "Pulses II", 304, "Band")) == ["one", None, "two"]
    assert _picks(rows[:2], ("two", "Pulses II", 300, "Band")) == [None, None]


def test_a_title_that_says_nothing_is_borne_out_by_the_album():
    """"#3" on the artist's own page, or a title in another script: taken when
    most of the album is there so, each row in a video of its own."""
    rows = [("Квітка", 200), ("Дощ", 230), ("Місто", 260), ("Ранок", 290), ("Зима", 320)]
    names = ["Flower", "#2", "City", "Morning", "Winter"]
    listed = [(n, n, s + 1, "Band") for n, (_t, s) in zip(names, rows)]
    assert _picks(rows, *listed) == names
    assert _picks(rows, *listed[:3]) == [*names[:3], None, None]
    assert _picks(rows, *listed[:2]) == [None] * 5
    assert _picks(rows[:1], *listed[:1]) == [None]                          # nothing bears a lone row out
    assert _picks([(t, 200 + n) for n, (t, _s) in enumerate(rows)], *[(n, n, 202, "Band") for n in names[:2]]) == [None] * 5
    assert _picks(rows, *[(n, n, s, "Somebody") for n, _t, s, _c in listed]) == [None] * 5
    # the rows that say something bear out no other
    said = [(t, t, s, "Band") for t, s in rows[1:]]
    assert _picks(rows, listed[0], *said) == [None, *(t for t, _s in rows[1:])]
    # a word we can read is no silence
    latin = [(t, s) for t, (_u, s) in zip(("Harbour", "Anchor", "Tide", "Gull", "Quay"), rows)]
    assert _picks(latin, *[(n, f"Winter {n}", s, "Band") for n, (_t, s) in enumerate(rows, 3)]) == [None] * 5
    assert _picks(latin, *[(n, f"#{n}", s, "Band") for n, (_t, s) in enumerate(rows, 3)]) == [3, 4, 5, 6, 7]
    # the search that found it is the row's own
    queries = [_q(t, s) for t, s in rows]
    assert _resolve({"Band Квітка": listed}, *queries)[0] == [None] * 5


@pytest.mark.parametrize("wanted", [None, [1]], ids=["the album", "one row alone"])
@pytest.mark.parametrize("album, listed, kind", [
    # a concert whose title does not say so: its uploads do, though the studio's are as near
    ("At the Hall", lambda n, t: [("live", f"{t} (Live at the Hall)", 3), ("plain", t, 6)], "live"),
    # ... or nearer, but no album's own: another recording under the title
    ("At the Hall", lambda n, t: [("live", f"{t} (Live at the Hall)", 6 + 3 * n), ("plain", t, 5 + 2 * n)], "live"),
    # ... each from another city of the tour, which the year alone ties to the album
    ("Europe '72", lambda n, t: [("live", f"{t} (Live in City {'ABCD'[n]}, 1972) [2001 Remaster]", 4)], "live"),
    ("En la Sala", lambda n, t: [("live", f"{t} (En Vivo)", 3), ("plain", t, 6)], "live"),
    # a concert by its title, its studio versions no nearer than a song's always are
    ("Live in Tokyo", lambda n, t: [("live", f"{t} (Live in Tokyo)", 0), ("plain", t, 6)], "live"),
    # the word in a studio album's title is only a word of its title
    ("Live Through It", lambda n, t: [("live", f"{t} (Live)", 3), ("plain", f"{t} - Live Through It", 1)], "plain"),
    ("Live Through It", lambda n, t: [("live", f"{t} (Live)", 3), ("plain", t, 1)], "plain"),
    # half of the songs heard on stage make no concert of a studio album
    ("Lanterns", lambda n, t: [("live", f"{t} (Live at Hall One)", 0)] * (n == 1) + [("plain", t, 5)], "plain"),
])
def test_an_album_is_a_concert_when_its_own_uploads_say_so(album, listed, kind, wanted):
    rows = [(t, 200 + 100 * n) for n, t in enumerate(("Harbour", "Anchor", "Tide", "Gull"))]
    listings = [(f"{k}{n}", title, s + off, "Band") for n, (t, s) in enumerate(rows) for k, title, off in listed(n, t)]
    assert _picks(rows, *listings, album=album, wanted=wanted) == [f"{kind}{n}" for n in (wanted or range(4))]


def test_an_album_is_told_a_concert_by_most_of_its_rows():
    rows = [(t, 200 + 100 * n) for n, t in enumerate(("Harbour", "Anchor", "Tide", "Gull"))]
    plain = [(f"plain{n}", t, s, "Band") for n, (t, s) in enumerate(rows)]
    live = [(f"live{n}", f"{t} (Live at Hall One)", s, "Band") for n, (t, s) in enumerate(rows)]
    assert _picks(rows, *plain[:2], *live[2:]) == ["plain0", "plain1", None, None]
    assert _picks(rows, *plain[:1], *live[1:]) == ["plain0", "live1", "live2", "live3"]
    # the album's name is no take where the album is none
    named = ("named", "Gull - Live Through It", 500, "Band")
    assert _picks(rows, *plain[:3], named, album="Live Through It") == ["plain0", "plain1", "plain2", "named"]


def test_what_a_concert_takes_beside_its_own_uploads():
    rows = [("Harbour", 200), ("Anchor", 300), ("Tide", 400)]
    live = [(f"live{n}", f"{t} (Live On Radio Unplugged, 1993)", s, "Band") for n, (t, s) in enumerate(rows)]

    def tide(*listings):
        return _picks(rows, *live[:2], *listings, album="Radio Unplugged")[2]
    assert tide(("plain", "Tide", 406, "Band")) is None                      # the studio's
    assert tide(("plain", "Tide", 402, "Band")) == "plain"                   # an Art Track, to the second
    assert tide(("other", "Tide (Live at Reading '92)", 406, "Band")) is None
    assert tide(("other", "Tide (Live at Reading '92)", 400, "Band"), ("own", "Tide (Unplugged)", 405, "Band")) == "own"
    assert tide(("other", "Tide (Live at Reading '92)", 402, "Band"), ("plain", "Tide", 400, "Band")) == "other"
    assert tide(("cover", "Tide Unplugged Guitar Cover | Radio Unplugged", 400, "Band Guitars")) is None


@pytest.mark.parametrize("album, said", [("Lanterns (Instrumentals)", "Instrumental"), ("Lanterns: The Remixes", "Remix"),
                                         ("The Lanterns Demos", "Demo")])
def test_an_album_made_over_never_takes_the_original(album, said):
    rows = [("Harbour", 200), ("Anchor", 300)]
    plain, made = ("plain", "Harbour", 200, "Band"), ("made", f"Harbour ({said})", 203, "Band")
    assert _picks(rows, plain, made, album=album) == ["made", None]
    assert _picks(rows, plain, album=album) == [None, None]
    assert _picks([(f"Harbour (Night Owl {said.lower()})", 200)], ("own", f"Harbour (Night Owl {said})", 206, "Band"),
                  album=album) == ["own"]


def test_with_no_length_the_album_under_its_own_name_is_no_track():
    whole = [("whole", "Lanterns (Full Album)", 2400, "Band"), ("bare", "Band - Lanterns (1973)", 2400, "Band")]
    assert _picks([("Lanterns", None), ("Harbour", None)], *whole) == [None, None]
    assert _picks([("Harbour", None)], ("h", "Harbour", 200, "Band"), ("x", "Harbour (Full Album)", 2400, "Band")) == ["h"]
    assert _picks([("Harbour", None)], ("x", "Harbour (Full Album)", 2400, "Band")) == [None]
    assert _picks([("Lanterns", 240)], ("h", "Lanterns", 241, "Band")) == ["h"]


def test_what_ranks_the_uploads_that_stand():
    def first(*listings):
        return _picks([("Harbour", 200), ("Anchor", 300)], *listings)[0]
    fan, page = ("fan", "Band - Harbour", 200, "Archive Of The Band"), ("page", "Harbour", 202, "Band")
    assert first(fan, page) == "page"
    assert first(("clean", "Harbour [Clean]", 200, "Band"), page) == "page"
    rip = [("rip", "Band - Harbour", 200, "Archive"), ("rip2", "Band - Anchor", 300, "Archive")]
    assert first(*rip, ("far", "Harbour", 207, "Band")) == "far"               # the artist's before the album's
    own = [("a", "Harbour", 200, "Band Archive One"), ("b", "Harbour", 201, "Band Archive Two"),
           ("c", "Anchor", 300, "Band Archive Two")]
    assert first(*own) == "b"                                                  # an album from one transfer
    work = "Sonata no. 1 in G minor, BWV 1001: I. Adagio"
    assert _picks([(work, 200)], ("told", "Violin Sonata No. 1 in G Minor, BWV 1001: I. Adagio", 200, "Band"),
                  ("said", work, 201, "Band")) == ["said"]


# ---- the searches it costs ----------------------------------------------------------------

def test_what_one_rows_search_found_answers_its_neighbour():
    one = [("a", "One", 100, "Band"), ("b", "Two", 200, "Band")]
    got, p = _resolve({"Band One": one, "Band Two": [("x", "Two", 260, "Band")]}, _q("One", 100), _q("Two", 200))
    assert got == ["a", "b"] and sorted(p.asked) == ["Band One", "Band Two"]


def test_rows_of_one_title_share_its_search():
    _got, p = _resolve({"Band Exchange": [("a", "Exchange", 251, "Band"), ("b", "Exchange", 250, "Band")]},
                       _q("Exchange", 251.2), _q("Exchange", 250.4))
    assert p.asked == ["Band Exchange"]


def test_a_title_that_names_nothing_is_asked_again_with_its_album():
    got, p = _resolve({"Band Peace": [("x", "Peace of Mind", 300, "Another")],
                       "Band Love": [("l", "Love", 170, "Band")],
                       "Band Lanterns Peace": [("p", "Peace", 112, "Band")]}, _q("Peace", 112), _q("Love", 170))
    assert got == ["p", "l"]
    assert p.asked.count("Band Lanterns Peace") == 1 and "Band Lanterns Love" not in p.asked
    _got, p = _resolve({}, _q("Lanterns at Sea", 200))
    assert p.asked == ["Band Lanterns at Sea"]


def test_a_row_its_own_search_answers_costs_one_search():
    queries = [_q("One", 100), _q("Two", 200), _q("Three", 300)]
    got, p = _resolve({"Band One": [("a", "One", 100, "Band")]}, *queries, wanted=[0])
    assert got == ["a"] and p.asked == ["Band One"]


@pytest.mark.parametrize("album, first, other, better", [
    ("Lanterns", ("far", "One", 105), [("own", "One", 100)], "own"),                          # only roughly as long
    ("Lanterns", ("near", "Lacker One", 100), [("own", "Laker One", 101)], "own"),          # not our title in full
    ("Live in Tokyo", ("plain", "One", 100), [("own", "One (Live in Tokyo)", 101), ("two", "Two (Live in Tokyo)", 200)],
     "own"),                                                                                # the album is a concert
    ("Lanterns", ("plain", "One", 100), [], "plain"),
])
def test_a_pick_in_doubt_asks_the_album(album, first, other, better):
    title = "Laker One" if "Lacker" in first[1] else "One"
    queries = [_q(title, 100, album=album), _q("Two", 200, album=album)]
    got, p = _resolve({f"Band {title}": [(*first, "Band")], "Band Two": [(*x, "Band") for x in other]}, *queries, wanted=[0])
    assert got == [better] and p.asked == [f"Band {title}", "Band Two"][:2 if other else 1]


def test_a_tap_asks_whether_the_album_is_a_concert_when_one_is_as_near():
    rows = [(t, 200 + 100 * n) for n, t in enumerate(("Harbour", "Anchor", "Tide"))]
    searches = {f"Band {t}": [(f"plain {t}", t, s, "Band"), (f"live {t}", f"{t} (Live at Hall One)", s + 1, "Band")]
                for t, s in rows}
    _got, p = _resolve(searches, *(_q(t, s) for t, s in rows), wanted=[0])
    assert len(p.asked) == 3


SILENT = ProviderUnavailable("youtube search timeout")


def test_a_search_that_gave_no_answer_is_no_miss_and_asks_for_nothing_more():
    queries = [_q("One", 100), _q("Two", 200), _q("Three", 300)]
    p = Recorded({"Band One": SILENT, "Band Two": [("b", "Two", 200, "Band")]})
    one, two = p.resolve_batch(queries, [0, 1])
    assert one is SILENT and two.source_id == "b" and p.asked == ["Band One", "Band Two"]
    p = Recorded({"Band One": SILENT})
    assert p.resolve_batch(queries, [0]) == [SILENT] and p.asked == ["Band One"]


def test_a_miss_while_a_neighbours_search_was_silent_is_no_answer():
    p = Recorded({"Band One": [("x", "Other", 300, "Band")], "Band Two": SILENT})
    assert p.resolve_batch([_q("One", 100), _q("Two", 200)], [0]) == [SILENT]


def test_the_alternate_name_is_a_round_of_its_own_and_answers_the_whole_album():
    titles = {"One": 100, "Two": 200, "Three": 300}
    queries = [_q(t, s, artist="大貫妙子", artist_alts=("Kana",)) for t, s in titles.items()]
    assert _resolve({"Kana One": [(t, t, s, "Taeko Ohnuki - Topic") for t, s in titles.items()]}, *queries)[0] == list(titles)
    p = Recorded({f"大貫妙子 {t}": SILENT for t in titles})
    assert p.resolve_batch(queries, [0, 1, 2]) == [SILENT] * 3 and len(p.asked) == 3


def test_a_lone_track_is_resolved_by_the_same_rules_and_says_why_not():
    def why(*listings):
        with pytest.raises(Refused) as refused:
            Recorded({"Band Harbour": listings})._resolve(TrackQuery(artist="Band", title="Harbour", duration=200))
        return refused.value.code, str(refused.value)
    assert why() == ("not_found", "youtube: no results")
    assert why(("x", "Harbour", 200, "Else")) == ("no_match", "youtube: no artist match")
    assert why(("x", "Anchor", 200, "Band")) == ("no_match", "youtube: no listing of this recording")
    assert why(("x", "Harbour", 260, "Band")) == ("no_match", "youtube: no length match (catalog 200s, nearest 260s)")
    with pytest.raises(ProviderUnavailable):
        Recorded({"Band Harbour": SILENT})._resolve(TrackQuery(artist="Band", title="Harbour", duration=200))


class Asked(YouTubeProvider):
    """The provider over a yt-dlp that answers as `says`, and an api_cooldown
    that keeps what it is told in memory."""

    def __init__(self, monkeypatch, says):
        super().__init__()
        self.runs, self.armed, self.until, self.most, self.now = [], [], None, 0, 0
        lock = threading.Lock()

        def run(args, **_kw):
            with lock:
                self.runs.append(args[0])
                self.now += 1
                self.most = max(self.most, self.now)
            try:
                code, out, err = says(len(self.runs))
            finally:
                with lock:
                    self.now -= 1
            if code:
                raise subprocess.CalledProcessError(code, args, out, err)
            return subprocess.CompletedProcess(args, 0, out, err)

        def arm(source, reason):
            self.armed.append((source, reason))
            self.until = datetime.now(timezone.utc) + timedelta(minutes=30)

        def clear(source):
            self.until = None
        monkeypatch.setattr(self, "_run", run)
        monkeypatch.setattr(youtube.api_cooldown, "cooling_down", lambda source: (
            self.until if self.until and self.until > datetime.now(timezone.utc) else None))
        monkeypatch.setattr(youtube.api_cooldown, "arm", arm)
        monkeypatch.setattr(youtube.api_cooldown, "clear", clear)


REFUSED = "ERROR: Unable to download API page: HTTP Error 429: Too Many Requests"


def test_a_refusal_stops_the_albums_searches_and_pauses_every_other(monkeypatch):
    """One strike however many were under way, the album's others never made
    whatever the ones begun before it find, and a tap while it lasts asks
    nothing; the first answer after it ends it."""
    begun, refused = threading.Barrier(8), threading.Event()

    def says(n):
        begun.wait(10)
        if n <= 2:
            return 1, "", REFUSED
        assert refused.wait(10)
        return 0, "", ""
    p = Asked(monkeypatch, says)
    arm = youtube.api_cooldown.arm
    monkeypatch.setattr(youtube.api_cooldown, "arm", lambda *a: (arm(*a), refused.set()))
    queries = [_q(f"Song of day {n}", 200) for n in range(40)]
    got = p.resolve_batch(queries, list(range(40)))
    assert len(p.runs) == 8 and all(isinstance(r, ProviderUnavailable) for r in got)
    assert all(run.startswith("ytsearch20:") for run in p.runs)             # one page of YouTube's answer, whole
    assert p.armed == [("youtube", "youtube refused a search: HTTP Error 429")] and p.until
    assert isinstance(p.resolve_batch(queries, [30])[0], ProviderUnavailable) and len(p.runs) == 8
    p.until = datetime.now(timezone.utc) - timedelta(seconds=1)
    p._run = lambda args, **_kw: subprocess.CompletedProcess(args, 0, "v\tSong of day 1\t200\tBand\n", "")
    assert _ids(p.resolve_batch(queries, [1])) == ["v"] and p.until is None


def test_a_search_that_only_failed_pauses_nothing(monkeypatch):
    p = Asked(monkeypatch, lambda n: (1, "", "ERROR: Unable to download API page: Connection reset by peer"))
    assert isinstance(p.resolve_batch([_q("One", 100)], [0])[0], ProviderUnavailable) and p.armed == []


def test_the_searches_under_way_are_the_processs_not_an_albums(monkeypatch):
    def slow(_n):
        time.sleep(0.02)
        return 0, "", ""
    p = Asked(monkeypatch, slow)
    albums = [threading.Thread(target=p.resolve_batch, args=([_q(f"Song {a} {n}", 200) for n in range(12)], list(range(12))))
              for a in "ABC"]
    for t in albums:
        t.start()
    for t in albums:
        t.join()
    assert len(p.runs) == 72 and p.most <= 8


def test_a_hundred_rows_that_match_nothing_are_read_in_seconds():
    """The dearest albums: every listing as long as every row, on the artist's
    own page, and none the track — words apart, or a number apart. Two seconds
    of this thread each, 26 where every pair of titles was read to the end. The
    seconds are the machine's (a traced run, a quiet power mode), so they are
    held against a piece of the same work done beside them: 14 of it, and 180."""
    rnd = random.Random(5)
    words = ["".join(rnd.choice("bdfglmnprst") + rnd.choice("aeiou") for _ in range(rnd.randint(1, 3))) for _ in range(600)]

    def a_piece_of_reading():
        start = time.thread_time()
        for n in range(20000):
            vt.words.__wrapped__(sonata.format(n, n + 20, n % 3))
        return time.thread_time() - start

    def some(n, among):
        return " ".join(rnd.sample(among, n))
    sonata = "Sonata no. {} in C minor, op. {} no. {}: II. Allegro ma non troppo"
    for titles, listing in (([some(rnd.randint(1, 4), words[:300]) for _ in range(100)], lambda: some(3, words[300:])),
                            ([sonata.format(n, n + 20, n % 3) for n in range(100)],
                             lambda: "Violin " + sonata.format(rnd.randrange(200, 300), rnd.randrange(20, 120), 1))):
        searches = {f"Band {t}": [(f"{n}-{k}", listing(), 198 + k % 6, "Band - Topic") for k in range(20)]
                    for n, t in enumerate(titles)}
        yard = a_piece_of_reading()
        start = time.thread_time()
        got, _ = _resolve(searches, *(_q(t, 200) for t in titles))
        took = time.thread_time() - start
        assert not any(got) and took < 30 * (yard + a_piece_of_reading())
