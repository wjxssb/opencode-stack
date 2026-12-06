import type {GuardianCompletedCheck} from './guardian-source.js';
import type {VerifierPlan,ModelBinding,Artifact,ReviewObservation,Digest} from './evidence-producer.js';
import type {CollectRequest} from './protected-bridge.js';
export interface GuardianModelObservation {state:'response_complete';model:ModelBinding;reviewer_session_ref:string;input_boundary_ref:Digest;observation_ref:Digest;artifacts?:Artifact[]}
export function parseNativeReviewOutput(bytes:Uint8Array,sessionRef:string):Readonly<{verdict:'looks_good'|'pass'|'changes_requested'|'needs_context';raw:string;reason:string;feedback:string|null}>;
export function createGuardianModelReviewerSource<Context extends object>(options:{
 contracts:{canonicalJson(value:never):string};
 readCompleted(context:Context,request:Readonly<CollectRequest>,plan:Readonly<VerifierPlan>,options:{signal:AbortSignal;onOwned?:(settlement:Promise<void>)=>void}):Promise<GuardianCompletedCheck>|GuardianCompletedCheck;
 /** Outside protected observer must rehash actual retained provider intent/body;
  * serialized model labels or this type alone do not establish authenticity. */
 readModelObservation(context:Context,request:Readonly<CollectRequest>,plan:Readonly<VerifierPlan>,options:{signal:AbortSignal;onOwned?:(settlement:Promise<void>)=>void}):Promise<GuardianModelObservation>|GuardianModelObservation;
 readObligation(context:Context,request:Readonly<CollectRequest>,plan:Readonly<VerifierPlan>,options:{signal:AbortSignal;onOwned?:(settlement:Promise<void>)=>void}):Promise<{state:'none'|'pending'|'unavailable';snapshot_ref:Digest}>|{state:'none'|'pending'|'unavailable';snapshot_ref:Digest};
}):{readCompletedSource(context:Context,request:Readonly<CollectRequest>,plan:Readonly<VerifierPlan>,options:{signal:AbortSignal;onOwned?:(settlement:Promise<void>)=>void}):Promise<{method:'review'|'aggregate';native_result_bytes:Uint8Array}>;readObservation(context:Context,request:Readonly<CollectRequest>,plan:Readonly<VerifierPlan>,options:{signal:AbortSignal;onOwned?:(settlement:Promise<void>)=>void}):Promise<ReviewObservation>};
