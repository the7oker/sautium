#!/usr/bin/env python3
"""The whole test suite cut over GitHub's runners (.github/workflows/suite.yml).

    suite.py images                          fetch what a shard runs on
    suite.py plan --of N                     which shard runs what, by the seconds in seconds.json
    suite.py run --shard K --of N --out DIR  one shard: its report, junit files and outputs in DIR
    suite.py join DIR                        every shard's report into one verdict: DIR/verdict.md, and what the reds
                                             say of themselves: DIR/reds.md

The tests run in the node's published image (desktop/release_images.json) and what it lacks for them (DOCKERFILE), from
an export of HEAD mounted read-only, beside a PostgreSQL of their own on an internal Docker network: no test reaches
the internet or another's database. Small files share a container, a long file is cut by its test ids, and several
containers run at once.

A run is green when every planned piece ran and was green. Red besides a failed test: a container killed, a thread that
died of an exception, a skip for want of what this run provides (NOT_HERE), and a file red beside others that is
green alone — what one test file left in the process for the next.

Standard library alone: it runs on a runner's own Python, before anything is installed. scripts/ci/remote.py starts a
run and reads its verdict from a checkout.
"""
import argparse
import dataclasses
import hashlib
import heapq
import json
import math
import os
import re
import secrets
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from desktop import release_images  # noqa: E402  (standard library alone, as this file)

TABLE = Path(__file__).with_name("seconds.json")
VARIANT = "m1-a1-s1"            # the published image that has the models, the assistant and the streaming tools
# What the tests use and the published image is without: ssh-keygen, which signs a release, and Claude Code, which no
# published image may carry by its terms — laid in as an image built on a node has it, from npm by the lockfile the
# image holds. The image made so never leaves the runner
IMAGE = "sautium-suite"
DOCKERFILE = """FROM {}
RUN apt-get -o Acquire::Retries=3 update && apt-get -o Acquire::Retries=3 install -y --no-install-recommends \\
    openssh-client
RUN npm ci --prefix /opt/agents/claude-code --no-audit --no-fund
ENV SAUTIUM_CLAUDE_CODE=baked
"""
PG_USER = "musicai"
PG_FLAGS = ("-c", "shared_buffers=32MB", "-c", "max_wal_size=96MB")     # its data and its WAL live on a tmpfs
CAP_MB, PG_CAP_MB, KEEP_MB = 2048, 768, 1536     # KEEP: two lanes fit a private repository's 8 GB
SCENARIOS = "tests/test_hqp_link_scenarios.py"
SEEDS = [{"SAUTIUM_SCENARIO_SEEDS": "24"}] + [{"SAUTIUM_SCENARIO_SEED": s} for s in ("30", "33", "47")
                                              for _ in range(5)]
SPLIT_S, SMALL_S, BLOCK_S, BLOCK_FILES = 90, 15, 60, 40
START_S = 5                     # a container's own cost: its start, pytest's imports, the module's database
SAID_CHARS = 4000               # of one annotation: GitHub's runner cuts a longer one
GUESS_S = 30                    # a file the table does not name
UNIT_TIMEOUT_S = 1800
COUNT = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|warnings?|deselected)\b")
NOT_HERE = re.compile(r"^SKIPPED \[\d+\] .*(no PostgreSQL|node not installed|both agent CLIs|no ssh-keygen)", re.M)
# pytest is never PID 1: that process ignores signals it has no handler for and inherits orphans, and the tests read
# "pid 1" as somebody else's live process. What the container used is read from its cgroup, v2 or v1
UNDER_SH = ('python -m pytest "$@"; s=$?; cd /sys/fs/cgroup; grep usage_usec cpu.stat > "$0" 2>/dev/null; '
            'cat memory.peak memory/memory.max_usage_in_bytes >> "$0" 2>/dev/null; exit $s')


def docker(*args, check=True, env=None, text=None):
    r = subprocess.run(["docker", *args], capture_output=True, text=True, env=env, input=text)
    if check and r.returncode:
        raise RuntimeError(f"docker {args[0]}: {r.stderr.strip()[-500:]}")
    return r


