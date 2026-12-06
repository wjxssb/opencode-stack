"""Bounded, content-free Hindsight backlog observations for current ACK scopes."""
from contextlib import closing
import json
import sqlite3
import time
from urllib.parse import quote

from .deliver import bank_id,bank_path
from .epoch import validate
from .scope import FIELDS

COUNTS=('pending_consolidation','failed_consolidation','queued_pending','queued_processing')


def collect(cfg,store,hs,*,deadline_seconds=1.0,max_banks=4):
    deadline=time.monotonic()+min(1.0,max(.001,float(deadline_seconds)))
    cap=min(4,max(1,int(max_banks)))
    result={'state':'UNKNOWN','coverage':'current_epoch_acked_episode_scopes','banks_selected':0,'banks_observed':0,'truncated':False,**{k:None for k in COUNTS}}
    try:
        # A separate read-only connection avoids waiting on the shared Store
        # object's lock/30-second busy timeout inside the one-second status path.
        with closing(sqlite3.connect('file:'+quote(str(store.path))+'?mode=ro',uri=True,timeout=.05)) as db:
            db.execute('PRAGMA query_only=1')
            db.set_progress_handler(lambda: int(time.monotonic()>=deadline),1000)
            row=db.execute("SELECT value FROM meta WHERE key='trusted_epoch'").fetchone()
            epoch=validate(json.loads(row[0])) if row else None
            if not epoch or cfg['hindsight']['service_instance_id']!=epoch['hindsight_namespace']:raise ValueError('epoch_unavailable')
            scopes=db.execute('''SELECT DISTINCT json_extract(d.body_json,'$.metadata.scope')
                FROM deliveries d JOIN episodes e ON e.episode_id=json_extract(d.body_json,'$.metadata.episode_id')
                WHERE d.state='acked' AND d.lane='episodes' AND d.action='retain' AND e.status='current'
                AND json_extract(e.doc_json,'$.trust_epoch_id')=? AND json_extract(d.body_json,'$.metadata.trust_epoch_id')=?
                AND e.revision=json_extract(d.body_json,'$.metadata.revision') LIMIT ?''',
                (epoch['epoch_id'],epoch['epoch_id'],cap+1)).fetchall()
        banks=[]
        for row in scopes:
            scope=json.loads(row[0])
            if not isinstance(scope,dict) or any(f not in scope for f in FIELDS):raise ValueError('scope_incomplete')
            if any(not isinstance(scope[f],str) or not scope[f] for f in FIELDS if f not in ('repo_id','branch')):raise ValueError('scope_invalid')
            if any(scope[f] is not None and not isinstance(scope[f],str) for f in ('repo_id','branch')):raise ValueError('scope_invalid')
            bank=bank_id(cfg['hindsight']['service_instance_id'],scope,'episodes',cfg['hindsight']['privacy_epoch'],trust_epoch_id=epoch['epoch_id'])
            if bank not in banks:banks.append(bank)
        result['truncated']=len(banks)>cap;banks=banks[:cap];result['banks_selected']=len(banks)
        if not banks:return {**result,'state':'NO_CURRENT_ACK_BANKS'}
        sums={k:0 for k in COUNTS}
        def get(path):
            remaining=deadline-time.monotonic()
            if remaining<=0:raise TimeoutError()
            status,body=hs.request('GET',path,timeout=remaining,allow=(200,))
            if status!=200 or not isinstance(body,dict):raise ValueError('invalid_engine_status')
            if time.monotonic()>=deadline:raise TimeoutError()
            return body
        def number(value):
            if type(value) is not int or value<0:raise ValueError('missing_engine_count')
            return value
        for bank in banks:
            stats=get(bank_path(bank,'/stats')) # default short-TTL cache; no refresh/model
            pending=get(bank_path(bank,'/operations?type=consolidation&status=pending&exclude_parents=true&limit=1'))
            processing=get(bank_path(bank,'/operations?type=consolidation&status=processing&exclude_parents=true&limit=1'))
            sums['pending_consolidation']+=number(stats.get('pending_consolidation'))
            sums['failed_consolidation']+=number(stats.get('failed_consolidation'))
            sums['queued_pending']+=number(pending.get('total'))
            sums['queued_processing']+=number(processing.get('total'))
            result['banks_observed']+=1
        return {**result,**sums,'state':'PARTIAL' if result['truncated'] else 'CURRENT'}
    except Exception:
        # Unknown is not an empty queue. Never emit banks, scope, content,
        # queries, raw upstream errors, or partial totals as a complete sum.
        return {**result,'state':'UNKNOWN'}
