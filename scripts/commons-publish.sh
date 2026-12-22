#!/usr/bin/env bash
# Publish the list of artist pictures on Wikimedia Commons (scripts/commons-list.py
# wrote it): create the GitHub release `commons-<date>` when it does not exist,
# upload the list, then fetch it back over its public URL and check it against
# the sha256 the tree pins (backend/commons_list.json) — the pin is committed
# first, so nothing here writes the tree.
#
# An asset is never replaced: every released tree pins the bytes behind its
# URL. One that is there already is checked and left; a new list is a new
# `commons-<date>`.
#
#   COMMONS_DIR=<the builder's --work folder> scripts/commons-publish.sh
#
# Token: $GITHUB_TOKEN, else `git credential fill` through whatever helper git
# has configured (a one-off `-c credential.helper=…` goes in
# GIT_CONFIG_PARAMETERS on a machine that has none).
set -euo pipefail
export GIT_TERMINAL_PROMPT=0

repo=the7oker/sautium
root=$(cd "$(dirname "$0")/.." && pwd)
dir=${COMMONS_DIR:?the folder that holds the list}

read -r tag name url sha < <(python3 -I -c '
import json, re, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
m = re.fullmatch(r"https://github\.com/the7oker/sautium/releases/download/(commons-[0-9-]{10})/([a-z0-9.-]+)", d["url"])
assert m and re.fullmatch("[0-9a-f]{64}", d["sha256"]), "the pin names no commons-<date> release"
print(m.group(1), m.group(2), d["url"], d["sha256"])' "$root/backend/commons_list.json")
[ -n "${sha:-}" ] || exit 1
echo "$sha  $dir/$name" | sha256sum -c --quiet || { echo "$dir/$name is not the file the tree pins" >&2; exit 1; }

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
print(json.dumps({
    "tag_name": sys.argv[1], "target_commitish": "main", "name": "Artist pictures on Commons, " + sys.argv[1][8:],
    "body": "Which picture Wikimedia Commons has of a MusicBrainz artist, by whom and under what licence: read by "
            "every node (backend/commons.py), checked against the sha256 in backend/commons_list.json. From "
            "Wikidata (CC0) and the files own pages on Commons; no picture is in it.\n\nsha256 " + sys.argv[2],
    # /releases/latest must stay the installers release (release-publish.sh):
    # the website reads downloads.json from it.
    "make_latest": "false",
}))' "$tag" "$sha")")
    echo "created release $tag"
fi
rid=$(field 'd["id"]' <<<"$release")
aid=$(field 'next((a["id"] for a in d.get("assets", []) if a["name"] == sys.argv[2]), "")' "$name" <<<"$release")
if [ -z "$aid" ]; then
    api -X POST -H "Content-Type: application/gzip" --data-binary @"$dir/$name" \
        "https://uploads.github.com/repos/$repo/releases/$rid/assets?name=$name" >/dev/null
fi
check=$(mktemp)
trap 'rm -f "$check"' EXIT
curl -sSfL -o "$check" "$url"
echo "$sha  $check" | sha256sum -c --quiet || { echo "$url is not the file the tree pins" >&2; exit 1; }
echo "published $url"