def images():
    """The published image this tree names, and the PostgreSQL its compose file pins."""
    release = release_images.parse((REPO / release_images.PATH).read_bytes())
    node = f"{release['registries'][0]}@{release['images'][VARIANT]['digest']}"
    compose = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
    return node, re.search(r"image: (pgvector/pgvector@sha256:[0-9a-f]{64})", compose).group(1)


# ------------------------------------------------------------------ the plan

@dataclasses.dataclass
class Unit:
    label: str
    files: list
    est: float
    env: dict = dataclasses.field(default_factory=dict)
    part: tuple = None          # (k, m): the k-th of m pieces of its one file


def blocks_of(small):
    """Small files in blocks: the longest first, into the fullest block that still holds it."""
    blocks = []
    for path, est in sorted(small, key=lambda x: (-x[1], x[0])):
        fits = [b for b in blocks if b[1] + est <= BLOCK_S and len(b[0]) < BLOCK_FILES]
        if fits:
            block = max(fits, key=lambda b: b[1])
            block[0].append(path)
            block[1] += est
        else:
            blocks.append([[path], est])
    return blocks


def units_of(tree, table):
    files = sorted(str(p.relative_to(tree)) for p in (tree / "tests").rglob("test_*.py"))
    files += sorted(str(p.relative_to(tree)) for p in (tree / "backend").glob("test_*.py"))
    out, small = [], []
    for path in files:
        est = table["files"].get(path, GUESS_S)
        longest = max((s for t, s in table["tests"].items() if t.startswith(path + "::")), default=0)
        pieces = 1 if longest > est / 2 else math.ceil(est / SPLIT_S)
        if pieces > 1:
            out += [Unit(f"{path} ({k} of {pieces})", [path], est / pieces, part=(k, pieces))
                    for k in range(1, pieces + 1)]
        elif est < SMALL_S:
            small.append((path, est))
        else:
            out.append(Unit(path, [path], est))
    for n, (members, est) in enumerate(blocks_of(small), 1):
        out.append(Unit(f"block {n} ({len(members)} files)", members, est))
    for n, env in enumerate(SEEDS, 1):
        name = " ".join(f"{k}={v}" for k, v in env.items())
        out.append(Unit(f"{SCENARIOS} {name} (run {n})", [SCENARIOS],
                        table["files"].get(f"{SCENARIOS} {name}", GUESS_S), env))
    return out


def plan(tree, of):
    """The units of each shard, the longest first: every shard and the join work it out alike from the same tree."""
    shards = [(0.0, n, []) for n in range(of)]
    for unit in sorted(units_of(tree, json.loads(TABLE.read_text())), key=lambda u: (-u.est, u.label)):
        load, n, units = heapq.heappop(shards)
        units.append(unit)
        heapq.heappush(shards, (load + unit.est + START_S, n, units))
    return [units for _, _, units in sorted(shards, key=lambda s: s[1])]


def cut(ids, known, seconds, pieces):
    """A file's `ids` in contiguous pieces of about equal seconds: the table names the long tests, and the others share
    what is left of the file's `seconds`."""
    named = [known[i] for i in ids if i in known]
    rest = max(0.01, (seconds - sum(named)) / max(1, len(ids) - len(named)))
    weights = [known.get(i, rest) for i in ids]
    total, out, done = sum(weights), [[] for _ in range(pieces)], 0.0
    for i, weight in zip(ids, weights):
        out[min(pieces - 1, int((done + weight / 2) / total * pieces))].append(i)
        done += weight
    return out


# ------------------------------------------------------------------ a lane: one PostgreSQL, one pytest at a time

