"""Which version of a piece a name says: a concert's, a demo, an acoustic
reading, one without the voice, one of the voice alone (CANON-MEND-3).

A version named on one side only is another recording: a concert's "Harbour"
is not the studio's, however exactly the two titles agree. Two readings of a
text, because a word is not a claim:

  `claims`  what a text surely says of itself — "(Live)", "Live at …",
            "… Demos", "- Acoustic". "Live Through This", "Live and Let Die",
            "The Way I Live" and "Demolition" claim nothing;
  `says`    any word of it at all, which is enough to agree with a claim.

`same` weighs them: what either side claims and the other nowhere says. Our
side says it in the file's title and its copy's album tag (`album_claims`: a
tag that surely speaks of all its songs, never of its bonus disc);
MusicBrainz in the recording's name and comment, its tracks' names, and the
names, comments and types of the discs, releases and groups it stands on — it writes
"live" in a comment or a type far oftener than in a title. MusicBrainz is not
always told: a take whose length is the file's (TRACK_LENGTH_FIT_S) is that
take, said or not. Not so an instrumental, a karaoke or an a cappella: it
lasts as long as the song it is of.

SQL over whatever text the caller names, as canon.content's _norm and _mix
are; no braces in the patterns, for some of those statements are formatted.
"""
from canon.occurrence import TRACK_LENGTH_FIT_S

_LIVE, _DEMO, _ACOUSTIC, _NO_VOICE, _VOICE_ALONE, _UNPLUGGED = 1, 2, 4, 8, 16, 32
_LASTS_AS_LONG = _NO_VOICE | _VOICE_ALONE

_NO_WORD = "[^[:alnum:][:space:]''’&]"      # what sets a word apart: a dash, a colon, a bracket — no apostrophe
_TAKE = r"(versions?|mix|edit|edition|takes?|recordings?|sessions?|performance|set|album|ep|cd|disc|tracks?|tapes?)"
_A_CAPPELLA = "a[ -]?cap+el+as?"
# "Piano Concert in A minor", "Violin Concert 1": a concerto, misspelt
_NO_CONCERTO = (r"(?<!\m(piano|violin|viola|cello|violoncello|flute|oboe|clarinet|bassoon|horn|trumpet|guitar|harp"
                r"|harpsichord|organ|mandolin|lute|double|triple|brandenburg)\s+)\mconcerts?(?!\s*[#№]|\W*(op|no|nr)\M"
                r"|\s+in [a-h](s|es|is)?\s*([#♯♭]|\W*$|[,:;(]|[ -]?(flat|sharp|major|minor|moll|dur|maj|min)\M))")
# "The Way I Live", "Born to Live": the verb, at a title's end as the word is
_NO_VERB = (r"(?<!\m(to|i|we|you|they|people|and|or|long|don.?t|can.?t|let|ll|must|still|all|here|who|gotta|wanna"
            r"|never|just|only|once)\s+)")


def _set_apart(word: str) -> str:
    """The word opening or closing a bracket, or alone between two marks."""
    return (rf"[([]\s*({word})\M[^])]*[])]|[([][^])]*\m({word})(\s*[])]|\s+{_TAKE}\M|\s*{_NO_WORD})"
            rf"|{_NO_WORD}\s*({word})\s*($|{_NO_WORD})|^\W*({word})\W*$")


