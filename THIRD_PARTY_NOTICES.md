# Third-party notices

Sautium itself is licensed under the PolyForm Noncommercial License 1.0.0
(`LICENSE`). It runs on, downloads at install time, or is designed to work
with the third-party components below. Each stays under its own licence;
this file lists them so the notices travel with the code.

Nothing here is modified or statically linked into Sautium: command-line
tools run as separate processes, Python packages are installed by `pip` on
the user's machine (in a published image, on the release's builder — below),
models are downloaded from Hugging Face on first use.

## Carried by the installers, or downloaded by the launcher

| Component | Source | Licence | Notes |
|---|---|---|---|
| CPython 3.12 (python-build-standalone) | github.com/astral-sh/python-build-standalone | PSF-2.0; statically linked components (OpenSSL, Tcl/Tk, libffi, SQLite, zlib, bzip2, xz) under their own licences, see the distribution's `LICENSE.txt` | the launcher's interpreter, carried by the macOS bundle and the Windows installer; on Windows a copy of its `pythonw.exe` runs as `Sautium.exe` with Sautium's icon and version strings, the PSF copyright notice retained |
| MinGit (Git for Windows) | github.com/git-for-windows/git | GPL-2.0-only | carried by the Windows installer; run as a separate process to clone and update the tree |
| git 2.56.1, Sautium's macOS build | git-scm.com (kernel.org's tarball), built unmodified by `scripts/macos-tools/build.sh`; published with its source as the GitHub release `macos-tools-<N>` | GPL-2.0-only | downloaded by the macOS app at its first start; run as a separate process to clone and update the tree |
| PostgreSQL | get.enterprisedb.com (the Windows zip; on macOS EDB's binaries for 18.7, cut to what Sautium runs and published per architecture as the release asset `macos-pg-<N>`) | PostgreSQL License; bundled libraries under their own: OpenSSL (Apache-2.0), ICU (Unicode-3.0), libxml2 and libxslt (MIT), zlib, lz4, zstd and libedit (BSD), krb5, libiconv (LGPL, an unmodified dynamic library; source at ftp.gnu.org/gnu/libiconv) | database server; EDB's licence files travel inside the archive |
| pgvector | github.com/andreiramani/pgvector_pgsql_windows (Windows); on macOS built from github.com/pgvector/pgvector v1.0.0 and carried in the same archive | PostgreSQL License | vector index extension |
| Python 3.12 (embeddable) | python.org | PSF-2.0 | the backend's interpreter on Windows |
| Microsoft Visual C++ v14 Redistributable (14.52) | download.visualstudio.microsoft.com, Microsoft's own `VC_redist.x64.exe` | Microsoft Software License Terms, Microsoft Visual C++ v14 Redistributable and Runtime (aka.ms/VCRedistLicense): install and use any number of copies; no redistribution | Windows; never carried by Sautium and never run: each node downloads the package from Microsoft and places `vcruntime140.dll`, `vcruntime140_1.dll`, `msvcp140.dll` and `msvcp140_atomic_wait.dll` beside the programs that import them — PostgreSQL's, the backend's Python, the launcher's (`desktop/vc_runtime.py`) |
| FFmpeg 9.0.2 ("essentials" build) | gyan.dev, from github.com/GyanD/codexffmpeg | GPL-3.0 (this build) | Windows; run as a separate process for decoding, slicing and transcoding; sources for the build are published by gyan.dev |
| FFmpeg 9.1 with libopus 1.6.1, Sautium's macOS build | ffmpeg.org and opus-codec.org tarballs, built unmodified by `scripts/macos-tools/build.sh` (no `--enable-gpl`, nothing nonfree; libopus linked statically); published with the sources and the configure line as the GitHub release `macos-tools-<N>` | FFmpeg LGPL-2.1-or-later; libopus BSD-3-Clause | macOS; run as a separate process for decoding, slicing and transcoding |
| fpcalc (Chromaprint 1.5.1), Chromaprint's own builds | acoustid.org/chromaprint, from github.com/acoustid/chromaprint releases | LGPL-2.1-or-later (with FFmpeg 4.4, LGPL, linked statically by Chromaprint's build) | run as a separate process; fingerprints are computed locally |
| Deno 2.9.8 | deno.com, from github.com/denoland/deno | MIT | JavaScript runtime for yt-dlp's player-challenge solver |
| Node.js 22 | nodejs.org | MIT (bundled components under their own licences, see its `LICENSE`) | runtime for the optional AI-agent CLIs |
| yt-dlp, its own build (with yt-dlp-ejs) | github.com/yt-dlp/yt-dlp, stable releases, checked against its release key | Unlicense; the build bundles GPL-3.0-or-later code, which makes the build GPL-3.0-or-later | the built-in YouTube provider: downloaded by the node, run as a separate process |
| PyTorch wheels | download.pytorch.org | BSD-3-Clause; a CUDA build pulls NVIDIA's runtime libraries (the `nvidia-*` wheels) under NVIDIA's licence | installed by pip |

