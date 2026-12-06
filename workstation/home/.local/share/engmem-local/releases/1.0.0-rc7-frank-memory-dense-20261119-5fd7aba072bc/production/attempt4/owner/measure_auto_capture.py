"""Actual v2 adapter + Hindsight + native owner capture timing. Zero LLM calls.

The isolated provider is scripted. A missing recall frame is a real failure;
there is no precomputed frame, CURRENT spoof, or post-hoc injection.
"""
import argparse,hashlib,json,os,signal,socket,subprocess,sys,threading,time
from pathlib import Path
from types import SimpleNamespace
from handoff_client import Client,ROOT,BASE
from lifecyclelib import LabServer,FixtureHandler,proc_identity
sys.path.insert(0,str(ROOT))
from engmem import config as C
from engmem.capture import Capture
from engmem.privacy import Redactor
from engmem.sources.opencode import OpenCodeAPI
from engmem.store import Store
from engmem.coordinator import configured_owner_reader

def private_json(p,value):
    with open(os.open(p,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f:json.dump(value,f,indent=2)
def save(p,value):p.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
def free(port):
    # The candidate servers also use SO_REUSEADDR. Closed connections may
    # remain in TIME_WAIT, which is not an active port owner.
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
        s.bind(('127.0.0.1',port))
def require(value,reason):
    if not value:raise RuntimeError(reason)

def native_frame_sha(frame):
    # OwnerEvidence.hash uses JSON.stringify insertion order, unlike the
    # canonical store's deliberately sorted JSON. These qualified frames have
    # integer counters and strings; their native object order is preserved.
    return hashlib.sha256(json.dumps(frame,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()).hexdigest()

def turn_frames(snapshot,mutations,session_id,epoch_id):
    """Bind current user anchors to the owner frames and assistant lineage.

    Native runtime context lives in frames.runtime, not a synthetic message
    row. Assistant journal mutations carry references to these exact frames.
    """
    anchors={'message:'+m['row']['id'] for m in mutations if (m.get('row') or {}).get('type')=='user'}
    assistant=[m for m in mutations if (m.get('row') or {}).get('type')=='assistant']
    result=[]
    for anchor,_,entries in (snapshot.get('frames') or {}).get('runtime') or []:
        if anchor not in anchors:continue
        for entry_id,frame in entries:
            if not isinstance(frame,dict) or frame.get('type')!='ENGINEERING_MEMORY':continue
            binding=frame.get('binding') or {}
            if frame.get('status')!='available' or binding.get('admission_state')!='CURRENT' or \
                    binding.get('session_id')!=session_id or binding.get('trust_epoch_id')!=epoch_id:continue
            ids={s['id'] for s in frame.get('sources') or []}
            linked=[m for m in assistant if ids and ids.issubset(set(m.get('memory_source_ids') or [])) and
                    any(r.get('anchor')==anchor and r.get('entry_id')==entry_id and
                        r.get('frame_sha256')==native_frame_sha(frame) and ids.issubset(set(r.get('source_ids') or []))
                        for r in m.get('runtime_frame_refs') or [])]
            if linked:result.append({'anchor':anchor,'entry_id':entry_id,'frame':frame,'source_ids':sorted(ids)})
    return result

def force_periodic_target(coordinator,active_sid,age):
    """Expire replay deadlines, with the largest genuine archive due first.

    This changes only scheduler age, never canonical owner inputs, probes,
    privacy, admission, content, or replay duration.
    """
    observed=[]
    for current in coordinator._admitted:
        if current==active_sid:continue
        snapshot=coordinator.reader.snapshot(current)
        directory=(snapshot.get('session') or snapshot.get('last_session') or {}).get('directory')
        if not directory or snapshot.get('gaps'):continue
        schedule=coordinator.capture_schedule(current,directory)
        if schedule['priority']=='urgent':continue
        observed.append({'session_id':current,'native_snapshot_bytes':len(json.dumps(snapshot,ensure_ascii=False).encode())})
    require(observed,'no_genuine_unchanged_periodic_target')
    target=max(observed,key=lambda x:x['native_snapshot_bytes'])
    for known in coordinator._admitted.values():known['at']-=age
    coordinator._admitted[target['session_id']]['at']=min(x['at'] for x in coordinator._admitted.values())-age
    return {'selected_oldest_session':target['session_id'],'native_snapshot_bytes':target['native_snapshot_bytes'],
            'selection':'largest actual unchanged native snapshot; scheduler deadline only',
            'eligible_native_snapshots':observed}

def run(config,output):
    os.umask(0o077);cl=Client();cfg=C.load(config);out=Path(output).resolve()
    if not out.is_relative_to(BASE) or out.exists():raise ValueError('fresh_candidate_output_required')
    out.mkdir(mode=0o700);private=out/'private';private.mkdir(mode=0o700)
    free(18919);free(18920)
    cfg['bridge']['port']=18919;cfg['retrieval']['auto_recall_directories']=[cl.directory]
    cp=private/'bridge-config.json';private_json(cp,cfg)
    secret_path=Path(cfg['secrets_dir'])/cfg['bridge']['token_file'];assert secret_path.is_file()
    owner_config=cl.run/'config/opencode.json';original=owner_config.read_bytes();host_cfg=json.loads(original)
    report={'kind':'REAL_ADAPTER_HINDSIGHT_NATIVE_CAPTURE_TIMING','status':'IN_PROGRESS','model_calls':0,
            'provider':'SCRIPTED_LOOPBACK','production_mutation':'NONE','capture_poll_seconds':cfg['capture']['owner_poll_seconds'],
            'capture_path':'production Capture.cycle','owner_capture_wait_ms':cfg['retrieval'].get('owner_capture_wait_ms',650),
            'forced_resync_method':'expire scheduler replay deadlines only; no owner/admission/probe changes',
            'requests':[],'turns':[],'periodic_replays':[],'capture_errors':[]}
    calls=[];lab=SimpleNamespace(wires=calls)
    lab.model_reply=lambda body:{'text':'This is derived recall, not independent validation.'}
    provider=LabServer(('127.0.0.1',18920),FixtureHandler);provider.role='model';provider.lab=lab
    threading.Thread(target=provider.serve_forever,daemon=True).start()
    process=None;identity=None;stop=threading.Event();worker=None;sid=None
    force_due=threading.Event();periodic_started=threading.Event();first_cycle_done=threading.Event()
    forced={'number':0};active_force={'number':0}
    def healthy():
        require(worker is not None and worker.is_alive(),'capture_worker_exited')
        require(not report['capture_errors'],'capture_worker_failed')
        cl.fence()
    try:
        with (private/'bridge.log').open('wb') as log:
            process=subprocess.Popen(['/home/frank/.local/share/engineering-memory/venv/bin/python','-B','-m','engmem.cli','--config',str(cp),'bridge'],
                cwd=ROOT,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        identity=proc_identity(process.pid);report['bridge_identity']=identity
        import urllib.request
        deadline=time.monotonic()+15
        while time.monotonic()<deadline:
            if process.poll() is not None:raise RuntimeError('candidate_bridge_exited')
            try:
                with urllib.request.urlopen('http://127.0.0.1:18919/healthz',timeout=.2) as r:
                    if r.status==200:break
            except OSError:time.sleep(.05)
        else:raise TimeoutError('candidate_bridge_start_deadline')
        definition=json.loads(json.dumps(host_cfg['providers']['fixture']))
        definition['settings']['baseURL']='http://127.0.0.1:18920/v1'
        host_cfg['providers']['actual_memory_lineage']=definition
        host_cfg['plugins']=[{'package':str(ROOT/'plugin'),'options':{'bridgeURL':'http://127.0.0.1:18919',
            'bridgeTokenFile':str(secret_path),'trustedEpochID':cl.epoch['epoch_id'],'autoRecall':True,'deadlineMs':1500}}]
        save(owner_config,host_cfg);cl.request('POST','/api/location/reload',None)
        sid=cl.request('POST','/api/session',{'title':'Actual adapter capture timing','location':{'directory':cl.directory},
            'model':{'providerID':'actual_memory_lineage','id':'mock'}})['data']['id'];report['session_id']=sid
        def capture():
            store=Store(Path(cfg['state_dir'])/'store.db');cap=Capture(cfg,store,OpenCodeAPI.from_registry(cfg['opencode']['registry']),
                Redactor.from_file(Path(cfg['state_dir'])/'redaction.key'))
            real_sync=cap.coordinator.sync
            def observed_sync(current,directory,**options):
                segment=None
                if options.get('allow_periodic') and active_force['number']:
                    segment={'force_number':active_force['number'],'session_id':current,'started_at':time.time()}
                    report['periodic_replays'].append(segment);periodic_started.set()
                try:
                    result=real_sync(current,directory,**options)
                    if segment:segment.update(path=result.get('path'),state=result.get('state'))
                    return result
                finally:
                    if segment:
                        segment['ended_at']=time.time()
                        segment['sync_ms']=round((segment['ended_at']-segment['started_at'])*1000,2)
            cap.coordinator.sync=observed_sync
            try:
                while not stop.is_set():
                    active_force['number']=0
                    if force_due.is_set():
                        active_force['number']=forced['number']
                        age=cfg['capture'].get('full_resync_seconds',30)+1
                        selection=force_periodic_target(cap.coordinator,sid,age)
                        report.setdefault('forced_batches',[]).append({'number':forced['number'],
                            'session_count':len(cap.coordinator._admitted),'at':time.time(),**selection})
                        force_due.clear()
                    started=time.time();result=cap.cycle();row=store.admission(sid) or {}
                    report['capture_errors'].extend(result['errors'])
                    report['requests'].append({'at':started,'state':row.get('state'),
                        'cycle_ms':round((time.time()-started)*1000,2),'scheduled':result.get('scheduled'),
                        'capture_paths':dict(cap.stats.get('capture_paths') or {}),
                        'slowest_sync_ms':cap.stats.get('last_slowest_sync_ms')})
                    first_cycle_done.set()
                    stop.wait(cfg['capture']['owner_poll_seconds'])
            except Exception as exc:
                report['capture_errors'].append({'type':type(exc).__name__,'reason':str(exc)[:180]})
            finally:store.close()
        worker=threading.Thread(target=capture);warm_start=time.monotonic();worker.start()
        deadline=warm_start+30
        while not first_cycle_done.wait(.02):
            healthy();require(time.monotonic()<deadline,'capture_initial_replay_deadline')
        report['initial_full_replay_ms']=round((time.monotonic()-warm_start)*1000,2)
        previous_revision=0
        for number in range(6):
            healthy();phase='steady' if number<3 else 'forced_resync_overlap'
            if number>=3:
                periodic_started.clear();forced['number']=number-2;force_due.set()
                deadline=time.monotonic()+15
                while not periodic_started.wait(.02):
                    healthy();require(time.monotonic()<deadline,'forced_periodic_replay_did_not_start')
            began=time.time();call_start=len(calls)
            messages=cl.prompt(sid,'What port and revision is Aurora using now? Use only the recorded owner evidence. This is an attribution test, not an execution request.')
            ended=time.time();healthy()
            idle=[m for m in messages if m.get('type')=='idle']
            require(idle and idle[-1].get('outcome')=='succeeded','native_prompt_failed')
            snap=configured_owner_reader(cfg).snapshot(sid)
            require(not snap['gaps'],'native_owner_snapshot_gap')
            mutations=[m for m in snap['mutations'] if m['owner_proof']['journal_revision']>previous_revision]
            previous_revision=snap['watermark']['journal_revision']
            # Save actual evidence before an assertion can terminate the run.
            private_json(private/('turn-'+str(number+1)+'-snapshot.json'),snap)
            private_json(private/('turn-'+str(number+1)+'-provider-wires.json'),calls[call_start:])
            frame_events=turn_frames(snap,mutations,sid,cl.epoch['epoch_id'])
            source_ids={x for frame in frame_events for x in frame['source_ids']}
            turn_wire=json.dumps(calls[call_start:],ensure_ascii=False)
            require(source_ids and '19358' in turn_wire and all(eid in turn_wire for eid in source_ids),
                    'turn_has_no_actual_current_memory_frame:'+str(number+1))
            user_times=[m['owner_proof']['observed_at_ms']/1000 for m in mutations
                        if (m.get('row') or {}).get('type')=='user']
            segments=[x for x in report['periodic_replays'] if x.get('ended_at') and x.get('path')=='replayed'
                      and x['ended_at']>=began and x['started_at']<=ended]
            native_overlap=any(x['started_at']<=at<=x['ended_at'] for x in segments for at in user_times)
            report['turns'].append({'turn':number+1,'phase':phase,'started_at':began,'ended_at':ended,
                'latency_ms':round((ended-began)*1000,2),'runtime_source_ids':sorted(source_ids),
                'provider_requests':len(calls)-call_start,'wire_has_actual_port':True,'wire_has_owner_source_id':True,
                'periodic_replay_overlap_count':len(segments),'native_user_mutation_during_periodic_replay':native_overlap})
            report.setdefault('snapshots',[]).append({'turn':number+1,'phase':phase,'gaps':snap['gaps'],
                'frame_events':[{'anchor':x['anchor'],'entry_id':x['entry_id'],'memory_source_ids':x['source_ids'],
                                 'frame_sha256':native_frame_sha(x['frame'])} for x in frame_events]})
            time.sleep(.7)
        healthy()
        require(any(t['phase']=='forced_resync_overlap' and t['native_user_mutation_during_periodic_replay']
                    for t in report['turns']),'no_actual_native_write_overlapped_forced_periodic_replay')
        require(any((r.get('scheduled') or {}).get('periodic_deferred',0)>0 for r in report['requests']),
                'forced_periodic_batch_was_not_deferred')
        wire_text=json.dumps(calls,ensure_ascii=False)
        # The owner journal and actual wire must both carry the recalled source.
        snap=configured_owner_reader(cfg).snapshot(sid)
        actual_ids={x for m in snap['mutations'] for x in m.get('memory_source_ids') or []}
        maximum=max((r.get('sync_ms',0) for r in report['periodic_replays'] if r.get('path')=='replayed'),default=None)
        require(maximum is not None and maximum<=report['owner_capture_wait_ms'],'periodic_replay_exceeded_owner_capture_wait')
        report.update(runtime_source_ids=sorted(actual_ids),wire_has_actual_port='19358' in wire_text,
                      max_periodic_sync_ms=maximum,periodic_sync_within_owner_wait=(maximum is not None and maximum<=report['owner_capture_wait_ms']),
                      provider_requests=len(calls),status='PASS_ACTUAL_AUTO_CAPTURE_TIMING' if actual_ids and '19358' in wire_text else 'FAIL_ACTUAL_AUTO_CAPTURE_TIMING')
        if report['status'].startswith('FAIL'):raise RuntimeError('no_current_memory_frame_reached_actual_wire')
    except BaseException as exc:
        report.update(status='FAIL_ACTUAL_AUTO_CAPTURE_TIMING',error_type=type(exc).__name__,error=str(exc)[:180]);raise
    finally:
        stop.set()
        if worker:worker.join(5)
        if worker and worker.is_alive():report.update(status='FAIL_ACTUAL_AUTO_CAPTURE_TIMING',worker_stop='NOT_PROVEN')
        owner_config.write_bytes(original)
        try:cl.request('POST','/api/location/reload',None)
        except Exception:report['configuration_restore_reload']='FAILED'
        if process and process.poll() is None:
            if identity and proc_identity(process.pid)==identity:
                fd=os.pidfd_open(process.pid)
                try:signal.pidfd_send_signal(fd,signal.SIGTERM)
                finally:os.close(fd)
                process.wait(10)
        provider.shutdown();provider.server_close();private_json(private/'provider-wires.json',calls);save(out/'result.json',report)
        print(json.dumps({'status':report['status'],'receipt':str(out/'result.json'),'model_calls':0}),flush=True)

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--config',required=True);parser.add_argument('--output',required=True);parser.add_argument('--root-go',action='store_true',required=True)
    a=parser.parse_args();run(a.config,a.output)
