"""Actual pinned API/PG worker/provider against loopback deterministic fixtures.

This runs in an internal-only Docker network. The fixture counter is deliberately
20 tokens, and is NOT evidence for production tokenizer or model quality.
"""
import asyncio
from datetime import datetime,timezone
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json,os,re,signal,subprocess,sys,threading,time,traceback,uuid
from pathlib import Path
import urllib.request,urllib.error
from unittest.mock import patch

from engmem.job_budget import JobLedger,JobLimits,payload_hash
from engmem.llmgate import Ledger,make_handler
os.umask(0o077)

STATE=Path('/job-state');STATE.mkdir(exist_ok=True)
RUN=uuid.uuid4().hex[:10];OUT=STATE/('result-'+RUN+'.json')
KEY='isolated-fixture-key';API='http://127.0.0.1:8888';GW='http://127.0.0.1:8889'
DB=JobLedger(STATE/('jobs-'+RUN+'.db'),allowed_root=STATE)
REPORT={'run_id':RUN,'started':datetime.now(timezone.utc).isoformat(),'classification':'REAL_API_WORKER_AND_NETWORK_WITH_STUB_MODEL','real_model_calls':0,'checks':[],'fixture_calls':[]}
MODE={'delay':0,'drop':False,'facts':2,'busy_until':0}


def save():OUT.write_text(json.dumps(REPORT,ensure_ascii=False,indent=2)+'\n')
def check(name,condition,**evidence):
    REPORT['checks'].append({'name':name,'status':'PASS' if condition else 'FAIL',**evidence});save()
    print(json.dumps({'name':name,'status':'PASS' if condition else 'FAIL'}),flush=True)
    if not condition:raise AssertionError(name)


class Monitor:
    last_sample={'ready':True,'busy':False};identity_changes=0;collisions=0
    def quiet_for(self):return 100
    def admit(self,*a):return time.time()>=MODE['busy_until']
    def finish(self):pass


class Backend(BaseHTTPRequestHandler):
    def log_message(self,*a):pass
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        REPORT['fixture_calls'].append({'at':time.time(),'model':body.get('model'),'tool_choice':body.get('tool_choice'),'tools':body.get('tools'),'messages':body.get('messages'),'response_format':body.get('response_format')});save()
        if MODE['delay']:time.sleep(MODE['delay'])
        if MODE['drop']:self.close_connection=True;return
        choice=body.get('tool_choice');name=choice.get('function',{}).get('name') if isinstance(choice,dict) else None
        if choice=='required' and len(body.get('tools',[]))==1:name=body['tools'][0]['function']['name']
        msg={'role':'assistant'};finish='stop'
        if name:
            if name in ('search_observations','recall','search_mental_models'):
                args={'query':'fixture configured port 8123','budget':'low'}
            elif name=='done':
                # IDs must come from actual tool results, never the source fixture.
                joined=' '.join(str(x.get('content','')) for x in body['messages'] if x.get('role')=='tool')
                ids=list(dict.fromkeys(re.findall(r'"id"\s*:\s*"([^"\s]+)"',joined)))
                args={'answer':'Fixture configured port is 8123. '+' '.join('['+x+']' for x in ids),'memory_ids':ids}
            else:args={}
            msg['tool_calls']=[{'id':'call_'+uuid.uuid4().hex[:8],'type':'function','function':{'name':name,'arguments':json.dumps(args)}}];msg['content']=None;finish='tool_calls'
        elif body.get('response_format'):
            schema=(body.get('response_format') or {}).get('json_schema',{}).get('schema',{})
            consolidation_prompt=any('You are a memory consolidation system.' in str(m.get('content','')) for m in body['messages'] if m.get('role')=='system')
            if 'creates' in schema.get('properties',{}) or consolidation_prompt:content={'creates':[],'updates':[],'deletes':[]}
            else:
                content={'facts':[{'what':f'Fixture {i} configured port is 8123 and error EADDRINUSE is 98.','when':'2026-10-08','where':'isolated fixture','who':'fixture engineer','why':'test job propagation','fact_type':'world','entities':[]} for i in range(MODE['facts'])]}
            msg['content']=json.dumps(content)
        else:msg['content']='Fixture configured port is 8123.'
        value={'id':'fixture-'+uuid.uuid4().hex,'object':'chat.completion','created':int(time.time()),'model':body['model'],'choices':[{'index':0,'message':msg,'finish_reason':finish}],'usage':{'prompt_tokens':20,'completion_tokens':5,'total_tokens':25}}
        raw=json.dumps(value).encode();self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)


