"""library_counts.Counted, the screens' figures as state (UI-READS-1): a
read serves the figures counted last at once — only the process's first,
with none counted, waits for its count — and starts a count when the library
said they moved since; the count's end wakes the pages, whose next read
serves the new figures. One count at a time: words heard during a count leave
exactly one more, made by the read its end wakes. Pure logic: the count is a
stub."""

import sys
import threading
import time
import types
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

WAIT = 10.0


class _Count:
    """Counts n = 1, 2, …; a count holds at `gate` while it is closed."""

    def __init__(self):
        self.calls = 0
        self.gate = threading.Event()
        self.gate.set()
        self.started = threading.Event()

    def __call__(self):
        self.calls += 1
        self.started.set()
        assert self.gate.wait(WAIT)
        return {"n": self.calls}


@pytest.fixture
def woken(monkeypatch):
    wakes = []
    event = threading.Event()

    def wake():
        wakes.append(1)
        event.set()
    # the pages' wake (routers.settings, a module of the whole node): this one alone
    monkeypatch.setitem(sys.modules, "routers.settings",
                        types.SimpleNamespace(notify_library_subscribers=wake))
    event.wakes = wakes
    return event


def _idle(figures):
    with figures._cond:
        assert figures._cond.wait_for(lambda: not figures._counting, WAIT)


def test_a_stale_read_answers_at_once_and_the_new_figures_come_by_the_wake(woken):
    import library_counts
    count = _Count()
    figures = library_counts.Counted("test", count)
    assert figures.read() == {"n": 1}            # the first read waits for its count
    _idle(figures)
    woken.clear()

    count.gate.clear()                           # the next count takes as long as it takes
    figures.moved()
    began = time.monotonic()
    assert figures.read() == {"n": 1}            # at once, the figures counted last
    assert time.monotonic() - began < 1.0
    assert count.started.wait(WAIT) and not woken.is_set()
    count.gate.set()
    assert woken.wait(WAIT)                      # the count's end wakes the pages
    assert figures.read() == {"n": 2}


def test_a_wake_with_no_word_counts_nothing(woken):
    import library_counts
    count = _Count()
    figures = library_counts.Counted("test", count)
    figures.read()
    _idle(figures)
    for _ in range(5):
        assert figures.read() == {"n": 1}
    _idle(figures)
    assert count.calls == 1


def test_words_during_a_count_leave_exactly_one_more(woken):
    import library_counts
    count = _Count()
    figures = library_counts.Counted("test", count)
    figures.read()
    _idle(figures)

    count.gate.clear()
    count.started.clear()
    figures.moved()
    figures.read()                               # the count starts and holds
    assert count.started.wait(WAIT)
    figures.moved()
    figures.moved()
    assert figures.read() == {"n": 1} and count.calls == 2   # one at a time
    woken.clear()
    count.gate.set()
    assert woken.wait(WAIT)
    # the read the end woke: one more for the two words, and then none
    for _ in range(3):
        figures.read()
        _idle(figures)
    assert count.calls == 3 and figures.read() == {"n": 3}


def test_a_count_that_fails_keeps_the_figures_and_is_made_again_at_the_next_read(woken):
    import library_counts
    answers = [{"n": 1}, RuntimeError("the database went away"), {"n": 2}]

    def count():
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    figures = library_counts.Counted("test", count)
    assert figures.read() == {"n": 1}
    _idle(figures)
    woken.clear()
    figures.moved()
    assert figures.read() == {"n": 1}            # the count starts; the figures counted last
    _idle(figures)
    assert not woken.is_set()                    # a failed count wakes nobody
    assert figures.read() == {"n": 1}            # made again, and this one counts
    assert woken.wait(WAIT)
    assert figures.read() == {"n": 2} and answers == []


def test_the_first_read_with_nothing_counted_raises_when_its_count_fails(woken):
    import library_counts

    def count():
        raise RuntimeError("no database")
    with pytest.raises(RuntimeError, match="were not counted"):
        library_counts.Counted("test", count).read()
