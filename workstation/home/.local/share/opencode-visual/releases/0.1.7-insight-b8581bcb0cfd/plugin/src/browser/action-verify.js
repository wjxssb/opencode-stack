// Host-side verification of browser actions run through Playwright MCP (local-browser, playwright).
//
// Playwright MCP 0.0.80 answers most actions with the page URL/title and a link to the post-action accessibility
// snapshot written to a file; the model does not see whether the page changed unless it spends another call. A
// click that "succeeded" on a dead button, a save that showed an error banner and a submit blocked by validation
// all read the same. This hook compares the last page state it saw with the one after the action and appends what
// changed, or that nothing did, to the tool result. Only the URL, the title and the accessibility tree are compared
// (plus dialogs and console errors): pixels drawn on a canvas or video, images and focus are not, so actions whose
// effect can be pixel-only get a "look to see" note instead of a "did not take effect" verdict. The baseline is the
// last page state a browser response carried, stamped with when and by which call it was seen; when a call that
// reports no page state ran since (scroll, evaluate, browser_type, browser_look...), the baseline is stale and no
// "nothing changed" verdict is given. No hidden snapshot is taken before an action: it would rebind the refs the
// model acts with and run before the action's own permission check. Repeating an action that changed nothing at an
// unchanged page gets an explicit no-progress advisory instead of a loop. Tool success is never reported as task
// success. Model-agnostic: plain text, no model call.
import fs from 'node:fs';
import path from 'node:path';

const TOOL = /^(.+)_browser_([a-z_]+)$/;
const ACTIONS = new Set(['click', 'type', 'press_key', 'select_option', 'hover', 'drag', 'fill_form', 'navigate_back',
  'handle_dialog', 'file_upload', 'mouse_click_xy', 'mouse_drag_xy', 'mouse_down', 'mouse_up', 'check', 'uncheck']);
const OBSERVATIONS = new Set(['snapshot', 'navigate', 'tabs', 'wait_for']);
// Effects of these may live only in canvas/video pixels or in focus, which the comparison cannot see. 2026-10-18
// (r5-game): four canvas clicks that scored were each told "did not take visible effect".
const PIXEL_ACTIONS = new Set(['mouse_click_xy', 'mouse_drag_xy', 'mouse_down', 'mouse_up', 'press_key']);
// Calls the pinned MCP declares readOnly or assertion: they leave the page as it was, so the baseline stays fresh.
// Any other browser call (mouse_wheel, evaluate, run_code_unsafe, resize, keydown, ...) may change the page.
const READ_ONLY = new Set(['annotate', 'console_clear', 'console_messages', 'cookie_get', 'cookie_list', 'find',
  'generate_locator', 'get_config', 'hide_highlight', 'highlight', 'localstorage_get', 'localstorage_list', 'network_clear',
  'network_request', 'network_requests', 'pdf_save', 'route_list', 'sessionstorage_get', 'sessionstorage_list',
  'start_recording', 'start_tracing', 'start_video', 'stop_recording', 'stop_tracing', 'stop_video', 'storage_state',
  'take_screenshot', 'video_chapter', 'video_hide_actions', 'video_show_actions', 'verify_element_visible',
  'verify_list_visible', 'verify_text_visible', 'verify_value']);
// mouse_wheel answers only with the code it ran, so each scroll took a look to learn where the page went (2026-10-18
// r4-feed: about 18 calls and 145 s in wheel + look pairs). A static note; the hook makes no native call.
const WHEEL_NOTE = '### Scroll (host check)\nThis scroll reports no page position; browser_look with page_y scrolls and shows the result in one call.';
const LIST_LIMIT = 8;
const LINE_LIMIT = 120;
const SESSIONS_MAX = 256;

const clip = (text) => (text.length <= LINE_LIMIT ? text : `${text.slice(0, LINE_LIMIT - 1)}…`);

/** One snapshot line without its volatile parts: refs, cursor hints, focus marker and indentation. */
export function normalizeLine(line) {
  return line.replace(/\s*\[ref=[^\]]+\]/g, '').replace(/\s*\[cursor=[^\]]+\]/g, '').replace(/\s*\[active\]/g, '').trim();
}

