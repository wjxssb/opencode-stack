export interface ProtectedReviewerSnapshot {bytes:Uint8Array;state:{workerSessionID:string;reviewerSessionID:string;model:string;agent:string;directory:string;rounds:Record<string,unknown>[];attempts:Record<string,unknown>[];currentRound:number;reviewObligation:Record<string,unknown>|null;[key:string]:unknown}}
export function openProtectedReviewerSession(options:{root:string;workerSessionID:string;reviewerSessionID:string;reviewerModel:string;reviewerAgent:string;directory?:string;maxBytes?:number;maxRounds?:number}):{
 read():ProtectedReviewerSnapshot;
 preview(input:{reviewID:string;round:number;focus:string;handoff:string;workerContext?:string;reviewer_session_ref?:string;context?:Record<string,unknown>}):{prompt:string;bytes:number};
 prepare(input:{reviewID:string;round:number;focus:string;handoff:string;workerContext?:string;candidate_digest:`sha256:${string}`;input_boundary:Record<string,unknown>;reviewer_session_ref?:string;model?:string;context?:Record<string,unknown>}):Promise<{prompt:string;before:ProtectedReviewerSnapshot;pending:ProtectedReviewerSnapshot;replay:boolean}>;
 settle(input:{reviewID:string;round:number;native_result_bytes:Uint8Array;reviewer_session_ref:string;candidate_digest:`sha256:${string}`;stale?:boolean}):Promise<{parsed:{verdict:'looks_good'|'pass'|'changes_requested'|'needs_context';raw:string;reason:string;feedback:string|null};snapshot:ProtectedReviewerSnapshot;replay:boolean}>;
 close():void;
};
