# The release image: NVIDIA's CUDA runtime on Ubuntu 22.04.
#
# Both bases are named by their digests (Docker Hub's indexes): a base that
# moves reaches nodes in a release, as every other pin does. Python is
# CPython built from python.org's source in a stage of its own — the same
# stage as Dockerfile.mac's (a test holds them equal). Ubuntu 22.04's own
# python3.11 is 3.11.0rc1, whose stdlib lacks sys.get_int_max_str_digits:
# torch._dynamo's polyfills reference that symbol at import time, so on rc1
# every transformers model load (CLAP, BGE-M3) crashes. The deadsnakes PPA
# that served a final before had no pin and no second source (IMAGE-BUILD-1).
# ffmpeg and fpcalc are built from pinned sources in stages of their own too,
# Dockerfile.mac's word for word: the fingerprint, the content address, is
# the same on every node.
FROM ubuntu:22.04@sha256:b000e69a50ff940390233025e7a337fb8469b509e2334fa4d018ac30f3e18cdb AS os

# Prevent interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive


# -- CPython, built once per pin ---------------------------------------------
FROM os AS python

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential pkg-config curl ca-certificates xz-utils \
    libssl-dev zlib1g-dev libbz2-dev liblzma-dev libsqlite3-dev libffi-dev uuid-dev \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# The distributions' own shape of interpreter, measured on a Raspberry Pi 5