The two selectable assistant agents: Claude Code CLI
(`@anthropic-ai/claude-code`, Anthropic's commercial terms) is never
redistributed: the launcher installs it when it is picked, an image built on
the user's machine installs it from the pinned lockfile in
`backend/agents/claude-code/`, and a node running a published image
downloads it from npm at that pinned version on first use and runs it only
after checking it against that lockfile. OpenAI Codex CLI (Apache-2.0) is
carried in the published CPU images' variants with the assistant, at the
version `backend/agents/codex/` pins, with its licence and notice at
`/opt/agents/codex/`. Its npm platform package carries Codex's own
programs (statically linked with musl 1.2.5, MIT), bubblewrap
(LGPL-2.0-or-later, built from the copy Codex's source tree vendors, with
libcap 2.75 and musl 1.2.5 linked in) and ripgrep 16.0.0 (MIT OR Unlicense,
with PCRE2 10.46 linked in, and musl 1.2.5 in its x86_64 build); the
images leave out its voice runtime (GStreamer, GLib and their kin), which
only Codex's interactive TUI starts.

Build tooling (not shipped): Inno Setup (Inno Setup License), rcedit (MIT,
edits the resources of the copied `pythonw.exe`).

## Docker images

`backend/Dockerfile` builds the CUDA image from `nvidia/cuda` (the CUDA
runtime image, NVIDIA's licence), `backend/Dockerfile.mac` the CPU image from
`ubuntu`: Ubuntu 22.04 packages — libsndfile (loaded by `soundfile`) among
them, each under its own licence —, ffmpeg and fpcalc built from source in
the images' own stages (below), CPython 3.11 built from python.org's source (PSF-2.0), the
Python packages of `backend/requirements*.txt` installed by pip,
`postgresql-client-18` from the PostgreSQL project's repository (PostgreSQL
License), and Node.js, the agent CLIs and Deno at pinned versions, as above.
The images' own stages (since 2026-12-20) build, unmodified, from upstream
tarballs pinned by SHA-256: **FFmpeg 9.1** (ffmpeg.org; LGPL-2.1-or-later, no
`--enable-gpl`, nothing nonfree) with **libopus 1.6.1** (opus-codec.org,
BSD-3-Clause) linked in — the macOS tools' build — as `ffmpeg` and
`ffprobe`; and **Chromaprint 1.5.1** (github.com/acoustid/chromaprint;
LGPL-2.1-or-later as a whole, its own code MIT) as `fpcalc`, with **FFmpeg
4.4.9** (LGPL-2.1-or-later), cut to a WAV reader, linked in statically. Each
is run as a separate process; their licence texts are at
`/usr/local/share/doc/ffmpeg/` and `/usr/local/share/doc/fpcalc/`.
The compose files run the database from `pgvector/pgvector` (PostgreSQL
License; the `0.8.7-pg18-bookworm` build, named by its digest), pulled from
Docker Hub.

**Built on the user's machine:** the CUDA image, and the CPU image wherever
Docker Desktop or a box builds it. Nothing of these is distributed by
Sautium.

**Published with a release:** the CPU image's four variants, for amd64 and
arm64, which a Linux node pulls by the digest its signed release names
(`desktop/release_images.json`). These images are distributed by Sautium.
Ubuntu's packages keep their copyright files under `/usr/share/doc/`, the
Python packages the licence files their wheels install; by variant, Node.js
carries its licence at `/usr/local/share/doc/node/LICENSE`, OpenAI Codex CLI
its licence and notice at `/opt/agents/codex/`, and Deno its licence at
`/usr/local/share/doc/deno/LICENSE.md` — each text laid in by the digest of
its upstream release. None carries Claude Code. Each image is published
with a list of every package in it with its version (Ubuntu's, with their
source packages; Python's; npm's; Node.js, Deno and CPython) and the sources
of its GPL and LGPL packages at those exact versions — Ubuntu's source
packages from the Ubuntu archive, and the Python packages' source
distributions from PyPI — and, for the libraries its Python packages' wheels
carry, each one's licence (the GCC runtime libraries libgomp, libgfortran and
libquadmath, libsndfile, libxcrypt, libkeyutils and the GNU C Library's
loader with the source of the very build carried, a distribution's source
package or the upstream release; the permissive ones with their licence
texts). The libsndfile that `soundfile`'s wheel carries (1.2.2) has six
libraries linked into it: mpg123 1.32.3 (LGPL-2.1) and LAME 3.100
(LGPL-2.0-or-later), whose sources go with libsndfile's own, and FLAC 1.4.3,
libogg 1.3.5, libvorbis 1.3.7 and Opus 1.4 (BSD-3-Clause, Xiph.Org
Foundation), whose licence texts go with the image. FFmpeg's and
Chromaprint's release tarballs, at the versions the image's stages built,
go with it too. The Codex CLI's
bubblewrap goes with its source, the Codex release's tag tarball, and the
permissive programs of that package with their licence texts. All of this is one
artifact in the same registry repository as the image, tagged
`<variant>-<key>-sources`, its digest named beside the image's in
`desktop/release_images.json` (`sources`): the list at its `/packages.json`,
Ubuntu's sources under `/ubuntu/`, PyPI's under `/pypi/`, the wheels' and
the npm packages' libraries' sources and texts and FFmpeg's and
Chromaprint's tarballs under `/bundled/`. Each image says so itself:
`/usr/local/share/doc/sautium/NOTICE` names where every component's licence
lies in the image and the reference of its sources artifact, and
`/usr/local/share/doc/sautium/licences/` holds the licence texts of the
libraries inside the wheels whose wheels do not bring them, and of the
Codex CLI's programs and the permissive libraries its package carries.

