"""The offline databases' sizes have one source, desktop/dump_sizes.py: the
gate a load meets, the words beside its button and the documents say the same
numbers. The tables had grown to 26 GB where every text said 21, and the gate
let in a disk too small for the load."""

import re
import sys

import pytest

from desktop import dump_sizes
from tests.conftest import REPO_ROOT

if str(REPO_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "backend"))

MB, LB = dump_sizes.MUSICBRAINZ.said(), dump_sizes.LISTENBRAINZ.said()


@pytest.mark.parametrize("family,loader,sizes", [
    ("musicbrainz", "mb_dump_load", dump_sizes.MUSICBRAINZ),
    ("listenbrainz", "lb_dump_load", dump_sizes.LISTENBRAINZ)])
def test_a_load_asks_for_the_room_its_row_named(monkeypatch, tmp_path, family, loader, sizes):
    """Refused in the numbers the person read, and held to them: the page
    said 33 GB, the refusal 32.5."""
    mod = pytest.importorskip(loader)
    dump_job = pytest.importorskip("dump_job")
    monkeypatch.setattr(mod, "_DATA", str(tmp_path))
    held, free = {"loaded": False, "size_bytes": 0}, [0]
    monkeypatch.setattr(mod, "stats", lambda: {**held, "begun_bytes": held["size_bytes"]})
    monkeypatch.setattr(mod, "working_bytes", lambda: 0)
    monkeypatch.setattr(mod, "_spool_names", lambda: (), raising=False)
    monkeypatch.setattr(mod, "to_mend", lambda: False)
    monkeypatch.setattr("dump_common.free_beside", lambda folder: free[0])
    monkeypatch.setattr("dump_common.free_in_database", lambda: free[0])
    job = dump_job.DumpJob(family, loader, family, read=lambda key: None, write=lambda key, value: None,
                           notify=lambda: None)
    said = job.section()["size"]
    for held, needs in (({"loaded": False, "size_bytes": 0}, said["needs_gb"]),
                        ({"loaded": True, "size_bytes": int(sizes.tables * 1e9)}, said["update_gb"])):
        free[0] = needs * 10 ** 9 - 10 ** 8
        assert not mod.disk_budget()["can_fit"]
        with pytest.raises(dump_job.InsufficientDisk, match=f"this needs about {needs} GB, "):
            job.start()
        free[0] = needs * 10 ** 9
        assert mod.disk_budget()["can_fit"]


# Each document's sentence, in the numbers as said(): a change of one there is
# a change of these
SENTENCES = {
    "README.md": [f"every node holding a {MB['kept_gb']} GB dump",
                  f"MusicBrainz catalogue adds ~{MB['kept_gb']} GB"],
    "P2P_NETWORK.md": [f"room for the load (~{MB['needs_gb']} GB: the {MB['archive_gb']} GB archive and "
                       f"~{MB['kept_gb']} GB of tables",
                       f"a second box, ~{LB['needs_gb']} GB while they install"],
    "docs/RELEASING.md": [f"(~{MB['needs_gb']} GB while it installs in the background)"],
    "docs/design/BACKUP.md": [f"MusicBrainz layer (`mb_*`, {MB['kept_gb']} GB)"],
    "docs/design/CAPABILITIES.md": [
        f"MusicBrainz dump ({MB['archive_gb']} GB archive, {MB['kept_gb']} GB of tables) and ListenBrainz statistics "
        f"({LB['archive_gb']} GB archive, {LB['kept_gb']} GB of tables)"],
    "docs/design/HARDWARE-TIERS.md": [f"only note its +{MB['kept_gb']} GB disk", f"size (+{MB['kept_gb']} GB)",
                                      f"optional {MB['kept_gb']} GB MB dump", f"~{LB['archive_gb']} GB archive"],
    "backend/mb_discovery.py": [f"The dump (optional, ~{MB['kept_gb']} GB)"],
    # What the assistant tells the person before it starts one
    "mcp/assistant_server.py": [f"(~{MB['archive_gb']} GB download, ~{MB['needs_gb']} GB free disk during the install, "
                                f"~{MB['kept_gb']} GB kept",
                                f"(~{LB['archive_gb']} GB download, ~{LB['needs_gb']} GB free disk"],
}


@pytest.mark.parametrize("name", SENTENCES)
def test_the_texts_say_the_sizes_as_measured(name):
    text = re.sub(r"\s+", " ", (REPO_ROOT / name).read_text(encoding="utf-8"))
    assert [said for said in SENTENCES[name] if said not in text] == []