class Lane:
    def __init__(self, name, tree, out):
        self.net, self.pg, self.box = f"{name}-net", f"{name}-pg", f"{name}-tests"
        self.tree, self.out, self.n = tree, out, 0
        self.pg_image = images()[1]
        self.password = secrets.token_hex(16)
        # The password travels in the environment, never on a command line
        self.env = {**os.environ, "POSTGRES_PASSWORD": self.password, "SAUTIUM_TEST_PGPASSWORD": self.password}
        self.up = False

    def start(self):
        self.remove()
        docker("network", "create", "--internal", self.net)
        box = docker("create", "--pull", "never", "--name", self.pg, "--network", self.net, "--memory",
                     f"{PG_CAP_MB}m", "--memory-swap", f"{PG_CAP_MB}m", "--tmpfs", "/var/lib/postgresql",
                     "-e", f"POSTGRES_USER={PG_USER}", "-e", "POSTGRES_PASSWORD", "--health-cmd",
                     f"pg_isready -U {PG_USER} -h 127.0.0.1", "--health-interval", "1s", "--health-retries", "120",
                     self.pg_image, "postgres", *PG_FLAGS, env=self.env).stdout.strip()
        events = subprocess.Popen(["docker", "events", "--filter", f"container={box}", "--filter",
                                   "event=health_status", "--format", "{{.Action}}", "--since", "1m"],
                                  stdout=subprocess.PIPE, text=True)
        limit = threading.Timer(180, events.kill)
        limit.start()
        try:
            docker("start", box)
            self.up = any(line.strip().endswith(": healthy") for line in events.stdout if "health_status" in line)
        finally:
            limit.cancel()
            events.kill()
        if not self.up:
            raise RuntimeError(f"PostgreSQL did not become ready: {docker('logs', box, check=False).stderr[-500:]}")

    def remove(self):
        docker("rm", "-f", "-v", self.box, self.pg, check=False)
        docker("network", "rm", self.net, check=False)
        self.up = False

    def pytest(self, stem, args, env):
        flags = {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "/src/backend", "HQPLAYER_HOST": "127.0.0.1",
                 "HQPLAYER_PORT": "1", "SAUTIUM_TEST_PGHOST": self.pg, "SAUTIUM_TEST_PGPORT": "5432",
                 "SAUTIUM_TEST_PGUSER": PG_USER, **env}
        docker("create", "--pull", "never", "--name", self.box, "--no-healthcheck", "--network", self.net, "--memory",
               f"{CAP_MB}m", "--memory-swap", f"{CAP_MB}m", "-v", f"{self.tree}:/src:ro", "-v", f"{self.out}:/out",
               "-w", "/src", *(x for k, v in flags.items() for x in ("-e", f"{k}={v}")),
               "-e", "SAUTIUM_TEST_PGPASSWORD", "--entrypoint", "sh", IMAGE, "-c", UNDER_SH, f"/out/{stem}.used",
               *args, "-q", "-p", "no:cacheprovider", env=self.env)
        try:
            r = subprocess.run(["docker", "start", "-a", self.box], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, errors="replace", timeout=UNIT_TIMEOUT_S)
            oom = docker("inspect", "-f", "{{.State.OOMKilled}}", self.box).stdout.strip() == "true"
            return r.stdout, r.returncode, oom
        except subprocess.TimeoutExpired as e:
            said = e.stdout or b""      # bytes, text=True or not (CPython's gh-87597), in every version so far
            return said if isinstance(said, str) else said.decode(errors="replace"), None, False
        finally:
            docker("rm", "-f", "-v", self.box, check=False)

    def attempt(self, label, ids, env, files):
        """One container's pytest over `ids`, as a row."""
        self.n += 1
        stem = f"{self.box}-{self.n:03d}"
        # One argument a line: a parametrised id with a space in it passes whole
        (self.out / f"{stem}.args").write_text("\n".join(ids) + "\n")
        started = time.monotonic()
        output, code, oom = self.pytest(stem, [f"@/out/{stem}.args", "-rfEs", f"--junitxml=/out/{stem}.xml", "-W",
                                               "error::pytest.PytestUnhandledThreadExceptionWarning"], env)
        (self.out / f"{stem}.log").write_text(output)
        counts = summary(output)
        row = {"label": label, "verdict": verdict(code, oom, counts, output), "counts": counts, "log": f"{stem}.log",
               "seconds": round(time.monotonic() - started, 1), **used(self.out / f"{stem}.used"),
               "cases": cases(self.out / f"{stem}.xml", files)}
        if row["verdict"] != "green":
            row["tail"] = told(output)
            if docker("inspect", "-f", "{{.State.OOMKilled}}", self.pg, check=False).stdout.strip() == "true":
                row["verdict"] += "; its PostgreSQL was killed over its memory"
        if not ended(row):
            self.remove()       # a killed file leaves its databases and roles for the next one to trip over
        return row

    def run(self, unit, known):
        ids, listed = unit.files, None
        if not self.up:
            self.start()
        if unit.part:
            output, code, _ = self.pytest(f"{self.box}-list", ["--collect-only", *unit.files], {})
            ids = [line for line in output.splitlines() if line.startswith(unit.files[0] + "::")]
            if code or not ids:
                return {"label": unit.label, "verdict": f"its tests could not be listed (exit {code})", "counts": {},
                        "seconds": 0.0, "cases": [], "tail": told(output)}
            listed = hashlib.sha256("\n".join(ids).encode()).hexdigest()
            k, pieces = unit.part
            ids = cut(ids, known, unit.est * pieces, pieces)[k - 1]
        if not ids:
            return {"label": unit.label, "verdict": "green", "counts": {}, "seconds": 0.0, "cases": [],
                    "listed": listed}
        row = self.attempt(unit.label, ids, unit.env, unit.files)
        if listed:
            row["listed"] = listed
        if len(unit.files) > 1 and row["verdict"] != "green":
            red = {c[0] for c in row["cases"] if c[2] in ("failed", "error")} if ended(row) else unit.files
            row["alone"] = []
            for path in [f for f in unit.files if f in red]:
                if not self.up:
                    self.start()
                row["alone"].append(self.attempt(path, [path], unit.env, [path]))
        return row


