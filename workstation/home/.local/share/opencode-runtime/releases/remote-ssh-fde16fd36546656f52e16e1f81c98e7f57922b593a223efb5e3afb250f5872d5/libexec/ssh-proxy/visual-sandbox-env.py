#!/usr/bin/python3
"""Exec inside one admitted scope without putting private env values in argv."""
import argparse
import importlib.util
import os
from pathlib import Path
import re

spec = importlib.util.spec_from_file_location('owned_sandbox', Path(__file__).with_name('visual-sandbox-adapter.py'))
A = importlib.util.module_from_spec(spec)
spec.loader.exec_module(A)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--binding', required=True)
    parser.add_argument('--environment', required=True)
    parser.add_argument('--environment-sha256', required=True)
    args = parser.parse_args()
    binding = A.Binding(args.binding, manage_custody=False)
    path = Path(args.environment)
    if path.parent != binding.root or path.resolve(strict=True) != path or A.digest(path) != args.environment_sha256:
        raise ValueError('SANDBOX_ENVIRONMENT_PIN_CHANGED')
    value = A.private_json(path)
    if value.get('schema') != 'opencode.ssh.visual-sandbox-scope-exec/v1' or value.get('bindingSha256') != binding.sha256:
        raise ValueError('SANDBOX_SCOPE_EXEC_BINDING_CHANGED')
    unit = value.get('unit')
    if not isinstance(unit, str) or not re.fullmatch(r'visual-sandbox-sbx_[a-f0-9]+-[a-z]+\.scope', unit):
        raise ValueError('SANDBOX_SCOPE_EXEC_UNIT_REQUIRED')
    cgroup = Path('/proc/self/cgroup').read_text().strip().split(':', 2)[2]
    if not cgroup.endswith('/' + binding.value['scopeSlice'] + '/' + unit):
        raise ValueError('SANDBOX_SCOPE_EXEC_OUTSIDE_BUDGET')
    command, environment = value.get('command'), value.get('environment')
    if not isinstance(command, list) or not command or any(not isinstance(x, str) or '\0' in x for x in command):
        raise ValueError('SANDBOX_SCOPE_EXEC_COMMAND_REQUIRED')
    if not isinstance(environment, dict) or any(not isinstance(key, str) or not key or '=' in key or '\0' in key
                                               or not isinstance(text, str) or '\0' in text for key, text in environment.items()):
        raise ValueError('SANDBOX_SCOPE_EXEC_ENVIRONMENT_REQUIRED')
    binding.verify()
    if A.digest(path) != args.environment_sha256:
        raise ValueError('SANDBOX_ENVIRONMENT_PIN_CHANGED')
    os.execvpe(command[0], command, environment)


if __name__ == '__main__':
    main()
