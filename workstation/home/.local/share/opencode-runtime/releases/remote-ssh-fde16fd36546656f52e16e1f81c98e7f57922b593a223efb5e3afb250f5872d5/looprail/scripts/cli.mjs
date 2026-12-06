#!/usr/bin/env node
import fs from 'node:fs';
import path from 'node:path';
import { spawnSync, execFileSync } from 'node:child_process';
import {
  ProjectController,
  StateManager,
  OpenCodeClient,
  SUPERVISOR_MODEL,
  WORKER_MODEL,
  computeCandidateFingerprint
} from './canonical-controller.mjs';

const cwd = process.cwd();
const args = process.argv.slice(2);
const sm = new StateManager(cwd);
const client = new OpenCodeClient(cwd);

function printHelp() {
  console.log(`
lr - Looprail Canonical CLI (Persistent GLM Supervisor + Disposable Qwen Worker)

Usage:
  lr [options]                        Start or continue project loop
  lr run [--goal TEXT] [--test CMD]   Run project loop with explicit goal and test command
  lr status [--json]                  Show detailed project, supervisor, worker, and audit status
  lr supervisor [--attach|--compact]  Inspect, attach to, or compact the persistent GLM supervisor
  lr worker                           Inspect the active or last disposable Qwen worker attempt
  lr correct "TEXT"                   Deliver user correction to the supervisor (increments requirement version)
  lr pause                            Pause active execution
  lr resume                           Resume execution
  lr --version                        Show version
  lr --help                           Show this help message

Invariants:
  - Supervisor: Single persistent OpenCode GLM session (${SUPERVISOR_MODEL})
  - Worker: Strictly disposable fresh Qwen sessions (${WORKER_MODEL})
  - Concurrency: Strict serial (MAX_CONCURRENT_QWEN_WORKERS = 1)
  - Audit: Real test freshness bound to candidate fingerprint; semantic failure analysis by GLM
`);
}

