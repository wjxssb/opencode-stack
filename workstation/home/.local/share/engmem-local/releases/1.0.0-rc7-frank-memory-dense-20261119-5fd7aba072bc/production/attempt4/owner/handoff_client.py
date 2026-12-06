"""Bounded control of the existing isolated qualification host, never production."""
import base64
import hashlib
import json
import os
from pathlib import Path
import time
import urllib.request

BASE=Path(__file__).resolve().parent
ROOT=BASE.parents[2]

def sha(path):return hashlib.sha256(Path(path).read_bytes()).hexdigest()

class Client:
    def __init__(self,ready=None):
        self.ready=json.loads(Path(ready or BASE/'evidence/gold-ready.json').read_text())
        private=Path(self.ready['private_control_file'])
        if not private.resolve().is_relative_to(BASE/'state') or private.stat().st_mode & 0o077:
            raise ValueError('private_candidate_control_required')
        self.control=json.loads(private.read_text())
        self.run=private.parent;self.epoch=self.ready['epoch']
        self.directory=self.ready['project_partitions']['train']
        self.scope=self.ready['scope_partitions']['train']
        self.auth='Basic '+base64.b64encode(('opencode:'+self.control['password']).encode()).decode()
        self.opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.fence()

    def fence(self):
        i=self.control['identity'];raw=Path(f'/proc/{i["pid"]}/stat').read_text().split(') ',1)[1].split()
        actual={'pid':i['pid'],'start_ticks':int(raw[19]),'exe':os.readlink(f'/proc/{i["pid"]}/exe')}
        if actual!=i or sha(f'/proc/{i["pid"]}/exe')!=self.epoch['owner']['binary_sha256']:
            raise RuntimeError('candidate_owner_identity_changed')
        if sha(self.ready['operator_binding'])!=self.epoch['owner']['operator_binding_sha256']:
            raise RuntimeError('operator_binding_changed')
        paths=[*ROOT.glob('engmem/**/*.py'),ROOT/'plugin/server.mjs']
        digest=hashlib.sha256(json.dumps([(str(p.relative_to(ROOT)),sha(p)) for p in sorted(paths)],separators=(',',':')).encode()).hexdigest()
        if digest!=self.epoch['memory_release']['engmem_tree_sha256']:
            raise RuntimeError('frozen_memory_source_changed')

    def request(self,method,path,body=None,timeout=20):
        if not path.startswith('/api/'):raise ValueError('candidate_api_path_required')
        request=urllib.request.Request(f'http://127.0.0.1:{self.control["port"]}'+path,method=method,
            data=None if body is None else json.dumps(body).encode(),headers={'Authorization':self.auth,'Content-Type':'application/json'})
        with self.opener.open(request,timeout=timeout) as response:
            raw=response.read(16_000_001)
            if len(raw)>16_000_000:raise ValueError('candidate_response_bound')
            return json.loads(raw) if raw else None

    def messages(self,sid):return self.request('GET',f'/api/session/{sid}/message?limit=200&order=asc')['data']

    def prompt(self,sid,text,timeout=40):
        before={m['id'] for m in self.messages(sid)}
        self.request('POST',f'/api/session/{sid}/prompt',{'text':text})
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            messages=self.messages(sid);new=[m for m in messages if m['id'] not in before]
            if any(m.get('type')=='idle' for m in new):return messages
            time.sleep(.1)
        raise RuntimeError('candidate_native_idle_deadline')
