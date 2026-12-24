"""An artist's loose tracks form one album (SINGLES-1, B-400): the folder
rule's nomination (album_identity.assign_dir_albums, PROPOSAL §3.1 with the
owner's Q2 and Q3), the canon's last word as the rule's input (§9), and the
id the kind is an input of (§3.2). Pure logic: no database."""

import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from album_identity import (LOOSE, VARIOUS_ARTISTS, assign_dir_albums, bracket_mark,  # noqa: E402
                            group_key, lifted_title)
from uuid_utils import album_uuid, loose_album_uuid, normalize  # noqa: E402


def _f(path, artist, album=None, track=None, disc=None, album_artist=None):
    return {"album": album, "disc": disc, "track": track, "artist_key": album_artist or artist,
            "artist": artist, "path": path}


def _assigned(d, files, bound=None, **kw):
    out = assign_dir_albums(d, files, bound, **kw)
    return None if out is None else {v[:2] for v in out.values()}


def test_the_id_holds_the_artist_alone_and_meets_no_title():
    a = loose_album_uuid("Aero Chord")
    assert album_uuid("whatever", "Aero Chord", loose=True) == a
    assert loose_album_uuid("aero  chord ") == a
    # no title's key is #loose: not the display name, not the reserved word
    assert a not in {album_uuid(t, "Aero Chord") for t in ("Other tracks", "Loose", "#loose", "", "#")}
    assert normalize("#loose") != "#loose"


def test_a_folder_named_after_its_one_artist_holds_his_loose_tracks():
    d = "/m/Aero Chord"
    files = [_f(f"{d}/{n}.flac", "Aero Chord") for n in ("Surface", "Boundless", "Shadows")]
    assert _assigned(d, files) == {(LOOSE, "Aero Chord")}
    # tagged singles, each its own album tag, fold the same way
    singles = [_f(f"{d}/{n}.flac", "Aero Chord", album=n, track=1) for n in ("Surface", "Boundless")]
    assert _assigned(d, singles) == {(LOOSE, "Aero Chord")}


def test_a_bracketed_folder_holds_its_artist_s_loose_tracks_in_the_same_album():
    d = "/m/Aero Chord/[TR24]"
    files = [_f(f"{d}/{n}.flac", "Aero Chord") for n in ("Surface", "Ghost")]
    assert _assigned(d, files) == {(LOOSE, "Aero Chord")}
    assert group_key(LOOSE, "Aero Chord") == (LOOSE, normalize("Aero Chord"))
    assert group_key(LOOSE, "Aero Chord") != group_key("Loose", "Aero Chord")


def test_an_untagged_self_titled_album_numbered_1_to_n_stays_an_album():
    d = "/m/Kino"
    files = [_f(f"{d}/{n:02d}.flac", "Kino", track=n) for n in (1, 2, 3)]
    assert _assigned(d, files) == {("Kino", "Kino")}
    # two discs, each its own run 1..N
    two = [_f(f"{d}/{x}{n}.flac", "Kino", track=n, disc=x) for x in (1, 2) for n in (1, 2)]
    assert _assigned(d, two) == {("Kino", "Kino")}
    # one gap, or one file alone, is no tracklist
    assert _assigned(d, [_f(f"{d}/{n}.flac", "Kino", track=n) for n in (1, 3)]) == {(LOOSE, "Kino")}
    assert _assigned(d, [_f(f"{d}/1.flac", "Kino", track=1)]) == {(LOOSE, "Kino")}


def test_a_release_named_folder_stays_and_a_tagged_album_keeps_its_tags():
    d = "/m/Aero Chord/Surface"
    assert _assigned(d, [_f(f"{d}/{n}.flac", "Aero Chord") for n in "ab"]) == {("Surface", "Aero Chord")}
    d = "/m/Aero Chord"
    tagged = [_f(f"{d}/{n}.flac", "Aero Chord", album="Surface", track=n) for n in (1, 2)]
    assert assign_dir_albums(d, tagged) is None


def test_a_disc_ripped_without_a_name_is_named_by_its_folder():
    """"Unknown Album" is what a ripper writes with no network, not a title
    (CANON-MEND-2, M6)."""
    def rip(d, album):
        return [_f(f"{d}/{n:02d}.flac", "Unknown Artist", album=album, track=n) for n in (1, 2)]
    for album in ("Unknown Album", " unknown  album ", None):
        assert _assigned("/m/Tape 7", rip("/m/Tape 7", album)) == {("Tape 7", "Unknown Artist")}
    assert assign_dir_albums("/m/Tape 7", rip("/m/Tape 7", "The Unknown Album")) is None
    # beside a tagged album, in one folder
    both = rip("/m/Tape 7", "Unknown Album") + [_f("/m/Tape 7/s.flac", "Kino", album="Surface", track=1)]
    assert _assigned("/m/Tape 7", both) == {("Tape 7", "Unknown Artist"), ("Surface", "Kino")}
    # what an older copy was minted under is read as it was
    assert assign_dir_albums("/m/Tape 7", rip("/m/Tape 7", "Unknown Album"), nominate=False) is None


