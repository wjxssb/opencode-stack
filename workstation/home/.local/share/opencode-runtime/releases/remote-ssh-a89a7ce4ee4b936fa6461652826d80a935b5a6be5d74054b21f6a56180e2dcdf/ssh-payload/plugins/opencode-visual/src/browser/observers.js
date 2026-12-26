// Executed in the owned browser context only. No page-supplied JavaScript is accepted.
export function installObservers({ key, maxEvents }) {
  const state = { events: [], dropped: 0, lastMutation: performance.now() };
  const seenAnimations = new WeakMap(); let animationSerial = 0;
  const short = (value, n = 240) => String(value ?? '').slice(0, n);
  const selector = (el) => {
    if (!(el instanceof Element)) return null;
    if (el.id && document.querySelectorAll(`#${CSS.escape(el.id)}`).length === 1) return `#${CSS.escape(el.id)}`;
    const parts = [];
    for (let node = el; node && node.nodeType === 1 && parts.length < 7; node = node.parentElement) {
      const tag = node.tagName.toLowerCase();
      const siblings = node.parentElement ? [...node.parentElement.children].filter(x => x.tagName === node.tagName) : [];
      parts.unshift(siblings.length > 1 ? `${tag}:nth-of-type(${siblings.indexOf(node) + 1})` : tag);
    }
    return parts.join(' > ');
  };
  const emit = (type, data) => {
    if (state.events.length < maxEvents) state.events.push({ browser_ms: performance.now(), type, data });
    else state.dropped++;
  };
  const mo = new MutationObserver(records => {
    state.lastMutation = performance.now();
    emit('mutation', { count: records.length });
  });
  mo.observe(document, { childList: true, subtree: true, attributes: true, characterData: true });
  for (const type of ['animationstart', 'animationend', 'animationcancel', 'transitionrun', 'transitionend', 'transitioncancel']) {
    document.addEventListener(type, e => emit(type, { target: selector(e.target), name: short(e.animationName ?? e.propertyName), elapsedTime: e.elapsedTime }), true);
  }
  for (const type of ['focusin', 'focusout']) document.addEventListener(type, event => emit(type, { target: selector(event.target) }), true);
  document.addEventListener('visibilitychange', () => emit('visibilitychange', { state: document.visibilityState }));
  window.addEventListener('resize', () => emit('resize', { width: innerWidth, height: innerHeight }));
  const observeResize = () => {
    if (!document.documentElement) return;
    new ResizeObserver(entries => emit('resize-observer', { entries: entries.slice(0, 20).map(entry => ({ target: selector(entry.target), width: entry.contentRect.width, height: entry.contentRect.height })) })).observe(document.documentElement);
  };
  if (document.documentElement) observeResize(); else document.addEventListener('DOMContentLoaded', observeResize, { once: true });
  for (const type of ['layout-shift', 'longtask', 'paint']) {
    try {
      new PerformanceObserver(list => {
        for (const e of list.getEntries()) emit(type, type === 'layout-shift'
          ? { value: e.value, hadRecentInput: e.hadRecentInput }
          : { name: short(e.name), duration: e.duration });
      }).observe({ type, buffered: true });
    } catch { /* Browser support is reported separately in the snapshot. */ }
  }
  const animations = () => document.getAnimations().slice(0, 200).map(a => {
    const timing = a.effect?.getComputedTiming() ?? {};
    const raw = a.effect?.getTiming() ?? {};
    const previous = seenAnimations.get(a); const animation_id = previous?.id ?? `animation-${++animationSerial}`;
    const description = { id: short(a.id) || animation_id, playState: a.playState, currentTime: typeof a.currentTime === 'number' ? a.currentTime : null,
      duration: typeof timing.duration === 'number' ? timing.duration : null,
      iterations: Number.isFinite(timing.iterations) ? timing.iterations : 'Infinity',
      finite: Number.isFinite(timing.endTime), target: selector(a.effect?.target),
      delay: raw.delay ?? 0, easing: short(raw.easing), startTime: typeof a.startTime === 'number' ? a.startTime : null,
      endTime: Number.isFinite(timing.endTime) ? timing.endTime : 'Infinity',
      keyframes: (a.effect?.getKeyframes() ?? []).slice(0, 8).map(frame => Object.fromEntries(Object.entries(frame).slice(0, 16).map(([name, value]) => [name, typeof value === 'string' ? short(value) : value]))) };
    const signature = `${description.playState}:${description.target}:${description.duration}:${description.iterations}`;
    if (previous?.signature !== signature) { seenAnimations.set(a, { id: animation_id, signature }); emit('animation', description); }
    return description;
  });
  Object.defineProperty(window, key, { value: {
    drain() {
      const active = animations();
      const events = state.events.splice(0); const dropped = state.dropped; state.dropped = 0;
      return { events, dropped, now: performance.now(), quiet_ms: performance.now() - state.lastMutation,
        animations: active, readyState: document.readyState };
    },
    snapshot() {
      const elements = [];
      for (const el of document.querySelectorAll('body *')) {
        if (elements.length >= 250) break;
        if (['SCRIPT', 'STYLE', 'META', 'LINK', 'NOSCRIPT'].includes(el.tagName)) continue;
        const rect = el.getBoundingClientRect(); const style = getComputedStyle(el);
        const visible = rect.width > 0 && rect.height > 0 && style.display !== 'none' && style.visibility !== 'hidden';
        const implicit = { BUTTON: 'button', A: el.hasAttribute('href') ? 'link' : null, INPUT: 'textbox', TEXTAREA: 'textbox', SELECT: 'combobox', IMG: 'img' }[el.tagName];
        elements.push({ selector: selector(el), tag: el.tagName.toLowerCase(), role: el.getAttribute('role') ?? implicit ?? null,
          text: short(el.getAttribute('aria-label') ?? el.innerText ?? el.getAttribute('alt')),
          bbox: { x: rect.x, y: rect.y, width: rect.width, height: rect.height }, visible,
          focused: el === document.activeElement,
          style: Object.fromEntries(['overflowX', 'overflowY', 'fontFamily', 'fontSize', 'fontWeight', 'lineHeight', 'color', 'backgroundColor',
            'margin', 'padding', 'gap', 'display', 'position', 'transform', 'opacity', 'visibility', 'zIndex'].map(name => [name, short(style[name])])),
          overflow: { horizontal: el.scrollWidth > el.clientWidth + 1 && ['hidden', 'clip'].includes(style.overflowX),
            vertical: el.scrollHeight > el.clientHeight + 1 && ['hidden', 'clip'].includes(style.overflowY) } });
      }
      const root = document.documentElement;
      return { elements, animations: animations(), focused: selector(document.activeElement), visibility: document.visibilityState,
        viewport: { width: innerWidth, height: innerHeight, dpr: devicePixelRatio, scrollX, scrollY },
        overflow: { horizontal: root.scrollWidth > root.clientWidth + 1, vertical: root.scrollHeight > root.clientHeight + 1,
          scrollWidth: root.scrollWidth, scrollHeight: root.scrollHeight, clientWidth: root.clientWidth, clientHeight: root.clientHeight },
        support: { performance_entries: PerformanceObserver.supportedEntryTypes ?? [] },
        element_limit: 250, total_elements: document.querySelectorAll('body *').length };
    },
  }, configurable: false });
}
