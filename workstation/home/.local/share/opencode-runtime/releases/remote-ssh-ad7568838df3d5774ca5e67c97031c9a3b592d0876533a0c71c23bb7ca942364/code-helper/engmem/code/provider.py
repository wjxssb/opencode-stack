"""Current-code provider: real TypeScript LS and isolated Jedi, bounded and read-only.

Code frames must not be served from the bridge's history TTL cache. Each successful
query verifies source bytes before/after and reports a dependency manifest identity.
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
from ..scope import canonical_remote, stable_id
from .snapshot import qualify,identity,mounts

HOME=Path.home()
TS_MODULE=str(HOME/'.local/share/engineering-memory/node/node_modules/typescript')
TSGRAPH=str(Path(__file__).with_name('tsgraph.mjs'))
PACKAGE_ROOT=str(Path(__file__).resolve().parents[2])
STOP=set('this that with from into have will what when where which there their about would could should while return value values class function method module script error errors config option options string number object array true false null none self time data file files path paths line lines test tests code callers callees calls depends impact change changes safely safe'.split())
PATH_RE=re.compile(r'(?:~|/home/[A-Za-z0-9_.-]+)(?:/[A-Za-z0-9_.@+-]+)+')
SYMBOL_RE=re.compile(r'`([A-Za-z_][A-Za-z0-9_.#]{2,})`|\b([a-z]+[A-Z][A-Za-z0-9]*|[A-Za-z]+_[A-Za-z0-9_]+|[A-Z][a-z]+[A-Z][A-Za-z0-9]*)\b|\b([A-Za-z_][A-Za-z0-9_]{3,})\(')


def left(deadline):
    seconds=deadline-time.monotonic()
    if seconds<=0:raise TimeoutError('code_query_deadline')
    return seconds


def git(root,*args,deadline=None):
    try:
        timeout=min(1.0,left(deadline)) if deadline else 1.0
        result=subprocess.run(['git','-C',str(root),*args],capture_output=True,text=True,timeout=timeout,
                              env={**os.environ,'GIT_OPTIONAL_LOCKS':'0','GIT_TERMINAL_PROMPT':'0'})
        return result.stdout.strip() if result.returncode==0 else None
    except OSError:return None


def symbols_in(query):
    out=[]
    for match in SYMBOL_RE.finditer(query):
        symbol=next(g for g in match.groups() if g).split('.')[-1].lstrip('#')
        if symbol.lower() not in STOP and symbol not in out and len(symbol)>=3:out.append(symbol)
    return out[:4]


def roots_for(directory,query,deadline=None,allowed_roots=()):
    roots=[]
    allowed={str(Path(p).resolve()) for p in allowed_roots}
    for index,candidate in enumerate([directory]+PATH_RE.findall(query)):
        p=Path(candidate).expanduser()
        while p!=p.parent and not p.exists():p=p.parent
        if p.is_file():p=p.parent
        top=git(p,'rev-parse','--show-toplevel',deadline=deadline) if p.exists() else None
        if top:
            top=str(Path(top).resolve())
            if index==0:allowed.add(top)
            if top in allowed and top not in roots and Path(top)!=HOME:roots.append(top)
        if len(roots)==2:break
    return roots


class TSServer:
    def __init__(self,max_files=4000):
        self.lock=threading.Lock();self.p=None;self.i=0;self.max_files=max_files
    def _stop(self):
        p,self.p=self.p,None
        if p is not None:
            # The shared snapshot helper belongs to the TS request's process
            # group, so an expired request cannot leave a read worker behind.
            try:
                if os.environ.get('ENGMEM_CODE_PARENT_PROCESS_GROUP')=='1':p.kill()
                else:os.killpg(p.pid,signal.SIGKILL)
            except ProcessLookupError:pass
            p.wait(timeout=2)
            for stream in (p.stdin,p.stdout):stream.close()
    def close(self):
        with self.lock:self._stop()
    def ask(self,req,timeout):
        deadline=time.monotonic()+timeout
        if not self.lock.acquire(timeout=left(deadline)):raise TimeoutError('code_worker_busy')
        try:
            if self.p is None or self.p.poll() is not None:
                self._stop()
                env={**os.environ,'ENGMEM_TYPESCRIPT':TS_MODULE,'ENGMEM_CODE_MAX_FILES':str(self.max_files),
                     'ENGMEM_SNAPSHOT_PYTHON':sys.executable,'ENGMEM_PACKAGE_ROOT':PACKAGE_ROOT,
                     'NODE_OPTIONS':'--max-old-space-size=768'}
                self.p=subprocess.Popen([os.environ.get('ENGMEM_CODE_NODE','node'),TSGRAPH],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=env,
                    start_new_session=os.environ.get('ENGMEM_CODE_PARENT_PROCESS_GROUP')!='1')
            self.i+=1;request={**req,'id':self.i}
            self.p.stdin.write((json.dumps(request)+'\n').encode());self.p.stdin.flush()
            raw=b''
            while b'\n' not in raw:
                if not select.select([self.p.stdout],[],[],left(deadline))[0]:raise TimeoutError('code_query_deadline')
                data=os.read(self.p.stdout.fileno(),65536)
                if not data:raise RuntimeError('code_worker_exited')
                raw+=data
                if len(raw)>16*1024*1024:raise ValueError('code_response_limit')
            result=json.loads(raw)
            if result.get('id')!=self.i:raise ValueError('code_response_identity_mismatch')
            return result
        except Exception:
            self._stop();raise
        finally:self.lock.release()


class CodeProvider:
    def __init__(self,cfg):
        # A remote directory cannot authorize reads of the same local path.
        # Remote code needs its own owner-bound source adapter before enabling
        # this provider; the bridge reports this provider as unavailable.
        if 'remote_owner' in cfg.get('opencode',{}):
            raise ValueError('remote_code_source_adapter_required')
        self.cfg=cfg
        self.enabled=cfg.get('code',{}).get('enabled',True)
        self.max_files=cfg.get('code',{}).get('max_files',4000)
        if type(self.max_files) is not int or not 1<=self.max_files<=10000:raise ValueError('invalid_code_file_bound')
        self.ts=TSServer(self.max_files)
        self.py_lock=threading.Lock()
        self.stats_lock=threading.Lock()
        self.stats={'queries':0,'current':0,'pending':0,'unavailable':0,'empty':0,'disabled':0,'timeouts':0,
                    'qualified_symlinks':0,'rejected_symlinks':0,'last':None}
        self.max_items=12
        self.cache_root=Path(cfg.get('state_dir',str(HOME/'.local/state/engineering-memory')))/'code-query-cache'
    def close(self):self.ts.close()

    def status(self):
        """Counters and one content-free receipt; no source/query text or cache."""
        with self.stats_lock:return json.loads(json.dumps(self.stats))

    def context(self,directory,query,limit=3,budget_s=1.2,scope=None):
        started=time.monotonic()
        rows=self._context(directory,query,limit,budget_s,scope)
        items=[i for i,s in rows]
        state=('disabled' if not self.enabled else 'current' if any(i.get('freshness')=='current' for i in items)
               else 'pending' if any(i.get('status')=='pending' for i in items)
               else 'unavailable' if items else 'empty')
        latest=next((i for i in items if i.get('freshness')=='current'),items[-1] if items else {})
        reason=latest.get('reason')
        rejection=int(isinstance(reason,str) and reason.startswith('source_') and any(x in reason for x in ('symlink','target','mount','scope_escape')))
        with self.stats_lock:
            self.stats['queries']+=1;self.stats[state]+=1
            self.stats['timeouts']+=int(reason=='code_query_deadline')
            self.stats['qualified_symlinks']+=latest.get('qualified_symlink_count',0)
            self.stats['rejected_symlinks']+=latest.get('rejected_symlink_count',rejection)
            self.stats['last']={'state':state.upper(),'latency_ms':round((time.monotonic()-started)*1000,2),
                                'snapshot_generation':latest.get('snapshot_identity'),
                                'files_considered':latest.get('files_considered'),
                                'qualified_symlink_count':latest.get('qualified_symlink_count',0),
                                'rejected_symlink_count':latest.get('rejected_symlink_count',rejection),
                                'reason':reason}
        return rows

    def _lang_of(self,root,symbol,deadline):
        # Include new/untracked source files; git grep silently omitted those.
        result=git(root,'ls-files','--cached','--others','--exclude-standard','--','*.py',deadline=deadline) or ''
        pattern=re.compile(rb'^\s*(?:async\s+)?def\s+'+re.escape(symbol.encode())+rb'\b',re.M)
        root_path=Path(root);root_stat=root_path.stat();mount_points=mounts()
        for rel in result.splitlines()[:self.max_files]:
            left(deadline);p=Path(root)/rel
            if not p.exists() and not p.is_symlink():continue
            if not p.resolve().is_relative_to(Path(root)):continue
            try:
                before=qualify(root_path,p,root_stat,mount_points)
                if before['target_stat']['size']>4*1024*1024:continue
                fd=os.open(before['resolved_realpath'],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
                try:
                    if identity(os.fstat(fd))!=before['target_stat']:raise ValueError('source_changed_during_snapshot')
                    raw=os.read(fd,4*1024*1024+1)
                    if identity(os.fstat(fd))!=before['target_stat']:raise ValueError('source_changed_during_snapshot')
                finally:os.close(fd)
                if qualify(root_path,p,root_stat,mount_points)!=before:raise ValueError('source_changed_during_snapshot')
                if pattern.search(raw):return 'py'
            except OSError:continue
        return 'ts'

    def _freshness(self,root,deadline):
        return {'head':git(root,'rev-parse','HEAD',deadline=deadline),
                'branch':git(root,'rev-parse','--abbrev-ref','HEAD',deadline=deadline),
                'worktree':str(Path(root).resolve()),
                'dirty_status_sha256':hashlib.sha256((git(root,'status','--porcelain=v1','--untracked-files=all',deadline=deadline) or '').encode()).hexdigest(),
                'git_common_dir':git(root,'rev-parse','--path-format=absolute','--git-common-dir',deadline=deadline)}

    def _scope(self,root,fresh,deadline,trust_domain):
        account=self.cfg.get('account_id')
        if not isinstance(account,str) or not account:raise ValueError('code_account_scope_required')
        remote=git(root,'remote','get-url','origin',deadline=deadline)
        identity=canonical_remote(remote) if remote else 'local-git:'+root
        return {'account_id':account,'project_id':stable_id('project',account,identity),
                'workspace_id':stable_id('workspace',account,root,trust_domain),
                'repo_id':stable_id('repo',account,identity),'branch':fresh['branch'],
                'worktree_id':stable_id('worktree',account,identity,root,trust_domain),'trust_domain':trust_domain}

    def _query_py(self,root,symbol,timeout,to=None):
        deadline=time.monotonic()+timeout
        if not self.py_lock.acquire(timeout=left(deadline)):raise TimeoutError('code_worker_busy')
        try:
            self.cache_root.mkdir(parents=True,exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='request-',dir=self.cache_root) as scratch:
                dependencies=os.environ.get('ENGMEM_CODE_DEPENDENCY_ROOT')
                env={**os.environ,'PYTHONDONTWRITEBYTECODE':'1','PYTHONPATH':os.pathsep.join(p for p in (PACKAGE_ROOT,dependencies) if p),
                     'ENGMEM_CODE_CACHE_ROOT':scratch,'XDG_CACHE_HOME':scratch}
                proc=subprocess.Popen([sys.executable,'-B','-m','engmem.code.pyworker'],cwd=PACKAGE_ROOT,
                    stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=env)
                try:
                    raw,_=proc.communicate(json.dumps({'id':1,'root':root,'name':symbol,'to':to,'depth':2,
                                                       'limit':2,'max_files':self.max_files}).encode(),timeout=left(deadline))
                    if len(raw)>16*1024*1024:raise ValueError('code_response_limit')
                    result=json.loads(raw)
                    if result.get('id')!=1:raise ValueError('code_response_identity_mismatch')
                    return result
                finally:
                    if proc.poll() is None:proc.kill()
                    proc.wait(timeout=2)
                    for stream in (proc.stdin,proc.stdout):stream.close()
        finally:self.py_lock.release()

    def _context(self,directory,query,limit=3,budget_s=1.2,scope=None):
        if not self.enabled:return []
        if not isinstance(query,str) or not isinstance(directory,str) or not 0<budget_s<=60 or not 1<=limit<=12:
            return [({'status':'unavailable','freshness':'unknown','reason':'invalid_code_query'},[])]
        deadline=time.monotonic()+budget_s;out=[]
        try:
            roots,syms=roots_for(directory,query,deadline,self.cfg.get('code',{}).get('allowed_roots',[])),symbols_in(query)
            bound=scope.as_dict() if hasattr(scope,'as_dict') else scope
            trust_domain=bound.get('trust_domain','host') if isinstance(bound,dict) else 'host'
            for root in roots:
                before=self._freshness(root,deadline)
                namespace=self._scope(root,before,deadline,trust_domain)
                if bound is not None and root==roots[0] and (not isinstance(bound,dict) or any(bound.get(k)!=v for k,v in namespace.items())):
                    raise ValueError('code_source_scope_mismatch')
                for sym in syms:
                    if len(out)>=limit:return out[:limit]
                    language=self._lang_of(root,sym,deadline)
                    to=syms[1] if len(syms)>1 and sym==syms[0] and re.search(r'\bpath\b|路径',query,re.I) else None
                    result=(self._query_py(root,sym,left(deadline),to) if language=='py' else
                            self.ts.ask({'op':'context','root':root,'name':sym,'to':to,'depth':2,'limit':2},left(deadline)))
                    if not result.get('ok'):
                        reason=result.get('error')
                        if reason not in ('source_budget_exceeded','too_many_files','source_changed_during_query','source_symlink_not_qualified') and not (isinstance(reason,str) and reason.startswith('source_')):
                            reason='code_analysis_failed'
                        out.append(({'root':root,'symbol':sym,'status':'unavailable','freshness':'unknown','reason':reason},[]));continue
                    if not result.get('found'):continue
                    after=self._freshness(root,deadline)
                    if before!=after:raise ValueError('worktree_identity_changed_during_query')
                    manifest=result['consulted']
                    for row in result['results']:
                        used={row['definition']['file']}
                        for field in ('callers','callees','references','impact','path'):
                            used.update(x.get('file') for x in (row.get(field) or []) if not x.get('external'))
                        sources=[{**namespace,'id':f'code:{root}:{name}@{manifest[name]}','source_system':'current_source',
                                  'source_record_id':name,'source_hash':manifest[name],'canonical_session_id':None,
                                  'event_time':None,'evidence_class':'CURRENT_SOURCE',
                                  'source_identity':{**result.get('source_evidence',{}).get(name,{}),
                                      'repository_identity':{'repo_id':namespace['repo_id'],'root':root},
                                      'branch_worktree_identity':{'head':after['head'],'branch':after['branch'],'worktree_id':namespace['worktree_id']},
                                      'snapshot_generation':result.get('snapshot_identity',result['manifest_hash'])},
                                  'snapshot_generation':result.get('snapshot_identity',result['manifest_hash'])} for name in sorted(x for x in used if x in manifest)]
                        item={'root':root,'scope':namespace,**after,'symbol':row['name'],'kind':row['kind'],'engine':result['frontend'],
                              'language':'python' if language=='py' else 'js/ts','freshness':'current',
                              'basis':'byte-hashed project/dependency snapshot verified before and after analysis',
                              'dependency_manifest_hash':result['manifest_hash'],'verified_dependency_count':len(manifest),
                              'snapshot_identity':result.get('snapshot_identity',result['manifest_hash']),
                              'compiler_project_roots':result.get('compiler_project_roots'),
                              'compiler_project_source_count':result.get('compiler_project_source_count'),
                              'files_considered':result.get('files_considered',len(manifest)),
                              'logical_code_source_count':result.get('logical_code_source_count'),
                              'physical_code_source_count':result.get('physical_code_source_count'),
                              'configuration_file_count':result.get('configuration_file_count'),
                              'compiler_dependency_count':result.get('compiler_dependency_count'),
                              'qualified_symlink_count':result.get('qualified_symlink_count',0),
                              'rejected_symlink_count':result.get('rejected_symlink_count',0),
                              'qualified_symlinks':[{**e,'repository_identity':{'repo_id':namespace['repo_id'],'root':root},
                                  'branch_worktree_identity':{'head':after['head'],'branch':after['branch'],'worktree_id':namespace['worktree_id']},
                                  'snapshot_generation':result.get('snapshot_identity',result['manifest_hash'])}
                                  for e in result.get('source_evidence',{}).values() if e.get('link_hops')],
                              'worker_identity':result.get('worker_identity'),
                              'definition':row['definition'],'callers':row['callers'][:self.max_items],
                              'callers_total':len(row['callers']),'callees':[x for x in row['callees'] if not x.get('external')][:self.max_items],
                              'references':row.get('references',[])[:self.max_items],
                              'impact_2hop':len(row['impact']),'impact_sample':row['impact'][:8],
                              'source_ids':[s['id'] for s in sources],'complete':False,'ambiguous_symbol':result.get('ambiguity',False),
                              'unknowns':row.get('unknowns',result.get('unknowns',[]))[:12],
                              'unknown':'dynamic dispatch, reflection, runtime registration and external Python dependencies are not proven complete'}
                        if to:item.update(path=row.get('path'),path_status='resolved' if row.get('path') is not None else 'UNKNOWN')
                        out.append((item,sources))
            return out[:limit]
        except (TimeoutError,subprocess.TimeoutExpired):
            return out[:limit-1]+[({'status':'pending','freshness':'unknown','reason':'code_query_deadline'},[])]
        except Exception as exc:
            return out[:limit-1]+[({'status':'unavailable','freshness':'unknown','reason':type(exc).__name__},[])]