# ------------------------------------------------------------------ what a run came to

def summary(output):
    """The counts of pytest's last line; {} when it printed none."""
    for line in reversed(output.splitlines()):
        found = COUNT.findall(line)
        if found and re.search(r" in [\d.]+s\b", line):
            return {word.rstrip("s") if word.startswith(("error", "warning")) else word: int(n) for n, word in found}
    return {}


def verdict(code, oom, counts, output):
    if code is None:
        return f"timed out after {UNIT_TIMEOUT_S} s"
    if oom:
        return f"killed: over {CAP_MB} MB"
    if code == 137:
        return "killed"
    if NOT_HERE.search(output):
        return "skipped for want of what this run provides"
    if code not in (0, 5) or counts.get("failed") or counts.get("error"):
        return f"failed (exit {code})"
    return "green" if counts else "no summary line"


def ended(row):
    return row["verdict"] in ("green", "failed (exit 1)")


def told(output):
    """What a red run says of itself: pytest's failures to the end, or the output's end."""
    lines = output.splitlines()
    start = next((n for n, line in enumerate(lines) if re.fullmatch(r"=+ (ERRORS|FAILURES) =+", line)), -40)
    return lines[start:][-400:]


def used(path):
    """The container's CPU seconds and peak memory, as its cgroup counted them."""
    found = re.findall(r"^(usage_usec )?(\d+)$", path.read_text(), re.M) if path.exists() else []
    path.unlink(missing_ok=True)
    return {"cpu_s" if cpu else "peak_mb": round(int(n) / (1e6 if cpu else 2 ** 20), 1) for cpu, n in found}


def cases(path, files):
    """(file, test id, outcome, seconds, why skipped) of a junit file. A module that skipped or broke at its import
    is one case with no class and the module for its name."""
    modules = {f[:-3].replace("/", "."): f for f in files}
    out = []
    try:
        found = ET.parse(path).iter("testcase")
    except (OSError, ET.ParseError):        # a killed container's: none, or half of one
        return out
    for case in found:
        cls, name = case.get("classname", ""), case.get("name", "")
        module = name if not cls else next((m for m in modules if cls == m or cls.startswith(m + ".")), None)
        if module not in modules:
            continue
        inner = cls[len(module) + 1:].replace(".", "::")
        node = modules[module] + (f"::{inner + '::' if inner else ''}{name}" if cls else "")
        tags = {child.tag: child for child in case}
        outcome = next((o for tag, o in (("failure", "failed"), ("error", "error"), ("skipped", "skipped"))
                        if tag in tags), "passed")
        why = (tags["skipped"].get("message") or "") if outcome == "skipped" else ""
        if why == "collection skipped":     # the module's own skip: its reason is in the text
            why = (tags["skipped"].text or why).strip("()'\" \n").rsplit("Skipped: ", 1)[-1]
        out.append((modules[module], node, outcome, float(case.get("time", 0)), why))
    return out


