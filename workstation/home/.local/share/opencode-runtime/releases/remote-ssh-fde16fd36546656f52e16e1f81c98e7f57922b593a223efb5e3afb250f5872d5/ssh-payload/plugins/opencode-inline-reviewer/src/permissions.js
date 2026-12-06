// Tool permission isolation and semantic policy for the reviewer role.
//
// Three-layer security model:
//   1. OS Hard Boundary (Bubblewrap):
//      ALL reviewer shell execution (both generic investigation shell and
//      reproduction in review_scratch_exec) runs inside Bubblewrap with the
//      audited workspace mounted strictly READ-ONLY (EROFS). Host filesystem
//      is mounted READ-ONLY, network is isolated, and environment is cleared.
//   2. Programmatic Semantic Guard & Routing:
//      Structured Bash parsing (AST) classifies commands and tools:
//      - Explicit mutations (git checkout, commit, reset, rm, sed -i, etc.)
//        and system side effects (systemctl, docker, mount, kill, sudo) are
//        DENIED directly with structured codes.
//      - Read-only commands, git inspection (git grep, ls-files, diff, log,
//        status), complex shell grammar (pipelines, loops, process substitutions,
//        input redirection, heredocs) and read-only interpreters/probes are
//        PERMITTED to run in the workspace-RO sandbox.
//      - Output file redirections (other than /dev/null) and scratch builds are
//        ROUTED to review_scratch_exec.
//      - Unknown native/MCP tools FAIL CLOSED.
//   3. Agent Decision Layer:
//      Agent chooses investigation tools vs reproduction in review_scratch_exec,
//      but CANNOT bypass OS or semantic security policies.

import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
let sh = null;
try {
  sh = require("./vendor/mvdan-sh.cjs");
} catch {
  // Fallback or deferred load
}

export const TOOL_CAPABILITIES = Object.freeze({
  READ_ONLY_TOOL: "READ_ONLY_TOOL",
  SCRATCH_MUTATION_TOOL: "SCRATCH_MUTATION_TOOL",
  WORKSPACE_MUTATION_TOOL: "WORKSPACE_MUTATION_TOOL",
  SYSTEM_MUTATION_TOOL: "SYSTEM_MUTATION_TOOL",
  SHELL_TOOL: "SHELL_TOOL",
  TASK_TOOL: "TASK_TOOL",
  UNKNOWN: "UNKNOWN",
});

export const REVIEWER_INVESTIGATION_TOOLS = Object.freeze([
  "read",
  "glob",
  "grep",
  "lsp",
  "webfetch",
  "websearch",
  "trace_status",
  "trace_find",
  "trace_expand",
  "review_context_search",
  "review_context_expand",
  "config_env",
  "config_search",
]);

export const REVIEWER_SCRATCH_TOOLS = Object.freeze([
  "review_scratch_write",
  "review_scratch_edit",
  "review_scratch_exec",
  "review_check",
]);

// These names belong to the local SuperTask bridge, not the upstream daemon.
// This gate admits the capability only. Before dispatch/retry/cancel, the bridge
// must validate the native caller and durable owner chain, preserve the reviewer
// agent/permission floor, and mark descendants with the existing reviewer identity.
// Queue state and model-supplied metadata never grant those permissions.
export const REVIEWER_SUPERTASK_TOOLS = Object.freeze([
  "supertask_add",
  "supertask_status",
  "supertask_list",
  "supertask_get",
  "supertask_wait",
  "supertask_retry",
  "supertask_cancel",
]);

// Workspace-mutating tools that are explicitly denied to the reviewer role
export const REVIEWER_DENIED_TOOLS = Object.freeze([
  "edit",
  "write",
  "patch",
  "apply_patch",
  "task",
  "todowrite",
]);

const INVESTIGATION = new Set(REVIEWER_INVESTIGATION_TOOLS);
const SCRATCH_TOOLS = new Set(REVIEWER_SCRATCH_TOOLS);
const TASK_TOOLS = new Set(REVIEWER_SUPERTASK_TOOLS);
const DENIED = new Set(REVIEWER_DENIED_TOOLS);
const SHELL_TOOLS = new Set(["shell", "bash"]);

