// A review of a video states what it examined against what the video holds. 2026-11-05: a film was marked done after a model saw
// 5 of its 1025 frames. The numbers are derived from the timeline and the views actually shown, never taken from a review's own
// words. "complete" needs a total counted from the file and every one of those frames seen whole; anything else is "sampled".
import {frameTime,framesExamined} from './views.js';

const VIDEO_KINDS=new Set(['video','gif','apng']);
export const COUNTED_BASIS='ffprobe_counted_packets';
export const isVideoSource=timeline=>VIDEO_KINDS.has(timeline?.source?.kind);

function sourceTotal(timeline){
  const media=timeline.source?.media;
  if(Number.isSafeInteger(media?.counted_packets)&&media.counted_packets>0)return {total:media.counted_packets,basis:COUNTED_BASIS};
  if(Number.isSafeInteger(media?.frame_count)&&media.frame_count>0)return {total:media.frame_count,basis:'container_header_nb_frames'};
  return {total:null,basis:'unknown'};
}
/** The view of one evidence image as coverage needs it: whether it is a whole frame of the source, and when. A crop, a region and a
 * clip are no frame. The same record the result states in `image_views` (runtime.js), so the count is read from the views. */
export function frameViewOf(timeline,evidence,frame,crop=null){
  if(!isVideoSource(timeline))return {whole_frame:false};
  const fps=timeline.source?.media?.fps;
  return {whole_frame:Boolean(frame&&!crop&&!evidence?.bbox&&!frame.bbox),
    ...frameTime({pts_ms:frame?.source_pts_ms??evidence?.source_pts_ms,t_ms:frame?.t_ms??evidence?.t_ms,origin_ms:timeline.source?.media?.start_pts_ms??0,frame_ms:fps>0?1000/fps:0,frame_index:frame?.source_frame_index??evidence?.source_frame_index})};
}
/** Views of evidence ids given whole, as frameViewOf states them. */
function viewsOfEvidence(timeline,evidenceIDs){
  return evidenceIDs.flatMap(evidenceID=>{
    const evidence=timeline.evidence?.find(row=>row.id===evidenceID);
    const frame=evidence&&timeline.frames?.find(row=>row.id===evidence.frame_id);
    return evidence?[frameViewOf(timeline,evidence,frame)]:[];
  });
}
/** Undefined for what is not a video. views: what was shown to a model for this statement, as `image_views` states it (evidenceIds:
 * ids attached whole, for a caller that has no views); none is a capture, which examined nothing. */
export function videoCoverage(timeline,{evidenceIds=[],views}={}){
  if(!isVideoSource(timeline))return undefined;
  const {total,basis}=sourceTotal(timeline),examined=framesExamined(views??viewsOfEvidence(timeline,evidenceIds));
  return {frames_examined:examined,total_frames:total,total_frames_basis:basis,frames_captured:timeline.frames?.length??0,coverage:basis===COUNTED_BASIS&&examined>=total?'complete':'sampled',unit:'whole source frames attached to a model'};
}
/** The same statement for the views that were in the end delivered: a picture the native read did not return was not examined. */
export function restated(coverage,views){
  if(!coverage||typeof coverage.frames_examined!=='number')return coverage;
  const examined=framesExamined(views);
  if(examined===coverage.frames_examined)return coverage;
  return {...coverage,frames_examined:examined,coverage:coverage.total_frames_basis===COUNTED_BASIS&&examined>=coverage.total_frames?'complete':'sampled'};
}
/** The views a review's own round log shows it was given, as frameViewOf states them. A view with a crop is no whole frame; a review
 * without a log saw none that can be shown. */
export function reviewedViews(timeline,review){
  const rounds=review?.coverage?.round_log;
  return Array.isArray(rounds)?rounds.flatMap(round=>Array.isArray(round?.views)?round.views.filter(view=>view&&typeof view.evidence_id==='string').flatMap(view=>{
    const evidence=timeline.evidence?.find(row=>row.id===view.evidence_id);
    return evidence?[frameViewOf(timeline,evidence,timeline.frames?.find(row=>row.id===evidence.frame_id),view.crop??null)]:[];
  }):[]):[];
}
const OWN_WORDS=new Set(['coverage','frames_examined','total_frames','total_frames_basis','video_coverage']);
/** A review's coverage record without anything that could speak for the derived numbers. */
export function reviewRecord(coverage){
  if(!coverage||typeof coverage!=='object'||Array.isArray(coverage))return undefined;
  return Object.fromEntries(Object.entries(coverage).filter(([key])=>!OWN_WORDS.has(key)));
}
export const sampledNote=({frames_examined,total_frames})=>`Reviewed ${frames_examined} of ${total_frames??'an unknown number of'} frames${total_frames===null?'':' of the video'}: frames not examined can hold anything.`;
export const DONE_SCOPE='done says the reviewer asked for no more views of what it examined; it does not mean the whole video was reviewed.';
/** A page's player tells the video's duration but not its frames, so browser_watch can never be complete. A scan measures its samples and shows them to nobody. */
export function watchCoverage(value,views){
  const samples=value.samples?.length??0;
  return {frames_examined:value.scan?0:views?framesExamined(views):samples,frames_sampled:samples,total_frames:null,total_frames_basis:'not_available_from_page_player',duration_s:value.duration??null,window_s:value.window,coverage:'sampled',unit:'frames sampled through the page player'};
}
export const watchCoverageLine=coverage=>`Coverage: sampled, ${coverage.frames_sampled} frames${coverage.frames_examined?'':' measured and none shown'}; the page's player does not say how many the video has.`;
