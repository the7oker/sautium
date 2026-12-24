"""The agent CLIs' pins (scripts/agent_pins.py): the candidate rule clause by
clause, the notes sliced and marked, the bump through a fake npm, the
Dockerfile's ARGs, the registry's signature — on registry, advisory and
GitHub documents cut from the real ones of 2026-12-02 (tests/fixtures/
agent_pins), served by a fake of the network: nothing here leaves the
machine. And the lean-on list held to the runners: every flag, `-c` key,
subcommand and environment variable a spawn of either CLI uses is named in
it, so a new one cannot ship without the bump's reading looking for it."""

import base64
import copy
import datetime as dt
import hashlib
import importlib.util
import io
import json
import lzma
import subprocess
import sys
import tarfile
import textwrap
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "agent_pins"
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

_spec = importlib.util.spec_from_file_location("agent_pins", ROOT / "scripts" / "agent_pins.py")
pins = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pins)

CLAUDE, CODEX = pins.CLIS["claude"], pins.CLIS["codex"]
NOW = dt.datetime(2026, 12, 2, 10, 40, tzinfo=dt.timezone.utc)
REG = pins.REGISTRY
GH = pins.GITHUB_API


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


def at(doc, version):
    return dt.datetime.fromisoformat(doc["time"][version].replace("Z", "+00:00"))


class Web:
    """The network as the tool sees it (pins.open_url): the registry's
    documents, its bulk advisory endpoint (`advisories`: (package, version) →
    the items it answers), Claude Code's platform packages (`platforms`, a
    platform missing → 404), GitHub's advisories and notes, and any `routes`
    a test adds."""

    def __init__(self):
        self.claude = fixture("claude-code.json")
        self.codex = fixture("codex.json")
        self.platform = fixture("claude-code-linux-x64-2.1.316.json")
        self.platforms = {"darwin-arm64", "darwin-x64", "linux-arm64", "linux-arm64-musl", "linux-x64",
                          "linux-x64-musl", "win32-arm64", "win32-x64"}
        self.advisories = {}
        self.github = fixture("github-advisories-claude-code.json")
        self.routes = {}
        self.calls = []

    def advisory(self, package, version, ghsa="GHSA-5xjx-9qx6-jcrv"):
        self.advisories[(package, version)] = [{
            "id": 1, "url": f"https://github.com/advisories/{ghsa}", "title": "a test advisory",
            "severity": "high", "vulnerable_versions": "<9.9.9", "cwe": [], "cvss": {"score": 0}}]

    def answer(self, url, data):
        if url in self.routes:
            route = self.routes[url]
            return route(data) if callable(route) else route
        if url == f"{REG}/@anthropic-ai%2Fclaude-code":
            return self.claude
        if url == f"{REG}/@openai%2Fcodex":
            return self.codex
        if url == f"{REG}/-/npm/v1/security/advisories/bulk":
            found = {}
            for name, versions in json.loads(data).items():
                items = [i for v in versions for i in self.advisories.get((name, v), [])]
                if items:
                    found[name] = items
            return found
        prefix = f"{REG}/@anthropic-ai/claude-code-"
        if url.startswith(prefix):
            plat, version = url[len(prefix):].split("/")
            if plat not in self.platforms:
                return None
            manifest = copy.deepcopy(self.platform)
            manifest.update(name=f"@anthropic-ai/claude-code-{plat}", version=version)
            return manifest
        if url.startswith(f"{GH}/advisories/"):
            ghsa = url.rsplit("/", 1)[1]
            return next(a for a in self.github if a["ghsa_id"] == ghsa)
        if url.startswith(f"{GH}/advisories?"):
            return self.github
        return None

    def open_url(self, url, data=None, headers=None):
        self.calls.append(url)
        body = self.answer(url, data)
        if body is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if not isinstance(body, bytes):
            body = (body if isinstance(body, str) else json.dumps(body)).encode()
        return io.BytesIO(body)


@pytest.fixture
def web(monkeypatch):
    fake = Web()
    monkeypatch.setattr(pins, "open_url", fake.open_url)
    return fake


@pytest.fixture
def tree(tmp_path):
    """A checkout's pins: Claude Code 2.1.316, Codex 0.166.0."""
    for cli, version in ((CLAUDE, "2.1.316"), (CODEX, "0.166.0")):
        folder = tmp_path / "backend" / "agents" / cli.folder
        folder.mkdir(parents=True)
        (folder / "package.json").write_text(json.dumps({
            "private": True, "description": "the CLI the image installs",
            "dependencies": {cli.package: version}}, indent=2) + "\n")
        (folder / "package-lock.json").write_text(json.dumps({"name": "w", "lockfileVersion": 3}))
    return tmp_path