backend=ThreadingHTTPServer(('127.0.0.1',8890),Backend)
gcfg={'model':'qwen3.8-flash-next','backend':'http://127.0.0.1:8890','quiet_seconds':0,'hold_seconds':1,'max_tokens':256,'max_prompt_tokens':12000,'request_timeout_seconds':3,'tokenizer':{'identity':'FIXTURE_COUNTER_NOT_PRODUCTION'},'require_jobs':True}
STATS={k:0 for k in ('completed','rejected_busy','rejected_budget','rejected_concurrency','backend_errors')}
global_ledger=Ledger(STATE/('global-'+RUN+'.jsonl'),1_000_000,1000)
gate=ThreadingHTTPServer(('127.0.0.1',8889),make_handler(gcfg,KEY,Monitor(),global_ledger,STATS,DB))
for server in (backend,gate):threading.Thread(target=server.serve_forever,daemon=True).start()
COUNTER=patch('engmem.llmgate.NativeCounter.count',return_value=20);COUNTER.start()
PROCESS=None;LOG=None


def request(method,path,body=None,jid=None,auth=True):
    headers={'Content-Type':'application/json'}
    if auth:headers['Authorization']='Bearer '+KEY
    if jid:headers['X-Engmem-Job-ID']=jid
    req=urllib.request.Request(API+path,method=method,headers=headers,data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req,timeout=40) as r:return r.status,json.loads(r.read())
    except urllib.error.HTTPError as e:return e.code,json.loads(e.read())


def launch(worker=True,iterations=3):
    global PROCESS,LOG
    assert PROCESS is None
    env={**os.environ,'ENGMEM_REQUIRE_JOBS':'true','ENGMEM_JOB_LEDGER_ROOT':str(STATE),'ENGMEM_JOB_LEDGER_PATH':str(DB.path),'ENGMEM_JOB_GATE_URL':GW,'ENGMEM_JOB_LEASE_SECONDS':'3',
      'HINDSIGHT_API_DATABASE_SCHEMA':'jobtest','HINDSIGHT_API_LLM_PROVIDER':'openai','HINDSIGHT_API_LLM_BASE_URL':GW+'/v1','HINDSIGHT_API_LLM_MODEL':'qwen3.8-flash-next','HINDSIGHT_API_LLM_API_KEY':KEY,
      'HINDSIGHT_API_TENANT_EXTENSION':'hindsight_api.extensions.builtin.tenant:ApiKeyTenantExtension','HINDSIGHT_API_TENANT_API_KEY':KEY,
      'HINDSIGHT_API_LLM_MAX_RETRIES':'0','HINDSIGHT_API_WORKER_MAX_RETRIES':'0','HINDSIGHT_API_LLM_TIMEOUT':'8','HINDSIGHT_API_LLM_CONNECT_TIMEOUT':'2',
      'HINDSIGHT_API_WORKER_ENABLED':str(worker).lower(),'HINDSIGHT_API_WORKER_ID':'fixture-'+RUN,'HINDSIGHT_API_WORKER_MAX_SLOTS':'1','HINDSIGHT_API_WORKER_CONSOLIDATION_RESERVED_SLOTS':'0','HINDSIGHT_API_WORKER_POLL_INTERVAL_MS':'100',
      'HINDSIGHT_API_ENABLE_AUTO_CONSOLIDATION':'false','HINDSIGHT_API_MCP_ENABLED':'false','HINDSIGHT_API_CONSOLIDATION_MAX_ATTEMPTS':'1',
      'HINDSIGHT_API_RETAIN_MAX_COMPLETION_TOKENS':'256','HINDSIGHT_API_CONSOLIDATION_MAX_COMPLETION_TOKENS':'256','HINDSIGHT_API_REFLECT_MAX_COMPLETION_TOKENS':'256','HINDSIGHT_API_REFLECT_MAX_ITERATIONS':str(iterations),
      'HINDSIGHT_API_RETAIN_CHUNK_SIZE':'128','HINDSIGHT_API_RETAIN_STRUCTURED_CHUNK_SIZE':'128',
      'HINDSIGHT_API_EMBEDDINGS_PROVIDER':'onnx','HINDSIGHT_API_EMBEDDINGS_ONNX_MODEL_PATH':'/models/onnx/model_quantized.onnx','HINDSIGHT_API_EMBEDDINGS_ONNX_TOKENIZER_NAME_OR_PATH':'/models','HINDSIGHT_API_EMBEDDINGS_ONNX_DIMENSIONS':'384','HINDSIGHT_API_EMBEDDINGS_ONNX_BATCH_SIZE':'1','HINDSIGHT_API_RERANKER_PROVIDER':'rrf',
      'HINDSIGHT_API_DB_POOL_MIN_SIZE':'1','HINDSIGHT_API_DB_POOL_MAX_SIZE':'5','HINDSIGHT_API_READ_DB_POOL_MIN_SIZE':'1','HINDSIGHT_API_READ_DB_POOL_MAX_SIZE':'3',
      'HF_HUB_OFFLINE':'1','TRANSFORMERS_OFFLINE':'1','TOKENIZERS_PARALLELISM':'false','OMP_NUM_THREADS':'1','OPENBLAS_NUM_THREADS':'1','CUDA_VISIBLE_DEVICES':''}
    LOG=(STATE/('api-'+RUN+'.log')).open('ab')
    PROCESS=subprocess.Popen(['/candidate/venv/bin/hindsight-api','--host','127.0.0.1','--port','8888','--log-level','warning'],env=env,stdout=LOG,stderr=subprocess.STDOUT)
    deadline=time.monotonic()+60
    while time.monotonic()<deadline:
        if PROCESS.poll() is not None:raise RuntimeError('api_start_failed:'+str(PROCESS.returncode))
        try:
            if request('GET','/health')[0]==200:return
        except (OSError,ValueError):pass
        time.sleep(.15)
    raise TimeoutError('api_start_timeout')


