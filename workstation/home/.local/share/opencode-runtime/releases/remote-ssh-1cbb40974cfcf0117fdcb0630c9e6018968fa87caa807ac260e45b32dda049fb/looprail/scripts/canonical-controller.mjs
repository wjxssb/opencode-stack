#!/usr/bin/env node
/**
 * Canonical Project Controller: Persistent GLM Supervisor + Disposable Qwen Worker
 * 
 * Invariants:
 * 1. Single persistent GLM Supervisor Session (zai-coding-plan/glm-5.3-flash) per project.
 * 2. Qwen Workers (frank-local/unsloth/Qwen3.8-27B-NVFP4) are strictly disposable:
 *    every attempt (new task, rework, timeout recovery) creates a fresh OpenCode session.
 * 3. Old Qwen sessions are marked terminal and NEVER reused.
 * 4. Strict seriality: MAX_CONCURRENT_QWEN_WORKERS = 1.
 * 5. Failure replan owner is GLM (semantic classification: scope, decomposition, defect, etc.).
 * 6. Subtask acceptance (TASK_ACCEPTED) is distinct from project completion (PROJECT_COMPLETE).
 * 7. Real tester runs independently; test freshness bound to candidate fingerprint.
 * 8. User corrections deliver into the SAME GLM session S, bumping requirement_version.
 * 9. Supervisor native compaction supported (v2.session.compact).
 */

import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import { spawn, spawnSync, execFileSync } from 'node:child_process';

import { OPENCODE_BIN, TEST_RUNNER, operationID, models } from './host-contract.mjs';

export const SUPERVISOR_MODEL = models.supervisor;
export const WORKER_MODEL = models.worker;
export const MAX_ATTEMPTS_PER_TASK = 3;

function sha256(buf) {
  return crypto.createHash('sha256').update(buf).digest('hex');
}

function atomicWriteJson(filePath, data) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  const tmp = `${filePath}.tmp.${process.pid}.${Date.now()}`;
  fs.writeFileSync(tmp, JSON.stringify(data, null, 2), { mode: 0o600 });
  fs.renameSync(tmp, filePath);
}

function readJsonSafe(filePath, fallback = null) {
  try {
    if (!fs.existsSync(filePath)) return fallback;
    return JSON.parse(fs.readFileSync(filePath, 'utf8'));
  } catch {
    return fallback;
  }
}

// ---------------------------------------------------------------------------
// Git & Worktree Fingerprinting
// ---------------------------------------------------------------------------

export function gitCmd(cwd, args) {
  return execFileSync('git', args, { cwd, encoding: 'utf8', maxBuffer: 32 * 1024 * 1024 }).trim();
}

export function computeCandidateFingerprint(cwd) {
  try {
    const head = gitCmd(cwd, ['rev-parse', 'HEAD']);
    const status = gitCmd(cwd, ['status', '--porcelain=v1']);
    const diff = execFileSync('git', ['diff', 'HEAD'], { cwd, encoding: 'utf8', maxBuffer: 32 * 1024 * 1024 });
    const diffHash = sha256(diff);
    const fingerprint = sha256(`${head}:${diffHash}:${status}`);
    return { head, status, diff, diffHash, fingerprint };
  } catch (e) {
    return { head: 'unknown', status: '', diff: '', diffHash: sha256(''), fingerprint: sha256(String(Date.now())) };
  }
}

// ---------------------------------------------------------------------------
// OpenCode Client
// ---------------------------------------------------------------------------

export class OpenCodeClient {
  constructor(cwd = process.cwd()) {
    this.cwd = cwd;
  }

  api(operation, { data, param } = {}) {
    const args = ['api', operationID(operation)];
    if (data) args.push('--data', typeof data === 'string' ? data : JSON.stringify(data));
    if (param) args.push('--param', param);
    const res = spawnSync(OPENCODE_BIN, args, { cwd: this.cwd, encoding: 'utf8', timeout: 15000 });
    if (res.error) throw res.error;
    if (res.status !== 0) {
      throw new Error(`OpenCode API ${operation} failed (${res.status}): ${res.stderr || res.stdout}`);
    }
    return res.stdout ? JSON.parse(res.stdout) : null;
  }

  async createSession(title, directory = this.cwd) {
    const res = this.api('v2.session.create', { data: { title, location: { directory } } });
    const sessionId = res?.data?.id;
    if (!sessionId || !sessionId.startsWith('ses_')) {
      throw new Error(`Failed to create OpenCode session: ${JSON.stringify(res)}`);
    }
    return sessionId;
  }

