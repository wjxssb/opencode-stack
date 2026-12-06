# Goal

A goal is a state of a session, not an agent. `/goal <finish line>` in any primary session (build) makes it work turn after turn until the finish line is verified, the agent is blocked on the user, or a budget runs out. The session keeps its agent, tools, prompt, model and Core's own continuations. A session without a goal gets nothing from this plugin: no prompt text, and `goal_checkpoint` is withheld.

Optional `check: <command>` / `verify: <command>` / `验收命令: <command>` lines name commands the harness runs itself, in the directory the goal was set in, when the agent reports the goal met; all must exit 0. Files those commands name are hashed when the goal is set: if one changed during the work, a passing check ends in `review` for the user, not in `verified`. With no check, a completion claim needs passed milestones with evidence and waits for `/goal confirm`.

What a long task gets:

- **Continuation across turns**, bounded by turns (default 25) and working minutes (default 240). Three turns in a row without a tool call end the goal.
- **Waiting.** A turn that ends with `GOAL_STATUS: waiting` while a background command or subagent of the session is still running is not continued: Core's own completion notice wakes the session. Waiting costs no turn and no working time. A wait with nothing running is continued and told so.
- **Catch-up.** Every turn end is handled exactly once, named by the session's idle time. After a reconnect or a restart the plugin handles turn ends it did not hear about.
- **Milestones and evidence** (`goal_checkpoint`), kept across turns, compaction and sessions. They travel in the request's data frame, not in the system prompt, so recording progress does not re-evaluate the prompt.
- **Comparing alternatives.** `goal_checkpoint` takes measured candidates and objectives (`min`/`max` per metric) and returns the ones no other candidate beats on every measure.
- **Take-over.** `/goal resume ses_…` in another session takes an unfinished goal over with its milestones and used budget; the source is marked moved.

Controls: `/goal` status; `/goal pause`; `/goal resume [ses_…]`; `/goal edit <full revised objective and optional budgets>`; `/goal confirm`; `/goal clear`. Answers to these are short turns that spend no goal budget.

State: one JSON file per session under `~/.local/state/opencode-goal/sessions` (0600); states written by 0.2.0 are read as they are. No scheduler, database, model or network of its own.

Not done: a status display outside the transcript, and export of a goal as a Files work-package hand-over.

Reference: OpenAI's Goals completion contract (https://developers.openai.com/cookbook/examples/codex/using_goals_in_codex).

## In the sidebar (0.4.0)

Core's sidebar has a Goal section (Core 5.75, `tui/src/feature-plugins/sidebar/goal.tsx`). It asks this plugin's RPC
`opencode-goal`:

- `view {sessionID}` → `{goal}`: the state in one word (`active`, `waiting`, `paused`, `review`, `done`), the finish line,
  turns and active minutes, the milestones with their status, the next action, and the actions offered now. It reads the
  state file: no model call, no message. `null` without a goal (never set, cleared, or moved to another session).
  Evidence stays out of it.
- `act {sessionID, op}` with `pause`, `resume`, `clear` or `confirm`: the command of the same name without the one-line
  answer turn. `resume` keeps its message, because that message starts the work again. An action the view does not offer
  changes nothing (`refused: "not_offered"`).

A goal at rest can be accepted (0.4.3): `confirm` (the command, and the sidebar's accept) works for a goal awaiting
confirmation and for a paused or stopped one whose every milestone is recorded as passed; the sidebar offers it first
there. Agents often end with "blocked — delivered, awaiting your confirmation" instead of "met", which pauses the goal:
before 0.4.3 such a goal could only be resumed or cleared. The view says `blocked: true` when the goal is paused
because the agent reported that only the user can go on, with the agent's note. Accepting is the user's word: the goal
ends as accepted, never as verified.

`goal_checkpoint` is offered while the session has a goal whose progress can be recorded (0.4.2): worked on, paused,
stopped by itself or awaiting the user's confirmation. Before 0.4.2 it was withheld unless the goal was active, and a
turn in which the user asked the agent to look again ended in "Tool is not available for this request". A paused goal's
request carries the milestones (no turn or budget), and recording changes nothing else about the goal. Without a goal,
or after it is finished, the tool is withheld and the refusal says which.

`goal_checkpoint` merges milestones by id (0.4.1): a call sends only the milestones that changed. `{id, status, evidence}`
updates a recorded one (its title stays), a new id needs a title, `remove: [ids]` drops one, and `next` alone moves the
next action. The result is always the whole list. Before 0.4.1 the list replaced the plan and every item needed a title.

A milestone's `status` may be left out in `goal_checkpoint` (0.3.9): pending for a new milestone, unchanged for one
already recorded.


## Task ledger, defects and escalation (0.5.0, 2026-12-06)

The 2026-12-06 audit (pelican animation: the user found clipping and a wrong beak after "33/33 passed"; the same beak
was tuned three times before the part was removed) showed what a long task loses: defects, what was tried, what the
user rejected. 0.5.0 keeps them in the same record, with or without `/goal`:

- `goal_checkpoint` is offered in every main session. Its first record without a goal starts a **task ledger**
  (state `ledger`: the frame and the tool, no continuation, no budget, no sidebar entry). `/goal` later takes it over.
  After a finished goal, a record carries the goal's checkpoint on as a ledger (defects found after delivery).
- `defects[{id, symptom, status: open|fixed|verified|wontfix, where, found_by, evidence, refs}]`, merged by id. A fixed
  or verified defect set open again counts as **came back** (`reopened`). `verified`/`wontfix` need evidence.
- Milestones may be `failed` (a verification failed; `attempts` counts) and carry `refs`.
- `tried[{approach, result, defect}]` (last 12 kept, 6 in the frame) and `rejected[{design, quote}]` (the user's own
  rejections, 16 kept, all in the frame).
- **Escalation** from the record alone: a defect back once, a milestone failed twice or two check failures in a row
  → level 3 (measure instead of eyeballing, other views/times, is the acceptance right?); more → level 4/5 (stop
  tuning, record the try, change tool/method/representation, ask if it is taste, independent check before "fixed").
  It rides in the frame and in the goal's continuation message.
- A goal is not `met` while a defect is open or only `fixed` (reason `open_defects`).
- A **subagent** gets no tool and a read-only frame with the task as the user defined it: goal, acceptance titles,
  the user's rejections and references. The caller's own findings (defects, tries, statuses) are not shown, so a check
  it asks for stays independent; what it wants examined goes in its brief (one `session.get` per child session, cached).
