"""The node's image, as a release names it (desktop/release_images.json).

A Linux Docker node runs its code from the checkout; the image is only what
that code runs ON — the interpreter, the packages, the tools. A release
names that image by digest, one multi-arch index per variant, in a file of
the signed tree, so a box pulls what its release names instead of building
it. The digest is the whole trust: a registry is asked for bytes and never
believed about them, and an image that does not carry the named digest is
never run.

The file also says what the image was built FROM (`inputs`, paths under
`context`), and `runtime` is a key over exactly those at the release's
commit. A release whose tree no longer matches its key names no image — the
box builds, as it did before this file — so a forgotten rebuild cannot put a
stale runtime under new code. The list is data in the file, not code here:
the body that reads a release is the INSTALLED one, older than the release
it reads.

A FORMAT this reader does not know is a release that names no image: a
machine that can build builds, one that cannot takes nothing. So a new
format is shipped in the reader one release before any file is written in
it — the reader an update runs is the installed one.

Standard library only, and no import of the project: the host agent and the
console setup load this file by its path, isolated, under whatever python3
the host has (3.9 at the least); scripts/release.py imports it.
"""

import hashlib
import json
import platform
import re
import time
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

PATH = "desktop/release_images.json"
FORMAT = 1
MAX_BYTES = 64 * 1024
KEY_DOMAIN = b"sautium-runtime-v1\n"
# The Dockerfile's arguments a variant is named by, in the name's order
ARGS = ("MODELS", "ASSISTANT_CLI", "STREAMING")
# The arguments every image a release publishes is built with, whatever its
# variant: Claude Code is never redistributed — a node of a published image
# fetches it at the release's pin on first use
PUBLISHED = (("CLAUDE_CODE", "0"),)
# The variants the console setup makes (scripts/setup.py image_choice: the
# models and the streaming runtime together, the assistant on its own) —
# the ones a release names an image for
VARIANTS = ("m0-a0-s0", "m0-a1-s0", "m1-a0-s1", "m1-a1-s1")
LABEL_RUNTIME = "org.sautium.runtime"
LABEL_VARIANT = "org.sautium.variant"
# What the image says of Claude Code (Dockerfile.mac): baked, on-demand, none
LABEL_CLAUDE_CODE = "org.sautium.claude-code"
# A pull holds the compressed layers and their unpacked form at once
# (measured: unpacked is 2.8-3.2 times compressed), and Docker's disk keeps
# room to spare
ROOM_FACTOR = 4.2
ROOM_SPARE = 1 << 30
PULL_FLOOR_S = 600
PULL_BYTES_PER_S = 125_000          # 1 Mbit/s: slower than this is a pull that failed
# No pull is waited for longer, every registry together (the host agent's
# unit is bounded): an image over ~2.6 GB needs a faster line than that
PULL_CEILING_S = 6 * 3600
REGISTRIES_MAX = 3

_PATH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*(?:/[A-Za-z0-9_][A-Za-z0-9._-]*)*")
_REGISTRY = re.compile(r"[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?(?:/[a-z0-9][a-z0-9._-]*)+")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_KEY = re.compile(r"[0-9a-f]{64}")
_VARIANT = re.compile(r"m[01]-a[01]-s[01]")
_ARCHITECTURES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


class Unreadable(ValueError):
    """The file is not one this reader takes: the reason, as a log may say it."""


class Plan(NamedTuple):
    """How a release's image reaches a machine: `pull` (the references to
    try, in order), or `build` with the reason nothing is pulled."""
    kind: str
    why: str
    references: Tuple[str, ...] = ()
    size: int = 0
    runtime: str = ""
    variant: str = ""


def variant(models: str, assistant_cli: str, streaming: str) -> str:
    """A variant's name from the three arguments' values ('' is the
    Dockerfile's own default, 1)."""
    return "m{}-a{}-s{}".format(*(value or "1" for value in (models, assistant_cli, streaming)))


def architecture(machine: Optional[str] = None) -> Optional[str]:
    """This machine's architecture as an image index names it; None for one
    no image is built for."""
    return _ARCHITECTURES.get((machine or platform.machine()).lower())


