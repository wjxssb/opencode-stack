"""Count the memory backend prompt with its pinned, CPU-only production frontend.

The child imports only the tokenizer, request conversion and Jinja renderer. It
does not import the server, load weights, contact a service, or touch the GPU.
"""
from __future__ import annotations
import hashlib
import contextlib
import json
from pathlib import Path
import subprocess
import sys


class NativeCounter:
    def __init__(self, config):
        self.config = config

    def count(self, payload):
        if not isinstance(self.config, dict) or not self.config.get('files'):
            raise ValueError('production_tokenizer_not_configured')
        for name, digest in self.config['files'].items():
            if hashlib.sha256(Path(name).read_bytes()).hexdigest() != digest:
                raise ValueError('production_tokenizer_identity_changed')
        result = subprocess.run(
            [self.config['python'], '-B', str(Path(__file__).resolve()), '--count'],
            input=json.dumps({'config': self.config, 'payload': payload}, ensure_ascii=False).encode(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8, check=False,
            env={'PATH': '/usr/bin:/bin', 'PYTHONDONTWRITEBYTECODE': '1'},
        )
        if result.returncode or len(result.stdout) > 1024:
            raise ValueError('production_tokenizer_unavailable')
        count = json.loads(result.stdout)['prompt_tokens']
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            raise ValueError('invalid_production_token_count')
        return count


def _count():
    data = json.load(sys.stdin)
    cfg, payload = data['config'], data['payload']
    # Verify again in the child before loading the CPU-only owner implementation.
    for name, digest in cfg['files'].items():
        if hashlib.sha256(Path(name).read_bytes()).hexdigest() != digest:
            raise ValueError('tokenizer_identity_changed')
    root, tpath = Path(cfg['source_root']), Path(cfg['tokenizer_dir'])
    sys.path[:0] = [str(root), str(root / 'tools')]
    from serve.frontend import ChatTemplate, openai_to_messages
    from serve.structured import prepare_format
    from strata_tokenizer import Tokenizer
    vocab = json.loads((tpath / 'vocab.json').read_text())
    tokens = [None] * len(vocab)
    for token, index in vocab.items():
        tokens[index] = token
    tokenizer = Tokenizer(tokens, (tpath / 'merges.txt').read_text().split('\n'),
                          json.loads((tpath / 'token_type.json').read_text()))
    messages, tools, kwargs = openai_to_messages(payload)
    # The official frontend can announce optional schema validation on stdout.
    # Keep the machine count channel free of that diagnostic.
    with contextlib.redirect_stdout(sys.stderr):
        messages, validator = prepare_format(payload.get('response_format'), messages)
    if validator is not None and tools:
        raise ValueError('structured_format_with_tools_unsupported')
    prompt = ChatTemplate(tpath / 'chat_template.jinja').render(messages, tools=tools, **kwargs)
    print(json.dumps({'prompt_tokens': len(tokenizer.encode(prompt, parse_special=True))}))


if __name__ == '__main__':
    _count()