# Each kind with letters it cannot be claimed without
_CLAIMS = (
    (_LIVE, ("live", "concert"),
            r"\mlive (at|from)\M|\mlive @|(^|" + _NO_WORD + r"\s*)live (in|on) [[:alnum:]]|\mlive,? [''’]?\d\d+\M"
            r"|\mlive (album|versions?|recordings?|sessions?|concert|performance|bootleg|edition|set)\M"
            r"|^\W*live\s*" + _NO_WORD + "|" + _NO_VERB + r"\mlive\W*$|" + _set_apart("live")
            + r"|\min concert\M|" + _NO_CONCERTO + r"(\s+(in|at|from|[12]\d\d\d)\M|\s*($|" + _NO_WORD + "))"),
    (_DEMO, ("demo",),
            r"\mdemos\M|\mdemo\W*$|\mdemo (versions?|tapes?|recordings?|sessions?|mix|album|cd|ep)\M|\mdemo,? [''’]?\d+\M|"
            + _set_apart("demos?")),
    (_ACOUSTIC, ("acoustic",),
                r"\macoustic( album)?\W*$|\macoustic (versions?|sessions?|mix|edit|edition|recordings?)\M|"
                + _set_apart("acoustic")),
    (_NO_VOICE, ("karaoke", "instrumental"),
                r"\mkaraoke\M|\minstrumentals\M|\minstrumental (versions?|mix|edit|edition|album|cd|disc)\M|"
                + _set_apart("instrumentals?")),
    (_VOICE_ALONE, ("cap",), r"\m" + _A_CAPPELLA + r" (versions?|mix|edit)\M|" + _set_apart(_A_CAPPELLA)),
    (_UNPLUGGED, ("unplugged",), r"\munplugged\M"),
)
_SAYS = (
    (_LIVE, "live|unplugged|concerts?|sessions?|broadcast|festival"),
    (_DEMO, "demos?|outtakes?|takes?|rough|early|unfinished|rehearsals?"),
    (_ACOUSTIC, "acoustic|unplugged|stripped"),
    (_NO_VOICE, "instrumentals?|karaoke|dub|backing tracks?|minus one|no vocals?|without vocals?"),
    (_VOICE_ALONE, _A_CAPPELLA + "|vocals? only|vocals"),
    (_UNPLUGGED, "unplugged|acoustic|live|concert"),        # said either way
)
# Most names have no such word, and are read no further
_SAID = "|".join(words for _bit, words in _SAYS)
# A word some claim is made of
ANY = "live|unplugged|concerts?|demos?|acoustic|instrumentals?|karaoke|" + _A_CAPPELLA
# A tag that speaks of a part of its songs: a bonus disc's, a collection's
# ("Demos & Rarities", "Live/Remix", "Listen Without Prejudice / MTV Unplugged").
_IN_PART = (r"\m(incl\w*|with|plus|bonus|b-sides?|rarities|rare|outtakes|remix(es)?|unreleased)\M| / "
            rf"|\m({ANY})\s*([/&+]|and\M)|([/&+]|\mand)\s*({ANY})\M")


def _bits(kinds) -> str:
    return " | ".join(f"CASE WHEN {test} THEN {bit} ELSE 0 END" for bit, test in kinds)


def _has(text: str, words: str) -> str:
    return rf"lower({text}) ~ '\m({words})\M'"


def _holds(text: str, stems) -> str:
    """Whether `text` holds the letters of any of `stems`: a quarter of a
    pattern's cost, so it goes before one. A LIKE reads two % as one: the
    statements that take parameters need them doubled, the others may."""
    likes = ", ".join(f"'%%{stem}%%'" for stem in stems)
    return f"lower({text}) LIKE ANY (ARRAY[{likes}])"


def says(text: str, claimed: str = None) -> str:
    """The versions `text` has a word of, as bits. Of those in `claimed`
    alone, where the statement is given the files' claims: a parameter, so the
    planner drops the kinds nobody asks about."""
    if claimed:
        return "(" + _bits((bit, f"{claimed} & {bit} <> 0 AND {_has(text, words)}") for bit, words in _SAYS) + ")"
    return f"(CASE WHEN {_has(text, _SAID)} THEN " + _bits((bit, _has(text, words)) for bit, words in _SAYS) + " ELSE 0 END)"


def claims(text: str) -> str:
    """The versions `text` surely names, as bits."""
    stems = [stem for _bit, stems, _pattern in _CLAIMS for stem in stems]
    return (f"(CASE WHEN {_holds(text, stems)} AND {_has(text, ANY)} THEN "
            + _bits((bit, f"{_holds(text, stems)} AND lower({text}) ~ '{pattern}'") for bit, stems, pattern in _CLAIMS)
            + " ELSE 0 END)")


