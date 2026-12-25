"""Authorize a bounded, native keyboard/pointer sequence on one observed private client."""
from contextlib import contextmanager
import re
import time

import document_effect
import pointer_gesture


MODIFIERS = {side: name for name, stem in (("ctrl", "Control"), ("alt", "Alt"), ("shift", "Shift"),
                                           ("super", "Super"), ("meta", "Meta"), ("altgr", "ISO_Level3_Shift"))
             for side in (stem, stem+"_L", stem+"_R")}
STEP_FIELDS = {"do", "view_id", "events", "intent", "expect", "expect_document_write", "resend_reason", "gesture_id", "gesture_observation", "hold_timeout_ms"}
PRE = {"phase": "PRE_INPUT", "input_dispatched": False, "replay_safe": False}


def save_chord(chords):
    return len(chords) == 1 and chords[0].lower() in ("ctrl+s", "control+s")


def prior_write(s, box, document_request, drag_key, epoch, args):
    previous = s.recent_document_drag(box)
    if not previous or previous["epoch"] != epoch or not (document_request or (drag_key and drag_key == previous["key"])):
        return None
    return s.observation(box, args, {"status": "DOCUMENT_ACTION_ALREADY_SENT", "performed": False,
        "action_receipt": dict(PRE), "document_effect": s.document_receipt(previous),
        "next": "Inspect the existing document receipt and application before requesting more input."})


def prior_key_save(s, box, chords, args):
    if save_chord(chords):
        return prior_write(s, box, True, None, s.control_epoch(box), args)


def watch_write(s, box, epoch, key, target):
    def valid():
        state = s.read_control(box)
        return state.get("mode") == "agent" and state.get("epoch", 0) == epoch
    return {"key": key, "target": target, "epoch": epoch, "step": box.step["id"], "at": time.monotonic(),
            "observation": document_effect.Observation(getattr(box, "documents", None), valid)}


@contextmanager
def dispatch_key_save(s, box, chords):
    record = None
    if box.gui and getattr(box, "documents", None) and save_chord(chords):
        record = watch_write(s, box, s.control_epoch(box), ("key", "ctrl+s"), None)
        record["observation"].before_release()
        box.document_drag = record
    try:
        yield record
    except Exception:
        if record:
            record["observation"].close(uncertain=True)
        raise
    else:
        if record:
            record["observation"].poll()
            record["observation"].await_late()


def bind_view(s, box, view, epoch, hand):
    if (not view or s.snapshot_expired(view["time"], time.monotonic()) or
            box.geometry() != (view["source_width"], view["source_height"]) or getattr(box, "observed_epoch", None) != epoch):
        raise s.ToolError("STALE_VIEW", "A gesture needs a fresh picture from this period of control.")
    current = box.capture()
    context = view.get("window_context", ())
    if not context or current.info.get("window_context") != context:
        raise s.ToolError("STALE_VIEW", "The visible application windows changed since the supplied picture.")
    visible = [w for w in context if isinstance(w, tuple) and len(w) == 9 and w[8] == 2]
    owner = hand.owner[0]
    focused = view.get("focused_window")
    if view.get("gesture_owner") != (epoch, *hand.owner) or not visible or (focused and (focused[0] != epoch or focused[1][0] != owner)):
        raise s.ToolError("STALE_VIEW", "The current keyboard focus must belong to the foreground application shown.")
    r = view["region"]
    client = next((w for w in visible if w[0] == owner), None)
    if not client:
        raise s.ToolError("STALE_VIEW", "The focused client was absent from this picture.")
    x, y, w, h = client[4:8]
    if max(x,r["x"]) >= min(x+w,r["x"]+r["width"]) or max(y,r["y"]) >= min(y+h,r["y"]+r["height"]):
        raise s.ToolError("STALE_VIEW", "The supplied picture does not show the focused client.")
    return current


def map_moves(s, box, plan, options):
    """Use the same observed image transform and aim contract as a public pointer tool."""
    args = {k: options[k] for k in ("view_id", "_vision", "intent", "expect") if k in options}
    origins = {}
    previous = getattr(box, "pending_gesture_targets", None)
    try:
        box.pending_gesture_targets = []
        for i, e in enumerate(plan):
            if e["op"] == "move":
                source = dict(args, x=e["x"], y=e["y"])
                native = s.point(box, source)
                origins[i] = (source, native)
                e["x"], e["y"] = native
    finally:
        box.pending_gesture_targets = previous
    return origins


