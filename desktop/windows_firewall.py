"""Windows' firewall as this node needs it: who may reach which of its two
programs on which kind of network, read from the registry and written in one
administrator's step.

Windows asks about a program by itself where one listens and no rule answers
for the network the PC is on; an explicit Block is an answer as an Allow is
(FIRST-PROMPTS-1 § 9). So the node has a rule for every kind of network, and
the person meets one prompt instead of three.

The rules are read as Windows keeps them (MS-GPFAS § 2.2.2), not from netsh's
output, which is translated: any account may read them. Another maker's
firewall and a group policy's rules are not read."""

import ctypes
import logging
import ntpath
import os
import re
import sys
from ctypes import wintypes
from typing import Dict, FrozenSet, Iterable, List, NamedTuple, Optional, Tuple

logger = logging.getLogger(__name__)

POLICY_KEY = r"SYSTEM\CurrentControlSet\Services\SharedAccess\Parameters\FirewallPolicy"
RULES_KEY = POLICY_KEY + r"\FirewallRules"
PUBLIC, PRIVATE, DOMAIN = "Public", "Private", "Domain"
_PROFILE_KEYS = {PUBLIC: "PublicProfile", PRIVATE: "StandardProfile", DOMAIN: "DomainProfile"}
EVERY_NETWORK = frozenset(_PROFILE_KEYS)

# What the uninstaller and the sweep of earlier rules know a rule of ours by
# (desktop/installer/sautium.iss)
OURS = "Sautium ("
# The launcher's program where it is this installation's alone
# (desktop/build_windows.stage_runtime)
LAUNCHER_PROGRAM = "sautium.exe"

ERROR_CANCELLED = 1223
# netsh adds the rules in under half a second (FIRST-PROMPTS-1 § 9, case 10):
# past this the rules are read as they are and the start goes on
_STEP_MS = 60_000
# ShellExecuteEx is reported to refuse some 2000 characters of words for a
# program: more of what an earlier launcher left waits for the uninstaller
_OLD_AT_A_TIME, _GONE_AT_A_TIME = 20, 3


class Rule(NamedTuple):
    """An inbound rule: `program` and `protocol` "" for any, no `ports` for
    every port."""
    action: str                                 # "Allow" | "Block"
    program: str
    protocol: str                               # "TCP" | "UDP" | ""
    ports: FrozenSet[Tuple[int, int]]
    networks: FrozenSet[str]
    name: str = ""
    asked: bool = False                         # made by the answer to Windows' own question

    def answers(self, program: str, protocol: str, port: int, network: str) -> bool:
        return (network in self.networks and (not self.program or self.of(program))
                and self.protocol in ("", protocol)
                and (not self.ports or any(low <= port <= high for low, high in self.ports)))

    def of(self, program: str) -> bool:
        return self.program.lower() == program.lower()

    def same_as(self, other: "Rule") -> bool:
        return self.of(other.program) and (self.action, *self[2:5]) == (other.action, *other[2:5])


# Every other word narrows a rule: to a service, an address of this computer,
# an account. Such a rule does not answer for the whole network.
_PLAIN = {"Action", "Active", "Dir", "Protocol", "Profile", "LPort", "LPort2_10", "App", "Name", "Desc", "EmbedCtxt",
          "Edge", "Defer"}
_REMOTE = {"RA4", "RA42", "RA6", "RA62"}
# The variables a rule may name that mean the same to every account: one of a
# single account's does not resolve in the firewall's service
_MACHINE = {"systemroot", "windir", "systemdrive", "programfiles", "programfiles(x86)", "programw6432", "programdata",
            "commonprogramfiles", "commonprogramfiles(x86)", "allusersprofile", "public"}


def _program(path: str) -> str:
    machine = {name.lower(): value for name, value in os.environ.items() if name.lower() in _MACHINE}
    return re.sub(r"%([^%]+)%", lambda m: machine.get(m[1].lower(), m[0]), path)


def _span(text: str) -> Optional[Tuple[int, int]]:
    ports = re.fullmatch(r"([0-9]{1,5})(?:-([0-9]{1,5}))?", text)
    return (int(ports[1]), int(ports[2] or ports[1])) if ports else None


def parse(key: str, text: object) -> Optional[Rule]:
    """The rule a value of the registry holds, None for one that is off, for
    what goes out, or that is narrowed by a word not read here. Any program's
    installer writes there: what is no rule at all is None too, as Windows
    passes over it."""
    if not isinstance(text, str):
        return None
    said: Dict[str, List[str]] = {}
    for part in text.split("|"):
        word, given, value = part.partition("=")
        if given:
            said.setdefault(word, []).append(value)
    if said.get("Active") != ["TRUE"] or said.get("Dir") != ["In"] or said.keys() - _PLAIN - _REMOTE:
        return None
    if any("LocalSubnet" not in said[word] for word in _REMOTE & said.keys()):
        return None
    if said.get("Action") not in (["Allow"], ["Block"]):
        return None
    protocol = {None: "", "6": "TCP", "17": "UDP"}.get(said.get("Protocol", [None])[0])
    ports = [_span(value) for value in said.get("LPort", []) + said.get("LPort2_10", [])]
    if protocol is None or None in ports:
        return None
    return Rule(said["Action"][0], _program(said.get("App", [""])[0]), protocol, frozenset(ports),
                frozenset(said.get("Profile", EVERY_NETWORK)), said.get("Name", [""])[0], "Query User{" in key)


