"""Attempt4 job boundary. Explicit durable jobs; no ambient unbudgeted model use."""
from __future__ import annotations
import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
import functools
import hmac
import json
import os
import time
import uuid

import httpx
from engmem.job_budget import JobLedger, JobStopped, payload_hash


@dataclass(frozen=True)
class JobContext:
    job_id: str
    bank_id: str
    kind: str
    request_hash: str
    round_id: str | None = None
    fence: str | None = None

CURRENT: ContextVar[JobContext | None] = ContextVar('engmem_job', default=None)
OWNER = 'api-' + uuid.uuid4().hex
MODEL_TASKS = {'consolidation', 'batch_retain', 'refresh_mental_model', 'file_convert_retain', 'import_documents'}
TASK_KIND = {'consolidation': 'consolidation', 'batch_retain': 'retain', 'refresh_mental_model': 'reflect', 'file_convert_retain': 'retain', 'import_documents': 'retain'}


def task_hash(payload):
    from .memory_engine import _json_default
    runtime = {'type','operation_id','bank_id','_schema','_retry_count','_trace_context','_operation_id','operation_type'}
    stable = {k:v for k,v in payload.items() if not k.startswith('_engmem_') and k not in runtime}
    # The scheduler receives validated datetime objects; PG stores the engine's
    # JSON form. Hash that identical persisted representation on both sides.
    return payload_hash(json.loads(json.dumps(stable, default=_json_default)))


def required():
    return os.environ.get('ENGMEM_REQUIRE_JOBS', 'true').lower() == 'true'


def ledger():
    return JobLedger(os.environ['ENGMEM_JOB_LEDGER_PATH'], allowed_root=os.environ['ENGMEM_JOB_LEDGER_ROOT'])


def current():
    c = CURRENT.get()
    if c is None and required():
        raise ValueError('durable_job_context_required')
    return c


def model_entry(fn):
    @functools.wraps(fn)
    async def wrapped(self,*args,**kwargs):
        if required():
            c=current()
            if self.provider!='openai':raise ValueError('provider_not_job_qualified')
            ledger().checkpoint(c.job_id,bank_id=c.bank_id)
        return await fn(self,*args,**kwargs)
    return wrapped


def prepare_task(bank_id, task_type, payload, *, key=None):
    """Reserve BEFORE the PG insert; repeated request gets the same operation UUID."""
    if task_type not in MODEL_TASKS:
        return payload, None
    c = current()
    if c is None:
        return payload, None
    db = ledger()
    db.checkpoint(c.job_id, bank_id=bank_id, kind=TASK_KIND[task_type])
    if c.bank_id != bank_id:
        raise ValueError('task_bank_mismatch')
    # Initial fan-out keys are supplied by retain child index. A continuation
    # is uniquely named by its parent round; never by a fresh random job ID.
    round_key = key or ('continuation:' + c.round_id if c.round_id else 'initial:' + task_type)
    r = db.reserve_round(c.job_id, round_key, task_hash(payload))
    bound = {**payload, '_engmem_job_id':c.job_id, '_engmem_round_id':r['round_id'], '_engmem_payload_hash':r['payload_hash']}
    return bound, uuid.UUID(r['round_id'])


def allow_consolidation(caller_requested, continuation):
    if not required(): return True
    if not caller_requested and not continuation:
        # An automatic write-trigger is not an explicit continuation and has
        # no independently authorized job. Never borrow its parent's budget.
        return False
    c = current()
    ledger().checkpoint(c.job_id, bank_id=c.bank_id, kind='consolidation')
    if continuation and not c.round_id:
        raise ValueError('continuation_requires_worker_round')
    return True


def automatic_refresh_allowed():
    # No unbound follow-on model jobs; explicit refresh needs a separate job.
    return not required()


