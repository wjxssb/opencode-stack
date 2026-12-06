import { randomUUID } from 'node:crypto';
export const SCHEMA = 1;
export function id(prefix) { return `${prefix}_${randomUUID().replaceAll('-', '')}`; }
export class VisualError extends Error {
  constructor(code, message, classification = 'fatal', details = {}) {
    super(message); this.name = 'VisualError'; this.code = code; this.class = classification; this.details = details;
  }
  toJSON() {
    let truncated=false;
    const bound=(value,depth=0)=>{
      if(typeof value==='string'){if(value.length>600)truncated=true;return value.slice(0,600);}
      if(value===null||typeof value==='boolean'||typeof value==='number')return value;
      if(depth>3){truncated=true;return '[depth limit]';}
      if(Array.isArray(value)){if(value.length>8)truncated=true;return value.slice(0,8).map(v=>bound(v,depth+1));}
      if(value&&typeof value==='object'){const keys=Object.keys(value);if(keys.length>8)truncated=true;return Object.fromEntries(keys.slice(0,8).filter(k=>value[k]!==undefined).map(k=>[k,bound(value[k],depth+1)]));}
      return String(value);
    };
    let details=bound(this.details);if(JSON.stringify(details).length>3000){details={summary:JSON.stringify(details).slice(0,1500)};truncated=true;}
    return { code:this.code,class:this.class,message:this.message.slice(0,600),details,...(truncated?{details_truncated:true}:{}),...(this.terminal_persistence?{terminal_persistence:this.terminal_persistence}:{}) };
  }
}
export function newTimeline(source, owner) {
  return { schema: SCHEMA, id: id('vt'), owner, source, start_time: new Date().toISOString(), end_time: null,
    frames: [], events: [], snapshots: [], actions: [], keyframes: [], motion_segments: [], evidence: [], findings: [], warnings: [], metrics: {} };
}
export function assertOwner(owner) {
  if (typeof owner !== 'string' || !owner.length || owner.length > 512) throw new VisualError('OWNER_REQUIRED', 'A nonempty session owner is required');
  return owner;
}
export function requireID(value, prefix) {
  if (typeof value !== 'string' || !new RegExp(`^${prefix}_[a-f0-9]{32,64}$`).test(value)) throw new VisualError('INVALID_ID', `Invalid ${prefix} identifier`);
  return value;
}
export function checkAbort(signal) { if (signal?.aborted) throw new VisualError('CANCELLED', 'Visual operation cancelled', 'recoverable'); }