export function classifyToolCapability(tool) {
  if (typeof tool !== "string" || tool.length === 0) return TOOL_CAPABILITIES.UNKNOWN;
  if (SHELL_TOOLS.has(tool)) return TOOL_CAPABILITIES.SHELL_TOOL;
  if (SCRATCH_TOOLS.has(tool)) return TOOL_CAPABILITIES.SCRATCH_MUTATION_TOOL;
  if (TASK_TOOLS.has(tool)) return TOOL_CAPABILITIES.TASK_TOOL;
  if (INVESTIGATION.has(tool)) return TOOL_CAPABILITIES.READ_ONLY_TOOL;
  if (DENIED.has(tool)) return TOOL_CAPABILITIES.WORKSPACE_MUTATION_TOOL;
  return TOOL_CAPABILITIES.UNKNOWN;
}

export const SENSITIVE_PATH_PATTERN =
  /(?:^|\/)(?:\.ssh|\.gnupg|\.aws|\.azure|\.kube|\.codex(?:-web)?)(?:\/|$)|(?:^|\/)\.env(?:\.|$)|(?:^|\/)(?:\.netrc|\.npmrc|\.pypirc|\.git-credentials)$|(?:^|\/)\.docker\/config\.json$|(?:^|\/)\.?opencode\/(?:auth|mcp-auth|service)\.json$|\.(?:pem|key)$/i;

export function isSensitivePath(filePath) {
  if (!filePath || typeof filePath !== "string") return false;
  if (SENSITIVE_PATH_PATTERN.test(filePath)) return true;
  const clean = filePath.replace(/[*?]/g, "");
  if (SENSITIVE_PATH_PATTERN.test(clean)) return true;
  if (/\.env(?:\.|$|[.-])/i.test(filePath)) return true;
  if (/\.(?:pem|key)(?:$|[?*])/i.test(filePath)) return true;
  return false;
}

// Only dotenv-like files qualify for the host's safe view. A suffix must not
// reclassify a key, credential directory or auth file as ordinary configuration.
export function isEnvConfigPath(filePath) {
  if (typeof filePath !== "string") return false;
  const clean = filePath.replaceAll("\\", "/");
  const protectedPattern = /(?:^|\/)(?:\.ssh|\.gnupg|\.aws|\.azure|\.kube|\.codex(?:-web)?)(?:\/|$)|(?:^|\/)(?:\.netrc|\.npmrc|\.pypirc|\.git-credentials)$|(?:^|\/)\.docker\/config\.json$|(?:^|\/)\.?opencode\/(?:auth|mcp-auth|service)\.json$|\.(?:pem|key)$/i;
  return !protectedPattern.test(clean) && /\.env(?:$|[.-])/i.test(clean.split("/").at(-1) ?? "");
}

export const GIT_READ_ONLY_SUBCOMMANDS = new Set([
  "grep",
  "ls-files",
  "rev-parse",
  "diff",
  "diff-tree",
  "show",
  "log",
  "status",
  "cat-file",
  "ls-tree",
  "blame",
  "describe",
  "check-ignore",
  "rev-list",
  "merge-base",
  "for-each-ref",
  "shortlog",
  "var",
  "name-rev",
  "check-ref-format",
]);

export const GIT_MUTATING_SUBCOMMANDS = new Set([
  "checkout",
  "switch",
  "reset",
  "clean",
  "add",
  "commit",
  "restore",
  "apply",
  "am",
  "rebase",
  "merge",
  "cherry-pick",
  "revert",
  "push",
  "pull",
  "fetch",
  "init",
  "clone",
  "gc",
  "prune",
  "mv",
  "rm",
]);

export const GIT_CONTEXT_DEPENDENT_SUBCOMMANDS = new Set([
  "branch",
  "tag",
  "remote",
  "config",
  "worktree",
  "stash",
  "reflog",
]);

export const MUTATING_BASE_COMMANDS = new Set([
  "rm",
  "rmdir",
  "unlink",
  "mv",
  "cp",
  "dd",
  "truncate",
  "shred",
  "mkfs",
  "fdisk",
  "parted",
  "chmod",
  "chown",
  "chgrp",
  "touch",
  "mkdir",
  "install",
  "reboot",
  "shutdown",
  "poweroff",
  "init",
  "kill",
  "pkill",
  "killall",
  "tee",
]);

