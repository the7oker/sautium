# Releasing Sautium

An installed launcher takes **releases**, never the tip of a branch. A release
is a signed annotated tag `v<major>.<minor>.<patch>` on a commit of `main`. A
push to `main` reaches nobody until a release key signs a tag on it. This page
is the maintainer's procedure. `scripts/release.py` runs the checks; the code
it relies on is `desktop/release_verify.py` and `desktop/updater.py`.

## What a launcher accepts

- **The signature.** An SSH signature (SSHSIG, namespace `git`) over the tag
  object, made by `git tag -s` with `gpg.format=ssh`. The launcher verifies it
  in its own Python, with `cryptography`, not with `git verify-tag`: the
  Windows installer's MinGit has no `ssh-keygen`.
- **Two key types, and nothing else:**
  - `ssh-ed25519`;
  - `sk-ssh-ed25519@openssh.com`, a FIDO2 key on a security key. Its signature
    counts only if the authenticator says it was touched **and** its PIN was
    entered (the user-presence and user-verification flags, `0x05`). A touch
    alone is refused.

  RSA, ECDSA and certificates are refused.
- **The keys.** They come from `desktop/release_signers`, in git's
  allowed-signers format: `principal namespaces="git" <type> <key> [comment]`,
  one line per key. `namespaces=` may name several, comma-separated: the daily
  key's line says `namespaces="git,sautium-file"`, because it also signs the
  installers' checksums (below). A tag counts only under `git`. A line with any
  other option, or one that does not parse, is refused alone and the refusal
  is logged.
- **Whose list: the chain.** The launcher walks the releases above the one it
  runs, oldest version first. Each release is verified against the list of
  the release before it on that walk: the installed tree's own list
  (`git show HEAD:desktop/release_signers`) for the first step, then the list
  each release it reached carries. A release is never verified against its
  own list. What it offers is the highest release so reached that the
  installed list verifies as well. A first install walks from the installer's
  own release, with the list in its payload.
- **What a rotation does.** A release may change the list. A key it drops can
  sign nothing above it, for every launcher, also one still below it. Such a
  launcher takes the rotating release first, and the releases signed by the
  new key at its next check: two updates, by design.
- **The name.** The tag object's own `tag` header must equal the name it was
  fetched under, and the version compared is that name. A signed `v0.2.0`
  pushed as `v9.9.9` is refused.
- **The history.** Each release on the walk must descend from the release
  before it, the first from HEAD. The offer shows as "Sautium \<version\>". A
  version below the installed one is never taken. The installed release is the
  highest release HEAD contains whose tree states its version
  (`desktop/build_common.py`), never above the version HEAD's own tree states:
  a signed tag on an older commit of HEAD's, under a higher name, is no
  installed release and hides nothing from the walk.
- **A fork.** Two signed releases that continue the same release, neither
  descending from the other, are a fork. The launcher cannot tell which one is
  yours, because a thief may give theirs any version, a lower one too. So it
  takes nothing above the release they both continue, and the dialog names
  the two. Deleting the tag that is not yours from origin ends it. With the tag
  ruleset below, a deletion is refused to everyone: switch the ruleset to
  Disabled, delete the tag, switch it back to Active. Changing a ruleset needs
  the repository's admin, which a leaked push token does not carry.
  A first install meets the same rule from the installer's own release: an
  installer older than a rewritten history, or one that meets a fork, installs
  none and starts from its bundled copy. So does one that cannot reach GitHub.
  The copy becomes a checkout of the installer's own release at the launcher's
  first check that finds that release on origin (since 2026-12-26,
  `updater._adopt_copy`); after a rewrite origin has it no more, and only a
  newer installer moves the copy. Build new installers after a rewrite.
- **A rewrite.** A newer signed release that does not descend from HEAD (a
  rewritten history) is refused. The dialog says that reinstalling moves to
  it, and nothing is purged.
- **A move that is cut** (since 2026-12-23, INSTALL-1). The move of the tree is
  written down in `.git/sautium-move` before it begins and struck off once it
  is whole. One the power, a kill or git's own time cut is finished by whoever
  comes next (the updater, the launcher's start, an installer's bootstrap), or
  undone where it cannot be finished, with what is already fetched
  (`updater.settle`); the tree's own edits are set aside as at any update. A
  first checkout laid over the bundled copy ends, cut or not, with the copy's
  files the release has not removed from the folders an installer carries.
  Where neither works nothing starts, and the window says so with Try Again.
  An installed bootstrap gains this with a newer installer only. Under one
  from before 0.3.20 a cut that leaves a new `launcher.py` without a module it
  needs is mended by the release's own `desktop/__main__.py` since 0.3.22
  (`back_to_one_version`), which git lays before it: the files go back to the
  version HEAD names, and that launcher goes on from there.
- **The floor.** `v0.1.0` and `v0.1.1` are lightweight and unsigned, made
  before releases were signed. Nothing at or below `0.1.1` is ever a release.

The first signed release is `v0.2.0` (2026-11-15). Launchers older than it
followed `origin/main`, reached this code that way, and from then on take
signed tags only.

A developer's working tree runs the same updater. If it carries commits of its
own, no release descends from it, so it is never moved. A tracked file edited
by hand stops the update as well. A Docker node has no updater of its own:
on Linux (`docker-compose.pi.yml`) the host agent (`scripts/host_agent.py`,
since 2026-11-15) moves it to a signed release through the same chain walk
(`updater.survey_fetched`). Since 2026-11-19 it is asked from the Web UI
(More › This machine › Sautium since 2026-12-08, More › Profile until then:
"Check for updates", "Update to …") or by
`./sautium update`, and the node asks it for a check itself at its start and
once a day. Since 2026-11-30 the image it runs on comes from the release
too: `desktop/release_images.json` of the signed tree names one image per
install variant (`SAUTIUM_IMAGE_*` in `.env`) by digest, and the agent pulls
that digest, takes the image only when it carries it, and builds from the
tree instead — as it did before — where the release names none for the
install or no registry serves it. The registry is asked for bytes and never
believed about them. A machine that cannot build (under 2.5 GB of memory)
takes the releases it can pull.

## The keys

Two keys, in two roles. Their lines in `desktop/release_signers`:

    release namespaces="git,sautium-file" sk-ssh-ed25519@openssh.com AAAAGnNrLXNzaC1lZDI1NTE5QG9wZW5zc2guY29tAAAAINFPSGUPTG3nUxaoM63ZGdZq/mwg4XMbkS8AEaXhD1wiAAAAE3NzaDpzYXV0aXVtLXJlbGVhc2U= sautium release (yubikey)
    recovery namespaces="git" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEAYdqHtNHo79nrVNGQMz5Irv3K5MUV8nkXn+tHc0zfJ sautium release recovery


- **The daily key** signs every release. It is a FIDO2 key resident on a
  security key, made with `verify-required`, so every signature needs a touch
  and the PIN:

      ssh-keygen -t ed25519-sk -O resident -O verify-required -O application=ssh:sautium-release -C "sautium release"

- **The recovery key** is a plain `ssh-ed25519` key with a passphrase, kept
  offline. It signs only a release that changes the list, for example one that
  names a new daily key after the old one is lost. Its line allows `git`
  alone: it never signs the checksums.

Each key has one line in `desktop/release_signers`. The line goes in through
an ordinary commit, which review sees.

## One-time setup

Set this up on the machine you sign on, inside the checkout you tag from.
Every variant ends with the same check:

    python scripts/release.py selftest

The self-test signs a scratch file the way `git tag -s` would, under the
throwaway namespace `sautium-test`. It then verifies the result with the
launcher's own verifier against the checkout's list. If a security key answers
without its PIN, the self-test fails, just as a launcher would refuse the
release. The script needs a Python with `cryptography`, for example the
checkout's `.venv`.

### Windows: signing from WSL through Windows' own OpenSSH

On Windows, the security key is reached by Windows' own OpenSSH
(`C:\Windows\System32\OpenSSH\ssh-keygen.exe`) through Windows Hello. WSL's
`ssh-keygen` and Git for Windows' cannot reach it without extra setup. This
path keeps git, the checkout and the push in WSL. Signing goes to Windows'
`ssh-keygen.exe` through `scripts/ssh-keygen-windows.sh`, which converts the
paths.

1. Download the key handle into your Windows profile, from PowerShell:

       cd $env:USERPROFILE\.ssh
       ssh-keygen -K

   `-K` downloads every resident key on the security key. Find yours by
   fingerprint:

       ssh-keygen -lf id_ed25519_sk_rk_sautium-release.pub

   The handle must stay in the Windows profile. Windows' OpenSSH refuses a key
   file whose permissions it cannot read as private, and files under
   `\\wsl.localhost` are such files.
2. In the checkout, under WSL:

       git config gpg.format ssh
       git config user.signingkey /mnt/c/Users/<you>/.ssh/id_ed25519_sk_rk_sautium-release
       git config gpg.ssh.program "$PWD/scripts/ssh-keygen-windows.sh"
       git config gpg.ssh.allowedSignersFile "$PWD/desktop/release_signers"

3. Run `python scripts/release.py selftest`. The Windows Security dialog asks
   for the security key: touch it and enter its PIN.

The other way is Git for Windows in a Windows checkout:
`git config gpg.ssh.program C:/Windows/System32/OpenSSH/ssh-keygen.exe`, with
the key path in its Windows form and a Windows Python with `cryptography`.

