#!/usr/bin/env bash
# Publish Sautium's macOS tools (scripts/macos-tools/build.sh, packed by
# pack.py): create the GitHub release `macos-tools-<N>` when it does not
# exist, upload the two archives and the sources asset, then fetch each back
# over its public URL and check it against the sha256 the tree pins
# (desktop/downloads.ARTIFACTS) — the pins are committed first, so nothing
# here writes the tree.
#
# An asset is never replaced: every released tree pins the bytes behind its
# URL, and a launcher refuses any other. One that is there already is checked
# and left; one that differs is refused — a new build is a new
# `macos-tools-<N>`.
#
#   MACOS_TOOLS_DIR=<folder with the three files> scripts/macos-tools-publish.sh
#
# Token: $GITHUB_TOKEN, else `git credential fill` through whatever helper git
# has configured (a one-off `-c credential.helper=…` goes in
# GIT_CONFIG_PARAMETERS on a machine that has none).
set -euo pipefail
export GIT_TERMINAL_PROMPT=0

repo=the7oker/sautium
root=$(cd "$(dirname "$0")/.." && pwd)
dir=${MACOS_TOOLS_DIR:?the folder that holds the three assets}

# name url sha256, one line per asset, from the tree's pins
mapfile -t assets < <(cd "$root" && python3 -I -c '
import sys
sys.path.insert(0, ".")
from desktop.downloads import ARTIFACTS
for name in ("macos-tools-arm64", "macos-tools-x86_64", "macos-tools-sources"):
    a = ARTIFACTS[name]
    print(a.url.rsplit("/", 1)[1], a.url, a.sha256)')
tags=$(for line in "${assets[@]}"; do basename "$(dirname "$(cut -d" " -f2 <<<"$line")")"; done | sort -u)
case $tags in
    macos-tools-[0-9]*) [ "$(wc -l <<<"$tags")" -eq 1 ] || { echo "the pins name more than one release: $tags" >&2; exit 1; } ;;
    *) echo "the pins name no macos-tools-<N> release" >&2; exit 1 ;;
esac
tag=$tags

for line in "${assets[@]}"; do
    read -r name url sha <<<"$line"
    echo "$sha  $dir/$name" | sha256sum -c --quiet \
        || { echo "$dir/$name is not the file the tree pins" >&2; exit 1; }
done

token=${GITHUB_TOKEN:-$(printf 'protocol=https\nhost=github.com\n\n' \
    | git credential fill | sed -n 's/^password=//p')}
[ -n "$token" ] || { echo "no GitHub token (GITHUB_TOKEN or git credential fill)" >&2; exit 1; }
api() {
    curl -sSf -H "Authorization: Bearer $token" -H "Accept: application/vnd.github+json" \
         -H "X-GitHub-Api-Version: 2022-11-28" "$@"
}
field() { python3 -c 'import json, sys; d = json.load(sys.stdin); print(eval(sys.argv[1]))' "$@"; }

release=$(api "https://api.github.com/repos/$repo/releases/tags/$tag" 2>/dev/null || true)
if [ -z "$release" ]; then
    release=$(api -X POST "https://api.github.com/repos/$repo/releases" -d "$(python3 -c '
import json, sys
tag, sums = sys.argv[1], sys.argv[2]
print(json.dumps({
    "tag_name": tag, "target_commitish": "main", "name": "macOS tools " + tag.rsplit("-", 1)[1],
    "body": "Sautium'"'"'s own ffmpeg, ffprobe (FFmpeg, LGPL, with libopus) and git (GPL-2.0) "
            "for macOS 14+, Apple Silicon and Intel — downloaded by the macOS app "
            "(desktop/macos_tools.py), checked against the sha256 its signed tree pins "
            "(desktop/downloads.py). Built unmodified from the upstream sources in the "
            "sources asset by scripts/macos-tools/build.sh; BUILD-INFO.txt in each archive "
            "holds the configure line.\n\n" + sums,
    # /releases/latest must stay the installers release (release-publish.sh):
    # the website reads downloads.json from it.
    "make_latest": "false",
}))' "$tag" "$(for line in "${assets[@]}"; do read -r n _ s <<<"$line"; echo "    $s  $n"; done)")")
    echo "created release $tag"
fi
rid=$(field 'd["id"]' <<<"$release")

check=$(mktemp)
trap 'rm -f "$check"' EXIT
for line in "${assets[@]}"; do
    read -r name url sha <<<"$line"
    aid=$(field 'next((a["id"] for a in d.get("assets", []) if a["name"] == sys.argv[2]), "")' "$name" <<<"$release")
    if [ -z "$aid" ]; then
        api -X POST -H "Content-Type: application/octet-stream" --data-binary @"$dir/$name" \
            "https://uploads.github.com/repos/$repo/releases/$rid/assets?name=$name" >/dev/null
    fi
    curl -sSfL -o "$check" "$url"
    echo "$sha  $check" | sha256sum -c --quiet || {
        echo "$url is not the file the tree pins: a new build is a new macos-tools-<N> (sources.txt's" \
             "names and downloads.py's URLs), never a replaced asset" >&2; exit 1; }
    echo "${aid:+already }published $url (sha256 $sha)"
done
