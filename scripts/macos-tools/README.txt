Sautium's macOS tools

bin/ffmpeg, bin/ffprobe  FFmpeg (LGPL-2.1-or-later) with libopus (BSD-3-Clause)
git/                     git (GPL-2.0)

Each is built from the unmodified upstream source with the configure lines in
BUILD-INFO.txt, by scripts/macos-tools/build.sh in Sautium's repository
(https://github.com/the7oker/sautium). The exact source tarballs are published
beside this archive in the same GitHub release, as the sources asset; the
licences are in licenses/. To relink or rebuild with changes of your own, run
build.sh on those sources.