# against Ubuntu's (deadsnakes') package until it ran as fast (2026-11-30;
# python-build-standalone's had run bytecode 30-45 % slower):
#   - PGO + LTO, with GCC's default LTO partitioning -- CPython's own
#     --with-lto asks for one whole-program unit (-flto-partition=none),
#     which took 1.75 GB at the link; partitioned, the build takes about
#     1 GB;
#   - the modules Debian builds INTO the interpreter (math, _struct, array,
#     _datetime, itertools, zlib and the rest of its "minimal" list): a call
#     into one is a call within the program;
#   - linked statically and NOT position-independent, as that package's
#     interpreter is -- the one every node ran until 2026-11-26 (dpkg's own
#     spec files: they leave shared objects alone). That last step is the
#     float arithmetic's 10 % -- a static but position-independent
#     interpreter was no faster than the shared one -- and it has a price:
#     the interpreter's own code AND data (its type objects, its runtime's
#     state) and the modules built into it are at a fixed address in every
#     process; the shared libraries', the modules' that stay shared
#     objects, the heap's and the stack's are still random. Its relocations
#     are all read-only once it has started (-z relro -z now); that
#     package's were so only in part (its PLT's table stayed writable).
# Built so, bytecode loops and floats run within 3 % of that package on
# arm64 (the shared, whole-unit build was 7-13 % behind); sorting stays
# 13 % behind, which the package's own recipe did not close either.
# The spec files are taken out of what the interpreter records of its
# build, as Debian does: a package compiled later needs no dpkg.
# No readline and no gdbm headers: the interpreter links no GPL
# library. The tests are left out of the install, and so is tkinter with
# what needs it (no Tk headers, so no _tkinter: a package that cannot import
# would read as present), as Debian's python3.11 is without python3.11-tk.
ARG CPYTHON_VERSION=3.11.18
ARG CPYTHON_SHA256=9120e0a653868f6e3698d36cdd99e5a58903ec9469e448f21d98f7b16d8fa290
# The modules built into the interpreter: Debian's list for its python3.11
# (its PVER-minimal.README.Debian), matched as its rules match it -- each a
# prefix of a commented line of Modules/Setup -- less pyexpat and
# _elementtree, which there link the system's expat
ARG CPYTHON_BUILTINS="_abc|_ast|_bisect|_blake2|_collections|_csv|_datetime|_functools|_heapq|_locale|_md5|_opcode|_operator|_pickle|_posixsubprocess|_random|_sha1|_sha3|_sha256|_sha512|_socket|_stat|_stringio|_struct|_tracemalloc|array|atexit|binascii|cmath|fcntl|grp|itertools|math|select|spwd|syslog|time|unicodedata|zlib"
RUN curl -fsSLo /tmp/python.tar.xz \
        https://www.python.org/ftp/python/${CPYTHON_VERSION}/Python-${CPYTHON_VERSION}.tar.xz \
    && echo "${CPYTHON_SHA256}  /tmp/python.tar.xz" | sha256sum -c - \
    && mkdir /tmp/python && tar -xJf /tmp/python.tar.xz -C /tmp/python --strip-components=1 \
    && cd /tmp/python \
    && ./configure --prefix=/usr/local --enable-optimizations --with-lto \
        --enable-loadable-sqlite-extensions --without-ensurepip --enable-option-checking=fatal \
        CFLAGS=-specs=/usr/share/dpkg/no-pie-compile.specs \
        LDFLAGS="-specs=/usr/share/dpkg/no-pie-link.specs -Wl,-z,relro -Wl,-z,now" \
    && grep -E "^#(${CPYTHON_BUILTINS})" Modules/Setup | sed 's/^#//' >> Modules/Setup.local \
    && grep -q -- -flto-partition=none Makefile.pre \
    && sed -i 's/ -flto-partition=none//g' Makefile.pre Makefile \
    && make Makefile Modules/config.c \
    && ! grep -q -- -flto-partition=none Makefile \
    && make -j"$(nproc)" \
    && make install \
    && cd / && rm -rf /tmp/python /tmp/python.tar.xz \
    && find /usr/local/lib/python3.11 -depth -type d -name test -prune -exec rm -rf '{}' + \
    && find /usr/local -name 'libpython*.a' -delete \
    && find /usr/local/lib/python3.11 -name '*.opt-[12].pyc' -delete \
    && rm -rf /usr/local/lib/python3.11/tkinter /usr/local/lib/python3.11/idlelib \
        /usr/local/lib/python3.11/turtledemo /usr/local/bin/idle3* \
    && sed -i 's|-specs=/usr/share/dpkg/no-pie-[a-z]*\.specs||g' \
        /usr/local/lib/python3.11/_sysconfigdata_*.py /usr/local/lib/python3.11/config-3.11-*/Makefile \
        /usr/local/bin/python3*-config \
    && find /usr/local/lib -name '*.so*' -type f -exec strip --strip-unneeded '{}' + \
    && strip /usr/local/bin/python3.11 \
    && ln -s python3 /usr/local/bin/python \
    && /usr/local/bin/python3 -m py_compile /usr/local/lib/python3.11/_sysconfigdata_*.py \
    && /usr/local/bin/python3 -c "import ssl, sqlite3, ctypes, lzma, bz2, zlib, uuid, decimal, hashlib, math, struct, sys, sysconfig; assert {'math', '_struct', 'array', '_datetime', 'itertools', 'zlib'} <= set(sys.builtin_module_names), 'the built-in modules'; assert 'specs' not in repr(sysconfig.get_config_vars()), 'a spec file recorded'; assert struct.unpack('<H', open(sys.executable, 'rb').read(18)[16:18])[0] == 2, 'a position-independent interpreter'"


# -- FFmpeg: the node's ffmpeg and ffprobe, built once per pin ---------------
# The macOS tools' build for Linux (scripts/macos-tools: the same sources.txt
# pins, the same configure, the same components — a test holds them one set):
# LGPL (no --enable-gpl, nothing nonfree), static but for the system's zlib
# and bzip2, with libopus (BSD) for the Opus encoder; every native decoder and
# demuxer, so the node reads whatever a library holds, and of the encoders,
# muxers and filters only those the node runs. It replaced Ubuntu 22.04's
# FFmpeg 4.4.2 of 2022, which jammy never updated (IMAGE-FFMPEG-1,
# 2026-12-20): a security release is a pin's move here and on a Mac alike,
# and a box downloads its one layer.
FROM os AS ffmpeg

ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential pkg-config curl ca-certificates xz-utils zlib1g-dev libbz2-dev \
    && if [ "${TARGETARCH:-$(dpkg --print-architecture)}" = amd64 ]; then \
        apt-get install -y --no-install-recommends nasm; fi \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

