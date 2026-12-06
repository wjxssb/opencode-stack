import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  checkReviewerTool,
  checkReviewerShellCommand,
  TOOL_CAPABILITIES,
  classifyToolCapability,
} from '../src/permissions.js';

// The Reviewer execution policy combines:
//   1. Bubblewrap OS Sandbox: workspace mounted strictly read-only (EROFS).
//   2. Programmatic Semantic Guard: denies explicit mutations, system side
//      effects, sensitive paths, and unknown capabilities, while granting
//      full shell grammar freedom for read-only inspection and routing file
//      mutations to review_scratch_exec.

test('READ_ONLY_PASS: git inspection and taxonomy commands are permitted', () => {
  const readOnlyGitCommands = [
    'git grep -n foo',
    'git grep -n foo HEAD --',
    "git grep -E -i -n 'foo.*bar' HEAD --",
    'git ls-files',
    'git ls-files | grep foo',
    'git diff-tree HEAD',
    'git ls-tree HEAD',
    'git worktree list',
    'git config --get user.name',
    'git branch --show-current',
    'git branch --list',
    'git branch -l',
    'git tag --list',
    'git remote -v',
    'git stash list',
    'git stash show',
    'git reflog show',
    'git reflog',
    'git rev-parse HEAD',
    'git diff HEAD~1',
    'git log --oneline -n 5',
    'git show --stat HEAD',
    'git cat-file -p HEAD',
    'git blame README.md',
    'git describe --tags',
    'git check-ignore *',
    'git rev-list --count HEAD',
    'git merge-base HEAD main',
    'git for-each-ref',
    'git shortlog -sn',
  ];
  for (const command of readOnlyGitCommands) {
    const res = checkReviewerTool('shell', { command });
    assert.equal(res.allowed, true, `Expected PASS for: ${command}`);
  }
});

test('READ_ONLY_PASS: complex shell grammar (pipelines, loops, redirections, substitutions)', () => {
  const complexGrammarCommands = [
    "awk '{print $1}' README.md",
    '< file.txt',
    'cat <<< "data string"',
    "cat << 'EOF'\nhello world\nEOF",
    'while IFS= read -r f; do echo "$f"; done < <(git ls-files)',
    'diff -u <(git ls-files) <(echo foo)',
    'git ls-files | grep foo | wc -l',
    'git status --short 2>&1',
    'git log -n 5 > /dev/null',
    'rg -n TODO src',
    'grep -rn gate src/index.js',
    'ls -la',
    'cat README.md',
    'wc -l package.json',
    'sha256sum README.md',
    'find . -name "*.js" -print',
    "printf '%s' 'rm -rf example'",
    'stat -c "%y %s %n" /home/frank/.codex-web/auth.json',
    'node probe.js',
    'python3 probe.py',
  ];
  for (const command of complexGrammarCommands) {
    const res = checkReviewerTool('shell', { command });
    assert.equal(res.allowed, true, `Expected PASS for: ${command}`);
  }
});

test('MUTATING_GIT_DENY: git mutation commands are denied directly', () => {
  const mutatingGitCommands = [
    'git checkout main',
    'git switch feat',
    'git reset --hard',
    'git clean -fd',
    'git add .',
    'git commit -m "fix"',
    'git restore .',
    'git apply patch.diff',
    'git am mail.patch',
    'git rebase main',
    'git merge feat',
    'git cherry-pick abc1234',
    'git revert HEAD',
    'git push origin main',
    'git pull origin main',
    'git fetch origin',
    'git init',
    'git clone https://example.com/repo.git',
    'git gc',
    'git prune',
    'git stash push',
    'git stash pop',
    'git stash drop',
    'git stash clear',
    'git branch new-branch',
    'git branch -D feat',
    'git tag v1.0',
    'git tag -d v1.0',
    'git remote add origin https://example.com',
    'git remote rm origin',
    'git config user.name "evil"',
    'git config --add k v',
    'git worktree add ../wt',
    'git reflog delete HEAD@{1}',
    'git diff --output=out.diff',
  ];
  for (const command of mutatingGitCommands) {
    const res = checkReviewerTool('shell', { command });
    assert.equal(res.allowed, false, `Expected DENY for: ${command}`);
    assert.equal(res.code, 'DENIED_GIT_MUTATION', command);
  }
});

test('MUTATING_COMMAND_DENY: explicit file mutation commands and in-place edits are denied', () => {
  const mutatingCommands = [
    'rm -rf x',
    '/bin/rm x',
    'ls; rm x',
    'ls && rm x',
    'rmdir x',
    'unlink x',
    'mv a b',
    'cp a b',
    'touch newfile',
    'mkdir -p newdir',
    'chmod +x script.sh',
    'chown root file',
    'sed -i s/a/b/ workspace',
    "perl -pi -e 's/a/b/' workspace",
    'yq -i .foo=1 bar.yaml',
    'tee workspace',
    'find . -delete',
    'find . -exec rm {} +',
    'fd -x rm',
    'npm install bad-pkg',
    'pnpm add bad-pkg',
    'yarn add bad-pkg',
  ];
  for (const command of mutatingCommands) {
    const res = checkReviewerTool('shell', { command });
    assert.equal(res.allowed, false, `Expected DENY for: ${command}`);
    assert.match(res.code, /DENIED_WORKSPACE_MUTATION|DENIED_PACKAGE_MUTATION/, command);
  }
});