  async getSession(sessionId) {
    try {
      const res = this.api('v2.session.get', { param: `sessionID=${sessionId}` });
      return res?.data ?? null;
    } catch {
      return null;
    }
  }

  async interruptSession(sessionId) {
    try {
      return this.api('v2.session.interrupt', { param: `sessionID=${sessionId}` });
    } catch {
      return null;
    }
  }

  async compactSession(sessionId, payload = {}) {
    return this.api('v2.session.compact', { param: `sessionID=${sessionId}`, data: payload });
  }

  async removeSession(sessionId) {
    try {
      return this.api('v2.session.remove', { param: `sessionID=${sessionId}` });
    } catch {
      return null;
    }
  }

  runSession({ sessionId, prompt, model, agent, timeoutMs = 300000, onChunk = null }) {
    return new Promise((resolve, reject) => {
      const args = [
        'run',
        prompt,
        '--session', sessionId,
        '--format', 'json',
        '--model', model,
        '--agent', agent,
        '--auto'
      ];

      const proc = spawn(OPENCODE_BIN, args, {
        cwd: this.cwd,
        env: { ...process.env },
        stdio: ['ignore', 'pipe', 'pipe']
      });

      let stdout = '';
      let stderr = '';
      let timedOut = false;

      const timer = setTimeout(() => {
        timedOut = true;
        try { proc.kill('SIGTERM'); } catch {}
        setTimeout(() => {
          try { proc.kill('SIGKILL'); } catch {}
        }, 3000);
      }, timeoutMs);

      proc.stdout.on('data', chunk => {
        const text = chunk.toString();
        stdout += text;
        if (onChunk) onChunk(text);
      });

      proc.stderr.on('data', chunk => {
        stderr += chunk.toString();
      });

      proc.on('close', (code, signal) => {
        clearTimeout(timer);
        if (timedOut) {
          const err = new Error(`OpenCode session ${sessionId} timed out after ${timeoutMs}ms`);
          err.timedOut = true;
          err.stdout = stdout;
          return reject(err);
        }

        // Parse JSONL
        const texts = [];
        let costUsd = 0;
        let tokens = 0;

        for (const line of stdout.split('\n')) {
          if (!line.trim()) continue;
          try {
            const ev = JSON.parse(line);
            if (ev.type === 'text' && typeof ev.part?.text === 'string') {
              texts.push(ev.part.text);
            }
            if (ev.type === 'step_finish' && ev.part) {
              costUsd += ev.part.cost ?? 0;
              const t = ev.part.tokens;
              if (t) {
                tokens += (t.input ?? 0) + (t.output ?? 0) + (t.reasoning ?? 0);
              }
            }
          } catch {}
        }

        const outputText = texts.join('\n').trim() || stdout.trim();
        resolve({
          exitCode: code,
          signal,
          stdout,
          stderr,
          outputText,
          costUsd,
          tokens,
          sessionId
        });
      });

      proc.on('error', err => {
        clearTimeout(timer);
        reject(err);
      });
    });
  }
}

// ---------------------------------------------------------------------------
// Supervisor State Management
// ---------------------------------------------------------------------------

export class StateManager {
  constructor(cwd) {
    this.cwd = cwd;
    this.stateDir = path.join(cwd, '.looprail');
    this.stateFile = path.join(this.stateDir, 'supervisor-state.json');
    this.lockFile = path.join(this.stateDir, 'worker.lock');
    this.eventsFile = path.join(this.stateDir, 'events.jsonl');
  }

  load() {
    return readJsonSafe(this.stateFile, null);
  }

  save(state) {
    state.last_seen_at = Date.now();
    atomicWriteJson(this.stateFile, state);
  }

  emit(type, data = {}) {
    const entry = {
      ts: Date.now(),
      type,
      ...data
    };
    fs.mkdirSync(this.stateDir, { recursive: true });
    fs.appendFileSync(this.eventsFile, JSON.stringify(entry) + '\n', { mode: 0o600 });
  }