ARG OPUS_VERSION=1.6.1
ARG OPUS_SHA256=6ffcb593207be92584df15b32466ed64bbec99109f007c82205f0194572411a1
ARG FFMPEG_VERSION=9.1
ARG FFMPEG_SHA256=1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433
RUN curl -fsSLo /tmp/opus.tar.gz https://downloads.xiph.org/releases/opus/opus-${OPUS_VERSION}.tar.gz \
    && echo "${OPUS_SHA256}  /tmp/opus.tar.gz" | sha256sum -c - \
    && curl -fsSLo /tmp/ffmpeg.tar.xz https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz \
    && echo "${FFMPEG_SHA256}  /tmp/ffmpeg.tar.xz" | sha256sum -c - \
    && mkdir -p /build/opus /build/ffmpeg /build/ffmpeg-build \
    && tar -xzf /tmp/opus.tar.gz -C /build/opus --strip-components=1 \
    && tar -xJf /tmp/ffmpeg.tar.xz -C /build/ffmpeg --strip-components=1 \
    && cd /build/opus \
    && opus_conf="--prefix=/build/opus-prefix --disable-shared --enable-static \
        --disable-doc --disable-extra-programs" \
    && ./configure $opus_conf > /build/opus.log 2>&1 \
    && make -j"$(nproc)" >> /build/opus.log 2>&1 && make install >> /build/opus.log 2>&1 \
    && cd /build/ffmpeg-build \
    && ff_conf="--prefix=/usr/local --pkg-config-flags=--static --enable-static --disable-shared \
        --disable-autodetect --enable-zlib --enable-bzlib --enable-libopus \
        --disable-programs --enable-ffmpeg --enable-ffprobe --disable-doc --disable-debug \
        --disable-decoder=libopus \
        --disable-protocols --enable-protocol=file,pipe,http,tcp \
        --disable-devices --enable-indev=lavfi \
        --disable-hwaccels \
        --disable-encoders \
        --enable-encoder=flac,libopus,alac,png,mjpeg \
        --enable-encoder=pcm_s16le,pcm_s16be,pcm_s24le,pcm_s24be,pcm_s32le,pcm_f32le,pcm_f64le,pcm_u8 \
        --disable-muxers \
        --enable-muxer=flac,ogg,opus,wav,w64,aiff,mp4,ipod,mov,matroska,webm,null \
        --enable-muxer=pcm_f32le,pcm_f64le,pcm_s16le,pcm_s16be,pcm_s24le,pcm_s32le,pcm_u8 \
        --disable-filters \
        --enable-filter=abuffer,abuffersink,aformat,anull,aresample,atrim,asetpts,afade,adelay,aeval,amerge \
        --enable-filter=anoisesrc,sine,volume,buffer,buffersink,format,null,scale,trim,setpts" \
    && PKG_CONFIG_LIBDIR=/build/opus-prefix/lib/pkgconfig /build/ffmpeg/configure $ff_conf \
        > /build/ffmpeg-configure.log 2>&1 \
    && ! grep "did not match anything" /build/ffmpeg-configure.log \
    && make -j"$(nproc)" > /build/ffmpeg-make.log 2>&1 \
    && make install DESTDIR=/ffmpeg > /build/ffmpeg-install.log 2>&1 \
    && rm -rf /ffmpeg/usr/local/include /ffmpeg/usr/local/lib /ffmpeg/usr/local/share/ffmpeg \
    && strip /ffmpeg/usr/local/bin/ffmpeg /ffmpeg/usr/local/bin/ffprobe \
    && doc=/ffmpeg/usr/local/share/doc/ffmpeg && mkdir -p "$doc" \
    && cp /build/ffmpeg/COPYING.LGPLv2.1 "$doc/COPYING.LGPLv2.1" \
    && cp /build/ffmpeg/LICENSE.md "$doc/LICENSE.md" \
    && cp /build/opus/COPYING "$doc/opus-COPYING" \
    && built=/ffmpeg/usr/local/share/doc/sautium/built && mkdir -p "$built" \
    && printf '%s\n' \
        '[{"name": "FFmpeg", "version": "'"${FFMPEG_VERSION}"'", "licence": "LGPL-2.1-or-later", "copyleft": true,' \
        '  "in": "ffmpeg, ffprobe", "source": {"url": "https://ffmpeg.org/releases/ffmpeg-'"${FFMPEG_VERSION}"'.tar.xz",' \
        '  "sha256": "'"${FFMPEG_SHA256}"'"},' \
        '  "configure": "PKG_CONFIG_LIBDIR=/build/opus-prefix/lib/pkgconfig /build/ffmpeg/configure '"$(echo $ff_conf)"'"},' \
        ' {"name": "Opus", "version": "'"${OPUS_VERSION}"'", "licence": "BSD-3-Clause", "copyleft": false,' \
        '  "in": "ffmpeg, ffprobe", "source": {"url": "https://downloads.xiph.org/releases/opus/opus-'"${OPUS_VERSION}"'.tar.gz",' \
        '  "sha256": "'"${OPUS_SHA256}"'"},' \
        '  "configure": "./configure '"$(echo $opus_conf)"'"}]' > "$built/ffmpeg.json" \
    && cd / && rm -rf /build /tmp/opus.tar.gz /tmp/ffmpeg.tar.xz \
    && /ffmpeg/usr/local/bin/ffmpeg -hide_banner -version | head -1


