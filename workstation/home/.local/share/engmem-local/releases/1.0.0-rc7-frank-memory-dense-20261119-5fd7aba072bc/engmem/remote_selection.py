"""Immutable per-bank model pick, served by the existing single shared gate."""
import copy
import json
import threading
from pathlib import Path

# One owner reader per (registry, owner identity, epoch, continuation), kept across jobs: its journal cache makes the
# next job's admission check of the same session incremental. 2026-10-20: a fresh reader per job re-read a long
# session's whole material inside the gate (20-30 s and ~500 MB transient per retain job; the gate was OOM-killed at
# 512 MB seven times). Identity is still re-verified on every job (reader._identity()); an owner restart is followed
# exactly as before (the reader re-pins itself); a different owner identity gets its own reader.
_READERS = {}
_READERS_LOCK = threading.Lock()
_READERS_KEPT = 4


def _shared_reader(registry, binding, epoch):
    from .sources.remote_owner import RemoteOwnerReader, identity_key
    key = (str(registry), json.dumps(identity_key(binding['owner']), sort_keys=True, default=str),
           epoch['epoch_id'], json.dumps(binding.get('continuation'), sort_keys=True, default=str))
    with _READERS_LOCK:
        reader = _READERS.pop(key, None)
        if reader is None:
            reader = RemoteOwnerReader.from_registry(registry, expected_identity=binding['owner'], epoch=epoch,
                                                     continuation=binding.get('continuation'))
            # Verified folds survive a gate restart (fold_checkpoint), as for capture and the bridge. 2026-10-22: a
            # restarted gate rebuilt a 7.5 MB session's fold cold inside a retain's reserve call (35 s, 663 MB), past
            # Hindsight's 20 s reserve limit, so that retain failed without reaching a model; restored, it takes ~3 s.
            from .fold_checkpoint import attach_dir
            attach_dir(reader, Path(registry).parent / 'fold-checkpoints' / 'gate')
            # Binding a retain needs a verdict and a watermark, no parsed row: 2.1 GB peak in the gate (2026-11-05).
            reader.lean_rows = True
        _READERS[key] = reader  # most recently used last
        while len(_READERS) > _READERS_KEPT:
            _READERS.pop(next(iter(_READERS)))
        return reader


def bind_delivery(cfg,store,reader,document,*,existing_binding=None,model_ref=None):
    """model_ref: the backend delivery chose for this retain from the gate's candidates (the pick, else the first
    available production fallback); without it the pick (controls), else the configured default."""
    from .sources.remote_owner import private_json,identity_key
    episode=store.episode(document['body']['metadata']['episode_id'])
    if not episode:raise ValueError('remote_selection_episode_missing')
    from .sources.owner import SUMMARY
    snapshot=reader.snapshot(episode['session_id'],SUMMARY)
    native=snapshot.get('session') or {}
    directory=native.get('directory')
    scope=document['body']['metadata']['scope']
    if reader.scope_for(cfg['account_id'],directory,episode['session_id']).as_dict()!=scope:
        raise ValueError('remote_selection_scope_changed')
    actual,_=reader._request('/api/experimental/owner/identity');reader._check(actual)
    continuation=(cfg['opencode'].get('remote_owner') or {}).get('continuation')
    if existing_binding is not None:
        original=identity_key(existing_binding.get('owner'))
        if (existing_binding.get('schema')!='engmem.remote-model-selection/v1'
                or original['owner_id']!=reader.owner_id or original['database']!=identity_key(actual)['database']
                or existing_binding.get('epoch')!=reader.epoch or existing_binding.get('registry')!=cfg['opencode']['registry']
                or existing_binding.get('session_id')!=episode['session_id'] or existing_binding.get('directory')!=directory
                or existing_binding.get('scope')!=scope or existing_binding.get('continuation')!=continuation):
            raise ValueError('remote_selection_existing_job_binding_changed')
        return copy.deepcopy(existing_binding)
    g=cfg['llm_gate'];controls,_=private_json(g['model_selection']['controls'],65536)
    if controls.get('ownerID')!=reader.owner_id:raise ValueError('remote_selection_controls_owner_mismatch')
    ref=model_ref or controls.get('model') or (g.get('selection') or {}).get('default')
    if not isinstance(ref,str) or not ref:raise ValueError('remote_selection_explicit_model_required')
    return {'schema':'engmem.remote-model-selection/v1','model_ref':ref,
        'owner':actual,'epoch':reader.epoch,'registry':cfg['opencode']['registry'],
        'session_id':episode['session_id'],'directory':directory,'scope':scope,
        **({'continuation':continuation} if continuation else {})}


