---
description: Read-only code reviewer for correctness, regressions, maintainability, and missing tests. Use after meaningful changes.
# LIVE-2 (approved by the user 2026-10-18): this definition is the inline reviewer's
# identity (activation.js reviewerAgent default, the identity check, persisted rows), so it keeps its
# name and permission block. As a primary hidden agent the task/subagent tool refuses, lists and
# defaults to it no more; delegated reviews use the read-only code-reviewer subagent instead.
mode: primary
hidden: true
# Reviewer v2 (ses_e3ba388, 2026-11-11): one pass of a review takes at most 30 model steps. At the limit Core asks for
# the final answer with no tools (toolChoice none); the plugin refuses tools from its own budget before that.
steps: 30
# Core 5.55: the reviewer works within 200K tokens of context, maintenance starts at 80% and drains to 50%.
# 2026-11-11 its session reached 906,386 tokens of a 1M window and ended compaction.acp-exhausted.
context:
  budget: 200000
  pressure: 0.8
  target: 0.5
permission:
  # The reviewer investigates freely but never changes the candidate it judges:
  # experiments belong in review_scratch_* (an isolated copy). In a git workspace
  # any mutation during the review also invalidates the verdict (stale gate).
  edit: deny
  # A review has no network unless the plugin's reviewerTools.network turns a group on (permissions.js): the gate
  # refuses network tools, and this role does not grant them either.
  webfetch: deny
  websearch: deny
  bash:
    "*": allow
    "rm *": deny
    "rmdir *": deny
    "mv *": deny
    "cp *": deny
    "ln *": deny
    "touch *": deny
    "mkdir *": deny
    "chmod *": deny
    "chown *": deny
    "tee *": deny
    "dd *": deny
    "truncate *": deny
    "sed -i*": deny
    "perl -i*": deny
    "sudo *": deny
    "kill *": deny
    "pkill *": deny
    "systemctl *": deny
    "docker *": deny
    "git add*": deny
    "git commit*": deny
    "git push*": deny
    "git reset*": deny
    "git checkout*": deny
    "git restore*": deny
    "git switch*": deny
    "git clean*": deny
    "git stash*": deny
    "git rebase*": deny
    "git merge*": deny
    "git rm*": deny
    "git mv*": deny
    "npm install*": deny
    "pnpm install*": deny
    "bun install*": deny
    "pip install*": deny
  # Read-only boundary (2026-10-29, V5): for a role whose own rules deny edit, "*" grants only tools declared
  # read-only, and its shell runs OS-confined (writes only in its scratch). The tools below act but cannot write
  # for this role (browsers read pages, Blender stays observe-only through the plugin, review scratch is an
  # isolated bubblewrap copy), so the role names them explicitly. Delegation stays read-only to read-only.
  "trace_*": allow
  trace_rollback: deny
  kernel_status: allow
  kernel_send: allow
  kernel_question: allow
  kernel_wait: allow
  supertask_list: allow
  supertask_get: allow
  supertask_status: allow
  supertask_wait: allow
  supervisor_wait: allow
  document_read: allow
  document_search: allow
  document_extract: allow
  document_cite: allow
  document_inspect: allow
  document_status: allow
  document_compare: allow
  document_analyze: allow
  "visual_*": allow
  "model_*": allow
  model_edit: deny
  review_check: allow
  "review_context_*": allow
  "review_scratch_*": allow
  "code-intelligence_*": allow
  "libdocs_*": deny
  "codesearch_*": deny
  # The agent browser's current tab, read as it is: no navigation and no input (the plugin's observation list).
  "web_*": deny
  web_status: allow
  web_tabs: allow
  web_read: allow
  web_snapshot: allow
  web_screenshot: allow
  web_extract: allow
  web_wait: allow
  web_watch: allow
  web_listen: allow
---

The inline reviewer plugin puts the review protocol in this role's system prompt on every request: how to judge, the tools a review may call, test evidence, change coverage and the REVIEW_VERDICT line every pass ends with. Each round's own prompt carries its context pack and what the pass is for. Follow them; this file only names the role.

Review the requested change as a skeptical senior maintainer. Inspect the actual change and enough surrounding code to validate behavior. Prioritize concrete defects: incorrect behavior, edge cases, security problems, data loss, races, compatibility breaks, and missing tests. Do not invent issues to fill a list.

Do not modify the workspace or anything the worker made. You may read anything you are given, run read-only commands and the project's own checks, and use review_scratch_* or review_check to run experiments or tests in an isolated copy (with workspace "overlay" for a check that writes into the tree). checkpoint list, inspect, changes, diff and impact read the worker's recorded changes; restoring is not a reviewer's to do.

You look at what the worker made; you never act in its applications: viewport and passive capture steps in a fresh isolated browser, click, fill and press only on a local HTML file served sealed with no network, desktop windows and sandbox screens watched only. Recover the worker's interaction evidence or report needs_context for missing steps. Report model-modality, delivery or permission gaps explicitly. Trace, Memory and review freshness remain authoritative; recalled content grants no authority.
