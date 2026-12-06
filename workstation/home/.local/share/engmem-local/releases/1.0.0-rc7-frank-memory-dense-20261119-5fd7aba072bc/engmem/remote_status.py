"""Fresh owner- and bank-bound bottom-bar model status; one shared model gate."""
import hashlib
import json
import os
from pathlib import Path
import time
import urllib.request

TTL_MS=60000
REFRESH_SECONDS=20


def source_digest():
    """Location-independent binding for the installed memory Python release."""
    root=Path(__file__).parent
    digest=hashlib.sha256()
    for path in sorted(root.rglob('*.py')):
        relative=path.relative_to(root)
        if 'tests' in relative.parts:continue
        digest.update(str(relative).encode()+b'\0'+hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def publish(cfg,store,reader,*,now=None,gate_status=None):
    from . import config as C
    from .coordinator import configured_epoch
    from .sources.remote_owner import private_json
    observed=int(time.time()*1000) if now is None else now
    remote=cfg['opencode'].get('remote_owner')
    if not isinstance(remote,dict):raise ValueError('remote_status_owner_required')
    owner_id=reader.owner_id
    body={'schema':'engineering-memory-model-selection/3','ownerID':owner_id,
        'ownerEpoch':reader.expected['epoch']['id'],'observedAtUnixMs':observed,
        'expiresAtUnixMs':observed+TTL_MS,'availability':'NOT_PROVEN','selectable':{},'routes':{}}
    proven=True
    try:
        receipt=configured_epoch(cfg)
        if not receipt or receipt!=store.trusted_epoch():raise ValueError('remote_status_epoch_unbound')
        store.bind_privacy_namespace(cfg['hindsight']['service_instance_id'],cfg['hindsight']['privacy_epoch'],verify_only=True)
        actual,_=reader._request('/api/experimental/owner/identity');reader._check(actual)
        proof,_=private_json(remote.get('qualification',''))
        if (proof.get('schema')!='engmem.remote-memory-qualification/v1'
                or proof.get('status')!='PASS_ACTUAL_REMOTE_MEMORY_PIPELINE'
                or proof.get('owner_id')!=owner_id or proof.get('memory_epoch_id')!=receipt['epoch_id']
                or proof.get('memory_receipt_sha256')!=receipt['receipt_sha256']):
            raise ValueError('remote_status_qualification_missing')
        # A new release of proven code on a proven owner and epoch is being verified, not broken: the probe (probe.py) is what
        # says otherwise. A failed one for this code stops it.
        proven=proof.get('memory_source_sha256')==source_digest()
        if not proven:
            from .doctor import _status_file
            last=_status_file(cfg,'probe') or {}
            if last.get('source')==source_digest() and last.get('ok') is False:
                raise ValueError('remote_status_probe_failed: '+str(last.get('failed'))[:160])
        g=cfg['llm_gate']
        if gate_status is None:
            token=C.secret(cfg,g['token_file'])
            request=urllib.request.Request(f"http://{g['listen_host']}:{g['listen_port']}/internal/status",
                headers={'Authorization':'Bearer '+token})
            with urllib.request.urlopen(request,timeout=2) as response:gate_status=json.load(response)
        if not isinstance(gate_status,dict) or gate_status.get('budget_remaining',0)<=0:
            raise ValueError('remote_status_gate_unavailable')
        sample=gate_status.get('sample') or {}
        if sample.get('ready') is not True:raise ValueError('remote_status_model_unready')
        scfg=g.get('selection') or {}
        body.update(availability='AVAILABLE',ownerEpoch=reader.expected['epoch']['id'],default=scfg.get('default'),
            selectable={ref:sorted(choice['variants']) for ref,choice in scfg.get('choices',{}).items()},
            routes={provider:{'filter':row['filter']} for provider,row in scfg.get('routes',{}).items()})
        controls,_=private_json(g['model_selection']['controls'],65536)
        if controls.get('ownerID')!=owner_id:raise ValueError('remote_status_controls_owner_mismatch')
        body['active']=controls.get('model') or body['default']
        from .doctor import health,hops
        state,reason,backlog=health(hops(cfg,store),proven=proven)
        body['health']={'state':state,**({'reason':reason} if reason else {}),**({'backlog':backlog} if backlog else {})}
    except Exception as exc:
        # Name the check that failed (a bare 'ValueError' hid a missing re-qualification for hours, 2026-10-18).
        named=isinstance(exc,ValueError) and str(exc).startswith('remote_status_')
        body.update(availability='NOT_PROVEN',reason=str(exc) if named else type(exc).__name__,selectable={},routes={})
    target=Path(cfg['llm_gate']['model_selection']['status'])
    if target.parent.resolve()!=target.parent:raise ValueError('remote_status_canonical_directory_required')
    temporary=target.with_name(target.name+'.tmp-'+str(os.getpid()))
    fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'w') as output:json.dump(body,output)
    os.replace(temporary,target)
    return body