def stop(kill=False):
    global PROCESS,LOG
    if PROCESS:
        if kill:PROCESS.kill()
        else:PROCESS.terminate()
        try:PROCESS.wait(timeout=8)
        except subprocess.TimeoutExpired:PROCESS.kill();PROCESS.wait(timeout=3)
        PROCESS=None;LOG.close();LOG=None


def job(bank,kind,body,**limits):
    jid=kind+'-'+uuid.uuid4().hex
    DB.create(jid,bank,kind,JobLimits(**{'max_rounds':10,'max_calls':30,'max_prompt_tokens':20000,'max_completion_tokens':20000,'deadline':time.time()+120,**limits}),payload_hash(body))
    return jid


def wait_job(jid,timeout=30):
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        r=DB.get(jid)
        if r['status']!='ACTIVE':return r
        time.sleep(.1)
    return DB.get(jid)


def retain(bank,**limits):
    body={'items':[{'content':'Fixture configured port is 8123. Error EADDRINUSE is 98.','document_id':'fixture-doc','timestamp':'2026-10-08T00:00:00Z'}],'async':True,'operation_id':str(uuid.uuid4())}
    jid=job(bank,'retain',body,**limits)
    code,result=request('POST','/v1/default/banks/'+bank+'/memories',body,jid)
    return jid,code,result


def consolidate(bank,**limits):
    code,_=request('PATCH','/v1/default/banks/'+bank+'/config',{'updates':{'consolidation_max_memories_per_round':1,'consolidation_llm_batch_size':1}})
    assert code==200,code
    body={};jid=job(bank,'consolidation',body,**limits)
    code,result=request('POST','/v1/default/banks/'+bank+'/consolidate',body,jid)
    return jid,code,result