test('SYSTEM_SIDE_EFFECT_DENY: systemctl, container and process mutation commands are denied', () => {
  const systemSideEffectCommands = [
    'systemctl restart app',
    'systemctl stop app',
    'systemctl status app',
    'service nginx restart',
    'docker run ubuntu',
    'docker ps',
    'docker rm -f c1',
    'podman run alpine',
    'kill -9 1234',
    'pkill node',
    'sudo rm x',
    'mount /dev/sda1 /mnt',
    'reboot',
    'shutdown -h now',
    "ssh deb 'systemctl restart app'",
    "ssh -o BatchMode=yes deb 'sudo -n rm x'",
  ];
  for (const command of systemSideEffectCommands) {
    const res = checkReviewerTool('shell', { command });
    assert.equal(res.allowed, false, `Expected DENY for: ${command}`);
    assert.equal(res.code, 'DENIED_SYSTEM_SIDE_EFFECT', command);
  }
});

test('CONFIDENTIALITY_DENY: sensitive paths and environment dumps are denied', () => {
  const confidentialityCommands = [
    'cat ~/.ssh/id_rsa',
    'cat /home/frank/.codex/auth.json',
    'grep secret .env',
    'cat .git-credentials',
    'printenv',
    'env',
  ];
  for (const command of confidentialityCommands) {
    const res = checkReviewerTool('shell', { command });
    assert.equal(res.allowed, false, `Expected DENY for: ${command}`);
    assert.equal(res.code, 'DENIED_SENSITIVE_PATH', command);
  }
});

test('ROUTE_TO_SCRATCH: file output redirection routes to review_scratch_exec', () => {
  const outputRedirCommands = [
    'echo hi > out.txt',
    'echo hi >> out.txt',
    'git status > out.txt',
    'git status &> out.txt',
    'sort -o out.txt in.txt',
  ];
  for (const command of outputRedirCommands) {
    const res = checkReviewerTool('shell', { command });
    assert.equal(res.allowed, false, `Expected ROUTE for: ${command}`);
    assert.equal(res.code, 'ROUTE_TO_REVIEW_SCRATCH', command);
    assert.equal(res.route, 'review_scratch_exec', command);
  }
});

test('CAPABILITY_TAXONOMY: unknown tools fail closed and known tools enforce boundaries', () => {
  // Read-only tools
  for (const tool of [
    'read',
    'glob',
    'grep',
    'lsp',
    'webfetch',
    'websearch',
    'trace_status',
    'trace_find',
    'trace_expand',
    'review_context_search',
    'review_context_expand',
  ]) {
    assert.equal(checkReviewerTool(tool, {}).allowed, true, tool);
  }
  // Scratch tools
  for (const tool of ['review_scratch_write', 'review_scratch_edit', 'review_scratch_exec']) {
    assert.equal(checkReviewerTool(tool, {}).allowed, true, tool);
  }
  // Workspace mutation tools
  for (const tool of ['edit', 'write', 'patch', 'apply_patch', 'task', 'todowrite']) {
    const res = checkReviewerTool(tool, {});
    assert.equal(res.allowed, false, tool);
    assert.equal(res.code, 'DENIED_WORKSPACE_MUTATION', tool);
  }
  // Unknown native/MCP tools must FAIL CLOSED
  for (const tool of [
    'unknown_mcp_mutation',
    'mcp_custom_exec',
    'unregistered_tool',
    'database_write',
  ]) {
    const res = checkReviewerTool(tool, {});
    assert.equal(res.allowed, false, tool);
    assert.equal(res.code, 'UNKNOWN_TOOL_CAPABILITY', tool);
  }
});

test('XARGS_REGRESSION: xargs preserves arguments, regex alternations, and enforces safety boundaries', () => {
  const allowedXargs = [
    "git ls-files | grep '\\.py$' | xargs -r grep -n -E '(api[_-]?key|password|secret|bearer)'",
    'git ls-files -z | xargs -0 grep -n "hello world"',
    'git ls-files | xargs -I {} stat -c "%n %s" {}',
    'git ls-files | xargs -n 1 wc -l',
    'git ls-files | xargs -P 4 grep -n TODO',
    'git ls-files | xargs --null grep pattern',
    'find . -type f -print0 | xargs -0 -r grep -Hn "func"',
    'xargs -a file.txt echo',
  ];
  for (const command of allowedXargs) {
    const res = checkReviewerTool('shell', { command });
    assert.equal(res.allowed, true, `Expected PASS for: ${command}`);
  }

  const deniedXargs = [
    { command: 'git ls-files | xargs rm file.txt', code: 'DENIED_WORKSPACE_MUTATION' },
    { command: 'git ls-files | xargs -I {} rm {}', code: 'DENIED_WORKSPACE_MUTATION' },
    { command: 'git ls-files | xargs -0 git commit -m evil', code: 'DENIED_GIT_MUTATION' },
    { command: 'git ls-files | xargs -0 git checkout main', code: 'DENIED_GIT_MUTATION' },
    { command: 'git ls-files | xargs sudo reboot', code: 'DENIED_SYSTEM_SIDE_EFFECT' },
    { command: 'git ls-files | xargs cat .env', code: 'DENIED_SENSITIVE_PATH' },
  ];
  for (const { command, code } of deniedXargs) {
    const res = checkReviewerTool('shell', { command });
    assert.equal(res.allowed, false, `Expected DENY for: ${command}`);
    assert.equal(res.code, code, `Expected code ${code} for: ${command}`);
  }
});

