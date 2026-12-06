"""Deterministic, hash-checked overlay. Never edits the pinned upstream snapshot."""
from pathlib import Path
import ast
import hashlib
import json

ROOT=Path(__file__).resolve().parents[3]
BASE=Path(__file__).resolve().parent
SRC=ROOT/'deployment/hindsight/source/hindsight-fb11ddfeac4d5fe9e9ffd96ce144a5284ad7f5a5/hindsight-api-slim/hindsight_api'
OUT=BASE/'overlay/hindsight_api'
MANIFEST={}
UPSTREAM={
    'engine/memory_engine.py':'451a12c14fbea447e28fae02414f7f6dc162021b13986f68f068b44a9aecf042',
    'engine/consolidation/consolidator.py':'72a087599970c7bf33a7467e3b4bb30e35dd9c77c4a4eb5eaf1a0b7e84040a9b',
    'engine/providers/openai_compatible_llm.py':'5cfe2f9c870b8dbf4affcbb96d0e15804b05d17951495ff2cda25636d8667395',
    'engine/llm_wrapper.py':'5e53269f8e39027d22fc198c52b754b1569f717d2e137e02f1de31e2de6f51a1',
    'api/http.py':'9112d3dbb7654c8fce33de6d7755e6e6e136b78b86a92b456a8de280096c8261',
    'worker/poller.py':'e9dae437f81f630137a9d72db64d7f5f89c26aa44ba72a14954d6fb9b15eb220',
    'config.py':'2b4814b590188e584b8ba4f2a760bf22573a96477d4df68016acc9ab4fb0eae8',
    'engine/retain/fact_extraction.py':'4da3d73c6525ef72c0b1d87d6e6ece73e90f94ab469699c7e2aa52c8536f9da9',
    'engine/reflect/tokenization.py':'e850fb0e6ed452703f35c6aad779a3aa508958a10504a5cb1214aeb683f312be',
    'engine/reflect/tools.py':'e1ef6d5e63bf3f5afd7ce8aee7db939449c5f4c0c6abc75d62952d0b8e790078',
}


def add_import(text):
    node=ast.parse(text);line=0
    if node.body and isinstance(node.body[0],ast.Expr) and isinstance(node.body[0].value,ast.Constant):line=node.body[0].end_lineno
    for n in node.body:
        if isinstance(n,ast.ImportFrom) and n.module=='__future__':line=n.end_lineno
    lines=text.splitlines(True);lines.insert(line,'\nfrom hindsight_api.engine import engmem_jobs as _engmem_jobs\n')
    return ''.join(lines)


def replace(text,old,new,n=1):
    assert text.count(old)==n,(old[:100],text.count(old),n)
    return text.replace(old,new)


def write(name,func):
    original=(SRC/name).read_text()
    if hashlib.sha256(original.encode()).hexdigest()!=UPSTREAM[name]:raise ValueError('pinned_upstream_source_changed:'+name)
    value=func(original);ast.parse(value)
    target=OUT/name;target.parent.mkdir(parents=True,exist_ok=True);target.write_text(value)
    MANIFEST[name]={'upstream_sha256':hashlib.sha256(original.encode()).hexdigest(),'overlay_sha256':hashlib.sha256(value.encode()).hexdigest()}


def memory(t):
    t=add_import(t)
    marker='    @_bind_bank_id("task_dict", key="bank_id")\n    async def execute_task(self, task_dict: dict[str, Any]) -> None:'
    t=replace(t,marker,'    async def execute_task(self, task_dict: dict[str, Any]) -> None:\n        return await _engmem_jobs.execute_task(self, task_dict, self._execute_task_without_job_guard)\n\n    @_bind_bank_id("task_dict", key="bank_id")\n    async def _execute_task_without_job_guard(self, task_dict: dict[str, Any]) -> None:')
    begin=t.index('    async def _submit_async_operation(');end=t.index('    async def _resolve_retain_replay(',begin)
    block=t[begin:end]
    block=replace(block,'        operation_id = uuid.uuid4()','        task_payload, job_operation_id = _engmem_jobs.prepare_task(bank_id, task_type, task_payload)\n        operation_id = job_operation_id or uuid.uuid4()\n        if job_operation_id:\n            dedupe_by_bank = False\n            dedupe_in_flight_payload_key = None\n            serialization_key = "engmem-job:" + task_payload["_engmem_job_id"]')
    block=replace(block,'                    VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7)','                    VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7)\n                    ON CONFLICT (operation_id) DO NOTHING')
    t=t[:begin]+block+t[end:]
    t=replace(t,'                        child_operation_id = uuid.uuid4()','                        task_payload, job_child_id = _engmem_jobs.prepare_task(bank_id, "batch_retain", task_payload, key="retain-child:" + str(i))\n                        child_operation_id = job_child_id or uuid.uuid4()')
    begin=t.index('    async def submit_async_consolidation(');end=t.index('    async def submit_async_graph_maintenance(',begin)
    block=t[begin:end]
    block=replace(block,'        caller_requested: bool = False,','        caller_requested: bool = False,\n        engmem_continuation: bool = False,')
    block=replace(block,'        await self._authenticate_tenant(request_context)','        await self._authenticate_tenant(request_context)\n        if not _engmem_jobs.allow_consolidation(caller_requested, engmem_continuation):\n            return {"skipped": True, "reason": "automatic_job_not_authorized"}')
    t=t[:begin]+block+t[end:]
    # Known job stops are not transient provider failures and must not requeue.
    pos=t.index('def _is_non_retryable_task_error(e: Exception) -> bool:')
    start=t.index('\n',pos)+1
    # Insert before existing docstring; it becomes a string statement, harmless.
    t=t[:start]+'    if isinstance(e, _engmem_jobs.JobStopped):\n        return True\n'+t[start:]
    return t


