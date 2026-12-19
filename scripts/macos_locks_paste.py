#!/usr/bin/env python3
"""
The paste that makes the two macOS package locks on the maintainer's Mac
(docs/RELEASING.md "The package locks"; FIRST-RUN-1 D2): a release whose
requirements changed needs `backend/locks/macos-arm64.json` and
`macos-x86_64.json` made again, and pip reads a requirement's markers for the
machine it runs on — so they are made on a Mac, both on one Apple-silicon
Mac (the Intel one's markers read for Intel, desktop/lock_split.py).

    python scripts/macos_locks_paste.py [--out <file>]

The paste carries this tree's three requirements files and lock tool byte for
byte (each checked by its SHA-256 on the Mac), downloads the app's own Python
(python-build-standalone, the pair desktop/build_common.py pins) and the pip
the launcher installs (desktop/downloads.ARTIFACTS), each by its digest, into
a scratch folder under /tmp that it removes at the end, success or not. It
installs nothing on the system and reads no key. Its one product is the
folder ~/Downloads/sautium-macos-locks with the two locks, and a line with
their package counts and SHA-256s for the chat.
"""

import argparse
import hashlib
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from desktop import build_common  # noqa: E402
from desktop.downloads import ARTIFACTS  # noqa: E402

# The macOS arm64 runtime's digest, from the release's SHA256SUMS; a bump of
# build_common's pair is refused below until this moves with it
PBS_PAIR = ("20251209", "3.12.12")
PBS_DARWIN_ARM64_SHA256 = "c53781d2dc3bf2fd8a4dcc21843ce11f3ec5b1993442f4f78ee01bec73da0997"

CARRIED = ("backend/requirements.txt", "backend/requirements-ml.txt", "desktop/requirements.txt",
           "desktop/lock_split.py")
END = "SAUTIUM_FILE_END"

_HEAD = """bash <<'SAUTIUM_MACOS_LOCKS'
# Sautium: the two macOS package locks (backend/locks/macos-arm64.json and
# macos-x86_64.json), made on this Mac (Apple silicon) from the release's
# requirements files. Everything works in /tmp/sautium-macos-locks-work and is
# removed at the end, on success or failure; nothing is installed on the system,
# nothing reads a key or a token. Needs ~1 GB free and a few minutes.
#
# What it leaves: the folder ~/Downloads/sautium-macos-locks with the two .json
# files, and one summary line at the end (package counts, each file's sha256).
# SEND BACK: the folder's two files, unchanged, to the Windows PC the way you
# move files between your machines; and paste the summary line into the chat
# (not the files' contents).
set -euo pipefail
[ "$(uname -s)" = Darwin ] && [ "$(uname -m)" = arm64 ] || {{ echo "Run this on an Apple-silicon Mac."; exit 1; }}
S=/tmp/sautium-macos-locks-work
OUT="$HOME/Downloads/sautium-macos-locks"
rm -rf "$S"; mkdir -p "$S"
trap 'rm -rf "$S"' EXIT
export PIP_CONFIG_FILE=/dev/null PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_INPUT=1
unset PIP_INDEX_URL PIP_EXTRA_INDEX_URL PIP_FIND_LINKS PYTHONPATH PYTHONHOME || true
echo "Downloading Python 3.12 (the runtime the app carries)…"
curl -sSL --fail -o "$S/python.tar.gz" "{pbs_url}"
echo "{pbs_sha}  $S/python.tar.gz" | shasum -a 256 -c - >/dev/null
tar -xzf "$S/python.tar.gz" -C "$S"
PY="$S/python/bin/python3"
curl -sSL --fail -o "$S/{pip_name}" "{pip_url}"
echo "{pip_sha}  $S/{pip_name}" | shasum -a 256 -c - >/dev/null
"$PY" -I -m pip install --quiet --no-index "$S/{pip_name}" < /dev/null
"""

_TAIL = """mkdir -p "$OUT"
for v in macos-arm64 macos-x86_64; do
  echo "Making $v (pip resolves, then each wheel is downloaded once)…"
  "$PY" -I "$S/repo/desktop/lock_split.py" "$v" --repo "$S/repo" --work "$S/work-$v" --out "$S/out" \\
    < /dev/null > "$S/$v.log" 2>&1 || { tail -40 "$S/$v.log"; exit 1; }
done
cp "$S/out/macos-arm64.json" "$S/out/macos-x86_64.json" "$OUT/"
cat > "$S/summary.py" <<'SUMMARY'
import hashlib, json, sys
said = []
for v in ("macos-arm64", "macos-x86_64"):
    raw = open(sys.argv[1] + "/" + v + ".json", "rb").read()
    lock = json.loads(raw)
    core = sum(p["partition"] == "core" for p in lock["packages"])
    ml = sum(p["partition"] == "ml" for p in lock["packages"])
    said.append("%s: %d core + %d stack, pip %s, sha256 %s"
                % (v, core, ml, lock["made_with"]["pip"], hashlib.sha256(raw).hexdigest()))
print("; ".join(said))
SUMMARY
echo "=== Sautium macOS locks: done, in ~/Downloads/sautium-macos-locks (paste this line back) ==="
"$PY" -I "$S/summary.py" "$OUT" < /dev/null
SAUTIUM_MACOS_LOCKS
"""


def paste(repo: Path = REPO) -> str:
    if (build_common.PBS_RELEASE, build_common.PBS_PYTHON) != PBS_PAIR:
        raise SystemExit("desktop/build_common.py moved its python-build-standalone pair: set PBS_PAIR "
                         "and PBS_DARWIN_ARM64_SHA256 here from that release's SHA256SUMS")
    pip = ARTIFACTS["pip"]
    pip_name = pip.url.rsplit("/", 1)[1]
    out = [_HEAD.format(pbs_url=build_common.runtime_url("aarch64-apple-darwin"),
                        pbs_sha=PBS_DARWIN_ARM64_SHA256, pip_url=pip.url, pip_sha=pip.sha256,
                        pip_name=pip_name)]
    for rel in CARRIED:
        data = (repo / rel).read_bytes().replace(b"\r\n", b"\n")
        text = data.decode("utf-8")
        if not text.endswith("\n") or END in text:
            raise SystemExit(f"{rel} cannot be carried in a here-document as it is")
        out.append(f'mkdir -p "$S/repo/{Path(rel).parent.as_posix()}"\n'
                   f"cat > \"$S/repo/{rel}\" <<'{END}'\n{text}{END}\n"
                   f'echo "{hashlib.sha256(data).hexdigest()}  $S/repo/{rel}" | shasum -a 256 -c - >/dev/null\n')
    out.append(_TAIL)
    return "".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, help="write it here, not to the standard output")
    a = parser.parse_args()
    text = paste()
    if a.out:
        a.out.write_text(text, encoding="utf-8", newline="\n")
        print(f"{a.out}: {len(text.encode())} bytes")
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
