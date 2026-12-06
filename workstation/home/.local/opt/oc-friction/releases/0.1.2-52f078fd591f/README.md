# oc-friction

Where tool calls go wrong in real use, read from Core's execution journal (`~/.local/share/opencode/execution`). One Python file, standard library only, read-only. It needs no model and no running service; a 14-day read takes about 0.1 s, so it is run on request and costs nothing between runs.

```
oc-friction                              findings of the last 14 days
oc-friction --days 3 --tool read         one tool, a shorter window
oc-friction --split 2026-11-19T13:32     failure rates before and after a moment
oc-friction --json                       the same as data
```

Findings, each with its count out of the tool's calls and the kind of fix that usually answers it:

| finding | meaning |
|---|---|
| `invalid_arguments` | the same missing or wrong argument, three or more times |
| `unknown_tool` | a tool name the model used that is not offered |
| `failure_streak` | the same failure of one tool three or more times running in a session |
| `unclassified_failure` | failures with no kind, or filed as a crash |
| `output_size` | text results that reach Core's 50 KiB cap as a habit (picture-sized results are left out) |
| `repeat` | identical calls, four or more in one session |

It reports; it does not decide. A count is evidence that something happens, not that a change is worth making. `--split` is how a change is judged afterwards, on real calls.

Limits: the journal holds no input and no message text (the session database does; it is 100 times slower to read and must never be polled), counts a shell command's non-zero exit as a failure, and counts an image's raw bytes as output.

Tests: `python3 -B -m unittest -q`.