def consolidator(t):
    t=add_import(t)
    old='''    if hit_round_limit:
        remaining = total_count - stats["memories_processed"]
        logger.info('''
    new='''    # Do not schedule an empty extra round after exactly draining the backlog.
    if hit_round_limit and total_count - stats["memories_processed"] <= 0:
        hit_round_limit = False
    if hit_round_limit:
        remaining = total_count - stats["memories_processed"]
        logger.info('''
    t=replace(t,old,new)
    t=replace(t,'            pending_refresh_tags=sorted(all_refresh_tags) or None,','            pending_refresh_tags=sorted(all_refresh_tags) or None,\n            engmem_continuation=True,')
    marker='    pool = memory_engine._backend\n\n    # Find mental models with refresh_after_consolidation=true'
    t=replace(t,marker,'    if not _engmem_jobs.automatic_refresh_allowed():\n        return 0\n    pool = memory_engine._backend\n\n    # Find mental models with refresh_after_consolidation=true')
    return t


def provider(t):
    t=add_import(t)
    t=replace(t,'self._client.chat.completions.create(**call_params)','_engmem_jobs.budgeted_create(self, call_params)',3)
    t=replace(t,'from hindsight_api.engine import engmem_jobs as _engmem_jobs\n',
              'from hindsight_api.engine import engmem_jobs as _engmem_jobs\nfrom hindsight_api import engmem_retain_policy as _engmem_retain_policy\n')
    marker="        # Ollama's native /api/chat is the only endpoint that can carry a context"
    t=replace(t,marker,'''        if _engmem_retain_policy.enabled() and scope == "retain_extract_facts":
            if type(max_retries) is not int or max_retries != 0 or type(max_completion_tokens) is not int or max_completion_tokens != 3200:
                raise ValueError("engmem_retain_single_attempt_exact_output_required")
'''+marker)
    start=t.index('                    # Strip reasoning model thinking tags (closed and unclosed).',t.index('class OpenAICompatibleLLM'))
    end=t.index('                else:\n                    async with attempt_context()',start)
    block=t[start:end]
    guarded='''                    if _engmem_retain_policy.enabled() and scope == "retain_extract_facts":
                        result = _engmem_retain_policy.validate_response(response, response_format)
                    else:
'''+''.join('    '+line if line.strip() else line for line in block.splitlines(True))
    return t[:start]+guarded+t[end:]


def config(t):
    marker='    _validate_retain_chunking_int(retain_chunk_size_name, retain_chunk_size)'
    t=replace(t,marker,'''    from . import engmem_retain_policy as _engmem_retain_policy
    if _engmem_retain_policy.enabled():
        _engmem_retain_policy.validate_chunks(retain_chunk_size, retain_structured_chunk_size)
'''+marker)
    marker='    if llm_provider == "none" or retain_max_completion_tokens > retain_chunk_size:'
    return replace(t,marker,'''    from . import engmem_retain_policy as _engmem_retain_policy
    if _engmem_retain_policy.enabled():
        _engmem_retain_policy.validate_configuration(
            llm_provider, retain_max_completion_tokens, retain_chunk_size, retain_llm_provider
        )
        from . import engmem_reflect_policy as _engmem_reflect_policy
        _engmem_reflect_policy.validate()
        return
'''+marker)