  acquireWorkerLock(workerSessionId) {
    fs.mkdirSync(this.stateDir, { recursive: true });
    if (fs.existsSync(this.lockFile)) {
      const lockData = readJsonSafe(this.lockFile);
      if (lockData && lockData.pid) {
        try {
          process.kill(lockData.pid, 0);
          throw new Error(`CONCURRENCY VIOLATION: Qwen worker already running under PID ${lockData.pid} (session ${lockData.workerSessionId})`);
        } catch (e) {
          if (e.message?.includes('CONCURRENCY VIOLATION')) throw e;
          // Stale lock from dead process, remove it
          fs.unlinkSync(this.lockFile);
        }
      }
    }
    const lockPayload = {
      pid: process.pid,
      workerSessionId,
      acquiredAt: Date.now()
    };
    fs.writeFileSync(this.lockFile, JSON.stringify(lockPayload), { flag: 'wx', mode: 0o600 });
  }

  releaseWorkerLock() {
    try {
      if (fs.existsSync(this.lockFile)) {
        fs.unlinkSync(this.lockFile);
      }
    } catch {}
  }
}

// ---------------------------------------------------------------------------
// Helpers: Extract JSON from Model Responses
// ---------------------------------------------------------------------------

export function extractJsonFromOutput(text) {
  if (!text) return null;
  // Match ```json ... ``` or first { ... }
  const fenceMatch = text.match(/```(?:json)?\s*([\s\S]*?)\s*```/i);
  if (fenceMatch) {
    try {
      return JSON.parse(fenceMatch[1]);
    } catch {}
  }
  const firstBrace = text.indexOf('{');
  const lastBrace = text.lastIndexOf('}');
  if (firstBrace !== -1 && lastBrace > firstBrace) {
    try {
      return JSON.parse(text.slice(firstBrace, lastBrace + 1));
    } catch {}
  }
  return null;
}

// ---------------------------------------------------------------------------
// Supervisor Brain
// ---------------------------------------------------------------------------

export class SupervisorBrain {
  constructor(client, stateManager) {
    this.client = client;
    this.sm = stateManager;
  }

  async ensureSupervisor(overallGoal, options = {}) {
    let state = this.sm.load();
    if (state && state.supervisor_session_id && !options.reset) {
      // Check if session exists in OpenCode
      const info = await this.client.getSession(state.supervisor_session_id);
      if (!info) {
        throw new Error(`BLOCKED_SUPERVISOR_UNAVAILABLE: Persisted supervisor session ${state.supervisor_session_id} not found in OpenCode service.`);
      }
      return state;
    }

    if (state && !options.reset && !options.create) {
      throw new Error('BLOCKED_SUPERVISOR_UNAVAILABLE: No supervisor session found in state and create=false.');
    }

    // Initialize fresh supervisor generation
    const sessionId = await this.client.createSession(`GLM Supervisor [${path.basename(this.sm.cwd)}]`, this.sm.cwd);
    state = {
      schema: 1,
      workspace_id: sha256(path.resolve(this.sm.cwd)).slice(0, 16),
      project_id: `proj-${path.basename(this.sm.cwd)}`,
      supervisor_model: SUPERVISOR_MODEL,
      supervisor_session_id: sessionId,
      host_identity: `${Date.now()}:${process.pid}`,
      created_at: Date.now(),
      last_seen_at: Date.now(),
      current_requirement_version: 1,
      overall_goal: overallGoal,
      current_task_id: null,
      current_attempt_id: null,
      project_status: 'SUPERVISOR_READY',
      failure_budget: {
        max_attempts_per_task: MAX_ATTEMPTS_PER_TASK,
        max_total_worker_attempts: 20,
        total_worker_attempts: 0,
        task_attempts: {}
      },
      accepted_tasks: [],
      unresolved_blockers: [],
      current_candidate: null,
      current_worker: null,
      last_test: null,
      last_audit: null,
      pending_corrections: [],
      history: []
    };

    this.sm.save(state);
    this.sm.emit('supervisor_created', { supervisor_session_id: sessionId, model: SUPERVISOR_MODEL });
    return state;
  }