## Carried in the tree (Web UI)

The exceptions to "nothing is vendored": a single-file JavaScript library and
the two typefaces, which the browser loads as they are from the node — the
Web UI has no build step, and asks no font service for its type.

| Component | Source | Licence | Notes |
|---|---|---|---|
| TweetNaCl.js 1.0.3 (`nacl-fast.min.js`) | github.com/dchest/tweetnacl-js | Unlicense (public domain) | `backend/static/vendor/nacl-fast.min.js`, unmodified (SHA-256 `3ec535c0…a5131` matches the npm release); the browser side of the boxed credential exchange — X25519 + XSalsa20-Poly1305, Ed25519 verification |
| Inter Tight, as packaged by fontsource 5.3.0 (`@fontsource/inter-tight`) | github.com/rsms/inter-tight | OFL-1.1 | `backend/static/fonts/inter-tight-*.woff2`, unmodified: weights 400–700, the Latin, Latin Extended and Cyrillic subsets; the licence beside them (`LICENSE-inter-tight.txt`) |
| JetBrains Mono, as packaged by fontsource 5.3.0 (`@fontsource/jetbrains-mono`) | github.com/JetBrains/JetBrainsMono | OFL-1.1 | `backend/static/fonts/jetbrains-mono-*.woff2`, unmodified: weights 400–600, the same subsets; the licence beside them (`LICENSE-jetbrains-mono.txt`) |

