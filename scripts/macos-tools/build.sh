#!/bin/bash
# Sautium's own macOS tools for one architecture, built from the pinned sources
# in sources.txt on a Mac with Xcode's command line tools and pkg-config (a
# build tool only — nothing of it is in what this makes):
#
#   ffmpeg, ffprobe  FFmpeg, LGPL (no --enable-gpl, nothing nonfree), static, with
#                    libopus (BSD) for the Opus encoder; every native decoder and
#                    demuxer, the encoders, muxers and filters the node runs
#   git              relocatable (RUNTIME_PREFIX), on macOS's own libcurl, zlib
#                    and libiconv: the bootstrap's first clone and the updater
#
# fpcalc is not built here: the content address takes Chromaprint's own 1.5.1
# build, as Windows does (desktop/downloads.py, "fpcalc-macos") — its prints
# are the release image's to the bit, and a build of ours is only as exact as
# the compiler that made it.
#
#   usage: build.sh <arm64|x86_64> <out dir>
#
# The tarballs are downloaded from sources.txt's URLs, or taken from the folder
# SAUTIUM_TOOLS_SOURCES names (the release's sources asset holds them, as
# upstream/); either way each is checked against its sha256 there.
#
# x86_64 is cross-built on an Apple Silicon Mac and runs there under Rosetta.
# Both arches target macOS 14. The build folder is a fixed path (SAUTIUM_TOOLS_BUILD,
# by default /tmp/sautium-mac-tools-1-build): source paths reach the binaries
# (assertion messages), so the same inputs at the same path give the same
# bytes. The folder is removed at the end; <out dir> receives the tree pack.py
# archives.
set -euo pipefail

arch=${1:?arm64 or x86_64}
out=${2:?out dir}
case $arch in
    arm64) ffarch=aarch64; host=aarch64-apple-darwin ;;
    x86_64) ffarch=x86_64; host=x86_64-apple-darwin ;;
    *) echo "unknown arch $arch" >&2; exit 2 ;;
esac
here=$(cd "$(dirname "$0")" && pwd)
min=14.0
build=${SAUTIUM_TOOLS_BUILD:-/tmp/sautium-mac-tools-1-build}/$arch
jobs=$(sysctl -n hw.ncpu)

[ ! -e "$out" ] || { echo "$out exists" >&2; exit 2; }
command -v pkg-config > /dev/null || { echo "pkg-config is needed on PATH (a build tool)" >&2; exit 2; }
rm -rf "$build"
mkdir -p "$build/src" "$build/logs" "$out"
trap 'rm -rf "$build"' EXIT
export PATH="/usr/bin:/bin:/usr/sbin:/sbin:$PATH"
export MACOSX_DEPLOYMENT_TARGET=$min
export SOURCE_DATE_EPOCH=0 ZERO_AR_DATE=1
cc="clang -arch $arch"
cflags="-O2 -mmacosx-version-min=$min"
# Symbols out at link time, so ld64's own ad hoc signature stays valid (strip
# after it would void the signature an arm64 Mac requires)
ldflags="-mmacosx-version-min=$min -Wl,-S -Wl,-x"
cross=()
[ "$arch" = "$(uname -m)" ] || cross=(--enable-cross-compile)

quiet() {  # name command…: its output into its log, the log's end shown if it fails
    local name=$1; shift
    if ! "$@" > "$build/logs/$name.log" 2>&1; then
        echo "--- $name failed; its log ends:" >&2
        tail -40 "$build/logs/$name.log" >&2
        exit 1
    fi
}

# ---- sources ----
# (macOS's /bin/bash is 3.2: no associative arrays, and an empty array is
# "unbound" under set -u — hence ${cross[@]+"${cross[@]}"} below)
source_field() {  # name column(2 url, 3 sha256)
    awk -v n="$1" -v c="$2" '$1 == n { print $c }' "$here/sources.txt"
}
# Unpacks a source into $build/<name>, checked first. Run in this shell, never
# in a $(…): bash clears -e there, and a digest that does not match would go on
fetch() {
    local name=$1 u file
    u=$(source_field "$name" 2)
    file=$build/src/$(basename "$u")
    if [ -n "${SAUTIUM_TOOLS_SOURCES:-}" ]; then
        cp "$SAUTIUM_TOOLS_SOURCES/$(basename "$u")" "$file"
    else
        curl -fsSL --proto '=https' --retry 3 -o "$file" "$u"
    fi
    echo "$(source_field "$name" 3)  $file" | shasum -a 256 -c --quiet >&2
    mkdir -p "$build/$name"
    tar -xf "$file" -C "$build/$name" --strip-components 1
}