class BoundSelection:
    def __init__(self,parent,binding):
        from .llmgate import ModelSelection,OpenCode,SelectionRejected
        from .sources.remote_owner import private_json,RemoteOwnerReader
        from .store import Store
        from .coordinator import owner_admission
        if not isinstance(binding,dict) or binding.get('schema')!='engmem.remote-model-selection/v1':
            raise SelectionRejected('remote_selection_binding_invalid')
        registry=Path(binding['registry'])
        if registry.name not in ('owner-service.json','infrastructure-owner-service.json') or registry.parent.name!='state':
            raise SelectionRejected('remote_selection_bank_registry_required')
        bank=registry.parent.parent
        database=bank/'state/store.db'
        if database.resolve(strict=True)!=database:raise SelectionRejected('remote_selection_bank_database_path_changed')
        store=Store(database,readonly=True)
        try:
            epoch=store.trusted_epoch()
            if not epoch or {k:epoch[k] for k in ('epoch_id','t0_unix_ms','receipt_sha256')}!=binding['epoch']:
                raise SelectionRejected('remote_selection_epoch_mismatch')
            # The reader verifies with the bank's complete trusted receipt (as capture does): its owner
            # scope-binding digest is what dynamically admitted (e.g. remote-host) scopes chain to.
            self.reader=_shared_reader(registry,binding,epoch)
            # A registration is a transport locator. A fresh authenticated native
            # identity must still match its complete owner/DB/epoch binding.
            self.reader._identity()
            metadata,_=private_json(bank/'bank.json')
            if metadata.get('schema')!='opencode.memory.bank.v1' or metadata.get('ownerID')!=self.reader.owner_id:
                raise SelectionRejected('remote_selection_bank_owner_mismatch')
            store.bind_privacy_namespace(epoch['hindsight_namespace'],2,verify_only=True)
            if not owner_admission(self.reader,store,binding['session_id'],binding['scope'],epoch)['allowed']:
                raise SelectionRejected('remote_selection_owner_not_current')
        finally:store.close()
        self.selection=copy.copy(parent)
        # A remote-host session's directory is a path on that host, not on the controller; its
        # models are the controller's (models follow the controller), so use the gate's catalog location.
        remote_host=str((binding.get('scope') or {}).get('trust_domain') or '').startswith('ssh:')
        catalog=getattr(getattr(parent,'opencode',None),'directory',None) if remote_host else None
        self.opencode=OpenCode({'registry':str(registry),'catalog_directory':catalog or binding['directory'],'catalog_seconds':0})
        self.selection.opencode=self.opencode
        self.selected=self.selection.resolve(binding['model_ref'])

    def current(self):return self.selected

    def for_payload(self,value):
        from .llmgate import SelectionRejected
        if value.get('model')!=self.selected['model']:raise SelectionRejected('remote_selection_payload_model_changed')
        return self.selected

    def gate_config(self,cfg,selected):return self.selection.gate_config(cfg,selected)

    def report(self,selected,failure=None):pass


def for_job(parent,ledger,job_id):
    from .llmgate import SelectionRejected
    from .job_budget import JobStopped
    try:
        try:row=ledger.get(job_id)
        except (ValueError,KeyError):return parent  # Existing native job rejection remains authoritative.
        spec=json.loads(row['spec']) if isinstance(row['spec'],str) else row['spec']
        binding=spec.get('remote_selection')
        if binding is None:return parent
        ledger.checkpoint(job_id)
        if parent is None:raise ValueError('selection_unconfigured')
        return BoundSelection(parent,binding)
    except (SelectionRejected,JobStopped):raise
    except Exception:
        raise SelectionRejected('remote_selection_owner_or_bank_unavailable') from None
