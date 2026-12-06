import { Effect, Semaphore } from 'effect'

// One in-process admission boundary across locations and plugin generations.
// The controller's durable path lease remains the cross-process authority.
const symbol=Symbol.for('frank.files.managed-native-path-locks.v1')
const locks=globalThis[symbol]??=new Map()
export function withManagedPaths(paths,effect){
  return Effect.acquireUseRelease(
    Effect.sync(()=>[...new Set(paths)].sort().map(key=>{
      let entry=locks.get(key)
      if(!entry){entry={semaphore:Semaphore.makeUnsafe(1),users:0};locks.set(key,entry)}
      entry.users++;return {key,entry}
    })),
    entries=>entries.reduceRight((run,{entry})=>entry.semaphore.withPermit(run),effect),
    entries=>Effect.sync(()=>{for(const {key,entry}of entries){if(--entry.users===0&&locks.get(key)===entry)locks.delete(key)}}),
  )
}
