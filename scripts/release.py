#!/usr/bin/env python3
"""
The release steps a maintainer runs in their own terminal (docs/RELEASING.md).

    python scripts/release.py selftest [--repo <checkout>]
    python scripts/release.py images check [--commit <rev>] [--online] [--repo <checkout>]
    python scripts/release.py images build [--builder <name>] [--repo <checkout>]
    python scripts/release.py tag <version> [--commit <rev>] [--list-change | --new-root] [--no-images]
                                            [--repo <checkout>]
    python scripts/release.py verify <version> [--commit <rev>] [--repo <checkout>]
    python scripts/release.py sign-file <file> [--repo <checkout>]

The checkout is the one this script is in unless --repo names another.

`selftest` checks the one-time setup without touching any tag: it signs a
scratch file the way `git tag -s` would (gpg.ssh.program, user.signingkey,
under the throwaway namespace `sautium-test`) and verifies it with the
launcher's verifier against the keys of the checkout's desktop/release_signers
— a security key must answer with a touch AND its PIN.

`images` is the node image a Linux box pulls instead of building
(desktop/release_images.py): the release names it by digest, one multi-arch
index per variant, in desktop/release_images.json of the signed tree.
`images check` says whether the images the file names are still this tree's
— its runtime key against the key of the tree's own inputs — and, with
--online, whether each named digest answers an anonymous request and is what
the file says. `images build` builds the variants on the maintainer's buildx
builder from a context of the inputs alone — without Claude Code, which is
never redistributed — pushes them, reads each index back from the registry
and writes the file. Beside each image it publishes the image's sources: the
list of every package in it with its version, and the sources of its GPL and
LGPL packages at those versions (scripts/image_sources.py), in the same
repository as `<variant>-<key12>-sources`, its digest in the file beside the
image's; the image's own notice names that reference (the build argument
SOURCES_REF). It never signs in and never reads a token: `docker buildx` pushes
with the credentials of the maintainer's own Docker, which this script does
not open.

`tag` makes the signed release tag `v<version>` and never pushes it:
  1. fetches origin's main and tags;
  2. the commit is this checkout's HEAD unless --commit names another, and
     must be on origin/main — pushed. Never origin's tip by default: that is
     exactly what a push nobody intended controls;
  3. prints what the release carries since the last one — the commits, and
     the key list if it changed, which then needs --list-change: the list a
     release carries decides who signs the next one;
  4. the version must be new and above the last signed release, and the
     commit's desktop/build_common.py VERSION must say it;
  5. the commit's desktop/release_signers must parse whole, with a key
     allowed for `git` — it is the list the NEXT release is verified against;
  6. the commit must descend from the last signed release — launchers refuse
     anything else as a rewritten history — and the chain must not fork;
  6a. the images the commit's desktop/release_images.json names must be its
     own (the file's runtime key is the tree's) and each named digest must
     answer an anonymous request with both architectures and the sizes and
     labels the file says, say that it carries no Claude Code, and have its
     sources beside it — or --no-images says in so many words that boxes
     build this release, and that a board which cannot build does not take
     it;
  7. the key user.signingkey names must be on the list of the last signed
     release AND on the commit's own list: a release whose own list drops its
     signer leaves every installer built from it unable to verify anything
     (checked before the signature, so no touch is spent on a refusal);
  8. `git tag -s` with this checkout's own git configuration (gpg.format=ssh,
     user.signingkey, gpg.ssh.program — whichever ssh-keygen drives the key;
     the key's touch, PIN or passphrase are asked by that program, here);
  9. verifies the result with the launcher's own verifier against the list of
     the last signed release and against its own (and with `git verify-tag`
     when gpg.ssh.allowedSignersFile is set), deleting the tag if any refuses;
 10. prints the push command.

`tag --new-root` is the recovery when every key of the list is lost: the
release is signed by a key of its own new list, need not descend from the
last release, and becomes this checkout's floor after a confirmation typed
here. Installed launchers stop at the old chain — none trusts the new key —
and a reinstall from an installer built at the new root moves on. It prints
the public notice for the release notes.

`sign-file` signs a file (the installers' SHA256SUMS.txt — release-publish.sh
runs it) under the `sautium-file` namespace with the same key setup, and
verifies the signature with the launcher's verifier against the checkout's
list.

`verify` says whether `v<version>` on origin is in the release chain and,
with --commit, that it names that commit (scripts/release-publish.sh runs it
before it creates the GitHub release).

The chain is the one launchers walk, by the same code (updater.walk_chain):
each release is signed by a key on the list of the release before it and
descends from it; two signed continuations of one release are a fork, and
nothing above it is in the chain. Its root is the floor — the first signed
release, or the last new root. `tag` records the floor it makes in this checkout's git
configuration (`sautium.releaseFloor`, the tag object's id), and from then on
the chain starts there and nowhere else: what origin's history says can be
reshaped by a push (a merge whose first parent is a history of the pusher's
own), what this checkout recorded cannot. A checkout without the record (an
auditor's clone) derives the root from the first key list on origin/main's
first-parent line and says so. A tag off the chain — unsigned, signed by
another key, off its history — is no release of this script's.
"""

import argparse
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
REPO = ROOT

from desktop import release_images, release_verify, updater  # noqa: E402

FLOOR_CONFIG = "sautium.releaseFloor"
# Where the files a tree pins on this repository's own releases are served
# (desktop/downloads.ARTIFACTS: a Mac's tools, scripts/macos-tools-publish.sh)
OWN_DOWNLOADS = "https://github.com/the7oker/sautium/releases/download/"
# The namespace the installers' SHA256SUMS.txt is signed under: a key the
# list allows for it signs files; only a key allowed for `git` signs releases.
FILE_NAMESPACE = "sautium-file"


class Refused(SystemExit):
    def __init__(self, message: str):
        super().__init__(f"release: {message}")


