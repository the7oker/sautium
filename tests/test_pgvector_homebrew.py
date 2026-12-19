"""pgvector from Homebrew reaches the launcher's PostgreSQL (desktop/db_init
_ensure_pgvector_homebrew, B-509).

Homebrew's postgresql@18 reads extensions from <prefix>/share/postgresql@18
and <prefix>/lib/postgresql@18 (its pg_config), never from its keg; its
post-install links its keg's files there, keeping a real folder that is
there. pgvector keeps one build per major (share/postgresql@NN and
lib/postgresql@NN in its keg; 1.0.0 has 18 and 19) and brew's link puts each
where that major reads, making real postgresql@NN folders. The trees below
are laid out as those formulas lay them out (read 2026-12-19); `brew` is a
stand-in script that installs, links and unlinks as brew's Keg#link does,
`pg_config` and `pg_ctl` stand-in scripts that answer as postgresql@18's do."""

import logging
import os
import subprocess
import sys
from pathlib import Path

import psycopg2
import pytest

from desktop import db_init

BREW = f"""#!{sys.executable}
import os, sys
from pathlib import Path

hb = Path(__file__).resolve().parent.parent
with open(hb / "brew.log", "a") as log:
    log.write(" ".join(sys.argv[1:]) + "\\n")
args = sys.argv[1:]
opt = hb / "opt" / "pgvector"
keg = hb / "Cellar" / "pgvector" / "1.0.0"


def walk(top):
    for dirpath, dirnames, filenames in os.walk(keg / top):
        yield Path(dirpath), dirnames, filenames


def unlink():
    for top in ("lib", "share"):
        for d, _, filenames in walk(top):
            for name in filenames:
                dst = hb / d.relative_to(keg) / name
                if dst.is_symlink() and dst.resolve() == (d / name).resolve():
                    dst.unlink()


def link():
    # Keg#link: a postgresql@NN folder is made (mkpath), never linked; a
    # broken link in the way is replaced, anything else is a conflict that
    # undoes the link
    for top in ("lib", "share"):
        for d, dirnames, filenames in walk(top):
            for name in dirnames:
                (hb / d.relative_to(keg) / name).mkdir(parents=True, exist_ok=True)
            for name in filenames:
                src, dst = d / name, hb / d.relative_to(keg) / name
                if dst.is_symlink() and dst.resolve() == src.resolve():
                    continue
                if dst.exists():
                    unlink()
                    sys.exit(f"Error: Could not symlink {{dst.relative_to(hb)}}\\n"
                             f"Target {{dst}}\\nalready exists.")
                if dst.is_symlink():
                    dst.unlink()
                dst.symlink_to(os.path.relpath(src, dst.parent))


if args == ["--prefix", "pgvector"]:
    if (hb / "prefix-fails").exists():
        sys.exit("Error: No available formula with the name \\"pgvector\\".")
    print(opt)
elif args == ["list", "pgvector"]:
    sys.exit(0 if opt.exists() else 1)
elif args == ["install", "pgvector"]:
    if (hb / "install-fails").exists():
        sys.exit("Error: pgvector: Failed to download resource")
    opt.symlink_to(keg)
    link()
elif args == ["unlink", "pgvector"]:
    unlink()
elif args == ["link", "pgvector"]:
    link()
else:
    sys.exit(f"unexpected: {{args}}")
"""


