"""An open artist page and his missing albums (B-639), run under Node on
app-shell's own code (tests/dom_page.js): while they wait — for another
node's slice, for MusicBrainz's answers — the bare card says so, and the word
that a run of his discography ended (`sautium:artist-changed`, or the stream
opened again) brings them in place. Skipped where Node is not."""

import json
import shutil
import subprocess

import pytest

from tests.conftest import REPO_ROOT

NODE = shutil.which("node")
STATIC = REPO_ROOT / "backend" / "static"
SHELL = (STATIC / "app-shell.js").read_text(encoding="utf-8")
PLAYER = (STATIC / "player.js").read_text(encoding="utf-8")


def _function(name: str) -> str:
    start = SHELL.index(f"\n  function {name}(") + 1
    return SHELL[start:SHELL.index("\n  }\n", start) + len("\n  }")]


DRIVER = r"""
'use strict';
const vm = require('node:vm');
const { Window } = require(process.argv[process.argv.length - 1]);
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const window = new Window(), document = window.document;
const asked = [], node = [];
const ctx = {
  window, document, JSON, Promise, String, Array, encodeURIComponent, asked, node,
  discographyPendingText: () => 'the network',
  tile: a => `<button data-album-id="${a.id}">${a.id}</button>`,
  CustomEvent: class { constructor(type, init) { this.type = type; Object.assign(this, init); } },
  // each answer is what the test lets go, in the order asked
  fetch: (url, opts) => new Promise((ok, no) => { asked.push(opts.method + ' ' + url); node.push({ ok, no }); }),
  answer: async (waits, ...albums) => {
    node.shift().ok({ ok: true, json: async () => ({ new_albums: albums.map(id => ({ id })), discography_pending: waits }) });
    await ctx.settle();
  },
  lost: async () => { node.shift().no(new TypeError('Failed to fetch')); await ctx.settle(); },
  settle: () => new Promise(r => setImmediate(r)),
  word: async detail => { window.dispatchEvent(new ctx.CustomEvent('sautium:artist-changed', { detail })); await ctx.settle(); },
};
vm.createContext(ctx);
vm.runInContext(input.code + `
  const screen = document.createElement('div');
  screen.innerHTML = '<div data-discography-note></div><div data-new-albums style="display:none"><div data-new-albums-scroll></div></div>';
  document.body.appendChild(screen);
  const shown = () => [screen.querySelector('[data-discography-note]').textContent,
                       screen.querySelector('[data-new-albums]').style.display !== 'none',
                       [...screen.querySelectorAll('[data-album-id]')].map(b => b.textContent)];
  this.run = ${input.run};`, ctx);
ctx.run().then(out => process.stdout.write(JSON.stringify(out)));
"""

CODE = "\n".join(_function(n) for n in ("pageSaid", "discographyNoteHtml", "followShelf", "paintShelf"))
ASK = "POST /api/artists/A1/sync-discography?sort=release_year"


def _page(run: str):
    if NODE is None:
        pytest.skip("no Node")
    out = subprocess.run([NODE, "-e", DRIVER, "--", str(REPO_ROOT / "tests" / "dom_page.js")],
                         input=json.dumps({"code": CODE, "run": run}), capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


ASKED_OF_MB = "Discography is on its way: MusicBrainz is being asked about each album."


def test_the_end_of_his_discography_brings_the_albums_to_the_open_page():
    out = _page(r"""async () => {
      const out = [];
      followShelf(screen, 'A1', 'release_year', tile);
      await answer('network'); out.push(shown());
      await word({ ids: ['b2'] }); out.push(asked.length);        // another artist's
      await word({ ids: ['a1'] }); await answer('musicbrainz'); out.push(shown());
      await word({ all: true }); await answer(null, 'Low', 'Heroes'); out.push(shown());
      await word({ ids: ['a1'] }); out.push(asked);               // nothing waits: asked no more
      return out;
    }""")
    assert out == [["the network", False, []], 1, [ASKED_OF_MB, False, []],
                   ["", True, ["Low", "Heroes"]], [ASK] * 3]


def test_a_word_during_an_ask_is_taken_after_it_and_a_lost_answer_waits_for_the_next():
    out = _page(r"""async () => {
      const out = [];
      followShelf(screen, 'A1', undefined, tile);
      await word({ ids: ['a1'] }); await word({ ids: ['a1'] }); out.push(asked.length);
      await answer('musicbrainz'); out.push(asked.length);
      await lost(); out.push([asked.length, shown()]);
      await word({ all: true }); await answer(null, 'Low'); out.push([asked.length, shown()]);
      return out;
    }""")
    assert out == [1, 2, [2, [ASKED_OF_MB, False, []]], [3, ["", True, ["Low"]]]]


def test_a_page_left_asks_no_more():
    out = _page(r"""async () => {
      followShelf(screen, 'A1', 'release_year', tile);
      screen.remove();
      await answer('musicbrainz');
      window.dispatchEvent(new CustomEvent('sautium:route', {}));
      await word({ ids: ['a1'] });
      return asked.length;
    }""")
    assert out == 1


def test_a_page_whose_albums_wait_follows_them_and_a_reopened_stream_says_every_end():
    assert "if (d.new_albums_stale || d.discography_pending) followShelf(screen, artistId, d.albums_sort, newAlbumTileHtml);" in SHELL
    hello = PLAYER[PLAYER.index("msg.t === 'hello'"):]
    hello = hello[:hello.index("} else if (msg.t")]
    assert "new CustomEvent('sautium:artist-changed', { detail: { all: true } })" in hello
