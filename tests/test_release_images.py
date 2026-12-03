"""The node's image as a release names it (desktop/release_images.py,
desktop/release_images.json): the key that says whether the images a release
names are its own covers every input of the image and nothing else; a
machine pulls only what the signed tree names, by digest, and takes an image
only when it carries that digest; whatever the list cannot give ends in the
build, with the reason said."""

import json
import re
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

from desktop import release_images as ri  # noqa: E402

KEY = "ab" * 32
DIGEST = "sha256:" + "cd" * 32
OTHER = "sha256:" + "ef" * 32
INPUTS = ["Dockerfile.mac", "agents/claude-code", "node_user.py", "requirements-ml.txt", "requirements.txt"]


def ids(**moved):
    """git's object ids of a tree, as `object_id` gives them."""
    tree = {f"backend/{path}": f"{n:040x}" for n, path in enumerate(INPUTS, 1)}
    tree.update(moved)
    return tree.get


def listed(**changed) -> dict:
    found = {"format": 1, "context": "backend", "dockerfile": "Dockerfile.mac", "inputs": list(INPUTS),
             "runtime": ri.runtime_key("backend", INPUTS, ids()),
             "registries": ["ghcr.io/someone/sautium-node"],
             "images": {name: {"digest": DIGEST, "bytes": {"amd64": 500_000_000, "arm64": 520_000_000}}
                        for name in ri.VARIANTS}}
    found.update(changed)
    return found


def raw(**changed) -> bytes:
    return json.dumps(listed(**changed)).encode()


# -- the key -------------------------------------------------------------------

def test_the_key_moves_with_each_input_and_with_nothing_else():
    key = ri.runtime_key("backend", INPUTS, ids())
    assert re.fullmatch(r"[0-9a-f]{64}", key)
    for path in INPUTS:
        assert ri.runtime_key("backend", INPUTS, ids(**{f"backend/{path}": "f" * 40})) != key, path
    # a path that is no input — the node's code, the list itself — moves nothing
    assert ri.runtime_key("backend", INPUTS, ids(**{"backend/main.py": "f" * 40,
                                                    "desktop/release_images.json": "e" * 40})) == key
    # the list is part of the key, and its order is not
    assert ri.runtime_key("backend", INPUTS[:-1], ids()) != key
    assert ri.runtime_key("backend", list(reversed(INPUTS)), ids()) == key


def test_an_input_the_tree_lacks_is_no_key():
    with pytest.raises(ri.Unreadable, match="has no backend/node_user.py"):
        ri.runtime_key("backend", INPUTS, ids(**{"backend/node_user.py": None}))