async def _mark_failed(engine, task, state, reason):
    if not task.get('operation_id'): return
    from .db_utils import acquire_with_retry
    from .memory_engine import fq_table
    backend=await engine._get_backend()
    async with acquire_with_retry(backend) as conn:
        async with conn.transaction():
            await conn.execute(f"UPDATE {fq_table('async_operations')} SET status=$4,error_message=$2,completed_at=now(),updated_at=now(), result_metadata=COALESCE(result_metadata,'{{}}'::jsonb)||$3::jsonb WHERE operation_id=$1 AND status<>'cancelled'",
                uuid.UUID(task['operation_id']), 'job:' + state + ':' + reason,
                json.dumps({'job_id':task.get('_engmem_job_id'),'job_status':state,'job_reason':reason}),
                'cancelled' if state=='CANCELLED' else 'failed')
            await engine._maybe_update_parent_operation(task['operation_id'],conn)


async def _operation_status(engine, task):
    from .db_utils import acquire_with_retry
    from .memory_engine import fq_table
    backend=await engine._get_backend()
    async with acquire_with_retry(backend) as conn:
        return await conn.fetchval(f"SELECT status FROM {fq_table('async_operations')} WHERE operation_id=$1",uuid.UUID(task['operation_id']))


async def _heartbeat(db,c):
    while True:
        seconds=float(os.environ.get('ENGMEM_JOB_LEASE_SECONDS','120'))
        await asyncio.sleep(min(5,seconds/3))
        db.heartbeat(c.job_id,c.round_id,c.fence,lease_seconds=seconds)


async def _reconcile():
    db=ledger()
    while True:
        db.reconcile_expired(kinds=('retain','consolidation','reflect'))
        await asyncio.sleep(1)


async def _run_guarded(db,c,coroutine):
    """Wait for worker OR guard; leave neither detached after cancellation."""
    work=asyncio.create_task(coroutine)
    pulse=asyncio.create_task(_heartbeat(db,c))
    try:
        done,_=await asyncio.wait((work,pulse),return_when=asyncio.FIRST_COMPLETED)
        if pulse in done:
            await pulse
            raise RuntimeError('job_heartbeat_ended')
        return await work
    finally:
        for t in (work,pulse):
            if not t.done():t.cancel()
        await asyncio.gather(work,pulse,return_exceptions=True)


async def execute_task(engine, task, original):
    if task.get('type') not in MODEL_TASKS or not required():
        return await original(task)
    snapshot=dict(task)
    # Context changes made in the work child do not flow back into this guard.
    # Bind tenant/schema here before any status read or terminal write.
    from .memory_engine import _current_schema
    schema_token=_current_schema.set(task['_schema']) if task.get('_schema') else None
    if not task.get('_engmem_job_id') or not task.get('_engmem_round_id'):
        await _mark_failed(engine,snapshot,'FAILED','durable_job_context_required')
        if schema_token is not None:_current_schema.reset(schema_token)
        return
    db=ledger();jid=task['_engmem_job_id'];rid=task['_engmem_round_id']
    token=None
    try:
        j=db.checkpoint(jid,bank_id=task['bank_id'],kind=TASK_KIND[task['type']])
        rounds=db.get(jid)['round_records']
        r=next((r for r in rounds if r['round_id']==rid),None)
        if not r or r['payload_hash']!=task.get('_engmem_payload_hash') or r['payload_hash']!=task_hash(task) or str(task.get('operation_id'))!=rid:
            raise ValueError('durable_task_binding_mismatch')
        fence=db.start_round(jid,rid,OWNER,lease_seconds=float(os.environ.get('ENGMEM_JOB_LEASE_SECONDS','120')))
        if fence is None:return
        c=JobContext(jid,task['bank_id'],j['kind'],j['request_hash'],rid,fence)
        token=CURRENT.set(c)
        await _run_guarded(db,c,original(task))
        db.checkpoint(jid)
        if await _operation_status(engine,snapshot)!='completed':
            raise RuntimeError('upstream_operation_not_completed')
        db.finish_round(jid,rid,fence)
        if all(r['status']=='COMPLETED' for r in db.get(jid)['round_records']):
            db.complete(jid)
    except BaseException as exc:
        state=db.get(jid)['status']
        reason=getattr(exc,'reason',str(exc) if isinstance(exc,ValueError) else type(exc).__name__)
        if state=='ACTIVE':
            state=db.fail(jid,'worker_' + reason)['status']
        await _mark_failed(engine,snapshot,state,reason)
        if isinstance(exc,(KeyboardInterrupt,SystemExit)):raise
    finally:
        if token is not None:CURRENT.reset(token)
        if schema_token is not None:_current_schema.reset(schema_token)