**Windows Hello issues in Win32-OpenSSH**, both open as of 2026-11:

- [#2408](https://github.com/PowerShell/Win32-OpenSSH/issues/2408): since
  Windows 11 25H2, using an `-sk` key may get a dialog that offers a phone or
  a security key instead of Windows Hello. Stale `ssh:` passkeys are one known
  cause. Delete them in Settings › Accounts › Passkeys (or in Yubico
  Authenticator › Passkeys) and try again.
- [#2413](https://github.com/PowerShell/Win32-OpenSSH/issues/2413): creating
  an `ed25519-sk` key through Windows Hello may ask to insert a security key
  and never ask for a PIN.

In both cases, the self-test is the check. A key made without
`verify-required` signs with a touch alone, and the launcher refuses it.

**Windows never overwrites a resident key.** Each
`ssh-keygen -t ed25519-sk -O resident` made through Windows Hello adds a new
credential, even after "Overwrite key in token? y". Two `ssh:sautium-release`
entries can then sit side by side. When you rotate or replace the key:

- delete the old entry in Yubico Authenticator › Passkeys;
- tell same-named keys apart by fingerprint (`ssh-keygen -K` downloads all of
  them).

### macOS: Homebrew's OpenSSH

The `ssh-keygen` that ships with macOS cannot drive a FIDO2 key. Homebrew's
can:

    brew install openssh
    cd ~/.ssh && /opt/homebrew/bin/ssh-keygen -K      # the security key's PIN
    git config gpg.format ssh
    git config user.signingkey ~/.ssh/id_ed25519_sk_rk_sautium-release
    git config gpg.ssh.program /opt/homebrew/bin/ssh-keygen
    git config gpg.ssh.allowedSignersFile "$PWD/desktop/release_signers"
    python3 scripts/release.py selftest

On an Intel Mac, Homebrew lives under `/usr/local`.

### Linux or WSL: the system's OpenSSH

This variant suits a software key, such as the recovery key, or a security key
the Linux side can reach (on WSL that needs `usbipd`):

    git config gpg.format ssh
    git config user.signingkey ~/.ssh/<key>
    git config --unset gpg.ssh.program                 # ssh-keygen from PATH
    git config gpg.ssh.allowedSignersFile "$PWD/desktop/release_signers"
    python3 scripts/release.py selftest

## Each release

1. Set `VERSION` in `desktop/build_common.py` to the new version, then commit
   and push `main`. The script refuses a tag whose tree states another
   version, because the installers are named after it. A requirements file
   changed since the last release needs its package locks made again first
   (below, "The package locks"): `tests/test_locks.py` fails on a lock older
   than its files.

   The offline databases' sizes are measured again when the date in
   `desktop/dump_sizes.py` is older than three months, on a node that holds
   both, and corrected there and in the texts `tests/test_dump_sizes.py`
   names:

       SELECT left(relname, 2) AS dump,
              round(sum(pg_total_relation_size(oid)) / 1e9, 2) AS tables,
              round(max(pg_table_size(oid)) / 1e9, 2) AS twice,
              max(reltuples::bigint) FILTER (WHERE relname = 'mb_release_group') AS albums,
              max(reltuples::bigint) FILTER (WHERE relname = 'mb_recording') AS recordings,
              max(reltuples::bigint) FILTER (WHERE relname = 'mb_artist') AS artists
         FROM pg_class
        WHERE relkind = 'r' AND (relname LIKE 'mb\_%' OR relname LIKE 'lb\_%')
        GROUP BY 1;

   The MusicBrainz archives' size is the mirror's listing's, the spool's the
   load's own log lines ("spooled …"). ListenBrainz's archive is the `size` in
   `desktop/lb_tables.json`, and its two tables are both built beside the old
   ones, so its `twice` is its `tables`.

   `python3 scripts/lb-tables.py look` says whether ListenBrainz has new
   numbers. Its last line begins with MAKE when a package is due (below, "The
   listening statistics").
2. The agent CLIs the release carries (`backend/agents/`):

       python scripts/agent_pins.py check

   It computes each CLI's candidate: the newest plain release at least a week
   old with a newer one after it, no deprecation or withdrawal on it or above
   it, no advisory against it, every platform package present — for Claude
   Code no newer than Anthropic's `stable` dist-tag. `current`: nothing to do.
   `routine` or `hurry` (an advisory covers the pin): the release waits for
   the bump slice (AGENT-BUMP: `notes`, the reading, `bump --verify`, the
   agent tests in the lab — `tests/test_agent_tools.py` whole, its hostile
   homes among them, so a file a candidate newly reads fails the bump; a
   lockfile's move runs the whole suite under `--changed`), merged with its
   reading in the commit body. A Codex bump also reads the new platform
   packages' native files into `scripts/bundled_libraries.json` (Codex's own
   programs', bubblewrap's and ripgrep's builds by their SHA-256, bubblewrap's
   source the new tag's
   tarball): `tests/test_image_sources.py` holds the Codex rows to the pinned
   tag, and an unread file stops `images build` by name.
   `held`: read the vendor's message the script prints before deciding.
3. The node's images (below, "The node's images"):

       python scripts/release.py images check

   Nothing to do when it says the images are this tree's. When the key moved,
   build and publish them, and commit the file it writes with the version's
   commit:

       python scripts/release.py images build

4. Sign the tag:

       python scripts/release.py tag <version>          # e.g. 0.2.0

   The script checks that:
   - the commit is your checkout's HEAD (unless `--commit` names another) and
     is on `origin/main`. It is never origin's tip by default, because the tip
     is exactly what a push nobody intended controls;
   - the version is new and above the last signed release;
   - the tree's `desktop/release_signers` parses whole and holds a key for
     `git`, since it is the list the next release is verified against;
   - the commit descends from the last signed release, and the chain does not
     fork;
   - the key `user.signingkey` names is on the last release's list **and** on
     the tree's own list. A release whose own list drops its signer leaves
     every installer built from it unable to verify anything. Both checks run
     before the signature, so a refusal costs no touch;
   - the images `desktop/release_images.json` names are this tree's own, and
     each named digest answers an anonymous request with both architectures
     and the labels and sizes the file states, from a registry reached over
     HTTPS; each image says it carries no Claude Code, and its sources
     answer beside it. `--no-images` signs a release that names none — a tree with no
     list, a list whose key is another tree's, or one with no entries: its
     boxes build, and a board that cannot build does not take it. It refuses
     a list that still names this tree's images.

   It prints the commits the release carries since the last one. If the key
   list changes in this release, it prints the new keys with their
   fingerprints and stops until you run it again with `--list-change`. The
   floor counts as a change when the list differs from the first one `main`
   carried.

   It then runs `git tag -s` (touch and PIN) and verifies the tag with the
   launcher's own verifier against the last signed release's list and against
   its own. It runs `git verify-tag` too. If any check refuses, the tag is
   deleted again. **It never pushes.**
5. Push the tag with the command it prints:

       git push origin refs/tags/v<version>

6. Build the installers from the tag: `git worktree add --detach <dir>
   v<version>`, then `desktop/build_windows.py` and `desktop/build_macos.py`
   in it.
7. Publish them with `scripts/release-publish.sh --tree <dir> <installers>`.
   It stops unless origin's `v<version>` is a signed release launchers take,
   on the very commit the installers were built from. Creating a GitHub
   release for a tag origin does not have makes GitHub create a lightweight,
   unsigned tag of that name, and the name is then taken for good. It signs
   `SHA256SUMS.txt` with the daily key (a second touch and PIN, below) and
   uploads `SHA256SUMS.txt.sig` beside it.

`python scripts/release.py verify <version>` says at any time whether origin's
tag is in the release chain. The script walks the chain with the launcher's
own code (`desktop/updater.py`, `walk_chain`), so it never accepts a release
launchers refuse, nor the reverse. Each release in the chain is signed by a
key on the list of the release before it and descends from it, and nothing
above a fork is in it. The chain starts at the floor, the first signed release
(or the last new root, below). `tag` records the floor it makes in the
checkout's git configuration (`sautium.releaseFloor`). From then on that
record is the root, and no push can reshape it (a merge whose first parent is
a history of the pusher's own, for example). A checkout without the record,
such as an auditor's clone, derives the root from the first key list on
`origin/main`'s first-parent line, and says so.

## The node's images

A Linux Docker node runs its code from the checkout; its image is only what
that code runs on — the interpreter, the packages, the tools. Each release
names that image by digest in `desktop/release_images.json`, one multi-arch
index (amd64 and arm64) for each of the four variants the console setup
makes, so a box downloads what its release names instead of compiling it.

**No release names an image yet** (2026-12-05: v0.3.4's
`desktop/release_images.json` has `"images": {}`): every box builds its image
from the tree, and the setup and the host agent say so.

- **The key.** The file lists the image's inputs (`backend/Dockerfile.mac`
  and what its `COPY` lines take) and states a key over them at the commit
  the images were built from. A release whose inputs moved since then names
  no image: `tag` refuses it, and a box that met one would build. Most
  releases move no input, keep the file, and cost a box no download.
- **The registry is trusted for availability only.** The tag signs the
  tree, the tree names the digest, the digest names every byte. Never
  delete a version of the package: a clone at an older release must still
  find its digest.
- **The builder is the one point every box trusts** — what it builds is what
  the tag signs. One buildx builder, an amd64 node and a native arm64 node,
  with BuildKit itself pinned by digest and its garbage collection off
  (`scripts/buildkitd.toml`):

      docker buildx create --name sautium --driver docker-container \
          --driver-opt image=moby/buildkit:<version>@sha256:<digest> \
          --buildkitd-config scripts/buildkitd.toml \
          --platform linux/amd64 --node sautium-amd64
      docker buildx create --name sautium --append \
          --driver-opt image=moby/buildkit:<version>@sha256:<digest> \
          --buildkitd-config scripts/buildkitd.toml \
          --platform linux/arm64 --node sautium-arm64 ssh://<user>@<arm64 machine>
      docker buildx inspect sautium --bootstrap

- **The builder's cache is part of the release.** The image is laid from
  layers that do not rest on each other (`COPY --link`), so the builder
  takes each unchanged piece from its cache and a box downloads only the
  piece that moved. A cache that is lost — `docker buildx prune`, the
  builder's volume removed, another machine — makes every layer anew, and
  every box then downloads a whole image once. Keep one builder; never
  export its cache to a registry (an imported cache would let the registry
  choose a layer of an image the tag then signs).
- **Publishing.** `docker login ghcr.io` once, with a token that may write
  packages; `images build` itself never signs in and reads no token. A
  package's first push is private: make it public once (the package ›
  Package settings › Change visibility), or `tag` refuses the release.
- **No Claude Code in a published image.** `images build` passes
  `CLAUDE_CODE=0` to every variant (`release_images.PUBLISHED`): Anthropic's
  terms do not let it be redistributed, and a node of a published image
  fetches it at the release's pin on first use. The image says so in its
  label `org.sautium.claude-code` (`on-demand`, or `none` without the
  assistant), and `tag` refuses a published image whose label says `baked`
  or nothing.
- **The sources go with each image.** A published image is distributed, so
  each goes with the list of every package in it and the sources of its GPL
  and LGPL packages at their exact versions. `images build` makes them right
  after the image (`scripts/image_sources.py`): the list in the pushed image
  itself, on each architecture's node; the Ubuntu source packages fetched in
  the image's own base (`apt-get source`; for a version the archive no
  longer holds, the files Launchpad's publishing record names, by the
  digests it states and the .dsc's, from Launchpad's librarian — or, since
  2026-12-09 (SOURCES-SNAPSHOT-1), when the librarian times out, drops the
  connection or answers 5xx, from snapshot.ubuntu.com at the moment the
  record stopped being published), the Python packages' sdists from
  PyPI by their digests. Since 2026-12-09 (SOURCES-RESUME-1) a file fetched
  by a digest known beforehand — Launchpad's, PyPI's, the bundled table's —
  is kept under its SHA-256 in a BuildKit cache mount of the builder's node
  (`id=sautium-sources-sha256`) once checked, and a rerun takes it from there,
  checked again: a build a failing server stopped resumes where it stopped,
  and the artifact holds the same bytes either way (the entry keeps the URL
  the file first came from, which `fetched.json` names, listing such a file
  as `cached`). What `apt-get source` fetches
  from the archive is not kept, and Launchpad's API is asked again for the
  digests. A server that fails as an
  unwell one does — a timeout, a dropped connection, a 5xx — is asked again
  on a bounded schedule (`ROUND_WAITS_S`, `PATIENCE_S`: four rounds 5, 15
  and 45 s apart, the librarian and the snapshot in turn, no attempt after
  180 s); the snapshot's 4xx leaves the librarian alone in the rounds, the
  librarian's 4xx or other bytes stop at once. They are pushed as one artifact to the image's own
  repository, `<variant>-<key12>-sources`, and its digest goes into the
  file as the entry's `sources`; `tag` checks each answers and names its
  image. A GPL package whose sources the step cannot fetch stops it.
  Boxes never pull the sources. The variants share one Ubuntu source list,
  fetched once and stored once (a linked layer of the builder's cache).
- **The libraries the wheels carry** (since 2026-12-02, AGENT-PIN-1 Q13). A
  Python package's licence says nothing of what its wheel carries — GCC's
  runtime in numpy, scipy and torch, libsndfile in soundfile, the C
  library's loader in torchvision. The list reads every ELF file each
  distribution's RECORD names but its own extension modules (those define
  `PyInit_<name>`) and identifies each by its soname, the repair tool's
  hash taken out, through `scripts/bundled_libraries.json`: the project, the
  licence, copyleft or not. A copyleft library's version is the one it
  carries — the package build its debug link names, a build id or a file
  digest the row pins to a build, the GCC release of its `.comment`, a
  version string — and its row names that version's source by URL and
  SHA-256 (a distribution's source RPM for a distribution's build, the
  upstream tarball for an upstream one); the sources go into the artifact's
  `/bundled/`, fetched once a version and checked. A permissive one is
  listed with its licence text: the wheel's own licence file that holds it,
  else the text its row pins (fetched into `/bundled/licences/`). A library
  the table does not know, or a copyleft one whose version or source it
  does not, stops `images build` by name: add its row (pin a new build's
  version by comparing its build id or its bytes with the build's own
  package) and run it again. A library others are linked into statically
  says nothing of them in its headers, so its row names them by the build
  (the row's `static`: a build is the file's own SHA-256; each library
  linked in with its version and, copyleft, its source, permissive, its
  licence text — fetched as the others are). soundfile's libsndfile is the
  one such row (since 2026-12-04, IMAGES-PREP-1): soundfile 0.14.0's two
  Linux wheels ship libsndfile-binaries' build at `a3e6f9769d0c` byte for
  byte, and each file says its parts' versions itself — libsndfile 1.2.2
  with mpg123 1.32.3 and LAME 3.100 (LGPL: their sources), FLAC 1.4.3,
  libvorbis 1.3.7 and Opus 1.4 (BSD: their texts), and libogg, which says no
  version (1.3.5 by that build's recipe). A libsndfile of another digest —
  a new soundfile — stops `images build` until its build is read the same
  way (the wheel's `_soundfile_data` is a git submodule: compare the file
  with the blob at the commit soundfile's tag names, read that commit's
  `linux_build.sh`, and the versions the file's own strings say) and added.
  `tag` refuses sources whose package list names a copyleft library — one a
  wheel or an npm package carries, or one linked into it — its `/bundled/`
  layer does not hold.
- **The native files the npm packages carry** (since 2026-12-09,
  LGPL-NPM-1, B-322). An npm package's declared licence says as little: the
  Codex CLI's platform package (Apache-2.0) carries its own programs (musl
  1.2.5 linked in), bubblewrap (LGPL-2.0-or-later, built from the copy its source tree
  vendors, libcap 2.75 and musl 1.2.5 linked in) and ripgrep (PCRE2 10.46
  linked in, and musl in its x86_64 build). The list reads every ELF file
  under each package's folder — a nested
  package's are its own — through the same table, its rows named `of` the
  package; a package has no extension modules, so each file needs a row. A
  package's NOTICE and `licenses/` are licence files the rows' texts are
  searched in. bubblewrap's source is the Codex release's tag tarball. Codex
  (0.172.0 to 0.178.0 at least) also carries `codex-resources/voice/`
  (GStreamer, GLib and their kin, LGPL-2.1 among them, for the TUI's
  realtime voice): the images
  remove it in the step that installs Codex, `codex exec` — the node's
  one use — measured to run without it on both architectures, so no
  image holds it. The images published before (0.3.5–0.3.7) carried
  bubblewrap and the voice runtime without naming them in their sources (B-322; the owner's word on what
  is owed for them is pending, 2026-12-09).
- **What the image's own stages build** (since 2026-12-20,
  IMAGE-FFMPEG-1). ffmpeg and ffprobe (FFmpeg 9.1 with libopus 1.6.1) and
  fpcalc (Chromaprint 1.5.1 over FFmpeg 4.4.9) are built in stages from
  upstream tarballs pinned by SHA-256, and each stage writes down what it
  built: a JSON list in `/usr/local/share/doc/sautium/built/`, each part
  with its version, licence, copyleft or not, what holds it, its source
  by the URL and SHA-256 the stage checked, and the configure line it was
  built with — the very words the build ran, from the one variable, so a
  part linked statically (FFmpeg 4.4.9 in fpcalc) can be built and linked
  again from what ships. The list reads it as it is
  written (`built`), and the copyleft parts' tarballs go into `/bundled/`
  by that digest — FFmpeg 9.1, FFmpeg 4.4.9 and Chromaprint 1.5.1; Opus is
  BSD and its text is in the image. `tag` refuses sources whose `/bundled/`
  lacks one. A stage's pin moves with its list: the ARG that pins the
  tarball fills the list, so the two cannot differ.
- **The image says where its sources are** (since 2026-12-04,
  IMAGES-PREP-1). `/usr/local/share/doc/sautium/NOTICE` in every CPU image
  (`backend/image_notice.txt`) says what the image is, where each
  component's licence lies in it, and names the sources artifact by its
  reference, `<registry>:<variant>-<key12>-sources` — the build argument
  `SOURCES_REF`, which `images build` passes to every variant (the digest
  cannot be named: it is over the image's own; the reference is a tag a
  later build of the variant may take, and the notice says that the
  release's `sources` digest is the one that is the image's own); an image
  built where it runs is given none and says so. The argument is the `notice` stage's
  alone, so no other layer is built again for it. Beside the notice,
  `/usr/local/share/doc/sautium/licences/` holds every licence text the
  table pins (a permissive library's text goes with each copy of it, in the
  image itself): the `licences` stage fetches each by the table's digest,
  all of them in every variant, and a test holds the Dockerfile's list to
  the table's — a `text` added to a row goes into that stage in the same
  commit.
- **The file's format.** An installed node reads the list with the agent
  it has, and a format that agent does not know is a release that names no
  image — a board that cannot build would be stranded on it. A new format is
  shipped in the reader (`desktop/release_images.py`) one release before any
  file is written in it.
- **The interpreter's pin.** A new CPython release: check its signature
  once, put its version and SHA-256 into both Dockerfiles, then `images
  build` — the one build that compiles Python (minutes on a desktop, about
  twenty on a Raspberry Pi 5).

### The database's image

Every compose file runs PostgreSQL from one image named by its multi-arch
index digest (since 2026-12-19, PG-IMAGE-PIN-1, B-511):
`pgvector/pgvector@sha256:38681dc6…`, what `pgvector/pgvector:0.8.7-pg18-bookworm`
named that day — PostgreSQL 18.7, pgvector 0.8.7, Debian bookworm (glibc
2.36), for amd64 and arm64. No release builds or signs it: the tree names the
digest and the digest names every byte, as with the node's own image. A tag
is the registry's to move. `pg18` went from bookworm and pgvector 0.8.7 to
Debian trixie (glibc 2.41, a newer ICU) and pgvector 1.0.0 on 2026-12-08,
and a datadir keeps its text indexes in the order of the C library it was
made under: a node that pulled the tag again ran a library its indexes were
not built with. `tests/test_supply_chain.py` holds every compose file's
images to a digest (the backend's own build aside), the four database lines
to the one pin, every base and `COPY --from` of both Dockerfiles, and every
image `desktop/release_images.json` names.

**Who moves it.** The owner, in a commit review sees: the four compose
files' line and its comment (the tag and the date), and the test's
`DATABASE_IMAGE`. Every node takes the new digest at its next start of
the release — a host agent's update, `./sautium`, or a node set up by hand
as `docs/DOCKER.md` › Updating a node set up by hand says, its backend
stopped first (PostgreSQL made again under a running backend waits out its
stop's grace and is killed): compose pulls the digest where Docker does not
hold it, and makes the database's container again. The pin moves within one
line — the same Debian release and the same pgvector — for a PostgreSQL
minor or a rebuild:

1. Read the index anonymously (no sign-in, the token kept nowhere) and see
   both architectures:

       T=$(curl -fsS "https://auth.docker.io/token?service=registry.docker.io&scope=repository:pgvector/pgvector:pull" | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])')
       curl -fsS -D - -o index.json -H "Authorization: Bearer $T" -H "Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json" https://registry-1.docker.io/v2/pgvector/pgvector/manifests/0.8.7-pg18-bookworm

   `docker-content-digest` is the digest; `index.json` lists `linux/amd64`
   and `linux/arm64`. Each platform's config (its manifest's
   `config.digest`, a blob of the same repository) says `PG_VERSION=…pgdg12…`
   (bookworm) and, in its history, `pgvector.git#v0.8.7`.
2. Read the PostgreSQL minor's release notes for a REINDEX they ask. The
   node rebuilds its `character(n)` btrees under each server version by
   itself (`docs/DATABASE_ARCHITECTURE.md` § Autovacuum per table); any
   other rebuild is the owner's call. 18.7's GIN fixes leave a GIN REINDEX
   to the operator's judgement ("if you suspect corruption").
3. Run the whole suite on a database of the new image.

**Leaving the line is a named step**, never a pin edit alone: another
Debian release (trixie: another glibc and ICU) or another pgvector (1.0.0
turns HNSW's iterative scans on by default and sets IVFFlat's probes to
`sqrt(lists)`). It is the owner's yes, rehearsed on a copy of a node's
database first: every index over a libc-collated text key rebuilt
(`REINDEX`, the expression indexes over `lower()` among them), then `ALTER
DATABASE … REFRESH COLLATION VERSION`, and `ALTER EXTENSION vector UPDATE`.
For the Docker node it is designed, not built (2026-12-19). The launcher,
which swaps its own binaries, takes the same steps for its own database at
its start (since 2026-12-20, MAC-PG-1: § The macOS PostgreSQL asset).

**What a node made from another image says.** At each start, before the
migrations, the backend compares what its database was made under with what
runs it (`db_migrate.say_database_drift`, since 2026-12-19): a recorded
collation version other than the one the server sorts by, or a `vector`
catalog newer than the library running it (an older one is that library's
update, which serves it). Either is a warning in the log before anything
writes, and a `database.drift` event for support once the migrations ran,
with the versions and the server's version string, at every start it
lasts; nothing is mended. A database under LC_CTYPE C on a server that has
letters — a launcher's backup restored on a Docker node by a release before
0.3.19 — is a warning in the log alone, with its way out: a backup of the
node restored on it. A node whose datadir was made from the
trixie tag (2026-12-08 to the pin) is moved back to bookworm by the pin — a
known, accepted limit. It says so at its start, and PostgreSQL warns of the
collation at every connection. Its way out is to keep its own image until
the named step: a `docker-compose.override.yml` beside the compose file
(git ignores it) that names the digest it ran,

    services:
      postgres:
        image: pgvector/pgvector@sha256:<the digest it ran>

and named by every `docker compose` the node is run by. A command with
`-f` reads only the files it names: `docker compose -f docker-compose.yml
-f docker-compose.override.yml …` on every line `docs/DOCKER.md` gives. One
without `-f` reads what `.env` names,
`COMPOSE_FILE=docker-compose.pi.yml:docker-compose.override.yml`, as the
host agent and `./sautium` do. Only a bare `docker compose` beside
`docker-compose.yml`, with no `COMPOSE_FILE`, reads the override by itself.
A run of `./sautium` on a node that reads its music under roots writes
`COMPOSE_FILE` with its own two files: the override is named there again
after it.

Which line a Docker node's database was made under, before its next
update (bash or zsh):

    docker exec -i sautium-postgres sh -c '. /etc/os-release && psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -v os="$VERSION_CODENAME" -f -' <<< "SELECT :'os', datcollversion, pg_database_collation_actual_version(oid), (SELECT extversion FROM pg_extension WHERE extname = 'vector') FROM pg_database WHERE datname = current_database();"

It prints what the container runs, the collation version the database was
made under, the one the server sorts by, and the `vector` catalog:
`bookworm|2.36|2.36|0.8.7` is made and run on bookworm, which the pin fits;
`trixie|2.36|2.41|0.8.7` was made on bookworm and runs trixie, which the
pin puts back on what made it; `trixie|2.41|2.41|1.0.0` was made on trixie.

### The node's images in brief (CLAUDE.md's record, moved here 2026-12-05)

**The node's image is its runtime, and a release names it** (since
2026-11-30, IMAGE-PREBUILT; `desktop/release_images.py`,
`desktop/release_images.json`, `docs/RELEASING.md` § "The node's images").
The CPU image (`backend/Dockerfile.mac`) holds nothing of the node's
code — no `COPY . .`; every compose file mounts the checkout over `/app` —
so it is exactly the paths the file lists as `inputs` (the Dockerfile and
what its `COPY` lines take), three arguments and an architecture. The
file names one multi-arch index per variant the setup makes
(`m<MODELS>-a<ASSISTANT_CLI>-s<STREAMING>`) by digest, with a key over
git's object ids of the inputs at the commit the images were built from:
a tree that no longer matches its key names no image. The setup and the
host agent's update pull by digest only, under an empty Docker
configuration of their own (nobody's sign-in), and take an image only
when Docker lists the named digest among its own — **a registry is
trusted for availability, never integrity**. Where the release names no
image for the install, or no registry serves it, the node builds from
the tree as before and says why; a machine that cannot build (under
2.5 GB of memory) is refused only where it can also not pull — after the
survey, before anything dear, never as the day's try. The list of inputs
is DATA in the file: the agent that reads a release is the installed
one, older than it. An input added to the Dockerfile goes into the list
in the same commit (a test holds them together). Each piece of the image
is laid in with `COPY --link` from a stage of its own, so the publishing
builder keeps an unchanged piece's digest whatever moved under it and a
box downloads only what changed; what must be a `RUN` on the image
itself comes first, rarest first. The images are built and pushed by the
owner alone (`scripts/release.py images build`, his builder, his
registry sign-in): no agent signs in to a registry, makes or reads a
token, or pushes an image; `release.py tag` refuses a release whose list
is not its tree's or whose digests do not answer an anonymous request.
A published image is distributed, so each goes with its sources (since
2026-12-02, AGENT-PIN-1 Q9, `scripts/image_sources.py`): the list of every
package in it with its version, and the sources of its GPL and LGPL
packages at those versions (Ubuntu's source packages, PyPI's sdists) and,
since 2026-12-02 (AGENT-PIN-1 Q13), of the copyleft libraries the wheels
carry — every ELF file of a distribution's RECORD but its extension
modules, identified by `scripts/bundled_libraries.json` (licence; for a
copyleft one the source of the build it carries, by digest; an unknown
library or version stops `images build` by name; since 2026-12-04,
IMAGES-PREP-1, the libraries linked statically into one — mpg123, LAME and
the Xiph codecs in soundfile's libsndfile — named by the build, the file's
own digest; since 2026-12-09, LGPL-NPM-1, the native files the npm packages
carry — bubblewrap in the Codex CLI's, its source the Codex release's tag
tarball; since 2026-12-20, IMAGE-FFMPEG-1, the copyleft parts the image's
own stages build — FFmpeg twice and Chromaprint, by the digests the stages
checked) into `/bundled/`, one
artifact `<variant>-<key12>-sources` in the image's repository, its digest
the entry's `sources` — still format 1: a box's reader passes over the key
and never pulls it; `tag` refuses an image without it, one whose
`/bundled/` lacks a copyleft library its list names, or one whose label
says it carries Claude Code. Each CPU image says where its sources are
(since 2026-12-04): `/usr/local/share/doc/sautium/NOTICE`
(`backend/image_notice.txt`; the sources' reference is the build argument
`SOURCES_REF` that `images build` passes, an image built where it runs
says it has none), and beside it every licence text the table pins,
fetched by digest in a stage a test holds to the table.
The CUDA release image (`backend/Dockerfile`) is built where it runs and
is none of this.

## The seed bundle

Every node imports the cold-start seed at its first start
(`backend/seed_import.py`): the curated picks' albums, tracklists and sealed
analysis, built from the master's database by `backend/seed_export.py`. The
file (about 18 MB) is the asset of the GitHub release `seed-v<N>`, never in
the tree. The tree carries its digest, `backend/seed/bundle.json` (version,
URL, sha256, size), and a release ships whichever bundle that file names.

**The version.** `BUNDLE_VERSION` in `seed_export.py` is the version of the
bundle the exporter makes: its file, its release and its own `version`. The
importer reads `bundle.json` alone, and its marker is `seed_v<that version>`,
so the constant is bumped in the commit that changes what a bundle holds,
ahead of the build. Until the build's `bundle.json` is committed, a node of
that tree imports the bundle `bundle.json` still names, as before. Since
2026-12-05 (SEED-V5-1) the constant is 5 and `bundle.json` names seed v4.

**The record versions.** Since v5 a bundle states the record version of each
analysis category it was built under, and the matcher version
(`record_versions`, `matcher_version`). A node whose release verifies another
version of a category skips that category whole, with one INFO line at the
seed's import: `seed: the bundle's <category> are records of v<N> and this
release verifies v<M> — skipped`. A fresh node's log is where a seed older
than its tree's records shows. Seed v4 states none and is read as of its own
versions, so from 0.3.5 on its 195 bindings (track_mbid v2) are skipped. The
releases 0.3.0 to 0.3.4 verify v3 too but dropped them as "seal invalid".
A bundle stating a matcher above its release's has the bindings of that
matcher skipped the same way.

**The import's memory and its record** (since 2026-12-08, SEED-MEM-1,
B-306). The importer never holds the bundle whole: it walks the file twice as
a stream (`seed_import._walk`, the standard library's JSON decoder a value at
a time) — first the head, the structural half and each category's batches,
the whole file parsed before any row lands, so a broken one is refused whole
and the byte named; then each analysis category into the import gate,
`CHUNK_TRACKS` (50) items at a time. Measured on seed v4 in a 1 GB board's
container budget (460 MiB for the backend and PostgreSQL together, no swap;
v0.3.5's Nano image with this tree, `docs/private/seed-mem-1-lab/`): complete
in 9 s, the import's process 36 MiB over its start at its peak, where the
whole-file read took about 200 MiB and was killed there. A seed with more
analysed tracks adds chunks, not memory; a pick adds about 61 KB to the
structural half, which is held whole. Each import is an attempt on record
(`seed_attempts`, one row per bundle version): written open before the
bundle is read, closed at its end, with the marker when complete. One a
start finds open — its process killed in it — is not run again under the
same release, so a node never restarts into the same kill: the log, the
support event `migration.waiting` and the owner's notice on Beyond your
library say it, and it runs on his Load again or once at the first start
under another release. A start that finds Discover new off imports
nothing; since 2026-12-09 (NODE-FIXES-4, B-317) turning it on runs the
start's import at once, in the Load again's worker (one at a time) under the
start's rule — an attempt cut off under this release still waits for his
Load again.

**A first start with no network** (since 2026-12-24, B-611). A fetch that met
no network is made again when the network comes, by its event and with no
clock: the machine's own word that its default route has an address
(`lan_address.AddressWatch`, run by the backend while the bundle is not in),
and the words that the internet answers beyond it — the master's stream
connected, whenever it does, on a node with an account, and the DHT filled,
said only in the half minute after its start; in launcher mode the launcher's
process hears those two and says `NOTIFY sautium_internet`. Each word is one
more try under the start's rule. While the machine has no address an empty
Home says that the albums load by themselves, with no button. The button
stands wherever no return is certain to be heard: an address with no internet
behind it (the words above may still come), the server's own refusal, a
container on Docker's own network, which hears no address but its own.

**When.** Build a new bundle once the master runs a release whose records or
catalogue it should carry: a record version moved, the master's notary has
re-sealed, and the coverage report is green.

**The picks** (`backend/seed/manifest_v1.json`; `backend/seed_manifest.py` says
what each field does) are read from the master's own release's tree: a change
of them is in the release the master runs before it is in a bundle. Seed v5
is of 48 (2026-12-26, SEED-V5-2), each read from a copy the owner has, with
its key, tempo and loudness by the third method. Four of the 52 went, a track
of each being in no file and on no provider, and one album was replaced;
v4 had shipped 48 of the 52. A node that took v4 keeps the album that is in
v5 no more, its tracklist and its records with it; a pick in both takes v5's
tracklist, and its records of a newer method replace the imported older ones.
A new pick takes a rank never used before (`seed_picks.rank` is unique,
and at an old pick's rank it would land on no node that took the earlier
seed, whose import would then never end).

**The build** is the owner's alone. No agent builds or publishes a bundle.

1. On the master:

       docker exec -u agent sautium-backend python seed_export.py --derive
       docker exec -u agent sautium-backend python seed_export.py --report
       docker exec -u agent sautium-backend python seed_export.py

   The first (since 2026-12-26) writes the picks' tracklists as they stand
   now: each pick's artist's discography run, which comes by itself within a
   month and which the arrival of a copy does not wake. The second prints the
   coverage, the third writes
   `data/seed/seed_v<N>.json.gz` and its digest `data/seed/bundle.json`. The
   last two exit 1 while a pick is excluded, and only a bundle whose export
   ended 0 is published. A pick's line names what it waits for: among others a
   tracklist that is not the release's the manifest names, and a track whose
   key and tempo are of an older method than the release's — the stream's
   record of before, while the pass has not read the file or no file holds
   the track. An unsealed track binding of the master's own means its
   notary is behind: wait for it and run them again. The report reads a
   pick's analysis off the envelopes the bundle is made of (since 2026-12-23,
   WRONG-REC-1), so the two say one thing: a record the owner withheld
   (`withheld_records`) is in neither, and the line names it ("1/12 tracks
   without sealed segments, 1 of them withheld from serving"). Until then the
   report counted the row, sealed here, and said green of a bundle without it.
   A withheld record excludes its pick as a missing one does, unless the pick
   is waived.
2. Copy those two files off the master. Then publish from the checkout that
   will commit, on `main`:

       SEED_DIR=<the copied folder> scripts/seed-publish.sh

   It makes the release `seed-v<N>`, uploads the bundle, fetches it back over
   the public URL, checks it against the digest and writes
   `backend/seed/bundle.json`. Never run it in the master's own release
   checkout: the host agent refuses to update a tree with local changes.
3. Commit `backend/seed/bundle.json`. The next release imports the new
   bundle at every node's next start, including nodes that hold an earlier
   one: the marker is new and the import is idempotent.

## The Commons list

Which artists have a picture on Wikimedia Commons, by whom and under what
licence, every node reads from one file (`backend/commons.py`), the asset of a
GitHub release `commons-<date>`, never in the tree. The tree carries its pin,
`backend/commons_list.json` (address, SHA-256, size). A node takes the list at
its first start and again when the pin moves; until a release's list is up a
node says so in its log and tries again later. A photo whose file left the
list goes from every node with the release that pins the new one, so the list
is as fresh as the release: build one for each release that has the time.

1. Build it, on any machine with this checkout. A whole build took 100 minutes
   on 2026-12-22 (16 questions to Wikidata, 2 650 to Commons, one at a time, a
   second apart; 131 116 artists, 6.9 MB); a run cut short goes on where it
   stopped, and a later one asks only about new files and those last asked
   about over 30 days ago (`--max-age 0`: all of them):

       python3 scripts/commons-list.py --work <folder>

   It ends with what it left out and why, and the licences it took.
2. Copy `<folder>/commons_list.json` to `backend/commons_list.json` and commit.
3. Publish from that checkout, before the release is tagged:

       COMMONS_DIR=<folder> scripts/commons-publish.sh

## The listening statistics

How often each recording and artist was listened to on ListenBrainz, every node
that wants all of it reads from one package (`backend/lb_dump_load.py`), the
asset of a GitHub release `lb-tables-<version>`, never in the tree. The tree
carries its pin, `desktop/lb_tables.json`: the version, which is the
ListenBrainz dump's it was made from, the address, the size, the SHA-256 of the
package, of the dump's archive and of the two texts in it, their rows and
listens. A node takes no other: the signed release vouches for the bytes, and a
newer package reaches a node with a newer Sautium.

Nothing here runs by itself. ListenBrainz makes a dump twice a month and new
all-time numbers when it can: from 2026-10-25 to 2026-12-15 every dump had the
same ones. A package is made when `look` says MAKE:

1. Fetch the archive it names and the `.sha256` beside it, 20 to 25 GB. That
   server gives 0.7 to 2.1 MB/s a connection (2026-12-27: 19.8 GB in 2 h 38 min).
2. Make the package in an empty throwaway PostgreSQL (some 11 GB go into it, its
   sort files among them, and it takes 2 GB of memory; 9 minutes on the lab,
   2026-12-28):

       python3 scripts/lb-tables.py make --archive <file> --dsn <the database> --out <folder>

   It checks the archive, ends with the pin, and refuses a package whose rows
   or listens fell by over a tenth against the tree's: find out why, then
   `--smaller-is-right`. The same archive gives the same two texts anywhere, so
   whoever doubts a package makes it again and compares two sums.
3. Copy `<folder>/lb_tables.json` to `desktop/lb_tables.json`, set `archive` in
   `desktop/dump_sizes.py` if the size moved, and commit.
4. Publish from that checkout, before the release is tagged:

       LB_TABLES_DIR=<folder> scripts/lb-tables-publish.sh --dry-run
       LB_TABLES_DIR=<folder> scripts/lb-tables-publish.sh

   The newest three packages stay and the older releases go. A Sautium that
   names one that is gone says so on its row, and keeps the tables it has.

## Rotation and recovery

- **A new key** reaches launchers in a release that a key already on the list
  signed, and whose tree lists the new key. The release after that may be
  signed by the new key alone. A launcher below the rotation takes it in two
  updates: the rotating release, then the new key's.
- **Sign a rotation with a key the new list keeps**, such as the recovery key,
  which stays listed. `release.py tag` refuses a release whose own list drops
  the key that signs it: the installers built from it would have nothing to
  verify, and a first install from one of them would fall back to its bundled
  copy.
- **The daily key is lost:** the recovery key signs a release whose list names
  a new daily key.
- **The daily key is stolen:** the same rotation, plus a public notice. The
  thief still needs a push to GitHub to reach anyone, so the account's
  hardening is the other half of the defence. Once the rotation is on origin,
  a release the stolen key signs above it is refused by every launcher, also
  by one that has not taken the rotation yet. A tag the stolen key signs
  beside it — on the history before the rotation, at any version — is a fork:
  launchers below the rotation take nothing until you delete that tag from
  origin, and launchers that took the rotation are not affected.
- **Both keys are lost:** a new root, below.
- **How a reinstall moves an install.** An installer run over an existing
  install moves it only if the installer is **newer** than the release the
  install holds, and then only to a newer release still, the newest that the
  installer's own list verifies. Both versions are read from what each tree
  states. An installer as old as the install, or older, changes nothing: its
  list must never undo a rotation the install has already taken. The same
  move takes an install past a rewritten history, as long as the installer is
  built from a release on the new history.

### Both keys lost: a new root

Installed launchers verify every release against keys they already trust, so a
release signed only by new keys reaches none of them. That is the protection
working. People move on by installing again, from an installer built at the new
release: its payload carries the new list.

1. Make two new keys (as above), and commit a `desktop/release_signers` that
   lists only them, with the version bump.
2. Sign the release as a new root:

       python scripts/release.py tag <version> --new-root

   The version must be above the old chain's last release. The release is
   signed by a key of its own new list and need not descend from the last
   release. The script prints what launchers will do and asks you to type
   `new root v<version>`. It then signs, verifies the tag against the new
   list, records it as this checkout's floor (`sautium.releaseFloor`, the old
   value printed) and prints the public notice for the release notes, with
   the new keys' fingerprints and the new floor's tag object id.
3. Push the tag, build the installers from it, and publish them with
   `scripts/release-publish.sh --notes <the notice> …`. It accepts the new
   root's installers because the checkout's floor is the new root.
4. An auditor's clone verifies the new chain once it records the same floor:
   `git config sautium.releaseFloor <the tag object id in the notice>`.

From then on `tag` works as before, on the new chain.

## The package locks

A launcher resolves nothing (since 2026-12-19, FIRST-RUN-1): it installs the
backend's packages from the lock its release carries,
`backend/locks/<variant>.json` — `win-amd64-cpu`, `win-amd64-cu126`,
`macos-arm64`, `macos-x86_64` — each wheel by URL, SHA-256 and size, the core
apart from the model stack (NODE-RUNTIME § "A launcher's packages"). A lock
is made from the three requirements files (`backend/requirements.txt`,
`backend/requirements-ml.txt`; on macOS `desktop/requirements.txt` too, as
the launcher shares the runtime there) by `desktop/lock_split.py`, with pip's
stable `install --dry-run --report` (the owner's D3: pip's own `pip lock` when
pip calls it stable), on the platform it is for and with Python 3.12, the
runtime's. Its header names each file's SHA-256, so a file edited without new
locks fails `tests/test_locks.py`.

- **Windows** (the two, on any Windows with a Python 3.12 and the pip of
  `desktop/downloads.ARTIFACTS`; torch, torchvision and torchaudio from
  PyTorch's index, the rest from PyPI; ~4 min each, ~6 GB of scratch for
  the CUDA one):

      python desktop/lock_split.py win-amd64-cpu --repo . --out backend/locks --work <scratch>
      python desktop/lock_split.py win-amd64-cu126 --repo . --out backend/locks --work <scratch>

- **macOS** (the two, on one Apple-silicon Mac — the Intel one's markers read
  for Intel; the owner's D2: a paste, so the Mac needs no checkout):

      python scripts/macos_locks_paste.py --out <file>

  hands the maintainer a paste that carries this tree's requirements files
  and lock tool, runs in `/tmp` and leaves the two locks in
  `~/Downloads/sautium-macos-locks` with a line of their counts and SHA-256s;
  the two files go into `backend/locks/` unchanged and the line is checked
  against them.

Commit the four with the requirements change; the whole suite runs on the
tree that carries them.

Microsoft's C++ runtime that a Windows node places beside its programs
(`desktop/vc_runtime.py`, since 2026-12-21) is named by a reading of the
import tables, not derived: `POSTGRESQL` for EDB's zip, `INTERPRETER` for the
backend's wheels, `LAUNCHER` for the launcher's. A new EDB pin, or a Windows
lock that moves a package with native code (torch, torchvision, torchaudio, ctranslate2,
numba, mojimoji, libtorrent in `desktop/requirements.txt`), is read again:
each binary's imported runtime DLLs must be in its folder's list, and its
linker version (the optional header's) at most the pinned redistributable's
(14.52): an app-local runtime older than the toolset a binary was built
with is unsupported, and it is the copy every node loads first. That holds
for the interpreter's own `vcruntime140` pair too, which the backend's gets
from the package since 2026-12-22; the launcher's runtime keeps the pair its
build carries (14.44, under the 14.51 of 19 of its packages' files: the
module says why), so a new `PBS_RELEASE` in `desktop/build_common.py` is read
for a newer one. A new name or a newer toolset moves the list or the
`vc-redist` pin in the same commit.

## The macOS PostgreSQL asset

The launcher runs PostgreSQL from its own `pgsql/` on both OSes (since
2026-12-20, MAC-PG-1). Windows takes EDB's zip from EDB's site and a pinned
pgvector build; a Mac takes the asset of the GitHub release
`macos-pg-<N>`: EDB's universal macOS binaries for the pinned minor cut to
what a node runs (the binaries the launcher and the backup run, the server's
modules but the procedural languages, `share/postgresql`, the libraries
those load), each Mach-O thinned to one architecture with its signature
whole, and pgvector built against EDB's `pg_config` and signed ad hoc by the
linker, as `pg-macos-arm64.tar.xz` and `pg-macos-x86_64.tar.xz` (about 17
and 18 MB). EDB's licence files and pgvector's travel inside with a
`MANIFEST.json` of every file's sha256. The tree carries the digest,
`desktop/macos_pg.json`; `desktop/downloads.py` pins both from it, and
`pgsql/ARTIFACT` records what a node's tree was made from, so a release
with another pin installs it again at every node's next start
(`db_init.ensure_postgres`): fetched, unpacked beside the tree
(`pgsql.new`, its record written last) and swapped in whole after the server
on the data folder stops. A node that cannot have the new tree (offline, a
server that does not stop, a file held) starts on the tree of the major it
has and tries again at its next start with what was staged; only a node with
none stops, with the reason.

**At the first start under a new engine** (`db_init.fit_database`, before
the migrations and the backend): a database whose recorded collation
version is not the server's has every index in its order rebuilt, one at a
time and said, then `REFRESH COLLATION VERSION`; an older `vector` catalog
is updated; a newer one stops the start with nothing changed. An index the
rebuild cannot make (a unique one holding a key twice, which the misordered
index let in) stops the start with its name, the version left to be asked
again. A database made under LC_CTYPE C (every launcher's before 0.3.19) is
given `en_US.UTF-8`'s letters first, in place, once (KS-4,
`db_init._give_letters`): in one transaction its LC_CTYPE, a mark on the
recorded version (`+letters`) and the row `letters_given` that has the
canon's fuzzy decisions made again; the trigram indexes, the only ones that
read letters by LC_CTYPE, are rebuilt in a session opened after it, and the
refresh takes the mark away. Cut anywhere, the next start finishes it, one
of 0.3.15–0.3.18 too (it rebuilds every text index at the mark). A machine
without that locale keeps C, said in the log. A Mac that ran Homebrew's PostgreSQL moves this way once (Homebrew's
18 links its own ICU), and says once that Homebrew's `postgresql@18` and
`pgvector` are no longer used; they are left installed. So that the move
never meets a newer catalog, **the asset's pgvector is never older than
Homebrew's `pgvector` formula** while Macs still move. A data folder is
never deleted: a cluster of another major stops the start before the
binaries are touched and is left as it is, and a folder that is no cluster
(no `global/pg_control`) is moved aside to `pgdata.incomplete-<time>` and
said.

pgvector 1.0 turned HNSW's iterative scan on by default; the launcher's
`postgresql.conf` and every compose file state `hnsw.iterative_scan = off`
(`db_init._PGVECTOR_SETTINGS`), so a node searches alike under 0.8 and 1.0,
and the queries that walk on past a filter ask for it themselves.

**The build** is on a Mac with the Command Line Tools (no Homebrew, no
Xcode), in a folder of its own; it downloads EDB's zip and pgvector's source
tag, each checked against its sha256 in the scripts:

    curl -fLO https://get.enterprisedb.com/postgresql/postgresql-18.7-1-osx-binaries.zip
    scripts/macos-pg/build-pgvector.sh postgresql-18.7-1-osx-binaries.zip build
    python3 scripts/macos-pg/pack.py postgresql-18.7-1-osx-binaries.zip build/pgvector out --release <N>

`build-pgvector.sh` builds pgvector universal and checks both slices and
the arm64 signature. `pack.py` stops on any Mach-O a node could not run:
another architecture, a minimum macOS above the launcher's, a library
outside `@rpath` and the system's, an absolute rpath, a page its signature
does not match, an arm64 slice with no signature. The archive is
reproducible (sorted entries, one time, one owner, xz at one preset): the
same inputs give the same bytes on any machine, so packing twice, or once
on the Mac and once elsewhere, and comparing is the check. `<N>` is a new
release number whenever the bytes change. Run each archive on the Mac
(the x86_64 one under Rosetta) before publishing: `initdb`, the migrations,
`CREATE EXTENSION vector`, an HNSW index and a search.

**Publishing is the owner's** (a GitHub release asset; no agent publishes):

    scripts/macos-pg-publish.sh <the out folder>

It makes the release `macos-pg-<N>` (never the latest: the installers'
release is), uploads both archives, fetches each back over its public URL,
checks it against the digest and writes `desktop/macos_pg.json`. Commit
that file; the next release's launchers take the new PostgreSQL. A new
minor moves `pack.py`'s and `build-pgvector.sh`'s pins (EDB's version and
sha256), and Windows' zip in `desktop/downloads.py` with them; the major
stays (`db_init.EXPECTED_PG_MAJOR`, a PG18 datadir).

## The installers

The desktop launcher's two packages: how they are built, signed, published,
installed and tested (moved here from the README on 2026-12-06).

The launcher runs the whole stack without Docker — PostgreSQL, backend, P2P and
the account system. From a checkout it is `python -m desktop`; for other people
it ships as a native app:

- **Windows** — `python desktop/build_windows.py` builds
  `dist/Sautium-<version>-Setup.exe`. Needs Inno Setup 6 (a per-user install
  is enough) and Pillow; runs on Windows or under WSL, where it finds the
  Windows-side compiler itself.
- **macOS** — `python desktop/build_macos.py` builds `Sautium.app` and
  `dist/Sautium-<version>-<arch>.dmg`. Needs Xcode Command Line Tools (`clang`,
  `iconutil`) and Pillow.

Neither package is a frozen launcher. Each carries a private CPython 3.12
(python-build-standalone, Tk included) plus a snapshot of the git-tracked tree
— the Windows one a MinGit as well — and a bootstrap installs the tree into the
data root on first run (`~/.local/share/Sautium/app`,
`%LOCALAPPDATA%\Sautium\app`), after which the launcher runs exactly as it does
from a checkout, because it is one. The first launch checks out the newest
signed release (a tag `v<version>` that verifies against the payload's own
`desktop/release_signers`). From then on, **Check for Updates** in the
launcher moves to the next signed release, runs new migrations and restarts
the backend, the same path a checkout uses. The bundled snapshot is the
fallback for an install that cannot reach GitHub or finds no signed release
there. Two consequences:

- what a signed release carries reaches every installed app, while a push to
  `main` alone reaches none of them (this document);
- a schema change only travels as a NEW numbered migration — editing
  `001_initial.sql` in place never re-runs.
Freezing was rejected: the launcher provisions and then RUNS a Python
(pip-installing torch, spawning uvicorn and the MCP server), and inside a
frozen bundle `sys.executable` is the bundle. A new package is therefore only
ever a new runtime; `desktop/build_common.py` holds what the two builds share.

The Windows build is unsigned. `build_macos.py` signs ad-hoc by default; with
a Developer ID it signs every Mach-O under the hardened runtime (the
executables with `desktop/macos/entitlements.plist`: the bundled Python loads
PyPI wheels' extension modules, which library validation would refuse), signs
the DMG, submits it to Apple, staples the ticket and checks the result as
Gatekeeper will. `--arch x86_64` cross-builds the Intel DMG on Apple Silicon.

```bash
xcrun notarytool store-credentials <keychain-profile> --apple-id <id> --team-id <team>   # once
python desktop/build_macos.py --sign "Developer ID Application: ..." \
                              --notarize <keychain-profile> [--arch x86_64]
```

Since 2026-09-21 a build is published by `scripts/release-publish.sh`. Since
2026-11-12 the signed tag comes first (`scripts/release.py tag`, pushed by
the maintainer, § Each release), and the script stops without it. It
creates the GitHub release `v<version>` (marked latest), uploads the
installers with `SHA256SUMS.txt`, its signature by the release key
(`SHA256SUMS.txt.sig`) and a `downloads.json` describing them
(version, commit, per-asset URL, sha256 and size — what the website's
download page reads from `releases/latest/download/downloads.json`), then
re-downloads every asset over the public URL and verifies it.

### Installing the Windows build

1. Run `Sautium-<version>-Setup.exe`. SmartScreen warns that the publisher is
   unknown — there is no code-signing certificate — so choose **More info →
   Run anyway**. The install is per-user, without an administrator prompt,
   into `%LOCALAPPDATA%\Programs\Sautium`.
2. The first launch checks out the newest signed release into
   `%LOCALAPPDATA%\Sautium\app` (the bundled copy is the offline fallback, a
   checkout as soon as a later start reaches GitHub),
   installs the launcher's packages
   into the bundled Python and starts the launcher, which then downloads
   PostgreSQL 18 (EDB's zip, without pgAdmin), pgvector, Microsoft's C++
   runtime (its redistributable, unpacked and never run: the DLLs go beside
   PostgreSQL's programs and both Pythons, `desktop/vc_runtime.py`, since
   2026-12-21), a Python for the
   backend and its core packages from the release's lock, ffmpeg,
   fpcalc and deno beside the tree — ~0.7 GB; the app opens then, and the AI
   models install in the background (HARDWARE-TIERS § 7, "A launcher is Nano
   until its model stack lands"). Windows asks for administrator permission once, for
   all the firewall rules the launcher makes, and since 2026-12-27 asks
   nothing of its own about the two programs (PROGRESS.md § "Desktop
   packaging (Windows, 2026-09-14)"); a No is kept and not asked again, and
   the window's "Let devices in…" is the way back.
3. The setup wizard creates the account and the database, as on macOS below.
   Node.js is downloaded from nodejs.org when an AI agent is picked.
4. Uninstalling (Apps & Features) removes the program, with one more
   administrator prompt for the firewall rules of its two programs, the
   answers to Windows' own question about them included, and asks whether to
   delete the node too: `%LOCALAPPDATA%\Sautium` (database, logs, the app and
   its downloaded components), `%APPDATA%\Sautium` (settings, account key),
   `%USERPROFILE%\.sautium` (the browser certificate of earlier versions).

### Installing the macOS build

1. Open the DMG, drag **Sautium** onto **Applications**.
2. An ad-hoc signature is blocked on first launch: open it once, then go to
   System Settings → Privacy & Security → **Open Anyway**. (Or run
   `xattr -dr com.apple.quarantine /Applications/Sautium.app` first.) A
   notarized build skips this step.
3. The first launch unpacks the app and builds its Python environment, then
   downloads Sautium's own git, ffmpeg and ffprobe (§ Sautium's macOS tools)
   and clones the newest signed release with that git — no Apple command
   line tools are needed. The setup wizard's last step, and every backend
   start until they are there, downloads Chromaprint's own fpcalc and deno's
   release; PostgreSQL 18 with pgvector comes from the release asset
   `macos-pg-<N>` (§ The macOS PostgreSQL asset). Node.js is downloaded
   from nodejs.org when an AI agent is picked.
4. The setup wizard creates the account and the database. Its MusicBrainz
   catalogue step is pre-ticked when the disk has room (~42 GB while it
   installs in the background) — untick it for a quick trial. Finishing the
   wizard starts the backend with its core packages from the release's lock; the AI models and
   the stack that runs them install in the background and are taken without
   a restart (HARDWARE-TIERS § 7). An Intel Mac runs as Nano: no model stack
   is built for it. macOS 14 is the floor (PyTorch's, the owner's D10 of
   2026-12-19).
5. In the launcher: **Add Music Folder** adds a music folder — as many as
   you like, a second disk included — and **Open Web UI** opens
   `http://localhost:18000`. On a local disk new music appears by itself
   after that; on a network share use **Scan for new**.

### Sautium's macOS tools

Since 2026-12-20 (MAC-TOOLS-1, B-510) a Mac's ffmpeg, ffprobe and git are
Sautium's own build: `scripts/macos-tools/build.sh <arm64|x86_64> <out>` on
an Apple Silicon Mac with Xcode's command line tools and pkg-config (a
build tool only), the x86_64 one cross-built there, both for macOS 14. The
x86_64 FFmpeg has none of its hand-written x86 assembly
(`--disable-x86asm`: nasm is no system tool): an Intel Mac, which runs
Nano, decodes and resamples a little slower for it. It
fetches the upstream tarballs `scripts/macos-tools/sources.txt` pins
(FFmpeg, libopus, git — each checked against its publisher's signature or
sums when pinned) and builds them unmodified: FFmpeg under the LGPL (no
`--enable-gpl`, nothing nonfree; libopus static; only macOS's own zlib,
bzip2 and frameworks linked) with the decoders, encoders, muxers and
filters the node runs; git relocatable (RUNTIME_PREFIX) on macOS's own
libcurl, zlib and libiconv. The build folder is a fixed path, so the same
sources give the same bytes: two builds packed by
`scripts/macos-tools/pack.py` (sorted names, one time, root's owner) gave
the same sha256 (the tar's bytes are the files' alone; the `.tar.xz`'s
are as well for the same xz, Python's liblzma). Each archive carries `BUILD-INFO.txt` (compiler, SDK,
sources and the configure line) and the licences.

The GitHub release `macos-tools-<N>` holds the two archives and
`sautium-macos-tools-<N>-sources.tar` (the upstream tarballs and the
scripts, packed by `pack.py`: what the LGPL and GPL ask to travel beside a
binary). Their sha256 are pinned in `desktop/downloads.ARTIFACTS`, so a new
build is a new `<N>` (`sources.txt`'s names and the pins' URLs) — never a
replaced asset, whose old bytes every released tree pins — committed, then
the owner's publish from WSL:

```bash
MACOS_TOOLS_DIR=<the folder with the three files> scripts/macos-tools-publish.sh
```

It creates the release (never marked latest), uploads the three files after
checking each against the tree's pin, and fetches each back over its public
URL and checks it again; a file already there is checked and left, and one
that differs is refused. `release.py tag` signs no release whose tree pins
a file of this repository's own releases that is not served as pinned
(`own_downloads_check`): publish before the release that carries the pins. The bootstrap installs the archive of its payload's
pin into `~/.local/share/Sautium/tools` before its first clone
(`desktop/macos_tools.py`, outside the tree a reinstall replaces); the
launcher's media step keeps it at its own tree's pin from then on.

A launcher's fpcalc is not ours: the content address takes Chromaprint's
own 1.5.1 builds on both OSes, the release image's version (the image builds
the same 1.5.1 itself since 2026-12-20, IMAGE-FFMPEG-1). Over 338 files (228
FLAC, 110 mp3/m4a/ape/dsf/wv/wav), on one Mac, its macOS build printed every
file as the release image does on x86_64, and on arm64 every file but one
mp3 — which Ubuntu's own arm64 packages, the arm64 node image's until
2026-12-20, print as the Mac does (eight files checked there), and so does
the arm64 image's own build since. Chromaprint 1.6 (Homebrew's, the official
1.6.2, or over FFmpeg 9.1) printed 75 of them otherwise — 49 of the 78
16-bit FLACs and none of the 24-bit ones — every one still the same material
(MAC-TOOLS-1-PROPOSAL.md in the private docs). A launcher on either OS runs
the pinned build alone, named to the backend as `FPCALC` in backend.env: no
fpcalc found on PATH stands in for it, and a release that moves the pin
reaches a node at its next start. Neither OS's build opens a `.dff`; the
backend decodes one through ffmpeg (each OS's has DSDIFF's `iff` demuxer and
the `dst` decoder), as it does a CUE slice. Its FFmpeg is 4.4.1, which no one
updates, so it reads no provider's bytes: a stream reaches it only as the
node's own decode (`provenance.chromaprint_stream`). That decode is the
source's own samples on fpcalc's stdin, no file between (since 2026-12-20,
IMAGE-FFMPEG-1, `provenance._run_piped`), so fpcalc resamples them with its
own FFmpeg 4.4 as it does a file it opens; Windows' build was measured
reading it (14 files, each as it prints the file, and a `.dff` as the
release image prints it); the macOS build is the same source.