def reds(row):
    """(what, why, the output that says it) of a unit's row."""
    if row["verdict"] == "green":
        return []
    if "alone" not in row:
        return [(row["label"], row["verdict"], row.get("tail", []))]
    out = [(a["label"], a["verdict"], a.get("tail", [])) for a in row["alone"] if a["verdict"] != "green"]
    if ended(row):
        out += [(a["label"], f"red in {row['label']} and green alone: another file of it left something behind",
                 row.get("tail", [])) for a in row["alone"] if a["verdict"] == "green"]
        if not row["alone"]:
            out.append((row["label"], row["verdict"], row.get("tail", [])))
    return out


def on_github():
    return os.environ.get("GITHUB_ACTIONS") == "true"


def annotate(level, title, text):
    """A word on the run's page that the API gives with no sign-in too, as it gives none of the logs."""
    text = text[:SAID_CHARS].replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{level} title={title}::{text}", flush=True)


def tell(row):
    print(f"{row['label']}: {row['verdict']} · {row['counts']} · {row['seconds']} s"
          + "".join(f" · {k} {row[k]}" for k in ("cpu_s", "peak_mb") if k in row), flush=True)
    for what, why, tail in reds(row):
        if not on_github():
            print("\n".join([f"--- {what}: {why}", *tail]), flush=True)
            continue
        # What a test printed is shown, never obeyed: a line of it could be a workflow command
        token = secrets.token_hex(16)
        annotate("error", "red", f"{what}: {why}")
        print(f"::group::{what}\n::stop-commands::{token}", flush=True)
        print("\n".join(tail), f"\n::{token}::\n::endgroup::", flush=True)


# ------------------------------------------------------------------ the commands