def test_a_various_artists_pile_that_names_no_artist_stays():
    d = "/m/Trap/[VA]"
    files = [_f(f"{d}/{a}.flac", a, album=f"{a} EP", track=1) for a in ("Ana", "Bo", "Cy")]
    assert _assigned(d, files) == {("[VA]", VARIOUS_ARTISTS)}


def test_a_various_artists_fold_whose_folder_names_a_credited_artist_is_his():
    """Q3: an artist's remixes and features. The container names him; for a
    bracketed leaf the container is its parent."""
    d = "/m/Timmy Trumpet"
    files = [_f(f"{d}/1.flac", "Timmy Trumpet & Savage", album="Freaks", track=1),
             _f(f"{d}/2.flac", "Timmy Trumpet", album="Narco", track=1),
             _f(f"{d}/3.flac", "KSHMR", album="Toca", track=1)]
    assert _assigned(d, files) == {(LOOSE, "Timmy Trumpet")}
    d = "/m/Chasing Shadows/[MP3]"
    files = [_f(f"{d}/1.flac", "Chasing Shadows", album="A", track=1),
             _f(f"{d}/2.flac", "Ivy Lab", album="B", track=1)]
    assert _assigned(d, files) == {(LOOSE, "Chasing Shadows")}


def test_the_owner_s_own_words_for_a_folder_stay_albums():
    """Q2: "other", "best", "Singles" name no artist and are no mark."""
    for word in ("Singles", "other", "best"):
        d = f"/m/Aero Chord/{word}"
        files = [_f(f"{d}/{n}.flac", "Aero Chord", album=n, track=1) for n in ("Surface", "Boundless")]
        assert _assigned(d, files) == {(word, "Aero Chord")}


def test_a_copy_the_canon_bound_keeps_its_album():
    """§9: the canon's verdict is the rule's input — a group of the folder's
    whose files sit in a bound copy stays where it is, the folder album or
    the album a bracketed leaf was lifted out as, and a file read later
    joins it."""
    d = "/m/Aero Chord"
    files = [_f(f"{d}/{n}.flac", "Aero Chord") for n in ("Surface", "Boundless", "Shadows")]
    held = {files[0]["path"]: ("Aero Chord", "Aero Chord"), files[1]["path"]: ("Aero Chord", "Aero Chord")}
    assert _assigned(d, files, held) == {("Aero Chord", "Aero Chord")}
    d = "/m/Artist/Album Title/[TR24]"
    files = [_f(f"{d}/{n}.flac", "Artist") for n in ("One", "Two", "Three")]
    assert _assigned(d, files) == {(LOOSE, "Artist")}
    assert _assigned(d, files, {f["path"]: ("Album Title", "Artist") for f in files}) == \
        {("Album Title", "Artist")}
    # a verdict on another copy of the folder lifts nothing
    assert _assigned(d, files, {f"{d}/Elsewhere.flac": ("Other", "Artist")}) == {(LOOSE, "Artist")}


def test_a_bound_copy_an_older_scan_credited_otherwise_keeps_its_album():
    """The verdict is on the copy: one an older scan stored under another
    credit than the rule now gives it (its first file's artist) is still the
    copy the canon bound, and stays."""
    d = "/m/Aero Chord"
    files = [_f(f"{d}/{n}.flac", "Aero Chord") for n in ("Surface", "Boundless")]
    stored = ("Aero Chord", "Aero Chord feat. Mo")
    assert group_key(*stored) != group_key("Aero Chord", "Aero Chord")
    assert _assigned(d, files, {f["path"]: stored for f in files}) == {stored}


def test_a_credit_that_names_no_artist_gathers_no_loose_tracks():
    """A Various Artists pile in a folder of that name, or in a mark under
    it, and a pile its tags credit to "VA": no artist's loose tracks."""
    for d in ("/m/Various Artists", "/m/Various Artists/[MP3]"):
        files = [_f(f"{d}/{a}.flac", a, album=f"{a} EP", track=1, album_artist=VARIOUS_ARTISTS)
                 for a in ("Ana", "Bo", "Cy")]
        assert LOOSE not in {t for t, _c in _assigned(d, files)}
    d = "/m/Trap/[MP3]"
    files = [_f(f"{d}/{n}.flac", n, album_artist="VA") for n in ("One", "Two")]
    assert _assigned(d, files) == {("[MP3]", "VA")}


def test_the_lifted_title_is_the_nearest_folder_that_is_no_mark():
    assert lifted_title("/m/Artist/Album Title/[TR24]") == "Album Title"
    assert lifted_title("/m/Artist/Album Title/[TR24]/[MP3]") == "Album Title"
    assert lifted_title("/m/USSR/Kino/[MP3]") == "Kino"
    assert lifted_title("/m/Aero Chord") == "Aero Chord"
    assert bracket_mark(" [bandcamp] ") and not bracket_mark("[a] b") and not bracket_mark("Singles")


def test_without_nomination_the_rule_is_the_one_before():
    d = "/m/Aero Chord"
    files = [_f(f"{d}/{n}.flac", "Aero Chord") for n in ("Surface", "Boundless")]
    assert _assigned(d, files, nominate=False) == {("Aero Chord", "Aero Chord")}