  async planInitialOrNext(state, testCommand = 'npm test') {
    state.project_status = 'SUPERVISOR_PLANNING';
    this.sm.save(state);
    this.sm.emit('supervisor_planning_start', { requirement_version: state.current_requirement_version });

    const prompt = `You are the persistent OpenCode GLM Supervisor for this project.
Your session is the sole continuous project brain across the entire project lifecycle.
All planning, audits, replans, and completion decisions happen exclusively in this session.

Overall Project Goal:
${state.overall_goal}

Current Requirement Version: v${state.current_requirement_version}
Accepted Tasks So Far:
${JSON.stringify(state.accepted_tasks, null, 2)}

Unresolved Blockers / Issues:
${JSON.stringify(state.unresolved_blockers, null, 2)}

User Corrections History:
${JSON.stringify(state.pending_corrections, null, 2)}

Default Test Command: ${testCommand}

Your responsibility now:
1. Decompose the remaining requirements into the NEXT single, concrete, focused implementation task for a fresh Qwen worker.
2. The task must be scoped so a short-lived worker can finish it.
3. Respond ONLY with a valid JSON object of the following format:
\`\`\`json
{
  "task_id": "T${state.accepted_tasks.length + 1}",
  "goal": "...",
  "scope": "...",
  "non_goals": "...",
  "acceptance_criteria": "...",
  "relevant_files": ["..."],
  "required_constraints": "...",
  "test_command": "${testCommand}"
}
\`\`\`
`;

    const res = await this.client.runSession({
      sessionId: state.supervisor_session_id,
      prompt,
      model: SUPERVISOR_MODEL,
      agent: 'plan'
    });

    const parsed = extractJsonFromOutput(res.outputText);
    if (!parsed || !parsed.task_id || !parsed.goal) {
      throw new Error(`Supervisor returned invalid task planning output: ${res.outputText}`);
    }

    state.current_task_id = parsed.task_id;
    state.current_task = parsed;
    this.sm.save(state);
    this.sm.emit('supervisor_planned_task', { task: parsed });
    return parsed;
  }

  async auditAttempt(state, { workerResult, testResult, candidateFingerprint }) {
    state.project_status = 'SUPERVISOR_AUDITING';
    this.sm.save(state);
    this.sm.emit('supervisor_audit_start', {
      task_id: state.current_task_id,
      attempt_id: state.current_attempt_id,
      fingerprint: candidateFingerprint.fingerprint
    });

    const prompt = `You are evaluating the results of the fresh Qwen worker attempt for Task ${state.current_task_id} (Attempt ${state.current_attempt_id}).
This audit is conducted in the SAME persistent supervisor session.

Current Overall Goal:
${state.overall_goal}

Requirement Version: v${state.current_requirement_version}

Task Specification:
${JSON.stringify(state.current_task, null, 2)}

Qwen Worker Report:
${workerResult.outputText || '(Worker produced no text or timed out)'}
Worker Execution State: ${workerResult.executionState}

Real Tester Evidence:
Command: ${testResult.command}
Exit Code: ${testResult.exitCode} (PASS = 0)
Test Output:
${testResult.output ? testResult.output.slice(-2000) : '(No test output)'}
Candidate Fingerprint: ${candidateFingerprint.fingerprint}

Actual Git Diff against HEAD:
${candidateFingerprint.diff ? candidateFingerprint.diff.slice(0, 8000) : '(No git diff)'}

Your responsibility:
1. Independently audit the code changes and real test evidence. Never trust worker claims.
2. If real tests failed or code does not satisfy criteria, set "task_verdict" to "rework".
   In that case, you MUST semantically classify the failure in "failure_class" into one of:
   - "implementation defect"
   - "task scope too large"
   - "wrong decomposition"
   - "incorrect assumption"
   - "missing context"
   - "test insufficient"
   - "architecture mismatch"
   - "requirement changed"
   - "environment blocker"
   - "other"
   And provide a revised concrete "next_task" for a fresh Qwen worker.
3. If the code is correct, verified by real test, and meets criteria:
   Set "task_verdict" to "accepted".
   Then check whether the ENTIRE project goal is completely finished:
   - If completely finished with zero blockers: set "project_status" to "complete".
   - If more tasks remain: set "project_status" to "in_progress", and supply "next_task".
4. If blocked by external dependencies or requirements, set "task_verdict" to "blocked" and "project_status" to "blocked".

Respond ONLY with a valid JSON object:
\`\`\`json
{
  "task_verdict": "accepted" | "rework" | "blocked",
  "reason": "concrete explanation",
  "failure_class": "semantic classification if rework, else null",
  "findings": ["concrete finding 1", "..."],
  "next_action": "description of next step",
  "project_status": "in_progress" | "complete" | "blocked",
  "next_task": {
    "task_id": "...",
    "goal": "...",
    "scope": "...",
    "non_goals": "...",
    "acceptance_criteria": "...",
    "relevant_files": ["..."],
    "required_constraints": "...",
    "test_command": "..."
  }
}
\`\`\`
`;

    const res = await this.client.runSession({
      sessionId: state.supervisor_session_id,
      prompt,
      model: SUPERVISOR_MODEL,
      agent: 'plan'
    });

    const parsed = extractJsonFromOutput(res.outputText);
    if (!parsed || !parsed.task_verdict) {
      throw new Error(`Supervisor returned invalid audit output: ${res.outputText}`);
    }

    if (testResult.exitCode !== 0 && parsed.task_verdict === 'accepted') {
      parsed.task_verdict = 'rework';
      parsed.reason = `Real tester failed (exit code ${testResult.exitCode}); cannot accept. ` + (parsed.reason || '');
      if (!parsed.failure_class || parsed.failure_class === 'none') {
        parsed.failure_class = 'implementation defect';
      }
      if (!parsed.next_task) {
        parsed.next_task = {
          task_id: state.current_task_id,
          goal: `Fix test failure in ${state.current_task_id}`,
          scope: 'Fix implementation defects and pass tests',
          test_command: testResult.command
        };
      }
    }

    state.last_audit = {
      ...parsed,
      timestamp: Date.now()
    };
    this.sm.save(state);
    this.sm.emit('supervisor_audit_end', { audit: parsed });
    return parsed;
  }