# -- fpcalc: the content address, built once per pin --------------------------
# Chromaprint's fpcalc 1.5.1 over FFmpeg 4.4, built as Ubuntu 22.04 built its
# package (CMake's build type None, dpkg-buildflags, FFmpeg's FFT), linked
# statically. The print is fpcalc's own resampler and FFT over the samples it
# reads, and FFmpeg 6 and later resample otherwise (74 of 338 files moved, by
# at most 0.008 of the bits): the FFmpeg inside fpcalc stays 4.4 while the
# one that decodes moves. fpcalc reads nothing
# but the node's ffmpeg's PCM on its stdin (provenance._piped_print): the
# decoder's own samples at the source's rate and channels, in a WAV — so its
# FFmpeg holds the WAV demuxer, the PCM decoders and the pipe, and no
# decoder of a file's bytes. Measured against the prints of the release
# image of 0.3.14 (Ubuntu's fpcalc on the file itself): 338 of 338 files
# exact on amd64 and on arm64 — FLAC 16- and 24-bit, MP3, AAC, APE, DSF,
# WavPack, WAV (IMAGE-FFMPEG-1, 2026-12-20).
FROM os AS fpcalc

ARG TARGETARCH
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake pkg-config curl ca-certificates xz-utils \
    && if [ "${TARGETARCH:-$(dpkg --print-architecture)}" = amd64 ]; then \
        apt-get install -y --no-install-recommends nasm; fi \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