export function parseResponse(text) {
  const field = (name) => (new RegExp(`^- ${name}: (.*)$`, 'm').exec(text) || [])[1];
  const errors = /^- Console: (\d+) errors?/m.exec(text);
  const link = /\[Snapshot\]\(([^)]+)\)/.exec(text);
  const inline = /### Snapshot\n```yaml\n([\s\S]*?)\n```/.exec(text);
  const modal = /### Modal state\n([\s\S]*?)(?:\n###|$)/.exec(text);
  return {
    url: field('Page URL'), title: field('Page Title'), consoleErrors: errors ? Number(errors[1]) : undefined,
    snapshotLink: link?.[1], snapshot: inline?.[1], modal: modal?.[1]?.trim() || undefined,
  };
}

/** The snapshot text a response links to, wherever the MCP server wrote it. */
export function readSnapshot(link, outputDirs = []) {
  if (!link || !/\.ya?ml$/.test(link)) return undefined;
  const candidates = [path.isAbsolute(link) ? link : path.resolve(process.cwd(), link),
    ...outputDirs.map((dir) => path.join(dir, path.basename(link)))];
  for (const file of candidates) {
    try {
      return fs.readFileSync(file, 'utf8');
    } catch {}
  }
  return undefined;
}

export function snapshotDelta(before, after) {
  const count = (text) => {
    const lines = new Map();
    for (const raw of (text || '').split('\n')) {
      const line = normalizeLine(raw);
      if (line && line !== '-') lines.set(line, (lines.get(line) || 0) + 1);
    }
    return lines;
  };
  const a = count(before), b = count(after);
  const added = [], removed = [];
  for (const [line, n] of b) for (let i = (a.get(line) || 0); i < n; i++) added.push(line);
  for (const [line, n] of a) for (let i = (b.get(line) || 0); i < n; i++) removed.push(line);
  return { added, removed };
}

const ago = (previous, now) => (Number.isFinite(previous.at) ? `${Math.max(0, Math.round((now - previous.at) / 1000))} s ago` : 'earlier');
const seenBy = (previous, now) => `${ago(previous, now)} (by ${previous.by ?? 'an earlier call'})`;

/** `previous` is the baseline: the last page state seen, with `at`/`by` (when and from which call) and `stale` (the
 * call that may have changed the page since without reporting its state). `pixel`: the action's effect may be
 * pixel-only (canvas, video, focus). */
