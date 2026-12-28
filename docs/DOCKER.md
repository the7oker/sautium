# Sautium in Docker, by hand

The Docker-by-hand operator's page: Windows with WSL and an NVIDIA card, a
Linux GPU box, a Mac. The installers and the Linux console setup are in the
[README](../README.md#install). (Moved here from the README on 2026-12-06.)

## Prerequisites

- Docker and Docker Compose
- NVIDIA GPU with CUDA support + NVIDIA Container Toolkit (Linux/WSL2 path).
  Apple Silicon and a Linux machine without an NVIDIA card (arm64 or x86-64)
  use a CPU-only variant — see below.
- An LLM provider: an Anthropic API key, or Claude Code signed in from the
  Web UI (More › AI assistant; default provider is `claude_code`); an OpenAI
  Codex sign-in works as the second selectable agent. The node keeps its
  agents' sign-ins in its own `data/claude` and `data/codex` — never your
  own `~/.claude` or `~/.codex`, whose sign-in stays yours alone.
- A Last.fm API key for metadata enrichment and scrobbling (optional).
- HQPlayer, a DLNA renderer or neither — the browser plays out of the box;
  the host's own sound device needs the desktop launcher (a Docker backend
  sees no audio devices).

## Quick Start

### 1. Clone

```bash
git clone https://github.com/the7oker/sautium.git sautium
cd sautium
```

