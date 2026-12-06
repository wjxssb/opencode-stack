import { checkAbort, VisualError } from '../core/contracts.js';
import { runPixelWorker } from './worker.js';
import { actionScopes, makeLedger, scopeOf, stableId } from './evidence.js';
import { temporalSummary } from './temporal.js';
import { judgeTimeline } from './judge.js';
import { FIXED_LIMITS } from '../view-limits.js';

function validateTimeline(timeline) {
  if (!timeline?.id || !Array.isArray(timeline.frames) || timeline.frames.length > 240) {
    throw new VisualError('INVALID_TIMELINE', 'A timeline with at most 240 frames is required');
  }
  const ids = new Set();
  let prior = -Infinity;
  for (const frame of timeline.frames) {
    if (!frame.id || ids.has(frame.id) || !frame.artifact || !Number.isFinite(frame.t_ms) || frame.t_ms < 0 || frame.t_ms < prior) {
      throw new VisualError('INVALID_TIMELINE', 'Frames must have unique IDs, artifacts, and ordered nonnegative timestamps');
    }
    ids.add(frame.id); prior = frame.t_ms;
  }
}

async function workerFrames(frames, store, signal) {
  if (!store?.artifactPath) throw new VisualError('STORE_REQUIRED', 'Image analysis requires an artifact store');
  const result = [], verified = new Set();
  // Read serially to verify the CAS digest without retaining every input buffer.
  for (const frame of frames) {
    checkAbort(signal);
    const identity = typeof frame.artifact === 'string' ? frame.artifact : frame.artifact.id;
    if (store.readArtifact && !verified.has(identity)) { await store.readArtifact(frame.artifact); verified.add(identity); }
    result.push({ id: frame.id, path: await store.artifactPath(frame.artifact) });
  }
  return result;
}

export async function analyzeTimeline(timeline, { store, signal, temporal = true, judge = true } = {}) {
  checkAbort(signal); validateTimeline(timeline);
  const ledger = makeLedger(timeline);
  timeline.metrics ??= {};
  if (temporal) {
    const pixels = await runPixelWorker({ operation: 'analyze', frames: await workerFrames(timeline.frames, store, signal) }, { signal });
    const summary = temporalSummary(timeline, pixels, ledger);
    timeline.keyframes = summary.keyframes; timeline.motion_segments = summary.motion_segments;
    timeline.metrics.temporal = summary.metrics;
  } else {
    timeline.keyframes = []; timeline.motion_segments = [];
    timeline.metrics.temporal = { status: 'DISABLED' };
  }
  checkAbort(signal);
  if (judge) {
    const assessment = judgeTimeline(timeline, ledger);
    timeline.findings = assessment.findings; timeline.metrics.judge = assessment.metrics;
  } else {
    timeline.findings = []; timeline.metrics.judge = { status: 'DISABLED' };
  }
  timeline.evidence = ledger.values();
  return timeline;
}

function anchors(timeline) {
  const scopes = actionScopes(timeline), result = new Map();
  for (const frame of timeline.frames) {
    // Final sample at each semantic anchor avoids comparing arbitrary sample indexes.
    result.set(scopeOf(frame, scopes), frame);
    if (scopes.has(frame.action_id)) result.set(scopes.get(frame.action_id), frame);
  }
  if (timeline.frames.length) result.set('capture', timeline.frames.at(-1));
  for (const snapshot of timeline.snapshots ?? []) {
    if (!snapshot.checkpoint || !timeline.frames.length) continue;
    if (result.has(scopeOf(snapshot, scopes))) continue;
    const frame = timeline.frames.reduce((closest, candidate) =>
      Math.abs(candidate.t_ms - snapshot.t_ms) < Math.abs(closest.t_ms - snapshot.t_ms) ? candidate : closest);
    result.set(scopeOf(snapshot, scopes), frame);
  }
  return result;
}