### Testing installs

`scripts/test-node.sh run` (macOS) and `scripts/test-node.ps1 run` (Windows)
start the installed app against a throwaway data root — its own wizard,
database and ports, leaving the node this machine already runs alone — and
`reset` deletes it. The macOS script launches the way the Dock does, with LANG
stripped, because that is where a locale-less PostgreSQL start fails and a
terminal never will. `wipe --yes` (`wipe -Yes`) deletes the real node on this
machine: `~/.config/Sautium` (settings, account key), `~/.local/share/Sautium`
(database, logs, the app's Python) and `~/.sautium` (the browser certificate
of earlier versions)
— on Windows `%APPDATA%\Sautium`, `%LOCALAPPDATA%\Sautium` and
`%USERPROFILE%\.sautium`. Homebrew packages, the installed program, the pip
cache and `~/.cache/huggingface` are left alone.

## The installers' checksums

`scripts/release-publish.sh` writes `SHA256SUMS.txt` and signs it:
`python scripts/release.py sign-file SHA256SUMS.txt` signs under the namespace
`sautium-file` with the same `gpg.ssh.program` and `user.signingkey` as the tag
(a touch and the PIN), then verifies the signature with the launcher's verifier
against the tree's list before it keeps `SHA256SUMS.txt.sig`. A signature under
`sautium-file` can never pass for a release: a tag counts only under `git`.

