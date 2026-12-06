#!/usr/bin/env python3
"""Actual-image check of the reflect budget on recorded reflect traces; no model calls.

Inside the candidate image (network off, release tokenizer mounted read-only) the real
reflect code re-presents the recorded tool results with the metadata allowlist, then
builds both prompts reflect can send next: the tool-calling conversation (guarded by
B) and the forced synthesis (split_context_history + build_final_prompt under B).
On the host every payload is counted by the job gate's own counter and must fit
max_prompt_tokens. The traces are the reflect calls the gate refused.
"""
import argparse, hashlib, json, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(REPO))
from engmem.native_tokens import NativeCounter

INNER = r'''
import json, sys
from hindsight_api.engine.reflect import tools as T
from hindsight_api.engine.reflect.agent import _count_messages_tokens
from hindsight_api.engine.reflect.prompts import split_context_history, build_final_prompt, build_final_system_prompt
from hindsight_api.engine.reflect.tools_schema import get_reflect_tools
spec = json.load(sys.stdin); B = spec["budget"]
def refilter(content):
    value = json.loads(content)
    for key in ("memories", "observations"):
        for item in value.get(key) or []:
            T._engmem_reflect_policy.filter_metadata(item)
    for item in (value.get("source_facts") or {}).values():
        T._engmem_reflect_policy.filter_metadata(item)
    return value
messages = json.loads(json.dumps(spec["messages"]))
calls = {c["id"]: c for m in messages for c in (m.get("tool_calls") or [])}
history = []
for m in messages:
    if m["role"] == "tool":
        presented = refilter(m["content"])
        m["content"] = json.dumps(presented, default=str, ensure_ascii=False)
        call = calls[m["tool_call_id"]]["function"]
        history.append({"tool": call["name"], "input": json.loads(call["arguments"]), "output": presented})
guard = _count_messages_tokens(messages)
profile = spec["bank_profile"]
finals = []
for chunk in split_context_history(history, B):
    finals.append([{"role": "system", "content": build_final_system_prompt(None, None, None)},
                   {"role": "user", "content": build_final_prompt(spec["query"], chunk, profile, None, max_context_tokens=B, max_tokens=spec["max_tokens"])}])
tools = get_reflect_tools(directive_rules=None, include_mental_models=True, include_observations=True, include_recall=True, include_expand=True)
print(json.dumps({"guard_tokens": guard, "messages": messages, "tools": tools, "finals": finals}, ensure_ascii=False))
'''


def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def main():
    a = argparse.ArgumentParser()
    for k in ('--image', '--traces', '--gate-config', '--env-file', '--tokenizer-root', '--models', '--output'): a.add_argument(k, required=True)
    a.add_argument('--bank-profile', required=True, help='JSON object as rendered in the recorded synthesis prompt')
    a.add_argument('--query', required=True); a.add_argument('--max-tokens', type=int, default=1600)
    a = a.parse_args()
    env = dict(l.split('=', 1) for l in Path(a.env_file).read_text().splitlines() if l and not l.startswith('#'))
    budget = int(env['HINDSIGHT_API_REFLECT_MAX_CONTEXT_TOKENS'])
    gate = json.loads(Path(a.gate_config).read_text())['llm_gate']; counter = NativeCounter(gate['tokenizer']); limit = int(gate['max_prompt_tokens'])
    traces = json.loads(Path(a.traces).read_text())
    refused = [t for t in traces if t['scope'] == 'reflect' and t['status'] == 'error']
    conversation = max(refused, key=lambda t: len(t['input']))['input']  # the tool-calling conversation
    spec = {'budget': budget, 'messages': conversation, 'bank_profile': json.loads(a.bank_profile), 'query': a.query, 'max_tokens': a.max_tokens}
    out = subprocess.run(['docker', 'run', '--rm', '-i', '--network', 'none', '--read-only', '--tmpfs', '/tmp', '--user', '1000:1000', '--env-file', a.env_file,
                          '-v', a.tokenizer_root + ':/engmem/qwen-native:ro', '-v', a.models + ':/models:ro', '--entrypoint', '/candidate/venv/bin/python', a.image, '-B', '-c', INNER],
                         input=json.dumps(spec, ensure_ascii=False).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
    if out.returncode: raise SystemExit(out.stderr.decode()[-2000:])
    r = json.loads(out.stdout)
    before = {'conversation_gate_tokens': counter.count({'messages': conversation, 'tools': r['tools']})}
    conversation_tokens = counter.count({'messages': r['messages'], 'tools': r['tools']})
    final_tokens = [counter.count({'messages': f}) for f in r['finals']]
    checks = {'guard_below_budget_so_call_allowed': r['guard_tokens'] < budget,
              'tool_conversation_fits_gate': conversation_tokens <= limit,
              'every_synthesis_prompt_fits_gate': all(t <= limit for t in final_tokens),
              'single_synthesis_call': len(final_tokens) == 1}
    receipt = {'schema': 'engineering-memory-reflect-budget-actual-image/1', 'status': 'PASS' if all(checks.values()) else 'FAIL',
               'image': a.image, 'budget': budget, 'gate_max_prompt_tokens': limit, 'traces_sha256': sha(a.traces), 'env_sha256': sha(a.env_file),
               'recorded_refused': before, 'guard_tokens_after_filter': r['guard_tokens'], 'tool_conversation_gate_tokens': conversation_tokens,
               'synthesis_prompts_gate_tokens': final_tokens, 'checks': checks, 'script_sha256': sha(__file__), 'model_calls': 0}
    Path(a.output).write_text(json.dumps(receipt, indent=1) + '\n')
    print(json.dumps({k: receipt[k] for k in ('status', 'guard_tokens_after_filter', 'tool_conversation_gate_tokens', 'synthesis_prompts_gate_tokens', 'recorded_refused')}))
    if receipt['status'] != 'PASS': raise SystemExit(1)


if __name__ == '__main__':
    main()