  async deliverUserCorrection(state, correctionText) {
    state.current_requirement_version += 1;
    state.pending_corrections.push({
      version: state.current_requirement_version,
      timestamp: Date.now(),
      text: correctionText
    });
    this.sm.save(state);
    this.sm.emit('user_correction_delivered', {
      version: state.current_requirement_version,
      text: correctionText
    });

    const prompt = `[USER CORRECTION RECEIVED]
The user has updated the project requirements.
New Requirement Version: v${state.current_requirement_version}
Correction:
"${correctionText}"

Please acknowledge this change. How does this affect the ongoing plan and remaining tasks?
Respond with a concise summary in JSON:
\`\`\`json
{
  "acknowledged": true,
  "requirement_version": ${state.current_requirement_version},
  "plan_adjustment": "..."
}
\`\`\`
`;

    const res = await this.client.runSession({
      sessionId: state.supervisor_session_id,
      prompt,
      model: SUPERVISOR_MODEL,
      agent: 'plan'
    });

    const parsed = extractJsonFromOutput(res.outputText);
    return parsed;
  }

  async compact(state) {
    const res = await this.client.compactSession(state.supervisor_session_id, {
      preserve: [
        "current overall goal",
        "current requirement version",
        "user corrections",
        "current architecture",
        "accepted tasks",
        "current task",
        "unresolved issues",
        "key source refs",
        "project status",
        "current HEAD",
        "next decision boundary"
      ]
    });
    this.sm.emit('supervisor_compacted', { res });
    return res;
  }
}

// ---------------------------------------------------------------------------
// Worker Engine: Disposable Hands
// ---------------------------------------------------------------------------

export class WorkerEngine {
  constructor(client, stateManager) {
    this.client = client;
    this.sm = stateManager;
  }

