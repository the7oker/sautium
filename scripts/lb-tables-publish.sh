#!/usr/bin/env bash
# Publish the ready ListenBrainz tables (scripts/lb-tables.py made them): create
# the GitHub release `lb-tables-<version>` when it does not exist, upload the
# package, then fetch it back over its public URL and check it against the
# sha256 the tree pins (desktop/lb_tables.json) — the pin is committed first, so
# nothing here writes the tree.
#
# An asset is never replaced: every released tree pins the bytes behind its URL.
# One that is there already is checked and left. The newest three packages stay
# and the older releases go, tag and all, but never the one this run is about: a
# node whose Sautium names one that is gone is told to update.
#
#   LB_TABLES_DIR=<the maker's --out folder> scripts/lb-tables-publish.sh [--dry-run]
#
# --dry-run asks for no token and changes nothing: it checks the package here and
# says what would be done there.
# Token: $GITHUB_TOKEN, else `git credential fill` through whatever helper git
# has configured (a one-off `-c credential.helper=…` goes in
# GIT_CONFIG_PARAMETERS on a machine that has none).
set -euo pipefail
export GIT_TERMINAL_PROMPT=0

repo=the7oker/sautium
root=$(cd "$(dirname "$0")/.." && pwd)
dir=${LB_TABLES_DIR:?the folder that holds the package}
case "${1:-}" in
    --dry-run) dry=1 ;;
    '') dry= ;;
    *) echo "usage: LB_TABLES_DIR=<folder> $0 [--dry-run]" >&2; exit 2 ;;
esac

read -r tag name url sha < <(python3 -I -c '
import json, re, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
m = re.fullmatch(r"https://github\.com/the7oker/sautium/releases/download/(lb-tables-(\d{8}-\d{6}))/([a-z0-9.-]+)",
                 d["url"])
assert m and m.group(2) == d["version"] and re.fullmatch("[0-9a-f]{64}", d["sha256"]), "the pin names no lb-tables release"
print(m.group(1), m.group(3), d["url"], d["sha256"])' "$root/desktop/lb_tables.json")
[ -n "${sha:-}" ] || exit 1
echo "$sha  $dir/$name" | sha256sum -c --quiet || { echo "$dir/$name is not the file the tree pins" >&2; exit 1; }

auth=()
if [ -z "$dry" ]; then
    token=${GITHUB_TOKEN:-$(printf 'protocol=https\nhost=github.com\n\n' \
        | git credential fill | sed -n 's/^password=//p')}
    [ -n "$token" ] || { echo "no GitHub token (GITHUB_TOKEN or git credential fill)" >&2; exit 1; }
    auth=(-H "Authorization: Bearer $token")
fi
api() {
    curl -sSf "${auth[@]}" -H "Accept: application/vnd.github+json" \
         -H "X-GitHub-Api-Version: 2022-11-28" "$@"
}
field() { python3 -c 'import json, sys; d = json.load(sys.stdin); print(eval(sys.argv[1]))' "$@"; }
at="https://api.github.com/repos/$repo"
# What is there under a tag; nothing where there is no such release, and an end
# of the run where GitHub does not say
release_of() {
    local said code
    said=$(curl -sS -w '\n%{http_code}' "${auth[@]}" -H "Accept: application/vnd.github+json" "$at/releases/tags/$1")
    code=${said##*$'\n'}
    case "$code" in
        200) printf '%s' "${said%$'\n'*}" ;;
        404) ;;
        *) echo "GitHub answers $code for the release $1" >&2; return 1 ;;
    esac
}

release=$(release_of "$tag")
if [ -z "$release" ] && [ -n "$dry" ]; then
    echo "would create release $tag and upload $name ($(wc -c <"$dir/$name") bytes)"
elif [ -z "$release" ]; then
    release=$(api -X POST "$at/releases" -d "$(python3 -c '
import json, sys
print(json.dumps({
    "tag_name": sys.argv[1], "target_commitish": "main", "name": "ListenBrainz listening statistics, " + sys.argv[1][10:],
    "body": "Listens and listeners per MusicBrainz recording and artist, summed by scripts/lb-tables.py from the "
            "ListenBrainz statistics dump of that version (MetaBrainz Foundation, CC0 1.0): lower bounds, each user\x27s "
            "top 1000 only, and nothing of any user. Read by the nodes that take the statistics "
            "(backend/lb_dump_load.py), checked against the sha256 in desktop/lb_tables.json. CC0 1.0.\n\nsha256 "
            + sys.argv[2],
    # /releases/latest must stay the installers release (release-publish.sh):
    # the website reads downloads.json from it.
    "make_latest": "false",
}))' "$tag" "$sha")")
    echo "created release $tag"
fi
if [ -n "$release" ]; then
    rid=$(field 'd["id"]' <<<"$release")
    read -r aid state < <(field 'next(("%s %s" % (a["id"], a["state"]) for a in d.get("assets", [])
                                       if a["name"] == sys.argv[2]), "")' "$name" <<<"$release")
    if [ -n "$aid" ] && [ "$state" != uploaded ]; then
        echo "an upload of $name was cut: GitHub lists the file as '$state' and does not serve it. Delete it by" \
             "hand in https://github.com/$repo/releases/edit/$tag, then run this again" >&2
        exit 1
    fi
    if [ -z "$aid" ] && [ -n "$dry" ]; then
        echo "would upload $name ($(wc -c <"$dir/$name") bytes) into the release $tag"
    elif [ -z "$aid" ]; then
        api -X POST -H "Content-Type: application/x-tar" --data-binary @"$dir/$name" \
            "https://uploads.github.com/repos/$repo/releases/$rid/assets?name=$name" >/dev/null
        aid=new
    fi
    if [ -n "$aid" ]; then
        check=$(mktemp)
        trap 'rm -f "$check"' EXIT
        curl -sSfL -o "$check" "$url"
        echo "$sha  $check" | sha256sum -c --quiet || { echo "$url is not the file the tree pins" >&2; exit 1; }
        echo "published $url"
    fi
fi

older=$(api "$at/git/matching-refs/tags/lb-tables-" | python3 -c '
import json, re, sys
tags = {t["ref"].removeprefix("refs/tags/") for t in json.load(sys.stdin)} | {sys.argv[1]}
print(*(t for t in sorted(t for t in tags if re.fullmatch(r"lb-tables-\d{8}-\d{6}", t))[:-3] if t != sys.argv[1]),
      sep="\n")' "$tag")
for old in $older; do
    if [ -n "$dry" ]; then
        echo "would delete the release $old and its tag"
        continue
    fi
    gone=$(release_of "$old")
    [ -z "$gone" ] || api -X DELETE "$at/releases/$(field 'd["id"]' <<<"$gone")"
    api -X DELETE "$at/git/refs/tags/$old"
    echo "deleted $old"
done
