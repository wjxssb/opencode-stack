"""Current source analysis from one pinned native owner; no receiver file reads."""
from __future__ import annotations
import copy
import threading
import time


class RemoteCodeProvider:
    remote = True

    def __init__(self,cfg,owner):
        if not getattr(owner,'remote',False) or not owner.epoch:
            raise ValueError('remote_code_qualified_owner_required')
        self.cfg,self.owner=cfg,owner
        self.enabled=cfg.get('code',{}).get('enabled',True)
        self.lock=threading.Lock()
        self.stats={'queries':0,'current':0,'unavailable':0,'last':None}

    def close(self):pass

    def status(self):
        with self.lock:return copy.deepcopy(self.stats)

    def context(self,directory,query,limit=3,budget_s=1.2,scope=None,session_id=None):
        from ..bridge import _recall_deadline
        started=time.monotonic();rows=[];reason=None;deadline=None
        previous_deadline=getattr(_recall_deadline,'at',None)
        try:
            if not self.enabled:return []
            bound=scope.as_dict() if hasattr(scope,'as_dict') else scope
            if (not isinstance(session_id,str) or not isinstance(query,str) or not query
                    or len(query.encode())>16384 or type(limit) is not int or not 1<=limit<=12
                    or not 0<budget_s<=25 or not isinstance(bound,dict)):
                raise ValueError('remote_code_request_invalid')
            # Pool workers do not inherit the recall thread's local deadline.
            # Scope checks and the native request share this provider budget.
            deadline=started+budget_s
            _recall_deadline.at=min(deadline,previous_deadline) if previous_deadline is not None else deadline
            deadline=_recall_deadline.at
            before=self.owner.scope_for(self.cfg['account_id'],directory,session_id)
            if before.as_dict()!=bound:raise ValueError('remote_code_scope_changed')
            remaining=deadline-time.monotonic()
            if remaining<=0:raise TimeoutError('remote_code_deadline')
            value,_=self.owner._request('/api/experimental/owner/code',{
                'owner_id':self.owner.owner_id,'epoch_id':self.owner.expected['epoch']['id'],
                'session_id':session_id,'directory':directory,'scope':bound,'query':query,
                'limit':limit,'budget_ms':max(1,int(remaining*1000))},timeout=remaining)
            self.owner._check(value.get('owner'))
            if (value.get('schema')!='opencode-owner-code/v1' or value.get('session_id')!=session_id
                    or value.get('directory')!=directory or value.get('scope')!=bound
                    or not isinstance(value.get('rows'),list) or len(value['rows'])>limit
                    or not isinstance(value.get('helper_digest'),str)):
                raise ValueError('remote_code_response_binding_invalid')
            if time.monotonic()>=deadline:raise TimeoutError('remote_code_deadline')
            after=self.owner.scope_for(self.cfg['account_id'],directory,session_id)
            if after!=before:raise ValueError('remote_code_scope_changed')
            for pair in value['rows']:
                if (not isinstance(pair,list) or len(pair)!=2 or not isinstance(pair[0],dict)
                        or not isinstance(pair[1],list)):
                    raise ValueError('remote_code_response_rows_invalid')
                item,refs=copy.deepcopy(pair)
                if item.get('freshness')=='current':
                    if item.get('scope')!=bound or not refs:raise ValueError('remote_code_source_scope_invalid')
                    ids={}
                    for ref in refs:
                        if not isinstance(ref,dict) or any(ref.get(k)!=v for k,v in bound.items()):
                            raise ValueError('remote_code_source_scope_invalid')
                        old=ref['id'];ids[old]=f"code-owner:{self.owner.owner_id}:{old}"
                        ref['id']=ids[old];ref['owner_id']=self.owner.owner_id
                        ref['owner_epoch']=self.owner.expected['epoch']['id']
                    item['source_ids']=[ids[i] for i in item.get('source_ids',[])];item['owner_id']=self.owner.owner_id
                    item['owner_epoch']=self.owner.expected['epoch']['id'];item['helper_digest']=value['helper_digest']
                rows.append((item,refs))
            if time.monotonic()>=deadline:raise TimeoutError('remote_code_deadline')
            return rows
        except Exception as exc:
            rows=[]
            expired=isinstance(exc,TimeoutError) or (deadline is not None and time.monotonic()>=deadline)
            reason='TimeoutError' if expired else type(exc).__name__
            return [({'status':'unavailable','freshness':'unknown','reason':'code_query_deadline' if expired else 'remote_code_'+reason},[])]
        finally:
            _recall_deadline.at=previous_deadline
            with self.lock:
                current=any(i.get('freshness')=='current' for i,_ in rows)
                self.stats['queries']+=1;self.stats['current' if current else 'unavailable']+=1
                self.stats['last']={'state':'CURRENT' if current else 'UNAVAILABLE',
                    'latency_ms':round((time.monotonic()-started)*1000,2),'reason':reason}