export async function compareTimelines(before, after, { store, signal, judge = true } = {}) {
  checkAbort(signal); validateTimeline(before); validateTimeline(after);
  const leftAnchors = anchors(before), rightAnchors = anchors(after);
  const matches = [...leftAnchors].filter(([scope]) => rightAnchors.has(scope))
    .map(([scope, frame]) => ({ scope, before: frame, after: rightAnchors.get(scope) }));
  const leftLedger = makeLedger(before), rightLedger = makeLedger(after);
  const leftAssessment = judge ? judgeTimeline(before, leftLedger) : { findings: [] };
  const rightAssessment = judge ? judgeTimeline(after, rightLedger) : { findings: [] };
  // Reuse independently measured adapter defects. Subjective model reviews remain a separate dimension.
  for(const [timeline,assessment] of [[before,leftAssessment],[after,rightAssessment]])if(judge){
    const existing=new Set(assessment.findings.map(f=>f.issue_key));
    for(const finding of timeline.findings??[]){if(finding.assessment==='model_visual_judgment'||!finding.issue_key||existing.has(finding.issue_key))continue;
      if(!(finding.evidence??[]).every(ref=>timeline.evidence.some(e=>e.id===ref)))throw new VisualError('UNGROUNDED_FINDING','Comparison finding references missing evidence');
      assessment.findings.push({...finding,scope:/^(page|slide):/.test(finding.scope??'')?'checkpoint:'+finding.scope:finding.scope??'capture'});existing.add(finding.issue_key);
    }
  }
  // Namespacing permits comparison of the same timeline and repeated content hashes.
  const requested = new Map();
  for (const match of matches) {
    requested.set(`before:${match.before.id}`, { ...match.before, id: `before:${match.before.id}` });
    requested.set(`after:${match.after.id}`, { ...match.after, id: `after:${match.after.id}` });
  }
  if (requested.size > 240) throw new VisualError('COMPARISON_FRAME_LIMIT', 'Comparison exceeds 240 aligned frames');
  const pixels = await runPixelWorker({ operation: 'compare', frames: await workerFrames([...requested.values()], store, signal),
    pairs: matches.map(match => ({ left: `before:${match.before.id}`, right: `after:${match.after.id}` })) }, { signal });
  checkAbort(signal);
  const comparisonId = stableId('vc', before.id, after.id), findings = [];
  const pairs = matches.map((match, index) => {
    const delta = pixels.pairs[index];
    const evidence = [leftLedger.add(match.before), rightLedger.add(match.after)];
    const changed = delta.change_ratio > .002 || delta.dimension_changed;
    if (changed) findings.push({ id: stableId('vf', comparisonId, match.scope), category: 'visual_difference', severity: 'info',
      description: `Sampled pixels differ at ${match.scope}; this alone does not establish a regression.`, evidence,
      suggested_fix: 'Review the paired evidence against the intended change and acceptance criteria.' });
    return { ...delta, from_frame_id: match.before.id, to_frame_id: match.after.id,
      scope: match.scope, before_t_ms: match.before.t_ms, after_t_ms: match.after.t_ms,
      before_evidence_id: evidence[0], after_evidence_id: evidence[1], changed };
  });
  const matchedScopes = new Set(matches.map(match => match.scope));
  const issues = assessment => new Map(assessment.findings.filter(finding => matchedScopes.has(finding.scope)).map(finding => [finding.issue_key, finding]));
  const leftIssues = issues(leftAssessment), rightIssues = issues(rightAssessment);
  const introduced = [], resolved = [], persisting = [];
  for (const key of new Set([...leftIssues.keys(), ...rightIssues.keys()])) {
    const left = leftIssues.get(key), right = rightIssues.get(key);
    if (!left) introduced.push(right);
    else if (!right) resolved.push(left);
    else persisting.push({ issue_key: key, before_finding_id: left.id, after_finding_id: right.id });
  }
  let classification = matches.length ? 'unchanged' : 'unknown';
  if (introduced.length && resolved.length) classification = 'mixed';
  else if (introduced.length) classification = 'regressed';
  else if (resolved.length) classification = 'improved';
  else if (pairs.some(pair => pair.changed)) classification = 'changed';
  if(before.metrics?.capture_status==='PARTIAL'||after.metrics?.capture_status==='PARTIAL')classification=pairs.some(pair=>pair.changed)?'changed':'unknown';
  return { schema: 1, id: comparisonId, before_id: before.id, after_id: after.id, classification,
    assessment: judge ? 'deterministic_issue_presence_at_matched_anchors' : 'pixel_difference_only_judge_disabled',
    dimensions:{technical:!judge?'NOT_ASSESSED':introduced.length&&resolved.length?'mixed':introduced.length?'regression':resolved.length?'improvement':'no_observed_change',visual:pairs.some(pair=>pair.changed)?'difference':'no_sampled_difference',semantic:{status:'REQUIRES_INTENT_AND_REVIEW',before_review:before.metrics?.visual_review?.summary??null,after_review:after.metrics?.visual_review?.summary??null},aesthetic:{status:'PREFERENCE_REQUIRES_HUMAN_OR_GROUNDED_REVIEW'},unknown:matches.length===0||before.metrics?.capture_status==='PARTIAL'||after.metrics?.capture_status==='PARTIAL'},
    visual_change: pairs.some(pair => pair.changed), pairs, findings,
    issue_delta: { introduced, resolved, persisting,
      before_count: leftIssues.size, after_count: rightIssues.size },
    alignment: { method: 'checkpoint_or_semantic_action_final_sample', matched: matches.map(match => match.scope),
      unmatched_before: [...leftAnchors.keys()].filter(scope => !rightAnchors.has(scope)),
      unmatched_after: [...rightAnchors.keys()].filter(scope => !leftAnchors.has(scope)) },
    evidence: [...new Map([...leftLedger.values(), ...rightLedger.values()].map(value => [value.id, value])).values()],
    metrics: pixels.worker,
    limitations: ['Improved/regressed means a captured deterministic issue disappeared/appeared at a matching anchor; it is not an aesthetic verdict.',
      'Issue frequency is not compared because frame and event sampling rates may differ.',
      'Unmatched anchors and unobserved intervals cannot establish acceptance or regression.'] };
}