info=$out/BUILD-INFO.txt
{
    echo "Sautium macOS tools, $arch, minimum macOS $min"
    echo "compiler: $(clang --version | head -1)"
    echo "SDK: $(xcrun --show-sdk-version) ($(xcrun --show-sdk-build-version))"
    echo "pkg-config: $(pkg-config --version)"
    echo
    echo "sources (url, sha256):"
    grep -v -E '^(#|$)' "$here/sources.txt" | awk '{ print "  " $2 "  " $3 }'
} > "$info"

# ---- libopus (BSD), static, for FFmpeg's libopus encoder ----
fetch opus
opus_src=$build/opus
opus=$build/opus-prefix
(cd "$opus_src" \
    && quiet opus-configure ./configure --host=$host --prefix="$opus" --disable-shared --enable-static \
        --disable-doc --disable-extra-programs CC="$cc" CFLAGS="$cflags" LDFLAGS="$ldflags" \
    && quiet opus-make make -j"$jobs" && quiet opus-install make install)

# ---- FFmpeg (LGPL): ffmpeg + ffprobe ----
fetch ffmpeg
ff_src=$build/ffmpeg
ff_conf=(
    --prefix=/ --arch=$ffarch --target-os=darwin ${cross[@]+"${cross[@]}"}
    --cc="$cc" --cxx="clang++ -arch $arch" --host-cc=clang
    --extra-cflags="$cflags" --extra-ldflags="$ldflags"
    --pkg-config-flags=--static
    --enable-static --disable-shared
    # Nothing found on the build machine is linked in by chance: macOS's own
    # zlib and bzip2 by name (PNG covers, compressed Matroska tracks), libopus
    --disable-autodetect --enable-zlib --enable-bzlib --enable-libopus
    --disable-programs --enable-ffmpeg --enable-ffprobe
    --disable-doc --disable-debug
    --disable-decoder=libopus
    # A source on the node's own media proxy (playback/local/engine.py) is
    # plain HTTP on the loopback; yt-dlp hands ffmpeg local files
    --disable-protocols --enable-protocol=file,pipe,http,tcp
    # The HQPlayer benchmark's pink noise is a lavfi input
    --disable-devices --enable-indev=lavfi
    --disable-hwaccels
    --disable-encoders
    --enable-encoder=flac,libopus,alac,png,mjpeg
    --enable-encoder=pcm_s16le,pcm_s16be,pcm_s24le,pcm_s24be,pcm_s32le,pcm_f32le,pcm_f64le,pcm_u8
    --disable-muxers
    --enable-muxer=flac,ogg,opus,wav,w64,aiff,mp4,ipod,mov,matroska,webm,null
    # raw PCM to a pipe (-f f32le / s32le / u8): FFmpeg names these muxers pcm_*
    --enable-muxer=pcm_f32le,pcm_f64le,pcm_s16le,pcm_s16be,pcm_s24le,pcm_s32le,pcm_u8
    --disable-filters
    --enable-filter=abuffer,abuffersink,aformat,anull,aresample,atrim,asetpts,afade,adelay,aeval,amerge
    --enable-filter=anoisesrc,sine,volume,buffer,buffersink,format,null,scale,trim,setpts
)
[ "$arch" = x86_64 ] && ff_conf+=(--disable-x86asm)
# Ours alone: pkg-config would otherwise also read the machine's own .pc files
export PKG_CONFIG_LIBDIR="$opus/lib/pkgconfig"
mkdir -p "$build/ffmpeg-build"
(cd "$build/ffmpeg-build" && quiet ffmpeg-configure "$ff_src/configure" "${ff_conf[@]}")
# configure only warns about a component name it does not know
if grep "did not match anything" "$build/logs/ffmpeg-configure.log" >&2; then exit 1; fi
(cd "$build/ffmpeg-build" && quiet ffmpeg-make make -j"$jobs" \
    && quiet ffmpeg-install make install DESTDIR="$build/ffmpeg-root")
{
    echo
    echo "FFmpeg (ffmpeg, ffprobe) configure:"
    printf '  %q\n' "${ff_conf[@]}"
    echo "  what configure linked:"
    grep -E '^EXTRALIBS-(avformat|avcodec|avutil|avfilter|swresample|swscale|ffmpeg|ffprobe)=' \
        "$build/ffmpeg-build/ffbuild/config.mak" | sed 's/^/    /'
} >> "$info"

