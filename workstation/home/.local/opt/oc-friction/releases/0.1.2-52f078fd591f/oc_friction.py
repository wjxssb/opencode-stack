#!/usr/bin/env python3
"""oc-friction: where tool calls go wrong in real use, read from Core's execution journal. No model, no service.

The journal (~/.local/share/opencode/execution/journal-*.jsonl[.sealed]) has one RUNNING row per tool call (tool,
model, session, args hash) and one terminal row (state, duration, output bytes, failure kind/code/issues), Code Mode
inner calls included. A 14-day read takes about a tenth of a second, so this runs on request and costs nothing
between runs. It reports findings, each with its count and the kind of fix that usually answers it; deciding whether
a finding is worth a change stays with whoever reads it.

  oc-friction                         findings of the last 14 days
  oc-friction --days 3 --tool read    one tool, a shorter window
  oc-friction --split 2026-11-19T13:32   failure rates before and after a moment (did a change help?)
  oc-friction --json                  the same as data
"""
import argparse, collections, glob, json, os, re, sys, time

TERMINAL = ("COMMITTED", "VERIFYING", "FAILED", "UNKNOWN", "BLOCKED")
BAD = ("FAILED", "UNKNOWN", "BLOCKED")
CAP = 50 * 1024          # Core cuts a result at 2,000 lines or 50 KiB
MEDIA = 300 * 1024       # a result this large is an image or a file, not text
DETAILS = ("duration_ms", "output_bytes", "failure", "error")
ORDER = ("invalid_arguments", "unknown_tool", "failure_streak", "unclassified_failure", "output_size", "repeat")