ARG FPCALC_FFMPEG_VERSION=4.4.9
ARG FPCALC_FFMPEG_SHA256=c85dc1f9f35c34bcd1bbba3fdbb44ece296e13769f822534b28b7b1c7be302a1
ARG CHROMAPRINT_VERSION=1.5.1
ARG CHROMAPRINT_SHA256=a1aad8fa3b8b18b78d3755b3767faff9abb67242e01b478ec9a64e190f335e1c
RUN curl -fsSLo /tmp/ffmpeg.tar.xz https://ffmpeg.org/releases/ffmpeg-${FPCALC_FFMPEG_VERSION}.tar.xz \
    && echo "${FPCALC_FFMPEG_SHA256}  /tmp/ffmpeg.tar.xz" | sha256sum -c - \
    && curl -fsSLo /tmp/chromaprint.tar.gz \
        https://github.com/acoustid/chromaprint/releases/download/v${CHROMAPRINT_VERSION}/chromaprint-${CHROMAPRINT_VERSION}.tar.gz \
    && echo "${CHROMAPRINT_SHA256}  /tmp/chromaprint.tar.gz" | sha256sum -c - \
    && mkdir -p /build/ffmpeg /build/chromaprint /build/chromaprint-build \
    && tar -xJf /tmp/ffmpeg.tar.xz -C /build/ffmpeg --strip-components=1 \
    && tar -xzf /tmp/chromaprint.tar.gz -C /build/chromaprint --strip-components=1 \
    && cd /build/ffmpeg \
    && ff_conf="--prefix=/build/ffmpeg-prefix --enable-static --disable-shared \
        --disable-programs --disable-doc --disable-debug --disable-autodetect --disable-everything \
        --disable-avdevice --disable-avfilter --disable-swscale --disable-postproc --disable-network \
        --enable-protocol=pipe --enable-demuxer=wav \
        --enable-decoder=pcm_u8,pcm_s16le,pcm_s32le,pcm_f32le,pcm_f64le --enable-rdft" \
    && ./configure $ff_conf > /build/ffmpeg-configure.log 2>&1 \
    && ! grep "did not match anything" /build/ffmpeg-configure.log \
    && make -j"$(nproc)" > /build/ffmpeg-make.log 2>&1 && make install > /build/ffmpeg-install.log 2>&1 \
    && cd /build/chromaprint-build \
    && export CFLAGS="$(dpkg-buildflags --get CFLAGS)" CXXFLAGS="$(dpkg-buildflags --get CXXFLAGS)" \
        LDFLAGS="$(dpkg-buildflags --get LDFLAGS)" \
    && cp_conf="-DCMAKE_BUILD_TYPE=None -DBUILD_TOOLS=ON -DBUILD_SHARED_LIBS=OFF \
        -DBUILD_TESTS=OFF -DFFT_LIB=avfft -DFFMPEG_ROOT=/build/ffmpeg-prefix" \
    && cp_libs="-lm -lpthread" \
    && cmake /build/chromaprint $cp_conf -DCMAKE_CXX_STANDARD_LIBRARIES="$cp_libs" \
        > /build/chromaprint-cmake.log 2>&1 \
    && make -j"$(nproc)" > /build/chromaprint-make.log 2>&1 \
    && install -D -m 755 src/cmd/fpcalc /fpcalc/usr/local/bin/fpcalc \
    && strip /fpcalc/usr/local/bin/fpcalc \
    && doc=/fpcalc/usr/local/share/doc/fpcalc && mkdir -p "$doc" \
    && cp /build/chromaprint/LICENSE.md "$doc/LICENSE.md" \
    && cp /build/ffmpeg/COPYING.LGPLv2.1 "$doc/ffmpeg-COPYING.LGPLv2.1" \
    && cp /build/ffmpeg/LICENSE.md "$doc/ffmpeg-LICENSE.md" \
    && built=/fpcalc/usr/local/share/doc/sautium/built && mkdir -p "$built" \
    && printf '%s\n' \
        '[{"name": "Chromaprint", "version": "'"${CHROMAPRINT_VERSION}"'", "licence": "LGPL-2.1-or-later", "copyleft": true,' \
        '  "in": "fpcalc", "source": {"url": "https://github.com/acoustid/chromaprint/releases/download/v'"${CHROMAPRINT_VERSION}"'/chromaprint-'"${CHROMAPRINT_VERSION}"'.tar.gz",' \
        '  "sha256": "'"${CHROMAPRINT_SHA256}"'"},' \
        '  "configure": "CFLAGS='"'$CFLAGS'"' CXXFLAGS='"'$CXXFLAGS'"' LDFLAGS='"'$LDFLAGS'"' cmake /build/chromaprint '"$(echo $cp_conf)"' '"'-DCMAKE_CXX_STANDARD_LIBRARIES=$cp_libs'"'"},' \
        ' {"name": "FFmpeg", "version": "'"${FPCALC_FFMPEG_VERSION}"'", "licence": "LGPL-2.1-or-later", "copyleft": true,' \
        '  "in": "fpcalc", "source": {"url": "https://ffmpeg.org/releases/ffmpeg-'"${FPCALC_FFMPEG_VERSION}"'.tar.xz",' \
        '  "sha256": "'"${FPCALC_FFMPEG_SHA256}"'"},' \
        '  "configure": "./configure '"$(echo $ff_conf)"'"}]' > "$built/fpcalc.json" \
    && cd / && rm -rf /build /tmp/ffmpeg.tar.xz /tmp/chromaprint.tar.gz \
    && ldd /fpcalc/usr/local/bin/fpcalc \
    && /fpcalc/usr/local/bin/fpcalc -version