async def budgeted_create(provider, call_params):
    """The only qualified provider transport. Reserve then send normalized wire body."""
    if not required():
        return await provider._client.chat.completions.create(**call_params)
    c=current()
    if not c.round_id or not c.fence:raise ValueError('running_job_round_required')
    db=ledger();db.checkpoint(c.job_id,bank_id=c.bank_id)
    base=str(provider.base_url).rstrip('/')
    allowed=os.environ.get('ENGMEM_JOB_GATE_URL','').rstrip('/')
    if not allowed or base!=allowed+'/v1':raise ValueError('unqualified_job_gate_origin')
    # call_params contains SDK-only knobs. extra_body becomes normal wire JSON.
    payload={k:v for k,v in call_params.items() if k not in ('extra_body','extra_headers','timeout')}
    payload.update(call_params.get('extra_body') or {})
    headers={'Authorization':'Bearer '+provider.api_key}
    grant=None
    try:
        remaining=json.loads(db.checkpoint(c.job_id)['spec'])['limits']['deadline']-time.time()
        async with httpx.AsyncClient(timeout=min(20,max(.01,remaining)),trust_env=False) as client:
            res=await client.post(allowed+'/internal/job/reserve',headers=headers,
                json={'job_id':c.job_id,'round_id':c.round_id,'fence':c.fence,'payload':payload})
        if res.status_code!=200:
            body=res.json()
            if body.get('job_status'):
                raise JobStopped(c.job_id,body['job_status'],body.get('error','reservation_denied'))
            raise RuntimeError('job_reservation_denied:'+str(res.status_code))
        grant=res.json()
        normalized=grant['payload']
        if grant['job_id']!=c.job_id or grant['round_id']!=c.round_id or payload_hash(normalized)!=grant['request_hash']:
            raise ValueError('invalid_reservation_binding')
        # SDK extra_body flattens the one nonstandard frontend key on the wire.
        sdk={k:v for k,v in normalized.items() if k!='chat_template_kwargs'}
        if 'chat_template_kwargs' in normalized:sdk['extra_body']={'chat_template_kwargs':normalized['chat_template_kwargs']}
        sdk['extra_headers']={'X-Engmem-Job-ID':c.job_id,'X-Engmem-Reservation-ID':grant['reservation_id']}
        while True:
            try:
                response=await provider._client.chat.completions.create(**sdk)
                break
            except Exception as exc:
                # A completed busy rejection plus a still-RESERVED durable grant
                # proves no model dispatch occurred. Reuse precisely that grant;
                # neither issue another reservation nor replay an unknown send.
                try:rejection=exc.response.json()
                except (AttributeError,ValueError):rejection={}
                known_wait=getattr(exc,'status_code',None)==503 and rejection.get('error') in ('single_flight','shared_model_busy_or_identity_unknown')
                state=next(x for x in db.get(c.job_id)['call_records'] if x['reservation_id']==grant['reservation_id'])
                if not known_wait or state['status']!='RESERVED':raise
                job=db.checkpoint(c.job_id)
                remaining=json.loads(job['spec'])['limits']['deadline']-time.time()
                await asyncio.sleep(min(1,max(.001,remaining)))
        # Gate settled exact usage before returning. The provider never double-charges.
        matching=next(x for x in db.get(c.job_id)['call_records'] if x['reservation_id']==grant['reservation_id'])
        if matching['status']!='SETTLED':raise ValueError('gate_usage_not_settled')
        return response
    except BaseException:
        # The reserve response itself might have been lost; inspect durable grants.
        pending=[x for x in db.get(c.job_id)['call_records'] if x['round_id']==c.round_id and x['status'] in ('RESERVED','DISPATCHED')]
        for p in pending:
            try:db.unknown(c.job_id,p['reservation_id'],'provider_transport_or_response_unknown')
            except JobStopped:pass
        raise