def operations(plan, *, previous_keys=(), previous_buttons=None, previous_position=None):
    """Map physical boundaries to ordinary GUI operations, retaining releases for cleanup."""
    position = previous_position
    down = dict(previous_buttons or {})
    keys = list(previous_keys)
    result = []
    drags = []
    for i, e in enumerate(plan):
        op = e["op"]
        action = typed = None
        if op == "move":
            position = (e["x"], e["y"])
            action = "drag" if down else "hover"
        elif op == "wheel":
            action = "scroll"
        elif op == "button_down":
            down[e["button"]] = position
            action = "right_click" if e["button"] == "right" else "click"
        elif op == "button_up":
            origin = down.pop(e["button"])
            drags.append((origin, position, e["button"], i))
            if origin != position:
                action = "drag"
            elif previous_buttons and e["button"] in previous_buttons:
                action = "right_click" if e["button"] == "right" else "click"
        elif op == "key_down":
            key = e["key"]
            if key not in MODIFIERS:
                action = "key"
                typed = "+".join([MODIFIERS[k] for k in keys if k in MODIFIERS] + [key])
            keys.append(key)
            if key in MODIFIERS:
                action, typed = held_chords(keys) or (None, None)
        elif op == "key_up":
            keys.remove(e["key"])
            if e["key"] in MODIFIERS:
                action, typed = held_chords(keys) or (None, None)
        result.append((action, position, typed or ""))
    return result, drags


def held_chords(keys):
    """A modifier pressed or let go while other keys are held changes what they are: a held "a" whose Ctrl is let go is "a" (it
    repeats as such). The event that changes them is judged as those keys now (Codex round 38: ctrl+a, judged a shortcut, became
    typing when Ctrl went up and the key repeated)."""
    mods = [MODIFIERS[k] for k in keys if k in MODIFIERS]
    held = [k for k in keys if k not in MODIFIERS]
    return ("key", " ".join("+".join(mods + [k]) for k in held)) if held else None


def target_risk(s, box, operation, refresh=False):
    action, xy, typed = operation
    if action is None:
        return None
    if action == "key":
        part = s.focused_part(box, refresh=refresh)
    else:
        lookup = not refresh or action in ("hover", "scroll") or s.read_parts(box, "aim")
        part = s.part_at(box, *xy) if lookup else None
    target = s.describe(part) or {}
    level, _ = s.cu_step.risk(action, target.get("name", ""), target.get("role", ""), s.window_context(box, target), typed)
    bounds = tuple(part["box"]) if part and part.get("box") else None
    return action, target, typed, level, s.target_identity(part), bounds


def same_target(previous, current, xy):
    if previous[:1] != current[:1] or previous[3] != current[3]:
        return False
    old, new = previous[4], current[4]
    if old == new and previous[5] == current[5]:
        return True
    if (not old or not new or previous[3] != "low" or not xy or not old[0] or not old[1]
            or old[:3] != new[:3] or old[4:] != new[4:] or not previous[5] or not current[5]):
        return False
    for x, y, w, h in (previous[5], current[5]):
        if not (x <= xy[0] < x+w and y <= xy[1] < y+h):
            return False
    numeric = r"\d+(?:[.,]\d+)?"
    return bool(re.search(numeric, old[3] or "") and
                re.sub(numeric, "#", old[3] or "") == re.sub(numeric, "#", new[3] or ""))


def pictured_point_unchanged(s, box, view, xy):
    prior = s.view_picture(view)
    if prior is None:
        return False
    current = box.capture()
    if (current.size != (view["source_width"], view["source_height"])
            or current.info.get("window_context") != view.get("window_context")):
        return False
    r = view["region"]
    x, y = xy[0] - r["x"], xy[1] - r["y"]
    if not (0 <= x < prior.width and 0 <= y < prior.height):
        return False
    left, top, right, bottom = max(0,x-12), max(0,y-12), min(prior.width,x+13), min(prior.height,y+13)
    rect = r["x"]+left, r["y"]+top, r["x"]+right, r["y"]+bottom
    return prior.crop((left,top,right,bottom)).tobytes() == current.crop(rect).tobytes()