def album_claims(tag: str) -> str:
    """The versions an album tag surely names of every song under it."""
    return f"(CASE WHEN lower({tag}) ~ '{_IN_PART}' THEN 0 ELSE {claims(tag)} END)"


def _tag(album: str) -> str:
    """A copy's album tag, without its artist's name before it: "Live - Copper
    Coast" by the band Live is no concert."""
    tag, rest = f"coalesce(av.raw_title, {album}.title)", "length(av.raw_artist) + 1"
    return (f"(CASE WHEN starts_with(lower({tag}), lower(av.raw_artist)) AND substr({tag}, {rest}, 1) !~ '[[:alnum:]]'"
            f" THEN substr({tag}, {rest}) ELSE {tag} END)")


def of_file(album: str = "a") -> str:
    """What a file says of itself, as the columns `same` reads: over its track
    `t`, its copy `av` and the copy's `album`."""
    tag = _tag(album)
    return f"""{claims('t.title')} | {album_claims(tag)} AS claims, {says(f"concat_ws(' ', t.title, {tag})")} AS says"""


def of_track(album: str = "a", called: str = "0") -> str:
    """… of a track, over its files: one two copies hold claims what both do.
    `called`: what MusicBrainz's releases of the copy's name call their songs
    (mostly), which the copy so says too."""
    tag = _tag(album)
    return (f"bit_and({claims('t.title')} | {album_claims(tag)}) AS claims, "
            f"""bit_or({says(f"concat_ws(' ', t.title, {tag})")} | {called}) AS says""")


def mostly(claims_of_tracks: str) -> str:
    """The version a release calls its songs by, 0 unless three in four are
    called one: "Harbour (live)" all down a concert, whose own name, the
    file's tag, need say nothing of it."""
    return f"percentile_disc(0.25) WITHIN GROUP (ORDER BY {claims_of_tracks})"


def release_says(release: str = "rl", group: str = "g", claimed: str = None) -> str:
    """What a release of a group says of all it holds (of `claimed` alone: says)."""
    return f"""(SELECT {says('told.words', claimed)} FROM (
        SELECT concat_ws(' ', {release}.name, {release}.comment, {group}.name, {group}.comment, (
                   SELECT string_agg(st.name, ' ') FROM mb_release_group_secondary_type_join j
                     JOIN mb_release_group_secondary_type st ON st.id = j.secondary_type
                    WHERE j.release_group = {group}.id)) AS words OFFSET 0) told)"""      # OFFSET 0: read once, not for each bit


def same(o: str, r: str, apart: str) -> str:
    """Whether the owned `o` and MusicBrainz's `r` (each with its `claims` and
    `says`), `apart` seconds between them, may be one recording by the
    versions they name. A CASE against the value it never takes: the planner
    guesses tests on bits to pass almost no row, and joins all that follows
    by nested loops (measured: one artist's albums in 100 s, not 8)."""
    unlike = f"(({r}.claims & ~{o}.says) | ({o}.claims & ~{r}.says))"
    return (f"(CASE WHEN {unlike} <> 0 AND (({unlike} & {_LASTS_AS_LONG}) <> 0"
            f" OR coalesce({apart} > {TRACK_LENGTH_FIT_S}, TRUE)) THEN 1 ELSE 0 END) <> 1")


def heard_of(gid: str) -> str:
    """What the releases this node holds of the recording `gid` say of it. On
    a node fed by slices, whose answers from MusicBrainz carry no comment, the
    slices' word: it only lets a file's own claim agree."""
    return f"""coalesce((
        SELECT bit_or({says("concat_ws(' ', rec.name, rec.comment, mt.name, md.name)")} | {release_says()})
          FROM mb_recording rec
          LEFT JOIN mb_track mt ON mt.recording = rec.id
          LEFT JOIN mb_medium md ON md.id = mt.medium
          LEFT JOIN mb_release rl ON rl.id = md.release
          LEFT JOIN mb_release_group g ON g.id = rl.release_group
         WHERE rec.gid = {gid}), 0)"""
