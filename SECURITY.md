# Security

Sautium is a single-user home appliance: one node, one account, reachable on
the owner's LAN and — for the peer network only — on the internet. This page
states the model, what it defends against, and what it deliberately does not.

## Reporting a vulnerability

Use GitHub's private vulnerability reporting on this repository (Security →
Report a vulnerability). Please do not open a public issue for a security
problem; the maintainer answers reports there.

## Audit it yourself

The tree is source-available, so none of this page has to be taken on
faith. `docs/AUDIT.md` is a ready-to-paste prompt for an AI coding agent (or
a checklist for a person) that clones the repository at one commit and
checks the code against this page: every outbound destination and listening
port, every credential in the tree, the one-full-listen demo ledger, the
sync gate that drops unsigned records, the support-diagnostics switch, and
the provenance of a downloaded installer through its payload stamp. A
discrepancy that weakens the model is a vulnerability report (above); one
that does not is an ordinary issue.

## Surfaces

| Surface | Bind | Authentication |
|---|---|---|
| Web UI and API (backend, 8800; launcher 18000) | all IPv4 interfaces, plain HTTP | HMAC-SHA256 request signing with the node's device token — one for the node, derived from a random id of its account and an epoch, so Sign out › "All other devices" ends every other browser at once (the one that asks takes the new token, under the token it signed with: since 2026-12-13 a request whose token another sign-out ended on its way moves nothing and takes none, and since 2026-12-14 every signed request has its token checked again once its body is in, before it runs, and every change that outlasts a sign-out — the AI key, an agent's sign-in, the account email, an invite link with rights, the ListenBrainz token, Accept of the network's terms, the machine's stop, restart and turn-off, and the friend acts that let a stranger in (an invite by email, decided since 2026-12-21 before its mail goes; an add, Add back, an unblock) — once more at its write, in one step with every sign-out, so such a change whose write had not run when the sign-out landed never runs (every such change but the friend acts is said on every page); and since 2026-12-14 what a token started that outlasts its request ends with that token: an open event stream (the player, the notices, the Library's words, a chat reply), an agent's sign-in under way, a Last.fm connection under way (its page, which carries the callback's nonce, told only to the one that started it), and since 2026-12-21 an assistant's chat turn under way (an API provider stops before its next tool or model call; an agent CLI is killed with the servers it started, whose tools reach the node under the host's key) — every paired browser holds the one token, so the owner's own turn or sign-in under way ends at his own sign-out too; "This device" only makes a browser forget it, and revokes nothing) — earned once with the account password (checked by a sign-in hash kept beside the identity, never by deriving the key), a pairing code the host carries in a QR code and a link (the launcher's window and "Open Web UI"; a Docker node's console, `./sautium pair` or `python -m pairing` in its container), or — since 2026-12-13 — a sign-in link Profile › Add a device makes as it opens on a paired browser (one use, five minutes, one at a time; its use, with the address that used it where the node sees it, said on every page; never a word for a change of who the node is), through an exchange boxed end to end (NaCl box to a per-exchange key the node's identity signs; the browser pins that identity on first sign-in); 60 s replay window |
| Media proxy and DLNA eventing (8830/8831; launcher 8832/8833) | all IPv4 interfaces, plain HTTP; for the LAN (the owner's own tailnet counts as his LAN), never forwarded | unguessable tokens — an owned file's is an HMAC of its path under the node secret and serves that file from the first time a queue hands it out until the node restarts, never the library at large; a stream buffer's and a cover's are random, a cover's kept for the last 48 covers; the DLNA event listener has no token and takes events only for subscriptions the node made, so many and so large — exist because HQPlayer, on this machine or on another one on the LAN, and DLNA renderers cannot sign requests |
| Peer surface (launcher: a random port in 20000–29999, UPnP-mapped; Docker: 8801, UPnP-mapped by a host-networked node, else forwarded by hand) | internet, TLS pinned to the node's Ed25519 key | per-IP limits (a Docker Desktop node's: § Threat model); sync pulls are open by design, but lyric vectors', which carry the asker's signed acceptance of the network's data terms (`X-Sautium-Terms`, checked per request, never stored); chat, relay and diagnostics need an invite-code↔pubkey binding plus timestamp-bound Ed25519 signatures |
| Peer discovery (DHT `19001`, UDP and libtorrent's TCP on the same port; launcher: peer port + 1; LAN discovery `19002/udp`, the launcher and a host-networked Docker node) | all interfaces | none — public DHT announces and a LAN JSON broadcast carry no secrets; everything that follows goes through the peer surface |
| PostgreSQL (5432; launcher 15432) | loopback only | — |
| Host agent (a Docker node on Linux, `scripts/host_agent.py`) | no port | the node asks by the name of an empty file — `check`, `update`, `diagnostics`, and for HQPlayer Desktop on the machine `hqplayer`, `hqplayer-start|stop|restart` (the one unit the host recorded, never one a request names) and `hqplayer-set.<key>.<value>[.<key>.<value>…]` (one name a batch, at most 240 bytes; each value of the agent's own allowlist, no volume key, written to HQPlayer's files with it stopped), and since 2026-12-12 `reboot` and `poweroff` (the node's stack stopped first, then logind's act under a polkit rule the person installs, granting this user the two acts alone and never one past another user's inhibitor) and `stop` (the node's stack stopped the same way, the machine left on; no rule) — in the one folder of the agent's it can write; the agent reads no content, opens nothing there but by handles, and answers through the Web UI port on loopback, signed with a key of the channel's own that signs nothing else |

A Docker node runs its code read-only (since 2026-11-15): a node that could
write the tree it runs from could stop an update, outlive it, or choose the
next image built from it. What it still writes — its database, its data
folders, its caches, its assistant's own folder — is treated as untrusted
to run: each process runs the yt-dlp build in its cache only after checking
it again against yt-dlp's release key, and its assistant CLIs read no settings, hooks or instructions
from their own folders: Codex's instructions and skills there are removed before each run, and Claude
Code works in a folder the image made root's (since 2026-12-02).
Its assistants' sign-ins live in its own folders, never in the person's own
`~/.claude` or `~/.codex`, which the node cannot reach (since 2026-11-16).
A published image carries Codex and no Claude Code, whose terms do not let
Sautium redistribute it (since 2026-12-02): the first time the person picks
it, the node fetches from npm the platform package its release's lockfile
pins, and runs it only while it matches that lockfile — the kept tarball's
sha512 and the binary byte-equal to the tarball's member, checked again
whenever the file has changed since (`backend/agent_install.py`); no script
of the vendor's runs.
A node that was fully controlled can still keep its database and data as it
left them, and so make a new release fail its start and come back to the
one before; that is the limit of an update made on the node's own
machine. It can rewrite its assistants' chat history too, so resuming a
conversation it held then carries what it left in it; a new conversation
starts clean (an accepted limit: no key the node holds can prove otherwise).
A node that was fully controlled can turn its machine off, on a Linux host
where the person installed the rule for More › This machine's Turn off
(since 2026-12-12): the machine stays off until someone turns it on — an
accepted limit, the same as stopping the node, which such a node can do
anyway (More › This machine's Stop Sautium is that act, and needs no rule).
The agent makes neither machine act within 10 minutes of the machine's
start: not a bound on such a node, which can stop itself anyway, but a net
under a request stuck or replayed — each is spent once, by the boot's id —
that would otherwise restart a headless machine at every start. The Compose files for macOS and WSL publish the Web UI and the
media ports on IPv4 alone — published with no address, Docker answers on
IPv6 as well, which a router passing IPv6 would put on the internet. On a
Windows host with Docker Desktop the LAN reaches them through the host's own
forward and firewall, which hold the IPv4 address themselves, so that file
publishes them with no address. The
Linux file runs the backend on the host's network: the node binds its ports
itself, and the container holds no capability beyond the few its entrypoint
needs to hand its folders over and drop root — none that would let it read
or forge the LAN's traffic. On the host's network the node also reaches
what this machine serves on its own loopback; keep nothing there that trusts
any local process (an unauthenticated Docker API, an admin page).

Every HTTPS request the node's own code makes verifies the server through
the operating system's own trust (since 2026-12-02, `desktop/tls_trust.py`):
the platform's verifier through `truststore` — Windows' chain engine,
macOS's Security framework, Linux's system store — and certifi's bundle
where it cannot run. The exceptions are named, each with its reason, by a
test that holds every client to the policy (`tests/test_tls_trust.py`): the
peer surface's pin to the node key, the node's own loopback, a LAN device's
plain-HTTP surface, and three probes of a peer surface's self-signed answer
(a LAN address's, this machine's own) that trust nothing it says. What
fetches through a TLS stack of its own — the model downloads, the yt-dlp
build, the agent CLIs — verifies with its own roots; git and pip ask the
system's too.

The table lists what listens. One thing only sends: opening the Output
picker (or Rescan) asks the LAN for players — an SSDP M-SEARCH to UDP 1900
and HQPlayer's `<discover/>` datagram to UDP 4321, unicast to every address
of the node's own subnets and, on a natively run node, to the online peers
of its tailnet (since 2026-09-28). The datagrams carry no identity and no
secret; an HQPlayer's control port (TCP 4321) is then spoken to in the
clear, as its protocol requires, and only on the LAN; a renderer's
description is read over plain HTTP where it answered and, since
2026-12-01, at every address the node already remembers a renderer at.

Design rules: the device token lives in `localStorage`, which is per-origin,
so a foreign page cannot forge a signature (CSRF); a client-supplied `Host`
is never resolved and only the node's own addresses pass the unsigned
whitelist (DNS rebinding); no credential crosses the network in the clear —
the token never travels, and the exchange that earns it is boxed, as is,
since 2026-11-18, every other secret typed in the Web UI (an AI provider's
key, a sign-in's code, the email's code, a friend's invite link pasted to
add them); a paired browser is the owner (since 2026-12-01): only a change
of who the node is asks again — the account's password, the host's
pairing code on an account with no password, or (since 2026-12-27) the
host's setup code to start over an account whose key was never made, which
nothing in the network knows — and the changes that act
outside the node and outlast every sign-out (the account email, an
invite link with rights or any widening of a link, the AI key, an agent's
sign-in) ask for nothing more, but each is said on every open page until it
is seen, with its time and, where the node sees it, the address it came
from, and is undone where it is said; the screen that holds it shows when
it was last set from a page (a link, when it was made); a sign-in started
on a page is told as that page's own, whoever finishes it; a sign-in link
that signed a device in (since 2026-12-13) is said the same way, undone by
signing out every other device;
the peer
surface writes to P2P tables only and never reveals configuration or
secrets; a source address is a signal, never an authentication input.

Every page of the Web UI carries a Content-Security-Policy
(`backend/csp.py`) that names the node's own origin alone — for its scripts,
styles, typefaces, images, media and API calls — and allows no frame around
the page; the browser is also told not to look up the hosts of the page's
links before one is followed. Enforced since 2026-11-03, after a
report-only stage from 2026-10-25: a browser refuses a load from elsewhere, or a frame around the
page, and reports it to the node's log. Every answer of the port also says
`Cross-Origin-Resource-Policy: same-origin` (since 2026-12-23): a browser
shows none of its pictures inside a page of another site.

The cover pictures take no signature, since an image tag cannot make one.
Whoever is on the LAN can ask for them, and gets pictures alone: they are read
on a few threads of their own, however many are asked for, and nothing is
looked up at Wikimedia for them (both since 2026-12-23) — a page asks for an
artist's photo by a signed request.

There is no TLS on the Web UI, by design: a certificate a stock phone trusts
cannot exist for a private address (public CAs may not issue one, and a
name that resolves to one is blocked by many routers), and a self-signed one
only produced the warning. TLS for the Web UI is a front with a real name —
Tailscale Serve, a reverse proxy — terminating in front of the plain-HTTP
port; list that name in `SAUTIUM_ALLOWED_HOSTS`, also for a front that
rewrites `Host`: the policy's reports name the page by it.

## Threat model

Defended: internet scanners (nothing but the peer surface is forwarded);
hostile devices on the LAN (they get the page and must pass the password or
PIN); a listener on the LAN (it sees signatures with a 60 s life, never a
credential or the token); a node that changed under a browser between two
sign-ins (the browser pins the node's identity at sign-in and asks before
signing in to another); DNS rebinding; peer impersonation (TLS pinned to the
node key); data poisoning over the peer network (author signatures,
content-addressed analysis, recomputation as the detector —
`docs/design/P2P-SYNC-INTEGRITY.md`); a push to the repository that the
maintainer did not intend — a leaked token, a phished login, a misled agent
holding the push credential. An installed launcher takes only a release tag
signed along the release chain — each release by a key on the list of the
release before it, the first by its own installed list — and only one that
descends from what it runs; a security-key signature also needs the key's PIN
(`docs/RELEASING.md`). A rotation therefore revokes a stolen key for every
launcher, also one still below the rotating release; a tag the stolen key signs
beside it is a fork, which stops those launchers until the tag is deleted. The
installers' `SHA256SUMS.txt` is signed by the same key.

A node behind a NAT is relayed by up to two other nodes and the project's
own; a relay is not an anonymity layer — it hides a node's address only from
the senders of its chat. Since 2026-12-01 a relay carries a node only while
it needs one: it connects back to the port the node announces and lets one
that answers go, and it lets a node go that more than three other relays
already prove they carry (each holds the node's own signed voucher, found
under a key derived from the node's own key), so one node key takes at most
four places. A modified node that does not answer the connection back still
holds one of its four; one that makes a new identity for each relay pays the
identity gate's price for each. Since 2026-12-20 a node hands its voucher to
at most three relays besides the project's at once, so relays it dialled
that refuse it and keep the voucher cannot make the relays that do carry it
let it go. That is narrowed, not closed: an account signed in on two
machines has one key and two such limits, and a node older than this has
none.

The password against a guess at home: the key is derived from the nickname
and the password (Argon2id at t=8000 over 128 MiB — minutes a guess on a
desktop CPU, a few seconds on a top GPU), and an invite code, `/health`, a
birth certificate or a share file fixes it, so whoever holds one can test
guesses at home, unseen and without a limit. The password is the only
protection. The disk is not: it holds the key itself (or an identity file
does, under its own optional passphrase), and whoever holds the key opens the
node's backups, which are keyed on it. The node refuses
one that a single GPU would find within about an hour at the key's cost,
asks the person's own word up to about a year, shows the time — in the Web
UI once the field is left, the node asked then and never at a keystroke, whose
count would tell a listener on the LAN the password's length (since
2026-12-01); in the launcher's window, which asks nothing over the network, as
it is typed — and offers a generated phrase first
(`desktop/password_strength.py`).
Personal facts — a pet's name, a date — are not in its dictionaries.

Accepted, out of scope: an active party on the network path between a
browser and the node — one that can answer in the node's place. The page
itself rides plain HTTP, so such a party can take a paired browser's device
token at any page load, and the password typed at a sign-in. Against it: a
TLS front with a real name (Tailscale Serve, a reverse proxy), or not opening
the Web UI on a network you do not trust; a targeted attacker on the LAN who
holds the account password; a tailnet shared with other people, which is a
LAN with those people on it; whoever holds a paired browser, or a script running in the page —
they can do what the owner can, the four outward changes above included,
and can mark their report seen as the owner's own pages do, leaving the time
on the screen that holds the change as its trace; so pair only devices you
would trust as yourself (the device's own lock protects the token); what the API and the music say, which a device on the same network
can read off the plain-HTTP traffic; a malicious process or browser
extension on the host (any process running as the user can read the signing
secret); a compromised build of the client. Exposure beyond the LAN — a
"headless" mode, multiple users — is outside this model: it would need real
per-user credentials, not only a TLS front.

Lost a device: remove it from your tailnet, if it is in one, then press
**Sign out** › **All other devices** on another device and sign in again on
the others — with the account password, a pairing code from the machine
that runs the node, or a sign-in link made on the device you kept (Profile ›
Add a device).

Never turn on Tailscale Funnel, or any other public route, for a Sautium
node: the Web UI and the media ports are built for your LAN and your own
tailnet, not for the open internet. On Linux, `./sautium status` warns when
Funnel is on.

A Docker node on Docker Desktop (Windows, macOS) whose peer port is forwarded
to the container sees every peer as one address — the one Docker's forwarder
connects from — so its per-address limits are one limit for the whole network
there: 60 requests a minute (a peer's first walk of a few thousand tracks
takes about 50), 60 `/health` probes, 20 wake streams, and five failed
identity proofs an hour, after which the node verifies no new identity for
the hour. Its connection, body and build shares already count that address
as many peers, so nothing more is exposed; such a node serves the network
slowly, and a stranger can hold back its first contacts for an hour. A
launcher, a node on Linux and a node behind a trusted front that passes the
peer's address (`P2P_TRUSTED_FRONT`) see each peer's own.

The chat assistant's instructions hold the product's own text alone (since
2026-11-19): what is playing, the queue and the output's name reach the model
only as the answer of a tool, `get_player_state`, which marks each name and
title as data. Its other tools and its database queries return names,
titles and biographies as they are — in a tool's answer, never in its
instructions. That narrows what such text can make a model do; it does not
make a model immune, which is why the assistant's tools are bounded as well:
a fixed list per call, and a database role that writes nothing and reads the
tables `desktop/db_init.ASSISTANT_READS` names. They hold the catalogue and its
analysis, and of the owner's own: the paths of his files and folders, his
listening history, the lyrics the node fetched, what Last.fm answered, his gear
and his notes on it, HQPlayer's settings and measurements, and which tracks he
auditioned. No key, password, setting beyond the output's, friend, message or
conversation is among them. Whatever a tool returns goes to the AI provider the
owner signed in with.

## Secrets

The node's Ed25519 identity and the API signing secret live in the identity
directory with owner-only permissions. The repository ships no credentials —
since 2026-12-10 (LASTFM-WORKER-1) not Last.fm's key either: the network's
Worker (`worker/lastfm.js`) holds it as its own secret, and a node reaches
Last.fm only through it, by its birth certificate and its key's signature;
`.gitleaks.toml` allowlists the key the releases before shipped, in the
history alone, the master's public token id, the test
vectors and fixtures, npm's registry signing keys (public by design; a test
fixture of the agent pins' check), and one type annotation — none of them a
secret.