export function describeChange(previous, current, action, {pixel = false, now = Date.now()} = {}) {
  const lines = [];
  // Some actions (browser_type) answer without page state; nothing is inferred from its absence.
  const stateless = current.url === undefined && current.snapshot === undefined;
  if (stateless)
    return {nothing: false, comparable: false, stateless: true, text: `### Page change after ${action} (host check)\nThis response carries no page state, so the effect is unverified. Take browser_snapshot (or a screenshot) and check that the change you expect is there before relying on it.`};
  const urlChanged = current.url !== undefined && previous.url !== current.url;
  const titleChanged = current.title !== undefined && previous.title !== current.title;
  if (urlChanged) lines.push(`- URL: ${previous.url ?? '(none)'} → ${current.url ?? '(none)'}`);
  if (titleChanged) lines.push(`- Title: ${previous.title ?? '(none)'} → ${current.title ?? '(none)'}`);
  const modalOpened = Boolean(current.modal) && current.modal !== previous.modal;
  if (modalOpened) lines.push(`- A dialog is open: ${clip(current.modal.replace(/\n/g, ' '))}`);
  const newErrors = (current.consoleErrors ?? 0) - (previous.consoleErrors ?? 0);
  if (newErrors > 0) lines.push(`- ${newErrors} new console error(s)`);
  const comparable = previous.snapshot !== undefined && current.snapshot !== undefined;
  let delta = { added: [], removed: [] };
  if (comparable) {
    delta = snapshotDelta(previous.snapshot, current.snapshot);
    const show = (label, items) => {
      if (!items.length) return;
      lines.push(`- ${label} (${items.length}):`);
      for (const item of items.slice(0, LIST_LIMIT)) lines.push(`  ${clip(item)}`);
      if (items.length > LIST_LIMIT) lines.push(`  … ${items.length - LIST_LIMIT} more`);
    };
    show('Appeared', delta.added);
    show('Disappeared', delta.removed);
  }
  const same = comparable && !urlChanged && !titleChanged && !delta.added.length && !delta.removed.length
    && !modalOpened && newErrors <= 0;
  const stale = previous.stale;
  const unseen = 'Pixels (canvas, video, images) and focus are not compared';
  let verdict;
  if (same && stale)
    verdict = `No difference from the page as last seen ${seenBy(previous, now)}; effect unverified, check the specific outcome. ${stale} ran since without reporting page state and the page may change by itself, so this comparison cannot show whether the action worked${pixel ? `. ${unseen} either` : ''}.`;
  else if (same && pixel)
    verdict = `No change in URL, title or accessibility tree. ${unseen}, so this does not show whether the action worked: look (browser_look / browser_zoom) to see its effect before repeating or changing it.\nBaseline: the page as last seen ${seenBy(previous, now)}.`;
  else if (same)
    verdict = `Nothing changed: same URL, title and accessibility snapshot. The action did not take visible effect (yet). Do not assume it succeeded; check whether the target is disabled, covered, still loading, or needs a different action.\nBaseline: the page as last seen ${seenBy(previous, now)}.`;
  else if (comparable)
    verdict = `Compared with the page as last seen ${seenBy(previous, now)}, refs ignored. Changes below may come from ${stale ? `${action}, from ${stale} (it ran since without reporting page state)` : action} or from the page itself (timers, carousels, live content). A change is not proof the task succeeded; confirm the specific outcome you need.`;
  else
    verdict = 'Not compared: the snapshot before or after the action is unavailable. Take browser_snapshot before concluding.';
  return { nothing: same && !stale, unverified: same && Boolean(stale), comparable, text: [`### Page change after ${action} (host check)\n${verdict}`, ...lines].join('\n') };
}

const signature = (tool, input) => {
  const { element: _ignored, ...rest } = input && typeof input === 'object' ? input : {};
  return `${tool}:${JSON.stringify(rest)}`;
};

/** Attach a note where the model will read it: the content parts (direct calls) and, when the result's output
 * is the response text, that output too: a CodeMode script receives `output`, not the content parts. */
function append(event, text) {
  event.result.content = [...(event.result.content ?? []), {type: 'text', text}];
  if (typeof event.result.output === 'string') event.result.output = `${event.result.output}\n\n${text}`;
}

/** The open URL and the new one differ at most in their #fragment and the new one has one: page.goto then is a
 * same-document navigation (no reload, nothing fetched, in-memory state kept). */
export function sameDocument(before, after) {
  return typeof before === 'string' && typeof after === 'string' && after.includes('#') && before.split('#')[0] === after.split('#')[0];
}

// browser_take_screenshot and browser_pdf_save resolve a given filename against the MCP client's root, the workspace,
// not against --output-dir; and a screenshot with a filename is not attached to the result (Playwright MCP 0.0.80:
// `if (!params.filename) registerImageResult(...)`). 2026-10-18 (r3-settings): a verification screenshot wrote
// settings-after-reload.png into the task directory and needed a second call (read) to be seen.
const REDIRECTED = /^(.+)_browser_(take_screenshot|pdf_save)$/;
const IMAGE_TYPES = {'.png': 'png', '.jpg': 'jpeg', '.jpeg': 'jpeg', '.webp': 'webp'};

/** An execute.before hook that keeps relative screenshot/PDF filenames out of the workspace. The filename is dropped,
 * so the server writes its default name into its own --output-dir (whichever host it runs on) and, for a screenshot,
 * attaches the image; the format the extension asked for is kept as `type`. Absolute filenames are left alone, and
 * so is every tool whose filename is read (browser_run_code, browser_set_storage_state...). The rewritten input is a
 * new object, recorded in `notes` so the execute.after hook (the same object reaches it) can say where the file went. */