def run(s, box, step, args):
    """Return the regular tool content with a gesture_receipt and the actual postcondition."""
    import gesture_sequence
    if set(step) - STEP_FIELDS or type(step.get("expect_document_write", False)) is not bool:
        raise s.ToolError("INVALID_ARGUMENT", f"a gesture takes {', '.join(sorted(STEP_FIELDS - {'do'}))} (expect_document_write is true or false); nothing was sent")
    if not isinstance(step.get("view_id"), str):
        step = {k: v for k, v in step.items() if k != "view_id"}       # as for a click: the picture it was last given
        if not s.assume_view(box, step):
            raise s.ToolError("INVALID_ARGUMENT", "the numbers of a gesture are pixels of a picture: look (sandbox_screenshot), and name that picture with view_id; nothing was sent")
        step.pop("_view_assumed")
    if not box.gui:
        raise s.ToolError("INVALID_ARGUMENT", "A gesture requires a private GUI sandbox.")
    s.require_app(box)
    epoch = s.epoch_of(s.require_agent(box))
    options = {**args, **step}
    view = getattr(box, "views", {}).get(step["view_id"])
    import held_sequence
    plan, remote, suspend, cancel = held_sequence.unpack(s, box, step, epoch)
    if cancel:
        return held_sequence.cancel(s, box, remote, options)
    hand = remote or gesture_sequence.CompositePointer(box.display)
    pause_succeeded = False
    if remote:
        remote.lease.attestation = None
        remote.lease.observation = None
    reserved = None
    active = None
    active_index = None
    record = None
    candidate = None
    started = False
    own = None
    try:
        with hand.locked():
            hand.initialize()
        before = bind_view(s, box, view, epoch, hand)
        origins = map_moves(s, box, plan, options)
        with hand.locked():
            hand.prepare(plan)
        ops, drags = operations(plan, previous_keys=remote.keys, previous_buttons=remote.buttons, previous_position=remote.position) if remote else operations(plan)
        s.read_parts(box, "aim")
        planned = [target_risk(s, box, op) for op in ops]
        serious = [i for i, item in enumerate(planned) if item and item[3] != "low"]
        if serious and any(e["op"] not in ("key_up", "button_up") for e in plan[serious[0]+1:]):
            raise s.ToolError("INVALID_ARGUMENT", "An action requiring confirmation must be last, followed only by releases.")
        if suspend and serious:
            raise s.ToolError("INVALID_ARGUMENT", "Complete an action requiring confirmation and its releases in one segment.")
        if len(serious) > 1:
            raise s.ToolError("INVALID_ARGUMENT", "Separate actions requiring confirmation so each can be checked.")
        explicit = step.get("expect_document_write", False)
        saves = [i for i, (act, _, chord) in enumerate(ops) if act == "key" and save_chord([chord])]
        if (suspend and saves) or len(saves) > 1 or (saves and any(e["op"] not in ("button_up", "key_up") for e in plan[saves[0]+1:])):
            raise s.ToolError("INVALID_ARGUMENT", "A document save must be the final input before releasing held keys or buttons.")
        key = target = None
        if len(drags) == 1:
            a, b, button, _ = drags[0]
            windows = tuple(s.motion.top_window(view["window_context"], *p) for p in (a,b))
            key = (a, b, str(gesture_sequence.BUTTONS[button]), windows)
            target = [*a, *b]
        existing = prior_write(s, box, explicit or bool(saves), key, epoch, options)
        if existing is not None:
            return existing
        if serious:
            i = serious[0]
            action, detail, typed = planned[i][:3]
            s.guard_step(box, action, detail, typed, options)
            reserved, box.cu_step = box.cu_step, None
        def authorize():
            s.pointer_authority(box, epoch, hand)
        def validate(event, i):
            nonlocal active, active_index, reserved, record
            authorize()
            current = target_risk(s, box, ops[i], refresh=True)
            if current and not same_target(planned[i], current, ops[i][1]):
                raise pointer_gesture.Changed("The target or required permission changed during this gesture.")
            if event["op"] == "button_down" and not (current and current[4] and current[4][0] and current[4][1]):
                if not pictured_point_unchanged(s, box, view, ops[i][1]):
                    raise pointer_gesture.Changed("Pixels at the intended press changed since the supplied observation.")
            if current and not (serious and i > serious[0]):
                if current[3] != "low":
                    active, reserved = reserved, None
                else:
                    s.guard_step(box, current[0], current[1], current[2], options)
                    active, box.cu_step = box.cu_step, None
                active_index = i
            if candidate and i == boundary:
                popup, down = s.pointer_surface(box, str(gesture_sequence.BUTTONS[drags[0][2]]))
                if popup is not None and popup != opener and down:
                    record = candidate
            if record and i == boundary:
                record["observation"].before_release()
                box.document_drag = record
        def completed(event, i):
            nonlocal active
            if active and active["risk"] == "low":
                _, journal = s.task_of()
                if journal:
                    journal.end(active["id"], "yes", "unknown")
                active = None
        authorize()
        with hand.locked():
            hand.check()
        # A confirmation may have outlived the original view. No physical input has been sent.
        if reserved and reserved.get("elicited"):
            before = bind_view(s, box, view, epoch, hand)
            for source, native in origins.values():
                if tuple(map(int, s.view_point(box, source, source["x"], source["y"]))) != native:
                    raise s.ToolError("STALE_VIEW", "The observed location changed during confirmation.")
        trace = s.begin_step(box, "sandbox_act", options, target=target, before=before)
        started = True
        own, box.cu_step = box.cu_step, None        # the gesture's own row, beside those of the controls it passes
        if reserved:
            trace["guarded"].append(reserved["id"])
        if remote and suspend:
            trace["held_menu_open"] = True  # A picture obtained while input is held does not clear a prior save receipt.
        s.note_activity(box, "组合手势", trace["id"])
        boundary = saves[0] if saves else (drags[0][3] if len(drags) == 1 else next((i for i,p in enumerate(ops) if p[0] in ("key","click","drag","right_click")), None))
        if explicit and boundary is None:
            raise s.ToolError("INVALID_ARGUMENT", "A document write observation needs a key or button action.")
        docs = getattr(box, "documents", None)
        if explicit or (saves and docs):
            record = watch_write(s, box, epoch, key or (("key", "ctrl+s") if saves else ("gesture", "document")), target)
        elif docs and len(drags) == 1 and drags[0][0] != drags[0][1]:
            opener = s.pointer_surface(box, str(gesture_sequence.BUTTONS[drags[0][2]]))[0]
            candidate = watch_write(s, box, epoch, key, target)
        early = None
        try:
            hand.execute(plan, authorize, validate, completed)
        except pointer_gesture.Elsewhere as why:
            # What was pressed did what it does (a dialog came up), and only its end was still to come: that is done, not cut off. A drop is more than an end.
            left = range(hand.receipt["events_completed"], len(plan))
            if any(plan[i]["op"] not in ("wait", "key_up", "button_up") or i in [d[3] for d in drags if d[0] != d[1]] for i in left):
                raise
            early = f"what this pressed was let go before the time you gave: {why}" if hand.cut_short([plan[i] for i in left]) else None
        finally:
            if not remote:
                hand.cleanup()
        will_hold = remote and suspend and bool(remote.keys or remote.buttons)
        if remote and not will_hold:
            remote.ask("end")
        if record:
            record["observation"].poll()
            record["observation"].await_late()
        receipt = dict(hand.receipt, replay_safe=False)
        note = {"action_receipt": receipt, "gesture_receipt": dict(receipt, goal_state_verified=False), **({"let_go_early": early} if early else {})}
        if record:
            note["document_effect"] = s.document_receipt(record)
        if will_hold:
            content = remote.hold_picture(s, box, options, note)
        else:
            content = s.observation(box, options, note)
        content = s.finish_step(box, content)
        if active:
            box.cu_step = active
            s.end_guarded(box, content)
            active = None
        if own:
            box.cu_step, own = own, None
            s.end_guarded(box, content)
        if will_hold:
            s.CALL.gesture_attestation = remote.lease.attestation
            pause_succeeded = True
        return content
    except Exception as exc:
        err = exc if isinstance(exc, s.ToolError) else s.ToolError("INVALID_ARGUMENT" if isinstance(exc, ValueError) else "GESTURE_INTERRUPTED", str(exc))
        err.receipt = {**hand.receipt, **(getattr(err, "receipt", None) or {}), "replay_safe": False}
        if record:
            record["observation"].close(uncertain=True)
            if getattr(box, "document_drag", None) is record:
                err.receipt["document_effect"] = s.document_receipt(record)
        if active:
            box.cu_step = active
            if hand.receipt["events_completed"] <= active_index and err.receipt["input_dispatched"] is True:
                uncertain = s.ToolError(err.code, err.message)
                uncertain.receipt = {**err.receipt, "input_dispatched": "UNKNOWN"}
                s.end_guarded(box, error=uncertain)
            else:
                s.end_guarded(box, error=err)
        if reserved:
            refused = s.ToolError("NOT_SENT", "The reserved action was never reached.")
            refused.receipt = dict(PRE)
            box.cu_step = reserved
            s.end_guarded(box, error=refused)
        if started and getattr(box, "step", None):
            s.finish_step(box, error=err)
        if own or getattr(box, "cu_step", None):    # the latter: refused while its begin was still reading
            box.cu_step = own or box.cu_step
            s.end_guarded(box, error=err)
        if err is exc:
            raise
        raise err from exc
    finally:
        if candidate and candidate is not record:
            candidate["observation"].close()
        if remote:
            if not pause_succeeded and remote.lease.final is None:
                remote.lease.close("segment_ended")
        else:
            hand.display.close()
