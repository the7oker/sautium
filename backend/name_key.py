"""The one key names are compared by across what people write down: a file's
name, MusicBrainz's aliases, our own transliterations."""

import re
import unicodedata

from streaming.base import norm_key

# What parts a name into words: anything not a letter or a digit of any script
_WORD_BREAK = re.compile(r"\W+|_")


def name_key(name: str) -> str:
    """Each of the name's words by norm_key (case and accents folded, every
    script kept, one Unicode form), its word boundaries kept ("R.E.M." is not
    "Rem", nor "M.I.A." "Mia"); where that is empty, a name of marks alone
    ("!!!", "†††"), its own text, case folded and its whitespace collapsed.
    Never empty for a name: "" would be every other such name's too."""
    words = (norm_key(w) for w in _WORD_BREAK.split(unicodedata.normalize("NFC", name or "")))
    return " ".join(w for w in words if w) or " ".join((name or "").casefold().split())