## Carried in the tree (data)

Word lists a feature reads at run time, made by a script that says how
(`scripts/make_password_lists.py`) and loaded only under the digests the
code pins.

| Data | Source | Licence | Notes |
|---|---|---|---|
| EFF's long diceware word list (`eff_large_wordlist.txt`, 7,776 words) | Electronic Frontier Foundation, https://www.eff.org/deeplinks/2016/07/new-wordlists-random-passphrases | CC BY (https://www.eff.org/copyright) | `desktop/password_lists/`, unmodified (SHA-256 `addd3553…b903e`); the phrase a new password is offered, and the price of its words in the estimate |
| Famous phrases (`phrases.txt`): titles of the most linked works, and the slogans, mottos, proverbs and quotations with an item of their own, in their original form | Wikidata, through QLever's index | CC0 (https://www.wikidata.org/wiki/Wikidata:Licensing) | `desktop/password_lists/`; folded to lower case, phrases of two words or more; one of the lists the password estimate tries |

## Screenshots

The README's frames (`docs/screenshots/`) were taken on a demo library of
albums released under Creative Commons Attribution licences, their cover art
under the same terms. The covers below appear in the frames, reduced and
cropped by the app's layout; no audio or cover file is in the tree. The years
are the albums' own, as their files' tags give them.