def assess(web, cli, now=NOW, pin=None):
    doc = web.claude if cli is CLAUDE else web.codex
    return pins.assess(cli, pin or ("2.1.316" if cli is CLAUDE else "0.166.0"), doc, now)


# -- the rule ------------------------------------------------------------------------------

def test_todays_candidates_are_the_design_pages(web):
    claude, codex = assess(web, CLAUDE), assess(web, CODEX)

    assert (claude["verdict"], claude["candidate"], claude["newer"]) == ("routine", "2.1.331", "2.1.332")
    assert claude["between"] == ["2.1.317", "2.1.321", "2.1.325", "2.1.329", "2.1.330", "2.1.331"]
    assert claude["held"] == [] and claude["advisories"] == {"pin": [], "candidate": []}
    assert (codex["verdict"], codex["candidate"], codex["newer"]) == ("routine", "0.172.0", "0.173.0")
    assert codex["held"] == []


def test_only_plain_versions_count_never_a_platform_build_or_a_pre_release(web):
    versions = pins.plain_versions(web.codex)

    assert "0.172.0-linux-x64" in web.codex["versions"] and "0.175.0-alpha.6" in web.codex["versions"]
    assert versions == ["0.102.0", "0.166.0", "0.171.0", "0.172.0", "0.173.0"]


def test_claude_code_is_capped_at_the_stable_dist_tag(web):
    web.claude["dist-tags"]["stable"] = "2.1.334"
    assert assess(web, CLAUDE)["candidate"] == "2.1.332"      # the rule alone

    web.claude["dist-tags"]["stable"] = "2.1.329"
    assert assess(web, CLAUDE)["candidate"] == "2.1.329"


def test_no_stable_dist_tag_holds_claude_code(web):
    del web.claude["dist-tags"]["stable"]

    result = assess(web, CLAUDE)

    assert result["verdict"] == "held"
    assert any("stable" in reason for reason in result["held"])


def test_a_candidate_is_a_week_old(web):
    week_less_a_minute = at(web.codex, "0.172.0") + pins.WEEK - dt.timedelta(minutes=1)

    assert assess(web, CODEX, now=week_less_a_minute)["candidate"] == "0.171.0"
    assert assess(web, CODEX, now=week_less_a_minute + dt.timedelta(minutes=2))["candidate"] == "0.172.0"


def test_a_candidate_has_a_newer_plain_release_after_it(web):
    for v in [v for v in web.codex["versions"] if v.startswith("0.173.0")]:
        del web.codex["versions"][v], web.codex["time"][v]

    assert assess(web, CODEX)["candidate"] == "0.171.0"


def test_a_deprecation_above_the_candidate_holds_it_for_a_reading(web):
    web.codex["versions"]["0.173.0"]["deprecated"] = "use 0.173.1"

    result = assess(web, CODEX)

    assert (result["verdict"], result["candidate"]) == ("held", "0.172.0")
    assert result["held"] == ["0.173.0 deprecated: use 0.173.1"]
    assert result["advisories"]["candidate"] is None


def test_a_deprecated_platform_build_holds_too(web):
    web.codex["versions"]["0.172.0-linux-arm64"]["deprecated"] = "bad MUSL binaries on Linux"

    result = assess(web, CODEX)

    assert result["verdict"] == "held"
    assert result["held"] == ["0.172.0-linux-arm64 deprecated: bad MUSL binaries on Linux"]


def test_a_deprecation_or_withdrawal_behind_the_pin_holds_nothing(web):
    assert web.codex["versions"]["0.102.0"]["deprecated"]
    assert "2.1.88" in web.claude["time"] and "2.1.88" not in web.claude["versions"]

    assert assess(web, CODEX)["verdict"] == assess(web, CLAUDE)["verdict"] == "routine"


def test_a_withdrawal_above_holds(web):
    del web.codex["versions"]["0.173.0"]

    result = assess(web, CODEX)

    assert result["verdict"] == "held"
    assert result["held"][0].startswith("0.173.0 withdrawn (published 2026-12-02")
    assert result["withdrawals"] == ["0.173.0"]


def test_an_advisory_on_a_candidate_skips_it(web):
    web.advisory("@openai/codex", "0.172.0")

    result = assess(web, CODEX)

    assert (result["verdict"], result["candidate"]) == ("routine", "0.171.0")
    assert [s["version"] for s in result["skipped"]] == ["0.172.0"]
    assert result["skipped"][0]["advisories"][0]["id"] == "GHSA-5xjx-9qx6-jcrv"


@pytest.mark.parametrize("cli, package, version, expected", [
    (CODEX, "@openai/codex", "0.172.0-linux-x64", "0.171.0"),
    (CLAUDE, "@anthropic-ai/claude-code-linux-arm64", "2.1.331", "2.1.330"),
])
def test_an_advisory_on_a_platform_package_skips_the_version(web, cli, package, version, expected):
    web.advisory(package, version)

    assert assess(web, cli)["candidate"] == expected


