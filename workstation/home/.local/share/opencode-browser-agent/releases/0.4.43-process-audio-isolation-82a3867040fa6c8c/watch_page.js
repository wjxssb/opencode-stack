// tier1-browser watch, the page side (0.4.5; stills 0.4.7). Installed once per document through BrowserSkill's evaluate (CDP, the
// page's main world; a page's CSP does not apply) and driven by short calls from server.py:
//   hold(target)            pick the <video>, remember its state (position, play, mute, volume, speed), mute it
//   start(kind, args)       run a job in the page: frames (a contact sheet or a change scan), stills (exact frames
//                           at the video's own size, one JPEG each: the pictures an answer shows; 0.4.7, from the
//                           2026-10-24 audit "summarize this video with specific pictures", where only contact
//                           sheets of small cells existed), subtitles (the site's own, e.g. Bilibili's), audio (the
//                           page's own media file, else a recording of this element's sound while it plays);
//                           returns at once with a job id
//   status(id) / nudge(id) / stop(id) / take(id, which, offset, size) / drop(id)
//   release()               position, mute, volume and speed as they were before hold; always left paused (0.4.6:
//                           a site's autoplay resumed after watch kept playing aloud in the user's window once the
//                           lease returned the tab, 2026-10-24)
// Model input never reaches this code as source: server.py passes arguments as JSON data.
// The frame sampler and change detection are the browser_watch ones (visual plugin src/browser/watch.js, 2026-10-17/18
// audits): seek the element, draw each frame into ONE time-labelled sheet, measure frame-to-frame change.
// Sound (2026-10-24, measured in the user's Chrome 152 on Bilibili): a muted element's captureStream() still carries
// its sound (-21.5 dBFS RMS over 5 s), so a recording takes only this element's sound, never another tab's, and plays
// nothing on the user's speakers.
(() => {
  const VERSION = '0.4.8-silent-release';
  if (window.__t1w && window.__t1w.version === VERSION) return {installed: false, version: VERSION};
  const MAX_FRAMES = 36, SHEET_WIDTH = 1568, SCAN_RATE = 4, FILE_MAX = 100 * 1024 * 1024;
  const STILLS_MAX = 8, STILL_WIDTH = 1920, STILL_QUALITY = 0.9;
  const jobs = new Map();
  let held = null;
  const silenced = new WeakSet();
  const pause = (ms) => new Promise((ok) => setTimeout(ok, ms));
  const label = (t) => { const m = Math.floor(t / 60), s = (t - m * 60).toFixed(1).padStart(4, '0'); return m + ':' + s; };
  const b64 = (bytes) => { let s = ''; for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000)); return btoa(s); };
  const area = (n) => { const r = n.getBoundingClientRect(); return Math.max(0, r.width) * Math.max(0, r.height); };

  function pick(target) {
    if (target) { try { return document.querySelector(target); } catch (e) { return null; } }
    const vs = [...document.querySelectorAll('video')];
    return vs.sort((a, b) => area(b) - area(a))[0] || null;   // a page's main player is its largest video
  }

  // What the page shows instead of a <video> in this document: a player in a frame, or a canvas.
  function elsewhere() {
    const big = (n) => { const r = n.getBoundingClientRect(); return r.width >= 200 && r.height >= 112; };
    const hostOf = (src) => { try { return new URL(src, location.href).host; } catch (e) { return ''; } };
    return {frames: [...document.querySelectorAll('iframe')].filter(big).slice(0, 5).map((f) => hostOf(f.src)),
            canvases: [...document.querySelectorAll('canvas')].filter(big).length};
  }

  function describe(el) {
    const src = el.currentSrc || '';
    let audio = el.mozHasAudio ?? (el.audioTracks ? el.audioTracks.length > 0 : null);
    if (audio === null && el.webkitAudioDecodedByteCount !== undefined && el.readyState >= 2) audio = el.webkitAudioDecodedByteCount > 0 || null;
    return {duration: el.duration, live: el.duration === Infinity, size: [el.videoWidth, el.videoHeight],
            source: src.startsWith('blob:') ? 'media-source' : src ? 'file' : 'none', ready: el.readyState, audio,
            seekable: el.seekable && el.seekable.length > 0, position: el.currentTime,
            lang: (document.documentElement.lang || '').toLowerCase()};
  }

  // A seek has landed when the element says so ('seeked'); while it still fetches (its buffered end moves), keep
  // waiting; a seek with no seeked event and no data for 4 s is reported as not landed instead of waiting forever.
  function seek(el, t) {
    return new Promise((ok) => {
      let settled = false, lastEnd = -1, quiet = 0;
      const done = (v) => { if (!settled) { settled = true; clearInterval(timer); ok(v); } };
      el.addEventListener('seeked', () => done(true), {once: true});
      el.currentTime = t;
      const timer = setInterval(() => {
        const end = el.buffered.length ? el.buffered.end(el.buffered.length - 1) : 0;
        if (end !== lastEnd) { lastEnd = end; quiet = 0; } else quiet += 250;
        if (!el.seeking && Math.abs(el.currentTime - t) < 0.5) done(true);
        else if (quiet >= 4000) done(false);
      }, 250);
    });
  }

  function windowOf(el, args) {
    const duration = el.duration;
    const from = Math.max(0, (args.startMs ?? 0) / 1000);
    const to = Math.min(duration, args.endMs == null ? duration : args.endMs / 1000);
    return [from, to];
  }

  // ---------------------------------------------------------------- frames: a contact sheet, or a change scan
  async function frames(job) {
    const el = job.el, {count: wanted = null, scan = false} = job.args;
    if (el.readyState < 1) await new Promise((ok) => { el.addEventListener('loadedmetadata', ok, {once: true}); setTimeout(ok, 5000); });
    const duration = el.duration;
    if (!Number.isFinite(duration) || duration <= 0) throw Object.assign(new Error('NO_DURATION'), {code: 'NO_DURATION', live: duration === Infinity});
    const [from, to] = windowOf(el, job.args);
    if (!(to > from)) throw Object.assign(new Error('EMPTY_WINDOW'), {code: 'EMPTY_WINDOW', duration});
    const span = to - from;
    const count = scan ? Math.max(8, Math.min(240, wanted ?? Math.ceil(span * SCAN_RATE)))
      : Math.max(2, Math.min(MAX_FRAMES, wanted ?? (span <= 30 ? 12 : span <= 300 ? 16 : 24)));
    job.total = count;
    const times = Array.from({length: count}, (_, i) => from + (i + 0.5) * span / count);
    el.pause();
    const cues = [];
    for (const track of el.textTracks) {
      if (!['subtitles', 'captions', 'descriptions', 'chapters'].includes(track.kind)) continue;
      const before = track.mode; if (track.mode === 'disabled') track.mode = 'hidden';
      await pause(300);
      for (const cue of track.cues ?? []) if (cue.endTime >= from && cue.startTime <= to && cues.length < 400)
        cues.push({start: +cue.startTime.toFixed(2), end: +cue.endTime.toFixed(2), kind: track.kind, lang: track.language || '', text: String(cue.text ?? '').slice(0, 300)});
      track.mode = before;
    }
    const cols = count <= 12 ? 4 : 6, cellW = Math.floor(SHEET_WIDTH / cols);
    const aspect = (el.videoHeight || 9) / (el.videoWidth || 16), cellH = Math.round(cellW * aspect);
    const rows = Math.ceil(count / cols), band = 20;
    const sheet = document.createElement('canvas'); sheet.width = cols * cellW; sheet.height = rows * (cellH + band);
    const g = sheet.getContext('2d'), probe = document.createElement('canvas');
    const GX = 16, GY = Math.max(4, Math.min(16, Math.round(16 * aspect))), PW = scan ? GX * 8 : 32, PH = scan ? GY * 8 : 18;
    probe.width = PW; probe.height = PH;
    const pg = probe.getContext('2d', {willReadFrequently: true});
    const thumbs = [], changes = [], sampled = [];
    let previous = null, tainted = false;
    const seekable = el.seekable && el.seekable.length > 0 && el.seekable.end(el.seekable.length - 1) >= to - 0.5;
    const captureAt = (i, landed) => {
      if (!scan) {
        const x = (i % cols) * cellW, y = Math.floor(i / cols) * (cellH + band);
        g.fillStyle = '#111'; g.fillRect(x, y, cellW, band); g.fillStyle = '#fff'; g.font = '14px sans-serif'; g.fillText(label(el.currentTime), x + 6, y + 15);
        g.drawImage(el, x, y + band, cellW, cellH);
      }
      sampled.push({t: +el.currentTime.toFixed(3), seeked: landed});
      try {
        pg.drawImage(el, 0, 0, PW, PH); const px = pg.getImageData(0, 0, PW, PH).data;
        if (previous) {
          let sum = 0; for (let k = 0; k < px.length; k += 4) sum += Math.abs(px[k] - previous[k]) + Math.abs(px[k + 1] - previous[k + 1]) + Math.abs(px[k + 2] - previous[k + 2]);
          changes.push({from: sampled[i - 1].t, to: sampled[i].t, change: +(sum / (PW * PH * 3 * 255)).toFixed(4)});
        }
        if (scan) thumbs.push(px);
        previous = px;
      } catch (e) { tainted = true; }
      job.done = i + 1;
    };
    if (seekable) {
      for (let i = 0; i < times.length && !job.stopRequested; i++) captureAt(i, await seek(el, times[i]));
    } else {
      // A source that cannot seek (no range support, some streams): play it through muted at speed and take each
      // time as it passes.
      el.muted = true; el.playbackRate = Math.min(16, Math.max(1, span / 8));
      if (el.currentTime > from + 0.05) await seek(el, from);
      await el.play().catch(() => {});
      for (let i = 0; i < times.length && !job.stopRequested; i++) {
        while (el.currentTime < times[i] && !el.ended && !job.stopRequested) await pause(15);
        el.pause(); captureAt(i, el.currentTime >= times[i] - 0.5); await el.play().catch(() => {});
      }
      el.pause();
    }
    let sheetData = null;
    if (!scan) { try { sheetData = sheet.toDataURL('image/jpeg', 0.85); } catch (e) { tainted = true; } }
    if (sheetData) job.payload.sheet = sheetData.slice(sheetData.indexOf(',') + 1);
    job.result = {duration, window: [from, to], size: [el.videoWidth, el.videoHeight], samples: sampled, cols,
      cell: [cellW, cellH], changes: scan ? changes : changes.slice().sort((a, b) => b.change - a.change).slice(0, 6),
      cues, tainted, mode: seekable ? 'seek' : 'play-through', scan, grid: [GX, GY],
      steps: scan && !tainted ? detectSteps(thumbs, GX, GY, 3) : null};
  }

  // ---------------------------------------------------------------- stills: exact frames, one picture each
  // After a seek lands, wait for the element to present the frame of the new position (requestVideoFrameCallback;
  // a short pause where it is missing or never fires, e.g. the frame was presented before we asked).
  const presented = (el) => new Promise((ok) => {
    let done = false; const finish = () => { if (!done) { done = true; ok(); } };
    if (el.requestVideoFrameCallback) el.requestVideoFrameCallback(finish);
    setTimeout(finish, el.requestVideoFrameCallback ? 600 : 150);
  });
  async function stills(job) {
    const el = job.el;
    if (el.readyState < 1) await new Promise((ok) => { el.addEventListener('loadedmetadata', ok, {once: true}); setTimeout(ok, 5000); });
    const duration = el.duration;
    if (!Number.isFinite(duration) || duration <= 0) throw Object.assign(new Error('NO_DURATION'), {code: 'NO_DURATION', live: duration === Infinity});
    const times = (job.args.times || []).slice(0, STILLS_MAX).map((t) => Math.max(0, Math.min(duration - 0.05, +t)));
    if (!times.length) throw Object.assign(new Error('EMPTY_WINDOW'), {code: 'EMPTY_WINDOW', duration});
    const vw = el.videoWidth || 1280, vh = el.videoHeight || 720, scale = Math.min(1, (job.args.maxWidth || STILL_WIDTH) / vw);
    const canvas = document.createElement('canvas'); canvas.width = Math.round(vw * scale); canvas.height = Math.round(vh * scale);
    const g = canvas.getContext('2d');
    job.total = times.length; el.pause();
    const taken = [];
    for (let i = 0; i < times.length && !job.stopRequested; i++) {
      const landed = Math.abs(el.currentTime - times[i]) < 0.04 || await seek(el, times[i]);
      await presented(el);
      g.drawImage(el, 0, 0, canvas.width, canvas.height);
      let data;
      try { data = canvas.toDataURL('image/jpeg', STILL_QUALITY); }
      catch (e) { throw Object.assign(new Error('TAINTED'), {code: 'TAINTED'}); }  // cross-origin pixels
      job.payload['still' + i] = data.slice(data.indexOf(',') + 1);
      taken.push({t: +el.currentTime.toFixed(3), asked: +times[i].toFixed(3), landed: !!landed});
      job.done = i + 1;
    }
    job.result = {duration, size: [el.videoWidth, el.videoHeight], picture: [canvas.width, canvas.height], stills: taken};
  }

  // ---------------------------------------------------------------- subtitles the site keeps outside <track>
  async function subtitles(job) {
    const out = {source: null, tracks: [], login: null, note: null};
    if (/(^|\.)bilibili\.com$/.test(location.hostname) && window.__INITIAL_STATE__) {
      out.source = 'bilibili';
      const st = window.__INITIAL_STATE__, vd = st.videoData || {}, pages = vd.pages || [];
      const aid = vd.aid, cid = (pages[(st.p || 1) - 1] || {}).cid || vd.cid;
      try { out.login = !!(((await (await fetch('https://api.bilibili.com/x/web-interface/nav', {credentials: 'include'})).json()).data || {}).isLogin); } catch (e) {}
      // x/player/wbi/v2: the player's own call. The older x/player/v2 answers with ANOTHER video's subtitle at times
      // (2026-10-24, BV1kbnh6jEWB): a track counts only when its file path carries this video's aid and cid.
      const p = await (await fetch(`https://api.bilibili.com/x/player/wbi/v2?aid=${aid}&cid=${cid}`, {credentials: 'include'})).json();
      let mismatched = 0;
      for (const s of (((p.data || {}).subtitle || {}).subtitles || [])) {
        if (!s.subtitle_url) continue;
        const url = s.subtitle_url.startsWith('//') ? 'https:' + s.subtitle_url : s.subtitle_url;
        if (!new URL(url).pathname.includes(String(aid) + String(cid))) { mismatched++; continue; }
        const body = ((await (await fetch(url)).json()).body || []);
        out.tracks.push({lang: s.lan, label: s.lan_doc, ai: String(s.lan).startsWith('ai-'),
                         cues: body.map((c) => ({start: +(+c.from).toFixed(2), end: +(+c.to).toFixed(2), text: String(c.content ?? '').slice(0, 300)}))});
      }
      if (mismatched) out.note = `${mismatched} subtitle file(s) the site listed belong to another video and were left out`;
      if (!out.tracks.length && out.login === false) out.note = 'Bilibili shows its subtitles (AI subtitles included) only to a signed-in viewer';
    }
    job.result = out;
  }

  // ---------------------------------------------------------------- sound
  async function body(res, job) {
    if (!res.body) return new Uint8Array(await res.arrayBuffer());
    const reader = res.body.getReader(), parts = [];
    let n = 0;
    for (;;) {
      const {done, value} = await reader.read();
      if (done) break;
      parts.push(value); n += value.length; job.bytes = n;
      if (n > FILE_MAX || job.stopRequested) { reader.cancel(); return null; }
    }
    const out = new Uint8Array(n);
    let at = 0; for (const p of parts) { out.set(p, at); at += p.length; }
    return out;
  }

  async function pageFile(el, job) {
    // Bilibili plays DASH: video and audio are separate files; its smallest audio track (~64 kbit/s AAC) is the
    // sound of the whole video in one fetch, from this page with its own referrer (2026-10-24: 7.7 MB, 2 s).
    if (/(^|\.)bilibili\.com$/.test(location.hostname) && window.__playinfo__ && window.__INITIAL_STATE__) {
      const st = window.__INITIAL_STATE__, vd = st.videoData || {}, pages = vd.pages || [];
      const cid = String((pages[(st.p || 1) - 1] || {}).cid || vd.cid || '');
      const list = [...((((window.__playinfo__.data || {}).dash) || {}).audio || [])].sort((a, b) => a.bandwidth - b.bandwidth);
      // __playinfo__ is the first video's: after an in-site navigation it may describe another one (cid check).
      const track = list.find((a) => cid && String(a.baseUrl || a.base_url || '').includes(cid));
      if (track) {
        const res = await fetch(track.baseUrl || track.base_url);
        const bytes = res.ok ? await body(res, job) : null;
        if (bytes) return {method: 'bilibili-audio-track', mime: track.mimeType || track.mime_type || 'audio/mp4', bytes};
      }
    }
    const src = el.currentSrc || '';
    if (/^https?:/.test(src)) {
      try {
        const res = await fetch(src);
        const length = Number(res.headers.get('content-length') || 0);
        if (res.ok && (!length || length <= FILE_MAX)) {
          const bytes = await body(res, job);
          if (bytes) return {method: 'page-media-file', mime: res.headers.get('content-type') || '', bytes};
        } else if (res.body) res.body.cancel();
      } catch (e) { /* cross-origin without CORS: record instead */ }
    }
    return null;
  }

  async function audio(job) {
    const el = job.el, {mode = 'auto', speed = 1} = job.args;
    if (mode !== 'capture') {
      job.phase = 'fetch';
      const file = await pageFile(el, job);
      if (file) {
        job.payload.audio = b64(file.bytes);
        job.result = {method: file.method, mime: file.mime, bytes: file.bytes.length, window: null, speed: 1};
        return;
      }
      if (mode === 'file') { job.result = {method: null}; return; }   // levels only: no real-time recording
    }
    // Record this element's own sound while it plays: muted for the user, the capture still carries it.
    const live = el.duration === Infinity;
    let [from, to] = live ? [el.currentTime, el.currentTime + ((job.args.endMs ?? 60000) - (job.args.startMs ?? 0)) / 1000] : windowOf(el, job.args);
    if (!live && !(to > from)) throw Object.assign(new Error('EMPTY_WINDOW'), {code: 'EMPTY_WINDOW', duration: el.duration});
    let stream;
    try { stream = el.captureStream ? el.captureStream() : null; } catch (e) { throw Object.assign(new Error('CAPTURE_REFUSED'), {code: 'CAPTURE_REFUSED', detail: String(e).slice(0, 160)}); }
    const tracks = stream ? stream.getAudioTracks() : [];
    if (!tracks.length) throw Object.assign(new Error('NO_AUDIO_TRACK'), {code: 'NO_AUDIO_TRACK'});
    const mime = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus'].find((m) => MediaRecorder.isTypeSupported(m)) || '';
    el.muted = true;
    el.playbackRate = Math.max(0.5, Math.min(2, speed));
    if (!live && Math.abs(el.currentTime - from) > 0.3) await seek(el, from);
    const rec = new MediaRecorder(new MediaStream(tracks), mime ? {mimeType: mime, audioBitsPerSecond: 48000} : {});
    const parts = [];
    job.bytes = 0;
    job.recordWindow = [from, to];
    rec.ondataavailable = (e) => { if (e.data && e.data.size) { parts.push(e.data); job.bytes += e.data.size; } };
    const stopped = new Promise((ok) => { rec.onstop = ok; });
    const begin = el.currentTime;
    rec.start(1000);
    try { await el.play(); } catch (e) { rec.stop(); await stopped; throw Object.assign(new Error('PLAY_REFUSED'), {code: 'PLAY_REFUSED', detail: String(e).slice(0, 160)}); }
    job.phase = 'record';
    while (!job.stopRequested && !el.ended && el.currentTime < to) await pause(250);
    const end = el.currentTime;
    job.finishing = true;
    el.pause(); rec.stop(); await stopped;
    const blob = new Blob(parts, {type: mime || 'audio/webm'});
    job.payload.audio = b64(new Uint8Array(await blob.arrayBuffer()));
    job.result = {method: 'tab-capture', mime: blob.type, bytes: blob.size, window: [begin, end], speed: el.playbackRate,
                  ended: el.ended, stopped: !!job.stopRequested, live};
  }

  // ---------------------------------------------------------------- the same change detection as browser_watch
  function detectSteps(frames, gx, gy, K) {
    const P = 8, W = gx * P, n = frames.length, cells = gx * gy;
    const cellDiff = (a, b) => {
      const out = new Float64Array(cells);
      for (let y = 0; y < gy * P; y++) for (let x = 0; x < W; x++) {
        const k = (y * W + x) * 4;
        out[Math.floor(y / P) * gx + Math.floor(x / P)] += Math.abs(a[k] - b[k]) + Math.abs(a[k + 1] - b[k + 1]) + Math.abs(a[k + 2] - b[k + 2]);
      }
      for (let c = 0; c < cells; c++) out[c] /= P * P * 3;
      return out;
    };
    if (n < 2 * K) return {events: [], threshold: null};
    const next = [];
    for (let j = 0; j + 1 < n; j++) next.push(cellDiff(frames[j], frames[j + 1]));
    const found = [];
    for (let i = K; i <= n - K; i++) {
      const far = cellDiff(frames[i - K], frames[i + K - 1]);
      const hit = []; let strength = 0;
      for (let c = 0; c < cells; c++) {
        let noise = 0;
        for (let j = i - K; j <= i - 2; j++) noise = Math.max(noise, next[j][c]);
        for (let j = i; j <= i + K - 2; j++) noise = Math.max(noise, next[j][c]);
        const jump = Math.min(next[i - 1][c], far[c]);
        if (jump >= 6 && jump >= 3 * (noise + 1.5)) { hit.push(c); strength += jump; }
      }
      if (hit.length) found.push({i, cells: hit, strength});
    }
    const middle = (v) => { const s = [...v].sort((a, b) => a - b); return s[Math.floor(s.length / 2)] ?? 0; };
    let threshold = 6;
    if (found.length > 0.15 * (n - 2 * K + 1)) {
      const m = middle(found.map((f) => f.strength)), spread = middle(found.map((f) => Math.abs(f.strength - m)));
      threshold = Math.max(threshold, m + 4 * Math.max(spread, 3));
    }
    const events = [];
    for (const f of found) {
      if (f.strength < threshold) continue;
      const last = events[events.length - 1];
      if (last && f.i === last.end + 1 && f.cells.some((c) => last.cells.includes(c))) {
        last.end = f.i; last.strength = Math.max(last.strength, f.strength);
        for (const c of f.cells) if (!last.cells.includes(c)) last.cells.push(c);
      } else events.push({i: f.i, end: f.i, cells: [...f.cells], strength: f.strength});
    }
    // A pair is the same place changing back: the shared cells are most of both events (a large change that merely
    // covers a small one is not its undoing), and each event belongs to at most one pair. Both events keep the shared
    // cells that did go back (pair); their other cells changed at the same moment but were not undone (a label that
    // steps on while a box comes and goes is in both events, but never back).
    for (let a = 0; a < events.length; a++) {
      const first = events[a];
      if (first.restores != null) continue;
      for (let b = a + 1; b < events.length; b++) {
        const later = events[b], shared = first.cells.filter((c) => later.cells.includes(c));
        if (later.restores != null || shared.length < Math.max(1, first.cells.length / 2, later.cells.length / 2)) continue;
        const change = cellDiff(frames[first.end], frames[first.i - 1]), back = cellDiff(frames[later.end], frames[first.i - 1]);
        const sum = (d) => shared.reduce((t, c) => t + d[c], 0);
        if (sum(back) <= 0.35 * sum(change)) {
          first.gone = b; later.restores = a;
          first.pair = later.pair = shared.filter((c) => back[c] <= 0.35 * change[c]);
        }
        break;
      }
    }
    return {events: events.map((e) => ({i: e.i, end: e.end, cells: e.cells, strength: Math.round(e.strength), gone: e.gone ?? null, restores: e.restores ?? null, pair: e.pair ?? null})), threshold: Math.round(threshold)};
  }

  // Play the window muted at normal speed while the tab itself is recorded (a cross-origin video: its pixels and sound
  // cannot be read from the page, the recording of the tab can show them).
  async function play(job) {
    const el = job.el, live = el.duration === Infinity;
    const [from, to] = live ? [el.currentTime, Infinity] : windowOf(job.el, job.args);
    el.muted = true; el.playbackRate = 1;
    if (!live && Math.abs(el.currentTime - from) > 0.3) await seek(el, from);
    try { await el.play(); } catch (e) { throw Object.assign(new Error('PLAY_REFUSED'), {code: 'PLAY_REFUSED', detail: String(e).slice(0, 160)}); }
    job.phase = 'play'; job.recordWindow = [from, to];
    while (!job.stopRequested && !el.ended && el.currentTime < to) await pause(250);
    job.finishing = true; el.pause();
    job.result = {window: [from, el.currentTime], ended: el.ended, stopped: !!job.stopRequested};
  }

  // Site seek/volume handlers and an already-scheduled play() can run AFTER release.
  // Keep this observed element silent for this document; releasing a capture never authorizes audible playback.
  function guard(event) {
    const el = event.currentTarget;
    if (!silenced.has(el)) return;
    if (!el.muted) el.muted = true;
    if ((!held || held.el !== el) && !el.paused) el.pause();
  }
  function keepSilent(el) {
    if (!silenced.has(el)) {
      silenced.add(el);
      for (const name of ['volumechange', 'play', 'playing']) el.addEventListener(name, guard);
    }
    el.muted = true;
  }

  const KINDS = {frames, stills, subtitles, audio, play};
  window.__t1w = {
    version: VERSION,
    hold(target) {
      const el = pick(target);
      if (!el) return {error: 'NO_VIDEO', ...elsewhere()};
      if (el.tagName !== 'VIDEO') return {error: 'NOT_A_VIDEO', tag: el.tagName};
      if (!held || held.el !== el) {
        if (held) { held.el.pause(); keepSilent(held.el); }
        held = {el, saved: {time: el.currentTime, paused: el.paused, muted: el.muted, volume: el.volume, rate: el.playbackRate, defaultRate: el.defaultPlaybackRate}};
        keepSilent(el);
      }
      el.muted = true;   // silent from now on: a site that autoplays with sound (Bilibili) keeps playing otherwise
      el.pause();
      return {video: describe(el), was: {...held.saved}};
    },
    start(kind, args) {
      if (!held) return {error: 'NOT_HELD'};
      const id = Math.random().toString(36).slice(2, 10);
      const job = {id, kind, el: held.el, args: args || {}, state: 'running', phase: kind, done: 0, total: 0, payload: {}, result: null};
      jobs.set(id, job);
      KINDS[kind](job).then(() => { job.state = 'done'; }, (e) => { job.state = 'failed'; job.error = {code: e && e.code || 'PAGE_ERROR', message: String(e && e.message || e).slice(0, 300), live: e && e.live, duration: e && e.duration, detail: e && e.detail}; });
      return {job: id};
    },
    status(id) {
      const job = jobs.get(id);
      if (!job) return {error: 'NO_JOB'};
      const el = job.el;
      return {state: job.state, phase: job.phase, done: job.done, total: job.total, t: +el.currentTime.toFixed(2),
              paused: el.paused, ended: el.ended, muted: el.muted, bytes: job.bytes || 0, error: job.error || null,
              window: job.recordWindow || null, finishing: !!job.finishing,
              result: job.state === 'done' ? job.result : null,
              sizes: Object.fromEntries(Object.entries(job.payload).map(([k, v]) => [k, v.length]))};
    },
    nudge(id) {
      const job = jobs.get(id);
      if (job && job.state === 'running' && ['record', 'play'].includes(job.phase) && !job.finishing && job.el.paused && !job.el.ended) job.el.play().catch(() => {});
      return !!job;
    },
    stop(id) { const job = jobs.get(id); if (job) job.stopRequested = true; return !!job; },
    take(id, which, offset, size) { const job = jobs.get(id); return job && job.payload[which] ? job.payload[which].slice(offset, offset + size) : null; },
    drop(id) { return jobs.delete(id); },
    release() {
      if (!held) return {released: false};
      for (const job of jobs.values()) job.stopRequested = true;
      const {el, saved} = held;
      held = null;
      keepSilent(el);
      el.pause();
      el.currentTime = saved.time; el.volume = saved.volume;
      el.defaultPlaybackRate = saved.defaultRate; el.playbackRate = saved.rate;
      held = null; jobs.clear();
      return {released: true, previous_state: saved,
        restored: {...saved, paused: el.paused, muted: el.muted}, left_paused: el.paused,
        was_playing: !saved.paused, kept_silent: el.muted};
    },
  };
  return {installed: true, version: VERSION};
})()
