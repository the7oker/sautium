# HQPlayer with Sautium: setting it up

Sautium plays through HQPlayer Desktop 5 or 6 and HQPlayer Embedded 6: it
keeps the queue, mirrors it into HQPlayer's playlist, and sets the filter,
modulator, mode and rate and the matrix profile from its HQPlayer screen; its
assistant sets the filter, the modulator, the matrix profile and convolution,
never mode or rate. HQPlayer itself — its licence, and its output device on Windows
and macOS — is set in HQPlayer's own window. (Checked against the code on
2026-12-05.)

## 1. HQPlayer Desktop on the computer Sautium runs on (Windows, macOS)

1. Install and start HQPlayer Desktop, and register its licence in its own
   window.
2. In HQPlayer's settings, turn on **Allow control from network**. The
   picker's scan finds HQPlayer only with it on, and a Sautium node running
   in Docker reaches HQPlayer over the network even on the same computer.
3. In Sautium, open **More → Audio output**. The scan lists HQPlayer as
   "HQPlayer Desktop · ‹its name›". Tap it: it is now the output.

HQPlayer on the same computer opens your files by their path; nothing has
to be shared or forwarded.

## 2. HQPlayer Desktop on a Linux node (Raspberry Pi, a Linux box)

On a node set up with `./sautium`, Sautium can start, stop and restart
HQPlayer and change the settings its control protocol does not reach.

1. Install Signalyst's HQPlayer Desktop package for your system (as root).
2. In the Sautium folder, run:

   ```
   ./sautium hqplayer
   ```

   If one of your own user services already runs HQPlayer, Sautium uses that
   one and never changes it (`--unit <name>` picks one where you have
   several). Otherwise it makes `sautium-hqplayer.service` — HQPlayer with no
   display, its memory capped by this machine's — and asks once whether
   HQPlayer starts with the computer (`--at-boot` / `--no-at-boot` answer
   ahead). Under 6 GiB of memory (a 4 GB board) no service is made.
3. Follow the root line it prints, if any: on a Raspberry Pi, the memory
   controller the cap needs. HQPlayer keeps running after you sign out only
   with lingering on, whose root line `./sautium` prints.
4. Register HQPlayer's licence in its own window.
5. Pick HQPlayer in **More → Audio output**. If the scan does not list it,
   turn on **Allow control from network** in HQPlayer and press **Rescan
   network**, or use **Add device by address** with `localhost`.
6. With the host agent installed (`./sautium` does it), **More → This
   machine → HQPlayer on this machine** starts, stops and restarts it
   (HQPlayer's screen has a row to it under Connection), and HQPlayer's
   screen shows **HQPlayer's own settings**: Output (the DAC it plays to), its start
   settings (**Use what it plays with now** — the filters, shaper and rate it
   comes back with after a restart or a reboot), DAC bits, Adaptive rate, the
   output's DSD and buffer settings, Direct SDM, Multicore DSP, Log, and
   Control from network while it is off. HQPlayer restarts to take a change.

`./sautium hqplayer --forget` hands HQPlayer back: a service Sautium made is
removed, one of yours is left as it is. Run `./sautium hqplayer` again after
any change to how HQPlayer is installed.

If the DAC is unplugged while HQPlayer plays, HQPlayer stops answering until
it restarts. Sautium says so while the DAC is away, and restarts HQPlayer
when the DAC comes back if HQPlayer still does not answer.

## 3. HQPlayer Embedded, or HQPlayer Desktop on another computer

1. Turn on **Allow control from network** in HQPlayer.
2. Open **More → Audio output**. The scan lists it. If it does not, use
   **Add device by address** with its IP address (a Docker node cannot
   resolve `.local` names). A DHCP reservation in your router keeps the
   address stable.
3. Tap it to make it the output.

An HQPlayer on another computer fetches each track from Sautium's media
proxy, so Sautium's computer must let the LAN in on that port (section 4).

**Its own library.** An Embedded box or a second computer has music of its
own. Once it is the output, open its HQPlayer screen (the gear on its row in
the picker). The block at the bottom offers **Import library**: it shows how
many files the library lists and how many are new, and imports only when you
confirm. Its albums join your library as copies held at that HQPlayer, and
play from it while it is the output; while another output plays, a track you
have only there plays as a stream, like music you do not own. **Sync
library** reads it again, **Rescan** also forgets what it no longer lists,
and **Forget this library** removes its copies. The box's own web interface
(port 8088) is where its library is configured and scanned.

**HQPlayer 5 and 6.** Both work through the same client. HQPlayer 6 reports
a fingerprint of its library, so Sautium syncs it again only when it
changed. HQPlayer 5 has none: Sautium knows it by its address, so keep the
address fixed; it syncs its whole library each time it connects to it, and
when you press Sync library.

## 4. Ports and firewalls (LAN only)

| Where | Port | What for |
|---|---|---|
| HQPlayer's computer | TCP 4321 in | control |
| HQPlayer's computer | UDP 4321 in | the picker's scan (without it, add HQPlayer by address) |
| HQPlayer's computer | TCP 4322 in | the peak meter on the HQPlayer screen |
| Sautium's computer, when HQPlayer is elsewhere | TCP 8830 in (a Docker node), TCP 8832 in (the Windows or macOS app) | the tracks HQPlayer fetches |

On Windows the Sautium app creates its own firewall rule for 8832. Never
forward any of these ports to the internet: the media port serves audio on
the LAN behind unguessable links and is not meant for anything beyond it.

## 5. When HQPlayer is not found or does not play

- **Not in the list:** turn on Allow control from network and press Rescan
  network, or add it by address. Check that its firewall lets UDP and TCP 4321 in.
- **"Not answering":** its control port refuses Sautium — closed, blocked, or
  an Embedded box whose trial half-hour is over while the scan still sees it.
  In the list before you pick it, that row reads "Found, but its control is
  closed". Open the port, or restart or register the box.
- **Commands refused:** while it has no internet access, HQPlayer 6 refuses
  every change from a client that does not authenticate, and Sautium's does
  not. Give HQPlayer's computer internet access.
- **A track did not play:** the HQPlayer screen's Diagnostics and the Why
  sheet quote HQPlayer's own reason. For a Docker node to read the log of an
  HQPlayer on the same computer, set `HQPLAYER_DATA_DIR` in `.env` to
  HQPlayer's folder (`C:\Users\<you>\AppData\Local\HQPlayer` on Windows,
  your home's `.hqplayer` on Linux and macOS) and recreate the container. On
  Linux, `./sautium` and `./sautium hqplayer` write that line for you.

## More

- [docs/HQPLAYER_KNOWLEDGE_BASE.md](docs/HQPLAYER_KNOWLEDGE_BASE.md): what
  the modes, filters, modulators and rates are, and the advice that has a
  source.
- [docs/HQPLAYER_INTEGRATION.md](docs/HQPLAYER_INTEGRATION.md): how Sautium
  drives HQPlayer, for contributors.
