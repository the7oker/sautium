"""The names a new person is given are the ones they find (FIRST-HOUR-1): the
installers' notes said "Choose Music Folder…" and "Scan Library", buttons the
launcher's window has not, and the wizard sent people to "Settings" for the
network, the output and the assistant, which are pages under More. The sizes
the notes name are the loads' own."""

import ast
import re

import pytest

from desktop import dump_sizes
from tests.conftest import REPO_ROOT

DESKTOP = REPO_ROOT / "desktop"
# Each page a sentence of the launcher's process, or an installer's, may name
SAYS = ("wizard.py", "launcher.py", "settings.py", "setup_words.py", "build_windows.py", "build_macos.py",
        "service_manager.py", "backup_task.py", "restore.py")


def _strings(name: str) -> list:
    """The file's string literals, each joined as Python joins it: what is
    said, without the comments."""
    tree = ast.parse((DESKTOP / name).read_text(encoding="utf-8"))
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def _note(name: str) -> str:
    tree = ast.parse((DESKTOP / name).read_text(encoding="utf-8"))
    [note] = [node.value.value for node in tree.body if isinstance(node, ast.Assign)
              and node.targets[0].id == "FIRST_LAUNCH_NOTE"]
    return note.format(gatekeeper="", **dump_sizes.MUSICBRAINZ.said())


def _pages() -> set:
    shell = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")
    pages = set(re.findall(r"^ +\['\w+', +'more/[\w-]+', +ICON_\w+, +'([^']+)'", shell, re.M))
    pages |= set(re.findall(r'data-go="more/[\w-]+"[^>]*>\s*<span class="more-icon">[^<]*</span>\s*'
                            r'<span class="more-label">([^<$]+)</span>', shell))
    assert {"Network", "Audio output", "AI assistant", "Library"} <= pages
    return pages


@pytest.mark.parametrize("name", SAYS)
def test_every_page_named_under_more_is_one(name):
    pages = _pages()
    for text in _strings(name):
        for named in re.findall(r"More ›\s+([^›]{1,40})", text):
            assert any(re.sub(r"\s+", " ", named).startswith(page) for page in pages), text


def test_the_wizard_sends_nobody_to_settings():
    """The launcher's "Settings & Tools" holds none of what the wizard says
    can be changed later."""
    said = [text for text in _strings("wizard.py") if re.search(r"\bSettings\b(?! & Tools)", text)]
    assert [text for text in said if text != "SettingsError" and "\n" not in text] == []


@pytest.mark.parametrize("name", ["build_windows.py", "build_macos.py"])
def test_the_installers_note_names_the_windows_buttons_and_the_loads_sizes(name):
    note = re.sub(r"\s+", " ", _note(name))
    buttons = {"Add Music Folder…", "Open Web UI", "Quit"}
    for button in buttons:
        assert button in _strings("launcher.py") and f'"{button}"' in note
    quoted = set(re.findall(r'"([^"]+)"', note))
    assert quoted - buttons <= {"Windows Command Processor", "Python", "Sautium"}    # the names Windows asks by
    size = dump_sizes.MUSICBRAINZ.said()
    assert f"about {size['archive_gb']} GB to download, {size['needs_gb']} GB free while it installs" in note
    assert "does not go to sleep by itself" in note


# -- a node set up by hand -------------------------------------------------------------------

def _env_example() -> dict:
    lines = (REPO_ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    return dict(line.split("=", 1) for line in lines if line and not line.startswith("#"))


def test_the_example_settings_name_nobodys_folder():
    """`MUSIC_HOST_PATH=E:/Music` stood there as a live value: a Mac's or a
    Linux machine's library was stored under it."""
    env = _env_example()
    assert (env["MUSIC_LIBRARY_PATH"], env["MUSIC_HOST_PATH"]) == ("", "")
    assert "COMPOSE_FILE" not in env


def test_a_node_by_hand_names_its_compose_file_once():
    """A bare `docker compose up -d` started the NVIDIA file on a Mac, WSL or
    Pi node: the file is named in .env, and no command of the page names one."""
    page = (REPO_ROOT / "docs" / "DOCKER.md").read_text(encoding="utf-8")
    example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    named = {"docker-compose.wsl.yml", "docker-compose.mac.yml", "docker-compose.pi.yml"}
    for text in (page, example):
        files = set(re.findall(r"COMPOSE_FILE=(\S+?\.yml)", text))
        assert files == named and all((REPO_ROOT / name).exists() for name in files)
    assert re.findall(r"docker compose\s+-f", page) == []


def test_no_command_of_the_docker_page_names_a_release():
    """An example's name gets pasted as it stands: a new node would start on
    an old release. `v<version>` fails where it is pasted."""
    page = (REPO_ROOT / "docs" / "DOCKER.md").read_text(encoding="utf-8")
    assert "git checkout v<version>" in page
    assert re.findall(r"\bv\d+\.\d+\.\d+", page) == []