def read() -> List[Rule]:
    """The rules in force for what comes in."""
    import winreg
    rules = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, RULES_KEY) as key:
        for i in range(winreg.QueryInfoKey(key)[1]):
            try:
                name, text, _ = winreg.EnumValue(key, i)
            except OSError:                     # one went meanwhile: home_network's watch tells of it
                break
            rules.append(parse(name, text))
    return [rule for rule in rules if rule]


def _switches(network: str) -> Tuple[bool, bool]:
    """Windows' own two switches for this kind of network: whether its
    firewall is on, and whether it refuses what any rule allows ("Blocks all
    incoming connections, including those in the list of allowed apps")."""
    import winreg
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"{POLICY_KEY}\{_PROFILE_KEYS[network]}") as key:
        def said(name: str, absent: bool) -> bool:
            try:
                return winreg.QueryValueEx(key, name)[0] != 0
            except FileNotFoundError:
                return absent
        return said("EnableFirewall", True), said("DoNotAllowExceptions", False)


def deciding(rules: Iterable[Rule], program: str, protocol: str, port: int, network: str) -> Optional[Rule]:
    """The rule that settles whether `network` reaches this port of this
    program: a Block before any Allow; None, no rule, is closed."""
    said = [rule for rule in rules if rule.answers(program, protocol, port, network)]
    return next((rule for rule in said if rule.action == "Block"), said[0] if said else None)


# Of player_word's, what our rules can mend: the launcher's window has its
# button there
MENDED_BY_OURS = frozenset(("cancelled", "blocked", "closed", "public, open"))


def player_word(program: str, port: int, network: Optional[str]) -> str:
    """What the launcher's window has to say of the player's port on this kind
    of network (launcher.FIREWALL_WORDS), "" for nothing: as Windows' firewall
    is, whoever set it."""
    if network is None:
        return ""
    on, shut = _switches(network)
    if not on:
        return ""
    rule = None if shut else deciding(read(), program, "TCP", port, network)
    if rule is not None and rule.action == "Allow":
        return "public, open" if network == PUBLIC else ""
    if network == PRIVATE:
        return "shut" if shut else "closed" if rule is None else "cancelled" if rule.asked else "blocked"
    return "public" if network == PUBLIC else "work"


def wanted(player: str, launcher: str, web: List[int], media: List[int]) -> Dict[str, Rule]:
    """The node's own rules, by name: the player and the peers reached at home
    and nowhere else, the media pair on every network — Windows calls a home
    Wi-Fi Public often enough that a renderer could play and never pull the
    bytes (the 2026-07-12 DLNA lesson).

    A checkout's launcher runs on a Python that is its developer's own: a rule
    for every port of that program would be about his other work, so it gets
    none, and Windows asks about it as about any program of his."""
    def rule(action, program, ports, networks):
        return Rule(action, program, "TCP" if ports else "", frozenset((p, p) for p in ports), networks)
    away = frozenset((PUBLIC, DOMAIN))
    at_home = frozenset((PRIVATE,))
    named = ",".join(map(str, web))
    rules = {f"{OURS}TCP {named})": rule("Allow", player, web, at_home),
             f"{OURS}TCP {named}, closed)": rule("Block", player, web, away),
             f"{OURS}TCP {','.join(map(str, media))})": rule("Allow", player, media, EVERY_NETWORK)}
    if ntpath.basename(launcher).lower() == LAUNCHER_PROGRAM:
        rules[f"{OURS}network)"] = rule("Allow", launcher, [], at_home)
        rules[f"{OURS}network, closed)"] = rule("Block", launcher, [], away)
    return rules


def missing(rules: Iterable[Rule], needed: Dict[str, Rule]) -> List[str]:
    """The names of the needed rules Windows has none of, by what they say:
    a rule of the same name for another program, or port, is another's."""
    rules = list(rules)
    return [name for name, need in needed.items() if not any(need.same_as(rule) for rule in rules)]


def _old(rules: Iterable[Rule], needed: Dict[str, Rule]) -> List[str]:
    """The rules by port alone that this launcher made until 2026-12, each of
    which let any program in: those the needed ones take the place of. A peer
    port was drawn anew at each reinstall, and sixty-five had piled up on one
    machine."""
    ports = {"TCP 18000"} | {f"TCP {low}" for need in needed.values() for low, _ in need.ports}
    names = set(needed) | {f"{OURS}{port})" for port in ports}
    peers = f"{OURS}network)" in needed
    if peers:
        names.add(f"{OURS}UDP 19002)")
    return sorted({rule.name for rule in rules if not rule.program and (
        rule.name in names or peers and re.fullmatch(r"Sautium \(TCP 2[0-9]{4}\)", rule.name))})