# ---- git (GPL-2.0), relocatable ----
fetch git
git_src=$build/git
git_make=(
    prefix=/ RUNTIME_PREFIX=YesPlease uname_M=$arch
    CC="$cc" CFLAGS="$cflags" LDFLAGS="$ldflags"
    NO_GETTEXT=YesPlease NO_TCLTK=YesPlease NO_PERL=YesPlease NO_PYTHON=YesPlease NO_EXPAT=YesPlease
    # Rust is optional until git 3.0, and a build Mac need not have cargo
    NO_RUST=YesPlease
    # macOS's own libraries only: git's Makefile reaches for Homebrew's
    # gettext and libiconv (and MacPorts', Fink's) when it finds them
    NO_HOMEBREW=YesPlease NO_DARWIN_PORTS=YesPlease NO_FINK=YesPlease
    USE_HOMEBREW_LIBICONV= NEEDS_GOOD_LIBICONV=
    NO_INSTALL_HARDLINKS=YesPlease INSTALL_SYMLINKS=YesPlease SKIP_DASHED_BUILT_INS=YesPlease
)
quiet git-make make -C "$git_src" -j"$jobs" "${git_make[@]}" all
quiet git-install make -C "$git_src" "${git_make[@]}" DESTDIR="$out/git" install
rm -rf "$out/git/share/gitweb" "$out/git/share/perl5" "$out/git/bin/scalar" "$out/git/libexec/git-core/scalar"
{
    echo
    echo "git make:"
    printf '  %q\n' "${git_make[@]}"
} >> "$info"

# ---- the tree ----
mkdir -p "$out/bin" "$out/licenses"
cp "$build/ffmpeg-root/bin/ffmpeg" "$build/ffmpeg-root/bin/ffprobe" "$out/bin/"
cp "$ff_src/COPYING.LGPLv2.1" "$out/licenses/FFmpeg-LGPL-2.1.txt"
cp "$ff_src/LICENSE.md" "$out/licenses/FFmpeg-LICENSE.md"
cp "$opus_src/COPYING" "$out/licenses/opus-COPYING.txt"
cp "$git_src/COPYING" "$out/licenses/git-COPYING.txt"
cp "$here/README.txt" "$out/README.txt"

# git's programs the node never runs (a server's, a mail client's)
rm -f "$out/git/bin/git-shell" "$out/git/libexec/git-core/"{git-shell,git-daemon,git-http-backend,git-imap-send}

# Every Mach-O: this arch only, macOS 14, nothing outside the system, signed
# (ld64 signs an arm64 link ad hoc itself; an x86_64 one is signed here alike)
while IFS= read -r -d '' f; do
    file -b "$f" | grep -q '^Mach-O' || continue
    lipo -archs "$f" | grep -qx "$arch" || { echo "$f: $(lipo -archs "$f")" >&2; exit 1; }
    vtool -show-build "$f" | grep -q "minos $min" || { echo "$f: not minos $min" >&2; exit 1; }
    if otool -L "$f" | tail -n +2 | awk '{print $1}' | grep -v -E '^(/usr/lib/|/System/Library/)'; then
        echo "$f links outside the system" >&2; exit 1
    fi
    codesign --verify --strict "$f" 2>/dev/null || codesign --sign - "$f"
    codesign --verify --strict "$f"
done < <(find "$out" -type f -perm -u+x -print0)
echo "built $arch into $out"