def test_the_key_of_a_real_tree_follows_its_files(tmp_path):
    """Over git itself: a folder's id moves when a file is added under it."""
    def git(*args):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def key():
        return ri.runtime_key("backend", INPUTS, lambda path: subprocess.run(
            ["git", "-C", str(tmp_path), "rev-parse", "--verify", "--quiet", f"HEAD:{path}"],
            capture_output=True, text=True).stdout.strip() or None)

    git("init", "-q")
    for path in INPUTS:
        target = tmp_path / "backend" / (path if "." in path else f"{path}/package.json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(path)
    (tmp_path / "backend" / "main.py").write_text("code")
    git("add", "."), git("commit", "-qm", "one")
    first = key()
    (tmp_path / "backend" / "main.py").write_text("other code")
    git("commit", "-qam", "the code moves")
    assert key() == first
    (tmp_path / "backend" / "agents" / "claude-code" / "package-lock.json").write_text("{}")
    git("add", "."), git("commit", "-qm", "a file under an input folder")
    assert key() != first


# -- the tree's own list, and the Dockerfile it speaks for ---------------------

def copied_sources(dockerfile: str):
    """Every source a COPY or ADD of `dockerfile` takes from the build
    context (a line with --from= takes from a stage)."""
    text = re.sub(r"\\\n", " ", dockerfile)
    for line in text.splitlines():
        words = line.split()
        if not words or words[0].upper() not in ("COPY", "ADD"):
            continue
        if any(word.startswith("--from=") for word in words[1:]):
            continue
        yield from [word for word in words[1:] if not word.startswith("--")][:-1]


def uncovered(dockerfile: str, inputs) -> list:
    return [source for source in copied_sources(dockerfile)
            if not any(source.rstrip("/") == entry or source.startswith(entry + "/") for entry in inputs)]


def test_the_trees_list_names_every_input_of_the_image_and_the_image_copies_nothing_else():
    found = ri.parse((REPO / ri.PATH).read_bytes())
    dockerfile = (REPO / found["context"] / found["dockerfile"]).read_text()
    assert uncovered(dockerfile, found["inputs"]) == []
    # and the list names nothing the image does not take
    assert sorted(found["inputs"]) == sorted({source.rstrip("/") for source in copied_sources(dockerfile)}
                                             | {found["dockerfile"]})
    for entry in found["inputs"]:
        assert (REPO / found["context"] / entry).exists(), entry
    # the image is the node's runtime and none of its code: nothing copies the context whole
    assert "." not in set(copied_sources(dockerfile))
    # a line added to the Dockerfile and not to the list is seen
    assert uncovered(dockerfile + "\nCOPY extra.txt /x\n", found["inputs"]) == ["extra.txt"]
    assert uncovered(dockerfile + "\nADD streaming/ /opt/streaming/\n", found["inputs"]) == ["streaming/"]
    assert uncovered(dockerfile + "\nCOPY --link agents/claude-code/package.json /p\n", found["inputs"]) == []


def test_the_trees_list_is_the_published_one_and_names_the_variants_the_setup_makes():
    found = ri.parse((REPO / ri.PATH).read_bytes())
    # a list written against a lab registry is never the tree's
    assert found["registries"] == ["ghcr.io/the7oker/sautium-node"]
    assert set(found["images"]) <= set(ri.VARIANTS)
    spec = __import__("importlib.util").util.spec_from_file_location("sautium_setup", REPO / "scripts" / "setup.py")
    setup = __import__("importlib.util").util.module_from_spec(spec)
    spec.loader.exec_module(setup)
    made = {ri.variant(*(setup.image_choice({}, preset=preset, asked_preset=None, assistant=assistant)[key]
                         for _, key in setup.agent.IMAGE_ARGS))
            for preset in ("nano", None) for assistant in ("none", "claude", "codex")}
    assert made == set(ri.VARIANTS)
    assert tuple(arg for arg, _ in setup.agent.IMAGE_ARGS) == ri.ARGS


def test_a_variant_is_named_by_the_three_arguments_and_a_missing_one_is_the_dockerfiles_default():
    assert ri.variant("0", "0", "0") == "m0-a0-s0"
    assert ri.variant("", "", "") == "m1-a1-s1"
    assert ri.variant("1", "0", "") == "m1-a0-s1"
    assert (ri.architecture("aarch64"), ri.architecture("x86_64"), ri.architecture("riscv64")) == ("arm64", "amd64", None)


# -- the plan ------------------------------------------------------------------

def test_a_release_whose_list_names_this_install_is_pulled_by_digest_from_each_registry_in_order():
    planned = ri.plan(raw(registries=["ghcr.io/someone/sautium-node", "registry.example/mirror/sautium-node"]),
                      ids(), "m0-a0-s0", "arm64")
    assert planned.kind == "pull"
    assert planned.references == (f"ghcr.io/someone/sautium-node@{DIGEST}",
                                  f"registry.example/mirror/sautium-node@{DIGEST}")
    assert planned.size == 520_000_000 and planned.variant == "m0-a0-s0"
    assert planned.runtime == listed()["runtime"]
    assert ri.room_needed(planned) == int(520_000_000 * ri.ROOM_FACTOR) + ri.ROOM_SPARE
    assert ri.pull_timeout(planned) == 600 + 520_000_000 // 125_000
    # and never longer than the host agent's unit allows for
    assert ri.pull_timeout(planned._replace(size=4_000_000_000)) == ri.PULL_CEILING_S == 6 * 3600


@pytest.mark.parametrize("given, why", [
    (None, "names no images"),
    (b"x" * (ri.MAX_BYTES + 1), "larger than one"),
    (b"{not json", "does not parse"),
    (b"[]", "is not one"),
    (raw(format=2), "format this version does not read"),
    (raw(format=True), "format this version does not read"),
    (raw(runtime="0" * 64), "built for other inputs"),
    (raw(images={}), "no image for this install (m0-a0-s0)"),
    (raw(images={"m0-a0-s0": {"digest": DIGEST, "bytes": {"amd64": 5}}}), "this machine's architecture"),
    (raw(images={"m0-a0-s0": {"digest": "sha256:short", "bytes": {"arm64": 5}}}), "not an image"),
    (raw(images={"m0-a0-s0": {"digest": DIGEST, "bytes": {"arm64": "5"}}}), "not an image"),
    (raw(images={"m0-a0-s0": {"digest": DIGEST, "bytes": {"arm64": True}}}), "not an image"),
    (raw(images={"latest": {"digest": DIGEST, "bytes": {"arm64": 5}}}), "not an image"),
    (raw(registries=[]), "names no registry"),
    (raw(registries=[f"r{n}.example/sautium-node" for n in range(4)]), "names no registry"),
    (raw(registries=["ghcr.io/someone/sautium-node:latest"]), "names no registry"),
    (raw(registries=["--config=/tmp/x/y"]), "names no registry"),
    (raw(inputs=["../secret"]), "not a path of the tree"),
    (raw(inputs=["-rf"]), "not a path of the tree"),
    (raw(inputs=["Dockerfile.mac", ":(glob)**"]), "not a path of the tree"),
    (raw(inputs=["Dockerfile.mac", "Dockerfile.mac"]), "names no inputs"),
    (raw(context="/etc"), "not a path of the tree"),
    (raw(dockerfile="Dockerfile"), "not among its inputs"),
    (raw(inputs=INPUTS + ["gone.txt"]), "has no backend/gone.txt"),
], ids=lambda value: value if isinstance(value, str) else "list")
def test_whatever_the_list_cannot_give_is_a_build_with_its_reason(given, why):
    planned = ri.plan(given, ids(), "m0-a0-s0", "arm64")
    assert planned.kind == "build" and why in planned.why and planned.references == ()


def test_a_machine_of_no_built_architecture_builds():
    assert ri.plan(raw(), ids(), "m0-a0-s0", None).kind == "build"


def test_a_tree_whose_input_moved_since_its_images_were_built_names_none():
    assert ri.plan(raw(), ids(**{"backend/node_user.py": "f" * 40}), "m0-a0-s0", "arm64").kind == "build"
    assert ri.plan(raw(), ids(**{"backend/main.py": "f" * 40}), "m0-a0-s0", "arm64").kind == "pull"


SOURCES = "sha256:" + "5e" * 32


def test_the_sources_beside_each_image_are_the_releases_to_check_and_a_box_reads_past_them():
    """Each image a release names goes with its package list and the
    sources of its GPL and LGPL packages, published beside it and named in
    the list (scripts/release.py images build). Format 1 still: the readers
    an installed box runs keep only what they use of an entry and of the
    file, so a list that gains a key — this one, or one to come — plans the
    same pull for them; the release checks the sources, no box pulls them."""
    images = {name: {"digest": DIGEST, "bytes": {"amd64": 500_000_000, "arm64": 520_000_000}, "sources": SOURCES,
                     "a key to come": {"any": "thing"}} for name in ri.VARIANTS}
    given = raw(images=images, **{"a key to come": [1, 2]})
    assert ri.parse(given)["images"]["m1-a1-s1"] == {"digest": DIGEST, "bytes": {"amd64": 500_000_000,
                                                                               "arm64": 520_000_000},
                                                     "sources": SOURCES}
    assert ri.plan(given, ids(), "m1-a1-s1", "amd64") == ri.plan(raw(), ids(), "m1-a1-s1", "amd64")
    assert ri.plan(given, ids(), "m1-a1-s1", "amd64").references == (f"ghcr.io/someone/sautium-node@{DIGEST}",)
    # a value that is no digest is the release's to refuse (tag), never a reason for a box to build
    images["m1-a1-s1"]["sources"] = "--config=/tmp/x"
    assert "sources" not in ri.parse(raw(images=images))["images"]["m1-a1-s1"]
    assert ri.plan(raw(images=images), ids(), "m1-a1-s1", "amd64").kind == "pull"


# -- the image a machine takes -------------------------------------------------

def inspected(reference, runtime, variant="m0-a0-s0", digests=None) -> str:
    return json.dumps([{"RepoDigests": [reference] if digests is None else digests,
                        "Config": {"Labels": {ri.LABEL_RUNTIME: runtime, ri.LABEL_VARIANT: variant}}}])


class Docker:
    """Docker as release_images calls it: what was asked, and what each
    registry has."""

    def __init__(self, planned, *, here=(), served=(), wrong=None, context=None):
        self.planned, self.calls = planned, []
        self.here, self.served, self.wrong, self.context = set(here), set(served), wrong or {}, context

    def __call__(self, args, timeout):
        self.calls.append((list(args), timeout))
        if args[:2] == ["context", "inspect"]:
            return (0, self.context + "\n", "") if self.context else (1, "", "no context")
        words = [word for word in args if not word.startswith("--")]
        if "pull" in words:
            reference = words[-1]
            if reference in self.served:
                self.here.add(reference)
                return 0, "", ""
            return 1, "", "Error response from daemon: manifest unknown\n"
        if words[:2] == ["image", "inspect"]:
            reference = words[2]
            if reference not in self.here:
                return 1, "", "No such image"
            return 0, self.wrong.get(reference) or inspected(reference, self.planned.runtime), ""
        if words[:2] == ["image", "rm"]:
            self.here.discard(words[2])
            return 0, "", ""
        raise AssertionError(args)

    def asked(self, word):
        return [args for args, _ in self.calls if word in args]


@pytest.fixture
def planned():
    return ri.plan(raw(registries=["ghcr.io/someone/sautium-node", "registry.example/mirror/sautium-node"]),
                   ids(), "m0-a0-s0", "arm64")


def test_an_image_already_here_is_taken_without_a_pull(planned):
    docker = Docker(planned, here=[planned.references[1]])
    assert ri.held(planned, docker) == planned.references[1]
    assert docker.asked("pull") == []


def test_a_pull_names_a_digest_never_a_tag_and_uses_nobodys_sign_in(planned):
    docker, said = Docker(planned, served=[planned.references[0]], context="unix:///run/user/1000/docker.sock"), []
    reference, why = ri.pull(planned, docker, "/checkout/host/docker", said.append)
    assert (reference, why) == (planned.references[0], "")
    (pull, timeout), = [(args, t) for args, t in docker.calls if "pull" in args]
    # the empty configuration folder, the person's own daemon, the digest
    assert pull[:4] == ["--config", "/checkout/host/docker", "--host", "unix:///run/user/1000/docker.sock"]
    assert pull[-1] == f"ghcr.io/someone/sautium-node@{DIGEST}" and ":latest" not in " ".join(pull)
    assert timeout == ri.pull_timeout(planned)
    assert any("downloading the image from ghcr.io/someone/sautium-node" in line for line in said)


def test_the_next_registry_is_asked_when_one_does_not_serve_the_image(planned):
    docker, said = Docker(planned, served=[planned.references[1]]), []
    reference, _ = ri.pull(planned, docker, "/x", said.append)
    assert reference == planned.references[1]
    assert [args[-1] for args in docker.asked("pull")] == list(planned.references)
    assert any("manifest unknown" in line for line in said)
    # no daemon to name for a call under another configuration: the person's own is used whole, so the
    # image lands where every later step looks for it
    assert docker.asked("pull")[0][0] == "pull"


def test_the_registries_share_one_span_of_time_and_a_late_one_still_gets_the_shortest(planned, monkeypatch):
    """The host agent's unit is bounded: a pull's time is for every registry
    together, not for each."""
    clock = [0.0]
    monkeypatch.setattr(ri.time, "monotonic", lambda: clock[0])

    class Slow(Docker):
        def __call__(self, args, timeout):
            if "pull" in args:
                clock[0] += timeout                      # every pull runs out its time
            return super().__call__(args, timeout)
    docker = Slow(planned)
    ri.pull(planned, docker, "/x", lambda line: None)
    assert [timeout for args, timeout in docker.calls if "pull" in args] == [ri.pull_timeout(planned), ri.PULL_FLOOR_S]
    docker, clock[0] = Docker(planned), 0.0              # a first registry that refuses at once leaves the time
    ri.pull(planned, docker, "/x", lambda line: None)
    assert [timeout for args, timeout in docker.calls if "pull" in args] == [ri.pull_timeout(planned)] * 2


def test_a_refusal_under_the_persons_own_sign_in_says_how_to_drop_it(planned):
    class Denied(Docker):
        def __call__(self, args, timeout):
            if "pull" in args:
                self.calls.append((list(args), timeout))
                return 1, "", "Error response from daemon: denied: requested access to the resource is denied\n"
            return super().__call__(args, timeout)
    _, why = ri.pull(planned, Denied(planned), "/x", lambda line: None)
    assert "docker logout ghcr.io" in why and "docker logout registry.example" in why
    # under the agent's empty configuration there is no sign-in to drop
    _, why = ri.pull(planned, Denied(planned, context="unix:///var/run/docker.sock"), "/x", lambda line: None)
    assert "docker logout" not in why and "denied" in why


def test_no_registry_serving_it_is_said_with_the_last_ones_own_line(planned):
    reference, why = ri.pull(planned, Docker(planned), "/x", lambda line: None)
    assert reference is None and why == (
        "ghcr.io/someone/sautium-node: Error response from daemon: manifest unknown; "
        "registry.example/mirror/sautium-node: Error response from daemon: manifest unknown")


def test_an_image_that_does_not_carry_the_named_digest_is_never_taken(planned):
    """What a registry answers a pull with is not believed: the digest among
    the image's RepoDigests is, and an image without it is removed again."""
    first = planned.references[0]
    docker = Docker(planned, served=[first], wrong={first: inspected(first, planned.runtime, digests=[
        f"ghcr.io/someone/sautium-node@{OTHER}"])})
    reference, why = ri.pull(planned, docker, "/x", lambda line: None)
    assert reference is None and "does not carry the digest the release names" in why
    assert docker.asked("rm") and first not in docker.here
    assert ri.held(planned, Docker(planned, here=[first], wrong={first: inspected(first, planned.runtime, digests=[])})) is None


@pytest.mark.parametrize("runtime, variant", [("0" * 64, "m0-a0-s0"), (None, "m1-a1-s1")])
def test_an_image_labelled_for_another_runtime_or_variant_is_never_taken(planned, runtime, variant):
    first = planned.references[0]
    docker = Docker(planned, served=[first], wrong={first: inspected(first, runtime or planned.runtime, variant)})
    reference, why = ri.pull(planned, docker, "/x", lambda line: None)
    assert reference is None and "another runtime or variant" in why


def test_a_description_that_does_not_parse_is_not_the_image(planned):
    for text in ("", "[]", "{}", "[{}]", '[{"RepoDigests": null, "Config": null}]'):
        assert ri.carried(text, planned.references[0], planned) is not None
    assert ri.carried(inspected(planned.references[0], planned.runtime), planned.references[0], planned) is None
