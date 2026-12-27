"""Windows' firewall as the launcher meets it (desktop/windows_firewall.py,
ServiceManager._open_firewall, FIRST-PROMPTS-2, B-622): one administrator's
step gives Windows an answer for every kind of network before anything of ours
listens, so it asks nothing by itself; a No is kept, and the window's button is
the way back.

Windows here is its registry's text, a ShellExecuteExW whose program works only
once it is waited for, and as much of cmd and netsh as the step's words take:
what the step writes is what is read back."""

import copy
import ctypes
import re
import sys
import threading
import types

import pytest

from desktop import config_manager, service_manager, windows_firewall
from desktop.service_manager import ServiceManager
from desktop.windows_firewall import DOMAIN, EVERY_NETWORK, PRIVATE, PUBLIC, Rule, deciding, parse
from tests.conftest import REPO_ROOT

PYTHON = r"C:\Users\Anna\AppData\Local\Sautium\app\python312\python.exe"


# ---------------------------------------------------------------- the rules' text

def test_a_rule_as_windows_writes_it():
    asked = parse(r"TCP Query User{8C0E}C:\Users\Anna\AppData\Local\Sautium\app\python312\python.exe",
                  "v2.10|Action=Block|Active=TRUE|Dir=In|Protocol=6|Profile=Private|Profile=Public|"
                  rf"App={PYTHON}|Name=Python|Desc=Python|Defer=User|")
    assert asked == Rule("Block", PYTHON, "TCP", frozenset(), {PRIVATE, PUBLIC}, "Python", True)
    ours = parse("{5FCD636D}", "v2.33|Action=Allow|Active=TRUE|Dir=In|Protocol=6|LPort=8832|LPort=8833|"
                               "LPort2_10=9000-9010|Name=Sautium (TCP 8832,8833)|")
    assert ours == Rule("Allow", "", "TCP", {(8832, 8832), (8833, 8833), (9000, 9010)}, EVERY_NETWORK,
                        "Sautium (TCP 8832,8833)")


@pytest.mark.parametrize("text", [
    r"v2.33|Action=Allow|Active=FALSE|Dir=In|Protocol=6|LPort=18000|Name=off|",
    r"v2.33|Action=Allow|Active=TRUE|Dir=Out|Protocol=6|Name=what goes out|",
    r"v2.33|Action=Allow|Active=TRUE|Dir=In|Protocol=17|LPort=5355|App=%SystemRoot%\system32\svchost.exe|Svc=dnscache|"
    r"RA4=LocalSubnet|RA6=LocalSubnet|Name=@FirewallAPI.dll,-32801|EmbedCtxt=@FirewallAPI.dll,-32752|",
    r"v2.33|Action=Allow|Active=TRUE|Dir=In|Profile=Domain|Profile=Private|LA4=100.64.0.10|Name=a tailnet's own address|",
    r"v2.33|Action=Allow|Active=TRUE|Dir=In|Protocol=6|RA4=127.0.0.1|Name=this computer alone|",
    r"v2.33|Action=Allow|Active=TRUE|Dir=In|Name=a store app|LUOwn=S-1-5-21|PFN=S-1-15-2|Platform=2:6:2|",
    r"v2.33|Action=Allow|Active=TRUE|Dir=In|Protocol=6|LPort=RPC|App=%SystemRoot%\system32\services.exe|Name=RPC|",
    r"v2.33|Action=Allow|Active=TRUE|Dir=In|Protocol=1|ICMP4=8:*|Name=ping|",
])
def test_a_rule_that_answers_for_no_port_of_the_whole_network_is_none(text):
    assert parse("{1}", text) is None


@pytest.mark.parametrize("broken", [
    "v2.33|Active=TRUE|Dir=In|Protocol=6|LPort=18000|Name=no action|",
    "v2.33|Action=|Active=TRUE|Dir=In|Protocol=6|LPort=18000|Name=an empty one|",
    "v2.33|Action=ByPass|Active=TRUE|Dir=In|Protocol=6|LPort=18000|Name=another|",
    "v2.33|Action=Allow|Action=Block|Active=TRUE|Dir=In|Protocol=6|LPort=18000|Name=both|",
    "v2.33|Action=Allow|Active=TRUE|Dir=In|Protocol=6|LPort=²|Name=a digit int() refuses|",
    "v2.33|Action=Allow|Active=TRUE|Dir=In|Protocol=6|LPort=" + "1" * 5000 + "|Name=a number int() refuses|",
    "v2.33|Action=Allow|Active=TRUE|Dir=In|Protocol=six|Name=no protocol|",
    "", "|||=|", None, 7, b"v2.33|Action=Allow|Active=TRUE|Dir=In|"])
