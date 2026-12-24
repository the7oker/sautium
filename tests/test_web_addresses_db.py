"""An address the page draws as a link is one of the web, http or https
(B-586, F4): the writers store nothing else, and on the page every address
it was given passes one helper. On a real database built from the
migrations — skipped without a cluster."""

import re
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

psycopg2 = pytest.importorskip("psycopg2")
import psycopg2.pool  # noqa: E402
from psycopg2.extras import RealDictCursor  # noqa: E402

from outside_text import web_address  # noqa: E402

SCRIPT = "javascript:alert(1)"
PAGE = "https://example.org/review"


def test_an_address_of_the_web_and_nothing_else():
    assert web_address(PAGE) == PAGE and web_address(f" {PAGE}\n") == PAGE
    assert web_address("HTTP://Example.org") == "HTTP://Example.org"
    for other in (SCRIPT, "JavaScript:alert(1)", "java\nscript:alert(1)", "data:text/html,x", "file:///etc/x",
                  "//example.org/x", "/review", "example.org", "https://", "https:example.org", "http://[x", "", None,
                  5, ["https://example.org"]):
        assert web_address(other) is None, other


@pytest.fixture
def node(scratch_dsn, monkeypatch):
    """The node's own pool on the scratch database."""
    import db_pool
    from config import settings
    url = urlparse(scratch_dsn)
    for key, value in dict(postgres_host=url.hostname, postgres_port=url.port, postgres_user=url.username,
                           postgres_password=url.password, postgres_db=url.path.lstrip("/")).items():
        monkeypatch.setattr(settings, key, value)
    pool = psycopg2.pool.ThreadedConnectionPool(1, 4, dsn=scratch_dsn)
    monkeypatch.setattr(db_pool, "_pool", pool)
    yield db_pool
    pool.closeall()


def _model(node, name: str) -> str:
    brand, model = str(uuid.uuid4()), str(uuid.uuid4())
    node.db_execute("INSERT INTO gear_brands (id, name) VALUES (%(id)s::uuid, %(n)s)", {"id": brand, "n": f"Brand {name}"})
    node.db_execute("""INSERT INTO gear_models (id, brand_id, model, category)
                       VALUES (%(id)s::uuid, %(b)s::uuid, %(n)s, 'iems')""", {"id": model, "b": brand, "n": name})
    return model


def test_a_gear_fact_is_kept_only_with_a_page_of_the_web_behind_it(node):
    import gear_research_worker as worker
    key, other = (r["key"] for r in node.db_query("SELECT key FROM gear_spec_attributes ORDER BY key LIMIT 2"))
    model = _model(node, "One")
    with node.transaction(RealDictCursor) as cur:
        assert worker._persist_specs(cur, model, "iems", {"specs": [
            {"key": key, "value": "1", "source_url": SCRIPT}, {"key": other, "value": "2", "source_url": PAGE}]}) == 1
        assert worker._persist_caveats(cur, model, {"measured_caveats": [
            {"text": "one", "source_url": SCRIPT}, {"text": "two", "source_url": PAGE}, {"text": "three"}]}) == 1
    assert [r["source_url"] for r in node.db_query(
        "SELECT source_url FROM gear_specs UNION ALL SELECT source_url FROM gear_measured_caveats")] == [PAGE, PAGE]


def test_a_pairs_sources_are_pages_of_the_web(node, monkeypatch):
    import gear_research_worker as worker
    a, b = sorted((_model(node, "A"), _model(node, "B")))
    pair = str(uuid.uuid4())
    node.db_execute("""INSERT INTO gear_pair_notes (id, model_a, model_b, research_state)
                       VALUES (%(id)s::uuid, %(a)s::uuid, %(b)s::uuid, 'researching')""", {"id": pair, "a": a, "b": b})
    monkeypatch.setattr(worker, "_research", lambda *_: {
        "discussed": True, "summary": "They suit.", "terms": ["warm"], "sample_size": 3,
        "source_urls": [SCRIPT, PAGE, None, "http://example.net/thread"]})
    assert worker.research_pair(pair) is True
    assert node.db_query_one("SELECT source_urls FROM gear_pair_notes WHERE id = %(id)s::uuid", {"id": pair}) == {
        "source_urls": [PAGE, "http://example.net/thread"]}


def test_last_fms_page_is_one_of_the_web():
    import lastfm
    said = {"name": "X", "mbid": "", "listeners": 3, "playcount": 4, "bio": {"summary": "s", "content": "c"}}
    assert lastfm._artist_info({**said, "url": SCRIPT})["bio"]["url"] is None
    assert lastfm._artist_info({**said, "url": "https://www.last.fm/music/X"})["bio"]["url"] == "https://www.last.fm/music/X"


# What the page writes itself: a route of its own, a site's page built from an id, the site
_ITS_OWN = re.compile(r"""^(?:
    escapeHtml\((?:to|outLink\([\w.]+\)|href)\)       # href: linkRow's, given siteLink's
  | (?:escapeHtml\()?siteLink\(SITE_PATHS\.\w+\)\)?
  | outLink\(url\.replace\(.*\)\)
  | mbUrl | mb | src\.page\(user\) )$""", re.X)


def test_every_address_the_page_was_given_passes_the_one_helper():
    source = (ROOT / "backend/static/app-shell.js").read_text(encoding="utf-8")
    drawn = re.findall(r'href="\$\{(.+?)\}"', source) + re.findall(r"\.href = (?!`|')([^;]+);", source)
    assert len(drawn) >= 10
    assert [d for d in drawn if not _ITS_OWN.match(d) and not d.startswith("outLink(")] == []
    assert re.findall(r"linkRow\('[^'\n]*', (?!siteLink\()", source) == []
    for name, page in (("mbUrl", "`https://musicbrainz.org/"), ("mb", "`https://musicbrainz.org/")):
        assert all(re.search(rf"const {name} = (?:it\.gid \? )?{re.escape(page)}", line)
                   for line in source.splitlines() if re.search(rf"const {name} = .*https?:", line))