  async runAttempt(state, task, attemptIndex, options = {}) {
    const attemptId = `attempt-${task.task_id}-${attemptIndex}-${Date.now()}`;
    state.current_attempt_id = attemptId;
    state.project_status = 'WORKER_STARTING';

    // Track attempt budget
    state.failure_budget.task_attempts[task.task_id] = (state.failure_budget.task_attempts[task.task_id] || 0) + 1;
    state.failure_budget.total_worker_attempts += 1;

    // Allocate FRESH Qwen session
    const workerSessionId = await this.client.createSession(
      `Qwen Worker: ${task.task_id} (Attempt ${attemptIndex})`,
      this.sm.cwd
    );

    // Acquire Concurrency Lock (strict seriality)
    this.sm.acquireWorkerLock(workerSessionId);

    state.current_worker = {
      worker_session_id: workerSessionId,
      task_id: task.task_id,
      attempt_id: attemptId,
      attempt_index: attemptIndex,
      started_at: Date.now(),
      lifecycle: 'running'
    };
    state.project_status = 'WORKER_RUNNING';
    this.sm.save(state);
    this.sm.emit('worker_started', { workerSessionId, attemptId, task_id: task.task_id });

    // Format Structured Handoff
    const handoff = `TASK HANDOFF TO FRESH WORKER
PROJECT_ID: ${state.project_id}
REQUIREMENT_VERSION: v${state.current_requirement_version}
TASK_ID: ${task.task_id}
ATTEMPT_ID: ${attemptId}
SUPERVISOR_SESSION_ID: ${state.supervisor_session_id}

GOAL: ${task.goal}
SCOPE: ${task.scope || 'Implement the requested change'}
NON_GOALS: ${task.non_goals || 'Do not alter workflow configurations or credentials'}
ACCEPTANCE_CRITERIA: ${task.acceptance_criteria || ''}
RELEVANT_FILES: ${JSON.stringify(task.relevant_files || [])}
REQUIRED_CONSTRAINTS: ${task.required_constraints || 'Preserve unrelated edits'}
TEST_COMMAND: ${task.test_command || 'npm test'}

You are a disposable implementation worker. Implement the exact task requested.
Verify your changes locally. When done, output a concise summary of your work.
`;

    let workerResult = { executionState: 'unknown', outputText: '', costUsd: 0, tokens: 0 };
    let timedOut = false;

    try {
      const res = await this.client.runSession({
        sessionId: workerSessionId,
        prompt: handoff,
        model: WORKER_MODEL,
        agent: 'build',
        timeoutMs: options.timeoutMs ?? 300000,
        onChunk: options.onChunk
      });

      workerResult = {
        executionState: 'success',
        outputText: res.outputText,
        costUsd: res.costUsd,
        tokens: res.tokens,
        exitCode: res.exitCode
      };
    } catch (err) {
      timedOut = !!err.timedOut;
      workerResult = {
        executionState: timedOut ? 'timeout' : 'error',
        outputText: err.stdout || err.message,
        costUsd: 0,
        tokens: 0,
        error: err.message
      };
    } finally {
      // SETTLE & TERMINATE WORKER SESSION:
      // The session is marked terminal, stopped via API, lock released, and NEVER reused.
      state.project_status = 'WORKER_TERMINAL';
      state.current_worker.lifecycle = 'terminal';
      state.current_worker.ended_at = Date.now();
      state.current_worker.reusable = false;
      this.sm.save(state);

      await this.client.interruptSession(workerSessionId);
      this.sm.releaseWorkerLock();
      this.sm.emit('worker_terminated', {
        workerSessionId,
        attemptId,
        executionState: workerResult.executionState,
        reusable: false
      });
    }

    return { attemptId, workerSessionId, workerResult, timedOut };
  }
}

// ---------------------------------------------------------------------------
// Tester Engine: Independent & Fresh
// ---------------------------------------------------------------------------

export class TesterEngine {
  constructor(cwd) {
    this.cwd = cwd;
  }

  runTest(command) {
    const startTime = Date.now();
    const env = { ...process.env, LR_TEST_CMD: command };
    const res = spawnSync(TEST_RUNNER, [], {
      cwd: this.cwd,
      env,
      encoding: 'utf8',
      timeout: 300000
    });

    const output = (res.stdout || '') + (res.stderr || '');
    return {
      command,
      exitCode: res.status ?? 1,
      output,
      durationMs: Date.now() - startTime,
      timestamp: Date.now()
    };
  }
}

// ---------------------------------------------------------------------------
// Main Project Orchestrator
// ---------------------------------------------------------------------------

export class ProjectController {
  constructor(cwd = process.cwd()) {
    this.cwd = cwd;
    this.client = new OpenCodeClient(cwd);
    this.sm = new StateManager(cwd);
    this.brain = new SupervisorBrain(this.client, this.sm);
    this.worker = new WorkerEngine(this.client, this.sm);
    this.tester = new TesterEngine(cwd);
  }

