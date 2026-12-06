---
description: Review current task through the persistent Inline Reviewer
subtask: false
tool: review
tool_input: {"focus": "$ARGUMENTS", "why": "The user ran /review."}
---

The user ran /review: OpenCode runs the independent review of this task as this turn's first call (the `review` tool). Read its result, then fix what it found or tell the user it passed. Do not run another review, a subagent or your own check in its place. User scope or concerns: $ARGUMENTS