def git(*args, check: bool = True) -> str:
    result = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    if check and result.returncode != 0:
        raise Refused(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def git_bytes(*args) -> bytes:
    result = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True)
    if result.returncode != 0:
        raise Refused(f"git {' '.join(args)} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def is_ancestor(commit: str, of: str) -> bool:
    return subprocess.run(["git", "-C", str(REPO), "merge-base", "--is-ancestor", commit, of]).returncode == 0


def list_text(commit: str) -> Optional[bytes]:
    result = subprocess.run(["git", "-C", str(REPO), "show", f"{commit}:{updater.SIGNERS_PATH}"],
                            capture_output=True)
    return result.stdout if result.returncode == 0 else None


def signers_at(commit: str) -> Tuple[List[release_verify.Signer], int]:
    """The list in `commit`'s tree, and how many key lines it has: a line
    that did not parse is in the count and not in the list."""
    raw = list_text(commit)
    if raw is None:
        return [], 0
    text = raw.decode("utf-8", "replace")
    lines = [line for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
    return release_verify.parse_allowed_signers(text, f"{commit[:12]}:{updater.SIGNERS_PATH}"), len(lines)


def root_list() -> Tuple[Optional[str], List[release_verify.Signer]]:
    """(the commit, its keys): the first key list main's first-parent line
    carried."""
    for commit in git("log", "--reverse", "--first-parent", "--format=%H", "origin/main", "--",
                      updater.SIGNERS_PATH).split():
        listed, _ = signers_at(commit)
        if listed:
            return commit, listed
    return None, []


def trusted_chain() -> updater.Chain:
    """The release chain from the floor, walked as launchers walk it. Its
    releases, oldest first, are `in_chain(chain)`."""
    floor = git("config", "--get", FLOOR_CONFIG, check=False)
    listing = git("for-each-ref", "--format=%(refname) %(objecttype) %(objectname)", updater.RELEASE_REFS)
    tags = []
    for line in listing.splitlines():
        ref, kind, oid = line.split()
        name = ref[len(updater.RELEASE_REFS):]
        version = release_verify.parse_version(name)
        if version and version > updater.FLOOR and kind == "tag":
            tags.append((version, name, ref, oid))
    tags.sort()
    if floor:
        # The floor this checkout made and verified: taken as recorded.
        recorded = next((tag for tag in tags if tag[3] == floor), None)
        if recorded is None:
            raise Refused(f"the floor this checkout recorded ({FLOOR_CONFIG} = {floor[:12]}) is not on origin — "
                          f"push it, or if it was never pushed and is to be made again, "
                          f"`git config --unset {FLOOR_CONFIG}` first")
        version, name, ref, _ = recorded
        commit = git("rev-parse", f"{ref}^{{commit}}")
        start = updater.Link(updater.Release(name, version, commit), commit,
                             tuple(updater.signers_at(commit, str(REPO))))
        tags = [tag for tag in tags if tag[0] > version]
    else:
        print("  (no floor recorded in this checkout: the chain's root is derived from origin/main)")
        start = updater.Link(None, None, tuple(root_list()[1]))
    objects = updater._objects([ref for _, _, ref, _ in tags], [], str(REPO)) if tags else {}
    candidates = []
    for version, name, ref, oid in tags:
        _, kind, raw = objects[ref]
        why = updater.admitted(kind, raw)
        if why:
            print(f"  {name}: not in the release chain ({why})")
        else:
            candidates.append((version, name, oid, raw))
    chain = updater.walk_chain(start, candidates, str(REPO))
    for _, name, why in chain.refused:
        print(f"  {name}: not in the release chain ({why})")
    for release in chain.rewrites:
        print(f"  {release.name}: does not descend from {chain.links[0].label} — not in the release chain")
    for _, name, _, _, why in chain.forks:
        print(f"  {name}: a fork — {why}; not in the release chain")
    return chain


def in_chain(chain: updater.Chain) -> List[Tuple[updater.Release, List[release_verify.Signer]]]:
    """The releases a launcher at the floor takes, oldest first, each with
    the list its tree carries (which signs the next one)."""
    links = ([chain.links[0]] if chain.links[0].release else []) + chain.reach()
    return [(link.release, list(link.signers)) for link in links]


def fingerprint(blob: bytes) -> str:
    import base64
    import hashlib
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def signing_key() -> Tuple[str, bytes]:
    """(type, public blob) of the key `git tag -s` signs with: user.signingkey
    as a `key::` literal, a public key file, or a private key file (its .pub
    beside it, else `ssh-keygen -y` through gpg.ssh.program)."""
    import base64
    import binascii
    value = git("config", "--get", "user.signingkey", check=False)
    if not value:
        raise Refused("user.signingkey is not set in this checkout — see docs/RELEASING.md, one-time setup")
    if value.startswith("key::"):
        text = value[len("key::"):]
    else:
        path = Path(value).expanduser()
        public = path if path.suffix == ".pub" else Path(f"{path}.pub")
        if public.exists():
            text = public.read_text(encoding="utf-8", errors="replace")
        else:
            program = git("config", "--get", "gpg.ssh.program", check=False) or "ssh-keygen"
            derived = subprocess.run([program, "-y", "-f", str(path)], capture_output=True, text=True)
            if derived.returncode != 0:
                raise Refused(f"cannot read the public key of {path}: {derived.stderr.strip()}")
            text = derived.stdout
    fields = text.split()
    try:
        return fields[0], base64.b64decode(fields[1], validate=True)
    except (IndexError, binascii.Error):
        raise Refused(f"user.signingkey ({value}) names no public key this script can read") from None


def fetch() -> None:
    """origin/main and every tag of the release form, forced, into the
    namespace launchers use (refs/tags left alone); names of another form
    never reach the fetch, where one this filesystem cannot store would fail
    it whole."""
    names = [name for _, name, _ in updater._remote_releases(str(REPO))]
    refspecs = "".join(f"+refs/tags/{n}:{updater.RELEASE_REFS}{n}\n" for n in names)
    result = subprocess.run(["git", "-C", str(REPO), "fetch", "--quiet", "--no-tags", "--stdin", "origin",
                             "+refs/heads/main:refs/remotes/origin/main"],
                            input=refspecs, capture_output=True, text=True)
    if result.returncode != 0:
        raise Refused(f"git fetch failed: {result.stderr.strip()}")
    for ref in git("for-each-ref", "--format=%(refname)", updater.RELEASE_REFS).split():
        if ref[len(updater.RELEASE_REFS):] not in names:
            git("update-ref", "-d", ref)


def release_name(version: str) -> Tuple[str, Tuple[int, int, int]]:
    name = version if version.startswith("v") else f"v{version}"
    parsed = release_verify.parse_version(name)
    if parsed is None:
        raise Refused(f"{version!r} is not <major>.<minor>.<patch>")
    return name, parsed


def describe(signers: List[release_verify.Signer]) -> List[str]:
    return [f"    {','.join(s.principals)}  {s.key_type}  {fingerprint(s.key_blob)}"
            f"  namespaces={','.join(s.namespaces) if s.namespaces else '(any)'}" for s in signers]


def listed(blob: bytes, signers: List[release_verify.Signer], namespace: str) -> bool:
    return any(s.key_blob == blob and s.allows(namespace) for s in signers)


def new_root_words(name: str, last: updater.Release, signers: List[release_verify.Signer]) -> str:
    """What --new-root asks the maintainer to confirm."""
    return "\n".join([
        f"{name} is a NEW ROOT: it starts a new release chain, signed for its own key list, not for the",
        f"list of {last.name}, the old chain's last release. What that does:",
        f"  - every installed Sautium stays on the release it has: no key it trusts signed {name}, so",
        f"    it is offered nothing more, ever, and its update check names {name} as untrusted;",
        f"  - a person moves on only by installing Sautium again, from an installer built at {name} or",
        "    later — whose payload carries the new list; their library and settings stay;",
        f"  - this checkout's floor moves to {name}: from now on this script verifies the new chain",
        "    alone, and every release after it is signed by one of these keys:",
        *describe(signers),
    ])


def new_root_notice(name: str, last: updater.Release, oid: str, signers: List[release_verify.Signer]) -> str:
    """The public notice for the new root's release notes."""
    keys = "\n".join(f"- `{','.join(s.principals)}`: {s.key_type} `{fingerprint(s.key_blob)}`" for s in signers)
    return f"""**Sautium {name[1:]} starts a new chain of signed releases.** The keys that signed every release up to
{last.name} can no longer sign. An installed Sautium checks every update against the keys it already trusts, so it
will not update past {last.name} on its own: that is the protection working, not a fault.

To move on, install Sautium again from this release's installer (or https://sautium.net/download), over the one you
have. Your library, settings and listening history stay.

The new release keys (also in `desktop/release_signers` at {name}):
{keys}

The new chain's first release, {name}, is the tag object `{oid}`. To check releases from it on yourself:
`git config sautium.releaseFloor {oid}` in a clone, then `python scripts/release.py verify <version>`."""


# -- the node's images -----------------------------------------------------------

PLATFORMS = ("amd64", "arm64")
# The repository GitHub lists the package under: a constant, never a clone's
# own remote (which may carry a credential, and would make the image's digest
# depend on how a checkout spells its origin)
SOURCE_LABEL = "org.opencontainers.image.source"
SOURCE = "https://github.com/the7oker/sautium"
MANIFEST_TYPES = ("application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, "
                  "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json")
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
REGISTRY_BODY_MAX = 4 * 1024 * 1024
# What a published image may say of Claude Code: never "baked" — Anthropic's
# terms do not let it be redistributed — and never nothing
PUBLISHED_CLAUDE_CODE = ("on-demand", "none")
# The image whose package list and sources an artifact holds
LABEL_SOURCES_OF = "org.sautium.sources-of"
# The Dockerfile's argument a published image's notice names its sources by
# (/usr/local/share/doc/sautium/NOTICE): the artifact's reference, known
# before the image is built — its digest is not, it is over the image's own
SOURCES_ARG = "SOURCES_REF"
SOURCES_SCRIPT = ROOT / "scripts" / "image_sources.py"
# What each library a wheel carries is, under what licence, and where a
# copyleft one's source is (image_sources.bundled_libraries)
BUNDLED_TABLE = ROOT / "scripts" / "bundled_libraries.json"
# Run in the published image itself, once per architecture: what it holds
INVENTORY_DOCKERFILE = """FROM {image} AS image
COPY image_sources.py bundled_libraries.json /tmp/
RUN python3 -I /tmp/image_sources.py inventory /tmp/bundled_libraries.json /out

FROM scratch
COPY --from=image /out/ /
"""
# The sources artifact: fetched in the image's own Ubuntu base, laid into an
# image of nothing else. Each piece is a stage and a linked layer of its own,
# so the variants' Ubuntu sources — one list, one cached fetch — are one
# blob of the registry. Its last two layers are the small ones `tag` reads:
# the list of what /bundled/ holds, and the package list. The files fetched
# by a known digest are kept by it in one cache mount of the builder's node,
# which a failed build leaves as it is: a rerun fetches only what is missing
SOURCES_DOCKERFILE = """FROM {base} AS fetch
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends python3 ca-certificates \\
    && rm -rf /var/lib/apt/lists/*
COPY image_sources.py /usr/local/lib/image_sources.py

FROM fetch AS ubuntu
COPY apt/ /tmp/apt/
COPY ubuntu.json /tmp/ubuntu.json
RUN --mount=type=cache,id=sautium-sources-sha256,target=/cache \\
    python3 -I /usr/local/lib/image_sources.py ubuntu /tmp/ubuntu.json /tmp/apt /sources /cache

FROM fetch AS pypi
COPY pypi.json /tmp/pypi.json
RUN --mount=type=cache,id=sautium-sources-sha256,target=/cache \\
    python3 -I /usr/local/lib/image_sources.py pypi /tmp/pypi.json /sources /cache

FROM fetch AS bundled
COPY bundled.json /tmp/bundled.json
RUN --mount=type=cache,id=sautium-sources-sha256,target=/cache \\
    python3 -I /usr/local/lib/image_sources.py bundled /tmp/bundled.json /sources /listing /cache

FROM scratch
COPY --link --from=ubuntu /sources/ /ubuntu/
COPY --link --from=pypi /sources/ /pypi/
COPY --link --from=bundled /sources/ /bundled/
COPY --link --from=bundled /listing/fetched.json /bundled/fetched.json
COPY --link packages.json /packages.json
"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Registry:
    """A registry read as a stranger reads it: anonymous, by digest, every
    body bounded and hashed before it is parsed. HTTPS, but for a registry
    on this machine or one the lab names with --plain-http. No redirect is
    followed blindly: a blob's one redirect is fetched without the token,
    and what comes back is checked against the digest asked for like
    everything else — whoever served it."""

    def __init__(self, name: str, plain_http: bool = False):
        self.host, self.repository = name.split("/", 1)
        local = self.host.split(":")[0] in ("localhost", "127.0.0.1")
        self.scheme = "http" if local or plain_http else "https"
        self.token: Optional[str] = None
        self.opener = urllib.request.build_opener(_NoRedirect)

    def _open(self, url: str, accept: Optional[str], authorized: bool):
        headers = {"Accept": accept} if accept else {}
        if authorized and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return self.opener.open(urllib.request.Request(url, headers=headers), timeout=60)

    def _read(self, response) -> bytes:
        body = response.read(REGISTRY_BODY_MAX + 1)
        if len(body) > REGISTRY_BODY_MAX:
            raise Refused(f"{self.host} answered with more than a manifest")
        return body

    def _sign_in_as_nobody(self, challenge: str) -> None:
        """The anonymous token a public repository's challenge asks for —
        from the registry's own host, never one the challenge points at."""
        fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        realm = urllib.parse.urlsplit(fields.get("realm", ""))
        if not challenge.lower().startswith("bearer ") or (realm.scheme, realm.netloc) != (self.scheme, self.host):
            raise Refused(f"{self.host} asks for a sign-in this script does not make ({challenge[:120]!r})")
        query = urllib.parse.urlencode({k: fields[k] for k in ("service", "scope") if k in fields})
        try:
            with self._open(f"{fields['realm']}?{query}", None, False) as response:
                answer = json.loads(self._read(response))
        except (urllib.error.URLError, ValueError, OSError) as e:
            raise Refused(f"{self.host} gave no anonymous token: {e}") from None
        self.token = answer.get("token") or answer.get("access_token")
        if not isinstance(self.token, str) or not self.token:
            raise Refused(f"{self.host} gave no anonymous token")

    def get(self, kind: str, digest: str) -> bytes:
        """The manifest or blob `digest` names, verified against it."""
        url = f"{self.scheme}://{self.host}/v2/{self.repository}/{kind}/{digest}"
        accept = MANIFEST_TYPES if kind == "manifests" else None
        for attempt in (1, 2):
            try:
                with self._open(url, accept, True) as response:
                    body = self._read(response)
                break
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 1 and self.token is None:
                    self._sign_in_as_nobody(e.headers.get("WWW-Authenticate", ""))
                    continue
                target = urllib.parse.urlsplit(e.headers.get("Location", "")) if e.code in (301, 302, 303, 307, 308) else None
                if target and kind == "blobs" and target.scheme in ("https", self.scheme) and target.netloc:
                    try:
                        with self._open(target.geturl(), None, False) as response:
                            body = self._read(response)
                    except (urllib.error.URLError, OSError) as moved:
                        raise Refused(f"{self.host}: {digest[:19]} did not come from where it was sent: {moved}") from None
                    break
                raise Refused(f"{self.host}/{self.repository} does not serve {digest[:19]}… to an anonymous request "
                              f"(HTTP {e.code}) — is the package public, and was this digest pushed?") from None
            except (urllib.error.URLError, OSError) as e:
                raise Refused(f"{self.host} does not answer: {e}") from None
        if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
            raise Refused(f"{self.host} served other bytes than {digest[:19]}… names")
        return body


def image_sizes(registry: Registry, digest: str, runtime: str, variant: str,
                platforms: Tuple[str, ...] = PLATFORMS) -> Dict[str, int]:
    """What `digest` is on the registry, checked as a box would want it: the
    index of exactly `platforms`, each platform's image labelled with this
    runtime key and this variant. The compressed size of each platform's
    layers — what the file states as `bytes`."""
    top = json.loads(registry.get("manifests", digest))
    if top.get("mediaType") in INDEX_TYPES or "manifests" in top:
        entries = {}
        for entry in top.get("manifests") or []:
            platform = entry.get("platform") or {}
            if platform.get("os") != "linux" or platform.get("architecture") in entries:
                raise Refused(f"{digest[:19]}… lists something that is not one Linux image per architecture "
                              f"({platform}) — build without attestations")
            entries[platform.get("architecture")] = entry.get("digest")
        if sorted(entries) != sorted(platforms):
            raise Refused(f"{digest[:19]}… holds {sorted(entries)}, not {sorted(platforms)}")
        manifests = {arch: json.loads(registry.get("manifests", found)) for arch, found in entries.items()}
    elif len(platforms) == 1:
        manifests = {platforms[0]: top}
    else:
        raise Refused(f"{digest[:19]}… is one image, not an index of {sorted(platforms)}")
    sizes = {}
    for arch, manifest in manifests.items():
        config = json.loads(registry.get("blobs", manifest["config"]["digest"]))
        labels = (config.get("config") or {}).get("Labels") or {}
        if config.get("architecture") != arch or config.get("os") != "linux":
            raise Refused(f"{digest[:19]}…'s {arch} image says it is {config.get('os')}/{config.get('architecture')}")
        if labels.get(release_images.LABEL_RUNTIME) != runtime or labels.get(release_images.LABEL_VARIANT) != variant:
            raise Refused(f"{digest[:19]}…'s {arch} image is labelled {labels.get(release_images.LABEL_VARIANT)!r} "
                          f"for the runtime {str(labels.get(release_images.LABEL_RUNTIME))[:12]}…, not {variant!r} "
                          f"for {runtime[:12]}…")
        if labels.get(release_images.LABEL_CLAUDE_CODE) not in PUBLISHED_CLAUDE_CODE:
            raise Refused(f"{digest[:19]}…'s {arch} image says {release_images.LABEL_CLAUDE_CODE}="
                          f"{labels.get(release_images.LABEL_CLAUDE_CODE)!r}: a published image never carries "
                          "Claude Code (images build passes CLAUDE_CODE=0)")
        sizes[arch] = sum(layer["size"] for layer in manifest["layers"])
    return sizes


def layer_file(registry: Registry, layer: dict, name: str) -> Optional[bytes]:
    """The file `name` in one of an artifact's small layers (its package
    list, the list of what /bundled/ holds); None where the layer is too
    large to be that, or holds no such file."""
    if layer["size"] > REGISTRY_BODY_MAX:
        return None
    body = registry.get("blobs", layer["digest"])
    try:
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:*") as tar:
            for member in tar:
                if member.isfile() and member.name.removeprefix("./") == name:
                    return tar.extractfile(member).read()
    except tarfile.TarError as e:
        raise Refused(f"{layer['digest'][:19]}… is not a layer this script reads: {e}") from None
    return None


def bundled_sources_held(registry: Registry, digest: str, layers: List[dict]) -> None:
    """The sources artifact's package list, and — where it names copyleft
    libraries the image's wheels or npm packages carry, or that are linked
    statically into one they carry, or copyleft parts the image's stages
    built — each one's source in its /bundled/ layer, as that layer's list
    says it was fetched and checked."""
    listed = layer_file(registry, layers[-1], "packages.json")
    if listed is None:
        raise Refused(f"the sources {digest[:19]}… hold no package list in their last layer")
    copyleft = set()
    for arch, held in sorted(json.loads(listed)["platforms"].items()):
        for dist in (*held["python"], *held["npm"]):
            for library in dist.get("bundled", []):
                if not isinstance(library, dict):
                    raise Refused(f"the sources {digest[:19]}… list {dist['name']}'s libraries by name alone: "
                                  "they were made before each library a wheel carries was identified — run "
                                  "images build again")
                for part in (library, *library.get("static", [])):
                    if part["copyleft"]:
                        copyleft.add((part["source"]["url"], part["source"]["sha256"],
                                      f"{arch} {dist['name']} {dist['version']}: "
                                      f"{part.get('name') or part['project']} {part['version']}"))
        for part in held.get("built", []):
            if part["copyleft"]:
                copyleft.add((part["source"]["url"], part["source"]["sha256"],
                              f"{arch} {part['in']}: {part['name']} {part['version']}"))
    if not copyleft:
        return
    fetched = layer_file(registry, layers[-2], "bundled/fetched.json") if len(layers) > 1 else None
    if fetched is None:
        raise Refused(f"the sources {digest[:19]}… name copyleft libraries the image carries, and hold no "
                      "/bundled/ layer with their sources — run images build again")
    held = {(f["url"], f["sha256"]) for f in json.loads(fetched)}
    missing = sorted(what for url, sha256, what in copyleft if (url, sha256) not in held)
    if missing:
        raise Refused(f"the sources {digest[:19]}…'s /bundled/ layer lacks the sources of: " + "; ".join(missing))


def sources_size(registry: Registry, digest: str, image: str, runtime: str, variant: str) -> int:
    """What `digest` is on the registry, checked as the sources of `image`:
    one image whose labels name that image, this runtime key and this
    variant, and that holds the sources of the copyleft libraries its
    package list names. The compressed size of its layers."""
    manifest = json.loads(registry.get("manifests", digest))
    if manifest.get("mediaType") in INDEX_TYPES or "manifests" in manifest:
        raise Refused(f"the sources {digest[:19]}… are an index, not one artifact — build without attestations")
    labels = (json.loads(registry.get("blobs", manifest["config"]["digest"])).get("config") or {}).get("Labels") or {}
    said = (labels.get(LABEL_SOURCES_OF), labels.get(release_images.LABEL_RUNTIME),
            labels.get(release_images.LABEL_VARIANT))
    if said != (image, runtime, variant):
        raise Refused(f"the sources {digest[:19]}… are labelled for {str(said[0])[:19]}… ({said[2]!r}, "
                      f"{str(said[1])[:12]}…), not for {image[:19]}… ({variant!r}, {runtime[:12]}…)")
    bundled_sources_held(registry, digest, manifest["layers"])
    return sum(layer["size"] for layer in manifest["layers"])


def images_at(commit: str) -> Optional[dict]:
    """The image list in `commit`'s tree, parsed; None when it has none."""
    result = subprocess.run(["git", "-C", str(REPO), "show", f"{commit}:{release_images.PATH}"], capture_output=True)
    if result.returncode != 0:
        return None
    try:
        return release_images.parse(result.stdout)
    except release_images.Unreadable as e:
        raise Refused(f"{release_images.PATH} at {commit[:12]}: {e}") from None


def tree_key(commit: str, listed: dict) -> str:
    """The runtime key of `commit`'s own tree, over the inputs `listed` names."""
    def object_id(path: str) -> Optional[str]:
        return git("rev-parse", "--verify", "--quiet", f"{commit}:{path}", check=False) or None
    try:
        return release_images.runtime_key(listed["context"], listed["inputs"], object_id)
    except release_images.Unreadable as e:
        raise Refused(str(e)) from None


def moved_inputs(commit: str, listed: dict) -> List[str]:
    """Each input with the commit that last moved it: what a maintainer
    reads to see why the key is another."""
    return [f"    {path}: " + git("log", "-1", "--format=%h %cs %s", commit, "--", f"{listed['context']}/{path}")[:110]
            for path in listed["inputs"]]


def online_check(listed: dict, plain_http: bool = False, platforms: Tuple[str, ...] = PLATFORMS) -> None:
    """Every named digest, on every registry the file names, as an
    anonymous request finds it — and the sizes the file states."""
    for registry_name in listed["registries"]:
        registry = Registry(registry_name, plain_http)
        for variant, entry in sorted(listed["images"].items()):
            sizes = image_sizes(registry, entry["digest"], listed["runtime"], variant, platforms)
            if sizes != entry["bytes"]:
                raise Refused(f"{variant} on {registry_name} is {sizes} bytes, and the file says {entry['bytes']}")
            if "sources" not in entry:
                raise Refused(f"{release_images.PATH} names no sources for {variant}: a published image goes with "
                              "its package list and the sources of its GPL and LGPL packages (images build)")
            sources = sources_size(registry, entry["sources"], entry["digest"], listed["runtime"], variant)
            print(f"    {variant}  {entry['digest'][:19]}…  " + ", ".join(
                f"{arch} {size / 1e6:.0f} MB" for arch, size in sorted(sizes.items()))
                + f"  sources {sources / 1e6:.0f} MB  ({registry_name})")


def images_check(rev: Optional[str], online: bool, plain_http: bool = False,
                 platforms: Tuple[str, ...] = PLATFORMS) -> bool:
    """Say whether the images the file names are `rev`'s own; True when
    they are (and, with `online`, served as the file says)."""
    commit = git("rev-parse", "--verify", f"{rev or 'HEAD'}^{{commit}}")
    listed = images_at(commit)
    if listed is None:
        print(f"{commit[:12]} has no {release_images.PATH}: boxes build this tree's image.")
        return False
    key = tree_key(commit, listed)
    print(f"The runtime key of {commit[:12]}: {key}")
    print(f"The key its image list states:   {listed['runtime']}")
    missing = [v for v in release_images.VARIANTS if v not in listed["images"]]
    unsourced = [v for v, entry in sorted(listed["images"].items()) if "sources" not in entry]
    if key != listed["runtime"] or missing or unsourced:
        if key != listed["runtime"]:
            print("The key moved — the images the file names were built for other inputs. Each input, and the "
                  "commit that last moved it:")
            print("\n".join(moved_inputs(commit, listed)))
        if missing:
            print(f"The file names no image for: {', '.join(missing)}.")
        if unsourced:
            print(f"The file names no sources for: {', '.join(unsourced)}.")
        print("\nBuild and publish this tree's images, then commit the file:\n\n"
              "    python scripts/release.py images build\n")
        return False
    print("The images are this tree's: a release of it keeps them, and a box that has them downloads nothing.")
    if online:
        online_check(listed, plain_http, platforms)
    return True


def _run_shown(command: List[str], what: str) -> None:
    print("    " + " ".join(command) + "\n", flush=True)
    if subprocess.run(command).returncode != 0:
        raise Refused(f"{what}: {release_images.PATH} is left as it was")


def image_base(commit: str, listed: dict) -> str:
    """The base the image is built on, by its digest: the first FROM of the
    commit's Dockerfile."""
    text = git("show", f"{commit}:{listed['context']}/{listed['dockerfile']}")
    found = re.search(r"^FROM (\S+@sha256:[0-9a-f]{64})", text, re.MULTILINE)
    if found is None:
        raise Refused(f"{listed['dockerfile']} at {commit[:12]} does not start from a base named by its digest")
    return found.group(1)


def sources_reference(registry_name: str, variant: str, key: str) -> str:
    """Where a published image's sources are pushed, and what its notice
    says: one tag of the image's own repository. The notice's stage puts it
    into its text with sed, so it is a reference's characters and no other."""
    reference = f"{registry_name}:{variant}-{key[:12]}-sources"
    if not re.fullmatch(r"[a-z0-9][a-z0-9._/:-]*", reference):
        raise SystemExit(f"{reference!r} is no reference an image's notice can name: the registry's name "
                         f"in desktop/release_images.json")
    return reference


def bundled_wanted(variant: str, held: Dict[str, dict]) -> List[dict]:
    """What the sources' /bundled/ layer must hold for the libraries the
    image's wheels and npm packages carry, and for those linked statically
    into one of them:
    each copyleft one's source, and each permissive one's licence text the
    wheel does not carry — every file once, by the digest the table pins —
    and the source of each copyleft part the image's own stages built, by
    the digest the stage checked (image_sources.built_parts). A
    library the table could not identify, a copyleft one whose version or
    source it does not know, or one others are linked into in a build it
    does not know, stops the build by name: never a guess, never a library
    passed over."""
    unknown, wanted = [], {}
    for arch, each in sorted(held.items()):
        for dist in (*each["python"], *each["npm"]):
            for library in dist.get("bundled", []):
                if "unknown" in library:
                    unknown.append(f"    {arch} {dist['name']} {dist['version']}: {library['file']} "
                                   f"({library['name']}) — {library['unknown']}")
                    continue
                for part in (library, *library.get("static", [])):
                    if part["copyleft"]:
                        item = {**part["source"],
                                "file": urllib.parse.unquote(part["source"]["url"].rsplit("/", 1)[1])}
                    elif "licence_text" in part:
                        text = part["licence_text"]
                        item = {"url": text["url"], "sha256": text["sha256"], "file": f"licences/{text['file']}"}
                    else:
                        continue
                    if wanted.setdefault(item["file"], item) != item:
                        raise Refused(f"{BUNDLED_TABLE.name} names two files {item['file']}: "
                                      f"{wanted[item['file']]['url']} and {item['url']}")
        for part in each.get("built", []):
            if part["copyleft"]:
                item = {**part["source"], "file": urllib.parse.unquote(part["source"]["url"].rsplit("/", 1)[1])}
                if wanted.setdefault(item["file"], item) != item:
                    raise Refused(f"{variant}: two sources take the file name {item['file']}: "
                                  f"{wanted[item['file']]['url']} and {item['url']}")
    if unknown:
        raise Refused(f"{variant} carries libraries {BUNDLED_TABLE.name} does not identify — a published image's "
                      "sources are complete or it is not published:\n" + "\n".join(unknown)
                      + f"\nAdd each to {BUNDLED_TABLE.name} (its licence; for a copyleft one, its version's source "
                      f"and digest) and run this again. {release_images.PATH} is left as it was")
    return sorted(wanted.values(), key=lambda w: w["file"])


def publish_sources(builder: str, registry_name: str, plain_http: bool, platforms: Tuple[str, ...],
                    digest: str, key: str, variant: str, base: str) -> Tuple[str, int]:
    """The published image's sources, published beside it: what the image
    holds, listed in the image itself on each architecture's node, then the
    sources of its GPL and LGPL packages fetched in its own base — one
    artifact, pushed to the image's repository. (Its digest, its size.)"""
    with tempfile.TemporaryDirectory() as scratch:
        scratch = Path(scratch)
        listing, found = scratch / "inventory", scratch / "found"
        listing.mkdir()
        shutil.copyfile(SOURCES_SCRIPT, listing / "image_sources.py")
        shutil.copyfile(BUNDLED_TABLE, listing / BUNDLED_TABLE.name)
        (listing / "Dockerfile").write_text(INVENTORY_DOCKERFILE.format(image=f"{registry_name}@{digest}"),
                                            encoding="utf-8")
        _run_shown(["docker", "buildx", "build", "--builder", builder,
                    "--platform", ",".join(f"linux/{arch}" for arch in platforms),
                    "--output", f"type=local,dest={found},platform-split=true", str(listing)],
                   f"{variant}'s packages were not listed")
        held = {arch: json.loads((found / f"linux_{arch}" / "packages.json").read_text(encoding="utf-8"))
                for arch in platforms}
        npm = sorted({f"{p['name']} {p['version']}" for each in held.values() for p in each["npm"] if p["gpl"]})
        if npm:
            raise Refused(f"{variant} carries npm packages under the GPL or the LGPL ({', '.join(npm)}), whose "
                          f"sources this step does not fetch: {release_images.PATH} is left as it was")
        ubuntu = sorted({(p["source"], p["source_version"]) for each in held.values()
                         for p in each["ubuntu"] if p["gpl"]})
        pypi = sorted({(p["name"], p["version"]) for each in held.values() for p in each["python"] if p["gpl"]})
        bundled = bundled_wanted(variant, held)
        context = scratch / "sources"
        context.mkdir()
        shutil.copyfile(SOURCES_SCRIPT, context / "image_sources.py")
        shutil.copytree(found / f"linux_{platforms[0]}" / "apt", context / "apt")
        (context / "ubuntu.json").write_text(json.dumps(
            [{"source": s, "source_version": v} for s, v in ubuntu], indent=1), encoding="utf-8")
        (context / "pypi.json").write_text(json.dumps(
            [{"name": n, "version": v} for n, v in pypi], indent=1), encoding="utf-8")
        (context / "bundled.json").write_text(json.dumps(bundled, indent=1), encoding="utf-8")
        (context / "packages.json").write_text(json.dumps(
            {"image": digest, "variant": variant, "runtime": key, "platforms": held},
            indent=1, sort_keys=True) + "\n", encoding="utf-8")
        (context / "Dockerfile").write_text(SOURCES_DOCKERFILE.format(base=base), encoding="utf-8")
        metadata = scratch / "metadata.json"
        carried = sum(len(p.get("bundled", [])) for each in held.values() for p in (*each["python"], *each["npm"]))
        print(f"    {variant}: {sum(len(each['ubuntu']) for each in held.values())} Ubuntu packages "
              f"({len(ubuntu)} source packages under the GPL or the LGPL), "
              f"{sum(len(each['python']) for each in held.values())} Python packages ({len(pypi)}), "
              f"{carried} libraries their wheels and npm packages carry and "
              f"{sum(len(each.get('built', [])) for each in held.values())} parts its stages built "
              f"({sum(1 for b in bundled if not b['file'].startswith('licences/'))} copyleft "
              f"sources, {sum(1 for b in bundled if b['file'].startswith('licences/'))} licence texts), "
              f"over {', '.join(platforms)}\n", flush=True)
        _run_shown(["docker", "buildx", "build", "--builder", builder, "--platform", f"linux/{platforms[0]}",
                    "--label", f"{LABEL_SOURCES_OF}={digest}",
                    "--label", f"{release_images.LABEL_RUNTIME}={key}",
                    "--label", f"{release_images.LABEL_VARIANT}={variant}",
                    "--label", f"{SOURCE_LABEL}={SOURCE}",
                    "--provenance=false", "--sbom=false",
                    "-t", sources_reference(registry_name, variant, key), "--push",
                    "--metadata-file", str(metadata), str(context)],
                   f"{variant}'s sources did not build and push")
        sources = json.loads(metadata.read_text(encoding="utf-8")).get("containerimage.digest", "")
    return sources, sources_size(Registry(registry_name, plain_http), sources, digest, key, variant)


def images_build(builder: str, registry_name: Optional[str], platforms: Tuple[str, ...], plain_http: bool,
                 variants: Tuple[str, ...] = release_images.VARIANTS) -> None:
    """Build the variants of HEAD's tree on the maintainer's builder from a
    context of the inputs alone, push them and their sources, read each
    back, write the file."""
    path = REPO / release_images.PATH
    try:
        listed = release_images.parse(path.read_bytes())
    except (OSError, release_images.Unreadable) as e:
        raise Refused(f"{release_images.PATH}: {e}") from None
    if not variants or set(variants) - set(release_images.VARIANTS):
        raise Refused(f"the variants are among {', '.join(release_images.VARIANTS)}")
    commit = git("rev-parse", "--verify", "HEAD^{commit}")
    inputs = [f"{listed['context']}/{name}" for name in listed["inputs"]]
    if git("status", "--porcelain", "--", *inputs):
        raise Refused("the image's inputs differ from HEAD's in this working tree: commit them first — the images "
                      "are built from the commit, and the key is the commit's")
    key = tree_key(commit, listed)
    base = image_base(commit, listed)
    registries = [registry_name] if registry_name else listed["registries"]
    print(f"The runtime key of {commit[:12]}: {key}")
    print(f"Building {len(variants)} variants for {', '.join(platforms)} on the builder {builder!r}, "
          f"pushing to {registries[0]}.\n")
    images: Dict[str, dict] = {}
    for variant in variants:
        values = dict(zip(release_images.ARGS, re.findall(r"[01]", variant)))
        with tempfile.TemporaryDirectory() as scratch:
            metadata = Path(scratch) / "metadata.json"
            archive = ["git", "-C", str(REPO), "archive", "--format=tar", f"{commit}:{listed['context']}",
                       *listed["inputs"]]
            build = ["docker", "buildx", "build", "--builder", builder,
                     "--platform", ",".join(f"linux/{arch}" for arch in platforms), "-f", listed["dockerfile"],
                     *[part for arg in release_images.ARGS for part in ("--build-arg", f"{arg}={values[arg]}")],
                     *[part for arg, value in release_images.PUBLISHED for part in ("--build-arg", f"{arg}={value}")],
                     "--build-arg", f"{SOURCES_ARG}={sources_reference(registries[0], variant, key)}",
                     "--label", f"{release_images.LABEL_RUNTIME}={key}",
                     "--label", f"{release_images.LABEL_VARIANT}={variant}",
                     "--label", f"{SOURCE_LABEL}={SOURCE}",
                     "--provenance=false", "--sbom=false",
                     "-t", f"{registries[0]}:{variant}-{key[:12]}", "--push", "--metadata-file", str(metadata), "-"]
            print("    " + " ".join(archive) + " | \\\n        " + " ".join(build) + "\n", flush=True)
            packed = subprocess.Popen(archive, stdout=subprocess.PIPE)
            try:
                built = subprocess.run(build, stdin=packed.stdout)
            finally:
                packed.stdout.close()
                packed.wait()
            if packed.returncode != 0 or built.returncode != 0:
                raise Refused(f"{variant} did not build and push: {release_images.PATH} is left as it was")
            digest = json.loads(metadata.read_text(encoding="utf-8")).get("containerimage.digest", "")
        try:
            sizes = image_sizes(Registry(registries[0], plain_http), digest, key, variant, platforms)
        except Refused as e:
            raise Refused(f"{variant} was pushed as {digest}, and is not read back: {str(e)[9:]}\n"
                          "A package's FIRST push is private: make it public once (GitHub › the package › Package "
                          f"settings › Change visibility) and run this again. {release_images.PATH} is left as it "
                          "was") from None
        sources, sources_bytes = publish_sources(builder, registries[0], plain_http, platforms, digest, key, variant,
                                                 base)
        images[variant] = {"digest": digest, "bytes": sizes, "sources": sources}
        print(f"    {variant}: {digest}  " + ", ".join(f"{a} {s / 1e6:.0f} MB" for a, s in sorted(sizes.items()))
              + f"\n    {variant}'s sources: {sources}  {sources_bytes / 1e6:.0f} MB\n")
    written = {"format": release_images.FORMAT, "context": listed["context"], "dockerfile": listed["dockerfile"],
               "inputs": listed["inputs"], "runtime": key, "registries": registries, "images": images}
    path.write_text(json.dumps(written, indent=1) + "\n", encoding="utf-8")
    release_images.parse(path.read_bytes())
    print(f"{release_images.PATH} names this tree's images and their sources. Commit it with the version's commit; "
          "`release.py tag` then checks it against the tree and each digest against the registry. Never delete a "
          "version of the package: a clone at an older release must still find its digest, and the sources must "
          "stay beside the image they are of.")


def tag_images(commit: str, name: str, no_images: bool, plain_http: bool = False) -> None:
    """A release names images that are its own and served to anyone — or
    says in so many words that it names none."""
    if no_images:
        # Said of a release that names none — as a box reads it: no list, a
        # list it cannot read, one whose key is not this tree's, one with no
        # entries. A list that names this tree's images is one a box WOULD
        # pull from, whatever was said here
        try:
            listed = images_at(commit)
            key = tree_key(commit, listed) if listed is not None else None
        except Refused as unread:
            print(f"\n({str(unread)[9:]} — a box reads that as no image named.)")
            listed = key = None
        if listed is not None and key == listed["runtime"] and listed["images"]:
            raise Refused(f"--no-images, and {release_images.PATH} at {commit[:12]} names this tree's images "
                          f"({', '.join(sorted(listed['images']))}): boxes would pull them. Check them (run "
                          "without --no-images), or commit the list with no entries (\"images\": {}) and tag "
                          "that commit")
        print(f"\n--no-images: {name} names no image a box may pull. Boxes BUILD this release (most of an hour on "
              "a small board), and a board under 2.5 GB of memory cannot take it.")
        return
    listed = images_at(commit)
    key = tree_key(commit, listed) if listed is not None else None
    how = ("build and publish them (python scripts/release.py images build), commit the file and tag that commit "
           "— or run again with --no-images: boxes then build this release, and a board that cannot build does "
           "not take it")
    emptied = ("build and publish them (python scripts/release.py images build), commit the file and tag that "
               "commit — or commit the list with no entries (\"images\": {}) and tag that commit with "
               "--no-images: boxes then build this release")
    if listed is None:
        raise Refused(f"{commit[:12]} has no {release_images.PATH}, so {name} names no image: {how}")
    # A list no box can use: a registry on this machine, or one over plain
    # HTTP — what `images build --registry` writes for a lab
    local = [r for r in listed["registries"] if Registry(r).scheme != "https"]
    if local and not plain_http:
        raise Refused(f"{release_images.PATH} names a registry no box reaches over HTTPS ({', '.join(local)}): "
                      "a list written against a lab's registry is never a release's")
    if key != listed["runtime"]:
        raise Refused(f"the images {release_images.PATH} names were built for other inputs than {commit[:12]}'s "
                      f"(the file's key {listed['runtime'][:12]}…, the tree's {key[:12]}…):\n"
                      + "\n".join(moved_inputs(commit, listed)) + f"\n{how}")
    missing = [v for v in release_images.VARIANTS if v not in listed["images"]]
    if missing:
        raise Refused(f"{release_images.PATH} names no image for {', '.join(missing)}: {emptied}")
    print(f"\nThe images {name} names, as an anonymous request finds them:")
    online_check(listed, plain_http)


def pinned_at(commit: str) -> Dict[str, Tuple[str, str]]:
    """desktop/downloads.ARTIFACTS as the tree at `commit` states it,
    {name: (url, sha256)}; none in a tree without the file. The module runs
    as that tree's desktop/downloads.py, so what it reads beside itself (the
    macOS PostgreSQL's assets, macos_pg.json) is the commit's too. Beside them
    the ready ListenBrainz tables (desktop/lb_tables.json): a node of a release
    tagged before they are up is told to update, with nothing to update to."""
    source = git("show", f"{commit}:desktop/downloads.py", check=False)
    if not source:
        return {}
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(git_bytes("archive", commit, "desktop"))) as tar:
            tar.extractall(tmp, filter="data")
        module: dict = {"__name__": "downloads_at_commit", "__file__": str(Path(tmp) / "desktop" / "downloads.py")}
        exec(compile(source, f"{commit[:12]}:desktop/downloads.py", "exec"), module)
    pins = {name: (a.url, a.sha256) for name, a in module["ARTIFACTS"].items()}
    tables = git("show", f"{commit}:desktop/lb_tables.json", check=False)
    if tables:
        pin = json.loads(tables)
        pins["listenbrainz-tables"] = pin["url"], pin["sha256"]
    return pins


def own_downloads_check(pinned: Dict[str, Tuple[str, str]], served_at: str = OWN_DOWNLOADS) -> None:
    """Every file the tree pins on this repository's own releases is there,
    as an anonymous request finds it, and is the pinned file: every launcher
    refuses any other, and a Mac whose tools nothing serves runs without
    ffmpeg and git. Upstream's pins are upstream's to serve."""
    own = sorted((name, url, sha256) for name, (url, sha256) in pinned.items() if url.startswith(served_at))
    if not own:
        return
    print("\nThe files it pins on this repository's own releases, as an anonymous request finds them:")
    for name, url, sha256 in own:
        digest, size = hashlib.sha256(), 0
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                for chunk in iter(lambda: response.read(1 << 20), b""):
                    digest.update(chunk)
                    size += len(chunk)
        except urllib.error.URLError as exc:
            raise Refused(f"{url} is not served ({exc}): publish it first (its scripts/*-publish.sh)")
        if digest.hexdigest() != sha256:
            raise Refused(f"{url} is not the file the tree pins (sha256 {digest.hexdigest()}, the pin {sha256}): "
                          "every launcher would refuse it")
        print(f"    {name}  {sha256[:12]}…  {size / 1e6:.1f} MB")


def tag(version: str, rev: Optional[str], list_change: bool, new_root: bool = False,
        no_images: bool = False, plain_http: bool = False) -> None:
    name, parsed = release_name(version)
    fetch()
    commit = git("rev-parse", "--verify", f"{rev or 'HEAD'}^{{commit}}")
    if not is_ancestor(commit, "origin/main"):
        raise Refused(f"{commit[:12]} is not on origin/main — push it first")
    if f"refs/tags/{name}" in [line.split("\t")[-1] for line in
                                git("ls-remote", "--refs", "origin", f"refs/tags/{name}").splitlines()]:
        raise Refused(f"origin already has a tag {name}")

    own, lines = signers_at(commit)
    chain = trusted_chain()
    releases = in_chain(chain)
    root_commit, root = root_list()
    since = previous = None
    if new_root:
        made = [link.release for link in chain.links if link.release]
        if not made:
            raise Refused("there is no release chain yet — its first release is made with `tag` alone")
        last = max((link for link in chain.links if link.release), key=lambda link: link.release.version)
        previous = last.release
        if parsed <= previous.version:
            raise Refused(f"{name} is not above {previous.name}, the old chain's last release")
        # A new root is for keys that are lost: one the old list still holds
        # makes launchers take it as an ordinary update, and the notice would
        # tell people the opposite.
        kept = [s for s in own if any(s.key_blob == old.key_blob for old in last.signers)]
        if kept and is_ancestor(previous.commit, commit):
            raise Refused(f"not a new root: {', '.join(fingerprint(s.key_blob) for s in kept)} is still on "
                          f"{previous.name}'s list, so launchers would take {name} as an update — sign a rotation "
                          "with `tag --list-change` instead")
        if kept:
            raise Refused(f"not a new root: {', '.join(fingerprint(s.key_blob) for s in kept)} is still on "
                          f"{previous.name}'s list, and {commit[:12]} does not descend from it — a rewrite with "
                          "the same keys, which launchers show as needing a reinstall; this script makes no such "
                          "release (a new root is for keys that are lost)")
        held, before = own, None
        if is_ancestor(previous.commit, commit):
            since = previous.commit
        print(f"A new root: {name} is signed for its own key list, not for {previous.name}'s.")
    elif chain.cut is not None:
        _, fork, _, other, _ = next(entry for entry in chain.forks if entry[2] == chain.cut)
        raise Refused(f"the release chain forks at {chain.links[chain.cut].label}: {fork} and {other} both "
                      "continue it, and launchers below take nothing above it — delete the tag that is not "
                      f"yours from origin (`git push origin :refs/tags/<it>`), then run again")
    elif releases:
        previous, held = releases[-1]
        if parsed <= previous.version:
            raise Refused(f"{name} is not above {previous.name}, the last signed release")
        if not is_ancestor(previous.commit, commit):
            raise Refused(f"{commit[:12]} does not descend from {previous.name} — every launcher would refuse it")
        since, before = previous.commit, list_text(previous.commit)
        print(f"Last signed release: {previous.name} ({previous.commit[:12]}).")
    else:
        if parsed <= updater.FLOOR:
            raise Refused(f"{name} is not above v0.1.1, the unsigned floor")
        if root_commit is None:
            raise Refused(f"origin/main has never carried a key in {updater.SIGNERS_PATH}")
        held, before = root, list_text(root_commit)
        print(f"No signed release yet: {name} is the floor, signed for the key list main first carried "
              f"({root_commit[:12]}).")

    stated = re.search(r'^VERSION = "([^"]*)"$', git("show", f"{commit}:desktop/build_common.py"), re.M)
    if not stated or stated.group(1) != name[1:]:
        raise Refused(f"desktop/build_common.py at {commit[:12]} says VERSION = "
                      f"{stated.group(1) if stated else '?'!r}, not {name[1:]!r} — commit the bump first")
    if not own or len(own) != lines or not any(s.allows(release_verify.GIT_NAMESPACE) for s in own):
        raise Refused(f"{updater.SIGNERS_PATH} at {commit[:12]} has {lines} key line(s), {len(own)} of them "
                      f"valid, {sum(s.allows(release_verify.GIT_NAMESPACE) for s in own)} for `git` — "
                      "the next release could not be verified")

    log = git("log", "--oneline", "--no-decorate", f"{since}..{commit}" if since else commit)
    entries = log.splitlines()
    print(f"\n{name} on {commit[:12]} carries {len(entries)} commit(s){' since ' + previous.name if since else ''}:")
    for line in entries[:30]:
        print(f"    {line}")
    if len(entries) > 30:
        print(f"    … and {len(entries) - 30} more")
    if new_root or list_text(commit) != before:
        print(f"\nThe key list changes in this release — these keys sign the NEXT one:")
        print("\n".join(describe(own)))
        if not (list_change or new_root):
            raise Refused("the release changes desktop/release_signers: check the keys above, "
                          "then run again with --list-change")
    print(f"\nThe keys that may sign {name}:")
    print("\n".join(describe(held)))
    tag_images(commit, name, no_images, plain_http)
    own_downloads_check(pinned_at(commit))

    if git("config", "--get", "gpg.format", check=False) != "ssh":
        raise Refused("gpg.format is not ssh in this checkout — see docs/RELEASING.md, one-time setup")
    key_type, blob = signing_key()
    if not listed(blob, held, release_verify.GIT_NAMESPACE):
        raise Refused(f"user.signingkey is {key_type} {fingerprint(blob)}, which is not one of the keys above "
                      f"for `git` — launchers would refuse {name}; sign with one of them")
    if not listed(blob, own, release_verify.GIT_NAMESPACE):
        raise Refused(f"{name} would be signed by {key_type} {fingerprint(blob)}, which the key list at "
                      f"{commit[:12]} does not hold for `git`: an installer built from {name} could verify no "
                      "release at all. Sign a rotation with a key the new list keeps (the recovery key), or "
                      "keep this key in the list")
    if new_root:
        print("\n" + new_root_words(name, previous, own))
        answer = f"new root {name}"
        try:
            typed = input(f'\nType "{answer}" to go on: ')
        except EOFError:
            typed = ""
        if typed.strip() != answer:
            raise Refused("not confirmed — nothing was signed")

    print(f"\nSigning {name} on {commit[:12]} — the key may ask for a touch and its PIN.", flush=True)
    signed = subprocess.run(["git", "-C", str(REPO), "tag", "-s", "-m", f"Sautium {name[1:]}", name, commit])
    if signed.returncode != 0:
        raise Refused("git tag -s failed")

    problem = None
    raw = git_bytes("cat-file", "tag", f"refs/tags/{name}")
    try:
        made = release_verify.verify_tag(raw, name, held)
        release_verify.verify_tag(raw, name, own)
        if made.commit != commit:
            problem = f"the tag names {made.commit[:12]}, not {commit[:12]}"
    except release_verify.VerifyError as exc:
        problem = f"the launcher's verifier refuses it: {exc}"
    if problem is None and git("config", "--get", "gpg.ssh.allowedSignersFile", check=False):
        if subprocess.run(["git", "-C", str(REPO), "verify-tag", name]).returncode != 0:
            problem = "git verify-tag refuses it"
    if problem:
        git("tag", "-d", name)
        raise Refused(f"{name} deleted again: {problem}")

    oid = git("rev-parse", f"refs/tags/{name}")
    if new_root:
        old = git("config", "--get", FLOOR_CONFIG, check=False)
        git("config", FLOOR_CONFIG, oid)
        print(f"\nThe new root is recorded in this checkout ({FLOOR_CONFIG}, was "
              f"{old[:12] if old else 'derived'}): the chain starts at {name}.")
        print("\nThe public notice for its release notes (scripts/release-publish.sh --notes):\n")
        print(new_root_notice(name, previous, oid, own))
    elif not releases:
        git("config", FLOOR_CONFIG, oid)
        print(f"\nThe floor is recorded in this checkout ({FLOOR_CONFIG}): the chain starts at {name}.")
    print(f"\n{name} is signed by {', '.join(made.signer.principals)} and verifies as launchers verify it.")
    print("Push it:\n")
    print(f"    git -C {REPO} push origin refs/tags/{name}\n")


def selftest() -> None:
    import tempfile
    program = git("config", "--get", "gpg.ssh.program", check=False) or "ssh-keygen"
    key = git("config", "--get", "user.signingkey", check=False)
    if git("config", "--get", "gpg.format", check=False) != "ssh" or not key:
        raise Refused("gpg.format=ssh and user.signingkey are not both set in this checkout")
    listed = signers_at("HEAD")[0]
    # The list names the `git` namespace; the self-test signs under another,
    # so nothing it makes could ever pass for a release.
    keys = [release_verify.Signer(s.principals, None, s.key_type, s.key_blob) for s in listed]
    with tempfile.TemporaryDirectory() as scratch:
        message = Path(scratch) / "selftest"
        message.write_bytes(b"sautium release selftest\n")
        print(f"Signing a scratch file with {program} — the key may ask for a touch and its PIN.", flush=True)
        if subprocess.run([program, "-Y", "sign", "-n", "sautium-test", "-f", key, str(message)]).returncode != 0:
            raise Refused(f"{program} -Y sign failed")
        armored = Path(f"{message}.sig").read_bytes()
        try:
            signer = release_verify.verify(message.read_bytes(), armored, keys, "sautium-test")
        except release_verify.VerifyError as exc:
            raise Refused(f"the launcher's verifier refuses the signature: {exc}")
    print(f"OK: signed by {', '.join(signer.principals)} ({signer.key_type}) as launchers require.")


def sign_file(path: Path) -> None:
    """`<file>.sig` beside it: the file signed under `sautium-file` with this
    checkout's key setup, verified with the launcher's verifier against the
    checkout's own list before it is kept."""
    import tempfile
    program = git("config", "--get", "gpg.ssh.program", check=False) or "ssh-keygen"
    key = git("config", "--get", "user.signingkey", check=False)
    if not key:
        raise Refused("user.signingkey is not set in this checkout — see docs/RELEASING.md, one-time setup")
    keys = signers_at("HEAD")[0]
    key_type, blob = signing_key()
    if not listed(blob, keys, FILE_NAMESPACE):
        raise Refused(f"user.signingkey is {key_type} {fingerprint(blob)}, which {updater.SIGNERS_PATH} does not "
                      f"hold for `{FILE_NAMESPACE}` — nobody could verify the signature with the published list")
    signature = Path(f"{path}.sig")
    with tempfile.TemporaryDirectory() as scratch:
        # ssh-keygen writes <file>.sig beside what it signs and will not
        # overwrite one: it signs a copy in a folder of its own.
        copy = Path(scratch) / path.name
        copy.write_bytes(path.read_bytes())
        if key.startswith("key::"):
            # A literal public key, as git takes it: ssh-keygen signs with the
            # agent's private half when -f names the public one.
            literal = Path(scratch) / "signing-key.pub"
            literal.write_text(key[len("key::"):] + "\n")
            key = str(literal)
        print(f"Signing {path.name} with {program} — the key may ask for a touch and its PIN.", flush=True)
        if subprocess.run([program, "-Y", "sign", "-n", FILE_NAMESPACE, "-f", key, str(copy)]).returncode != 0:
            raise Refused(f"{program} -Y sign failed")
        armored = Path(f"{copy}.sig").read_bytes()
    try:
        signer = release_verify.verify(path.read_bytes(), armored, keys, FILE_NAMESPACE)
    except release_verify.VerifyError as exc:
        raise Refused(f"the launcher's verifier refuses the signature: {exc}")
    signature.write_bytes(armored)
    print(f"{signature} is signed by {', '.join(signer.principals)} ({fingerprint(signer.key_blob)}).")


def verify(version: str, rev: Optional[str]) -> None:
    name, _ = release_name(version)
    fetch()
    found = next((release for release, _ in in_chain(trusted_chain()) if release.name == name), None)
    if found is None:
        raise Refused(f"{name} is not in the release chain")
    if rev and git("rev-parse", "--verify", f"{rev}^{{commit}}") != found.commit:
        raise Refused(f"{name} names {found.commit[:12]}, not {rev}")
    print(f"{name} is a signed release in the chain: {found.commit}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Sign and check Sautium release tags.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("selftest").add_argument("--repo", type=Path, default=ROOT)
    for command in ("tag", "verify"):
        p = sub.add_parser(command)
        p.add_argument("version")
        p.add_argument("--commit")
        p.add_argument("--repo", type=Path, default=ROOT)
        if command == "tag":
            change = p.add_mutually_exclusive_group()
            change.add_argument("--list-change", action="store_true",
                                help="the release changes desktop/release_signers, and that is intended")
            change.add_argument("--new-root", action="store_true",
                                help="every key of the list is lost: start a new chain with new keys")
            p.add_argument("--no-images", action="store_true",
                           help="the release names no image a box may pull: boxes build it")
            p.add_argument("--plain-http", action="store_true",
                           help="a lab's stand only: the list's registry is not reached over HTTPS")
    p = sub.add_parser("images")
    p.add_argument("action", choices=("check", "build"))
    p.add_argument("--commit", help="check: the commit (HEAD)")
    p.add_argument("--online", action="store_true", help="check: also ask the registry for each digest")
    p.add_argument("--builder", default="sautium", help="build: the buildx builder")
    p.add_argument("--registry", help="build: another registry than the file's (the lab's)")
    p.add_argument("--platforms", default=",".join(PLATFORMS), help="the architectures (the lab's)")
    p.add_argument("--variants", default=",".join(release_images.VARIANTS), help="build: the variants (the lab's)")
    p.add_argument("--plain-http", action="store_true", help="the registry answers plain HTTP (the lab's)")
    p.add_argument("--repo", type=Path, default=ROOT)
    p = sub.add_parser("sign-file")
    p.add_argument("file", type=Path)
    p.add_argument("--repo", type=Path, default=ROOT)
    args = parser.parse_args()
    global REPO
    REPO = args.repo.resolve()
    if args.command == "selftest":
        selftest()
    elif args.command == "tag":
        tag(args.version, args.commit, args.list_change, args.new_root, args.no_images, args.plain_http)
    elif args.command == "images" and args.action == "check":
        sys.exit(0 if images_check(args.commit, args.online, args.plain_http,
                                   tuple(args.platforms.split(","))) else 1)
    elif args.command == "images":
        images_build(args.builder, args.registry, tuple(args.platforms.split(",")), args.plain_http,
                     tuple(args.variants.split(",")))
    elif args.command == "sign-file":
        sign_file(args.file.resolve())
    else:
        verify(args.version, args.commit)


if __name__ == "__main__":
    main()