# -- the image -----------------------------------------------------------------
FROM nvidia/cuda:12.2.0-runtime-ubuntu22.04@sha256:739e0bde7bafdb2ed9057865f53085539f51cbf8bd6bf719f2e114bab321e70e

# Prevent interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

# Set Python version
ENV PYTHON_VERSION=3.11

# Install system dependencies. The CUDA base lists NVIDIA's own apt
# repository; this image installs nothing from it, and left in place every
# apt layer would read one more archive nothing here pins.
RUN rm /etc/apt/sources.list.d/cuda-ubuntu2204-x86_64.list \
    && apt-get update && apt-get install -y \
    # The interpreter's own libraries (the python stage built against them),
    # and the MIME table its mimetypes reads (the Web UI's fonts are served
    # by type)
    media-types \
    libssl3 \
    zlib1g \
    libbz2-1.0 \
    liblzma5 \
    libsqlite3-0 \
    libffi8 \
    libuuid1 \
    # Audio processing libraries
    libsndfile1 \
    libsndfile1-dev \
    # Build tools
    build-essential \
    git \
    wget \
    curl \
    # PostgreSQL client
    postgresql-client \
    # Cleanup
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# After the packages: a pin's move rebuilds nothing above it. ffmpeg and
# ffprobe, and fpcalc — the content address of every analysis record: the
# stages above, Dockerfile.mac's own
COPY --from=python /usr/local/ /usr/local/
COPY --from=ffmpeg /ffmpeg/usr/local/ /usr/local/
COPY --from=fpcalc /fpcalc/usr/local/ /usr/local/

# Every file fetched with curl below names its version and is checked against
# its SHA-256 before it is unpacked or run; a version moves with its digest, in
# a release. (The pip installs further down resolve from PyPI at build time.)

# Node.js 22, the official build (for the Claude Code / Codex CLIs)
ARG NODE_VERSION=22.23.2
ARG NODE_SHA256=d60acfe00a2932254bb0ad20e01b0d74397a0875595de719654b214f4b03f307
RUN curl -fsSLo /tmp/node.tar.xz \
        https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz \
    && echo "${NODE_SHA256}  /tmp/node.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/node.tar.xz -C /usr/local --strip-components=1 --no-same-owner \
    && rm /tmp/node.tar.xz && node --version