A person checks a download with the daily key's line, saved as
`release_signers`. It is `desktop/release_signers` at the release's tag on
GitHub, it is in the README, and it is on the site's download page; compare
two of them. Then, beside the files:

    ssh-keygen -Y verify -f release_signers -I release -n sautium-file -s SHA256SUMS.txt.sig < SHA256SUMS.txt
    sha256sum -c SHA256SUMS.txt --ignore-missing

The first line answers `Good "sautium-file" signature for release`, and the
fingerprint it names is `SHA256:VfUGpBDGFCxAw2J4n8WNeFJj/LcrTac5Zgp73egmpqU`. On Windows
it runs as it is in `cmd` (Windows 10 and later carry OpenSSH); PowerShell has
no `<`, so there it is `cmd /c "…"`. macOS's own `ssh-keygen` verifies it too:
checking a signature needs no security key. The tests run this line against
Linux's `ssh-keygen` and Windows' `ssh-keygen.exe`.

## On GitHub

A tag that is not a release costs a launcher little. Names of any other form
are never fetched, and a tag that does not verify brings its tag object and
commit, but neither history nor trees. What a tag object names directly is
still sent whole: a pushed tag on a large blob costs that blob once.

A ruleset on tags matching `v*` should forbid deleting and updating them. A
launcher judges a moved tag as it now stands, so a moved tag never installs
anything. The ruleset makes the attempt fail visibly instead.