# A drive's path with nothing in it that Windows lets no name hold
_PATH = re.compile(r'[A-Za-z]:\\[^\x00-\x1f"*/:<>?|]+')


def _gone(program: str) -> bool:
    """Whether a rule's program is no more. What the registry holds for one is
    anybody's text: only a path of a file goes on into words that run as an
    administrator (_step)."""
    if not _PATH.fullmatch(program):
        return False
    try:
        os.stat(program)
    except FileNotFoundError:
        return True
    except OSError:                             # another account's: not ours to say
        return False
    return False


def _step(rules: List[Rule], needed: Dict[str, Rule], programs: List[str]) -> str:
    """cmd's words for the whole step: the earlier rules out, with every rule
    of the two programs — the answers to Windows' question among them, whose
    Block would win over our Allow — and of a program of ours that is no more;
    then ours in.

    The paths stand in it once each, for its length, and as values of `for`,
    which cmd does not read again: a folder may hold & and %. Before all that
    cmd looks through the whole line for %names%, inside the quotes too, so a
    path's own % is a loop's letter as well (_quoted). /d: no AutoRun of this
    account's runs with an administrator's rights. The letters are none that
    mean something to cmd after %~."""
    letters = dict(zip(programs, "uv"))
    old = [name[len(OURS):-1] for name in _old(rules, needed)][:_OLD_AT_A_TIME]
    gone = sorted({rule.program for rule in rules if rule.name.startswith(OURS) and rule.program
                   and not any(rule.of(program) for program in programs) and _gone(rule.program)})[:_GONE_AT_A_TIME]
    netsh = "%c advfirewall firewall"
    commands = []
    if old:
        commands.append(f'(for %o in ({" ".join(map(_quoted, old))}) do {netsh} delete rule name="{OURS}%~o)")')
    theirs = [f"%{letter}" for letter in letters.values()] + [_quoted(program) for program in gone]
    commands.append(f'(for %o in ({" ".join(theirs)}) do {netsh} delete rule name=all dir=in program=%o)')
    for name, rule in needed.items():
        ports = ",".join(str(low) for low, _ in sorted(rule.ports))
        commands.append(" ".join([
            f'{netsh} add rule name="{name}" dir=in action={rule.action.lower()}',
            *([f"protocol={rule.protocol}", f"localport={ports}"] if ports else []),
            "profile=" + ("any" if rule.networks == EVERY_NETWORK else ",".join(sorted(rule.networks)).lower()),
            f"program=%{letters[rule.program]}"]))
    values = {"c": rf"{_system_folder()}\netsh.exe", **{letter: program for program, letter in letters.items()}}
    loops = "".join(f"for %{letter} in ({_quoted(value)}) do " for letter, value in values.items())
    return f'/d /v:off /s /c "for %q in (%) do {loops}({"&".join(commands)})"'


def _quoted(text: str) -> str:
    """One word of _step's line, whose outermost loop has % for its %q."""
    return '"' + text.replace("%", "%q") + '"'


def make(needed: Dict[str, Rule]) -> bool:
    """The step, run to its end; False where the person said No, OSError where
    Windows could not ask. Whether the rules are in is read, not told: cmd
    answers for its last command alone."""
    programs = list(dict.fromkeys(rule.program for rule in needed.values()))
    return _as_administrator(rf"{_system_folder()}\cmd.exe", _step(read(), needed, programs))


def administrator() -> bool:
    """Whether this process has an administrator's rights already, so that
    Windows asks nobody."""
    return bool(ctypes.WinDLL("shell32").IsUserAnAdmin())


def _system_folder() -> str:
    """Not by a name alone, which Windows looks for in the folder it stands
    in, nor by this account's environment: these run as an administrator."""
    buffer = ctypes.create_unicode_buffer(260)
    ctypes.WinDLL("kernel32").GetSystemDirectoryW(buffer, 260)
    return buffer.value


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("fMask", wintypes.ULONG), ("hwnd", wintypes.HWND),
                ("lpVerb", wintypes.LPCWSTR), ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int), ("hInstApp", wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p), ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                ("dwHotKey", wintypes.DWORD), ("hIcon", wintypes.HANDLE), ("hProcess", wintypes.HANDLE)]


def _as_administrator(program: str, words: str) -> bool:
    """A program run hidden with an administrator's rights, waited for. A
    process that has them runs it with no question."""
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    # The process's handle is given back; the call is over when it returns,
    # as this thread has no messages of its own to go on with it
    asked = _ShellExecuteInfo(fMask=0x40 | 0x100, lpVerb="runas", lpFile=program, lpParameters=words)
    asked.cbSize = ctypes.sizeof(asked)
    if not shell32.ShellExecuteExW(ctypes.byref(asked)):
        error = ctypes.get_last_error()
        if error == ERROR_CANCELLED:
            return False
        raise ctypes.WinError(error)
    if kernel32.WaitForSingleObject(asked.hProcess, _STEP_MS):
        logger.warning("The firewall's step was not over in %d s", _STEP_MS // 1000)
    kernel32.CloseHandle(asked.hProcess)
    return True