# The agent CLIs at the exact versions and integrity hashes their lockfiles
# name (agents/*/package-lock.json). They move with a release — a new
# lockfile and a rebuilt image — never at a container's start, and the CLI's
# own updater stays off: the node's user cannot write here. Codex's voice
# runtime (GStreamer, GLib: LGPL) is the TUI's alone and goes, as in the CPU
# image (Dockerfile.mac's codex stage says why).
COPY agents/ /opt/agents/
RUN npm ci --prefix /opt/agents/claude-code --no-audit --no-fund \
    && npm ci --prefix /opt/agents/codex --no-audit --no-fund \
    && rm -r /opt/agents/codex/node_modules/@openai/codex-linux-*/vendor/*/codex-resources/voice \
    && npm cache clean --force
ENV PATH=/opt/agents/claude-code/node_modules/.bin:/opt/agents/codex/node_modules/.bin:$PATH
ENV DISABLE_AUTOUPDATER=1
ENV DISABLE_UPDATES=1
# Claude Code is in this image (it is built where it runs, never published):
# said as the CPU image says it (Dockerfile.mac)
ENV SAUTIUM_CLAUDE_CODE=baked
LABEL org.sautium.claude-code=baked

# The node's user: the backend and the agent CLIs run as it. The image's
# entrypoint (node_user.py, root's, outside /app — which that user can write)
# hands it the node's folders and drops root, then runs the command.
# codex-agent is the codex working root — its instructions files land there.
# Claude Code's working directory is root's, and so is every folder above it:
# the CLI reads the project files and settings of each, so none is the node's
# to write (claude_code_runner.DOCKER_CWD, AGENT-PIN-1).
RUN useradd -m -s /bin/bash agent \
    && mkdir -p /home/agent/.claude/debug \
    && mkdir -p /home/agent/.claude/projects \
    && echo '{}' > /home/agent/.claude/settings.json \
    && mkdir -p /home/agent/.codex /home/agent/codex-agent /home/agent/.cache \
    && chown -R agent:agent /home/agent/.claude \
        /home/agent/.codex /home/agent/codex-agent /home/agent/.cache \
    && mkdir -p /usr/local/lib/sautium/claude-agent/.claude \
    && echo '{}' > /usr/local/lib/sautium/claude-agent/.claude/settings.json
COPY node_user.py /usr/local/lib/sautium/node_user.py
ENTRYPOINT ["python3", "-I", "-S", "/usr/local/lib/sautium/node_user.py"]

# Bootstrap pip for the interpreter (built without ensurepip; the jammy
# python3-pip package would target the system python3.10 instead): pip's own
# wheel, which installs itself.
ARG PIP_WHEEL=pip-26.2.2-py3-none-any.whl
ARG PIP_URL=https://files.pythonhosted.org/packages/3f/06/3e4420302363fbb71be3c7f35ce042f54bfca330e3e66b3a2e3c4cca579f/pip-26.2.2-py3-none-any.whl
ARG PIP_SHA256=fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70
RUN curl -fsSLo /tmp/${PIP_WHEEL} ${PIP_URL} \
    && echo "${PIP_SHA256}  /tmp/${PIP_WHEEL}" | sha256sum -c - \
    && python${PYTHON_VERSION} /tmp/${PIP_WHEEL}/pip install --no-index /tmp/${PIP_WHEEL} \
    && rm /tmp/${PIP_WHEEL} \
    && python${PYTHON_VERSION} -m pip install setuptools==78.1.1 wheel==0.48.0

# Set working directory
WORKDIR /app

# Torch trio in its own layer, pinned to the verified GPU-working set and
# pulled from the cu130 index explicitly. PyPI's linux wheel is a different
# variant (no +cu130 local tag) — a plain `-r requirements.txt` install would
# silently swap the verified build; with the trio pre-installed, the
# `torch==2.12.0` pin in requirements-ml.txt is already satisfied and pip
# leaves it alone. Separate layer = requirements edits don't re-download
# multi-GB torch wheels.
RUN pip install --no-cache-dir \
    torch==2.12.0 torchvision==0.27.0 torchaudio==2.11.0 \
    --index-url https://download.pytorch.org/whl/cu130

# Copy requirements first for better Docker layer caching
COPY requirements.txt requirements-ml.txt ./

# Install Python dependencies: the node's packages and the model stack, in
# one resolution
RUN pip install --no-cache-dir -r requirements.txt -r requirements-ml.txt

# cutlet's Japanese dictionary + tokenizer config (Phase 0a transliteration).
# unidic-lite is sdist-only (no wheel) so it can't live in requirements.txt (the
# launcher installs that with --only-binary=:all:); install it here for full
# Japanese romanization. fugashi/MeCab also needs an mecabrc to exist. Where this
# is absent (launcher), transliterate._japanese degrades to anyascii, not a crash.
RUN pip install --no-cache-dir unidic-lite==1.0.8 && touch /usr/local/etc/mecabrc

# libtorrent for the DHT's peer discovery. Its wheels exist, so a failure
# here is a download's, and an image without it would be a node that
# silently finds no peers: the build fails instead.
RUN pip install --no-cache-dir "libtorrent>=2.0.15"

# PyNaCl for the peer-chat surface (E2E Box, mirrors the launcher's chat
# stack). Standalone late layer so it never busts the pip-install cache.
RUN pip install --no-cache-dir "PyNaCl>=1.6.2"

# deno: the sandboxed JS runtime yt-dlp solves YouTube's player challenges in
# — node is in the image too, but the solver executes YouTube's own JS, and
# deno gives it no permissions where node would give it ours. yt-dlp itself is
# not in the image: the node installs its stable build into its cache and
# keeps it current (streaming/ytdlp_release.py).
ARG DENO_VERSION=2.9.8
ARG DENO_SHA256=e890975bc2549807bbcc0b584ffafda72cc7c93349dd99c80483dd784f6c4609
RUN curl -fsSLo /tmp/deno.zip \
         https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/deno-x86_64-unknown-linux-gnu.zip \
    && echo "${DENO_SHA256}  /tmp/deno.zip" | sha256sum -c - \
    && python -c "import zipfile; zipfile.ZipFile('/tmp/deno.zip').extractall('/usr/local/bin')" \
    && chmod +x /usr/local/bin/deno && rm /tmp/deno.zip \
    && deno --version

# Parallel bzip2 — fast MusicBrainz dump decompression (mb_dump_load). Kept in a
# late, standalone layer so it never busts the expensive pip-install cache above.
RUN apt-get update && apt-get install -y lbzip2 \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# PostgreSQL 18 client — pg_dump / pg_restore for node backups (backup.py).
# jammy's postgresql-client is the 14 series, which refuses to dump an 18
# server ("server version mismatch"), so the tools come from PGDG. Same
# late standalone layer as lbzip2; PG_BIN pins the 18 binaries for the
# backend whatever pg_wrapper would pick.
# The repository's key is checked like any download (its fingerprint is
# B97B 0AFC AA1A 47F0 44F2 44A0 7FCC 7D46 ACCC 4CF8).
ARG PGDG_SIGNER_SHA256=0144068502a1eddd2a0280ede10ef607d1ec592ce819940991203941564e8e76
RUN apt-get update && apt-get install -y --no-install-recommends gnupg ca-certificates \
    && curl -fsSLo /tmp/pgdg.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc \
    && echo "${PGDG_SIGNER_SHA256}  /tmp/pgdg.asc" | sha256sum -c - \
    && gpg --dearmor -o /usr/share/keyrings/postgresql.gpg /tmp/pgdg.asc && rm /tmp/pgdg.asc \
    && echo "deb [signed-by=/usr/share/keyrings/postgresql.gpg] https://apt.postgresql.org/pub/repos/apt jammy-pgdg main" \
         > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update && apt-get install -y --no-install-recommends postgresql-client-18 \
    && apt-get clean && rm -rf /var/lib/apt/lists/*
ENV PG_BIN=/usr/lib/postgresql/18/bin

# The node reads no bytecode it cannot write (PI-NODE-2A). /app is the
# checkout's backend/, read-only to the node: a .pyc beside its sources — a
# host interpreter's, or one a node left before that mount — would be read
# for as long as its source keeps its mtime, an update included. Every
# interpreter of the image but node_user.py's (isolated, -I) keeps its cache
# under this prefix instead: the libraries' compiled here, root's, and the
# node's own modules compiled as they are imported, written nowhere. A
# library file that does not compile on 3.11 (torch ships 3.12 syntax among
# its tests) is one nothing imports.
ENV PYTHONPYCACHEPREFIX=/usr/local/lib/sautium/pycache
RUN python -c "import compileall, sys; [compileall.compile_dir(p, quiet=1, workers=0) for p in sys.path if p.startswith('/usr/') and p.endswith(('python3.11', 'site-packages'))]" \
    && test -d /usr/local/lib/sautium/pycache/usr/local/lib/python3.11/site-packages

# Copy application code
COPY . .


# Expose FastAPI port and DHT UDP port
EXPOSE 8000
EXPOSE 19001/udp

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# (a path of its own, whose access line the node leaves out of its log)
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -f http://127.0.0.1:${UVICORN_PORT:-8000}/healthz || exit 1

# Default command (can be overridden in docker-compose.yml)
CMD ["python", "entrypoint.py"]