def test_a_broken_rule_of_anybodys_is_no_rule_and_stops_no_start(windows, broken):
    """One without an Action ended each start in "Startup failed: 'Action'"."""
    assert parse("{1}", broken) is None
    windows.rules["{broken}"] = broken
    node = windows.node()
    node._open_firewall()
    assert {rule.name for rule in windows.here()} == FIVE and node.firewall_word(PRIVATE) == ""


def test_a_rule_for_the_devices_beside_this_one_answers_for_the_network():
    assert parse("{1}", "v2.33|Action=Allow|Active=TRUE|Dir=In|Protocol=6|LPort=18000|RA4=LocalSubnet|"
                        "RA4=100.64.0.0/255.192.0.0|Name=by hand|").action == "Allow"


def test_the_variables_of_a_path_that_mean_the_same_to_every_account(monkeypatch):
    monkeypatch.setenv("SystemDrive", "C:")
    monkeypatch.setenv("USERPROFILE", r"C:\Users\Anna")

    def program(path):
        return parse("{1}", f"v2.33|Action=Allow|Active=TRUE|Dir=In|App={path}|Name=x|").program
    assert program(r"%SYSTEMDRIVE%\Ольга & Co\python.exe") == r"C:\Ольга & Co\python.exe"
    # The firewall's service has an account of its own: this names no program of Anna's
    assert program(r"%USERPROFILE%\python.exe") == r"%USERPROFILE%\python.exe"
    assert program(r"C:\50% & 100%\python.exe") == r"C:\50% & 100%\python.exe"


def test_a_block_wins_over_an_allow_and_no_rule_is_closed():
    allow = Rule("Allow", "", "TCP", frozenset({(18000, 18000)}), frozenset({PRIVATE}))
    block = Rule("Block", PYTHON.upper(), "", frozenset(), frozenset({PRIVATE, PUBLIC}))
    assert deciding([allow, block], PYTHON, "TCP", 18000, PRIVATE) == block
    assert deciding([allow, block], r"C:\other.exe", "TCP", 18000, PRIVATE) == allow
    assert deciding([allow], PYTHON, "TCP", 18000, PUBLIC) is deciding([allow], PYTHON, "TCP", 8832, PRIVATE) is None
    assert deciding([allow], PYTHON, "UDP", 18000, PRIVATE) is None


# ---------------------------------------------------------------- a Windows

VARIABLES = {"username": "Anna", "c": "one more", "cmdcmdline": '"C:\\Windows\\system32\\cmd.exe" /d /c "for"'}


def _variables(text):
    """cmd's first look at a line, before it reads the quotes: %name% and
    %name:~from,length%, for the names there are."""
    def value(m):
        said = VARIABLES[m[1].lower()]
        return said[int(m[2]):][:int(m[3])] if m[2] else said
    return re.sub(rf"(?i)%({'|'.join(VARIABLES)})(?::~(\d+),(\d+))?%", value, text)


def _given(text, given):
    """A loop's letters, each read once; %~u without its quotes."""
    return re.sub(r"%(~?)(\w)", lambda m: m[0] if m[2] not in given else given[m[2]].strip('"') if m[1]
                  else given[m[2]], text)