def test_an_advisory_on_the_pin_is_a_hurry_two_days_old_and_at_least_the_first_patched(web):
    web.advisory("@openai/codex", "0.166.0")
    web.github[0]["vulnerabilities"] = [{"package": {"ecosystem": "npm", "name": "@openai/codex"},
                                         "vulnerable_version_range": "< 0.173.0",
                                         "first_patched_version": "0.173.0"}]
    newer = dict(web.codex["versions"]["0.173.0"], version="0.174.0")
    web.codex["versions"]["0.174.0"] = newer
    web.codex["time"]["0.174.0"] = "2026-12-05T00:00:00.000Z"
    published = at(web.codex, "0.173.0")

    early = assess(web, CODEX, now=published + dt.timedelta(hours=47))
    ready = assess(web, CODEX, now=published + dt.timedelta(hours=49))

    assert (early["verdict"], early["candidate"]) == ("hurry", None)
    assert early["held"] == ["no release at or above 0.173.0 meets the rule yet"]
    assert (ready["verdict"], ready["candidate"]) == ("hurry", "0.173.0")
    assert ready["hurry"] == {"first_patched": "0.173.0", "min_age_hours": 48}
    assert ready["advisories"]["pin"][0]["package"] == "@openai/codex"
    assert pins.exit_code({"clis": {"codex": ready}}) == 2


def test_a_hurry_takes_stable_where_it_is_patched_and_passes_it_where_it_is_not(web):
    web.advisory("@anthropic-ai/claude-code", "2.1.316")
    web.github[0]["vulnerabilities"] = [{"package": {"ecosystem": "npm", "name": "@anthropic-ai/claude-code"},
                                         "vulnerable_version_range": "< 2.1.329",
                                         "first_patched_version": "2.1.329"}]
    now = at(web.claude, "2.1.332") + dt.timedelta(hours=49)

    web.claude["dist-tags"]["stable"] = "2.1.330"
    patched = assess(web, CLAUDE, now=now)
    web.claude["dist-tags"]["stable"] = "2.1.320"
    behind = assess(web, CLAUDE, now=now)

    assert (patched["verdict"], patched["candidate"]) == ("hurry", "2.1.330")
    assert patched["cap"]["lifted"] is False
    assert (behind["verdict"], behind["candidate"]) == ("hurry", "2.1.332")
    assert behind["cap"] == {"tag": "stable", "version": "2.1.320", "lifted": True}
    assert "not the hurry's cap" in "\n".join(pins.describe(behind))


def test_a_platform_package_the_candidate_does_not_name_holds_it(web):
    del web.claude["versions"]["2.1.331"]["optionalDependencies"]["@anthropic-ai/claude-code-linux-arm64"]

    result = assess(web, CLAUDE)

    assert (result["verdict"], result["candidate"]) == ("held", "2.1.331")
    assert result["held"] == ["2.1.331 names no linux-arm64 platform package"]


def test_a_platform_package_missing_from_the_registry_or_unsigned_holds_it(web):
    web.platforms.discard("darwin-x64")
    web.platform["dist"]["signatures"] = []

    result = assess(web, CLAUDE)

    assert result["verdict"] == "held"
    assert "darwin-x64: @anthropic-ai/claude-code-darwin-x64@2.1.331 is not in the registry" in result["held"]
    assert "linux-x64: @anthropic-ai/claude-code-linux-x64@2.1.331 has no integrity or no registry signature" \
        in result["held"]


def test_a_pin_that_is_the_candidate_is_current(web):
    assert assess(web, CODEX, pin="0.172.0")["verdict"] == "current"


def test_check_reads_the_pins_and_exits_by_the_worst_verdict(web, tree):
    report = pins.check(tree, NOW)
    assert report["checked_at"] == "2026-12-02T10:40:00Z"
    assert pins.exit_code(report) == 0

    web.codex["versions"]["0.173.0"]["deprecated"] = "pulled"
    assert pins.exit_code(pins.check(tree, NOW)) == 3


def test_the_registry_documents_are_read_at_their_scoped_urls(web, tree):
    pins.check(tree, NOW)

    assert f"{REG}/@anthropic-ai%2Fclaude-code" in web.calls and f"{REG}/@openai%2Fcodex" in web.calls
    assert f"{REG}/@anthropic-ai/claude-code-linux-arm64/2.1.331" in web.calls


@pytest.mark.parametrize("version, spec, covered", [
    ("2.1.316", "< 2.1.251", False),
    ("2.1.200", ">= 0.2.54, < 2.1.251", True),
    ("2.1.251", "<= 2.1.251", True),
    ("0.1.0", ">= 0.2.54, < 2.1.163", False),
    ("2.1.316", "< 2.1.0-beta", None),
])
def test_github_ranges(version, spec, covered):
    assert pins.in_range(version, spec) is covered


