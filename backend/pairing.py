"""The pairing code and its QR, from inside a Docker node's container (SEC-S5 §18).

    docker exec sautium-backend python -m pairing

Every compose file names the backend's container so: it runs from any shell
on the machine, with no compose file named. For the nodes the console
(`./sautium pair`) does not serve — Docker Desktop on Windows or macOS, a
Linux node set up by hand: the code an anonymous
node's browsers sign in with (the master's included — one logic for every
node), asked of the node's own API on loopback and signed as the host with
the node's API secret, as the launcher and the console sign.

`present` is the one presentation of a printed QR: the code first, its value
as text under it — the QR is for a phone, the text for a browser on the same
machine. This command uses it, and the console draws its QRs with this
same function, read from the checkout and run in a container of the image
that sees no network (scripts/setup.py `qr`). So this module imports the
standard library and `qrcode` alone at its top.
"""

import io

# The Web UI's port as a device reaches it: every compose file publishes it
# there (the Linux file's node binds it itself), whatever the container
# listens on behind a bridge
PUBLISHED_WEB_PORT = 8800

# What pairing gives, said wherever a device is paired (STEP-UP-PIN-1 §7.3:
# a paired browser is the owner — the node cannot tell paired browsers apart,
# and nothing it does asks again but a change of who the node is). The same
# words in the console's `./sautium pair` (scripts/setup.py), the launcher's
# window (desktop/launcher.py) and the Web UI's "Add a device"
# (app-shell.js); tests/test_pairing_words.py holds them to this one.
PAIRED_DEVICE = ("A paired device can do everything you can here. Pair your own devices, "
                 "and those of people you trust as yourself.")


def present(text: str) -> str:
    """`text` as a QR of block characters, then `text` itself on a line of
    its own after a blank one."""
    import qrcode
    code = qrcode.QRCode(border=2)
    code.add_data(text)
    code.make(fit=True)
    drawn = io.StringIO()
    code.print_ascii(out=drawn, invert=True)
    return drawn.getvalue().rstrip("\n") + "\n\n" + text + "\n"


def main() -> int:
    import hashlib
    import json
    import os
    import secrets
    import sys
    import time
    import urllib.error
    import urllib.request
    from pathlib import Path

    import device_links
    from auth_hmac import sign
    from config import settings
    from desktop import proxies
    from desktop.config_manager import in_container
    try:
        secret = (Path(settings.p2p_identity_dir) / ".api_secret").read_bytes().strip()
    except FileNotFoundError:
        print("This node has no API secret yet: start it first.", file=sys.stderr)
        return 1
    path, port = "/api/auth/pin", os.getenv("UVICORN_PORT", "8000")
    ts, nonce, digest = str(int(time.time())), secrets.token_hex(16), hashlib.sha256(b"").hexdigest()
    signature = sign(secret, "GET", path, ts, b"", nonce)
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        headers={"X-Sautium-Ts": ts, "X-Sautium-Nonce": nonce, "X-Sautium-Body-Sha256": digest,
                 "X-Sautium-Sig": signature})
    try:
        with proxies.opener().open(request, timeout=10) as response:
            code = json.loads(response.read(65536))["code"]
    except urllib.error.HTTPError as e:
        print(f"The node gave no pairing code ({e.code}): {e.read(400).decode('utf-8', 'replace')}",
              file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError) as e:
        print(f"The node does not answer on its own port: {e}. Is it running?", file=sys.stderr)
        return 1
    addresses = device_links._own_addresses()
    host = addresses[0]["address"] if addresses else "127.0.0.1"
    print("Open on the other device within a few minutes:\n")
    # A launcher's node is reached on the port it listens on
    published = PUBLISHED_WEB_PORT if in_container() else port
    print(present(f"http://{host}:{published}/#pair={code}"))
    print(PAIRED_DEVICE)
    return 0


if __name__ == "__main__":
    from desktop.config_manager import bootstrap_launcher_env
    bootstrap_launcher_env("pairing")
    raise SystemExit(main())
