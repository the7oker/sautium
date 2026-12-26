/* Sautium — player layer.
 *
 * Owns the four bits the shell (app-shell.js) consumes from the
 * player domain:
 *
 *   * SSE subscription to /api/events (single multiplexed stream)
 *     → dispatches `np-update` CustomEvents that the mini-player,
 *       Now Playing sheet, queue and chat track-highlight all listen
 *       for.
 *
 *   * `fetchPlaylist()`
 *     → fetches /api/player/playlist, stores it in `window.currentPlaylist`
 *       and dispatches `playlist-loaded`. The queue overlay and any
 *       "expand the row that just started playing" handler rely on
 *       the cached list rather than re-fetching per event.
 *
 *   * Transport commands
 *     → `window.playerCmd(cmd)` and `window.playTrack(mfId)`. The
 *       shell calls these directly when wiring prev/next and
 *       track-row interactions.
 *
 *   * Serial SSE chain
 *     → `playlist_version` changes await `fetchPlaylist()` before any
 *       subscriber sees the np-update, so `currentPlaylist` is always
 *       consistent with the song HQPlayer reports.
 *
 *   * The peak meter's interest
 *     → `window.meterWanted(bool)` from the HQPlayer screen; its readings
 *       arrive as `sautium:meter` events on this page's stream.
 *
 *   * The Library's words
 *     → each `library` message is handed on as a `sautium:library` event
 *       (app-shell.js libraryWake reads them: the wake, the connection's
 *       name, the guidance trail, the words a screen hears by name). They
 *       were a stream of their own until 2026-12-01 (B-224): a tab is ONE
 *       connection to the node.
 */

