import { actionScopes, scopeOf, stableId } from './evidence.js';

function bounds(value) {
  if (!value || !['x', 'y', 'width', 'height'].every(key => Number.isFinite(value[key]))) return undefined;
  if (value.width < 0 || value.height < 0) return undefined;
  return { x: value.x, y: value.y, width: value.width, height: value.height };
}

/** Deterministic observations only. No model calls or aesthetic scores. */
export function judgeTimeline(timeline, ledger) {
  const scopes = actionScopes(timeline), findings = new Map();
  const add = (record, category, severity, description, target, suggested_fix, bbox) => {
    const scope = scopeOf(record, scopes);
    const issue_key = JSON.stringify([category, scope, target]);
    const evidence = ledger.add(record, bbox ? { bbox } : {});
    const existing = findings.get(issue_key);
    if (existing) { existing.occurrences++; if (!existing.evidence.includes(evidence)) existing.evidence.push(evidence); return; }
    findings.set(issue_key, { id: stableId('vf', timeline.id, issue_key), category, severity,
      description, evidence: [evidence], suggested_fix, issue_key, scope, target, occurrences: 1,
      assessment: 'deterministic_observation' });
  };
  for (const snapshot of timeline.snapshots ?? []) {
    const overflow = snapshot.overflow;
    if (overflow?.horizontal && Number.isFinite(overflow.scrollWidth) && Number.isFinite(overflow.clientWidth)
      && overflow.scrollWidth > overflow.clientWidth + 1) {
      add(snapshot, 'horizontal_overflow', 'warning',
        `Document content is ${overflow.scrollWidth - overflow.clientWidth}px wider than its viewport.`,
        'document', 'Inspect the widest element and confirm whether horizontal scrolling is intended.');
    }
    for (const element of snapshot.elements ?? []) {
      const styles = element.styles ?? element.style ?? element;
      const clippedX = element.overflow?.horizontal && ['hidden', 'clip'].includes(styles.overflowX);
      const clippedY = element.overflow?.vertical && ['hidden', 'clip'].includes(styles.overflowY);
      if (element.visible && (clippedX || clippedY)) {
        add(snapshot, 'clipped_content', 'warning', `Content at ${element.selector} extends beyond a CSS clipping boundary.`,
          element.selector, 'Check that clipping is intentional; allow the content to fit or provide an appropriate scroll container.', bounds(element.bbox));
      }
    }
  }
  let shiftWindow = [], windowStart = 0, lastShift = 0, maxWindow = [], maxScore = 0;
  for (const event of [...(timeline.events ?? [])].sort((a, b) => a.t_ms - b.t_ms)) {
    const data = event.data ?? {};
    if (event.type === 'pageerror') add(event, 'javascript_error', 'error', String(data.message ?? 'Uncaught page error'),
      String(data.message ?? ''), 'Inspect the captured page error and repair the failing application code.');
    if (event.type === 'console' && data.level === 'error') add(event, 'console_error', 'warning', String(data.text ?? 'Console error'),
      String(data.text ?? ''), 'Inspect the console error and determine whether it affects the intended flow.');
    if (event.type === 'requestfailed') add(event, 'network_failure', 'warning', `Request failed: ${data.method ?? 'GET'} ${data.url ?? ''} (${data.error ?? 'unknown error'}).`,
      `${data.method ?? 'GET'} ${data.url ?? ''}`, 'Check the request URL, connectivity, and server response.');
    if (event.type === 'response' && Number.isFinite(data.status) && data.status >= 400) add(event, 'http_error', 'warning',
      `HTTP ${data.status}: ${data.url ?? ''}`, `${data.status} ${data.url ?? ''}`, 'Inspect the failing response and determine whether the requested resource is required.');
    if (event.type === 'longtask' && Number.isFinite(data.duration) && data.duration > 200) add(event, 'long_main_thread_task', 'warning',
      `A captured main-thread task took ${Math.round(data.duration)}ms.`, 'main_thread', 'Profile the task and split or move expensive work if it delays interaction.');
    if (event.type === 'layout-shift' && data.hadRecentInput === false && Number.isFinite(data.value) && data.value > 0) {
      if (!shiftWindow.length || event.t_ms - lastShift > 1000 || event.t_ms - windowStart > 5000) {
        shiftWindow = []; windowStart = event.t_ms;
      }
      shiftWindow.push(event); lastShift = event.t_ms;
      const score = shiftWindow.reduce((sum, entry) => sum + entry.data.value, 0);
      if (score > maxScore) { maxScore = score; maxWindow = [...shiftWindow]; }
    }
  }
  if (maxScore > .1) {
    for (const event of maxWindow) add(event, 'layout_instability', 'warning',
      `The largest captured layout-shift session window scored ${maxScore.toFixed(3)} without recent input.`,
      'document', 'Reserve space for late-loading content and inspect elements that moved.');
  }
  return { findings: [...findings.values()], metrics: { method: 'deterministic_browser_observations_v1',
    observed_layout_shift_window_max: maxScore, counts: Object.fromEntries([...new Set([...findings.values()].map(finding => finding.category))]
      .map(category => [category, [...findings.values()].filter(finding => finding.category === category).length])),
    aesthetic_quality: 'NOT_ASSESSED', semantic_correctness: 'NOT_ASSESSED',
    limitations: ['Observed overflow and clipping may be intentional; confirm against acceptance criteria.',
      'Layout-shift values cover only the capture window, not a full page-lifetime field metric.'] } };
}