def cmd_images(a):
    release = release_images.parse((REPO / release_images.PATH).read_bytes())
    key = release_images.runtime_key(release["context"], release["inputs"], lambda path: subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", f"HEAD:{path}"], capture_output=True, text=True).stdout.strip())
    if key != release["runtime"]:
        print("red: this tree's image is not published: what the image is built from has moved since the one it names")
        return 1

    def pull(image):
        started = time.monotonic()
        for _ in range(3):          # a registry's bad moment is not the tree's fault
            r = docker("pull", "-q", image, check=False)
            if not r.returncode:
                return time.monotonic() - started
            print(f"{image}: {r.stderr.strip()[-300:]}", flush=True)
    with ThreadPoolExecutor() as pool:
        took = list(pool.map(pull, images()))
    if None in took:
        return 1
    started = time.monotonic()
    docker("build", "-t", IMAGE, "-", text=DOCKERFILE.format(images()[0]))
    said = "the node's {:.0f} s, PostgreSQL's beside it {:.0f} s, what the tests add {:.0f} s"
    said = said.format(*took, time.monotonic() - started)
    annotate("notice", "images", said) if on_github() else print(said)
    return 0


def cmd_plan(a):
    for n, units in enumerate(plan(REPO, a.of), 1):
        print(f"shard {n}: {sum(u.est for u in units):.0f} s in {len(units)} containers")
        for u in units:
            print(f"  {u.est:6.1f}  {u.label}")
    return 0


def cmd_run(a):
    out = Path(a.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    cpus = len(os.sched_getaffinity(0))
    memory = int(re.search(r"MemTotal:\s+(\d+) kB", Path("/proc/meminfo").read_text()).group(1)) // 1024
    lanes = a.lanes or max(1, min(cpus, (memory - KEEP_MB) // (CAP_MB + PG_CAP_MB)))
    report = {"shard": a.shard, "of": a.of, "cpus": cpus, "memory_mb": memory, "lanes": lanes, "rows": []}
    started, lock, failure = time.monotonic(), threading.Lock(), []
    with tempfile.TemporaryDirectory(prefix="suite-") as scratch:
        # An export of HEAD, not the checkout: the tests meet the tree a release ships, no .git beside it
        tree = Path(scratch) / "tree"
        tree.mkdir(mode=0o755)
        archive = subprocess.Popen(["git", "-C", str(REPO), "archive", "HEAD"], stdout=subprocess.PIPE)
        subprocess.run(["tar", "-x", "-C", str(tree)], stdin=archive.stdout, check=True)
        if archive.wait():
            raise SystemExit("git archive failed")
        queue = plan(tree, a.of)[a.shard - 1]
        known = json.loads(TABLE.read_text())["tests"]
        print(f"shard {a.shard} of {a.of}: {len(queue)} containers, {lanes} at once on {cpus} CPUs and {memory} MB",
              flush=True)

        def work(k):
            lane = Lane(f"{a.name}-{a.shard}-{k}", tree, out)
            try:
                while True:
                    with lock:
                        if not queue or failure:
                            return
                        unit = queue.pop(0)
                    row = lane.run(unit, known)
                    with lock:
                        report["rows"].append(row)
                        report["seconds"] = round(time.monotonic() - started, 1)
                        (out / "report.json").write_text(json.dumps(report))
                        tell(row)
            except Exception as e:      # the run's own machinery: what is left is told as not run
                with lock:
                    failure.append(f"{type(e).__name__}: {e}")
            finally:
                lane.remove()
        workers = [threading.Thread(target=work, args=(k,)) for k in range(1, lanes + 1)]
        for w in workers:
            w.start()
        for w in workers:
            w.join()
    red = [r for row in report["rows"] for r in reds(row)]
    print(f"shard {a.shard}: {'red' if red or failure else 'green'} in {time.monotonic() - started:.0f} s")
    for line in failure:
        print(f"the run itself failed: {line}")
    return 1 if red or failure else 0


def job_times():
    """Each job's seconds as GitHub's clock has them: queued, then step by step. Asked with no token: the runs of a
    public repository are public."""
    url = (f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/"
           f"{os.environ['GITHUB_RUN_ID']}/attempts/{os.environ['GITHUB_RUN_ATTEMPT']}/jobs?per_page=100")
    with urllib.request.urlopen(url, timeout=30) as r:
        jobs = json.load(r)["jobs"]

    def between(a, b):
        return (datetime.fromisoformat(b.replace("Z", "+00:00"))
                - datetime.fromisoformat(a.replace("Z", "+00:00"))).total_seconds() if a and b else None
    return {j["name"]: {"queue": between(j["created_at"], j["started_at"]),
                        **{s["name"]: between(s["started_at"], s["completed_at"]) for s in j["steps"]}}
            for j in jobs}


def cmd_join(a):
    reports = {r["shard"]: r for r in (json.loads(p.read_text()) for p in Path(a.dir).rglob("report.json"))}
    if not reports:
        print("red: no shard left a report")
        return 1
    of = next(iter(reports.values()))["of"]
    planned = plan(REPO, of)
    rows = [row for r in reports.values() for row in r["rows"]]
    told_of = [red for row in rows for red in reds(row)]
    red = [(what, why) for what, why, _ in told_of]
    ran = Counter(row["label"] for row in rows)
    red += [(u.label, "did not run") for units in planned for u in units if not ran[u.label]]
    lists = {}
    for row in rows:
        if row.get("listed"):
            lists.setdefault(row["label"].rsplit(" (", 1)[0], set()).add(row["listed"])
    red += [(path, "its pieces were cut from different lists of its tests") for path, seen in lists.items()
            if len(seen) > 1]
    counts, skips, files, tests = Counter(), Counter(), Counter(), {}
    for row in rows:
        for part in ([row] if "alone" not in row or ended(row) else row["alone"]):
            counts.update(part["counts"])
            skips.update(why for *_, outcome, _, why in part["cases"] if outcome == "skipped")
            for path, node, _, seconds, _ in part["cases"]:
                if " SAUTIUM_" not in row["label"]:
                    files[path] += seconds
                    tests[node] = seconds
    long = {path for path, s in files.items() if s > SPLIT_S}
    seconds = {"files": {p: round(s, 1) for p, s in sorted(files.items())},
               "tests": {t: round(s, 1) for t, s in sorted(tests.items()) if s > 5 and t.split("::")[0] in long}}
    for row in rows:
        if " SAUTIUM_" in row["label"]:
            seconds["files"][row["label"].rsplit(" (", 1)[0]] = row["seconds"]
    (Path(a.dir) / "seconds.json").write_text(json.dumps(seconds, indent=0) + "\n")

    said = [f"# {'red' if red else 'green'}: " + ", ".join(f"{n} {word}" for word, n in counts.most_common()), ""]
    said += [f"- **{what}**: {why}" for what, why in red]
    said += [f"- {row['label']}: {row['verdict']}, and each of its files green in a container of its own"
             for row in rows if row["verdict"] != "green" and not reds(row)] + [""]
    try:
        times = job_times()
    except (KeyError, urllib.error.URLError, TimeoutError) as e:
        times = {}
        said += [f"GitHub's own clock was not read ({e}): the run's page has it.", ""]
    named = [s for s in dict.fromkeys(s for t in times.values() for s in t) if any(t.get(s) for t in times.values())]
    table = [["shard", "containers", "at once", "tests, s", "the longest", "CPU, s", *named]]
    table.append(["---"] * len(table[0]))
    for n in range(1, of + 1):
        r = reports.get(n, {"rows": [], "lanes": 0})
        top = max(r["rows"], key=lambda row: row["seconds"], default={"label": "", "seconds": 0})
        clock = times.get(f"shard {n}", {})
        table.append([n, len(r["rows"]), r["lanes"], f"{r.get('seconds', 0):.0f}",
                      f"{top['seconds']:.0f} {top['label']}", f"{sum(row.get('cpu_s', 0) for row in r['rows']):.0f}",
                      *(f"{clock[s]:.0f}" if clock.get(s) is not None else "" for s in named)])
    said += ["| " + " | ".join(map(str, line)) + " |" for line in table]
    spent = [row["seconds"] + sum(x["seconds"] for x in row.get("alone", [])) for row in rows]
    said += ["", f"{sum(spent) / 60:.0f} container-minutes, the median container {statistics.median(spent or [0]):.0f}"
                 f" s. {sum(skips.values())} skipped:", ""]
    said += [f"- {n} × {why}" for why, n in skips.most_common()]
    text = "\n".join(said) + "\n"
    print(text)
    (Path(a.dir) / "verdict.md").write_text(text, encoding="utf-8")
    (Path(a.dir) / "reds.md").write_text("".join(
        f"\n## {what}: {why}\n\n" + "".join(f"    {line}\n" for line in tail) for what, why, tail in told_of),
        encoding="utf-8")
    if on_github():
        annotate("error" if red else "notice", "verdict", text)
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text)
    return 1 if red else 0


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("images").set_defaults(do=cmd_images)
    for name, do in (("plan", cmd_plan), ("run", cmd_run), ("join", cmd_join)):
        c = sub.add_parser(name)
        c.set_defaults(do=do)
        if name != "join":
            c.add_argument("--of", type=int, required=True, help="how many shards there are")
        if name == "run":
            c.add_argument("--shard", type=int, required=True)
            c.add_argument("--out", required=True)
            c.add_argument("--lanes", type=int, help="containers at once (by default what the machine holds)")
            c.add_argument("--name", default="suite", help="its containers' and networks' first name")
        if name == "join":
            c.add_argument("dir")
    a = p.parse_args()
    return a.do(a)


if __name__ == "__main__":
    sys.exit(main())