def parse(raw: bytes) -> dict:
    """The file's content, checked whole: every value is used in a command
    or compared with one, so none is taken as written."""
    if len(raw) > MAX_BYTES:
        raise Unreadable("the release's image list is larger than one")
    try:
        found = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Unreadable("the release's image list does not parse") from None
    if not isinstance(found, dict):
        raise Unreadable("the release's image list is not one")
    if found.get("format") != FORMAT or isinstance(found.get("format"), bool):
        raise Unreadable("the release's image list is of a format this version does not read")

    def path(value, what: str) -> str:
        if not isinstance(value, str) or not _PATH.fullmatch(value) or ".." in value.split("/"):
            raise Unreadable(f"the release's image list names {what} that is not a path of the tree")
        return value

    context = path(found.get("context"), "a context")
    inputs = found.get("inputs")
    if not isinstance(inputs, list) or not 1 <= len(inputs) <= 64 or len(set(map(str, inputs))) != len(inputs):
        raise Unreadable("the release's image list names no inputs")
    inputs = [path(value, "an input") for value in inputs]
    dockerfile = path(found.get("dockerfile"), "a Dockerfile")
    if dockerfile not in inputs:
        raise Unreadable("the release's image list builds from a Dockerfile that is not among its inputs")
    runtime = found.get("runtime")
    if not isinstance(runtime, str) or not _KEY.fullmatch(runtime):
        raise Unreadable("the release's image list states no runtime key")
    registries = found.get("registries")
    if (not isinstance(registries, list) or not 1 <= len(registries) <= REGISTRIES_MAX
            or not all(isinstance(name, str) and _REGISTRY.fullmatch(name) for name in registries)):
        raise Unreadable("the release's image list names no registry")
    images = found.get("images")
    if not isinstance(images, dict) or len(images) > 64:
        raise Unreadable("the release's image list holds no images")
    held: Dict[str, dict] = {}
    for name, entry in images.items():
        sizes = entry.get("bytes") if isinstance(entry, dict) else None
        if (not _VARIANT.fullmatch(name) or not isinstance(entry.get("digest"), str)
                or not _DIGEST.fullmatch(entry["digest"]) or not isinstance(sizes, dict)
                or not all(arch in _ARCHITECTURES.values() and isinstance(size, int)
                           and not isinstance(size, bool) and 0 < size < 1 << 40
                           for arch, size in sizes.items())):
            raise Unreadable(f"the release's image list has an entry that is not an image ({str(name)[:40]})")
        held[name] = {"digest": entry["digest"], "bytes": dict(sizes)}
        # The digest of the image's package list and the sources of its GPL
        # and LGPL packages, published beside it (scripts/release.py): the
        # release's to check, never a box's to pull — so a value that is no
        # digest is left out, not a list a box cannot read
        if isinstance(entry.get("sources"), str) and _DIGEST.fullmatch(entry["sources"]):
            held[name]["sources"] = entry["sources"]
    return {"format": FORMAT, "context": context, "dockerfile": dockerfile, "inputs": inputs,
            "runtime": runtime, "registries": list(registries), "images": held}


def runtime_key(context: str, inputs: List[str], object_id: Callable[[str], Optional[str]]) -> str:
    """The key over the image's inputs: git's object id of each (a blob's
    for a file, a tree's for a folder) at the release's commit —
    `object_id(<path in the tree>)` giving it, or None for a path the tree
    lacks. The inputs are named as the build's context names them."""
    digest = hashlib.sha256(KEY_DOMAIN)
    for path in sorted(inputs):
        found = object_id(f"{context}/{path}")
        if not found or not re.fullmatch(r"[0-9a-f]{40,64}", found):
            raise Unreadable(f"the release's tree has no {context}/{path}, which its image list names")
        digest.update(path.encode() + b"\0" + found.encode() + b"\n")
    return digest.hexdigest()


def plan(raw: Optional[bytes], object_id: Callable[[str], Optional[str]], name: str,
         arch: Optional[str]) -> Plan:
    """What a machine of `arch` does for the variant `name` of a release
    whose image list is `raw` (None: the release has none) — `object_id`
    over that release's tree (runtime_key). No network and no Docker: only
    what the signed tree says."""
    if raw is None:
        return Plan("build", "the release names no images")
    try:
        found = parse(raw)
        entry = found["images"].get(name)
        if entry is None:
            return Plan("build", f"the release names no image for this install ({name})")
        if arch is None or arch not in entry["bytes"]:
            return Plan("build", "the release names no image for this machine's architecture")
        if runtime_key(found["context"], found["inputs"], object_id) != found["runtime"]:
            return Plan("build", "the release's images were built for other inputs than its tree's")
    except Unreadable as e:
        return Plan("build", str(e))
    return Plan("pull", "", tuple(f"{registry}@{entry['digest']}" for registry in found["registries"]),
                entry["bytes"][arch], found["runtime"], name)