def _cmd(text, run, given):
    """cmd's reading of a line after that: ( ), & and quotes, and `for` over
    a list. `run` gets each program's arguments; answers what is left of the
    text."""
    text = text.lstrip()
    if text.startswith("("):
        rest = _cmd(text[1:], run, given)
        while rest.startswith("&"):
            rest = _cmd(rest[1:], run, given)
        assert rest.startswith(")"), rest
        return rest[1:]
    loop = re.match(r'for %(\w) in \(((?:"[^"]*"|%\w?|\s)*)\) do ', text)
    if loop:
        letter, values = loop.groups()
        for value in re.findall(r'"[^"]*"|%\w?', values):
            rest = _cmd(text[loop.end():], run, {**given, letter: _given(value, given)})
        return rest
    command = re.match(r'(?:"[^"]*"|[^"&()])*', text)
    words = _given(command[0], given)
    run([re.sub('"', "", word) for word in re.findall(r'(?:"[^"]*"|[^"\s])+', words)])
    return text[command.end():]


class Windows:
    def __init__(self, folder):
        self.rules, self.prompts, self.pending = {}, [], None
        self.answer, self.admin, self.takes = 0, False, True
        self.switches = {"EnableFirewall": 1}
        self.stood = threading.Event()          # a prompt nobody has answered: cleared by a test
        self.stood.set()
        self.python = folder / "Ольга & Co, 100% (new)" / "python312" / "python.exe"
        self.sautium = folder / "Ольга & Co, 100% (new)" / "runtime" / "Sautium.exe"
        for program in (self.python, self.sautium):
            program.parent.mkdir(parents=True)
            program.touch()

    def rule(self, name, program=None, ports=(), protocol="6", action="Allow", networks=(), key=None):
        self.rules[key or f"{{{len(self.rules)}-{name}}}"] = "|".join(
            ["v2.33", f"Action={action}", "Active=TRUE", "Dir=In", *([f"Protocol={protocol}"] if protocol else []),
             *(f"Profile={n}" for n in networks), *(f"LPort={p}" for p in ports),
             *([f"App={program}"] if program else []), f"Name={name}", ""])

    def asks_about(self, program, action="Block", networks=(PRIVATE,)):
        for protocol, number in (("TCP", "6"), ("UDP", "17")):
            self.rule("Python", program, (), number, action, networks, f"{protocol} Query User{{{program}}}{program}")

    def netsh(self, argv):
        assert argv[0] == r"C:\Windows\system32\netsh.exe" and argv[1:3] == ["advfirewall", "firewall"]
        verb, words = argv[3], dict(word.split("=", 1) for word in argv[5:])
        if not self.takes:
            return
        if verb == "delete":
            here = [key for key, text in self.rules.items() if isinstance(text, str) and "|Name=" in text
                    and words["name"] in ("all", re.search(r"\|Name=([^|]*)", text)[1])
                    and ("program" not in words or f"|App={words['program']}|".lower() in text.lower())]
            for key in here:
                del self.rules[key]
            return
        assert words["dir"] == "in" and ("localport" in words) == ("protocol" in words)
        self.rule(words["name"], words["program"], words.get("localport", "").split(",") if "localport" in words else (),
                  {"TCP": "6", None: None}[words.get("protocol")], words["action"].title(),
                  () if words["profile"] == "any" else words["profile"].title().split(","))

    def switch(self, kind, name):
        if name not in self.switches:
            raise FileNotFoundError(name)
        return self.switches[name], 4

    # shell32, kernel32
    def ShellExecuteExW(self, info):
        info = info._obj
        self.prompts.append((info.lpVerb, info.lpFile, info.lpParameters))
        assert self.stood.wait(10)
        if self.answer:
            return 0
        info.hProcess = 7 if info.fMask & 0x40 else None                # SEE_MASK_NOCLOSEPROCESS
        self.pending = info.lpParameters
        return 1

    def WaitForSingleObject(self, handle, ms):
        """The program does its work while it is waited for."""
        if handle != 7:
            return 0xFFFFFFFF                                           # WAIT_FAILED
        if not ms:
            return 0x102                                                # WAIT_TIMEOUT
        words = re.fullmatch(r'/d /v:off /s /c "(.*)"', self.pending, re.S)[1]
        assert _cmd(_variables(words), self.netsh, {}) == ""
        return 0

    def dll(self, name, **kw):
        def folder(buffer, size):
            buffer.value = r"C:\Windows\system32"

        def named(function):                    # a function whose types can be declared, as a DLL's
            return lambda *a: function(*a)
        return types.SimpleNamespace(ShellExecuteExW=self.ShellExecuteExW, IsUserAnAdmin=lambda: self.admin,
                                     GetSystemDirectoryW=folder, WaitForSingleObject=named(self.WaitForSingleObject),
                                     CloseHandle=named(lambda handle: 1))