export function createScreenshotRedirect() {
  const notes = new WeakMap();
  function before(event) {
    const match = REDIRECTED.exec(String(event?.tool || ''));
    const input = event?.input;
    if (!match || !input || typeof input !== 'object' || Array.isArray(input)) return;
    const requested = input.filename;
    if (typeof requested !== 'string' || !requested || path.isAbsolute(requested)) return;
    const {filename: _dropped, ...next} = input;
    if (match[2] === 'take_screenshot' && next.type === undefined) {
      const type = IMAGE_TYPES[path.extname(requested).toLowerCase()];
      if (type) next.type = type;
    }
    notes.set(next, {requested, kind: match[2]});
    event.input = next;
  }
  return {before, notes};
}

/** Where a redirected file went: the result's file link, located in a known output directory when it is there. */
function writtenTo(text, outputDirs) {
  const link = /\[(?:Screenshot|Page as pdf)[^\]]*\]\(([^)]+)\)/.exec(text)?.[1];
  if (!link) return outputDirs.length ? `${outputDirs[0]} (the browser server's output directory)` : "the browser server's output directory";
  const found = (path.isAbsolute(link) ? [link] : []).concat(outputDirs.map((dir) => path.join(dir, path.basename(link))))
    .find((file) => { try { return fs.statSync(file).isFile(); } catch { return false; } });
  return found ?? `${link} (as the browser server reports it)`;
}