The clone stands on the tip of `main`, which is no release. Put it on the
newest one: [Updating](#updating-a-node-set-up-by-hand), step 1, prints its
name, which goes where this line says `v<version>`:

```
git checkout v<version>
```

### 2. Configure environment

```bash
cp .env.example .env
```

Edit `.env`:
- `ANTHROPIC_API_KEY` — Anthropic key (or set `CLAUDE_CODE_ENABLED=true` and
  sign Claude Code in from the Web UI once the node is up). A node that ran an
  earlier release with `docker-compose.yml`, `.wsl.yml` or `.mac.yml` mounted
  your own Claude Code folder (`%USERPROFILE%\.claude` on Windows, `~/.claude`
  in WSL or on a Mac) — and, but for the Mac's, your Codex folder — and could
  write there: look in `~/.claude/settings.json` (hooks) and
  `~/.codex/config.toml` (`mcp_servers`, `notify`) for entries you did not
  add; the node's old Codex threads stay in `~/.codex/sessions`.
- `COMPOSE_FILE` — this node's compose file, which every `docker compose` line
  on this page then reads by itself:

  | Your machine | The line |
  |---|---|
  | Windows, `docker compose` run from PowerShell | none: `docker-compose.yml` is Compose's own choice |
  | Linux with an NVIDIA card | none |
  | Windows, `docker compose` run from a WSL shell | `COMPOSE_FILE=docker-compose.wsl.yml` |
  | macOS (Apple Silicon, CPU-only PyTorch) | `COMPOSE_FILE=docker-compose.mac.yml` |
  | Linux without an NVIDIA card: a Raspberry Pi 5, an x86-64 mini-PC | `COMPOSE_FILE=docker-compose.pi.yml` |

  A node set up before 2026-12-23 was started with `-f <its file>` and has no
  such line: add it once. Until you do, keep the `-f`: without either,
  `docker compose up -d` starts the NVIDIA file. With both, `-f` counts.
- `MUSIC_LIBRARY_PATH` — your music folder as Docker finds it, mounted
  read-only: `E:\Music` from PowerShell, `/mnt/e/Music` from a WSL shell,
  `/Users/you/Music`, `/home/you/Music`.
- `MUSIC_HOST_PATH` — the same folder as the programs on this computer name
  it: HQPlayer opens the files by it. On Windows `E:/Music`, from either
  shell; on macOS and Linux the same path as above. Set it before the first
  scan: the files are stored under it.
- `POSTGRES_PASSWORD` — database password.
- `SAUTIUM_HOST_IPS` — your host's LAN IP, so the backend accepts requests
  addressed to it (the Host guard) and phones can open
  `http://<lan-ip>:8800` (Docker can't auto-detect it from inside the
  container). Not needed with `docker-compose.pi.yml`, whose backend runs on
  the host's own network and sees its addresses; a name for the machine (a
  tailnet's) still goes here.
- `SAUTIUM_ALLOWED_HOSTS` — the name of a TLS front you put before the HTTP
  port (`tailscale serve`, a reverse proxy), if any (`SECURITY.md`).

### 3. Start services

On a Linux machine without an NVIDIA card the shorter way is `./sautium`
(below): it downloads the same image ready-made, in a few minutes. The line
here builds it on the machine, Python and ffmpeg compiled from source: 24
minutes and 15.7 GB of disk where it was measured (2026-12-27, x86-64, 4
cores), 11.3 GB of that being Docker's build cache, which is of no use once
the node runs (`docker builder prune` empties it, other projects' part
included).

```bash
docker compose up -d --build
```

On a Linux machine without an NVIDIA card `./sautium` does all of it from the clone (since
2026-11-19; `scripts/setup.py`, standard-library Python, run as yourself):
it checks the machine, writes `.env`, downloads the image its release names
(or builds it where the release names none), installs the host
agent, starts the node and prints its address with the setup code and a QR.
It reads how much the machine can carry and makes a small board a **Nano**
node — nothing analysed there, sound features taken from other nodes. It
never calls `sudo`: a step that needs root (lingering, mounting plugged
disks read-only) is printed whole for you to paste, and one you leave out is
not asked again (`./sautium --steps` prints it, and since 2026-12-27 looks
inside the music folders too for one whose permissions keep Sautium out, as a
scan's "Files not added" names it). The music folder, the
assistant and the output are then chosen in the Web UI. `./sautium status`,
`roots` (since 2026-11-22: the folders it may read music from, and
`--forget <folder>`), `pair`, `identity export|import` (the identity file),
`hqplayer` (HQPlayer Desktop on this machine, as a unit the host agent may
start and stop), `update` and `remove` are its other commands, each run in
the clone's folder: in the folder above it `./sautium` names the clone
itself ("Is a directory"). The Web UI says every one of them whole, `cd
/home/<user>/sautium && ./sautium pair`, with the folder the host agent
reports with its answers (since 2026-12-08, B-303), and "in the folder
Sautium was installed in" before the agent's first answer, or on a
`docker-compose.pi.yml` node with no host agent (since 2026-12-09, B-318).
On a Docker host `./sautium` does not serve (Windows, macOS, the GPU file on
Linux), `docker exec sautium-backend python -m pairing` prints the pairing
code's QR and its link, from any shell on that machine; such a node is
updated as [Updating a node set up by hand](#updating-a-node-set-up-by-hand)
says.

The CPU image (`backend/Dockerfile.mac`) takes three build arguments, read
from `.env` by `docker-compose.pi.yml` and by the host agent's update:
`SAUTIUM_IMAGE_MODELS=0` leaves the model stack out (the node then analyses
nothing itself and takes sound features from other nodes),
`SAUTIUM_IMAGE_ASSISTANT_CLI=0` Node.js and the assistant's two CLIs (Claude
Code and Codex: `./sautium setup --assistant claude` or `codex` carries
both, and the Web UI picks which answers),
`SAUTIUM_IMAGE_STREAMING=0` the demo channel's runtime. Each defaults to 1.

This starts PostgreSQL and the FastAPI backend; on its first start the
backend builds the schema (`desktop/migrations/001_initial.sql` plus the
numbered deltas, `backend/db_migrate.py`). The container reads its code
read-only — what the node writes lives in `backend/data/` and `data/` — and
the Web UI and the media ports answer on IPv4 alone (on a Windows host the
LAN reaches them through the host's own forward instead).

With `docker-compose.pi.yml` (Linux; Docker Engine 25 and Compose 2.24 or later) the
node can ask the machine to move it to a signed release through the host
agent (`scripts/host_agent.py`): a few user-level systemd units that check
the release with the installed tree's own verifier, take the image it names
by digest (or build it), move
the node to it, and move it back — its database too — if the new one does
not start. Install it as the user who cloned the folder (not root):

```bash
python3 -I scripts/host_agent.py install
docker compose up -d                     # the node learns of the agent
sudo loginctl enable-linger "$USER"      # once: the agent runs with nobody logged in
```

An update also writes PostgreSQL's memory lines of `.env` (the five `PG_*`
keys `docker-compose.pi.yml` reads) for the machine's memory, as `./sautium`
does — a smaller board's values, or no line where the file's defaults fit
(since 2026-11-22): a value of your own under one of those names is
replaced. Before it replaces the node's container it keeps the tail of that
container's log in `host/logs/` (the three newest stay).

Run `install` again after an update whose notes say its units changed. A
provider module you put in `backend/streaming/providers/` is named, one per
line, in `host/allowed-providers`: the agent refuses to move a tree that
holds code it does not know of.

### 4. Verify

```bash
docker compose ps
docker compose logs -f backend     # wait for "Application startup complete"
```

- **Web UI:** `http://localhost:8800/`

The first visit sets the node up: a nickname, a password, and the setup code
the backend writes at each start to its log (`docker compose logs backend |
grep "setup code"` — the last one is the live one) and to `setup_code.txt` in
the node's identity folder: `data/node_identity` (under
`docker-compose.wsl.yml`, `backend/data/node_identity`). It is eight characters, taken in any case
and with or without its hyphen (the last screen of `./sautium` shows it, with a QR that carries it);
past five wrong tries the form waits out a growing delay, and the code stays the same. The form's
optional email, once verified, gives the node its network identity at once — the only way to one
on a Nano node, which never earns it by computing. The code dies when the account's key is there, some
minutes after the account (since 2026-12-27). **A password lost before that costs the account alone**: the
sign-in page, "Finish your identity" and Profile offer **Start over**, which takes this code, and the
library, its analysis, the history, the settings and the music folders stay. Starting the node again cuts
the key being made, and its password is then asked once more: `./sautium` waits for the key before a step
that would (type `now` to go on without it); `docker compose` does not. For
another identity once the key is there, stop the stack, move that folder aside
and start it again: the node writes a new code. Keep the folder: it opens this node's backups. A node whose database names the key it signed with —
every node that started with one — then asks for that identity's nickname and
password, which bring it back (its key is made again, in the background, for
some minutes), or takes its identity file (`./sautium identity import FILE`; an
identity with no password comes back only that way), and makes another
identity only when told to.

(`/openapi.json` sits behind the request signing like the rest of the API,
so a bare browser tab gets 401 there. FastAPI's interactive `/docs` pages
are not served: they load their scripts from a CDN.)

The backend is also reachable from phones/tablets on the same Wi-Fi at
`http://<host-LAN-IP>:8800/` — list that address in `SAUTIUM_HOST_IPS`.

**On Windows with Docker Desktop** a phone may need two things more. Try it
first: where it opens the page, you need neither. Else, in a PowerShell opened
as administrator, let the port in through the Windows firewall:

```
netsh advfirewall firewall add rule name="Sautium (TCP 8800)" dir=in action=allow protocol=TCP localport=8800 profile=private
```

The rule holds on a network Windows calls Private: set your home network so in
Settings › Network & internet › Properties. If the phone still gets no answer,
Docker Desktop publishes the port on IPv6 alone there, and Windows has to
forward it, with the first address `wsl hostname -I` prints in place of
`<wsl-ip>`:

```
netsh interface portproxy add v4tov4 listenaddress=0.0.0.0 listenport=8800 connectaddress=<wsl-ip> connectport=8800
```

That address may change when Windows starts again: then run the line again. A
DLNA player, or an HQPlayer on another machine, needs the same for ports 8830
and 8831.

## Save the identity file

A node's backups open with its key alone. On a node with no password that key
is random, and once the identity folder is gone only this file brings it back:
save it before you need it, and keep it away from this machine. (On a node with
a password the same nickname and password make the key again.) Where
`./sautium` serves, `./sautium identity export` does all of this; on Windows,
macOS and the NVIDIA file three commands do, in PowerShell or any other shell.

1. Write the file. It draws a phrase for you and asks for a passphrase twice —
   that phrase or your own — then takes some minutes. Without the passphrase
   nobody opens the file, you included:

```bash
docker exec -it -u agent sautium-backend python -m desktop.identity_file export --out /tmp/identity.sautium-identity
```

2. Copy it into your home folder:

```bash
docker cp sautium-backend:/tmp/identity.sautium-identity "$HOME"
```

3. Remove the copy left in the container:

```bash
docker exec -u agent sautium-backend rm /tmp/identity.sautium-identity
```

To bring it back to a node that has no identity, with the file in your home
folder (the second command hands it to the node's user in the container, the
third asks for the passphrase):

```bash
docker cp "$HOME/identity.sautium-identity" sautium-backend:/tmp/
docker exec sautium-backend chown agent /tmp/identity.sautium-identity
docker exec -it -u agent sautium-backend python -m desktop.identity_file import --in /tmp/identity.sautium-identity
docker exec -u agent sautium-backend rm /tmp/identity.sautium-identity
docker restart sautium-backend
```

## Updating a node set up by hand

A node made with the steps above moves only when you move it: no launcher
and no host agent does it for you. (With `docker-compose.pi.yml` on Linux the
host agent does all of this itself; `./sautium` installs it.) Move it to a
**signed release** — a tag `v<major>.<minor>.<patch>` signed by a Sautium
release key — and never to the tip of `main`: a push to `main` is not a
release, and reaches no installed node.

Run each line in the folder the clone made, in the shell your `docker
compose` runs from: on Windows, PowerShell for `docker-compose.yml`, or the
WSL shell for `docker-compose.wsl.yml`; a terminal on macOS and Linux. The
lines are the same in all of them.

**1. Fetch the releases, and name the newest:**

```
git fetch --tags origin
git for-each-ref --count=1 --sort=-v:refname --format='%(refname:short)' 'refs/tags/v*'
```

The second line prints the newest release's name, `v` and three numbers: put
it where the lines below say `v<version>`.

**2. Check that the release holds what your checkout runs:**

```
git log --oneline v<version>..HEAD
```

It prints nothing when the release holds everything your checkout has. Any
line it prints is a commit your checkout has and the release does not — a
clone of `main` made after that release, or a change of your own: stay
where you are until a newer release. An older tree must not run on a
database that newer code has already changed.

**3. Check the release's signature against the keys your checkout trusts:**

```
cp desktop/release_signers .git/release_signers
git -c gpg.ssh.allowedSignersFile=.git/release_signers verify-tag v<version>
```

The first line keeps your checkout's list of release keys as it is now,
before the release you take brings its own; inside `.git` it stays out of
the tree. The answer to trust reads `Good "git" signature for release with
ED25519-SK key SHA256:…` (`for recovery` names the recovery key, on the same list).
Anything else is a no: `Good "git" signature with … No principal matched`
is a valid signature by a key that is not on your list, and `cannot verify a
non-tag object` is a tag nobody signed. Then go no further.

What this checks, and what it does not: one tag, against the keys your
checkout already holds. The launcher and the host agent do more: they walk
the chain of releases, each one checked against the key list of the one
before it. That walk follows a change of keys, and this check does not.
After such a change a genuine release is refused here; the release notes on
GitHub say which release changed the keys. Take that release first, by these
same steps, then the newer one: each is then checked against the list the
release before it brought. Where a Python 3 with the `cryptography` package
runs, `python3 scripts/release.py verify <version>` (without the `v`) walks that chain as the
launcher does. Without a starting point recorded in this checkout, it takes
the chain's root from the first key list in `main`'s history as `origin`
serves it, and says so.

**4. Stop the node, move to the release, and start it:**

```
docker compose stop backend
git checkout v<version>
docker compose up -d --build
```

Each `docker compose` line reads your compose file from `.env`
([step 2](#2-configure-environment) says which line that is, and what to do
on a node that has none). The node
reads its code from the folder as it runs, so it stops before the folder
moves. It rebuilds its image from the release's tree and brings its
database's schema up to the release at its start. Should the build fail,
`git checkout -` takes the folder back and `docker compose up -d` starts the
node as it was: its database has not
moved. Later releases are taken the same way: the checkout stays on the
release's tag until you move it again.

## Troubleshooting

- **GPU not detected** — verify the runtime:
  `docker run --rm --gpus all nvidia/cuda:12.0.0-base-ubuntu22.04 nvidia-smi`.
- **Phone can't reach the Web UI** — confirm `SAUTIUM_HOST_IPS` lists the host's
  LAN IP (the Host guard answers any address that is not the node's own with
  a 421: a page that says how to open the node, since 2026-12-23), then
  `docker compose up -d`: Compose reads `.env` when it makes the container, so
  a `docker restart` keeps the old value. A Mac, WSL or Pi node needs its
  `COMPOSE_FILE` line there first ([step 2](#2-configure-environment)). On
  Windows see [step 4](#4-verify) for the port and the firewall.
- **"Claude Code is signed out" / "Codex is signed out"** (the assistant
  says so, gear research waits for Claude Code, a notice names it and an
  amber trail leads to the Sign in button) — the node's own `data/claude` or
  `data/codex` holds no working sign-in: its tokens expired or were revoked,
  or the node has not been signed in yet. Sign in from More › AI assistant;
  the node picks it up without a restart.