## Key modules

- `desktop/macos_tools.py` + `scripts/macos-tools/` + `scripts/macos-tools-publish.sh` — Sautium's own ffmpeg, ffprobe and git for macOS (since 2026-12-20, MAC-TOOLS-1): the build from pinned upstream sources, the deterministic pack, the release `macos-tools-<N>` checked against the tree's pins, and the install into the data root's `tools` folder that the bootstrap runs before its first clone and the launcher keeps at its tree's pin
- `desktop/release_images.py` + `desktop/release_images.json` — The node image a release names (since 2026-11-30): the file's parser, the runtime key over the image's inputs, the plan (pull by digest, or build with the reason), the pull under nobody's sign-in and the check that an image carries the named digest — one module the console setup, the host agent and `scripts/release.py` share, standard library only; the file is written whole by `release.py images build`
- `desktop/release_verify.py` + `desktop/updater.py` + `scripts/release.py` — Updates are signed releases: SSHSIG over git tag objects verified in Python (`ssh-ed25519`, `sk-ssh-ed25519@openssh.com` with a touch AND the PIN), the release chain (`walk_chain`, one implementation for launchers and `release.py`: each release against the list of the one before it, a fork takes nothing above it), the offer the installed list also verifies (a rewrite refused), the bootstraps' first checkout from the payload's release (`install-release`), and the maintainer's tag/verify/selftest/sign-file steps (`tag --new-root` when every key is lost)
