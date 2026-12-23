"""
A parametric EQ for HQPlayer's Matrix Processor, as the text its Process
field takes: the `iir` plugin's sections, comma-separated (HQPlayer's
manual, §7 and §7.3). Text the person copies works on every node and from a
phone; the file of Room EQ Wizard's format this wrote until 2026-12-23 did
not (its link was plain text in the chat, its request unsigned, its folder a
Docker node's alone).
"""

import json
from typing import Any

# The words a model may use for a filter -> the plugin's own type
_IIR_TYPES = {
    "peak": "peak", "pk": "peak",
    "lowshelf": "lshelf", "lshelf": "lshelf", "lsc": "lshelf",
    "highshelf": "hshelf", "hshelf": "hshelf", "hsc": "hshelf",
    "highpass": "hp", "hp": "hp",
    "lowpass": "lp", "lp": "lp",
    "notch": "notch", "no": "notch",
    "allpass": "ap", "ap": "ap",
    "bandpass": "bp", "bp": "bp",
}
_WITH_GAIN = ("peak", "lshelf", "hshelf")
_SHELVES = ("lshelf", "hshelf")


def _section(n: int, f: Any) -> tuple[str, str]:
    """One filter as the plugin's section, and in words."""
    if not isinstance(f, dict) or "type" not in f or "freq" not in f:
        raise ValueError(f"filter {n} must have 'type' and 'freq'.")
    kind = _IIR_TYPES.get(str(f["type"]).lower().replace("-", "").replace("_", "").replace(" ", ""))
    if kind is None:
        raise ValueError(f"unknown filter type {f['type']!r}. Supported: {', '.join(sorted(set(_IIR_TYPES.values())))}.")
    try:
        freq, gain = float(f["freq"]), float(f.get("gain") or 0.0)
        slope = float(f["slope"]) if kind in _SHELVES and f.get("slope") else None
        q = float(f.get("q") or 0.707)
    except (TypeError, ValueError) as e:
        raise ValueError(f"filter {n}: freq, gain, q and slope are numbers ({e}).") from e
    args, words = [kind, f"f={freq:g}"], [f"{kind} at {freq:g} Hz"]
    if kind in _WITH_GAIN:
        args.append(f"g={gain:g}")
        words.append(f"{gain:+g} dB")
    if slope is not None:
        args.append(f"s={slope:g}")
        words.append(f"slope {slope:g}")
    else:
        args.append(f"q={q:g}")
        words.append(f"Q {q:g}")
    return "iir:" + ";".join(args), ", ".join(words)


def eq_preset(name: str, filters_json: str, description: str = "") -> str:
    """The assistant's answer to an EQ request: the text for the Process
    field and the way to load it. ValueError says what is wrong with the
    filters."""
    filters = json.loads(filters_json)            # a JSONDecodeError is a ValueError
    if not isinstance(filters, list) or not filters:
        raise ValueError("filters_json must be a non-empty JSON array of filters.")
    sections = [_section(n, f) for n, f in enumerate(filters, 1)]
    summary = "\n".join(f"  {n}. {words}" for n, (_, words) in enumerate(sections, 1))
    return f"""EQ "{name}"{f': {description}' if description else ''}

Filters:
{summary}

The text for HQPlayer (give it to the user whole and unchanged, in a code block, so it can be copied):
{','.join(section for section, _ in sections)}

How to load it:
1. In HQPlayer open Matrix → Pipeline setup.
2. Paste the text into the Process field of pipeline 1 (the left channel), and into that of pipeline 2 (the right).
3. Type a profile name in the box at the top, for example "{name}", and press Save.
4. Press OK to apply.

Leave HQPlayer's simple Convolution (Matrix → Convolution setup) off while a matrix pipeline is in use.
Once it is saved, hqplayer_set_matrix_profile switches to it by that name."""
