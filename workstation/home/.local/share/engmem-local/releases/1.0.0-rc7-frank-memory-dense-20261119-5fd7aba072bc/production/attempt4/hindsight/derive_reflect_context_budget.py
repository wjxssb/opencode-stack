#!/usr/bin/env python3
"""Derive HINDSIGHT_API_REFLECT_MAX_CONTEXT_TOKENS from the job gate's own counter.

Reflect's guard compares the gate-tokenizer count of message contents and tool-call
argument strings against its budget B, and only calls the model below B. The gate
then counts the whole rendered prompt: those same texts plus the chat template, the
tool definitions, and each argument re-rendered as <parameter=...> blocks. This
script measures that extra, with the served template and tokenizer, for the largest
conversation reflect can build under the qualified policy, and sets
B = gate max_prompt_tokens - extra. No ratios, no model calls.

Shape bound: every reflect tool enabled, HINDSIGHT_API_REFLECT_MAX_ITERATIONS turns,
each calling every tool once. A turn with more calls than that is still refused by
the gate before dispatch (nothing is charged); it just cannot be answered.
"""
import argparse, copy, hashlib, importlib.util, json, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
SOURCE = REPO / 'deployment/hindsight/source/hindsight-fb11ddfeac4d5fe9e9ffd96ce144a5284ad7f5a5/hindsight-api-slim/hindsight_api'
POLICY = HERE.parent / 'deployment/templates/hindsight-api-policy.env'
sys.path.insert(0, str(REPO))
from engmem.native_tokens import NativeCounter


def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def main():
    a = argparse.ArgumentParser(); a.add_argument('--gate-config', required=True); a.add_argument('--output', required=True); a = a.parse_args()
    gate = json.loads(Path(a.gate_config).read_text())['llm_gate']
    counter = NativeCounter(gate['tokenizer'])
    env = dict(l.split('=', 1) for l in POLICY.read_text().splitlines() if l and not l.startswith('#'))
    iterations = int(env['HINDSIGHT_API_REFLECT_MAX_ITERATIONS'])
    spec = importlib.util.spec_from_file_location('reflect_tools_schema', SOURCE / 'engine/reflect/tools_schema.py')
    schema = importlib.util.module_from_spec(spec); spec.loader.exec_module(schema)
    tools = schema.get_reflect_tools(directive_rules=None, include_mental_models=True, include_observations=True,
                                     include_recall=True, include_expand=True)
    names = [t['function']['name'] for t in tools]

    def text(t):  # gate tokens of a text inside a message, as reflect's guard counts it
        return counter.count({'messages': [{'role': 'user', 'content': t}]}) - counter.count({'messages': [{'role': 'user', 'content': ''}]})

    def call(name, args):
        return counter.count({'messages': [{'role': 'user', 'content': ''}, {'role': 'assistant', 'content': None,
                              'tool_calls': [{'id': 'call_x', 'type': 'function', 'function': {'name': name, 'arguments': args}}]}]})

    parameter_extra, parameters_max = {}, 0
    for t in tools:
        props = list(t['function'].get('parameters', {}).get('properties', {}))
        args = {p: '' for p in props}
        parameter_extra[t['function']['name']] = (call(t['function']['name'], args) - call(t['function']['name'], '')) - (text(json.dumps(args, ensure_ascii=False)) if props else 0)
        parameters_max = max(parameters_max, len(props))
    per_call = len(tools)
    messages = [{'role': 'system', 'content': ''}, {'role': 'user', 'content': ''}]
    n = 0
    for _ in range(iterations):
        calls = [{'id': 'call_%024x' % (n + j), 'type': 'function', 'function': {'name': names[j], 'arguments': ''}} for j in range(per_call)]
        n += per_call
        messages.append({'role': 'assistant', 'content': None, 'tool_calls': calls})
        messages += [{'role': 'tool', 'tool_call_id': c['id'], 'content': ''} for c in calls]
    messages.append({'role': 'user', 'content': ''})
    skeleton = counter.count({'messages': messages, 'tools': tools})
    calls_total = iterations * per_call
    # A text and its neighbouring template bytes may tokenize one token differently
    # than the text alone: allow one per content message and per parameter value.
    boundaries = len(messages) + calls_total * parameters_max
    extra = skeleton + calls_total * max(parameter_extra.values()) + boundaries
    budget = int(gate['max_prompt_tokens']) - extra
    receipt = {'schema': 'engineering-memory-reflect-context-budget/1', 'gate_max_prompt_tokens': gate['max_prompt_tokens'],
               'tokenizer_identity': gate['tokenizer'].get('identity'), 'tokenizer_files': gate['tokenizer']['files'],
               'tools_schema_sha256': sha(SOURCE / 'engine/reflect/tools_schema.py'), 'tools': names, 'max_iterations': iterations,
               'calls_per_turn_bound': per_call, 'skeleton_tokens': skeleton, 'parameter_extra_per_call': parameter_extra,
               'boundary_allowance': boundaries, 'extra_tokens': extra, 'reflect_max_context_tokens': budget,
               'final_synthesis_evidence_share': 'upstream splitter packs evidence into 0.8*B per synthesis call',
               'script_sha256': sha(__file__), 'model_calls': 0}
    Path(a.output).write_text(json.dumps(receipt, indent=1) + '\n')
    print(json.dumps({'reflect_max_context_tokens': budget, 'extra_tokens': extra}))


if __name__ == '__main__':
    main()
