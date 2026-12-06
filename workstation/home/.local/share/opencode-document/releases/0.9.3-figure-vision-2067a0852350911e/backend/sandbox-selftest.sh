#!/usr/bin/env bash
# Device/network isolation only. AI parsing is exercised through the V100 API.
set -eu
TASK_DOCUMENT_DIR=$(cd "$(dirname "$0")/.." && pwd)
exec node --input-type=module - "$TASK_DOCUMENT_DIR" <<'JS'
import { pathToFileURL } from 'node:url';
const { sandboxSelftest } = await import(pathToFileURL(process.argv[2] + '/plugin/src/sandbox.js'));
const result = await sandboxSelftest();
console.log(JSON.stringify(result));
if (!result.ok) process.exitCode = 1;
JS
