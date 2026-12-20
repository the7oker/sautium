#!/usr/bin/env bash
# Publish the macOS PostgreSQL asset scripts/macos-pg/pack.py wrote: create the
# GitHub release `macos-pg-<N>` when it does not exist, upload both archives
# (pg-macos-arm64.tar.xz, pg-macos-x86_64.tar.xz; a same-named asset is
# replaced), then fetch each back over its public URL and check its sha256
# against the digest pack.py wrote beside them (<folder>/macos_pg.json), and
# write that digest into desktop/macos_pg.json — the pin every launcher
# fetches by (desktop/downloads.py). Commit it afterwards if it changed.
#
#     scripts/macos-pg-publish.sh <the folder pack.py wrote>
#
# Token: $GITHUB_TOKEN, else `git credential fill` through whatever helper git
# has configured (a one-off `-c credential.helper=…` goes in
# GIT_CONFIG_PARAMETERS on a machine that has none).
set -euo pipefail
export GIT_TERMINAL_PROMPT=0

repo=the7oker/sautium
root=$(cd "$(dirname "$0")/.." && pwd)
[ $# -eq 1 ] || { echo "usage: $0 <the folder pack.py wrote>" >&2; exit 1; }
out=$1
info="$out/macos_pg.json"

# The digest, each field held to its form before the shell or the tree sees it
read -r release postgresql pgvector arm_sha arm_size x86_sha x86_size < <(python3 -I -c '
import json, re, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
release = int(d["release"])
assert re.fullmatch(r"\d+\.\d+-\d+", d["postgresql"]) and re.fullmatch(r"\d+\.\d+\.\d+", d["pgvector"])
assert set(d["assets"]) == {"arm64", "x86_64"}, "macos_pg.json names other architectures"
fields = []
for arch in ("arm64", "x86_64"):
    a = d["assets"][arch]
    url = f"https://github.com/the7oker/sautium/releases/download/macos-pg-{release}/pg-macos-{arch}.tar.xz"
    assert a["url"] == url and re.fullmatch("[0-9a-f]{64}", a["sha256"]), "macos_pg.json is not a pack digest"
    fields += [a["sha256"], int(a["size"])]
print(release, d["postgresql"], d["pgvector"], *fields)' "$info")
[ -n "$x86_size" ] || { echo "$info is not a pack digest" >&2; exit 1; }

for arch in arm64 x86_64; do
    if [ $arch = arm64 ]; then sha=$arm_sha; size=$arm_size; else sha=$x86_sha; size=$x86_size; fi
    file="$out/pg-macos-$arch.tar.xz"
    [ -f "$file" ] && [ ! -L "$file" ] || { echo "no archive at $file — run pack.py first" >&2; exit 1; }
    [ "$(wc -c <"$file")" -eq "$size" ] && echo "$sha  $file" | sha256sum -c --quiet \
        || { echo "macos_pg.json does not describe $file — run pack.py again" >&2; exit 1; }
done

token=${GITHUB_TOKEN:-$(printf 'protocol=https\nhost=github.com\n\n' \
    | git credential fill | sed -n 's/^password=//p')}
[ -n "$token" ] || { echo "no GitHub token (GITHUB_TOKEN or git credential fill)" >&2; exit 1; }
api() {
    curl -sSf -H "Authorization: Bearer $token" -H "Accept: application/vnd.github+json" \
         -H "X-GitHub-Api-Version: 2022-11-28" "$@"
}
field() { python3 -c 'import json, sys; d = json.load(sys.stdin); print(eval(sys.argv[1]))' "$@"; }

tag="macos-pg-${release}"
existing=$(api "https://api.github.com/repos/$repo/releases/tags/$tag" 2>/dev/null || true)
if [ -z "$existing" ]; then
    existing=$(api -X POST "https://api.github.com/repos/$repo/releases" -d "$(python3 -c '
import json, sys
tag, pg, vector, arm, x86 = sys.argv[1:6]
print(json.dumps({
    "tag_name": tag, "target_commitish": "main",
    "name": f"PostgreSQL {pg} for macOS ({tag})",
    "body": f"PostgreSQL {pg} (EDB'"'"'s macOS binaries, cut to what Sautium runs) with pgvector {vector}, "
            "one archive per architecture. The Sautium launcher on macOS downloads it at its first start "
            "and checks it against the sha256 in desktop/macos_pg.json; how it is made: docs/RELEASING.md "
            "§ The macOS PostgreSQL asset.\n\n"
            f"pg-macos-arm64.tar.xz sha256 {arm}\npg-macos-x86_64.tar.xz sha256 {x86}",
    # /releases/latest must stay the installers release (release-publish.sh):
    # the website reads downloads.json from it.
    "make_latest": "false",
}))' "$tag" "$postgresql" "$pgvector" "$arm_sha" "$x86_sha")")
    echo "created release $tag"
fi
rid=$(field 'd["id"]' <<<"$existing")

check=$(mktemp)
trap 'rm -f "$check"' EXIT
for arch in arm64 x86_64; do
    if [ $arch = arm64 ]; then sha=$arm_sha; else sha=$x86_sha; fi
    name="pg-macos-$arch.tar.xz"
    aid=$(field 'next((a["id"] for a in d.get("assets", []) if a["name"] == sys.argv[2]), "")' "$name" \
        <<<"$existing")
    if [ -n "$aid" ]; then
        api -X DELETE "https://api.github.com/repos/$repo/releases/assets/$aid"
        echo "replaced the previous $name"
    fi
    api -X POST -H "Content-Type: application/x-xz" --data-binary @"$out/$name" \
        "https://uploads.github.com/repos/$repo/releases/$rid/assets?name=$name" >/dev/null
    curl -sSfL -o "$check" "https://github.com/$repo/releases/download/$tag/$name"
    echo "$sha  $check" | sha256sum -c --quiet
    echo "published $name (sha256 $sha), fetched back and checked"
done

# The tree's copy is written from the fields checked above, never copied
python3 -I -c '
import json, sys
release, pg, vector, arm, arm_size, x86, x86_size, out = sys.argv[1:9]
base = f"https://github.com/the7oker/sautium/releases/download/macos-pg-{release}"
digest = {"release": int(release), "postgresql": pg, "pgvector": vector, "assets": {
    "arm64": {"url": f"{base}/pg-macos-arm64.tar.xz", "sha256": arm, "size": int(arm_size)},
    "x86_64": {"url": f"{base}/pg-macos-x86_64.tar.xz", "sha256": x86, "size": int(x86_size)}}}
with open(out, "w", encoding="utf-8") as f:
    f.write(json.dumps(digest, indent=2) + "\n")' "$release" "$postgresql" "$pgvector" \
    "$arm_sha" "$arm_size" "$x86_sha" "$x86_size" "$root/desktop/macos_pg.json"
echo "its digest is in desktop/macos_pg.json — commit it if git shows a change"