class JobMiddleware:
    """Pure ASGI binding, with auth before any ledger access or queued task."""
    def __init__(self,app):self.app=app

    async def __call__(self,scope,receive,send):
        if scope['type']=='lifespan' and required():
            reaper=None
            async def observe_lifespan(message):
                nonlocal reaper
                if message['type']=='lifespan.startup.complete':reaper=asyncio.create_task(_reconcile())
                await send(message)
            try:return await self.app(scope,receive,observe_lifespan)
            finally:
                if reaper is not None:
                    reaper.cancel()
                    await asyncio.gather(reaper,return_exceptions=True)
        if scope['type']!='http' or not required():return await self.app(scope,receive,send)
        path=scope.get('path','');parts=path.split('/')
        is_job_status=scope['method']=='GET' and len(parts)==7 and parts[1:4]==['v1','default','banks'] and parts[5]=='jobs'
        is_job_cancel=scope['method']=='POST' and len(parts)==8 and parts[1:4]==['v1','default','banks'] and parts[5]=='jobs' and parts[7]=='cancel'
        is_model=scope['method']=='POST' and len(parts)==6 and parts[1:4]==['v1','default','banks'] and parts[5] in ('memories','consolidate','reflect')
        if not (is_model or is_job_status or is_job_cancel):return await self.app(scope,receive,send)
        async def reject(code,error):
            raw=json.dumps({'error':error}).encode()
            await send({'type':'http.response.start','status':code,'headers':[(b'content-type',b'application/json'),(b'content-length',str(len(raw)).encode())]})
            await send({'type':'http.response.body','body':raw})
        headers={k.lower():v for k,v in scope['headers']}
        expected=os.environ.get('HINDSIGHT_API_TENANT_API_KEY','')
        if not expected or not hmac.compare_digest(headers.get(b'authorization',b''),('Bearer '+expected).encode()):
            return await reject(401,'auth_required')
        if is_job_status or is_job_cancel:
            try:
                db=ledger();record=db.get(parts[6])
                if record['bank_id']!=parts[4]:return await reject(404,'job_not_found')
                if is_job_cancel:record=db.cancel(parts[6])
                raw=json.dumps(record).encode()
                await send({'type':'http.response.start','status':200,'headers':[(b'content-type',b'application/json'),(b'content-length',str(len(raw)).encode())]})
                return await send({'type':'http.response.body','body':raw})
            except ValueError:return await reject(404,'job_not_found')
        jid=headers.get(b'x-engmem-job-id',b'').decode('ascii',errors='ignore')
        if not jid:return await reject(403,'durable_job_required')
        raw=b''
        while True:
            msg=await receive()
            if msg['type']=='http.disconnect':return
            raw+=msg.get('body',b'')
            if len(raw)>2_000_000:return await reject(413,'request_limit')
            if not msg.get('more_body'):break
        try:
            payload=json.loads(raw or b'{}');kind={'memories':'retain','consolidate':'consolidation','reflect':'reflect'}[parts[5]]
            db=ledger();db.checkpoint(jid,bank_id=parts[4],kind=kind,request_hash=payload_hash(payload))
            c=JobContext(jid,parts[4],kind,payload_hash(payload))
            if kind=='reflect':
                r=db.reserve_round(jid,'reflect',payload_hash(payload));fence=db.start_round(jid,r['round_id'],OWNER,lease_seconds=float(os.environ.get('ENGMEM_JOB_LEASE_SECONDS','120')))
                if fence is None:return await reject(409,'job_already_completed')
                c=JobContext(jid,parts[4],kind,payload_hash(payload),r['round_id'],fence)
        except (ValueError,JobStopped,KeyError):return await reject(409,'job_identity_or_budget_rejected')
        token=CURRENT.set(c);delivered=False;status=500
        async def replay():
            nonlocal delivered
            if not delivered:delivered=True;return {'type':'http.request','body':raw,'more_body':False}
            return await receive()
        async def observe(message):
            nonlocal status
            if message['type']=='http.response.start':status=message['status']
            await send(message)
        try:
            work=self.app(scope,replay,observe)
            if kind=='reflect':await _run_guarded(db,c,work)
            else:await work
            if status>=400:db.fail(jid,'http_status_'+str(status))
            elif kind=='reflect':db.finish_round(jid,c.round_id,c.fence);db.complete(jid)
        except BaseException:
            db.fail(jid,'http_request_failed')
            raise
        finally:CURRENT.reset(token)