# -- notes ------------------------------------------------------------------------------------

COMMIT = "cd0d917542f2e5047352fc0bd7a1a488605d039a"


@pytest.fixture
def notes_web(web):
    web.routes[f"{GH}/repos/anthropics/claude-code/commits/main"] = COMMIT
    web.routes[f"{pins.GITHUB_RAW}/anthropics/claude-code/{COMMIT}/CHANGELOG.md"] = \
        (FIXTURES / "CHANGELOG.md").read_bytes()
    web.routes[f"{GH}/repos/openai/codex/releases/tags/rust-v0.172.0"] = {
        "tag_name": "rust-v0.172.0", "body": (FIXTURES / "codex-rust-v0.172.0.md").read_text()}
    return web


def test_claude_codes_notes_are_the_changelog_between_the_pin_and_the_candidate(notes_web, tree):
    text = pins.notes(tree, CLAUDE, None, NOW)

    headings = [line for line in text.splitlines() if line.startswith("## 2.1.")]
    assert headings == ["## 2.1.331 (published 2026-11-23)", "## 2.1.330 (published 2026-11-20)",
                        "## 2.1.329 (published 2026-11-19)", "## 2.1.325 (published 2026-11-13)",
                        "## 2.1.321 (published 2026-11-09)", "## 2.1.317 (published 2026-11-02)"]
    assert "ULTRATHINK" not in text and "auth login` reporting" not in text      # 2.1.316 and 2.1.332
    assert f"(no notes at {pins.GITHUB_RAW}/anthropics/claude-code/{COMMIT}/CHANGELOG.md)" in text
    assert "[security] - Fixed a security issue in how zstd-compressed responses are decoded" in text
    mods = next(line for line in text.splitlines() if "mods' own tool calls" in line)
    assert mods.startswith("[-p, --permission-mode, MCP client, mods] - Changed mods'")
    assert "Candidate by scripts/agent_pins.py check (2026-12-02): Claude Code 2.1.331 (stable) " \
           "(published 11-23, newer: 2.1.332)." in text
    assert "agents: Claude Code 2.1.316 → 2.1.331 (AGENT-BUMP 2026-12-02)" in text
    assert "Advisories: none on pin or candidate." in text


def test_codex_notes_are_its_release_bodies_marked(notes_web, tree):
    text = pins.notes(tree, CODEX, None, NOW)

    assert "## 0.172.0 (published 2026-11-24)" in text and "### Bug Fixes" in text
    assert f"(no notes at {GH}/repos/openai/codex/releases/tags/rust-v0.171.0)" in text
    lazy = next(line for line in text.splitlines() if "#62366" in line)
    assert lazy.startswith("[") and "mcp_optional_startup_grace_ms" in lazy.split("]")[0]
    resume = next(line for line in text.splitlines() if "#62194" in line)
    assert {"exec resume", "sandbox_mode"} <= set(resume[1:resume.index("]")].split(", "))
    assert "- Follow thread links" in text.splitlines()[text.splitlines().index("### New Features") + 2]


def test_notes_name_the_ranges_advisories(notes_web, tree):
    notes_web.github[0]["vulnerabilities"][0]["vulnerable_version_range"] = "< 2.1.320"

    text = pins.notes(tree, CLAUDE, "2.1.325", NOW)

    assert "- GHSA-5xjx-9qx6-jcrv (high, < 2.1.320, first patched 2.1.251; covers 2.1.316, not 2.1.325): " \
           "Claude Code: TOCTOU Race in Edit Tool" in text
    assert "GHSA-fg94-h982-f3mm" not in text
    assert "Claude Code 2.1.325 named by hand; the check's candidate (2026-12-02): 2.1.331." in text


def test_notes_refuse_a_target_not_above_the_pin(notes_web, tree):
    with pytest.raises(pins.Refused, match="not above the pin"):
        pins.notes(tree, CODEX, "0.166.0", NOW)


# -- bump --------------------------------------------------------------------------------------

FAKE_NPM = textwrap.dedent("""\
    import json, os, sys
    from pathlib import Path
    Path(sys.argv[0]).with_name("npm-call.json").write_text(json.dumps(
        {"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ),
         "userconfig": Path(os.environ["npm_config_userconfig"]).read_text()}))
    package = json.loads(Path("package.json").read_text())
    (name, version), = package["dependencies"].items()
    registry = "https://registry.npmjs.org"
    entry = {"version": version, "resolved": f"{registry}/{name}/-/x-{version}.tgz",
             "integrity": "sha512-" + "A" * 86 + "=="}
    Path("package-lock.json").write_text(json.dumps({
        "name": Path.cwd().name, "lockfileVersion": 3, "requires": True,
        "packages": {"": {"dependencies": package["dependencies"]}, f"node_modules/{name}": entry}}, indent=2))
""")