def room_needed(planned: Plan) -> int:
    """The bytes a pull of `planned` needs free on Docker's disk."""
    return int(planned.size * ROOM_FACTOR) + ROOM_SPARE


def pull_timeout(planned: Plan) -> int:
    return min(PULL_FLOOR_S + planned.size // PULL_BYTES_PER_S, PULL_CEILING_S)


def carried(inspected: str, reference: str, planned: Plan) -> Optional[str]:
    """Why the image `docker image inspect <reference>` described is not the
    one `planned` names; None when it is. The digest among its RepoDigests
    is the check — the daemon verified the content against it at the pull,
    and no build or tag of this machine can write one. The labels catch a
    list that names a digest under the wrong variant."""
    try:
        image = json.loads(inspected)[0]
        digests, labels = image.get("RepoDigests") or [], (image.get("Config") or {}).get("Labels") or {}
    except (ValueError, LookupError, TypeError, AttributeError):
        return "Docker's description of the image does not parse"
    if reference not in digests:
        return "the image does not carry the digest the release names"
    if labels.get(LABEL_RUNTIME) != planned.runtime or labels.get(LABEL_VARIANT) != planned.variant:
        return "the image the release names was built for another runtime or variant than it says"
    return None


# `docker(args, timeout)` -> (exit code, stdout, stderr): the caller's own runner
Docker = Callable[[List[str], int], Tuple[int, str, str]]


def held(planned: Plan, docker: Docker) -> Optional[str]:
    """The reference of `planned` this machine already holds, verified; None
    when it holds none."""
    for reference in planned.references:
        code, out, _ = docker(["image", "inspect", reference], 60)
        if code == 0 and carried(out, reference, planned) is None:
            return reference
    return None


def endpoint(docker: Docker) -> Optional[str]:
    """The daemon the person's Docker speaks to (its current context's),
    for a call made under another configuration folder."""
    code, out, _ = docker(["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], 30)
    out = out.strip()
    return out if code == 0 and re.fullmatch(r"(unix|tcp|ssh|npipe)://[^\s]{1,512}", out) else None


def pull(planned: Plan, docker: Docker, anonymous: str, say: Callable[[str], None]) -> Tuple[Optional[str], str]:
    """`planned`'s image pulled from the first registry that serves it:
    (its reference, "") — or (None, why each did not). By digest
    only, never a tag. Under the configuration folder `anonymous` (the
    caller's, empty): a sign-in to the registry in the person's own Docker
    configuration is neither used nor sent — a stale one would turn a
    public image into "denied". Where the person's daemon cannot be named
    for a call under another configuration (its context does not answer),
    the pull runs under their own: every later step speaks to that daemon,
    and an image pulled into another would never be found. An image that
    arrives without the named digest, or with labels the list contradicts,
    is removed again."""
    at = endpoint(docker)
    base = ["--config", anonymous, "--host", at] if at else []
    whys: List[str] = []
    # One span of time for every registry together; a registry tried after
    # it is spent still gets the shortest pull's
    left = pull_timeout(planned)
    for reference in planned.references:
        registry = reference.split("@")[0]
        say(f"downloading the image from {registry} (up to {planned.size / 1e9:.1f} GB)")
        started = time.monotonic()
        code, _, err = docker(base + ["pull", "--quiet", reference], max(left, PULL_FLOOR_S))
        left -= int(time.monotonic() - started)
        if code != 0:
            last = [line.strip() for line in err.splitlines() if line.strip()]
            whys.append(f"{registry}: {(last[-1] if last else f'docker pull ended with {code}')[:300]}")
            if not at and re.search(r"denied|unauthorized", whys[-1], re.I):
                whys[-1] += f" (if this machine is signed in to it: docker logout {registry.split('/')[0]})"
            say(f"not downloaded — {whys[-1]}")
            continue
        code, out, _ = docker(["image", "inspect", reference], 60)
        problem = carried(out, reference, planned) if code == 0 else "the image is not there after its pull"
        if problem is None:
            return reference, ""
        whys.append(f"{registry}: {problem}")
        say(f"not taken — {whys[-1]}")
        docker(["image", "rm", reference], 120)
    return None, "; ".join(whys) or "the release names no registry"
