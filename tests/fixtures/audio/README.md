# Audio the tests read but the node's ffmpeg cannot write

The node's FFmpeg encodes only what the node writes (FLAC, Opus, ALAC, PCM;
`backend/Dockerfile.mac`, the `ffmpeg` stage). A test that needs an MP3, an
AAC or a WavPack file takes one of these files. Each is a signal FFmpeg
generated (a sine or noise), so it is our own material. Each was made on
2026-12-20 with Ubuntu 22.04's `ffmpeg` (FFmpeg 4.4.2, LAME 3.100), with
`bx="-fflags +bitexact -flags:a +bitexact"`:

| File | Read by | Made with |
|---|---|---|
| `tone.mp3` | test_canon_classical_reader_db, test_composer_credits_db | `ffmpeg -f lavfi -i sine=frequency=440:duration=2 -ar 44100 $bx tone.mp3` |
| `tone.m4a` | test_composer_credits_db | `ffmpeg -f lavfi -i sine=frequency=440:duration=2 -ar 44100 -c:a aac $bx tone.m4a` |
| `tone.wv` | test_composer_credits_db | `ffmpeg -f lavfi -i sine=frequency=440:duration=2 -ar 44100 -c:a wavpack $bx tone.wv` |
| `stereo.wv` | test_dlna_backend | `ffmpeg -f lavfi -i sine=frequency=1000:sample_rate=44100:duration=0.5 -ac 2 -c:a wavpack $bx stereo.wv` |
| `noise.mp3` | test_hqp_stream_end | the 12 s of stereo noise that test's `music` fixture makes as `a.flac` (`anoisesrc` pink, seed 1, and white, seed 2, merged, 16-bit), then `ffmpeg -i a.flac -c:a libmp3lame -b:a 64k $bx noise.mp3` |