export const FIND_MUTATING_OPTIONS = new Set([
  "-delete",
  "-exec",
  "-execdir",
  "-ok",
  "-okdir",
  "-fprint",
  "-fprintf",
  "-fls",
]);

export const FD_EXEC_OPTIONS = new Set(["-x", "-X", "--exec", "--exec-batch"]);

export function parseGitInvocation(tokens) {
  let idx = 1;
  const globalOpts = [];
  const GIT_GLOBAL_TAKES_ARG = new Set([
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--exec-path",
    "--config-env",
  ]);
  while (idx < tokens.length) {
    const tok = tokens[idx];
    if (tok === "--") {
      idx++;
      break;
    }
    if (tok.startsWith("-")) {
      globalOpts.push(tok);
      if (GIT_GLOBAL_TAKES_ARG.has(tok)) {
        if (idx + 1 < tokens.length) {
          globalOpts.push(tokens[idx + 1]);
          idx += 2;
        } else {
          idx += 1;
        }
      } else {
        idx += 1;
      }
    } else {
      break;
    }
  }
  const subcommand = tokens[idx] || null;
  const subArgs = tokens.slice(idx + 1);
  return { globalOpts, subcommand, subArgs };
}

export function checkGitCommand(subcommand, rest) {
  if (!subcommand) return { allowed: true, reason: "bare git command" };

  if (rest.some((t) => t === "--output" || t.startsWith("--output="))) {
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: `git ${subcommand} --output writes to a file`,
    };
  }

  if (GIT_MUTATING_SUBCOMMANDS.has(subcommand)) {
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: `git ${subcommand} mutates repository state`,
    };
  }

  if (GIT_READ_ONLY_SUBCOMMANDS.has(subcommand)) {
    return { allowed: true, reason: `git ${subcommand} is read-only` };
  }

  if (subcommand === "branch") {
    if (
      rest.some((t) =>
        /^-(?:[dDmM]|c|C)$|^--(?:delete|move|copy|edit-description)/.test(t),
      )
    ) {
      return {
        allowed: false,
        code: "DENIED_GIT_MUTATION",
        reason: "git branch mutation option is blocked",
      };
    }
    if (rest.includes("--show-current")) {
      return { allowed: true, reason: "git branch --show-current is read-only" };
    }
    const nonFlags = rest.filter((t) => !t.startsWith("-"));
    const hasListFlag = rest.some((t) =>
      [
        "-l",
        "--list",
        "-a",
        "-r",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
      ].includes(t),
    );
    if (nonFlags.length === 0 || hasListFlag) {
      return { allowed: true, reason: "git branch list is read-only" };
    }
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: `git branch ${nonFlags[0]} creates or modifies a branch`,
    };
  }

  if (subcommand === "tag") {
    if (
      rest.some((t) =>
        /^-(?:[dD]|a|s|u|f)$|^--(?:delete|annotate|sign|force)/.test(t),
      )
    ) {
      return {
        allowed: false,
        code: "DENIED_GIT_MUTATION",
        reason: "git tag mutation option is blocked",
      };
    }
    const nonFlags = rest.filter((t) => !t.startsWith("-"));
    const hasListFlag = rest.some((t) =>
      [
        "-l",
        "--list",
        "-n",
        "--contains",
        "--no-contains",
        "--merged",
        "--no-merged",
        "--points-at",
      ].includes(t),
    );
    if (nonFlags.length === 0 || hasListFlag) {
      return { allowed: true, reason: "git tag list is read-only" };
    }
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: `git tag ${nonFlags[0]} creates a tag`,
    };
  }

  if (subcommand === "remote") {
    const sub = rest.find((t) => !t.startsWith("-"));
    const mutatingRemote = new Set([
      "add",
      "remove",
      "rm",
      "rename",
      "set-url",
      "set-head",
      "set-branches",
      "prune",
      "update",
    ]);
    if (sub && mutatingRemote.has(sub)) {
      return {
        allowed: false,
        code: "DENIED_GIT_MUTATION",
        reason: `git remote ${sub} mutates remotes`,
      };
    }
    return { allowed: true, reason: "git remote inspection is read-only" };
  }

  if (subcommand === "config") {
    if (
      rest.some((t) =>
        /^(?:set|unset|edit|--add|--replace-all|--unset|--unset-all|--rename-section|--remove-section|--edit)$/.test(
          t,
        ),
      )
    ) {
      return {
        allowed: false,
        code: "DENIED_GIT_MUTATION",
        reason: "git config mutation form is blocked",
      };
    }
    const hasGet = rest.some((t) =>
      /^(?:get|list|--get|--get-all|--get-regexp|--get-urlmatch|--list|-l)$/.test(
        t,
      ),
    );
    const nonFlags = rest.filter((t) => !t.startsWith("-"));
    if (hasGet || nonFlags.length <= 1) {
      return { allowed: true, reason: "git config query is read-only" };
    }
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: `git config ${nonFlags.join(" ")} mutates configuration`,
    };
  }

  if (subcommand === "worktree") {
    const sub = rest.find((t) => !t.startsWith("-"));
    if (sub === "list") return { allowed: true, reason: "git worktree list is read-only" };
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: `git worktree ${sub || ""} mutates worktrees`,
    };
  }

  if (subcommand === "stash") {
    const sub = rest.find((t) => !t.startsWith("-"));
    if (sub === "list" || sub === "show") {
      return { allowed: true, reason: `git stash ${sub} is read-only` };
    }
    return {
      allowed: false,
      code: "DENIED_GIT_MUTATION",
      reason: "git stash mutation form is blocked",
    };
  }

  if (subcommand === "reflog") {
    const sub = rest.find((t) => !t.startsWith("-"));
    if (["delete", "expire", "drop"].includes(sub)) {
      return {
        allowed: false,
        code: "DENIED_GIT_MUTATION",
        reason: `git reflog ${sub} mutates reflogs`,
      };
    }
    return { allowed: true, reason: "git reflog is read-only" };
  }

  return {
    allowed: false,
    code: "UNKNOWN_GIT_SUBCOMMAND",
    reason: `git subcommand '${subcommand}' is unknown`,
  };
}