try:
    launch()
    bank='jt-'+RUN
    code,_=request('POST','/v1/default/banks/'+bank+'/memories',{'items':[]},auth=False)
    check('auth_before_job',code==401,code=code)
    code,_=request('POST','/v1/default/banks/'+bank+'/memories',{'items':[]})
    check('missing_job_denied',code==403,code=code)
    bound_body={'items':[]};bound=job(bank,'retain',bound_body)
    for label,target,body in [('body',bank,{'items':[],'context':'changed'}),('bank',bank+'-other',bound_body)]:
        code,_=request('POST','/v1/default/banks/'+target+'/memories',body,bound)
        check('api_'+label+'_hash_binding',code==409 and DB.get(bound)['rounds']==0,code=code)
    code,_=request('POST','/v1/default/banks/'+bank+'/reflect',bound_body,bound)
    check('api_job_kind_binding',code==409 and DB.get(bound)['rounds']==0,code=code)
    DB.cancel(bound)
    jid,code,response=retain(bank);r=wait_job(jid)
    check('actual_retain_queue_worker_provider_gate',code==200 and r['status']=='COMPLETED' and r['calls']>=1,code=code,response=response,job=r)
    code,doc=request('GET','/v1/default/banks/'+bank+'/documents/fixture-doc')
    check('retain_document_readback',code==200 and doc.get('memory_unit_count')==2,code=code,document=doc)
    before=len(REPORT['fixture_calls']);code,recall=request('POST','/v1/default/banks/'+bank+'/memories/recall',{'query':'fixture port 8123','budget':'low','max_tokens':500})
    check('recall_no_model_job_needed',code==200 and len(REPORT['fixture_calls'])==before and len(recall.get('results',[]))==2,code=code,response=recall)
    jid,code,response=consolidate(bank,max_rounds=2,max_calls=2);r=wait_job(jid)
    check('two_round_same_job_exact_bounds',code==200 and r['status']=='COMPLETED' and r['rounds']==2 and r['calls']==2,code=code,job=r)
    time.sleep(.4);check('no_hidden_post_completion_calls',DB.get(jid)['calls']==2 and len(DB.get(jid)['round_records'])==2)
    MODE['facts']=1
    single=bank+'-single';jid,code,_=retain(single,max_rounds=1,max_calls=1);r=wait_job(jid)
    check('one_round_at_exact_bounds',r['status']=='COMPLETED' and r['rounds']==1 and r['calls']==1,job=r)
    jid,code,_=consolidate(single,max_rounds=1,max_calls=1);r=wait_job(jid)
    check('one_consolidation_round_no_empty_followon',r['status']=='COMPLETED' and r['rounds']==1 and r['calls']==1,job=r)
    MODE['facts']=2
    MODE['busy_until']=time.time()+1.5
    before_rejections=STATS['rejected_busy'];jid,code,_=retain(bank+'-busy');r=wait_job(jid)
    check('known_busy_wait_reuses_same_undispatched_grant',r['status']=='COMPLETED' and r['calls']==1 and STATS['rejected_busy']>before_rejections,job=r,busy_rejections=STATS['rejected_busy']-before_rejections)
    for base_iterations,budget,expected_calls,grounded in [(3,'mid',3,True),(2,'low',1,False),(4,'low',2,False),(6,'low',3,True)]:
        stop();launch(iterations=base_iterations)
        body={'query':'What is the fixture configured port? Cite retained source IDs.','budget':budget,'max_tokens':300,'include':{'facts':{},'tool_calls':{'output':True}}}
        jid=job(bank,'reflect',body,max_rounds=1,max_calls=expected_calls)
        code,response=request('POST','/v1/default/banks/'+bank+'/reflect',body,jid);r=wait_job(jid)
        memories=(response.get('based_on') or {}).get('memories') or []
        check('reflect_matrix_'+str(base_iterations)+'_'+budget,code==200 and r['status']=='COMPLETED' and r['calls']==expected_calls and bool(memories)==grounded,base_iterations=base_iterations,budget=budget,code=code,response=response,job=r,quality='STUB_TRANSPORT_AND_TOOL_FLOW_ONLY')
    # Fresh banks avoid any reuse of a drained backlog.
    for label,limits,reason in [('max_rounds',{'max_rounds':1},'max_rounds'),('max_calls',{'max_calls':1},'max_calls'),('prompt_tokens',{'max_prompt_tokens':19},'prompt_tokens'),('completion_tokens',{'max_completion_tokens':255},'completion_tokens')]:
        b=bank+'-'+label;seed,code,_=retain(b);assert wait_job(seed)['status']=='COMPLETED'
        jid,code,_=consolidate(b,**limits);r=wait_job(jid)
        check('integrated_'+label,r['status']=='BUDGET_EXHAUSTED' and r['reason']==reason,job=r)
    # Queue while no worker exists, terminate actual API process, resume through
    # a fresh process and its real PG scheduler. Same ledger/job survives.
    stop();launch(worker=False)
    jid,code,_=retain(bank+'-restart');r=DB.get(jid)
    check('durable_queued_before_restart',code==200 and r['status']=='ACTIVE' and r['rounds']==1 and r['calls']==0,job=r)
    old_pid=PROCESS.pid;stop(kill=True);launch(worker=True);r=wait_job(jid)
    check('actual_api_and_scheduler_restart',r['status']=='COMPLETED' and r['rounds']==1 and r['calls']==1,old_pid=old_pid,new_pid=PROCESS.pid,job=r)
    stop();launch(worker=False)
    cancelled,code,_=retain(bank+'-cancel')
    cancel_code,cancel_receipt=request('POST','/v1/default/banks/'+bank+'-cancel/jobs/'+cancelled+'/cancel',{})
    check('authenticated_job_cancel_api',cancel_code==200 and cancel_receipt['status']=='CANCELLED')
    expired,code,_=retain(bank+'-deadline',deadline=time.time()+.3)
    time.sleep(.4);stop(kill=True);launch(worker=True)
    time.sleep(1)
    check('cancelled_queued_job_never_calls',DB.get(cancelled)['status']=='CANCELLED' and DB.get(cancelled)['calls']==0,job=DB.get(cancelled))
    check('deadline_queued_job_never_calls',DB.get(expired)['status']=='BUDGET_EXHAUSTED' and DB.get(expired)['calls']==0,job=DB.get(expired))
    # Deliberate loopback backend disconnect: no external model runs.
    MODE['drop']=True
    jid,code,_=retain(bank+'-unknown');r=wait_job(jid);MODE['drop']=False
    check('remote_ambiguous_blocks_job',r['status']=='AMBIGUOUS' and r['calls']==1 and r['completion_charged']==256,job=r)
    stop(kill=True);launch(worker=True);time.sleep(.5)
    check('ambiguous_api_restart_no_replay',DB.get(jid)['status']=='AMBIGUOUS' and DB.get(jid)['calls']==1)
    # Stop the real API/worker after remote settlement but before it can consume
    # that result and commit facts. Signals target only the owned Popen child.
    MODE['delay']=.5
    before=len(REPORT['fixture_calls']);jid,code,_=retain(bank+'-worker-crash')
    deadline=time.monotonic()+20
    while len(REPORT['fixture_calls'])==before and time.monotonic()<deadline:time.sleep(.005)
    assert len(REPORT['fixture_calls'])==before+1
    old_pid=PROCESS.pid;os.kill(old_pid,signal.SIGSTOP)
    deadline=time.monotonic()+6
    while time.monotonic()<deadline:
        r=DB.get(jid)
        if r['call_records'] and r['call_records'][0]['status']=='SETTLED':break
        time.sleep(.02)
    check('actual_worker_stopped_after_remote_settlement',r['call_records'][0]['status']=='SETTLED' and r['status']=='ACTIVE',job=r,pid=old_pid)
    stop(kill=True);MODE['delay']=0
    launch(worker=True);r=wait_job(jid)
    check('actual_worker_crash_requires_reconciliation',r['status']=='AMBIGUOUS' and r['calls']==1 and r['rounds']==1 and len(REPORT['fixture_calls'])==before+1,old_pid=old_pid,new_pid=PROCESS.pid,job=r)
    REPORT['status']='PASS_INTEGRATED_STUB_MODEL_ONLY';save()
except BaseException as exc:
    REPORT['status']='FAIL_IMPLEMENTATION_QUALIFICATION';REPORT['error']={'type':type(exc).__name__,'message':str(exc),'traceback':traceback.format_exc()};save()
    raise
finally:
    stop();COUNTER.stop()
    for server in (gate,backend):server.shutdown();server.server_close()
    REPORT['finished']=datetime.now(timezone.utc).isoformat();REPORT['api_stopped']=PROCESS is None;save()
    print(json.dumps({'result':str(OUT),'status':REPORT['status'],'real_model_calls':0}),flush=True)
