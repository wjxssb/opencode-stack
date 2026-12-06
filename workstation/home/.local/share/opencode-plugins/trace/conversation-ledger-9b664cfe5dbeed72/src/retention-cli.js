#!/usr/bin/env node
// Trace store retention by hand: by default, what would go and why; with --apply, remove it. The rules are the ones a running
// Trace applies when its `retention` option is set (retention.js). A running service's open ledgers are not known here, so only
// the keep window (--keep-days, default 3) protects them: keep it above the longest a conversation stays idle mid-task.
//   node retention-cli.js [--store DIR] [--core-db FILE] [--days N] [--deleted-days N] [--keep-days N] [--max-gib N] [--limit N] [--list] [--apply]
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { parseArgs } from 'node:util';
import { planRetention, applyRetention, coreSessions, retentionSummary } from './retention.js';
import { nativeDatabase } from './native-record.js';

const { values } = parseArgs({ options: {
  store: { type: 'string' }, 'core-db': { type: 'string' }, days: { type: 'string' }, 'deleted-days': { type: 'string' }, 'keep-days': { type: 'string' },
  'max-gib': { type: 'string' }, limit: { type: 'string' }, list: { type: 'boolean' }, apply: { type: 'boolean' } } });
const store = values.store ?? path.join(process.env.XDG_DATA_HOME ?? path.join(os.homedir(), '.local', 'share'), 'opencode-trace', 'working-v1');
const number = (value, scale = 1) => value === undefined ? undefined : Number(value) * scale;
const policy = Object.fromEntries(Object.entries({ days: number(values.days), deletedDays: number(values['deleted-days']), keepDays: number(values['keep-days']),
  maxBytes: number(values['max-gib'], 1024 ** 3), limit: number(values.limit) }).filter(([, value]) => value !== undefined));
const core = values['core-db'] ?? nativeDatabase();
const plan = await planRetention(store, { sessions: coreSessions(core), ...policy });
const done = values.apply ? await applyRetention(plan) : undefined;
const summary = { at: new Date().toISOString(), store, core_database: core, mode: values.apply ? 'apply' : 'plan', ...retentionSummary(plan, done) };
if (done) await fs.appendFile(path.join(store, 'retention.jsonl'), JSON.stringify(summary) + '\n', { mode: 0o600 });
console.log(JSON.stringify({ ...summary, ...(values.list ? { remove: plan.remove.map(x => ({ workspace: x.workspace, ledger: x.ledger, rule: x.rule,
  idle_days: Math.round(x.idle_days * 10) / 10, bytes: x.bytes })) } : {}) }, null, 1));
