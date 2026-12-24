""""Add a device" (PI-NODE-2B §4.2): this node's own addresses as links, each
with its QR code, for the device that is not signed in yet.

Since 2026-12-13 (B-424) each link carries the code of a sign-in link the
page had the node make as it opened (`#pair=`, as the host's own QR carries
its code; routers/auth.sign_in_link, device_auth.mint_link): the other
device signs in at once, on every node, whatever the account. The console's
`python -m pairing` reads the same addresses for the host's own code.
Nothing here mints: `links` draws the code it is given.

An address is one of this machine's own, read from its interfaces: where
the backend runs on the host's network (the Linux compose file) or under the
launcher. A bridged container sees only its bridge, so there the host's
addresses are the ones its compose file was told (SAUTIUM_HOST_IPS). A
tailnet address is named as such only on an interface called `tailscale*`:
its range, 100.64.0.0/10, is also a phone tether's and a carrier's.
"""

import os
from typing import Dict, List


def _own_addresses() -> List[Dict[str, str]]:
    """{address, kind} for each IPv4 address a device could reach this node
    at: `lan` (a private address) or `tailnet`."""
    from claude_code_runner import IN_DOCKER
    from config import settings
    if not IN_DOCKER or settings.sautium_host_network:
        from desktop.home_network import own_addresses
        return [{"address": own.address, "kind": own.kind} for own in own_addresses()]
    from desktop.machine_tier import home_address
    # A bridge's own address is no door from outside: the host's are told
    told = {raw.strip() for raw in os.getenv("SAUTIUM_HOST_IPS", "").split(",")}
    return [{"address": address, "kind": "lan"} for address in sorted(filter(home_address, told))]


def qr_rows(text: str) -> List[str]:
    """`text` as a QR code: its modules row by row, '1' dark, with no quiet
    zone (the page draws its own margin). The page renders it as inline SVG —
    no image is fetched, so the page's content policy needs no exception."""
    import qrcode
    code = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M, border=0)
    code.add_data(text)
    code.make(fit=True)
    return ["".join("1" if dark else "0" for dark in row) for row in code.get_matrix()]


def links(port: int, pair: str) -> List[Dict[str, object]]:
    """A link per own address, on the port the page itself reached the node
    on (what a bridge publishes is not the port the node listens on), with
    `pair` — a code that pairs now — in its fragment."""
    out = []
    for item in _own_addresses():
        url = f"http://{item['address']}:{port}/#pair={pair}"
        out.append({"url": url, "kind": item["kind"], "qr": qr_rows(url)})
    return out