(() => {
  // --- State -----------------------------------------------------------
  let currentState = 'disconnected';
  // Another app holds the output (`source` external): what plays is none
  // of the queue's, so the transport offers Play — it takes the output back
  let currentSource = null;
  let lastPlaylistVersion = null;
  let _sseSource = null;

  // How long the status stream may be down before the UI admits it.
  // A transport error here says nothing about playback — the music keeps
  // playing on the renderer; only our window into it dropped. Painting
  // "disconnected" on the first hiccup made every Wi-Fi blip and phone
  // wake hide the mini-player and the queue/album highlight for a beat
  // (mp.update treats the state as "nothing playing"). sseStream
  // reconnects on its own and the server pushes current status on every
  // connect, so a healthy recovery repaints within ~1-3s; 10s covers
  // three escalating attempts before we concede the link is really down.
  const DISCONNECT_GRACE_MS = 10000;
  let _disconnectPaint = null;
  // Mirrors the painted state for the shell's strip: down once the grace
  // ran out, up again on the first message the reconnect delivers.
  // A node that refuses this page over the two clocks (auth.js) answers: the
  // stream is refused with the rest, and what the shell hears is no lost link.
  let _linkDown = false;
  let _lostSaid = false;
  function announceLink(up) {
    _linkDown = !up;
    const lost = _linkDown && !window.Sautium.auth.clocksApart();
    if (lost === _lostSaid) return;
    _lostSaid = lost;
    window.dispatchEvent(new CustomEvent('sautium:link', { detail: { up: !lost } }));
  }
  // Refused no more, the stream has the grace anew to open: the link is
  // called lost if it does not, not for the moment it takes.
  window.addEventListener('sautium:clocks', () => {
    if (window.Sautium.auth.clocksApart()) announceLink(!_linkDown);
    else if (_linkDown) { _linkDown = false; armDisconnectPaint(); }
  });
  // Said to a page whose stream opened before the clocks parted, it would
  // stand until that page's next request, and an idle one makes none. A clock
  // is put right in another window: this one back in focus asks once. A page
  // that was hidden meanwhile asks as its stream re-opens (`sautium:wake`).
  window.addEventListener('focus', () => {
    if (!window.Sautium.auth.clocksApart()) return;
    fetch('/api/player/status').catch(err => console.debug('the window is back:', err.message));
  });

  // One id per page load — never sessionStorage, which Duplicate Tab
  // copies. The server binds what this page asks of its event stream (the
  // peak meter) to the stream it holds; a reconnect of the page takes it
  // over (playback.hqp_meter).
  const PAGE_ID = (() => {
    const bytes = new Uint8Array(12);
    crypto.getRandomValues(bytes);
    return Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
  })();

  // The peak meter on the HQPlayer screen: HQPlayer's meter port stays open
  // only while some page wants the meter AND shows it, so a hidden or
  // leaving page says so at once, and a (re)connected stream re-states the
  // wish on `hello` — 'off' as much as 'on': the server may hold an 'on' it
  // never heard withdrawn (a lost request, a reconnect that carried the old
  // wish over). Every wish carries this page's sequence number: two in
  // flight apply in the order the page made them, whichever lands first.
  // A wish that does not arrive (the link is down, the stream not open
  // yet: 404) needs no retry here — the stream's next `hello` re-states it.
  const meterInterest = {
    wanted: false,
    seq: 0,
    correcting: false,
    effective() {
      return this.wanted && document.visibilityState === 'visible';
    },
    send(on, keepalive) {
      this.seq += 1;
      return fetch('/api/hqplayer/meter', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tab: PAGE_ID, on, seq: this.seq }),
        keepalive: !!keepalive,
      }).catch(err => console.debug('meter wish not delivered; the next hello re-states it:', err));
    },
    restate() {
      if (this.seq > 0) this.send(this.effective());
    },
    // A reading reached a page that does not want one: the server holds an
    // 'on' this page withdrew. Say 'off' again, one request at a time.
    unwanted() {
      if (this.correcting || this.effective()) return;
      this.correcting = true;
      this.send(false).finally(() => { this.correcting = false; });
    },
  };

  // Exposed for legacy reads in some code paths (the shell prefers the
  // detail on np-update; this is a fallback for synchronous callers).
  window.currentPlaylist = [];

  // Latest player status object as delivered by the SSE stream. Screens
  // that mount mid-stream (e.g. the HQPlayer settings screen reading
  // process_speed) read this synchronously for an initial value, then
  // stay current via the np-update event. Same fallback role as
  // currentPlaylist above.
  window.currentStatus = null;

  // --- SSE -------------------------------------------------------------
  // ONE stream per tab. /api/events multiplexes every push channel as
  // typed messages {t, d}: 'status' (player state), 'slots' (what each
  // streamed queue slot shows of its stream), 'preview' (phantom preview
  // enrichment changed — the open screen re-fetches its own snapshot),
  // 'research' (gear research transition), 'chat' (a message arrived, a
  // thread was read, a friend came online), 'library' (the Library's
  // words, handed to libraryWake). Browsers cap an HTTP/1.1 origin at 6
  // connections for the whole browser, and the Web UI is plain HTTP: the
  // previous three parallel streams per tab meant two tabs starved every
  // other fetch into (pending) forever, and the Library's stream beside
  // this one meant three tabs did (B-224). Never open another standalone
  // SSE — new event kinds ride this channel. Every connection opens with
  // 'hello'; 'meter' carries the peak meter to the page that wants it.
  function connectEventsSSE() {
    if (_sseSource) _sseSource.abort();
    _sseSource = window.sseStream(
      '/api/events?tab=' + PAGE_ID,
      (event) => {
        let msg;
        try { msg = JSON.parse(event.data); }
        catch (e) { console.error('SSE parse error:', e); return; }
        if (msg.t === 'status') {
          handleStatusEvent(msg.d);
        } else if (msg.t === 'preview') {
          // Payload-free ping — the open album page re-fetches its OWN
          // /api/albums/{id} for one consistent snapshot, so there's no
          // second source to keep in sync here.
          window.dispatchEvent(new CustomEvent('sautium:preview-changed'));
        } else if (msg.t === 'slots') {
          // What each streamed slot of the queue shows of its stream —
          // waiting, buffering (its progress), ready, failed (why) — whole,
          // with the queue version it was read at: the queue sheet and the
          // album page update their rows in place, never a repaint
          window.streamSlots = msg.d;
          window.dispatchEvent(new CustomEvent('sautium:slots', { detail: msg.d }));
        } else if (msg.t === 'reach') {
          // What is reachable on the node now (the music folder's recorded
          // answer, as a key): a screen that shows the owner's files reads
          // its payload again when the key is another
          window.dispatchEvent(new CustomEvent('sautium:reach', { detail: msg.d }));
        } else if (msg.t === 'research') {
          window.dispatchEvent(new CustomEvent('sautium:research-changed'));
        } else if (msg.t === 'chat') {
          // Payload-free: the Friends tab badge re-reads the one count and
          // an open friends list / thread re-fetches its own snapshot.
          window.dispatchEvent(new CustomEvent('sautium:chat-changed'));
        } else if (msg.t === 'mb') {
          // MB-scope capability changed (dump loaded, dump peers
          // found/lost) — payload carries the fresh mb-status shape.
          window.dispatchEvent(new CustomEvent('sautium:mb-changed',
            { detail: msg.d }));
        } else if (msg.t === 'lb') {
          // Payload-free: a ListenBrainz statistics slice landed — the
          // open artist page re-fetches its own snapshot.
          window.dispatchEvent(new CustomEvent('sautium:lb-changed'));
        } else if (msg.t === 'artist') {
          // What an opened artist or genre page waits for arrived (a Last.fm
          // fetch, a list of ours): {ids} of the pages it answers, or {all}
          // for an end that answers no one page — the page it names re-fetches
          // its own snapshot (app-shell.js pageSaid).
          window.dispatchEvent(new CustomEvent('sautium:artist-changed',
            { detail: msg.d }));
        } else if (msg.t === 'notice') {
          // The active-conditions snapshot (cooldowns, deferred catalog
          // data) — the shell diffs it into toasts and rows.
          window.dispatchEvent(new CustomEvent('sautium:notice',
            { detail: msg.d }));
        } else if (msg.t === 'identity') {
          // This node's identity state (the proof being mined, paused, a
          // verified email needed, ready): Friends and the chat headers say
          // why nothing connects meanwhile.
          window.dispatchEvent(new CustomEvent('sautium:identity',
            { detail: msg.d }));
        } else if (msg.t === 'hello') {
          // A (re)connected stream. A playlist read the status chain still
          // waits on was asked before it, on a connection the page has left,
          // and may never be answered (a socket that died while the phone was
          // away): it is let go, so this connection's status is not held
          // behind it for good. Then what this page wants from it, again.
          // A status of the connection before, still waiting, paints nothing
          // either: the newest speaks, and this connection's comes next.
          if (_chainRead) _chainRead.abort();
          _statusSeq++;
          meterInterest.restate();
          // A message that came while there was no connection was said to
          // nobody: the badge, the friends list and an open thread read anew.
          window.dispatchEvent(new CustomEvent('sautium:chat-changed', { detail: { connected: true } }));
          // So was the end an open page waits for (an artist's text, list or
          // albums, a genre's text): each that still waits reads anew.
          window.dispatchEvent(new CustomEvent('sautium:artist-changed', { detail: { all: true } }));
        } else if (msg.t === 'library') {
          window.dispatchEvent(new CustomEvent('sautium:library', { detail: msg.d }));
        } else if (msg.t === 'meter') {
          // 'dropped': this page stopped reading long enough to lose its
          // interest (a frozen tab) — it asks anew if it still wants.
          if (msg.d && msg.d.state === 'dropped') meterInterest.restate();
          else if (!meterInterest.effective()) meterInterest.unwanted();
          window.dispatchEvent(new CustomEvent('sautium:meter', { detail: msg.d }));
        }
      },
      () => {
        // Transport-level disconnect — sseStream will reconnect. Keep
        // showing the last known state for the grace window; repeated
        // errors during backoff keep the original deadline so the paint
        // lands at the earliest honest moment, not backoff-times later.
        if (_disconnectPaint) return;
        armDisconnectPaint();
      }
    );
  }

  // The tab that renders the output keeps its player: what sounds is here, and
  // its Pause with it (asRendered); the strip alone says the link is down.
  // `currentState` stays the node's last word, as the button of an open Now
  // Playing does: a tap asks for what the button shows.
  function armDisconnectPaint() {
    console.debug('events stream down; painting disconnected in',
      DISCONNECT_GRACE_MS / 1000 + 's');
    clearTimeout(_disconnectPaint);
    _disconnectPaint = setTimeout(() => {
      _disconnectPaint = null;
      console.debug('events stream still down; painting disconnected');
      _statusSeq++;
      announceLink(false);
      if (paintRendered()) return;
      document.dispatchEvent(new CustomEvent('np-update', {
        detail: { state: 'disconnected' },
      }));
    }, DISCONNECT_GRACE_MS);
  }

  // A page back from the background shows what was true when it left until
  // the re-opened stream (auth.js, `sautium:wake`) brings the node's state:
  // the grace is counted from now — one armed before the phone left would
  // fire as the page comes back and paint "disconnected" over a page about
  // to be current — and armed whatever the stream said before, so a
  // re-open that does not get through is said (the link strip) instead of
  // leaving the old state on screen in silence.
  window.addEventListener('sautium:wake', armDisconnectPaint);

  // SSE events are dispatched as soon as the message lands; if we made
  // the handler async directly, two rapid playlist mutations would race
  // their fetchPlaylist() calls. Chain each event onto a promise so the
  // playlist-aware step stays strictly serial.
  // Every status event takes a sequence number and paints only if nothing
  // newer arrived while it awaited the playlist: a fetch hanging on a
  // black-holed network can outlive the disconnect grace, and the
  // "disconnected" paint bumps the sequence so the pre-drop status that
  // finally resolves is dropped instead of repainted over it.
  // The status a connection opens with carries the floor of its events
  // (`event_floor`, an id): what any status says happened at or before it
  // happened before this connection — state to paint, never news
  // (app-shell.js, output events). The floor is the connection's, not that
  // message's: a newer status that supersedes it while it waits for the
  // playlist hands it on.
  let _sseChain = Promise.resolve();
  let _statusSeq = 0;
  let _chainRead = null;     // the abort of the playlist read the chain waits on
  let _floorOwed = null;
  function handleStatusEvent(data) {
    // A real message means the stream is back — the pending
    // "disconnected" paint is no longer true.
    if (_disconnectPaint) { clearTimeout(_disconnectPaint); _disconnectPaint = null; }
    announceLink(true);
    if (data.event_floor != null) _floorOwed = data.event_floor;
    const seq = ++_statusSeq;
    _sseChain = _sseChain
      .then(() => processStatusEvent(data, seq))
      .catch((e) => console.error('SSE handler error:', e));
  }

  // Stale-tab reload: the SSE status carries the frontend build stamp; when
  // the server's frontend is newer than the one this page loaded with, the
  // tab reloads itself — long-lived SPA tabs otherwise keep running pre-fix
  // code forever. Deferred while this tab is actively rendering audio (a
  // reload would kill the <audio>); the check re-fires on every event, so
  // it lands at the next pause/stop — and not before the node holds this tab's
  // slot and second (its channel open again after a restart): the reloaded
  // page is primed from them.
  function maybeReloadForUpdate(build, output) {
    if (window.__SAUTIUM_BUILD === build) return;
    const here = browserRenderer.standing();
    if (here && (here.sounds || here.comes || output.renderer_attached === false)) return;
    if (sessionStorage.getItem('sautiumReloadedFor') === String(build)) return;
    sessionStorage.setItem('sautiumReloadedFor', String(build));
    location.reload();
  }

  // A stopped output reports no track metadata at all (index 0, empty song)
  // even when the canonical queue is intact — HQPlayer after a heavy
  // DSP-filter rebuild, or a browser output whose renderer tab is gone. The
  // queue still says what Play will start, so answer "what is on the deck"
  // ONCE, here, where the status becomes the np-update every screen reads.
  // The mini-player used to patch this in privately, which is exactly why it
  // could show a track while Now Playing sat blank on the same status.
  // The length as the server's status spells it (MM:SS): a stopped HQPlayer
  // reports 0 for it, and the queue knows the track's.
  const mmss = (s) => `${String(Math.floor(s / 60)).padStart(2, '0')}:`
    + String(Math.floor(s % 60)).padStart(2, '0');
  // A queue row, as a status names its track
  const rowTrack = (row) => ({
    song: row.title, artist: row.artist, album: row.album || '', cover_id: row.cover_id,
    media_file_id: row.id, track_id: row.track_id, cover_url: row.cover_url,
    provider_cover_url: row.provider_cover_url,
  });
  function withQueueFallback(data) {
    if (data.state !== 'stopped' || data.song) return data;
    const first = (window.currentPlaylist || [])[0];
    if (!first) return data;
    const length = first.duration_seconds || 0;
    return { ...data, ...rowTrack(first), length, length_formatted: mmss(length) };
  }

  // Whether the node's word `data` is not of what this tab plays: it is away,
  // it is back from a restart and holds no renderer yet (`renderer_attached`),
  // or it names the slot this tab has left by its own list, unheard
  const linkAway = () => _linkDown || !!_disconnectPaint;
  const nodeKnowsNot = (data) => linkAway()
    || !!data.output && data.output.renderer_attached === false
    || browserRenderer.left !== null && data.track_index === browserRenderer.left;

  // In the tab that renders the output, whether its track plays is its own
  // element's word: the node only repeats it a moment later, and a node that
  // is away, or knows no tab yet, cannot. So a Pause or a Play made here shows
  // at once, whatever the node says or does not — and `loading` ends with the
  // sound, not with the status after it: the button spun over music that had
  // begun, and took no tap. One that waits for a stream still to come (`comes`)
  // is loading by its own word too. Another slot, a start that waits (`waits`),
  // a Stop are the node's word, on its way to this tab. While the node knows
  // nothing of this tab, the track and its second are the element's too — it
  // plays on, and past a track's end, by its own list.
  function asRendered(data) {
    const here = browserRenderer.standing();
    if (!here) return data;
    const state = !here.sounds ? 'paused' : here.comes ? 'loading' : 'playing';
    if (!nodeKnowsNot(data)) {
      const its = data.track_index === here.index && (['playing', 'paused'].includes(data.state)
        || data.state === 'loading' && (here.sounds || here.comes) && !browserRenderer.waits);
      return its ? { ...data, state } : data;
    }
    const last = window.currentStatus || data;
    const row = (window.currentPlaylist || [])[here.index - 1];
    const track = last.track_index === here.index || !row ? last
      : { ...last, ...rowTrack(row), track_index: here.index, album_id: null, preview: !!row.preview,
          provider: row.provider || null, preview_track_id: row.preview ? row.track_id : null };
    const length = here.length || track.length || 0;
    const floor = data.event_floor != null ? { event_floor: data.event_floor } : {};
    return { ...track, ...floor, output: data.output || track.output, state,
             position: here.position, position_formatted: mmss(here.position),
             length, length_formatted: mmss(length),
             progress_percent: length > 0 ? here.position / length * 100 : 0 };
  }

  function paint(data) {
    data = asRendered(data);
    currentState = data.state;
    window.currentStatus = data;
    if (browserRenderer.active) browserRenderer.nextAt(data);
    document.dispatchEvent(new CustomEvent('np-update', { detail: data }));
  }

  // This tab's element spoke: what is shown follows it now, not the node's
  // word of it. False in a tab that renders nothing.
  function paintRendered() {
    if (!window.currentStatus || !browserRenderer.standing()) return false;
    paint(window.currentStatus);
    return true;
  }

  async function processStatusEvent(data, seq) {
    if (seq !== _statusSeq) return;   // superseded while queued — the newest speaks
    currentState = asRendered(data).state;
    currentSource = data.source || null;
    if (data.ui_build) maybeReloadForUpdate(data.ui_build, data.output || {});
    // Browser-output renderer lifecycle: THIS tab renders audio only while
    // it holds the sessionStorage claim AND the backend output is browser.
    // Reloads re-attach (same tab claim); switching outputs detaches.
    // `output.type` names the SELECTED output even with nothing attached —
    // rendering follows the live backend, so an unattached one renders nothing.
    const out = data.output || {};
    const outType = out.attached === false ? null : out.type;
    if (sessionStorage.getItem('sautiumBrowserRenderer') === '1') {
      if (outType === 'browser' && !browserRenderer.active) {
        browserRenderer.attach();
      } else if (outType && outType !== 'browser' && browserRenderer.active) {
        browserRenderer.detach();
      }
    }
    if (data.playlist_version !== undefined &&
        data.playlist_version !== lastPlaylistVersion) {
      // The marker moves only once the playlist actually arrived: a failed
      // fetch leaves it behind, so the next status event retries instead of
      // every consumer reading a stale queue until the next mutation.
      const read = new AbortController();
      _chainRead = read;
      const fetched = await fetchPlaylist(read.signal);
      if (_chainRead === read) _chainRead = null;
      if (fetched) lastPlaylistVersion = data.playlist_version;
    }
    if (seq !== _statusSeq) return;   // a newer event arrived during the fetch
    // After the playlist settles, so the fallback reads the queue this
    // status belongs to. process_speed is HQPlayer's realtime DSP factor
    // (0.0 when unknown) — carried straight through, like everything else
    // on the status, so any screen can read it off window.currentStatus or
    // the np-update detail.
    data = withQueueFallback(data);
    if (_floorOwed != null) {
      data = { ...data, event_floor: _floorOwed };
      _floorOwed = null;
    }
    paint(data);
  }

  // --- Playlist --------------------------------------------------------
  async function fetchPlaylist(signal) {
    try {
      const resp = await fetch('/api/player/playlist', { signal });
      if (!resp.ok) {
        console.warn('fetchPlaylist: HTTP', resp.status);
        return false;
      }
      const data = await resp.json();
      window.currentPlaylist = data.tracks || [];
      document.dispatchEvent(new CustomEvent('playlist-loaded', { detail: data }));
      return true;
    } catch (e) {
      if (e && e.name === 'AbortError') console.debug('fetchPlaylist let go:', e);
      else console.warn('fetchPlaylist error:', e);
      return false;
    }
  }

  // --- Transport -------------------------------------------------------
  // Orphaned browser output: the output is "this device" but NO tab renders
  // it (the previous renderer closed). A play gesture from ANY tab claims
  // the renderer role — the tap doubles as the autoplay unlock — instead of
  // playing into the void. When a renderer IS attached elsewhere, commands
  // act as a remote control (Connect semantics) and nothing is claimed.
  function maybeClaimRenderer() {
    const out = window.currentStatus && window.currentStatus.output;
    if (out && out.type === 'browser' && out.renderer_attached === false
        && !browserRenderer.active) {
      browserRenderer.attach({ claims: true });
    }
    browserRenderer.playedHere();
    // We are inside a user gesture; the play that follows will not be.
    browserRenderer.unlock();
  }

  // One request per command in flight: the second tap of a double-tap on
  // next/previous used to become a second skip. A tap after the reply is
  // a new intent and goes through.
  const _cmdInFlight = new Set();
  // True once the output took it, false when it was refused (and said);
  // undefined for a tap while the same command is in flight
  async function playerCmd(cmd) {
    if (cmd === 'pause' && browserRenderer.pauseLocal()) return true;
    if (_cmdInFlight.has(cmd)) return;
    _cmdInFlight.add(cmd);
    if (cmd === 'play') maybeClaimRenderer();
    try {
      const resp = await fetch('/api/player/' + cmd, { method: 'POST' }).catch(() => null);
      const body = await taken(resp);
      if (resp && resp.ok && !(body && body.ok === false)) return true;
      // A word the route refused, or the output refused in its own words
      // (HTTP 200, ok false), gets its explanation from the shell's one
      // reporter (a dozing output, streaming, HQPlayer held, building or not
      // answering, the output's refusal) instead of dying in the console:
      // after a Pause or a Stop the music goes on, and the person must know.
      if (['play', 'next', 'previous', 'pause', 'stop'].includes(cmd)) {
        await window.reportPlaybackResult(resp, body, cmd);
      } else {
        console.warn('Player command failed:', cmd, resp ? 'HTTP ' + resp.status : 'no response');
      }
      return false;
    } finally { _cmdInFlight.delete(cmd); }
  }

  // Whether the slot the page shows is the one this tab's element holds: its
  // Play and its Seek are then the element's own, made at the tap, as a Pause
  // of what sounds here always is. The node learns of them by the element's
  // event — or, away meanwhile, as the tab's channel opens again (_claim) —
  // and nothing of its silence is said: they took effect here.
  function shownHere() {
    const here = browserRenderer.standing();
    return !!here && !browserRenderer.waits
      && (!window.currentStatus || window.currentStatus.track_index === here.index);
  }

  // The route's answer to a word it handed the output, {ok, refusal}: read
  // here, a body reads once. None for a status the reporter reads itself.
  async function taken(resp) {
    if (!resp || !resp.ok) return undefined;
    try { return await resp.json(); } catch (_) { return null; }
  }

  // A Seek the route or the output refused is said, as a Pause is (playerCmd).
  async function playerSeek(position) {
    if (shownHere() && browserRenderer.seekLocal(position)) return { ok: true };
    const resp = await fetch('/api/player/seek', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ position }),
    }).catch(() => null);
    const body = await taken(resp);
    const ok = !!resp && resp.ok && !(body && body.ok === false);
    if (!ok) await window.reportPlaybackResult(resp, body, 'seek');
    return { ok };
  }

  function togglePlayPause() {
    // Music that sounds in this tab is paused by the tap, whatever the page
    // shows: a node just restarted says "stopped" over it, and a Play sent
    // then began its queue from the first track.
    const here = browserRenderer.standing();
    if (here && here.sounds) return playerCmd('pause');
    // The renderer tab retries a blocked <audio>.play() inside THIS user
    // gesture first — autoplay policies accept it here where a directive
    // arriving over SSE (no gesture context) can be rejected. When the
    // local resume handles it, DON'T also send /play: the backend may
    // still think it's stopped (post-error) and would answer with a load
    // directive that reloads the track from zero, discarding the position
    // the recovery just preserved. The `playing` event syncs the state.
    if (currentState !== 'playing' && shownHere() && browserRenderer.resumeLocal()) return Promise.resolve();
    return playerCmd(currentState === 'playing' && currentSource !== 'external' ? 'pause' : 'play');
  }

  // ---- Browser output renderer ("this device") ---------------------------
  // The tab that selects the browser output becomes the audio renderer: a
  // hidden <audio> plays short-lived signed same-origin media URLs;
  // transport directives arrive on a per-tab SSE command channel; element
  // events are POSTed back and become the backend's status feed.
  // MediaSession mirrors metadata to the lock screen. Backend counterpart:
  // playback/browser_backend.py.
  // 45 bytes of silence — the smallest thing a media element accepts as a
  // real resource, and all that is needed to spend a user gesture on it.
  const SILENT_CLIP = 'data:audio/wav;base64,UklGRiUAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQEAAACA';

  const browserRenderer = {
    tab: null,
    claims: false,
    // Its channel failed, and the node has not been heard on it since
    adrift: false,
    // The number of the node's last Play, Pause or Stop this tab has come to: each
    // is told on the channel and in the answers until an event here says so; and
    // of the Pause among them that stands (0: none)
    took: 0,
    heldBy: 0,
    // This tab's count of events as the person last pressed Pause or Play in it,
    // newer than the word an answer to an event before that brings; as their Pause
    // that stands was pressed (0: none), and as a Stop last took hold: such an
    // answer starts nothing over them
    pressedAt: 0,
    pausedAt: 0,
    stoppedAt: 0,
    unlocked: false,
    ctrl: null,
    audio: null,
    pendingPlay: false,
    playingNow: false,
    // Local queue tail (signed URLs + metadata) shipped with every load
    // directive. Mobile browsers freeze background tabs — SSE is dead while
    // the screen is off — so the NEXT track must start locally inside the
    // `ended` handler, from this list, and the backend is only notified.
    playlist: [],
    // The id of a start that waits at the node, or 0: the track here plays out
    // and nothing of the list follows it — its end goes to the node, which
    // starts that one next
    waits: 0,
    // The slot this tab left by its own list, until the node has heard so
    left: null,
    // The element holds the address of a stream still to come and has not begun
    // it: {at}, the second it begins at. The node answers that request when the
    // stream lands, so it begins by itself, whatever has become of the channel
    coming: null,
    // The person's word in this tab (pause, play, seek) its next event tells;
    // and whether they paused it here, with no newer word of the node's since
    word: null,
    halted: false,
    queueIndex: null,
    currentMediaId: null,
    epoch: null,
    // The count of this tab's events: two in flight apply in the order they
    // were made, whichever lands first (as meterInterest's wishes). From the
    // clock, so a page loaded again counts on from the one before it
    seq: Date.now(),
    // Blob insurance (queue_index → {u: objectURL, id: media identity};
    // current + lookahead). Entries are validated by media id — queue
    // indexes shift on replace/reorder, and a stale blob must never
    // impersonate a different track.
    // A dozing phone parks the tab's network the moment no media is
    // actively streaming (measured live: event POSTs flow ~1/s during
    // streaming playback and park within seconds of blob-only playback).
    // So playback always STREAMS — the network-active media session is
    // what keeps the doze latch away — while fully fetched blobs stand by
    // for an instant same-position swap whenever the stream starves.
    blobs: new Map(),
    fetching: new Map(),   // queue_index → AbortController
    // True once the stream demonstrably starved (doze latch closed). While
    // parked AND hidden, boundaries go blob-first — deterministic audio
    // with no reliance on timers a frozen tab may never fire. Any
    // completed response (fetch, event POST, visibility return) unparks.
    networkParked: false,
    _watchdog: null,

    get active() { return !!this.ctrl; },

    // `claims`: a person's pick of this tab, said with the first try of its
    // channel alone: any other comes back to an output it held, and takes it
    // from no tab that holds it since (browser_backend.attach_tab)
    attach({ claims = false } = {}) {
      if (this.ctrl) {
        if (!claims) return;
        this.ctrl.abort();
      }
      this.claims = claims;
      this.adrift = false;
      this.tab = sessionStorage.getItem('sautiumBrowserTabId');
      if (!this.tab) {
        this.tab = (crypto.randomUUID && crypto.randomUUID())
          || (Date.now().toString(36) + Math.random().toString(36).slice(2));
        sessionStorage.setItem('sautiumBrowserTabId', this.tab);
      }
      sessionStorage.setItem('sautiumBrowserRenderer', '1');
      if (!this.audio) {
        this.audio = new Audio();
        this.audio.preload = 'auto';
        this._wireAudio();
      }
      this.ctrl = window.sseStream(
        () => '/api/player/browser/channel?' + this._claim(),
        (msg) => {
          this.adrift = false;
          try { this._onDirective(JSON.parse(msg.data)); }
          catch (e) { console.warn('browser renderer directive error:', e); }
        },
        () => { this.adrift = true; },
        // The channel is a claim on the output, not a read: a page's return is
        // no reason to say it again. It reconnects on a drop, and at the
        // node's return.
        { reopenOnWake: false });
    },

    // A person's Play in this tab while its channel is away: their newest word
    // of which tab plays, said as the channel opens again
    playedHere() { if (this.ctrl && this.adrift) this.claims = true; },

    // Where this tab stands by its own element, or null while it holds no
    // track (it renders nothing, or only the unlock clip)
    standing() {
      const a = this.audio;
      if (!this.ctrl || !a || !a.src || this.onSilentClip() || this.queueIndex === null) return null;
      return { index: this.queueIndex, sounds: !a.paused && !a.error, comes: !!this.coming,
               position: this._at() || 0, length: isFinite(a.duration) ? a.duration : 0 };
    },

    _at() { return this.coming ? this.coming.at : this.audio.currentTime; },

    // The channel's address says what the tab holds as it opens: the node —
    // one that restarted under it knew nothing — takes its slot, its second
    // and whether it plays from it, and leaves the element as it is; a tab
    // that holds no track is primed (browser_backend.attach_tab).
    _claim() {
      const said = this.standing()
        ? { event: this._stands(), said: this.halted ? 'pause' : null, waits: this.waits || null,
            ...this._where() } : {};
      const q = new URLSearchParams({ tab: this.tab, volume: Math.round(this.audio.volume * 100), took: this.took });
      if (this.claims) q.set('claims', '1');
      this.claims = false;
      for (const [k, v] of Object.entries(said)) if (v !== null && v !== undefined) q.set(k, v);
      return q;
    },

    // `failed`: what it waited for did not come, and the person has not paused
    // it: the node starts it again, or the next slot that opens
    _stands() {
      const { error, paused } = this.audio;
      if (error) return this.coming && !paused ? 'failed' : 'error';
      return paused ? 'paused' : this.coming ? 'loading' : 'timeupdate';
    },

    // The person's Pause where the sound is: true when this tab was playing.
    // The element's `pause` event tells the node, which drops a start that
    // waits with it, as for a Pause it is sent.
    pauseLocal() {
      if (!this.standing() || this.audio.paused) return false;
      this.word = 'pause';
      this.halted = true;
      this.pausedAt = this.pressedAt = ++this.seq;
      this.audio.pause();
      return true;
    },

    seekLocal(position) {
      if (!this.standing() || this.audio.error) return false;
      this.word = 'seek';
      this._seek(position);
      this._post(this._stands());
      if (window.currentStatus && nodeKnowsNot(window.currentStatus)) paintRendered();
      return true;
    },

    _seek(position) {
      if (this.coming) this.coming.at = position;      // set once the element knows its length (_startCurrent)
      else this.audio.currentTime = position;
    },

    // What the element holds is let go of, or another track given to it
    _anew() {
      this.coming = null;
      this.waits = 0;
      this.left = null;
      this.word = null;
      this.halted = false;
    },

    detach() {
      sessionStorage.removeItem('sautiumBrowserRenderer');
      if (this.ctrl) { this.ctrl.abort(); this.ctrl = null; }
      if (this.audio) {
        this.audio.pause();
        this.audio.removeAttribute('src');
        this.audio.load();
      }
      this.pendingPlay = false;
      this.playingNow = false;
      this.playlist = [];
      this._anew();
      this.queueIndex = null;
      this.currentMediaId = null;
      this.epoch = null;
      clearTimeout(this._watchdog);
      this._clearBlobs();
    },

    onSilentClip() {
      // True while the element holds the unlock clip rather than a track:
      // its play/pause/ended fire like any other media and must not be
      // reported as transport state.
      return !!this.audio && this.audio.src === SILENT_CLIP;
    },

    unlock() {
      // Autoplay policies activate a media element only when play() runs
      // inside a user gesture, and OUR play() lands seconds later over SSE,
      // once the server has finished buffering. The element is usually born
      // in the same gesture that asked for the track (attach()), but the
      // directive that plays it is not — so on a first visit the very first
      // track is refused and the UI shows a pause nobody asked for. Once the
      // user taps play the element is activated for good, which is why this
      // only ever bites the first track of a fresh browser profile.
      //
      // So spend THIS gesture on the silent clip. It stays loaded (45 bytes)
      // until the first real load directive replaces it.
      if (this.unlocked || !this.audio || this.audio.src) return;
      this.audio.src = SILENT_CLIP;
      const p = this.audio.play();
      if (p && p.then) {
        p.then(() => { this.unlocked = true; this.audio.pause(); }, () => {});
      } else {
        this.unlocked = true;
      }
    },

    resumeLocal() {
      // Called inside a real user gesture (play tap) — unlocks autoplay.
      // Returns true only when playback was genuinely handled locally;
      // false falls through to the server path.
      if (!this.audio || !this.audio.src) return false;
      if (this.onSilentClip()) return false;   // only the unlock clip is loaded
      if (this.audio.error) {
        // Dead pipeline (network died mid-stream): a held blob revives it
        // at the same position; without one the server reload is the floor.
        if (!this._swapToBlob({ resume: true })) return false;
      } else if (this.pendingPlay || this.audio.paused) {
        this._tryPlay();
      } else {
        return false;
      }
      this.word = 'play';
      this.halted = false;
      this.pressedAt = ++this.seq;
      this.pausedAt = this.heldBy = 0;
      this.playedHere();
      if (this.coming) {                // no event of the element's comes until it plays
        this._post(this._stands());
        paintRendered();
      }
      return true;
    },

    // Every event carries the rendered slot + directive epoch: the backend
    // resyncs its index from these (a lost `advanced` POST self-heals) and
    // drops events that raced a newer load.
    _where() {
      const a = this.audio;
      return { position: a ? this._at() : null,
               duration: (a && isFinite(a.duration)) ? a.duration : null,
               queue_index: this.queueIndex, media: this.currentMediaId,
               epoch: this.epoch, seq: ++this.seq };
    },

    _post(event) {
      if (!this.tab) return;
      const said = this.word;
      this.word = null;
      const where = this._where();
      fetch('/api/player/browser/event', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tab: this.tab, event, said, took: this.took, ...where }),
      })
        .then((r) => (r.ok ? r.json() : null))
        .then((resp) => {
          if (!resp) return;
          this.networkParked = false;   // a completed response = alive
          // The response is the background-safe downlink (SSE may be dead
          // in a frozen tab): `advanced` returns the refreshed tail —
          // including radio refills — and `ended` past the local tail
          // returns the next load directive.
          if (resp.queue) {
            this._relist(resp);
            this.waits = resp.waits || 0;
            this.left = null;
          }
          if (resp.directive && where.seq > this.stoppedAt) this._answered(resp.directive, where.seq);
          if (resp.n) this.took = Math.max(this.took, resp.n);      // what this tab's own word is newer than
        })
        .catch(() => {});
    },

    // Told on the channel and in an answer both, or late, by a channel that was dead
    // for a while: this tab has come to it, or past it
    _knows(d) { return d.cmd === 'load' ? d.epoch <= this.epoch && this.queueIndex !== null : d.n <= this.took; },

    // What an answer to this tab's event `seq` brings. A load made before a Pause
    // that stands here now is held paused, and the node is told so
    _answered(d, seq) {
      if (this._knows(d) || (d.cmd !== 'load' && seq <= this.pressedAt)) return;
      if (d.cmd !== 'load' || (seq > this.pausedAt && !(d.n < this.heldBy))) { this._onDirective(d); return; }
      const mine = this.halted;
      this._onDirective({ ...d, play: false });
      this.halted = mine;
      if (mine) this.word = 'pause';
      this._post('paused');
    },

    _wireAudio() {
      const a = this.audio;
      const isUnlockClip = () => this.onSilentClip();
      a.addEventListener('playing', () => {
        if (isUnlockClip()) return;
        this.pendingPlay = false;
        this.playingNow = true;
        if (this.coming) {
          this.coming = null;
          this._fetchBlob(this.queueIndex, a.src, this.currentMediaId);      // it has landed: insured as any other
        }
        this._post('playing');
        // An advance of its own is the node's to say, a moment later, with all
        // it knows of the track; where it does not, the next tick paints it
        const told = window.currentStatus && window.currentStatus.track_index === this.queueIndex;
        if (told || linkAway()) paintRendered();
        this._prefetchNext();
      });
      a.addEventListener('pause', () => {
        if (isUnlockClip()) return;
        this.playingNow = false;
        if (a.ended) return;
        this._post(this._stands());
        paintRendered();
      });
      a.addEventListener('ended', () => {
        if (isUnlockClip()) return;
        this.playingNow = false;
        if (!this._advanceLocal()) this._post('ended');
      });
      a.addEventListener('error', () => {
        if (isUnlockClip()) return;
        if (!a.src) return;
        // A parked network killed the streaming src mid-track — the fully
        // fetched blob takes over at the same position instead of dying.
        if (this._swapToBlob()) {
          this.networkParked = true;
          return;
        }
        const stands = this._stands();
        this._post(stands);
        if (stands !== 'failed' || linkAway()) paintRendered();      // the node's answer starts what follows
      });
      const starving = () => {
        if (this._starving() && this._swapToBlob()) this.networkParked = true;
      };
      a.addEventListener('waiting', starving);
      a.addEventListener('stalled', starving);
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState === 'visible') {
          this.networkParked = false;
          this._prefetchNext();   // top the runway back up
        }
      });
      // A freeze ends the element's own request with no event to say so, and a
      // phone away from its network could not tell the node it had failed
      const again = () => this._askAgain();
      window.addEventListener('sautium:wake', again);
      document.addEventListener('resume', again);       // thawed in the pocket: no return of the page yet
      let lastTimeupdate = 0;
      a.addEventListener('timeupdate', () => {
        const now = Date.now();
        // One of an element that has yet to begin is its new source's reset
        if (!a.paused && !this.coming && now - lastTimeupdate >= 1000) {
          lastTimeupdate = now;
          this._post('timeupdate');
          if (window.currentStatus && nodeKnowsNot(window.currentStatus)) paintRendered();
        }
      });
    },

    // The stream that was still to come is asked for anew: nothing of it is lost,
    // and one that has landed meanwhile is there at once
    _askAgain() {
      const a = this.audio;
      if (!this.coming || a.readyState > 0) return;
      if (a.error) this._post(this._stands());
      else this._startCurrent(a.src, !a.paused, this.coming.at, true);
    },

    // -- blob double-buffer ------------------------------------------------

    _heldBlob(index, mediaId) {
      const e = this.blobs.get(index);
      return (e && e.id === mediaId) ? e.u : null;
    },

    _startCurrent(url, play, startPos, coming) {
      const a = this.audio;
      clearTimeout(this._watchdog);
      const held = this._heldBlob(this.queueIndex, this.currentMediaId);
      // Bytes this tab has already are worth no wait (_relist)
      this.coming = coming && !held ? { at: startPos } : null;
      // Foreground: stream-first (instant start, and the download itself
      // nudges the doze away). Hidden: ALWAYS blob-first when held — the
      // doze latch closes silently (on a LAN the whole file lands before
      // any starvation signal, so no flag ever flips), boundary stream
      // fetches park, frozen timers never fire, and the >2s waiting
      // threshold blocks the start-of-track swap: the runway would sit
      // unused. Deterministic local playback is the only background mode
      // that survives without a single working network primitive.
      if (held && (coming || this.networkParked || document.visibilityState === 'hidden')) {
        a.src = held;
      } else {
        a.src = url;
        if (!held && !coming) {
          this._fetchBlob(this.queueIndex, url, this.currentMediaId);
        }
      }
      if (startPos > 0 || coming) {
        // Resume point from a re-prime (page reload mid-track), or the second
        // sought while its stream was to come: seek once the fresh element
        // knows its duration.
        const src = a.src;
        a.addEventListener('loadedmetadata', () => {
          const at = this.coming ? this.coming.at : startPos;
          if (a.src === src && at > 0) a.currentTime = at;
        }, { once: true });
      }
      this._evictBlobs();
      if (play) this._tryPlay();
    },

    _dropBlob(index) {
      const old = this.blobs.get(index);
      if (old) URL.revokeObjectURL(old.u);
      this.blobs.delete(index);
    },

    _fetchBlob(index, url, mediaId, onDone) {
      if (index === null || !url
          || this._heldBlob(index, mediaId) || this.fetching.has(index)) {
        if (onDone) onDone();
        return;
      }
      const ctrl = new AbortController();
      this.fetching.set(index, ctrl);
      fetch(url, { signal: ctrl.signal })
        .then((r) => (r.ok ? r.blob() : null))
        .then((blob) => {
          this.fetching.delete(index);
          if (!blob) { if (onDone) onDone(); return; }
          this.networkParked = false;   // a completed response = alive
          this._dropBlob(index);
          this.blobs.set(index, { u: URL.createObjectURL(blob), id: mediaId });
          this._evictBlobs();
          // The current track may already be starving on its cut-off
          // streaming src — take over the moment the bytes are local.
          if (index === this.queueIndex) {
            const a = this.audio;
            if (a && (a.error || this._starving())) this._swapToBlob();
          }
          if (onDone) onDone();
        })
        .catch(() => {
          this.fetching.delete(index);
          if (onDone) onDone();
        });
    },

    // Starvation: the play intent is live but the stream has nothing to go
    // on (readyState below HAVE_FUTURE_DATA) — outside the routine no-data
    // window at a track start, where a media element reports nothing while
    // it opens its stream. That window is the boundary grace after the
    // last play attempt; currentTime > 2 marks a track that has audibly
    // played past its start. One rule for every probe: `waiting`/`stalled`,
    // the boundary watchdog and a landing blob. The landing-blob probe used
    // to skip the window, so on a fast link the whole file landed before
    // the first frame decoded and its swap paused the track (the phantom
    // proxy serves from RAM — on a LAN the blob lands in ~100 ms).
    _BOUNDARY_GRACE_MS: 2000,
    _playStartedAt: 0,

    _starving() {
      const a = this.audio;
      return !a.paused && !a.ended && a.readyState < 3
        && (a.currentTime > 2
            || Date.now() - this._playStartedAt >= this._BOUNDARY_GRACE_MS);
    },

    _swapToBlob(opts) {
      const a = this.audio;
      const blobUrl = this._heldBlob(this.queueIndex, this.currentMediaId);
      if (!a || !blobUrl || a.src === blobUrl) return false;
      // Read the play intent BEFORE the src change: loading a new resource
      // sets `paused` and aborts a pending play(), so a swap that consulted
      // the element afterwards left the track parked on its blob. A play
      // tap (resumeLocal) is the intent by itself.
      const resume = (opts && opts.resume) || !a.paused || this.pendingPlay;
      const pos = a.currentTime || 0;
      a.src = blobUrl;
      if (pos > 0) {
        a.addEventListener('loadedmetadata', () => {
          if (a.src === blobUrl) a.currentTime = pos;
        }, { once: true });
      }
      if (resume) this._tryPlay();
      return true;
    },

    // The node's list, and where the track held here stands in it (`at`, of
    // the track the node knows here, `holds`): a stream has another name since
    // it landed, and since the node restarted
    _relist(d) {
      this.playlist = d.queue || [];
      if (d.at && d.holds === this.currentMediaId) this.queueIndex = d.at;
      else this._relocate();
      // The bytes held ahead go by the names of now: a node that restarted
      // gives every stream another token, and has to fetch it anew
      const trackOf = (media) => (media[0] === 'q' ? media.slice(1) : media[0] === 'p' ? media.split('.')[1] : null);
      for (const e of this.playlist) {
        const b = this.blobs.get(e.queue_index);
        if (b && e.queue_index !== this.queueIndex && trackOf(b.id) && trackOf(b.id) === trackOf(e.media)) b.id = e.media;
      }
    },

    _relocate() {
      // Queue mutations renumber the slots (removing a track before the
      // playing one shifts everything down) — re-find OUR track in the
      // fresh tail by media identity, closest slot wins.
      if (this.queueIndex === null || !this.currentMediaId) return;
      const at = this.playlist.find((e) => e.queue_index === this.queueIndex);
      if (at && at.media === this.currentMediaId) return;
      let best = null;
      for (const e of this.playlist) {
        if (e.media === this.currentMediaId
            && (best === null
                || Math.abs(e.queue_index - this.queueIndex)
                   < Math.abs(best - this.queueIndex))) {
          best = e.queue_index;
        }
      }
      if (best !== null) this.queueIndex = best;
    },

    _entryAfter(index) {
      if (index === null || !this.playlist.length) return null;
      const i = this.playlist.findIndex((e) => e.queue_index === index);
      return (i >= 0 && this.playlist[i + 1]) || null;
    },

    _nextEntry() { return this._entryAfter(this.queueIndex); },

    // How deep the blob insurance reaches past the current track. Once the
    // doze latch closes, no further fetch leaves the tab — held blobs are
    // the whole remaining runway (measured on a LAN: the streaming src
    // downloads whole in seconds, so "actively streaming" keeps the doze
    // away only briefly; depth 8 ≈ 35-45 min of pocket radio). Blobs are
    // disk-backed in the browser's blob storage, not resident RAM.
    _PREFETCH_AHEAD: 8,

    _lookahead() {
      const ahead = [];
      let idx = this.queueIndex;
      for (let k = 0; k < this._PREFETCH_AHEAD; k++) {
        const nxt = this._entryAfter(idx);
        if (!nxt) break;
        ahead.push(nxt);
        idx = nxt.queue_index;
      }
      return ahead;
    },

    _prefetchNext() {
      // Sequential chain, nearest first — parallel fetches of 8 FLACs
      // would congest the very Wi-Fi link the audible stream rides on.
      // Nothing of a stream still to come: the node says when it is there.
      const targets = this._lookahead().filter(
        (e) => !e.coming && !this._heldBlob(e.queue_index, e.media)
               && !this.fetching.has(e.queue_index));
      const runNext = () => {
        const e = targets.shift();
        if (e) this._fetchBlob(e.queue_index, e.url, e.media, runNext);
      };
      runNext();
      this._evictBlobs();
    },

    _evictBlobs() {
      const keep = new Set([this.queueIndex]);
      for (const e of this._lookahead()) keep.add(e.queue_index);
      for (const [i, e] of [...this.blobs]) {
        if (!keep.has(i) && (!this.audio || this.audio.src !== e.u)) {
          URL.revokeObjectURL(e.u);
          this.blobs.delete(i);
        }
      }
      for (const [i, c] of [...this.fetching]) {
        if (!keep.has(i)) {
          c.abort();
          this.fetching.delete(i);
        }
      }
    },

    _clearBlobs() {
      for (const c of this.fetching.values()) c.abort();
      this.fetching.clear();
      for (const e of this.blobs.values()) URL.revokeObjectURL(e.u);
      this.blobs.clear();
    },

    _onDirective(d) {
      const a = this.audio;
      if (this._knows(d)) return;
      if (d.n) this.took = Math.max(this.took, d.n);
      switch (d.cmd) {
        case 'load':
          this.heldBy = 0;
          if (d.epoch !== undefined) this.epoch = d.epoch;
          this.playlist = d.queue || [];
          this._anew();
          // A name with no token is good within the list it came in alone: a
          // new queue's track of that name is another stream, or none
          for (const [i, b] of [...this.blobs]) if (b.id[0] === 'q' && a.src !== b.u) this._dropBlob(i);
          if (!d.play && d.queue_index !== undefined
              && d.queue_index === this.queueIndex
              && d.media === this.currentMediaId && a.src && !a.error) {
            // Channel reconnect re-prime of the SAME track we already hold
            // (index + media identity — an index alone can point at a
            // different track after a replace) — reloading the src would
            // cut playback / lose the position.
            this._mediaSession(d.meta || {});
            this._prefetchNext();
            break;
          }
          this.queueIndex = (d.queue_index !== undefined) ? d.queue_index : null;
          this.currentMediaId = (d.media !== undefined) ? d.media : null;
          this._startCurrent(d.url, !!d.play, d.position || 0, !!d.coming);
          this._mediaSession(d.meta || {});
          break;
        case 'queue':
          this._relist(d);
          this._prefetchNext();
          break;
        case 'waits':  this.waits = d.id; this.halted = false; break;
        case 'play':   this.halted = false; this.pausedAt = this.heldBy = 0; this._tryPlay(); break;
        case 'pause':  this.heldBy = d.n || 0; a.pause(); break;
        case 'seek':   this._seek(d.position || 0); break;
        case 'volume': a.volume = Math.max(0, Math.min(1, (d.level || 0) / 100)); break;
        case 'stop':
          this.stoppedAt = ++this.seq;
          a.pause();
          a.removeAttribute('src');
          a.load();
          this._anew();
          this.queueIndex = null;
          this.currentMediaId = null;
          this.playingNow = false;
          clearTimeout(this._watchdog);
          this._clearBlobs();
          break;
        case 'released':
          // Another tab took over as the renderer.
          this.detach();
          break;
      }
    },

    _advanceLocal() {
      // Background-safe track advance: swap to the next tail entry right
      // inside the `ended` handler (media playback may continue in a
      // frozen tab; an SSE round-trip may not). The next track normally
      // plays from its prefetched blob — no network at the boundary.
      // Returns false at the true end of the local tail, or while a start
      // waits — the plain `ended` POST lets the backend decide (it may know
      // more of the queue than the shipped tail).
      const next = this.waits ? null : this._nextEntry();
      if (!next) return false;
      if (this.left === null) this.left = this.queueIndex;
      this.queueIndex = next.queue_index;
      this.currentMediaId = (next.media !== undefined) ? next.media : null;
      this._startCurrent(next.url, true, 0, !!next.coming);
      this._mediaSession(next.meta || {});
      this._post('advanced');
      // Bias the prefetch of the track after next into THIS instant: a
      // dozing phone slams the network shut moments after audio goes
      // silent, but requests fired right at the boundary demonstrably
      // slip through. Re-attempted on `playing` anyway (idempotent).
      this._prefetchNext();
      return true;
    },

    _tryPlay() {
      this._playStartedAt = Date.now();
      // Boundary watchdog: the stream produced no data within the grace
      // (timers still fire in the pre-latch window) — fall to the blob.
      clearTimeout(this._watchdog);
      this._watchdog = setTimeout(() => {
        if (this._starving() && this._swapToBlob()) this.networkParked = true;
      }, this._BOUNDARY_GRACE_MS);
      const p = this.audio.play();
      if (p && p.catch) {
        p.catch((err) => {
          // Interrupted by a newer load or a pause: whichever did that owns
          // the state now (a load with play intent calls play() again, a
          // pause fires `pause`). Anything else is the autoplay policy
          // rejecting a directive outside a user gesture — the next play
          // tap goes through resumeLocal (gesture context).
          // A source that does not open (NotSupportedError) says so itself, by
          // the element's `error`.
          if (err && ['AbortError', 'NotSupportedError'].includes(err.name)) return;
          this.pendingPlay = true;
          this._post('paused');
        });
      }
    },

    _mediaSession(meta) {
      if (!('mediaSession' in navigator)) return;
      // A file by its own address, what it wears as the track starts: the
      // list the tab goes on by may be hours old. The browser and the OS's
      // media controls fetch it themselves, an outside cover through the node
      // like every other
      const file = meta.media_file_id != null;
      const src = window.coverUrl(file ? { media_file_id: meta.media_file_id } : meta);
      const artwork = !src ? [] : [file || meta.cover_id ? { src, sizes: '500x500', type: 'image/webp' } : { src }];
      navigator.mediaSession.metadata = new MediaMetadata({
        title: meta.title || '',
        artist: meta.artist || '',
        album: meta.album || '',
        artwork,
      });
      navigator.mediaSession.setActionHandler('play', () => {
        // Same rule as togglePlayPause: a successful local resume must not
        // be followed by /play — a stopped backend answers that with a
        // from-zero reload.
        if (!shownHere() || !this.resumeLocal()) playerCmd('play');
      });
      navigator.mediaSession.setActionHandler('pause', () => playerCmd('pause'));
      navigator.mediaSession.setActionHandler('previoustrack', () => playerCmd('previous'));
      this._nextOff = undefined;
      this.nextAt(window.currentStatus);
    },

    // The lock screen's and the headphones' Next as the page's (app-shell's
    // Now Playing and mini-player): none where the queue ends — the status's
    // `at_end`, the output's own judgement (B-464); a control with no
    // handler is hidden — and back with the first status that has a track
    // after this one. Previous stays: on the first track it restarts it.
    nextAt(status) {
      if (!('mediaSession' in navigator)) return;
      const off = !!(status && status.at_end);
      if (off === this._nextOff) return;
      this._nextOff = off;
      navigator.mediaSession.setActionHandler('nexttrack', off ? null : () => playerCmd('next'));
    },
  };

  let _playTrackInFlight = false;
  async function playTrack(mediaFileId) {
    if (_playTrackInFlight) return;      // a replace-queue in flight; rows latch too
    _playTrackInFlight = true;
    maybeClaimRenderer();
    try {
      const resp = await fetch('/api/player/play-track', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ track_id: mediaFileId }),
      }).catch(() => null);
      // No client-side refetch on success — the backend bumps
      // playlist_version on the next SSE tick and processStatusEvent
      // awaits fetchPlaylist() before notifying subscribers.
      if (!resp || !resp.ok) await window.reportPlaybackResult(resp);
    } finally { _playTrackInFlight = false; }
  }

  // --- Public API ------------------------------------------------------
  window.playerCmd = playerCmd;
  window.playerSeek = playerSeek;
  window.playTrack = playTrack;
  window.togglePlayPause = togglePlayPause;
  // Every play-intent gesture in the UI must claim the orphaned browser
  // output (the tap doubles as the autoplay unlock) — screens call this
  // before their play-ish fetches (sessions, albums, radio, jump).
  window.maybeClaimRenderer = maybeClaimRenderer;
  window.browserRenderer = browserRenderer;
  window.fetchPlaylist = fetchPlaylist;
  // The HQPlayer screen opens and closes the peak meter; visibility is
  // handled here, once.
  window.meterWanted = (on) => {
    on = !!on;
    if (meterInterest.wanted === on) return;
    meterInterest.wanted = on;
    if (document.visibilityState === 'visible') meterInterest.send(on);
  };
  // Retry after the meter said its port is unavailable: the same wish,
  // newer — the server takes it as a fresh reason to connect.
  window.meterRetry = () => meterInterest.restate();
  document.addEventListener('visibilitychange', () => {
    if (!meterInterest.wanted) return;
    // keepalive: a page being frozen still gets its 'off' out
    meterInterest.send(document.visibilityState === 'visible', true);
  });
  window.addEventListener('pagehide', () => {
    if (meterInterest.wanted) meterInterest.send(false, true);
  });

  // --- Boot ------------------------------------------------------------
  function init() {
    connectEventsSSE();
    fetchPlaylist();
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  window.addEventListener('beforeunload', () => {
    if (_sseSource) _sseSource.abort();
  });
})();