function wordToString(word) {
  if (!sh || !word || !Array.isArray(word.Parts)) return "";
  let res = "";
  for (const p of word.Parts) {
    const type = sh.syntax.NodeType(p);
    if (type === "Lit") res += p.Value;
    else if (type === "SglQuoted") res += p.Value;
    else if (type === "DblQuoted") {
      for (const q of p.Parts || []) {
        if (sh.syntax.NodeType(q) === "Lit") res += q.Value;
        else if (sh.syntax.NodeType(q) === "ParamExp") res += `$${q.Param?.Value || ""}`;
      }
    } else if (type === "ParamExp") res += `$${p.Param?.Value || ""}`;
  }
  return res;
}

/**
 * Semantic guard for a single command invocation represented as argv tokens.
 * Directly inspects argv tokens without flattening back to a shell string,
 * preventing quote-stripping bugs or false-positive syntax errors when
 * recursing into wrappers like xargs, env, timeout, nice, nohup.
 *
 * @param {string[]} tokens command name and arguments
 * @param {number} [depth=0] wrapper recursion depth
 * @returns {{allowed: boolean, code?: string, reason: string, route?: string | null}}
 */
export function checkCommandTokens(tokens, depth = 0) {
  if (!Array.isArray(tokens) || tokens.length === 0) {
    return { allowed: true, reason: "empty command invocation" };
  }
  if (depth > 12) {
    return {
      allowed: false,
      code: "EXCESSIVE_NESTING",
      reason: "excessively nested command wrappers",
    };
  }

  const base = tokens[0].split("/").pop().toLowerCase();
  const args = tokens.slice(1);

  // A. Confidentiality guard (skip for metadata inspection)
  if (!["stat", "ls", "file", "test", "[", "realpath", "readlink"].includes(base)) {
    for (const token of args) {
      if (isSensitivePath(token)) {
        return {
          allowed: false,
          code: "DENIED_SENSITIVE_PATH",
          reason: `access to secret-bearing path '${token}' is blocked`,
        };
      }
    }
  }

  // B. System side effects guard
  if (base === "systemctl" || base === "service") {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: "systemctl service operations are blocked for reviewer",
    };
  }
  if (base === "docker" || base === "podman") {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: "container operations are blocked for reviewer",
    };
  }
  if (["mount", "umount", "unshare"].includes(base)) {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: `${base} operation is blocked for reviewer`,
    };
  }
  if (["kill", "pkill", "killall"].includes(base)) {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: "process termination is blocked for reviewer",
    };
  }
  if (["sudo", "su", "chroot"].includes(base)) {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: "privilege escalation is blocked for reviewer",
    };
  }
  if (["reboot", "shutdown", "poweroff", "init"].includes(base)) {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: "system state mutation is blocked for reviewer",
    };
  }

  // C. Git semantic taxonomy
  if (base === "git") {
    const parsed = parseGitInvocation(tokens);
    for (const opt of parsed.globalOpts) {
      if (isSensitivePath(opt)) {
        return {
          allowed: false,
          code: "DENIED_SENSITIVE_PATH",
          reason: `access to secret-bearing path '${opt}' is blocked`,
        };
      }
    }
    const subRes = checkGitCommand(parsed.subcommand, parsed.subArgs);
    if (!subRes.allowed) {
      return subRes;
    }
    return { allowed: true, reason: subRes.reason };
  }

  // D. Direct mutating filesystem commands
  if (MUTATING_BASE_COMMANDS.has(base)) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: `command '${base}' is a mutating command denied for reviewer`,
    };
  }

  // E. In-place file editors
  if (
    base === "sed" &&
    args.some((a) => a === "-i" || a.startsWith("-i") || a.startsWith("--in-place"))
  ) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: "sed -i edits files in place",
    };
  }
  if (
    base === "yq" &&
    args.some((a) => a === "-i" || a.startsWith("-i") || a.startsWith("--inplace"))
  ) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: "yq -i edits files in place",
    };
  }
  if (
    base === "perl" &&
    args.some((a) => a === "-i" || a.startsWith("-i") || /^-.*i/.test(a))
  ) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: "perl -i edits files in place",
    };
  }

  // F. Mutating options on query tools
  if (base === "find" && args.some((a) => FIND_MUTATING_OPTIONS.has(a))) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: "find mutation/exec option is not allowed",
    };
  }
  if (base === "fd" && args.some((a) => FD_EXEC_OPTIONS.has(a))) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: "fd exec option is not allowed",
    };
  }
  if (
    base === "sort" &&
    args.some(
      (a) => a.startsWith("-o") || a === "--output" || a.startsWith("--output="),
    )
  ) {
    return {
      allowed: false,
      code: "ROUTE_TO_REVIEW_SCRATCH",
      route: "review_scratch_exec",
      reason: "sort -o writes to a file; use review_scratch_exec",
    };
  }

  // G. Package mutations
  if (
    ["npm", "pnpm", "yarn", "bun"].includes(base) &&
    ["install", "add", "remove", "uninstall", "update", "publish", "i"].includes(
      args[0],
    )
  ) {
    return {
      allowed: false,
      code: "DENIED_PACKAGE_MUTATION",
      reason: `${base} ${args[0]} mutates packages`,
    };
  }

  // H. Environment dumps & env wrapper
  if (base === "printenv") {
    return {
      allowed: false,
      code: "DENIED_SENSITIVE_PATH",
      reason: "printenv may expose secret-bearing environment variables",
    };
  }
  if (base === "env") {
    let i = 0;
    const takesVal = new Set(["-u", "--unset", "-C", "--chdir", "-S", "--split-string"]);
    while (i < args.length && (args[i].startsWith("-") || args[i].includes("="))) {
      if (takesVal.has(args[i])) {
        i += 2;
      } else {
        i += 1;
      }
    }
    if (i >= args.length) {
      return {
        allowed: false,
        code: "DENIED_SENSITIVE_PATH",
        reason: "env without command may expose secret-bearing environment variables",
      };
    }
    const innerTokens = args.slice(i);
    return checkCommandTokens(innerTokens, depth + 1);
  }

  // I. File output network commands
  if (
    base === "curl" &&
    args.some((a) => a === "-O" || a === "-o" || a.startsWith("-o") || a.startsWith("--output"))
  ) {
    return {
      allowed: false,
      code: "ROUTE_TO_REVIEW_SCRATCH",
      route: "review_scratch_exec",
      reason: "curl file output writes to a file; use review_scratch_exec",
    };
  }
  if (
    base === "wget" &&
    args.some((a) => a === "-O" || a.startsWith("-O") || a.startsWith("--output-document"))
  ) {
    return {
      allowed: false,
      code: "ROUTE_TO_REVIEW_SCRATCH",
      route: "review_scratch_exec",
      reason: "wget output document writes to a file; use review_scratch_exec",
    };
  }

  // J. Shell interpreters executing shell scripts (-c)
  if (["sh", "bash", "zsh", "dash"].includes(base)) {
    const cIdx = args.findIndex((a) => /^-[^-]*c/.test(a));
    if (cIdx >= 0 && args[cIdx + 1]) {
      return checkReviewerShellCommand(args[cIdx + 1], depth + 1);
    }
  }

  // K. SSH remote command
  if (base === "ssh") {
    let i = 0;
    const takesVal = new Set([
      "-B", "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J",
      "-L", "-l", "-m", "-O", "-o", "-p", "-Q", "-R", "-S", "-W", "-w",
    ]);
    for (; i < args.length && args[i].startsWith("-"); i++) {
      if (args[i] === "--") {
        i++;
        break;
      }
      if (takesVal.has(args[i])) i++;
    }
    const remote = args.slice(i + 1).join(" ");
    if (remote) {
      return checkReviewerShellCommand(remote, depth + 1);
    }
  }

  // L. Command wrappers (timeout, nice, nohup, command) - argv recursion
  if (["timeout", "nice", "nohup", "command"].includes(base)) {
    let i = 0;
    for (; i < args.length && args[i].startsWith("-"); i++) {
      if (args[i] === "--") {
        i++;
        break;
      }
      if (["-s", "-k", "-n"].includes(args[i])) i++;
    }
    if (base === "timeout" && i < args.length && !args[i].startsWith("-")) {
      i++;
    }
    const innerTokens = args.slice(i);
    if (innerTokens.length > 0) {
      return checkCommandTokens(innerTokens, depth + 1);
    }
    return { allowed: true, reason: `${base} without command is no-op` };
  }

  // M. xargs wrapper - direct argv recursion (preserves regex alternations & quotes)
  if (base === "xargs") {
    let i = 0;
    const XARGS_TAKES_ARG = new Set([
      "-I", "-i", "-L", "-l", "-n", "-s", "-P", "-a", "-d", "-E", "-e",
      "--max-lines", "--max-args", "--max-chars", "--max-procs",
      "--arg-file", "--delimiter", "--eof", "--replace", "--process-slot-var",
    ]);
    while (i < args.length && args[i].startsWith("-")) {
      const opt = args[i];
      if (opt === "--") {
        i++;
        break;
      }
      if (XARGS_TAKES_ARG.has(opt)) {
        i += 2;
      } else if (opt.includes("=") && XARGS_TAKES_ARG.has(opt.split("=")[0])) {
        i += 1;
      } else if (opt.length > 2 && XARGS_TAKES_ARG.has(opt.slice(0, 2))) {
        i += 1;
      } else {
        i += 1;
      }
    }
    const innerTokens = args.slice(i);
    if (innerTokens.length > 0) {
      return checkCommandTokens(innerTokens, depth + 1);
    }
    return { allowed: true, reason: "xargs defaults to echo, which is read-only" };
  }

  return { allowed: true, reason: `command '${base}' is permitted under reviewer read-only policy` };
}