class _Key:
    def __init__(self, kind):
        self.kind = kind

    def __enter__(self):
        return self.kind

    def __exit__(self, *_):
        pass


@pytest.fixture
def windows(tmp_path, monkeypatch):
    w = Windows(tmp_path)
    rules = lambda: list(w.rules.items())       # noqa: E731
    monkeypatch.setitem(sys.modules, "winreg", types.SimpleNamespace(
        HKEY_LOCAL_MACHINE=None, OpenKey=lambda root, path: _Key(path.rpartition("\\")[2]),
        QueryInfoKey=lambda kind: (0, len(w.rules), 0), EnumValue=lambda kind, i: (*rules()[i], 1),
        QueryValueEx=w.switch))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    config_manager.get_data_dir().mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(service_manager.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", w.dll, raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: w.answer, raising=False)
    monkeypatch.setattr(ctypes, "WinError", lambda code: OSError(code, "Windows' error"), raising=False)
    monkeypatch.setattr(ServiceManager, "_get_backend_python", lambda self: str(w.python))
    monkeypatch.setattr(service_manager.psutil, "Process", lambda: types.SimpleNamespace(exe=lambda: str(w.sautium)))
    w.node = lambda web=18000, **ports: ServiceManager({"ports": {"web": web, **ports}, "p2p": {"listen_port": 23456}})
    w.declined = config_manager.get_data_dir() / "firewall-declined.txt"
    w.here = lambda: [r for r in windows_firewall.read() if r.program]
    return w


FIVE = {"Sautium (TCP 18000)", "Sautium (TCP 18000, closed)", "Sautium (TCP 8832,8833)", "Sautium (network)",
        "Sautium (network, closed)"}


# ---------------------------------------------------------------- the start's step

def test_one_prompt_answers_for_both_programs_on_every_network(windows):
    """Windows asked about "Python" on a Public network and about "Sautium" on
    every one, after our own prompt (until 2026-12-27, B-622)."""
    said = []
    windows.node()._open_firewall(lambda text: said.append((text, len(windows.prompts))))
    assert said == [(service_manager.FIREWALL_ASKED, 0)]
    [(verb, program, words)] = windows.prompts
    assert (verb, program) == ("runas", r"C:\Windows\system32\cmd.exe")
    rules = windows.here()
    assert {rule.name for rule in rules} == FIVE and not windows.declined.exists()
    python, sautium = str(windows.python), str(windows.sautium)
    for network in EVERY_NETWORK:
        at_home = "Allow" if network == PRIVATE else "Block"
        assert deciding(rules, python, "TCP", 18000, network).action == at_home
        assert deciding(rules, python, "TCP", 8833, network).action == "Allow"
        for protocol, port in (("TCP", 23456), ("TCP", 23457), ("UDP", 23457), ("UDP", 19002)):
            assert deciding(rules, sautium, protocol, port, network).action == at_home
    windows.node()._open_firewall(said.append)
    assert len(windows.prompts) == len(said) == 1


def test_the_words_of_the_step_stay_short(windows):
    """ShellExecuteEx is reported to refuse some 2000 characters."""
    for port in range(20000, 20065):
        windows.rule(f"Sautium (TCP {port})", ports=[port])
    windows.node()._open_firewall()
    paths = len(str(windows.python)) + len(str(windows.sautium))
    assert len(windows.prompts[0][2]) - paths < 1300
    assert {rule.name for rule in windows.here()} == FIVE


def test_a_rule_for_fewer_networks_is_not_the_one_needed(windows):
    windows.node()._open_firewall()
    [closed] = [key for key, text in windows.rules.items() if "Sautium (network, closed)" in text]
    windows.rules[closed] = windows.rules[closed].replace("Profile=Domain|", "")
    windows.node()._open_firewall()
    assert len(windows.prompts) == 2 and {rule.name for rule in windows.here()} == FIVE
    assert deciding(windows.here(), str(windows.sautium), "TCP", 23456, DOMAIN).action == "Block"


def test_the_step_is_over_before_the_backend_starts(windows, monkeypatch, tmp_path):
    """What listens before its rule is there is what Windows asks about."""
    started = []

    def popen(cmd, **how):
        started.append({rule.name for rule in windows.here()})
        raise OSError("no backend in this test")
    monkeypatch.setattr(service_manager.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    monkeypatch.setattr(service_manager.subprocess, "Popen", popen)
    # Nothing of this start is this tree's, and nothing is fetched for it
    monkeypatch.setattr("desktop.db_init.ensure_media_tools", lambda progress: {})
    monkeypatch.setattr("desktop.db_init.media_tool_dirs", lambda: [])
    monkeypatch.setattr(service_manager.shutil, "which", lambda name, path=None: None)      # win32's asks Windows
    monkeypatch.setattr(ServiceManager, "_free_port", lambda self, port: None)
    monkeypatch.setattr(ServiceManager, "_ensure_backend_deps", lambda self, progress: None)
    monkeypatch.setattr("desktop.backend_serve.listen_for_ready",
                        lambda dsn: types.SimpleNamespace(close=lambda: None))
    node = ServiceManager({**copy.deepcopy(config_manager.DEFAULT_CONFIG), "postgres_password": "of-this-test"})
    node._backend_dir = tmp_path
    assert "no backend in this test" in node._start_backend(None)
    assert started == [FIVE] and len(windows.prompts) == 1


def test_a_start_and_a_press_are_one_prompt_at_a_time(windows):
    """A second one, over the first, asked about the same rules."""
    windows.stood.clear()
    node = windows.node()
    press, start = (threading.Thread(target=act, daemon=True) for act in (node.let_devices_in, node._open_firewall))
    press.start()
    while not windows.prompts:
        assert press.is_alive()
    start.start()
    start.join(0.3)
    assert start.is_alive() and len(windows.prompts) == 1
    windows.stood.set()
    press.join(10), start.join(10)
    assert len(windows.prompts) == 1 and {rule.name for rule in windows.here()} == FIVE


def test_an_administrator_is_told_of_no_prompt(windows):
    windows.admin, said = True, []
    windows.node()._open_firewall(said.append)
    assert said == [] and {rule.name for rule in windows.here()} == FIVE


GONE, EVES, HERS = (rf"C:\Users\{who}\Sautium\runtime\Sautium.exe" for who in ("Nobody", "Eve", "Olha"))


def test_the_earlier_rules_go_in_the_same_step_and_nobody_elses_do(windows, monkeypatch):
    windows.rule("Sautium (TCP 18000)", ports=[18000], networks=[PRIVATE])
    windows.rule("Sautium (TCP 8832,8833)", ports=[8832, 8833])
    windows.rule("Sautium (UDP 19002)", ports=[19002], protocol="17", networks=[PRIVATE])
    windows.rule("Sautium (TCP 21111)", ports=[21111], networks=[PRIVATE])
    windows.asks_about(windows.python, "Allow", [PRIVATE, PUBLIC])
    # a program of ours that is no more, and one of another account's install
    windows.rule("Sautium (network)", GONE, protocol=None, networks=[PRIVATE])
    theirs = [("Sautium (network)", dict(program=EVES, protocol=None, networks=[PRIVATE])),
              ("Sautium (network, closed)", dict(program=HERS, protocol=None, networks=[PRIVATE])),
              ("A tool", dict(program=r"C:\Users\Nobody\tool.exe")),       # gone, and no program of ours
              ("Sautium (TCP 8800)", dict(ports=[8800], networks=[PRIVATE])),       # docs/DOCKER.md's own
              ("A game", dict(program=r"C:\Games\game.exe"))]
    here = {EVES: PermissionError(13, "another account's"), HERS: None}
    look = windows_firewall.os.stat

    def stat(path, **how):
        if path not in here:
            return look(path, **how)
        if here[path]:
            raise here[path]
    monkeypatch.setattr(windows_firewall.os, "stat", stat)
    for name, rule in theirs:
        windows.rule(name, **rule)
    kept = list(windows.rules.values())[-len(theirs):]
    windows.node()._open_firewall()
    assert [text for text in windows.rules.values() if text in kept] == kept
    assert len(windows.rules) == len(FIVE) + len(theirs) and len(windows.prompts) == 1


def test_rules_of_a_program_that_moved_do_not_answer_for_the_new_one(windows):
    windows.node()._open_firewall()
    moved = windows.sautium.parent.parent / "elsewhere" / "Sautium.exe"
    moved.parent.mkdir()
    windows.sautium = windows.sautium.rename(moved)
    windows.node()._open_firewall()
    assert len(windows.prompts) == 2
    assert deciding(windows.here(), str(moved), "TCP", 23456, PRIVATE).action == "Allow"


@pytest.mark.parametrize("folder", ["50%cool", "a%u b", "%USERNAME%", "100%", "%%", "%cmdcmdline%", "%~q", "%c%"])
def test_a_folder_with_cmds_own_sign_gets_its_rules(windows, folder):
    """cmd looks for %names% before it reads the quotes: the rules were made
    for a path that is not there, and no press helped."""
    windows.python = windows.python.parent / folder / "python.exe"
    windows.sautium = windows.sautium.parent / folder / "Sautium.exe"
    windows.node()._open_firewall()
    assert {rule.name for rule in windows.here()} == FIVE
    assert windows.node().firewall_word(PRIVATE) == ""


@pytest.mark.parametrize("path", [
    r'C:\nodir\") do echo RUN))&rem "\b.exe', r"C:\x.exe:stream", "C:\\a\nb.exe", r"\\server\share\b.exe", "b.exe", "",
    r"C:\Users\Public\%cmdcmdline:~0,1%) do echo stream&echo.))&rem .exe", r"C:/nodir/b.exe"])
def test_a_rules_program_that_is_no_drives_path_is_never_in_the_words(windows, path):
    """They run as an administrator, and any installer writes a rule."""
    windows.rule("Sautium (x", path)
    planted = dict(windows.rules)
    windows.node()._open_firewall()
    [(_, _, words)] = windows.prompts
    assert "nodir" not in words and "stream" not in words and "server" not in words and "\n" not in words
    assert {rule.name for rule in windows.here()} >= FIVE and planted.items() <= windows.rules.items()


def test_a_folder_anybody_can_make_does_not_stop_the_step(windows):
    """Its program ran once, was asked about, and was deleted: nobody's "Yes"
    did anything after that."""
    windows.rule("Sautium (x", r"C:\Users\Public\%cmdcmdline%\x.exe")
    windows.node()._open_firewall()
    assert {rule.name for rule in windows.here()} == FIVE


def test_only_so_many_of_the_programs_that_are_gone_go_at_a_time(windows):
    for i in range(5):
        windows.rule("Sautium (network)", rf"C:\gone\{i}\Sautium.exe", protocol=None)
    windows.node()._open_firewall()
    assert len(windows.rules) == len(FIVE) + 2


def test_another_web_port_is_another_question_and_a_peer_port_is_none(windows):
    windows.node()._open_firewall()
    node = windows.node()
    node.config["p2p"].update(listen_port=29000, spare_port=29100)
    node._open_firewall()
    assert len(windows.prompts) == 1
    windows.node(web=18001, p2p_sync=8802)._open_firewall()
    assert len(windows.prompts) == 2 and len(windows.rules) == len(FIVE)
    assert deciding(windows.here(), str(windows.python), "TCP", 8802, PUBLIC).action == "Block"
    assert deciding(windows.here(), str(windows.python), "TCP", 18000, PRIVATE) is None


def test_a_checkouts_own_python_is_given_no_rule(windows):
    """The developer's: a rule for each of its ports is about his other work,
    and the peers' earlier rules are all its launcher has."""
    windows.sautium = windows.sautium.with_name("python.exe")
    windows.asks_about(windows.sautium, "Allow")
    windows.rule("Sautium (UDP 19002)", ports=[19002], protocol="17", networks=[PRIVATE])
    windows.rule("Sautium (TCP 21111)", ports=[21111], networks=[PRIVATE])
    before = dict(windows.rules)
    windows.node()._open_firewall()
    assert {k: v for k, v in windows.rules.items() if k in before} == before
    assert len(windows.rules) == len(before) + 3
    windows.node()._open_firewall()
    assert len(windows.prompts) == 1


# ---------------------------------------------------------------- a No, and the way back

def test_a_no_is_an_answer_and_the_button_is_the_way_back(windows):
    windows.answer = windows_firewall.ERROR_CANCELLED
    node = windows.node()
    node._open_firewall()
    [note] = node.take_start_notes()
    assert "Sautium will not ask again" in note and "“Let devices in…”" in note
    again = windows.node(web=18001)                     # a changed port neither
    again._open_firewall()
    assert len(windows.prompts) == 1 and again.take_start_notes() == []
    assert node.let_devices_in() == "" and len(windows.prompts) == 2 and windows.rules == {}
    windows.answer = 0
    assert node.let_devices_in() == "" and {rule.name for rule in windows.here()} == FIVE
    assert not windows.declined.exists()                # the last answer is a yes


def test_a_no_where_the_earlier_rules_let_the_phone_in_is_kept_and_says_nothing(windows):
    """An update's: the phone at home went on working, and the note said it
    could not, and named a button the window has not."""
    windows.rule("Sautium (TCP 18000)", ports=[18000], networks=[PRIVATE])
    windows.answer = windows_firewall.ERROR_CANCELLED
    node = windows.node()
    node._open_firewall()
    assert node.take_start_notes() == [] and windows.declined.exists() and node.firewall_word(PRIVATE) == ""
    windows.node()._open_firewall()
    assert len(windows.prompts) == 1


def test_a_no_said_to_an_earlier_launcher_is_kept(windows):
    windows.declined.write_text("Sautium (TCP 18000)\nSautium (TCP 23456)\n", encoding="utf-8")
    node = windows.node()
    node._open_firewall()
    assert windows.prompts == [] and node.take_start_notes() == []


@pytest.mark.parametrize("program", ["python", "sautium"])
def test_a_cancel_in_windows_own_question_is_a_no(windows, program):
    """Its Block wins over an Allow of ours: the phone was shut out at home,
    and nothing said it (until 2026-12-27)."""
    windows.asks_about(getattr(windows, program))
    windows.asks_about(r"C:\Games\game.exe")
    node = windows.node()
    node._open_firewall()
    assert windows.prompts == []
    assert node.firewall_word(PRIVATE) == ("cancelled" if program == "python" else "closed")
    assert node.let_devices_in() == ""
    assert node.firewall_word(PRIVATE) == "" and len(windows.rules) == len(FIVE) + 2      # the game's answer stays


def test_another_programs_answer_is_no_no_of_ours(windows):
    windows.asks_about(r"C:\Games\game.exe")
    windows.node()._open_firewall()
    assert len(windows.prompts) == 1


def test_a_prompt_that_could_not_be_shown_is_no_answer(windows):
    windows.answer = 1260                               # a policy's
    for _ in range(2):
        node = windows.node()
        node._open_firewall()
        assert node.take_start_notes() == [] and not windows.declined.exists()
    assert len(windows.prompts) == 2
    assert node.let_devices_in() == service_manager.FIREWALL_UNCHANGED


def test_a_yes_windows_did_nothing_with_is_not_asked_for_at_every_start(windows):
    windows.takes = False
    node = windows.node()
    node._open_firewall()
    windows.node()._open_firewall()
    assert len(windows.prompts) == 1 and node.take_start_notes() == []
    assert node.let_devices_in() == service_manager.FIREWALL_UNCHANGED


def test_a_press_that_another_ones_block_stands_over_says_so(windows, caplog):
    """The rules went in, and the window stayed as it was, without a word."""
    windows.rule("No players", ports=[18000], action="Block", networks=[PRIVATE])
    node = windows.node()
    assert node.firewall_word(PRIVATE) == "blocked"
    assert node.let_devices_in() == service_manager.FIREWALL_UNCHANGED
    assert "'No players'" in caplog.text and {rule.name for rule in windows.here()} == FIVE


# ---------------------------------------------------------------- the window's word

def test_the_windows_word_is_read_off_the_rules(windows):
    node, port = windows.node(), dict(program=windows.python, ports=[18000])

    def words():
        return {network: node.firewall_word(network) for network in (PRIVATE, PUBLIC, DOMAIN)}
    assert words() == {PRIVATE: "closed", PUBLIC: "public", DOMAIN: "work"} and node.firewall_word(None) == ""
    windows.asks_about(windows.python, "Allow", [PUBLIC])
    assert words() == {PRIVATE: "closed", PUBLIC: "public, open", DOMAIN: "work"}
    windows.asks_about(windows.python, "Allow", [PUBLIC, DOMAIN])
    assert words()[DOMAIN] == ""                         # a person's own answer at work
    windows.asks_about(windows.python, "Allow", [PUBLIC])
    windows.rule("Sautium (TCP 18000, closed)", action="Block", networks=[PUBLIC, DOMAIN], **port)
    windows.rule("Sautium (TCP 18000)", networks=[PRIVATE], **port)
    assert words() == {PRIVATE: "", PUBLIC: "public", DOMAIN: "work"}
    windows.asks_about(windows.python, "Block", [PRIVATE, PUBLIC])
    assert words() == {PRIVATE: "cancelled", PUBLIC: "public", DOMAIN: "work"}
    windows.rules = {}
    windows.rule("by hand", action="Block", networks=[PRIVATE], **port)
    assert words()[PRIVATE] == "blocked"                # no question of Windows' made that one
    windows.rules = {}
    windows.rule("by hand", ports=[18000])
    windows.switches["DoNotAllowExceptions"] = 1        # over any rule
    assert words() == {PRIVATE: "shut", PUBLIC: "public", DOMAIN: "work"}
    windows.switches["EnableFirewall"] = 0              # the person's own switch: nothing is kept out
    assert words() == {PRIVATE: "", PUBLIC: "", DOMAIN: ""}
    windows.switches = {}                               # neither ever touched
    assert words() == {PRIVATE: "", PUBLIC: "public, open", DOMAIN: ""}


def test_a_firewall_that_cannot_be_read_is_no_word(windows, monkeypatch):
    def denied(kind, name):
        raise PermissionError(5, "denied")
    monkeypatch.setattr(sys.modules["winreg"], "QueryValueEx", denied)
    assert windows.node().firewall_word(PRIVATE) == ""


def test_the_window_reads_no_half_of_our_step(windows, monkeypatch):
    """The rules go out before ours come in: read between, the words would
    change twice at a press."""
    windows.asks_about(windows.python)
    node, begun, go_on, answers = windows.node(), threading.Event(), threading.Event(), []
    add = windows.netsh

    def slowly(argv):
        if argv[3] == "add":
            begun.set()
            assert go_on.wait(10)
        add(argv)
    monkeypatch.setattr(windows, "netsh", slowly)
    step = threading.Thread(target=node.let_devices_in)
    step.start()
    assert begun.wait(10) and windows.rules == {}
    word = threading.Thread(target=lambda: answers.append(node.firewall_word(PRIVATE)))
    word.start()
    word.join(0.3)
    assert answers == []
    go_on.set()
    step.join(10), word.join(10)
    assert answers == [""]


def test_the_uninstaller_takes_out_both_programs_rules_and_no_docker_nodes():
    """By program, as the rules are made: by the name alone a Cancel's Block
    stayed behind for the next installation, and a Docker node on the same
    computer lost its own rule."""
    script = (REPO_ROOT / "desktop" / "installer" / "sautium.iss").read_text(encoding="utf-8")
    [dockers] = re.findall(r'add rule name="([^"]+)"', (REPO_ROOT / "docs" / "DOCKER.md").read_text(encoding="utf-8"))
    assert dockers.startswith(windows_firewall.OURS) and f"$_.DisplayName -ne ''{dockers}''" in script
    assert f"-DisplayName ''{windows_firewall.OURS}*''" in script
    assert "delete rule name=all dir=in (''program='' + $p)" in script
    sweep = script[script.index("procedure RemoveFirewallRules();"):script.index("procedure CurUninstallStepChanged(")]
    assert {path.split("\\", 1)[1].rsplit("\\", 1)[1].lower() for path in re.findall(r"'(\{\w+\}[^']+)'", sweep)} == {
        "powershell.exe", "python.exe", windows_firewall.LAUNCHER_PROGRAM}