| Album | Artist | Licence (music and cover) | Source |
|---|---|---|---|
| The Politics of Desire (2008; the 2011 remaster, FLAC) | Revolution Void (Jonah Dempcy) | CC BY 3.0 (https://creativecommons.org/licenses/by/3.0/); © Jonah Dempcy / Revolution Void Records / Cheshire; the cover's design source material by ex novo, used under a Creative Commons Attribution licence (per the album's liner notes) | https://archive.org/details/RevolutionVoid-ThePoliticsOfDesire |
| Untold stories of a dying moon (2012) | Zero-project | CC BY 3.0 (https://creativecommons.org/licenses/by/3.0/) | https://archive.org/details/jamendo-104742 |
| Piano Paintings (2008) | Lena Selyanina | CC BY 3.0 (https://creativecommons.org/licenses/by/3.0/) | https://archive.org/details/jamendo-045611 |
| Chronicles III (2010) | Mattias Westlund | CC BY 3.0 (https://creativecommons.org/licenses/by/3.0/) | https://archive.org/details/jamendo-070932 |
| Tunguska Chillout Grooves vol. 1 (2008) | Tunguska Electronic Music Society | CC BY 3.0 (https://creativecommons.org/licenses/by/3.0/) | https://archive.org/details/jamendo-035205 |
| All or nothing (2009) | Distemper | CC BY 3.0 (https://creativecommons.org/licenses/by/3.0/) | https://archive.org/details/jamendo-077244 |
| GUITAR SOLO (2010) | Ventzislav Dikov | CC BY 2.5 Bulgaria (https://creativecommons.org/licenses/by/2.5/bg/) | https://archive.org/details/jamendo-082304 |

The `jamendo-*` items are the Internet Archive's mirror of Jamendo, whose
`License.txt` gives each track's licence and the cover's (`artwork`) apart.

## Models (downloaded from Hugging Face on first use)

| Model | Licence | Use |
|---|---|---|
| `laion/clap-htsat-unfused` | Apache-2.0 | audio embeddings |
| `BAAI/bge-m3` | MIT | multilingual text embeddings |
| `google/madlad400-3b-mt`, as the prebuilt CTranslate2 int8 conversion `Nextcloud-AI/madlad400-3b-mt-ct2-int8` (pinned revision; converted locally from the Google source, at its pinned revision, only when that repository is gone) | Apache-2.0 | query translation |
| `MIT/ast-finetuned-audioset-10-10-0.4593` | BSD-3-Clause | instrument tagging |
| PaSST weights via `hear21passt` | Apache-2.0 | instrument tagging |

## Python packages

### Launcher (`desktop/requirements.txt`, installed by pip into the carried interpreter)

customtkinter (MIT) · pystray (LGPL-3.0) · Pillow (MIT-CMU) · qrcode (BSD) ·
psutil (BSD-3-Clause) · psycopg2-binary (LGPL with exceptions) · cryptography
(Apache-2.0 OR BSD-3-Clause) · aiohttp (Apache-2.0 AND MIT) · Brotli (MIT) ·
libtorrent (BSD) · argon2-cffi (MIT) · PyNaCl (Apache-2.0) · miniupnpc
(BSD-3-Clause, the UPnP port mapping) · zxcvbn (MIT, the password estimate) ·
truststore (MIT, HTTPS verified by the operating system's own trust) · certifi (MPL-2.0).

pystray and psycopg2-binary are LGPL. They are installed by pip on the
user's machine as separate, replaceable modules (not statically linked);
their sources are at https://github.com/moses-palmer/pystray and
https://github.com/psycopg/psycopg2.

### Backend (`backend/requirements.txt` and the model stack `backend/requirements-ml.txt`, installed by pip on the user's machine)

fastapi (MIT) · starlette (BSD-3-Clause) · uvicorn (BSD-3-Clause) · h11 (MIT) ·
anyio (MIT) · pydantic, pydantic-settings (MIT) ·
SQLAlchemy (MIT) · psycopg2-binary (LGPL with exceptions) · pgvector (MIT) ·
mutagen (GPL-2.0-or-later) · soundfile (BSD-3-Clause) · audioread (MIT) ·
sounddevice (MIT) · async-upnp-client (Apache-2.0) · defusedxml (PSF-2.0) · Pillow (MIT-CMU) ·
imagehash (BSD-2-Clause) · torch, torchvision, torchaudio (BSD-3-Clause) ·
transformers (Apache-2.0) · sentence-transformers (Apache-2.0) · hear21passt
(Apache-2.0) · librosa (ISC) · threadpoolctl (BSD-3-Clause; librosa's, through scikit-learn) · ctranslate2 (MIT) · anthropic (MIT) · openai
(Apache-2.0) · mcp (MIT) ·
argon2-cffi (MIT) · PyNaCl (Apache-2.0) · zxcvbn (MIT) · cryptography (Apache-2.0 OR BSD-3-Clause) · python-dotenv
(BSD-3-Clause) · psutil (BSD-3-Clause) · click (BSD-3-Clause) · tqdm (MPL-2.0
AND MIT) · numpy (BSD-3-Clause) · tzdata (Apache-2.0) · scipy
(BSD-3-Clause) · httpx (BSD-3-Clause) · zstandard (BSD-3-Clause) · requests (Apache-2.0) ·
miniupnpc (BSD-3-Clause, the UPnP port mapping of a host-networked node) ·
urllib3 (MIT) · certifi (MPL-2.0) · truststore (MIT) · aiohttp
(Apache-2.0 AND MIT) · Brotli (MIT) · qrcode (BSD-3-Clause) · python-json-logger (BSD-2-Clause) · pytest (MIT) ·
pytest-asyncio (Apache-2.0) · anyascii (ISC) · pypinyin
(MIT) · cutlet (MIT) · fugashi (MIT AND BSD-3-Clause, with MeCab) · koroman
(MIT). Installed by the Docker image outside the requirements files: libtorrent
(BSD; the launcher's too, above) and, in the image only, unidic-lite (MIT; it
carries the UniDic dictionary, used under the BSD-3-Clause of its three
licences).

mutagen is GPL-2.0-or-later. Sautium imports it for tag reading. The desktop
app's installers do not carry it: pip installs it on the user's machine. The
published node images do (Docker images, above), and its source lies beside
them there. Source: https://github.com/quodlibet/mutagen.

## Formats and methods

- **Chromaprint's compressed fingerprint** (the Chromaprint project,
  acoustid.org/chromaprint) — `desktop/p2p/material.py` decodes the
  fingerprints fpcalc prints, to tell whether two prints of one track are
  one material. The decoder is Sautium's own, written from the format; no
  Chromaprint code is included.
- **AcoustID's fingerprint alignment** (the AcoustID project, acoustid.org)
  — the same module aligns two prints after AcoustID's method: offsets
  voted for by items whose top 14 bits agree, within 80 items of each other,
  and the bit error rate at the winning offset. Written from the method; no
  AcoustID code is included.
- **Key profiles** — the 24 numbers a track's key is told by
  (`backend/audio_analysis.py`) are those Joshua Albrecht and Daniel Shanahan
  published in "The Use of Large Corpora to Train a New Type of Key-Finding
  Algorithm: An Improved Treatment of the Minor Mode", Music Perception 31(1),
  2013. No code or corpus of theirs is included.

## Services and data

- **Last.fm** — metadata enrichment, scrobbling and, since 2026-09-24, the
  import of the owner's own listening history (`user.getRecentTracks`, its
  newest listens up to the bound the Worker names — 5 000 since 2026-12-10)
  through the Last.fm API, under Last.fm's API terms of service. Since
  2026-12-10 (LASTFM-WORKER-1) no key ships: every node asks the project's
  own Last.fm Worker (below), which holds the application's key, counts and
  paces every call for the whole network, keeps Last.fm's catalogue answers
  — without images — up to 30 days, and signs a scrobble only for the asking
  node's own session; scrobbling still needs the person's own authorisation.
  Imported scrobbles wait as raw strings only until they are placed on a
  canonical track (clause 4.3.4: a small, temporary portion), and leave the
  node in nothing but the owner's own backup. What the API answers stays on
  the node that asked: it is not part of the P2P protocol, the share export
  or the seed bundle. Clause 2.5 of those terms is honoured in the UI: the
  Artist and Genre screens end with a `powered by AudioScrobbler and
  Last.fm` credit linking back to that artist's or tag's own Last.fm page
  (its logo is a Mark that needs Last.fm's approval, so the words stand as
  text), the bios keep their licence notices under the text, and the
  connected account in Profile links to its `last.fm/user/<name>` page.
  Clause 3 limits the data to non-commercial use, which is where Sautium's
  own licence already sits.
- **ListenBrainz** (MetaBrainz Foundation) — listening statistics, and the
  person's own account. The project makes per-recording and per-artist listen
  counts of the public statistics dump
  (`data.metabrainz.org/pub/musicbrainz/listenbrainz/fullexport/`, CC0) by
  summing the users' top-1000 lists (`scripts/lb-tables.py`), and publishes
  them, CC0 too, with a notice of their source inside, as an asset of its own
  GitHub releases: a node that opts in downloads that (until 2026-12-27 each
  such node took the dump itself). Being CC0, the counts are also
  redistributed between Sautium nodes as signed per-artist slices. No API
  key, no account; the popularity API is not used (its answers include the
  non-commercial MLHD+ dataset). Credited on the Artist and Genre screens
  (`listening statistics from ListenBrainz`) wherever its counts ranked
  something. Since 2026-12-05 a person may also connect their own
  ListenBrainz account by its user token, through the ListenBrainz API: the
  node reads that account's listens — the whole history once through the
  export API, as ListenBrainz asks clients to, later listens from
  `/1/user/{name}/listens` — and, with the person's switch, submits what is
  played here (`/1/submit-listens`, naming Sautium as the player and the
  submitting client). One call a second, ListenBrainz's rate-limit headers
  honoured, the project's contact `User-Agent`. What is read stays on the
  node that asked, as the Last.fm history does; the Profile row and the
  generated Listening-history cards link to the account's
  `listenbrainz.org/user/<name>` page.
- **MusicBrainz** — metadata and the optional local database dump (data under
  CC0 / CC BY-NC-SA as published by MetaBrainz); API use follows the
  MusicBrainz rate and user-agent rules. Two pieces of its CC0 core data ship
  in the tree (since 2026-11-19): the names of its labels of type Rights
  Society, with their aliases (`backend/rights_societies/rights_societies.json`,
  from the 2026-11-11 dump), and the rows of fourteen releases the tests load
  (`tests/fixtures/canon_classical/mb.json`). Beside them, the tags of one file of
  Musopen's Kickstarter recording of Beethoven's *Eroica*, which Musopen released
  into the public domain (`tests/fixtures/canon_classical/anchor_musopen.json`,
  its licence page named there; no audio). The list of MusicBrainz's
  special-purpose artists in `backend/canon/positional.py` is the one
  musicbrainz-server's `Constants.pm` holds (`SPECIAL_ARTIST_GIDS`). The
  English names of 29 of its languages, by their ids
  (`backend/artist_kin.py`, `LANGUAGE_NAMES`; since 2026-12-09), are its CC0
  core data's. Since 2026-12-27 a node loads the dump from the project's own
  mirror (`worker/mirror.js`), MetaBrainz's server behind it: two of
  MetaBrainz's archives, unmodified and free of charge, `mbdump.tar.bz2` (CC0
  1.0) and `mbdump-derived.tar.bz2` (annotations, ratings and tags: CC
  BY-NC-SA 3.0 US), each with its licence inside as `COPYING` and named beside
  it (`/musicbrainz/NOTICE`), and MetaBrainz's `SHA256SUMS` with its signature.
  The public key of that signature is in `backend/metabrainz_key.py`. The
  mirror is not connected with the MetaBrainz Foundation or endorsed by it.
- **Cover Art Archive** — album art, fetched by the node and served to its
  clients from there.
- **Wikidata and Wikimedia Commons** — artist photos (since 2026-12-22).
  Which file is an artist's picture is Wikidata's (CC0); each picture is its
  author's, under the licence its page on Commons names: the public domain,
  CC0, CC BY or CC BY-SA, no other. A node fetches a picture when a page first
  shows the artist and keeps it; the author, the licence and the crop are said
  on the artist's page and in Library › Picture credits. No picture is in this
  repository or in the list a release names (`backend/commons_list.json`).
  Until then the photos came from the Deezer public API.
- **LRCLIB** — plain and synced lyrics, asked for a track as it is played or
  opened (for the whole library only at the owner's switch), under LRCLIB's
  API terms: an identifying User-Agent, its pace and its `Retry-After`.
  Genius was a fallback until 2026-12-11, when it left the code: its terms
  forbid the scraping its lyrics came by.
- **YouTube** — the built-in demo channel through yt-dlp: a track plays in
  full at most once, after which it does not stream again; the matched
  video's thumbnail stands in for a cover Cover Art Archive lacks.
  A terms-of-service matter for the user, not anti-circumvention.
- **Cloudflare Workers** — the project's verification/notary service
  (`worker/verify.js`), since 2026-12-10 its Last.fm Worker
  (`worker/lastfm.js`) and, since 2026-12-27, its mirror of the MusicBrainz
  dump (`worker/mirror.js`), all operated by the maintainer, Cloudflare
  processing what passes through them as his processor; **Resend** delivers
  the mails the notary sends (verification codes, invites).
- **HQPlayer** (Signalyst) — a separate commercial product the node drives
  over its network control protocol and finds by its discovery datagram;
  nothing of the program is shipped. The HQPlayer atlas's data file
  (`backend/hqp_atlas.json`, Sautium's measurements under CC BY 4.0) carries
  quotations of Signalyst's manual and release notes, attributed per source,
  and of Roon Community posts under CC BY-NC-SA 3.0, each with its licence
  (`docs/HQPLAYER_INTEGRATION.md` § The atlas).
- **spinorama.org** — loudspeaker measurements (CEA-2034 aggregates) for the
  gear registry, fetched as `metadata.json` when the owner refreshes it;
  **AutoEq** — headphone measurements, imported from a clone the owner
  mounts. Neither is redistributed.