@pytest.fixture
def npm(tmp_path):
    script = tmp_path / "npm-bin" / "npm.py"
    script.parent.mkdir()
    script.write_text(FAKE_NPM)
    return [sys.executable, str(script)]


def npm_call(npm):
    return json.loads(Path(npm[1]).with_name("npm-call.json").read_text())


def test_bump_writes_the_one_dependency_and_the_lockfile_the_pinned_npm_made(tree, npm):
    pins.bump(tree, CODEX, "0.172.0", verify=False, npm=npm)

    folder = tree / "backend" / "agents" / "codex"
    package = json.loads((folder / "package.json").read_text())
    assert package == {"private": True, "description": "the CLI the image installs",
                       "dependencies": {"@openai/codex": "0.172.0"}}
    lock = json.loads((folder / "package-lock.json").read_text())
    assert lock["name"] == "w" and lock["packages"]["node_modules/@openai/codex"]["version"] == "0.172.0"
    call = npm_call(npm)
    assert call["argv"] == ["install", "--package-lock-only", "--ignore-scripts", "--no-audit", "--no-fund"]
    assert Path(call["cwd"]).name == "w"
    assert call["env"]["npm_config_registry"] == "https://registry.npmjs.org/"
    assert call["userconfig"] == ""
    assert {k for k in call["env"] if k.lower().startswith("npm_")} == {
        "npm_config_userconfig", "npm_config_globalconfig", "npm_config_cache", "npm_config_registry",
        "npm_config_update_notifier"}
    assert Path(call["env"]["HOME"]) != Path.home()


def test_bump_leaves_the_tree_alone_when_the_lockfile_fetches_from_elsewhere(tree, npm):
    Path(npm[1]).write_text(FAKE_NPM.replace('"https://registry.npmjs.org"', '"https://mirror.example"'))
    before = (tree / "backend" / "agents" / "codex" / "package.json").read_text()

    with pytest.raises(pins.Refused, match="is not fetched from https://registry.npmjs.org"):
        pins.bump(tree, CODEX, "0.172.0", verify=False, npm=npm)

    assert (tree / "backend" / "agents" / "codex" / "package.json").read_text() == before


def test_bump_refuses_a_version_that_is_not_plain(tree, npm):
    with pytest.raises(pins.Refused, match="not a plain"):
        pins.bump(tree, CODEX, "0.172.0-linux-x64", verify=False, npm=npm)


