#!/usr/bin/env bash
# pgvector for the macOS PostgreSQL asset (MAC-PG-1, docs/RELEASING.md § The
# macOS PostgreSQL asset), on a Mac with the Command Line Tools:
#
#     scripts/macos-pg/build-pgvector.sh <EDB's osx-binaries zip> <out folder>
#
# pgvector's pinned source compiled against EDB's own pg_config, headers and
# postgres (pgxs links the module with -bundle_loader), so it takes EDB's
# flags: one universal dylib, arm64 + x86_64, minimum macOS 13. Two make
# variables are given, never left to the build:
# - PG_SYSROOT: EDB's Makefile.global names its build runner's MacOSX15.sdk,
#   which another Mac does not have;
# - OPTFLAGS="": pgvector before 1.0 defaulted to -march=native on x86, which
#   bakes the building CPU into the dylib; 1.0's portable build picks its
#   SIMD paths at run time (CPUID).
# The arm64 slice carries the linker's ad-hoc signature, which macOS asks of
# arm64 code; nothing else is signed (EDB's postgres may load an unsigned
# library: disable-library-validation).
#
# Writes <out>/pgvector: lib/vector.dylib, share/extension (the control file,
# the install script and every update script, so ALTER EXTENSION vector
# UPDATE reaches 1.0.0 from any older catalog), LICENSE and BUILD.json (the
# source, the compiler, the SDK and the dylib's sha256), what pack.py takes.
# Downloads only pgvector's tarball, checked against its pin; installs
# nothing; works in a folder of its own under $TMPDIR, removed at the end.
set -euo pipefail
export LC_ALL=C

EDB_SHA=402d1542735f2ad562517a30d73a6c3cc5ebbdf46530ecf7a5cdb5cac27f2da4
PGV_VERSION=1.0.0
PGV_URL=https://github.com/pgvector/pgvector/archive/refs/tags/v$PGV_VERSION.tar.gz
PGV_SHA=4c51677b5620bce4544f06b34e354805ce05662be58927ae6119ce54c4d15952

[ $# -eq 2 ] || { echo "usage: $0 <EDB's osx-binaries zip> <out folder>" >&2; exit 2; }
zip=$1
out=$2/pgvector
[ "$(uname -s)" = Darwin ] || { echo "pgvector for macOS is built on a Mac" >&2; exit 1; }
xcode-select -p >/dev/null 2>&1 || { echo "the Command Line Tools are missing: xcode-select --install" >&2; exit 1; }
[ "$(shasum -a 256 "$zip" | cut -d' ' -f1)" = "$EDB_SHA" ] || { echo "$zip is not EDB's pinned zip" >&2; exit 1; }

work=$(mktemp -d "${TMPDIR:-/tmp}/sautium-pgvector.XXXXXX")
trap 'rm -rf "$work"' EXIT
unzip -q "$zip" 'pgsql/bin/*' 'pgsql/lib/*' 'pgsql/include/*' 'pgsql/share/*' -d "$work/edb" </dev/null
curl -sSL --fail -o "$work/pgvector.tar.gz" "$PGV_URL"
[ "$(shasum -a 256 "$work/pgvector.tar.gz" | cut -d' ' -f1)" = "$PGV_SHA" ] \
    || { echo "pgvector's tarball is not the pinned one" >&2; exit 1; }
mkdir "$work/src"
tar -xzf "$work/pgvector.tar.gz" -C "$work/src" --strip-components 1

sdk=$(xcrun --show-sdk-path)
make -C "$work/src" PG_CONFIG="$work/edb/pgsql/bin/pg_config" PG_SYSROOT="$sdk" OPTFLAGS="" \
    >"$work/make.log" 2>&1 </dev/null || { tail -20 "$work/make.log" >&2; exit 1; }

dylib=$work/src/vector.dylib
[ "$(lipo -archs "$dylib")" = "x86_64 arm64" ] || { echo "vector.dylib is not universal: $(lipo -archs "$dylib")" >&2; exit 1; }
codesign --verify --arch arm64 "$dylib" || { echo "vector.dylib's arm64 slice is not signed" >&2; exit 1; }

rm -rf "$out"
mkdir -p "$out/lib" "$out/share/extension"
cp "$dylib" "$out/lib/"
cp "$work/src/vector.control" "$work/src/sql/vector--$PGV_VERSION.sql" "$work/src"/sql/vector--*--*.sql \
    "$out/share/extension/"
cp "$work/src/LICENSE" "$out/"
python3 -I - "$out/BUILD.json" "$PGV_VERSION" "$PGV_URL" "$PGV_SHA" "$EDB_SHA" \
    "$(xcrun clang --version | head -1)" "$(xcrun --show-sdk-version)" \
    "$(shasum -a 256 "$out/lib/vector.dylib" | cut -d' ' -f1)" <<'PY'
import json, sys
out, version, url, sha, edb, compiler, sdk, dylib = sys.argv[1:9]
build = {"source": {"version": version, "url": url, "sha256": sha},
         "built_with": {"compiler": compiler, "sdk": sdk, "against": "EDB's pg_config, zip " + edb},
         "dylib_sha256": dylib}
with open(out, "w", encoding="utf-8") as f:
    f.write(json.dumps(build, indent=2) + "\n")
PY
echo "pgvector $PGV_VERSION built: $out ($(lipo -archs "$out/lib/vector.dylib"), sha256 $(shasum -a 256 "$out/lib/vector.dylib" | cut -d' ' -f1))"