/**
 * Structured AST-based reviewer shell command classifier.
 *
 * Evaluates semantic guards over all commands, wrappers, subshells, pipelines,
 * and redirections. Filesystem integrity is guaranteed by Bubblewrap at the
 * OS level (workspace mounted read-only).
 *
 * @param {string} command shell command string
 * @param {number} [depth=0] wrapper recursion depth
 * @returns {{allowed: boolean, code?: string, reason: string, route?: string | null}}
 */
export function checkReviewerShellCommand(command, depth = 0) {
  if (typeof command !== "string" || !command.trim()) {
    return { allowed: false, code: "EMPTY_COMMAND", reason: "empty command" };
  }
  if (depth > 12) {
    return {
      allowed: false,
      code: "EXCESSIVE_NESTING",
      reason: "excessively nested shell wrappers",
    };
  }

  if (!sh) {
    try {
      sh = require("./vendor/mvdan-sh.cjs");
    } catch (err) {
      return {
        allowed: false,
        code: "PARSER_UNAVAILABLE",
        reason: `structured shell parser unavailable: ${err.message}`,
      };
    }
  }

  let fileNode;
  try {
    const parser = sh.syntax.NewParser(sh.syntax.Variant(sh.syntax.LangBash));
    fileNode = parser.Parse(command, "command.sh");
  } catch (err) {
    return {
      allowed: false,
      code: "INVALID_SYNTAX",
      reason: `shell syntax error: ${err.message}`,
    };
  }

  let denial = null;
  sh.syntax.Walk(fileNode, (node) => {
    if (denial) return false;
    const nodeType = sh.syntax.NodeType(node);

    // 1. Redirection checks
    if (nodeType === "Redirect") {
      const op = node.Op;
      const target = wordToString(node.Word);

      // Input redirections: < file (Op 56)
      if (op === 56) {
        if (isSensitivePath(target)) {
          denial = {
            allowed: false,
            code: "DENIED_SENSITIVE_PATH",
            reason: `access to secret-bearing path '${target}' is blocked`,
          };
          return false;
        }
        return true;
      }
      // Input herestring/heredocs: <<<, <<, <<- (Ops 63, 61, 62)
      if (op === 61 || op === 62 || op === 63) return true;

      // Input FD dup: <& (Op 58)
      if (op === 58) return true;

      // Output FD dup: >& (Op 59)
      if (op === 59) {
        const isFd = /^\d+$/.test(target) || target === "-";
        if (isFd || target === "/dev/null") return true;
        denial = {
          allowed: false,
          code: "ROUTE_TO_REVIEW_SCRATCH",
          route: "review_scratch_exec",
          reason: `output redirection writes to '${target}'; arbitrary file writes belong in review_scratch_exec`,
        };
        return false;
      }

      // Output file redirections: >, >>, >|, &>, &>>, <> (Ops 54, 55, 60, 64, 65, 57)
      if ([54, 55, 60, 64, 65, 57].includes(op)) {
        if (target === "/dev/null") return true;
        denial = {
          allowed: false,
          code: "ROUTE_TO_REVIEW_SCRATCH",
          route: "review_scratch_exec",
          reason: `output redirection writes to '${target}'; arbitrary file writes belong in review_scratch_exec`,
        };
        return false;
      }
    }

    // 2. Command execution checks
    if (nodeType === "CallExpr") {
      if (!node.Args || node.Args.length === 0) return true;
      const tokens = node.Args.map(wordToString).filter((t) => t.length > 0);
      if (tokens.length === 0) return true;
      const cmdRes = checkCommandTokens(tokens, depth);
      if (!cmdRes.allowed) {
        denial = cmdRes;
        return false;
      }
    }
    return true;
  });

  if (denial) return denial;
  return { allowed: true, reason: "command is permitted under reviewer read-only policy" };
}