def read_journal(directory, lo, hi):
    """Each call once: its RUNNING row joined with its last terminal row (VERIFYING gives way to what follows)."""
    start, end = {}, {}
    for name in glob.glob(os.path.join(directory, "journal-*")):
        try:
            if os.path.getmtime(name) * 1000 < lo:
                continue
            handle = open(name, errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or not lo <= row.get("at", 0) < hi:
                    continue
                state, step = row.get("state"), row.get("step_id")
                if state == "RUNNING" and row.get("tool") and step:
                    # When Core rotates a journal segment it writes every open call again (carried: true) at the
                    # rotation time. The call began at its first row: a carried copy stands in only when that
                    # row is not in the window, and among copies the earliest is the nearest to the truth.
                    known = start.get(step)
                    carried = bool(row.get("carried"))
                    if (known is None or (bool(known.get("carried")) and not carried)
                            or (bool(known.get("carried")) == carried and row["at"] < known["at"])):
                        start[step] = row
                elif state in TERMINAL and step:
                    # A call can have several terminal rows: the one with the outcome (duration, output size, failure)
                    # and later sparse ones that only say where the result was delivered or that it was verified.
                    # They are folded: details are kept from whichever row has them, the state is the newest one
                    # (VERIFYING gives way to anything that settles it), in whatever order the files are read.
                    known = end.get(step)
                    if known is None:
                        end[step] = dict(row)
                        continue
                    newer = row.get("at", 0) >= known.get("at", 0)
                    settled = known["state"] if state == "VERIFYING" and known["state"] != "VERIFYING" else (
                        state if newer or known["state"] == "VERIFYING" else known["state"])
                    merged = dict(known)
                    for key, value in row.items():
                        # an outcome detail is never replaced by a row that lacks it, nor by a second opinion
                        if value is not None and (merged.get(key) is None or (key not in DETAILS and newer)):
                            merged[key] = value
                    merged["state"], merged["at"] = settled, max(row.get("at", 0), known.get("at", 0))
                    end[step] = merged
    calls = []
    for step, a in start.items():
        e = end.get(step) or {}
        failure = e.get("failure") or {}
        calls.append({"at": a["at"], "tool": a["tool"], "model": a.get("model") or "?", "session": a.get("session_id"),
                      "args": a.get("args_sha256"), "state": e.get("state"), "ms": e.get("duration_ms"),
                      "bytes": e.get("output_bytes"), "kind": failure.get("kind"), "code": failure.get("code"),
                      "issues": tuple(failure.get("issues") or ())})
    calls.sort(key=lambda c: c["at"])
    return calls


def pct(values, p):
    values = sorted(v for v in values if isinstance(v, (int, float)))
    if not values:
        return None
    k = (len(values) - 1) * p
    f = int(k)
    c = min(f + 1, len(values) - 1)
    return int(values[f] + (values[c] - values[f]) * (k - f))


def per_tool(calls):
    table = {}
    for c in calls:
        t = table.setdefault(c["tool"], {"calls": 0, "failed": 0, "kinds": collections.Counter(), "ms": [], "bytes": []})
        t["calls"] += 1
        if c["state"] in BAD:
            t["failed"] += 1
            t["kinds"][c["kind"] or "unclassified"] += 1
        t["ms"].append(c["ms"])
        t["bytes"].append(c["bytes"])
    return {tool: {"calls": t["calls"], "failed": t["failed"], "rate": round(t["failed"] / t["calls"], 4),
                   "kinds": dict(t["kinds"]), "p50_ms": pct(t["ms"], .5), "p95_ms": pct(t["ms"], .95),
                   "p95_bytes": pct(t["bytes"], .95),
                   "total_s": int(sum(v for v in t["ms"] if isinstance(v, (int, float))) / 1000)}
            for tool, t in table.items()}


def findings(calls, minimum=3):
    """Concrete, countable friction. `minimum` is the least evidence a finding needs (a single failure is noise)."""
    out = []
    models = lambda rows: ", ".join(f"{m} {n}" for m, n in collections.Counter(r["model"] for r in rows).most_common(3))
    totals = collections.Counter(c["tool"] for c in calls)

    # The model sent arguments the schema refuses: the same missing or wrong key again and again.
    by_issue = collections.defaultdict(list)
    for c in calls:
        if c["state"] in BAD and c["kind"] == "invalid_arguments" and c["code"] not in ("unknown_tool", "tool_not_offered"):
            for issue in c["issues"] or ("(no issue recorded)",):
                by_issue[(c["tool"], issue)].append(c)
    for (tool, issue), rows in by_issue.items():
        if len(rows) >= minimum:
            out.append({"kind": "invalid_arguments", "tool": tool, "count": len(rows), "of_calls": totals[tool],
                        "what": f"`{issue}` ({models(rows)})",
                        "fix": "an input repair or alias when the intended value is in the call; otherwise the parameter's description or order"})

    # A tool name that does not exist: the model's name for something that does.
    unknown = collections.defaultdict(list)
    for c in calls:
        if c["state"] in BAD and c["code"] in ("unknown_tool", "tool_not_offered"):
            unknown[c["tool"]].append(c)
    for tool, rows in unknown.items():
        if len(rows) >= max(2, minimum - 1):
            out.append({"kind": "unknown_tool", "tool": tool, "count": len(rows), "of_calls": totals[tool],
                        "what": f"called but not offered ({models(rows)})",
                        "fix": "an alias, or a word in the real tool's description; check whether it was withheld on purpose"})

    # The same failure of the same tool several times running in one session: the error text did not help.
    streaks = collections.Counter()
    longest = {}
    last = {}
    for c in calls:
        key = (c["session"], c["tool"])
        sign = (c["kind"], c["code"], c["issues"]) if c["state"] in BAD else None
        run = last.get(key, (None, 0))
        run = (sign, run[1] + 1) if sign is not None and run[0] == sign else (sign, 1 if sign is not None else 0)
        last[key] = run
        if sign is not None and run[1] >= minimum:
            name = (c["tool"], c["code"] or c["kind"] or "unclassified")
            if run[1] == minimum:
                streaks[name] += 1
            longest[name] = max(longest.get(name, 0), run[1])
    for (tool, code), n in streaks.items():
        out.append({"kind": "failure_streak", "tool": tool, "count": n, "of_calls": totals[tool],
                    "what": f"`{code}` {minimum}+ times in a row, longest {longest[(tool, code)]}",
                    "fix": "the error message: say what to send or do next; or repair the input"})

    # Identical calls repeated in one session (same arguments hash).
    same = collections.Counter((c["session"], c["tool"], c["args"]) for c in calls if c["args"])
    repeated = collections.defaultdict(list)
    for (session, tool, _), n in same.items():
        if n >= minimum + 1:
            repeated[tool].append(n)
    for tool, groups in repeated.items():
        out.append({"kind": "repeat", "tool": tool, "count": sum(groups), "of_calls": totals[tool],
                    "what": f"{len(groups)} identical-call group(s), largest {max(groups)}",
                    "fix": "a fresh look at a changing screen is fine; otherwise the result should say it is unchanged"})

    # Results that reach Core's cap as a habit: the tool's answer is larger than anyone reads.
    sizes = collections.defaultdict(list)
    for c in calls:
        if isinstance(c["bytes"], int) and c["state"] not in BAD:
            sizes[c["tool"]].append(c["bytes"])
    for tool, values in sizes.items():
        large = [v for v in values if v >= CAP]
        # The journal counts an image's raw bytes. Results that are mostly far beyond the text cap are pictures, which
        # Core bounds separately: they are not a wording problem and are left out.
        if len(large) >= minimum and len(large) / len(values) >= .05 and pct(large, .5) < MEDIA:
            out.append({"kind": "output_size", "tool": tool, "count": len(large), "of_calls": len(values),
                        "what": f"text results of {CAP // 1024} KiB or more, cut by Core's cap (median of those {pct(large, .5)} B)",
                        "fix": "trim the tool's answer: counts and a reference instead of the whole body"})

    # Failures nobody classified hide what they are.
    blind = collections.Counter(c["tool"] for c in calls if c["state"] in BAD and (c["kind"] in (None, "tool_crash")))
    for tool, n in blind.items():
        if n >= minimum:
            out.append({"kind": "unclassified_failure", "tool": tool, "count": n, "of_calls": totals[tool],
                        "what": "failed with no kind, or as tool_crash",
                        "fix": "read a few: guard refusals and stale-file errors land here until the tool names its failure kind"})

    # What the model got wrong first (cheap to fix, every occurrence is a wasted call), then the rest by evidence.
    out.sort(key=lambda f: (ORDER.index(f["kind"]), -f["count"], f["tool"]))
    return out


def split_report(calls, moment):
    """Failure rate per tool before and after a moment: what a change did, on real calls."""
    before, after = per_tool([c for c in calls if c["at"] < moment]), per_tool([c for c in calls if c["at"] >= moment])
    rows = []
    for tool in sorted(set(before) | set(after)):
        b, a = before.get(tool), after.get(tool)
        rows.append({"tool": tool, "before": b and {"calls": b["calls"], "failed": b["failed"], "rate": b["rate"]},
                     "after": a and {"calls": a["calls"], "failed": a["failed"], "rate": a["rate"]}})
    return rows


def when(text):
    if re.fullmatch(r"\d{10,13}", text):
        return int(text) if len(text) == 13 else int(text) * 1000
    for form in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(time.mktime(time.strptime(text, form)) * 1000)
        except ValueError:
            pass
    raise SystemExit(f"oc-friction: cannot read the time {text!r} (use 2026-11-19T13:32 or epoch seconds)")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--journal", default=os.path.expanduser("~/.local/share/opencode/execution"))
    p.add_argument("--days", type=float, default=14)
    p.add_argument("--tool", help="only this tool")
    p.add_argument("--min", type=int, default=3, help="least evidence a finding needs (default 3)")
    p.add_argument("--top", type=int, default=12)
    p.add_argument("--split", help="compare failure rates before and after this moment")
    p.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    now = int(time.time() * 1000)
    started = time.time()
    calls = read_journal(a.journal, now - int(a.days * 86400_000), now + 1)
    if a.tool:
        calls = [c for c in calls if c["tool"] == a.tool]
    data = {"window_days": a.days, "calls": len(calls), "failed": sum(1 for c in calls if c["state"] in BAD),
            "read_seconds": round(time.time() - started, 3)}
    if a.split:
        data["split_at"] = a.split
        data["split"] = split_report(calls, when(a.split))
    else:
        data["findings"] = findings(calls, a.min)[: a.top]
        tools = per_tool(calls)
        data["tools"] = dict(sorted(tools.items(), key=lambda kv: -kv[1]["failed"])[: a.top])
    if a.json:
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return 0
    print(f"{data['calls']} tool calls, {data['failed']} failed, last {a.days:g} days (read in {data['read_seconds']} s)")
    if a.split:
        print(f"\nfailure rate before / after {a.split}  (calls failed rate)")
        cell = lambda v: "—" if not v else f"{v['calls']} {v['failed']} {v['rate']:.1%}"
        for row in data["split"]:
            if (row["before"] or {}).get("failed") or (row["after"] or {}).get("failed"):
                print(f"  {row['tool']}: {cell(row['before'])}  →  {cell(row['after'])}")
        return 0
    if not data["findings"]:
        print("no finding with enough evidence")
    for f in data["findings"]:
        print(f"- [{f['kind']}] {f['tool']}: {f['count']} of {f['of_calls']} calls — {f['what']}\n    usual fix: {f['fix']}")
    print("\nmost failures by tool (calls failed rate | kinds | p95 ms | p95 bytes)")
    for tool, t in data["tools"].items():
        if t["failed"]:
            kinds = ", ".join(f"{k} {n}" for k, n in sorted(t["kinds"].items(), key=lambda kv: -kv[1]))
            print(f"  {tool}: {t['calls']} {t['failed']} {t['rate']:.1%} | {kinds} | {t['p95_ms']} | {t['p95_bytes']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