  async runProject({ goal, testCommand = 'npm test', maxCycles = 10 } = {}) {
    let state = await this.brain.ensureSupervisor(goal, { create: true });
    console.log(`[Supervisor] Active GLM Session: ${state.supervisor_session_id}`);

    let cycle = 0;
    while (cycle < maxCycles) {
      cycle++;
      state = this.sm.load();

      if (state.project_status === 'PROJECT_COMPLETE') {
        console.log(`[Project] Complete: all requirements verified by GLM Supervisor.`);
        return state;
      }
      if (state.project_status === 'BLOCKED' || state.project_status === 'PAUSED') {
        console.log(`[Project] Halted with status: ${state.project_status}`);
        return state;
      }

      // Check current task or plan next
      let currentTask = state.current_task;
      if (!currentTask) {
        currentTask = await this.brain.planInitialOrNext(state, testCommand);
        console.log(`[Supervisor Plan] Next Task: ${currentTask.task_id} - ${currentTask.goal}`);
      }

      const attemptIndex = (state.failure_budget.task_attempts[currentTask.task_id] || 0) + 1;
      if (attemptIndex > state.failure_budget.max_attempts_per_task) {
        console.log(`[Budget] Task ${currentTask.task_id} reached failure budget (${MAX_ATTEMPTS_PER_TASK}). Escalating to GLM replan.`);
        // Ask GLM to replan or mark blocked
        state.project_status = 'REWORK_PLANNING';
        this.sm.save(state);
        // Force new task planning
        state.current_task = null;
        this.sm.save(state);
        continue;
      }

      // Execute with Fresh Qwen Worker
      console.log(`[Worker] Spawning Fresh Qwen Worker for ${currentTask.task_id} (Attempt ${attemptIndex})...`);
      const { attemptId, workerSessionId, workerResult, timedOut } = await this.worker.runAttempt(
        state,
        currentTask,
        attemptIndex
      );
      console.log(`[Worker] Qwen session ${workerSessionId} reached terminal. Reusable: false.`);

      // Capture Candidate Fingerprint
      state.project_status = 'TESTING';
      this.sm.save(state);
      const candidateFingerprint = computeCandidateFingerprint(this.cwd);

      // Run Independent Tester
      console.log(`[Tester] Running real test: ${currentTask.test_command || testCommand}`);
      const testResult = this.tester.runTest(currentTask.test_command || testCommand);
      console.log(`[Tester] Exit Code: ${testResult.exitCode} (${testResult.exitCode === 0 ? 'PASS' : 'FAIL'})`);

      state.last_test = {
        ...testResult,
        candidate_fingerprint: candidateFingerprint.fingerprint
      };
      this.sm.save(state);

      // Audit via SAME GLM Session S
      console.log(`[Supervisor] Auditing candidate in SAME GLM session ${state.supervisor_session_id}...`);
      const audit = await this.brain.auditAttempt(state, {
        workerResult,
        testResult,
        candidateFingerprint
      });
      console.log(`[Supervisor Audit] Verdict: ${audit.task_verdict} (Reason: ${audit.reason})`);

      if (audit.task_verdict === 'accepted') {
        state.accepted_tasks.push({
          task_id: currentTask.task_id,
          goal: currentTask.goal,
          attempt_id: attemptId,
          worker_session_id: workerSessionId,
          fingerprint: candidateFingerprint.fingerprint,
          accepted_at: Date.now()
        });
        state.current_task = null; // Clear so next task is planned
        if (audit.project_status === 'complete') {
          state.project_status = 'PROJECT_COMPLETE';
          this.sm.save(state);
          console.log(`[Supervisor] Whole project declared PROJECT_COMPLETE!`);
          return state;
        } else {
          state.project_status = 'NEXT_TASK_PLANNING';
          if (audit.next_task) {
            state.current_task = audit.next_task;
            state.current_task_id = audit.next_task.task_id;
          }
          this.sm.save(state);
        }
      } else if (audit.task_verdict === 'rework') {
        console.log(`[Supervisor] Failure Class: ${audit.failure_class}. Rework task generated.`);
        state.project_status = 'REWORK_PLANNING';
        if (audit.next_task) {
          state.current_task = audit.next_task;
          state.current_task_id = audit.next_task.task_id;
        }
        this.sm.save(state);
      } else {
        state.project_status = 'BLOCKED';
        this.sm.save(state);
        return state;
      }
    }

    return state;
  }

  status() {
    const state = this.sm.load();
    if (!state) return { status: 'NO_ACTIVE_WORKFLOW' };
    return {
      project_status: state.project_status,
      overall_goal: state.overall_goal,
      requirement_version: state.current_requirement_version,
      supervisor: {
        model: state.supervisor_model,
        session_id: state.supervisor_session_id,
        created_at: state.created_at,
        last_seen_at: state.last_seen_at
      },
      current_task: state.current_task,
      current_worker: state.current_worker,
      last_test: state.last_test,
      last_audit: state.last_audit,
      accepted_tasks: state.accepted_tasks,
      failure_budget: state.failure_budget
    };
  }
}