async function main() {
  if (args.includes('--help') || args.includes('-h') || (args.length === 1 && args[0] === 'help')) {
    printHelp();
    process.exit(0);
  }

  if (args.includes('--version') || args.includes('-v') || (args.length === 1 && args[0] === 'version')) {
    console.log('0.12.1 (canonical: persistent-glm-supervisor + disposable-qwen-worker)');
    process.exit(0);
  }

  const cmd = args[0] || 'run';

  if (cmd === 'status') {
    const controller = new ProjectController(cwd);
    const st = controller.status();
    if (args.includes('--json')) {
      console.log(JSON.stringify(st, null, 2));
      process.exit(0);
    }
    console.log('======================================================================');
    console.log(`Project Status: ${st.project_status || 'NOT_INITIALIZED'}`);
    console.log(`Overall Goal:   ${st.overall_goal || '(none)'}`);
    console.log(`Requirement Ver: v${st.requirement_version || 1}`);
    console.log('----------------------------------------------------------------------');
    console.log('GLM Supervisor:');
    if (st.supervisor) {
      console.log(`  Model:      ${st.supervisor.model}`);
      console.log(`  Session ID: ${st.supervisor.session_id}`);
      console.log(`  Last Seen:  ${new Date(st.supervisor.last_seen_at).toISOString()}`);
    } else {
      console.log('  (no supervisor session active)');
    }
    console.log('----------------------------------------------------------------------');
    console.log('Current Task:');
    if (st.current_task) {
      console.log(`  Task ID:    ${st.current_task.task_id}`);
      console.log(`  Goal:       ${st.current_task.goal}`);
      console.log(`  Attempts:   ${st.failure_budget?.task_attempts?.[st.current_task.task_id] || 0} / ${st.failure_budget?.max_attempts_per_task || 3}`);
    } else {
      console.log('  (idle / planning)');
    }
    console.log('----------------------------------------------------------------------');
    console.log('Current / Last Qwen Worker:');
    if (st.current_worker) {
      console.log(`  Session ID: ${st.current_worker.worker_session_id}`);
      console.log(`  Attempt ID: ${st.current_worker.attempt_id}`);
      console.log(`  Lifecycle:  ${st.current_worker.lifecycle}`);
      console.log(`  Reusable:   ${st.current_worker.reusable ? 'true' : 'false (strictly disposable)'}`);
    } else {
      console.log('  (none)');
    }
    console.log('----------------------------------------------------------------------');
    console.log('Last Test Evidence:');
    if (st.last_test) {
      console.log(`  Command:     ${st.last_test.command}`);
      console.log(`  Exit Code:   ${st.last_test.exitCode}`);
      console.log(`  Fingerprint: ${st.last_test.candidate_fingerprint?.slice(0, 16)}...`);
    } else {
      console.log('  (none)');
    }
    console.log('----------------------------------------------------------------------');
    console.log('Last Supervisor Audit:');
    if (st.last_audit) {
      console.log(`  Verdict:       ${st.last_audit.task_verdict}`);
      console.log(`  Failure Class: ${st.last_audit.failure_class || 'none'}`);
      console.log(`  Reason:        ${st.last_audit.reason}`);
      console.log(`  Project State: ${st.last_audit.project_status}`);
    } else {
      console.log('  (none)');
    }
    console.log('----------------------------------------------------------------------');
    console.log(`Accepted Tasks (${st.accepted_tasks?.length || 0}):`);
    for (const t of st.accepted_tasks || []) {
      console.log(`  - [ACCEPTED] ${t.task_id}: ${t.goal} (Worker: ${t.worker_session_id})`);
    }
    console.log('======================================================================');
    process.exit(0);
  }

  if (cmd === 'supervisor') {
    const state = sm.load();
    if (!state || !state.supervisor_session_id) {
      console.error('No active supervisor session found in this workspace.');
      process.exit(1);
    }

    if (args.includes('--attach') || args.includes('-a')) {
      console.log(`Attaching OpenCode TUI to Supervisor Session: ${state.supervisor_session_id}...`);
      // Run interactive OpenCode TUI attached to the supervisor session
      spawnSync('opencode', ['--session', state.supervisor_session_id], {
        stdio: 'inherit',
        env: { ...process.env }
      });
      process.exit(0);
    }

    if (args.includes('--compact')) {
      console.log(`Triggering native compaction on Supervisor Session: ${state.supervisor_session_id}...`);
      const controller = new ProjectController(cwd);
      const res = await controller.brain.compact(state);
      console.log('Compaction triggered successfully:', res);
      process.exit(0);
    }

    if (args.includes('--reset')) {
      console.log('Resetting supervisor generation...');
      state.supervisor_session_id = null;
      sm.save(state);
      console.log('Supervisor reset. Next run will initialize a fresh generation.');
      process.exit(0);
    }

    console.log(`Supervisor Session: ${state.supervisor_session_id}`);
    console.log(`Model:              ${state.supervisor_model}`);
    console.log(`Requirement Ver:    v${state.current_requirement_version}`);
    console.log(`Status:             ${state.project_status}`);
    console.log(`Run 'lr supervisor --attach' to open the interactive chat with the Supervisor.`);
    process.exit(0);
  }

  if (cmd === 'worker') {
    const state = sm.load();
    if (!state || !state.current_worker) {
      console.log('No worker has run in this workspace yet.');
      process.exit(0);
    }
    console.log('Current/Last Disposable Qwen Worker:');
    console.log(`  Session ID: ${state.current_worker.worker_session_id}`);
    console.log(`  Task ID:    ${state.current_worker.task_id}`);
    console.log(`  Attempt ID: ${state.current_worker.attempt_id}`);
    console.log(`  Lifecycle:  ${state.current_worker.lifecycle}`);
    console.log(`  Reusable:   false (Strictly disposable: closed after attempt)`);
    process.exit(0);
  }

  if (cmd === 'correct') {
    const correctionText = args.slice(1).join(' ').trim();
    if (!correctionText) {
      console.error('Error: specify correction text, e.g.: lr correct "Update requirement X"');
      process.exit(1);
    }
    const controller = new ProjectController(cwd);
    const state = await controller.brain.ensureSupervisor(null, { create: false });
    console.log(`Delivering user correction to Supervisor session ${state.supervisor_session_id}...`);
    const ack = await controller.brain.deliverUserCorrection(state, correctionText);
    console.log(`[Supervisor Acknowledged] New Requirement Version: v${state.current_requirement_version}`);
    if (ack?.plan_adjustment) {
      console.log(`Plan Adjustment: ${ack.plan_adjustment}`);
    }
    process.exit(0);
  }

  if (cmd === 'pause') {
    const state = sm.load();
    if (state) {
      state.project_status = 'PAUSED';
      sm.save(state);
      console.log('Project paused.');
    }
    process.exit(0);
  }

  if (cmd === 'resume') {
    const state = sm.load();
    if (state && state.project_status === 'PAUSED') {
      state.project_status = 'SUPERVISOR_READY';
      sm.save(state);
      console.log('Project resumed. Resuming loop...');
    }
    // Continue into run
  }

  // Handle 'run' or default execution
  let goal = process.env.LR_GOAL;
  let testCmd = process.env.LR_TEST_CMD;

  for (let i = 0; i < args.length; i++) {
    if (args[i] === '--goal' && args[i + 1]) goal = args[++i];
    if (args[i] === '--test' && args[i + 1]) testCmd = args[++i];
  }

  if (!goal && fs.existsSync(path.join(cwd, 'LOOPRAIL_TASK.md'))) {
    goal = fs.readFileSync(path.join(cwd, 'LOOPRAIL_TASK.md'), 'utf8').trim();
  }
  if (!goal && fs.existsSync(path.join(cwd, 'looprail.yaml'))) {
    try {
      const parsed = JSON.parse(execFileSync('python3', ['-c', 'import yaml,json,sys; print(json.dumps(yaml.safe_load(open(sys.argv[1]))))', path.join(cwd, 'looprail.yaml')], { encoding: 'utf8' }));
      goal = parsed.goal;
      if (!testCmd) testCmd = parsed.graph?.test?.run;
    } catch {}
  }

  if (!goal) {
    const state = sm.load();
    goal = state?.overall_goal;
  }

  if (!goal) {
    console.error('Error: Provide --goal TEXT, set LR_GOAL, or provide LOOPRAIL_TASK.md');
    process.exit(1);
  }

  if (!testCmd && fs.existsSync(path.join(cwd, '.looprail/test-command'))) {
    testCmd = fs.readFileSync(path.join(cwd, '.looprail/test-command'), 'utf8').trim();
  }
  if (!testCmd) testCmd = 'npm test';

  console.log(`Starting Canonical Looprail Workflow...`);
  console.log(`Goal: ${goal.slice(0, 80)}...`);
  console.log(`Test: ${testCmd}`);

  const controller = new ProjectController(cwd);
  const finalState = await controller.runProject({ goal, testCommand: testCmd });
  console.log(`Final Project State: ${finalState.project_status}`);
}

main().catch(err => {
  console.error(`CLI Error:`, err);
  process.exit(1);
});