def _script(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


class Homebrew:
    """A Homebrew prefix for postgresql@18 and pgvector."""

    def __init__(self, root: Path, monkeypatch):
        self.hb = root / "homebrew"
        for top in ("bin", "opt", "lib", "share", "Cellar"):
            (self.hb / top).mkdir(parents=True)
        _script(self.hb / "bin" / "brew", BREW)
        self.pg_keg = self.hb / "Cellar" / "postgresql@18" / "18.7"
        self.pv_keg = self.hb / "Cellar" / "pgvector" / "1.0.0"
        self.read_ext = self.hb / "share" / "postgresql@18" / "extension"
        self.read_lib = self.hb / "lib" / "postgresql@18"
        self.shown = []
        monkeypatch.setattr(db_init, "_find_brew", lambda: str(self.hb / "bin" / "brew"))
        monkeypatch.setattr(db_init, "_get_homebrew_pg_bin",
                            lambda: self.hb / "opt" / "postgresql@18" / "bin")

    def install_postgresql(self) -> None:
        """`brew install postgresql@18`: its keg, then its post-install."""
        keg = self.pg_keg
        _script(keg / "bin" / "pg_config",
                f"#!/bin/sh\nprintf '%s\\n%s\\n' '{self.hb}/share/postgresql@18' "
                f"'{self.hb}/lib/postgresql@18'\n")
        _script(keg / "bin" / "pg_ctl", "#!/bin/sh\necho 'pg_ctl (PostgreSQL) 18.7 (Homebrew)'\n")
        (keg / "share" / "postgresql" / "extension").mkdir(parents=True)
        (keg / "share" / "postgresql" / "extension" / "plpgsql.control").write_text("plpgsql")
        (keg / "lib" / "postgresql").mkdir(parents=True)
        (keg / "lib" / "postgresql" / "plpgsql.dylib").write_text("plpgsql 18")
        (keg / "lib" / "postgresql" / "libpq.5.dylib").write_text("libpq")
        (keg / "lib" / "postgresql" / "libpq.dylib").symlink_to("libpq.5.dylib")
        (self.hb / "opt" / "postgresql@18").symlink_to(keg)
        self.postinstall()

    def postinstall(self) -> None:
        """postgresql@18's post-install (symlink_tree, brew's link_dir step):
        a real folder for each of the keg's, a real one there kept; each
        entry linked over what is there."""
        for top in ("lib", "share"):
            source_dir = self.pg_keg / top / "postgresql"
            target_dir = self.hb / top / "postgresql@18"
            for dirpath, _, filenames in os.walk(source_dir):
                d = Path(dirpath)
                for source in [d, *(d / f for f in filenames)]:
                    target = target_dir / source.relative_to(source_dir)
                    if target.is_dir() and not target.is_symlink():
                        continue
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    if source.is_dir() and not source.is_symlink():
                        target.mkdir(parents=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.symlink_to(source)

    def build_pgvector(self, majors=(18, 19), scripts=("vector--0.8.0.sql",
                                                        "vector--0.8.0--1.0.0.sql")) -> None:
        """pgvector's keg, one build per major, not yet installed."""
        for major in majors:
            ext = self.pv_keg / "share" / f"postgresql@{major}" / "extension"
            ext.mkdir(parents=True)
            for name in ("vector.control", *scripts):
                (ext / name).write_text(f"{name} for {major}")
            lib = self.pv_keg / "lib" / f"postgresql@{major}"
            lib.mkdir(parents=True)
            (lib / "vector.dylib").write_text(f"vector for {major}")

    def install_pgvector(self, **build) -> None:
        self.build_pgvector(**build)
        self.brew("install", "pgvector")

    def brew(self, *args: str) -> None:
        subprocess.run([str(self.hb / "bin" / "brew"), *args], check=True)
        (self.hb / "brew.log").unlink()

    def calls(self) -> list:
        log = self.hb / "brew.log"
        return log.read_text().splitlines() if log.exists() else []

    def ensure(self) -> bool:
        return db_init._ensure_pgvector_homebrew(self.shown.append)

    def reaches(self, major: int) -> bool:
        """Whether every file PostgreSQL 18 reads of pgvector is its build for `major`."""
        build = self.pv_keg / "share" / f"postgresql@{major}" / "extension"
        files = [(self.read_ext / f.name, f) for f in build.iterdir()]
        files.append((self.read_lib / "vector.dylib",
                      self.pv_keg / "lib" / f"postgresql@{major}" / "vector.dylib"))
        return all(at.resolve() == want.resolve() for at, want in files)


@pytest.fixture
def brew(tmp_path, monkeypatch):
    return Homebrew(tmp_path, monkeypatch)


def test_postgresql_then_pgvector_reaches_its_build_for_18_and_nothing_is_linked(brew):
    brew.install_postgresql()
    brew.install_pgvector()
    assert brew.reaches(18)

    assert brew.ensure()
    assert brew.reaches(18)
    assert brew.calls() == ["list pgvector", "--prefix pgvector"]
    assert brew.shown == []
    assert os.listdir(brew.pg_keg / "share" / "postgresql" / "extension") == ["plpgsql.control"]
    assert "vector.dylib" not in os.listdir(brew.pg_keg / "lib" / "postgresql")


def test_pgvector_linked_before_postgresql_keeps_its_links(brew):
    """brew makes pgvector's postgresql@18 folders real ones, and
    postgresql@18's post-install keeps a real folder it finds."""
    brew.install_pgvector()
    brew.install_postgresql()
    assert not (brew.hb / "share" / "postgresql@18").is_symlink()

    assert brew.ensure()
    assert brew.reaches(18)
    assert brew.calls() == ["list pgvector", "--prefix pgvector"]
    assert (brew.read_ext / "plpgsql.control").read_text() == "plpgsql"


def test_an_unlinked_pgvector_is_linked(brew):
    brew.install_postgresql()
    brew.install_pgvector()
    brew.brew("unlink", "pgvector")
    assert not (brew.read_ext / "vector.control").exists()

    assert brew.ensure()
    assert brew.reaches(18)
    assert brew.calls() == ["list pgvector", "--prefix pgvector",
                            "unlink pgvector", "link pgvector"]
    assert brew.shown == ["Linking pgvector for PostgreSQL 18..."]


@pytest.mark.parametrize("majors, shown", [
    ((17,), "pgvector from Homebrew has no build for PostgreSQL 18 (it has 17) — "
            "run “brew upgrade pgvector” in Terminal, then reopen Sautium"),
    ((19,), "pgvector from Homebrew has no build for PostgreSQL 18 (it has 19)"),
])
def test_a_pgvector_with_no_build_for_18_fails_the_install(brew, majors, shown, caplog):
    brew.install_postgresql()
    brew.install_pgvector(majors=majors)

    with caplog.at_level(logging.ERROR, logger="desktop.db_init"):
        assert db_init._install_postgres_macos(brew.shown.append) is False
    assert brew.shown == [shown]
    assert "has no build for postgresql@18" in caplog.text
    assert not any(n.startswith("vector") for n in os.listdir(brew.read_ext))
    assert not (brew.read_lib / "vector.dylib").exists()
    assert "link pgvector" not in brew.calls()


def test_an_upgrades_new_update_script_is_linked(brew):
    brew.install_postgresql()
    brew.install_pgvector(scripts=("vector--0.8.0.sql",))
    new = brew.pv_keg / "share" / "postgresql@18" / "extension" / "vector--0.8.0--1.0.0.sql"
    new.write_text("vector--0.8.0--1.0.0.sql for 18")
    assert not (brew.read_ext / new.name).exists()

    assert brew.ensure()
    assert (brew.read_ext / new.name).resolve() == new.resolve()
    assert "link pgvector" in brew.calls()


def test_a_read_link_to_the_build_for_19_is_named_and_replaced(brew, caplog):
    brew.install_postgresql()
    brew.install_pgvector()
    (brew.read_lib / "vector.dylib").unlink()
    (brew.read_lib / "vector.dylib").symlink_to(
        brew.pv_keg / "lib" / "postgresql@19" / "vector.dylib")

    with caplog.at_level(logging.WARNING, logger="desktop.db_init"):
        assert brew.ensure()
    assert "vector.dylib is pgvector's build for PostgreSQL 19" in caplog.text
    assert brew.reaches(18)


def test_the_old_steps_keg_links_go_and_only_they(brew, caplog):
    """The links an earlier launcher made in the keg, to pgvector's newest
    build (with 1.0.0, 19's) — and a post-install run since, which put them
    where PostgreSQL 18 reads: the trap B-509 found."""
    brew.install_postgresql()
    brew.install_pgvector()
    pv_prefix = brew.hb / "opt" / "pgvector"
    keg_ext = brew.pg_keg / "share" / "postgresql" / "extension"
    keg_lib = brew.pg_keg / "lib" / "postgresql"
    for f in (pv_prefix / "share" / "postgresql@19" / "extension").iterdir():
        (keg_ext / f.name).symlink_to(f)
    (keg_lib / "vector.dylib").symlink_to(pv_prefix / "lib" / "postgresql@19" / "vector.dylib")
    brew.postinstall()
    assert brew.reaches(19)

    with caplog.at_level(logging.INFO, logger="desktop.db_init"):
        assert brew.ensure()
    assert brew.reaches(18)
    assert sorted(os.listdir(keg_ext)) == ["plpgsql.control"]
    assert sorted(os.listdir(keg_lib)) == ["libpq.5.dylib", "libpq.dylib", "plpgsql.dylib"]
    assert os.readlink(keg_lib / "libpq.dylib") == "libpq.5.dylib"
    removed = [r for r in caplog.records if "an earlier launcher made" in r.getMessage()]
    assert [r.levelno for r in removed] == [logging.WARNING, logging.WARNING]
    assert all(r.getMessage().endswith("build for PostgreSQL 19") for r in removed)


def test_an_install_stopped_at_its_link_is_linked_by_the_check(brew, tmp_path):
    """`brew install` fails when its link step meets a conflict, the keg
    poured: here a link of someone's at pgvector's name."""
    brew.install_postgresql()
    brew.build_pgvector()
    foreign = tmp_path / "elsewhere" / "vector.control"
    foreign.parent.mkdir()
    foreign.write_text("someone's")
    (brew.read_ext / "vector.control").symlink_to(foreign)

    assert brew.ensure()
    assert brew.reaches(18)
    assert brew.calls() == ["list pgvector", "install pgvector", "list pgvector",
                            "--prefix pgvector", "unlink pgvector", "link pgvector"]
    assert foreign.read_text() == "someone's"


def test_a_file_in_the_way_is_never_removed(brew, caplog):
    brew.install_postgresql()
    brew.install_pgvector()
    own = brew.read_lib / "vector.dylib"
    own.unlink()
    own.write_text("a build of one's own")

    with caplog.at_level(logging.ERROR, logger="desktop.db_init"):
        assert brew.ensure() is False
    assert own.read_text() == "a build of one's own"
    assert "link pgvector failed (exit 1)" in caplog.text
    assert brew.shown == ["Linking pgvector for PostgreSQL 18...",
                          "pgvector could not be set up for PostgreSQL 18"]


def test_an_install_that_fails_says_what_to_do(brew):
    brew.install_postgresql()
    (brew.hb / "install-fails").touch()

    assert brew.ensure() is False
    assert brew.shown == ["Installing pgvector extension...",
                          "pgvector could not be installed — run “brew install pgvector” "
                          "in Terminal, then reopen Sautium"]


def test_pgvector_with_no_prefix_is_said_not_passed(brew, caplog):
    brew.install_postgresql()
    brew.install_pgvector()
    (brew.hb / "prefix-fails").touch()

    with caplog.at_level(logging.ERROR, logger="desktop.db_init"):
        assert brew.ensure() is False
    assert "--prefix pgvector failed (exit 1)" in caplog.text
    assert brew.shown == ["pgvector could not be set up for PostgreSQL 18"]


def test_a_database_that_cannot_be_set_up_stops_the_start(tmp_path, monkeypatch):
    from desktop.service_manager import ServiceManager

    def no_vector(*a, **k):
        raise psycopg2.errors.FeatureNotSupported('extension "vector" is not available')

    monkeypatch.setattr(db_init, "download_portable_postgres", lambda *a, **k: True)
    monkeypatch.setattr(db_init, "get_pg_bin_dir", lambda *a, **k: tmp_path)
    monkeypatch.setattr(db_init, "initialize_cluster", lambda *a, **k: None)
    monkeypatch.setattr(db_init, "is_postgres_running", lambda *a, **k: True)
    monkeypatch.setattr(db_init, "create_database", no_vector)
    monkeypatch.setattr(db_init, "run_migrations",
                        lambda *a, **k: pytest.fail("migrations ran past the failed setup"))
    sm = ServiceManager({"ports": {"web": 18999, "postgres": 15999}})

    assert sm._start_postgres(None) == (
        'The database could not be set up: extension "vector" is not available')
