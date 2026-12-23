"""The demo channel's download is bounded by its silence, never by its
length: a long track on a slow link comes, a dead link gives up."""

import subprocess
import sys
import time

import pytest

from streaming import youtube
from streaming.base import ProviderError

SAY = "import sys, time; say = lambda *a: print('sautium-progress', *a, file=sys.stdout, flush=True); "


@pytest.fixture
def download(monkeypatch):
    provider = youtube.YouTubeProvider(timeout=0.6)

    def run(code, args=()):
        monkeypatch.setattr(provider, "_spawn", lambda args: subprocess.Popen(
            [sys.executable, "-c", SAY + code, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8"))
        began = time.monotonic()
        return provider._download_run(list(args)), time.monotonic() - began
    return run


@pytest.mark.parametrize("total", ["8", "NA"])        # a length YouTube does not say is a download all the same
def test_a_download_that_moves_is_never_cut_off(download, total):
    said, took = download(f"[(say(n, '{total}', 'NA'), time.sleep(0.25)) for n in range(1, 8)]")
    assert said is None and took > 3 * 0.5


def test_a_download_that_stops_moving_is_given_up(download):
    began = time.monotonic()
    with pytest.raises(ProviderError, match="download timeout"):
        download("say(1, 8, 'NA'); time.sleep(0.3); say(2, 8, 'NA'); time.sleep(30)")
    assert 0.8 < time.monotonic() - began < 10


def test_the_conversion_after_the_last_byte_has_a_bound_of_its_own(download, monkeypatch):
    said, took = download("say(8, 8, 'NA'); time.sleep(1.5)")
    assert said is None and took > 1.4
    monkeypatch.setattr(youtube, "CONVERT_S", 0.3)
    with pytest.raises(ProviderError, match="download timeout"):
        download("say(8, 8, 'NA'); time.sleep(30)")


def test_what_it_says_beside_the_progress_is_its_error(download):
    said, _ = download("say(1, 8, 'NA'); print('sautium-progress 2 8 NA', file=sys.stderr); sys.exit('Video unavailable')")
    assert said == "Video unavailable\n"