def test_the_npm_is_the_one_of_the_nodejs_the_image_pins(tmp_path, web, monkeypatch):
    payload = io.BytesIO()
    with tarfile.open(fileobj=payload, mode="w") as tar:
        for member in ("bin/node", "lib/node_modules/npm/bin/npm-cli.js"):
            info = tarfile.TarInfo(f"node-v22.0.0-linux-x64/{member}")
            info.size, info.mode = 2, 0o755
            tar.addfile(info, io.BytesIO(b"#!"))
    archive = lzma.compress(payload.getvalue())
    (tmp_path / "backend").mkdir()
    dockerfile = tmp_path / "backend" / "Dockerfile.mac"
    dockerfile.write_text(f"ARG NODE_VERSION=22.0.0\nARG NODE_SHA256_ARM64={'0' * 64}\n"
                          f"ARG NODE_SHA256_AMD64={hashlib.sha256(archive).hexdigest()}\n")
    url = "https://nodejs.org/dist/v22.0.0/node-v22.0.0-linux-x64.tar.xz"
    web.routes[url] = archive
    monkeypatch.setattr(pins, "host_node_arch", lambda: ("x64", "AMD64"))
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    npm = pins.pinned_npm(tmp_path, scratch)

    assert web.calls == [url]
    assert npm == [str(scratch / "node-v22.0.0-linux-x64" / "bin" / "node"),
                   str(scratch / "node-v22.0.0-linux-x64" / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js")]
    assert all(Path(p).is_file() for p in npm)

    web.routes[url] = archive + b"\0"
    with pytest.raises(pins.Refused, match="the image pins"):
        pins.pinned_npm(tmp_path, tmp_path / "scratch")


DOCKERFILE = """\
FROM node AS codex
ARG ASSISTANT_CLI=1
ARG CODEX_RELEASE_TAG=rust-v0.166.0
ARG CODEX_LICENSE_SHA256=aaaa
ARG CODEX_NOTICE_SHA256=bbbb
RUN echo "${CODEX_RELEASE_TAG}"
"""


def test_the_dockerfiles_args_are_rewritten_in_place():
    text = pins.set_dockerfile_args(DOCKERFILE, {"CODEX_RELEASE_TAG": "rust-v0.172.0",
                                                 "CODEX_LICENSE_SHA256": "cc", "CODEX_NOTICE_SHA256": "dd"})

    assert text == DOCKERFILE.replace("rust-v0.166.0", "rust-v0.172.0").replace("=aaaa", "=cc") \
        .replace("=bbbb", "=dd")
    assert pins.dockerfile_args(text)["CODEX_RELEASE_TAG"] == "rust-v0.172.0"


def test_a_missing_arg_is_refused_by_name():
    with pytest.raises(pins.Refused, match="no `ARG CODEX_NOTICE_SHA256=` line"):
        pins.set_dockerfile_args(DOCKERFILE.replace("ARG CODEX_NOTICE_SHA256=bbbb\n", ""),
                                 {"CODEX_NOTICE_SHA256": "dd"})


def test_bump_verify_fetches_each_tarball_and_writes_codexs_licence_args(tree, npm, web, monkeypatch):
    (tree / "backend" / "Dockerfile.mac").write_text(DOCKERFILE)
    tarball = b"the tarball"
    integrity = "sha512-" + base64.b64encode(hashlib.sha512(tarball).digest()).decode()
    lock_url = f"{REG}/@openai/codex/-/x-0.172.0.tgz"
    web.routes[lock_url] = tarball
    web.routes[f"{REG}/-/npm/v1/keys"] = fixture("npm-keys.json")
    web.routes[f"{REG}/@openai/codex/0.172.0"] = {"name": "@openai/codex", "version": "0.172.0", "dist": {
        "integrity": integrity, "tarball": lock_url, "signatures": [{"keyid": "k", "sig": "s"}]}}
    for name, body in (("LICENSE", b"license text"), ("NOTICE", b"notice text")):
        web.routes[f"{pins.GITHUB_RAW}/openai/codex/rust-v0.172.0/{name}"] = body
    signed = []
    monkeypatch.setattr(pins, "verify_signature", lambda *a, **k: signed.append(a[:3]))
    Path(npm[1]).write_text(FAKE_NPM.replace('"sha512-" + "A" * 86 + "=="', repr(integrity)))

    pins.bump(tree, CODEX, "0.172.0", verify=True, npm=npm)

    assert signed == [("@openai/codex", "0.172.0", integrity)]
    args = pins.dockerfile_args((tree / "backend" / "Dockerfile.mac").read_text())
    assert args["CODEX_RELEASE_TAG"] == "rust-v0.172.0"
    assert args["CODEX_LICENSE_SHA256"] == hashlib.sha256(b"license text").hexdigest()
    assert args["CODEX_NOTICE_SHA256"] == hashlib.sha256(b"notice text").hexdigest()

    web.routes[lock_url] = b"another tarball"
    with pytest.raises(pins.Refused, match="sha512 is not the lockfile's integrity"):
        pins.bump(tree, CODEX, "0.172.0", verify=True, npm=npm)


def test_the_registrys_signature_verifies_against_npms_published_key(web):
    keys = {k["keyid"]: k for k in fixture("npm-keys.json")["keys"]}
    manifest = web.claude["versions"]["2.1.331"]
    integrity, signatures = manifest["dist"]["integrity"], manifest["dist"]["signatures"]

    pins.verify_signature("@anthropic-ai/claude-code", "2.1.331", integrity, signatures, keys)

    with pytest.raises(pins.Refused, match="does not verify"):
        pins.verify_signature("@anthropic-ai/claude-code", "2.1.331", integrity.replace("E6", "F6"),
                              signatures, keys)
    with pytest.raises(pins.Refused, match="not a key npm publishes"):
        pins.verify_signature("@anthropic-ai/claude-code", "2.1.331", integrity,
                              [dict(signatures[0], keyid="SHA256:unknown")], keys)
    expired = next(k for k in keys.values() if k["expires"])
    with pytest.raises(pins.Refused, match="expired"):
        pins.verify_signature("@anthropic-ai/claude-code", "2.1.331", integrity,
                              [dict(signatures[0], keyid=expired["keyid"])], keys,
                              dt.datetime(2026, 11, 23, tzinfo=dt.timezone.utc))
    with pytest.raises(pins.Refused, match="no registry signature"):
        pins.verify_signature("@anthropic-ai/claude-code", "2.1.331", integrity, [], keys)


# -- the lean-on list holds the runners ------------------------------------------------------------

linux_only = pytest.mark.skipif(sys.platform != "linux", reason="the runners' Linux spawn setup")


def spawn_words(cmd, ids=()):
    """The subcommand, flags, `-c` keys and `--disable` features of one
    command line; a thread id the test passed is not a word."""
    args = [a for a in cmd[1:] if a not in ids]
    words, i = set(), 0
    while i < len(args) and not args[i].startswith("-"):
        i += 1
    if i:
        words.add(" ".join(args[:i]))
    for j in range(i, len(args)):
        arg, before = args[j], args[j - 1] if j > i else ""
        if arg == "--":
            words.add("--")
            break
        if arg.startswith("-") and before != "-c":
            words.add(arg)
        if before == "-c":
            key = arg.split("=", 1)[0].split(".")
            if key[0] == "mcp_servers":
                key[1] = "*"
                if len(key) > 3 and key[2] == "env":
                    key[3] = "*"
            words.add(".".join(key))
        if before == "--disable":
            words.add(arg)
    return words


class Spawns:
    def __init__(self):
        self.claude, self.codex = [], []
        self.claude_by_docker = {}


@pytest.fixture
def spawns(tmp_path, monkeypatch):
    """Every spawn of both runners recorded instead of run: the chat turns
    (stream and one call, each tool profile, resumed), the one-shots, the
    status looks, Codex's sign-in minted from a key."""
    import claude_code
    import claude_code_runner as runner
    import codex_cli
    import codex_runner
    from config import settings
    from providers.base import TurnEnd

    exe = tmp_path / "cli"
    exe.write_text("")
    config = {"mcpServers": {"assistant": {"command": "python3", "args": ["-m", "mcp_server"],
                                           "env": {"DB_PASSWORD": "pw", "BACKEND_URL": "http://localhost:8000"}}}}
    (tmp_path / "mcp.json").write_text(json.dumps(config))
    (tmp_path / "auth.json").write_text("{}")
    seen = Spawns()
    result = '{"type":"result","result":"ok","session_id":"s1","is_error":false,"loggedIn":false}'

    def run(cmd, **kwargs):
        (seen.claude if cmd[0] == str(exe) + "-claude" else seen.codex).append(cmd)
        out = result if kwargs.get("text") else result.encode()
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="" if kwargs.get("text") else b"")

    class Proc:
        returncode = 0

        def communicate(self, input=None, timeout=None):
            return "", ""

    def popen(cmd, **kwargs):
        seen.codex.append(cmd)
        return Proc()

    def refused(into):
        def spawn(cmd, *args, **kwargs):
            into.append(cmd)
            raise OSError(2, "recorded, not run")
        return spawn

    claude_exe = Path(str(exe) + "-claude")
    claude_exe.write_text("")
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(runner, "agent_workdir", lambda name: tmp_path)
    monkeypatch.setattr(runner, "_resolve_claude_executable", lambda: str(claude_exe))
    monkeypatch.setattr(runner, "_has_snapshot_switch", lambda exe, mtime: True)
    monkeypatch.setattr(runner, "_end_assistant_sessions", lambda: None)
    monkeypatch.setattr(runner, "MCP_CONFIG_PATH", str(tmp_path / "mcp.json"))
    monkeypatch.setattr(runner, "_spawn_claude", refused(seen.claude))
    monkeypatch.setattr(claude_code, "get_claude_executable", lambda: claude_exe)
    monkeypatch.setattr(codex_runner, "_resolve_codex_executable", lambda: str(exe))
    monkeypatch.setattr(codex_runner, "_codex_workdir", lambda: tmp_path)
    monkeypatch.setattr(codex_runner, "_codex_home", lambda: tmp_path)
    monkeypatch.setattr(codex_runner, "_write_instructions", lambda workdir: tmp_path / "instructions.md")
    monkeypatch.setattr(codex_runner, "_spawn_codex", refused(seen.codex))
    monkeypatch.setattr(codex_cli, "get_codex_executable", lambda: exe)
    monkeypatch.setattr(codex_cli, "codex_auth_file", lambda: tmp_path / "auth.json")
    monkeypatch.setattr(settings, "codex_api_key", "a key")

    for in_docker in (False, True):
        monkeypatch.setattr(runner, "IN_DOCKER", in_docker)
        for tools in (runner.LIBRARY, runner.RESEARCH, runner.TEXT):
            runner.call_claude_code("hello", "system", session_id="s0", resume=True, tools=tools, max_turns=3)
        list(runner._claude_code_stream("hello", str(tmp_path / "system.md"), None, "s0", True, None,
                                        TurnEnd()))
        seen.claude_by_docker[in_docker] = seen.claude[sum(map(len, seen.claude_by_docker.values())):]
    claude_code._cli_status()

    for resume in (False, True):
        list(codex_runner._codex_stream("hello", "thread-0", resume, None, TurnEnd()))
    codex_runner.call_codex_oneshot("hello", "system")
    codex_cli._cli_status()
    monkeypatch.setattr(codex_runner, "_codex_home", lambda: tmp_path / "no-home")
    codex_runner._ensure_auth(str(exe))
    return seen


def unnamed(cli, words):
    return sorted(w for w in words if w not in pins.LEAN_ON[cli])


@linux_only
def test_every_word_of_a_claude_spawn_is_on_the_lean_on_list(spawns):
    from desktop import agent_login

    words = set().union(*(spawn_words(cmd) for cmd in spawns.claude))
    words |= spawn_words(agent_login.claude_login_command("claude"))

    assert {"-p", "--tools", "--setting-sources", "--settings", "--resume", "--max-turns",
            "--system-prompt-snapshot", "--include-partial-messages", "auth status", "auth login"} <= words
    assert unnamed("claude", words) == []


@linux_only
def test_every_session_a_launcher_starts_leaves_the_accounts_skills_and_plugins(spawns, tmp_path, monkeypatch):
    """Claude Code 2.1.351 asks claude.ai for the skills of the account it is
    signed in to in a session that reads the person's settings (measured):
    the switches are on the chat turn, every one-shot and the launcher's
    sign-in probe. A Docker session reads no such settings and keeps its own."""
    from desktop import utils

    def settings(cmd):
        assert "-p" in cmd and cmd.count("--settings") == 1
        return json.loads(cmd[cmd.index("--settings") + 1])

    launcher, docker = spawns.claude_by_docker[False], spawns.claude_by_docker[True]
    assert len(launcher) == len(docker) == 4               # three tool profiles and the chat's stream
    before = len(spawns.claude)
    monkeypatch.setattr(utils, "get_claude_executable", lambda: tmp_path / "cli-claude")
    utils.claude_auth_verified(timeout=1)
    [probe] = spawns.claude[before:]
    for cmd in (*launcher, probe):
        assert settings(cmd) == {"syncClaudeAiSkills": False, "syncClaudeAiPlugins": False}
        assert "--setting-sources" not in cmd
    for cmd in docker:
        assert settings(cmd) == {"disableAllHooks": True, "autoMemoryEnabled": False}


@linux_only
def test_every_word_of_a_codex_spawn_is_on_the_lean_on_list(spawns):
    from desktop import agent_login

    words = set().union(*(spawn_words(cmd, ids=("thread-0",)) for cmd in spawns.codex))
    for device in (False, True):
        words |= spawn_words(agent_login.codex_login_command("codex", device))

    assert {"exec", "exec resume", "--ephemeral", "--disable", "hooks", "shell_tool", "shell_snapshot",
            "sandbox_mode", "mcp_servers.*.command", "mcp_servers.*.env.*", "mcp_servers.*.env_vars",
            "mcp_optional_startup_grace_ms", "login status", "--with-api-key", "--device-auth"} <= words
    assert unnamed("codex", words) == []


@linux_only
def test_every_variable_a_spawn_sets_is_on_the_lean_on_list(tmp_path, monkeypatch):
    """What each spawn's environment holds that the backend's own does not:
    the Claude env, the setup every agent spawn shares (run as root, where it
    demotes to the agent's account and HOME), Codex's MCP variables, and the
    launcher's sign-in setup."""
    import os

    import claude_code_runner as runner
    import codex_runner
    from desktop import agent_login
    from providers.base import TurnEnd

    monkeypatch.setattr(agent_login, "agent_env", lambda: {})
    monkeypatch.setattr(codex_runner, "agent_env", lambda: {})
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(runner.pwd, "getpwnam",
                        lambda name: SimpleNamespace(pw_uid=1000, pw_gid=1000, pw_dir=str(tmp_path)))
    config = {"mcpServers": {"assistant": {"command": "python3", "env": {"DB_PASSWORD": "pw"}}}}
    monkeypatch.setattr(codex_runner, "library_mcp_config", lambda: config)
    monkeypatch.setattr(codex_runner, "_codex_workdir", lambda: tmp_path)
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kwargs: started.append(kwargs["env"]))

    claude = set(runner._claude_env()) | set(runner.spawn_kwargs({})["env"])
    claude |= set(agent_login.native_popen_kwargs({})["env"])
    codex_runner._spawn_codex(["codex"], TurnEnd())
    codex = set(started[0]) | set(agent_login.native_popen_kwargs({})["env"])

    assert {"MAX_THINKING_TOKENS", "ENABLE_TOOL_SEARCH", "HOME"} <= claude
    # a chat begun on another account goes on (2.1.341's notes)
    assert runner._claude_env()["CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG"] == "1"
    assert {"DB_PASSWORD", "HOME"} <= codex
    assert unnamed("claude", claude) == [] and unnamed("codex", codex) == []


# Keys that are no name a line would quote: the bare separator, the event
# family, an environment variable every program has
NOT_QUOTED = {"--", "events", "HOME"}


def test_every_lean_on_key_marks_a_line_that_quotes_it():
    """A key whose pattern does not find the key itself would let the
    vendor's line naming it go unmarked."""
    for cli, keys in pins.LEAN_ON.items():
        for key in set(keys) - NOT_QUOTED:
            probe = key.replace("mcp_servers.*.", "mcp_servers.x.").replace(".env.*", ".env")
            assert key in pins.marks(cli, f"- Fixed `{probe}` handling"), (cli, key)