def extraction(t):
    node=ast.parse(t);line=0
    if node.body and isinstance(node.body[0],ast.Expr):line=node.body[0].end_lineno
    for n in node.body:
        if isinstance(n,ast.ImportFrom) and n.module=='__future__':line=n.end_lineno
    lines=t.splitlines(True);lines.insert(line,'\nfrom hindsight_api import engmem_retain_policy as _engmem_retain_policy\n');t=''.join(lines)
    marker='    # Swap image placeholders for the images themselves, in place.'
    t=replace(t,marker,'''    if _engmem_retain_policy.enabled():
        _engmem_retain_policy.validate_chunk(
            chunk,
            config.retain_llm_max_retries if config.retain_llm_max_retries is not None else config.llm_max_retries,
            config.retain_max_completion_tokens,
            attachment_content.contains_attachment(user_message),
        )
'''+marker)
    marker='            return chunk_facts, usage'
    t=replace(t,marker,'''            if _engmem_retain_policy.enabled():
                _engmem_retain_policy.validate_fact_count(has_malformed_facts, raw_facts, chunk_facts)
'''+marker)
    marker='    except OutputTooLongError:\n'
    return replace(t,marker,marker+'''        if _engmem_retain_policy.enabled():
            raise
''')


def llm_wrapper(t):
    t=add_import(t)
    index=t.index('class ConfiguredLLMProvider:')
    block=t[:index]
    block=replace(block,'    async def call(\n','    @_engmem_jobs.model_entry\n    async def call(\n')
    block=replace(block,'    async def call_with_tools(\n','    @_engmem_jobs.model_entry\n    async def call_with_tools(\n')
    return block+t[index:]


def http(t):
    t=add_import(t)
    return replace(t,'    app.add_middleware(HttpObservabilityMiddleware)','    app.add_middleware(HttpObservabilityMiddleware)\n    app.add_middleware(_engmem_jobs.JobMiddleware)')


def reflect_tokenization(t):
    t=replace(t,'from ..token_encoding import count_tokens as _count_tokens\n',
              'from ... import engmem_reflect_policy as _engmem_reflect_policy\nfrom ..token_encoding import count_tokens as _count_tokens\n')
    return replace(t,'    return _count_tokens(text)','    if _engmem_reflect_policy.tokenizer_configured():\n        return _engmem_reflect_policy.count(text)\n    return _count_tokens(text)')


def reflect_tools(t):
    t=replace(t,'from .tokenization import count_prompt_tokens\n','from ... import engmem_reflect_policy as _engmem_reflect_policy\nfrom .tokenization import count_prompt_tokens\n')
    return replace(t,'''    if "context" in d:
        d["context"] = truncate_context_for_prompt(d["context"])
    return d''','''    if "context" in d:
        d["context"] = truncate_context_for_prompt(d["context"])
    return _engmem_reflect_policy.filter_metadata(d)''')


def poller(t):
    return replace(t,'        serialization_key = row["serialization_key"]','        # A budget-bound retain must never coalesce with a different job.\n        if task_dict.get("_engmem_job_id"):\n            return []\n        serialization_key = row["serialization_key"]')


for name,func in [('engine/memory_engine.py',memory),('engine/consolidation/consolidator.py',consolidator),('engine/providers/openai_compatible_llm.py',provider),('engine/llm_wrapper.py',llm_wrapper),('api/http.py',http),('worker/poller.py',poller),('config.py',config),('engine/retain/fact_extraction.py',extraction),('engine/reflect/tokenization.py',reflect_tokenization),('engine/reflect/tools.py',reflect_tools)]:write(name,func)
for name in ('engine/engmem_jobs.py','engmem_retain_policy.py','engmem_reflect_policy.py'):
    ast.parse((OUT/name).read_text());MANIFEST[name]={'overlay_sha256':hashlib.sha256((OUT/name).read_bytes()).hexdigest()}
(BASE/'source-manifest.json').write_text(json.dumps({'upstream_commit':'fb11ddfeac4d5fe9e9ffd96ce144a5284ad7f5a5','base_image':'sha256:ba1323e7adffd6883b8ffc6621716ea3300ea46f81085560a7c0a6f8208403b7','legacy_job_overlay_base_image':'sha256:e302118fb617bc701846dd02d865bfa8237f4e8e1c262e8f38cd096354752018','integration_policy':{'mode':'job-gate-v1','chunk_characters_max':26000,'output_tokens_exact':3200,'whole_unrepaired_schema_validated_json':True,'no_auto_split_or_retry':True,'reflect_budget':'gate tokenizer + engmem metadata allowlist'},'files':MANIFEST},indent=2)+'\n')
print(json.dumps({'overlay_files':len(MANIFEST),'upstream_edited':False}))