/**
 * Backward compatibility wrapper for isReadOnlyShellCommand.
 */
export function isReadOnlyShellCommand(command) {
  const res = checkReviewerShellCommand(command);
  return {
    readOnly: res.allowed,
    code: res.code,
    route: res.route,
    reason: res.reason,
  };
}

/**
 * Permission check for a tool call made by a session with the reviewer identity.
 *
 * Implements capability taxonomy:
 * - READ_ONLY_TOOL: allow
 * - SCRATCH_MUTATION_TOOL: allow (scratch only)
 * - WORKSPACE_MUTATION_TOOL: deny (DENIED_WORKSPACE_MUTATION)
 * - SYSTEM_MUTATION_TOOL: deny (DENIED_SYSTEM_SIDE_EFFECT)
 * - SHELL_TOOL: checkReviewerShellCommand (Bubblewrap workspace-RO boundary)
 * - UNKNOWN: FAIL CLOSED (UNKNOWN_TOOL_CAPABILITY)
 *
 * @param {string | null} tool tool name
 * @param {object | null} args proposed tool arguments
 * @returns {{allowed: boolean, code?: string, reason: string, route?: string | null}}
 */
export function checkReviewerTool(tool, args, capabilities = {}) {
  if (typeof tool !== "string" || tool.length === 0) {
    return {
      allowed: false,
      code: "UNKNOWN_TOOL_CAPABILITY",
      reason: "tool call has no tool name",
    };
  }

  if (tool === "supertask_schedule" || tool === "supertask_upgrade") {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: `${tool} is not permitted within a reviewer task`,
    };
  }

  if (tool === "config_env") {
    if (args?.operation !== "inspect") return {
      allowed: false, code: "DENIED_WORKSPACE_MUTATION",
      reason: "reviewer config_env access is inspect-only; updates remain a worker responsibility",
    };
    if (typeof args.path !== "string" || (isSensitivePath(args.path) && !isEnvConfigPath(args.path))) return {
      allowed: false, code: "DENIED_SENSITIVE_PATH", reason: "config_env cannot inspect a non-environment credential path",
    };
    return { allowed: true, reason: "config_env inspect uses the host's authorized, read-only redacted configuration view" };
  }

  if (tool === "config_search") return {
    allowed: true, reason: "native configuration search enforces grep/read/external permissions and excludes hidden raw values",
  };

  const candidatePath = String(
    args?.filePath ?? args?.path ?? args?.directory ?? args?.file ?? args?.pattern ?? "",
  );
  if (candidatePath && isSensitivePath(candidatePath)) {
    if (tool === "read" && capabilities.safeEnvRead === true && isEnvConfigPath(candidatePath)) return {
      allowed: true, reason: "native read is wrapped by the host's config_env inspect-only view; no raw-read authorization is issued",
    };
    if (tool === "grep" && capabilities.safeEnvGrep === true && isEnvConfigPath(candidatePath)) return {
      allowed: true, reason: "native grep is wrapped by authorized redacted configuration search; hidden values are not searched",
    };
    return {
      allowed: false,
      code: "DENIED_SENSITIVE_PATH",
      reason: `access to secret-bearing path '${candidatePath}' is blocked for the reviewer role; supported env configuration can be inspected with config_env(operation: inspect)`,
    };
  }

  const capability = classifyToolCapability(tool);

  if (capability === TOOL_CAPABILITIES.TASK_TOOL) {
    return {
      allowed: true,
      reason: `${tool} requires the SuperTask bridge's native caller, task ownership, and reviewer permission checks`,
    };
  }

  if (capability === TOOL_CAPABILITIES.WORKSPACE_MUTATION_TOOL) {
    return {
      allowed: false,
      code: "DENIED_WORKSPACE_MUTATION",
      reason: `${tool} is a workspace mutation denied for the reviewer role`,
    };
  }

  if (capability === TOOL_CAPABILITIES.SYSTEM_MUTATION_TOOL) {
    return {
      allowed: false,
      code: "DENIED_SYSTEM_SIDE_EFFECT",
      reason: `${tool} is a system mutation denied for the reviewer role`,
    };
  }

  if (capability === TOOL_CAPABILITIES.SCRATCH_MUTATION_TOOL) {
    return { allowed: true, reason: `${tool} is permitted as reviewer scratch tool` };
  }

  if (capability === TOOL_CAPABILITIES.READ_ONLY_TOOL) {
    return { allowed: true, reason: `${tool} is permitted as reviewer investigation tool` };
  }

  if (capability === TOOL_CAPABILITIES.SHELL_TOOL) {
    const command = args && typeof args.command === "string" ? args.command : "";
    return checkReviewerShellCommand(command);
  }

  // UNKNOWN tool: Fail closed!
  return {
    allowed: false,
    code: "UNKNOWN_TOOL_CAPABILITY",
    reason: `tool '${tool}' has unknown capability; failing closed to prevent unverified mutation`,
  };
}
