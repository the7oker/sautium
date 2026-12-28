"""What a person reads who opened the Web UI by a name or an address this node
does not know (DOORS-1, B4): the Host guard's refusal at `/`
(auth_hmac.host_allowed says why it refuses).

The page answers whoever asks, a site that has a browser ask for it included:
it says what the node is — a Docker node or a launcher's, as the gate does —
and never an address of the node, its folder or the name it was asked by. Of
the request it holds the port alone. It loads nothing: what it asked for would
be refused as it was.
"""

import ipaddress
import platform
from typing import Callable, Optional

from desktop.console_command import BY_HAND, INSTALLED_FOLDER, LINUX, Place, console_command
from desktop.home_network import TAILNET_RANGE
from desktop.machine_tier import home_address
from device_links import _own_addresses

HEADERS = (
    (b"content-security-policy", b"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                                 b"form-action 'none'; frame-ancestors 'none'"),
    (b"cache-control", b"no-store"))

_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Sautium</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body {{ margin: 0; padding: 48px 24px; background: #1b1714; color: #ede2d4;
  font: 16px/1.5 system-ui, sans-serif; }}
main {{ max-width: 30em; margin: 0 auto; }}
h1 {{ font-size: 22px; line-height: 1.3; }}
code {{ color: #e8b06f; font-size: 15px; overflow-wrap: anywhere; }}
</style></head><body><main>
<h1>Open Sautium by its own address</h1>
<p>Sautium does not know the name or address you used. It answers only to its own, so that
no other website can reach it through your browser.</p>
{paragraphs}
</main></body></html>
"""


def _page(paragraphs: list) -> str:
    return _PAGE.format(paragraphs="\n".join(f"<p>{p}</p>" for p in paragraphs))


def _code(text: str) -> str:
    return f"<code>{text}</code>"


def start_again(code: Callable[[str], str] = str) -> str:
    """The command that has a compose file read .env again (docs/DOCKER.md
    § Start services), `code` marking what is typed. The Linux file's node
    with the host agent was set up by ./sautium, which names its files in
    .env; which of the two files of an x86 node set up by hand it is, nothing
    inside the container tells."""
    import host_channel
    from config import settings
    if settings.sautium_host_network:
        return code("docker compose up -d" if host_channel.available()
                    else "docker compose -f docker-compose.pi.yml up -d")
    if platform.machine().lower() in ("arm64", "aarch64"):
        return code("docker compose -f docker-compose.mac.yml up -d")
    return f"{code('docker compose up -d')}, with the same {code('-f')} file if you started it with one."


def _setting_for(host: str) -> Optional[tuple]:
    """(what the browser came by, the setting that takes it), or None: for
    what is neither ("", auth_hmac's word for a Host of no form), and for an
    address that is not of a home network or a tailnet: a public one is no way
    to this port (CLAUDE.md, "Where a node may be reached")."""
    if not host:
        return None
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return "name", "SAUTIUM_ALLOWED_HOSTS"
    return ("address", "SAUTIUM_HOST_IPS") if home_address(host) or address in TAILNET_RANGE else None


def page(host: str, port: str) -> str:
    """`host` and `port`: what the browser came by. The page says which kind
    of the two it is, never the host itself."""
    from claude_code_runner import IN_DOCKER
    from config import settings
    looks = f"It looks like {_code(f'http://192.168.1.20:{port}')}"
    if not IN_DOCKER:
        return _page([f"The Sautium window on the computer it runs on shows its address. {looks}"])
    kind = LINUX if settings.sautium_host_network else BY_HAND
    paragraphs = []
    # A container behind a bridge knows only the addresses it was told: told
    # of none, it has none to show
    if kind == LINUX or _own_addresses():
        where = f" {INSTALLED_FOLDER}" if kind == LINUX else ""
        command = console_command("pair", Place(kind)).removesuffix(where)
        paragraphs.append(f"On the computer Sautium runs on, run {_code(command)}{where}: it shows the address. "
                          f"{looks}")
    use = _setting_for(host)
    if use:
        paragraphs.append(f"To use this {use[0]}, add it to {_code(use[1])} in the node’s {_code('.env')} file, "
                          f"then run {start_again(_code)}")
    return _page(paragraphs)