export function createActionVerifier({ outputDirs = ['/tmp/opencode/local-browser'], now: clock = Date.now, redirects } = {}) {
  const pages = new Map(); // `${sessionID}\0${server}` -> last observed page {at, by, stale} and the last action that changed nothing
  const remember = (key, value) => {
    pages.delete(key); pages.set(key, value);
    if (pages.size > SESSIONS_MAX) pages.delete(pages.keys().next().value);
  };
  function verify(event) {
    if (event?.status !== 'completed') return;
    const match = TOOL.exec(String(event.tool || ''));
    if (!match) return;
    const [, server, action] = match;
    const content = Array.isArray(event.result?.content) ? event.result.content : undefined;
    if (!content) return;
    const text = content.filter((item) => item?.type === 'text').map((item) => item.text).join('\n');
    const redirected = event.input && typeof event.input === 'object' ? redirects?.get(event.input) : undefined;
    if (redirected) {
      const where = writtenTo(text, outputDirs);
      append(event, redirected.kind === 'take_screenshot'
        ? `Not saved in the workspace: a relative filename ("${redirected.requested}") would land in the workspace, so the screenshot is written to ${where} instead and the image is attached above. Give an absolute path only when the user asked for the file at a specific place; browser_look shows the page without writing a file.`
        : `Not saved in the workspace: a relative filename ("${redirected.requested}") would land in the workspace, so the PDF is written to ${where} instead. Give an absolute path only when the user asked for the file at a specific place.`);
    }
    // A device-pixel screenshot is not in the coordinate space of browser_mouse_click_xy (CSS pixels). Measured
    // 2026-10-17 at devicePixelRatio 2: a click at the button centre read off the 2560x1600 image missed it.
    if (action === 'take_screenshot' && event.input?.scale === 'device')
      append(event, 'Coordinates: this image is in device pixels. browser_mouse_click_xy and other coordinate tools take CSS pixels, so divide image coordinates by window.devicePixelRatio (read it with browser_evaluate) or take the screenshot with scale "css" before clicking by position. Prefer clicking by snapshot target when one exists.');
    if (READ_ONLY.has(action)) return;
    const now = clock();
    const tool = `browser_${action}`;
    const parsed = parseResponse(text);
    const current = { ...parsed, snapshot: parsed.snapshot ?? readSnapshot(parsed.snapshotLink, outputDirs) };
    const key = `${event.sessionID}\0${server}`;
    const previous = pages.get(key);
    const fresh = { ...current, at: now, by: tool, stale: undefined, unchanged: undefined };
    if (!ACTIONS.has(action) && !OBSERVATIONS.has(action)) {
      if (action === 'mouse_wheel') append(event, WHEEL_NOTE);
      // mouse_wheel, evaluate, run_code_unsafe, resize, keydown...: adopt the page state the response carries;
      // without one the page may have changed unseen, so the baseline is marked stale.
      if (current.snapshot !== undefined) remember(key, fresh);
      else if (previous) remember(key, {...previous, ...(current.url !== undefined && {url: current.url}),
        ...(current.title !== undefined && {title: current.title}), stale: tool, unchanged: undefined});
      return;
    }
    if (!previous) {
      if (current.url !== undefined || current.snapshot !== undefined) remember(key, fresh);
      return;
    }
    if (!ACTIONS.has(action)) {
      // browser_tabs list (or closing another tab) prints no page header when the current page's URL and title are
      // unchanged, and never a snapshot: the remembered page still stands, so it is kept as it was (stale or not).
      if (current.url === undefined && current.snapshot === undefined) return;
      // 2026-10-18 (r3-settings): "reload to verify persistence" by navigating to the same #/settings URL verified
      // nothing; the result read like a normal load.
      // Only a requested URL with a #fragment can be a same-document navigation (HTML spec): a hash-router app
      // rewrites location after a real load, so the URL it ends up at may carry a fragment the request did not.
      if (action === 'navigate' && typeof event.input?.url === 'string' && event.input.url.includes('#')
        && sameDocument(previous.url, current.url))
        append(event, `### Navigation (host check)\n${previous.stale
          ? `Probably the same document: this URL differs from the page last seen ${seenBy(previous, now)} only in its #fragment (or not at all), but ${previous.stale} ran since without reporting page state and the open page may have changed. If it was the same document, the browser did not reload the page; in-memory state was kept and nothing was fetched again.`
          : 'Same document: this URL differs from the page already open only in its #fragment (or not at all), so the browser did not reload the page; in-memory state was kept and nothing was fetched again.'} To check that something persists, reload for real: browser_evaluate({function: "() => location.reload()"}), then browser_wait_for({text: "<text you expect>"}) or browser_snapshot before reading the page.`);
      remember(key, fresh);
      return;
    }
    const pixel = PIXEL_ACTIONS.has(action);
    const report = describeChange(previous, current, tool, {pixel, now});
    if (report.stateless) {
      append(event, report.text);
      remember(key, {...previous, stale: tool, unchanged: undefined}); // the action may have changed the page unseen
      return;
    }
    const sig = signature(event.tool, event.input);
    const repeats = report.nothing ? (previous.unchanged?.signature === sig ? previous.unchanged.count + 1 : 1) : 0;
    let note = report.text;
    if (pixel && repeats >= 3)
      note += `\nREPEATED_UNVERIFIED: this exact ${tool} has run ${repeats} times with no DOM change. That alone is not failure (canvas/video are not compared), but look at the result before sending it again.`;
    else if (!pixel && repeats >= 2)
      note += `\nVISUAL_NO_PROGRESS: this exact action has now run ${repeats} times on an unchanged page. Do not repeat it again. Change strategy: take browser_snapshot or a screenshot and look for a blocking dialog, overlay, disabled state or validation message; target a different element; wait for loading to finish; or report the step as blocked.`;
    append(event, note);
    remember(key, { ...fresh, unchanged: report.nothing ? { signature: sig, count: repeats } : undefined });
  }
  /** The plugin's own page tools (browser_look, browser_zoom, browser_watch) drive the page through native calls that
   * skip this hook: after them the remembered page of every server of the session is no longer known to be current. */
  verify.markStale = (sessionID, reason) => {
    const prefix = `${sessionID}\0`;
    for (const [key, value] of pages) if (key.startsWith(prefix)) pages.set(key, {...value, stale: reason, unchanged: undefined});
  };
  return verify;
}