/** The picture's size as a crop sees it, with its orientation applied. */
export async function artifactSize(artifact, { store, signal } = {}) {
  if (store.readArtifact) await store.readArtifact(artifact);
  return runPixelWorker({ operation: 'size', path: await store.artifactPath(artifact) }, { signal });
}

export async function curateImage(artifact, { store, signal, bbox, format='png', byteBudget=350_000, requireSourceSamples=false, limits=FIXED_LIMITS, keepPixels=false, annotate } = {}) {
  checkAbort(signal);
  if (!store?.artifactPath || !store?.putArtifact) throw new VisualError('STORE_REQUIRED', 'Image curation requires an artifact store');
  if (store.readArtifact) await store.readArtifact(artifact);
  if(!['jpeg','png'].includes(format))throw new VisualError('INVALID_IMAGE_FORMAT','Image format must be jpeg or png');
  let curated;
  // A view's base64 travels on the worker's stdout.
  try { curated = await runPixelWorker({ operation: 'curate', path: await store.artifactPath(artifact),format,byte_budget:byteBudget,require_source_samples:requireSourceSamples,max_edge:limits.maxSide,...(limits.maxPixels?{max_pixels:limits.maxPixels}:{}),...(keepPixels?{keep_pixels:true}:{}),...(annotate?{annotate}:{}),...(bbox?{bbox}:{}) }, { signal, maxOutput: Math.max(2_000_000, Math.ceil(byteBudget * 4 / 3) + 16_384) }); }
  catch(error){if(['SOURCE_DETAIL_BUDGET','SOURCE_PRECISION_UNSUPPORTED'].includes(error.code))error.details={source_artifact:artifact,...error.details};throw error;}
  checkAbort(signal);
  const buffer = Buffer.from(curated.base64, 'base64');
  if (buffer.length > byteBudget || Math.max(curated.width, curated.height) > limits.maxSide || (limits.maxPixels && curated.width * curated.height > limits.maxPixels)) throw new VisualError('CURATION_BUDGET', 'Curated image exceeds its budget');
  const result = await store.putArtifact(buffer, curated.mime);
  const { base64, ...metadata } = curated;
  return { ...metadata, artifact: result, source_artifact: artifact,
    retention: 'Caller must attach this artifact to timeline evidence before persistence or garbage collection.' };
}
