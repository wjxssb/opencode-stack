"""Search of the screen journal by what caused a step and what it showed (2026-12-10, workstream D, Replay History).

A step and its kept recording carry:
  - call: Core's call context (`_meta["ai.opencode/context"]`): the Core step, tool call, message, span and trace
    that caused the input, the same ids the execution journal and Trace use, so a step is found from either side;
  - app / apps: the application under the input and the applications on screen at it (X WM_CLASS of mapped windows);
  - changed regions (steps) and short-lived events (recordings), in screen pixels.

These functions only read records; nothing here touches a screen or repeats an input.
"""

import dynamics

HEX = set("0123456789abcdef")
CALL_KEYS = ("stepID", "toolCallID", "messageID", "spanID", "parentSpanID", "traceID", "sessionID", "rootSessionID",
             "tool", "capability", "agent")


def call_context(meta):
    """The parts of Core's call context worth keeping with a step (short strings only; anything else is dropped)."""
    raw = (meta or {}).get("ai.opencode/context")
    if not isinstance(raw, dict):
        return None
    out = {k: raw[k] for k in CALL_KEYS if isinstance(raw.get(k), str) and 0 < len(raw[k]) <= 200}
    return out or None


def apps_of(image, point=None):
    """(app under point, apps on screen) from a capture's window context (X stacking order, bottom to top)."""
    rows = (getattr(image, "info", None) or {}).get("window_context") or ()
    apps, under = [], None
    for row in rows:
        try:
            _wid, _pid, _start, wm_class, x, y, w, h, state = row
        except (TypeError, ValueError):
            continue
        if state != 2:                                     # X.IsViewable
            continue
        name = (wm_class[1] if len(wm_class) > 1 else wm_class[0] if wm_class else "") or ""
        if not name:
            continue
        if name not in apps:
            apps.append(name)
        if point is not None and x <= point[0] < x + w and y <= point[1] < y + h:
            under = name                                   # the last hit is the topmost
    return under, apps


def span_of(traceparent):
    parts = str(traceparent or "").split("-")
    return parts[2] if len(parts) == 4 else None


def _overlaps(a, b):
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def regions_of(e):
    """The screen-pixel boxes an event says something happened in."""
    d = dynamics.journal_summary(e.get("dynamics"))
    changed = e.get("changed")
    boxes = changed.get("boxes") if isinstance(changed, dict) else None
    out = [b for rows in (boxes, e.get("regions")) for b in dynamics.records(rows) if dynamics.pixel_box(b)]
    out.extend(ev["region"] for ev in d["events"] if dynamics.pixel_box(ev.get("region")))
    for key in ("moving", "blinking", "lasting"):
        out.extend(d[key])
    t = e.get("target") or e.get("point")
    if isinstance(t, (list, tuple)) and len(t) >= 2 and dynamics.pixel_box([*t[:2], 1, 1]):
        out.append([t[0], t[1], 1, 1])
    return out


def anomalies_of(e):
    """Words naming what went wrong or went by in an event: error code, short-lived events, temporal reasons."""
    words = []
    if e.get("error"):
        err = e["error"]
        words += ["error", str(err.get("code") if isinstance(err, dict) else err)]
    d = dynamics.journal_summary(e.get("dynamics"))
    if d.get("error"):
        words += ["error", "dynamics_unavailable"]
    if d.get("events"):
        words += ["short_lived", "popup", "flash"]
    if d.get("still_moving"):
        words.append("still_moving")
    if d.get("blinking"):
        words += ["blinking", "flicker"]
    for r in e.get("temporal") or []:
        words.append(str(r.get("kind") if isinstance(r, dict) else r))
    if isinstance(e.get("changed"), dict) and e["changed"].get("exact_rgb_equal"):
        words.append("nothing_changed")
    return [w.lower() for w in words if w]


def matches(e, q):
    """Does a journal event (step or clip) answer the query? q keys: core_step, span, app, region, anomaly."""
    call = e.get("call") or {}
    if q.get("core_step"):
        want = str(q["core_step"])
        if want not in (call.get("stepID"), call.get("toolCallID"), call.get("messageID")):
            return False
    if q.get("span"):
        want = str(q["span"]).lower()
        if len(want) == 55:                                # a whole traceparent
            want = span_of(want) or want
        if want not in (call.get("spanID"), call.get("parentSpanID"), span_of(e.get("traceparent"))):
            return False
    if q.get("app"):
        want = str(q["app"]).lower()
        names = [e.get("app"), *(e.get("apps") or []), e.get("card")]
        if not any(want in str(n).lower() for n in names if n):
            return False
    if q.get("region"):
        r = q["region"]
        box = [int(r["x"]), int(r["y"]), int(r["width"]), int(r["height"])]
        if not any(_overlaps(box, b) for b in regions_of(e)):
            return False
    if q.get("anomaly"):
        found = anomalies_of(e)
        if q["anomaly"] is True or str(q["anomaly"]).lower() in ("true", "any", "*"):
            if not found:
                return False
        elif not any(str(q["anomaly"]).lower() in w for w in found):
            return False
    return True


def checkpoint_window(checkpoints, selector):
    """The time span a task checkpoint opens: from it to the next checkpoint (or now). selector is an index (negative
    counts from the newest) or words in its `what` / detail. Returns (checkpoint, from_t, to_t or None) or None."""
    rows = sorted([c for c in checkpoints or [] if isinstance(c, dict) and isinstance(c.get("t"), (int, float))],
                  key=lambda c: c["t"])
    if not rows:
        return None
    pick = None
    s = str(selector).strip()
    if s.lstrip("-").isdigit():
        i = int(s)
        if -len(rows) <= i < len(rows):
            pick = i % len(rows)
    else:
        low = s.lower()
        hits = [i for i, c in enumerate(rows) if low in str(c.get("what", "")).lower()
                or any(low == str(v).lower() for k, v in c.items() if k not in ("t", "what"))]
        pick = hits[-1] if hits else None
    if pick is None:
        return None
    nxt = rows[pick + 1]["t"] if pick + 1 < len(rows) else None
    return rows[pick], rows[pick]["t"], nxt
