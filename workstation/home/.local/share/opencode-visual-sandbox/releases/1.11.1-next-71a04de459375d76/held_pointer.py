"""One private-display button press surviving a bounded pause between public tool calls."""
import base64
import io
import json
import os
from pathlib import Path
import queue
import secrets
import select
import signal
import subprocess
import sys
import threading
import time

if __name__ == '__main__':
    # Python's isolated mode deliberately excludes the current directory.
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import cu_step
import pointer_gesture
import press_popup
from Xlib import X
from Xlib.ext import xinput, xtest


def packet(state, **fields):
    return dict(state=state, **fields)


class Lease:
    """The worker's pipe is private to this server. EOF releases even if the server dies."""
    def __init__(self, box, owner, epoch, view, point, lifetime, window, *, mode="pointer"):
        self.owner, self.epoch, self.view, self.point = owner, epoch, view, point
        self.mode = mode
        self.sequence_ownership = {}
        self.token = 'hold_' + secrets.token_hex(16)
        self.observation = None
        self.final = None
        self.inbox = queue.Queue()
        self.acknowledged = False
        if mode == "sequence":
            from gesture_sequence import CompositePointer
            self.witness = CompositePointer(box.display)
        else:
            self.witness = pointer_gesture.PrivatePointer(box.display, 1)
        try:
            self.witness.initialize()
            self.worker = subprocess.Popen([sys.executable, '-I', '-B', __file__], stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        except Exception:
            self.witness.display.close()
            raise
        threading.Thread(target=self.read, daemon=True, name='held-pointer-receipts').start()
        try:
            self.send(dict(display=box.display, root=box.root, owner=owner, sandbox=box.id, epoch=epoch,
                           point=point, lifetime=lifetime, window=window, reference=self.token[-12:], mode=mode))
        except (OSError, ValueError):
            self.worker.stdin.close()  # the worker exits on EOF, even when startup failed

    def read(self):
        try:
            for line in self.worker.stdout:
                message = json.loads(line)
                if message.get('state') == 'transition':
                    token = message['kind'], message['code']
                    self.sequence_ownership.setdefault(token, []).append(message['pressed'])
                    continue
                if message.get('state') == 'held' and message.get('input_dispatched') is True:
                    self.acknowledged = True
                if message['state'] == 'ended':
                    self.final = message
                self.inbox.put(message)
        except (OSError, ValueError, KeyError):
            pass
        finally:
            if self.final is None:
                self.final = self.lost_worker()
                self.inbox.put(self.final)
            try:
                self.witness.display.close()
            finally:
                self.worker.stdout.close()
                self.worker.stdin.close()
                self.worker.wait()

    def lost_worker(self):
        # The worker cannot trap SIGKILL. The private parent witnessed every physical transition
        # from before launch. Only the single acknowledged, still-held press can belong to us.
        if getattr(self, 'mode', 'pointer') == 'sequence':
            from held_sequence import lost_sequence
            return lost_sequence(self)
        confirmed = False
        try:
            with self.witness.locked():
                sequence = [kind for button, kind in self.witness.raw.drain() if button == 1]
                if self.acknowledged and sequence == [xinput.RawButtonPress]:
                    self.witness.owned = True
                    confirmed = self.witness.release()
        except Exception:
            pass
        try:
            cu_step.Task(self.owner).checkpoint("held_pointer_ended", reference=self.token[-12:],
                reason="worker_unavailable", release_confirmed=confirmed, effect="UNKNOWN")
        except OSError:
            pass
        return packet('ended', reason='worker_unavailable', release_confirmed=confirmed,
                      effect='UNKNOWN', input_dispatched=True if self.acknowledged else 'UNKNOWN')

    def send(self, command):
        self.worker.stdin.write(json.dumps(command).encode() + b'\n')

    def request(self, command=None, timeout=3):
        if self.final is not None:
            return self.final
        if command is not None:
            try:
                self.send(command)
            except (OSError, ValueError):
                pass
        try:
            return self.inbox.get(timeout=timeout)
        except queue.Empty:
            # Closing the private pipe revokes the hold. A lost answer is never replayed.
            self.worker.stdin.close()
            return packet('ending', reason='reply_timeout', release_confirmed=False, effect='UNKNOWN')

    def close(self, reason='sandbox_closed'):
        if self.final is None:
            self.request({'phase': 'cancel', 'reason': reason})


class Held:
    def __init__(self, config):
        self.config = config
        self.hand = pointer_gesture.PrivatePointer(config['display'], 1)
        self.opener = tuple(config['point'])
        self.deadline = time.monotonic() + config['lifetime'] / 1000
        self.watcher = None
        self.frame = None
        self.confirmed = False
        self.selection_started = False

    def authorized(self):
        if time.monotonic() >= self.deadline:
            raise pointer_gesture.Changed('timeout')
        try:
            with (Path(self.config['root']) / 'control.json').open() as stream:
                state = json.load(stream)
        except (OSError, ValueError):
            raise pointer_gesture.Changed('control_unavailable')
        if state.get('mode') != 'agent' or state.get('epoch', 0) != self.config['epoch']:
            raise pointer_gesture.Changed('control_changed')
        if cu_step.current_state(self.config['owner']) not in ('running', 'recovering', 'waiting_user'):
            raise pointer_gesture.Changed('task_closed')

    def start(self):
        self.hand.initialize()
        if self.hand.owner != tuple(self.config['window']):
            raise pointer_gesture.Changed('opener_focus_changed')
        with self.hand.locked():
            self.authorized()
            self.hand.move(self.opener)
        # This observer registers for native popup maps before the single physical down.
        self.watcher = press_popup.Watcher(self.config['display'], self.opener)
        if not self.watcher.start() or self.watcher.owner != self.hand.owner:
            raise pointer_gesture.Changed('opener_not_owned')
        with self.hand.locked():
            self.authorized()
            self.hand.press()

    def check(self):
        self.authorized()
        self.hand.check()

    def observe(self):
        self.check()
        frame = self.watcher.find(.045)
        self.check()
        if not frame:
            self.frame = None
            return packet('held', observed=False)
        self.frame = frame
        self.frame['observation'] = secrets.token_hex(12)
        buf = io.BytesIO()
        frame['image'].save(buf, format='PNG')
        return packet('held', observed=True, observation=frame['observation'], rect=frame['rect'],
                      rows=frame['rows'], png=base64.b64encode(buf.getvalue()).decode())

    def current_popup(self):
        """Use the ownership connection for a single atomic snapshot while its X server grab is active."""
        if self.watcher.mapped is None or not self.frame:
            raise pointer_gesture.Changed('popup_changed')
        live = press_popup.Watcher(self.config['display'], self.opener, connection=self.hand.display)
        live.owner = self.hand.owner
        live.mapped = self.hand.display.create_resource_object('window', self.watcher.mapped.id)
        clients = self.hand.display.res_query_clients().clients
        if not any((live.owner[0] & ~c.resource_mask) == c.resource_base
                   and (live.mapped.id & ~c.resource_mask) == c.resource_base for c in clients):
            raise pointer_gesture.Changed('popup_owner_changed')
        fresh = live.snapshot(live.mapped)
        if not fresh or fresh[0] != self.frame['rect'] or fresh[1].tobytes() != self.frame['image'].tobytes():
            raise pointer_gesture.Changed('popup_changed')
        return live

    def select(self, message):
        frame, row = self.frame, message.get('row')
        if (not frame or message.get('observation') != frame['observation'] or type(row) is not int
                or not 1 <= row <= len(frame['rows'])):
            return packet('held', error='UNKNOWN_HELD_ROW')
        with self.hand.locked():
            self.check()
            live = self.current_popup()
            x, y, _, _ = frame['rect']
            left, top, right, bottom = frame['rows'][row-1]
            point = (x + (left + right)//2, y + (top + bottom)//2)
            self.selection_started = True
            xtest.fake_input(self.hand.display, X.MotionNotify, root=self.hand.root, x=point[0], y=point[1])
            self.hand.position = point
        # The application may update the row's highlight after processing the motion.
        time.sleep(.03)
        with self.hand.locked():
            self.check()
            if not live.release_matches(frame, row):
                # Back out only when the original, now unobstructed client still owns the opener.
                # Any focus, button, or occlusion change forbids this motion. Cleanup then reports UNKNOWN.
                self.hand.move(self.opener)
                raise pointer_gesture.Changed('row_changed')
            self.release()
            if not self.confirmed:
                raise pointer_gesture.Changed('release_unconfirmed')
        return packet('ended', reason='released', release_confirmed=self.confirmed, effect='UNKNOWN', selection_dispatched=True, selected_row=row)

    def release(self):
        # Caller holds the *same* short X server grab as the last ownership check.
        if self.hand.owned:
            self.confirmed = self.hand.release()


    def finish(self, reason):
        try:
            with self.hand.locked():
                # release() verifies fresh raw button transitions even after focus, control or location changes.
                self.release()
        except Exception:
            self.confirmed = False
        for connection in (self.watcher, self.hand.display):
            if connection is not None:
                try:
                    connection.close()
                except Exception:
                    pass  # a private display destroyed with its parent cannot confirm an up
        return packet('ended', reason=reason, release_confirmed=self.confirmed, effect='UNKNOWN',
                      input_dispatched=self.hand.receipt['input_dispatched'],
                      selection_dispatched='UNKNOWN' if self.selection_started else False)


def main():
    config = json.loads(sys.stdin.buffer.readline(4096))
    output = queue.Queue()
    if config.get("mode") == "sequence":
        from held_sequence import SequenceWorker
        active = SequenceWorker(config, output.put_nowait)
    else:
        active = Held(config)
    stop = threading.Event()
    if config.get("mode") == "sequence":
        active.stopping = stop.is_set

    def writer():
        try:
            while True:
                reply = output.get()
                if reply is None:
                    return
                sys.stdout.buffer.write(json.dumps(reply).encode() + b'\n')
                sys.stdout.buffer.flush()
        except (OSError, ValueError):
            stop.set()
    sender = threading.Thread(target=writer, daemon=True)
    sender.start()
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    reason = 'channel_closed'
    completed = None
    pending = b''
    try:
        ready = active.start()
        output.put_nowait(ready or packet('held', input_dispatched=True))
        while not stop.is_set():
            active.check()
            if not select.select([sys.stdin.fileno()], [], [], .035)[0]:
                continue
            new = os.read(sys.stdin.fileno(), 4096)
            if not new:
                break
            pending += new
            if len(pending) > (16384 if config.get('mode') == 'sequence' else 4096):
                raise ValueError('bad_message')
            if b'\n' not in pending:
                continue
            line,pending = pending.split(b'\n',1)
            msg = json.loads(line)
            if msg['phase'] == 'cancel':
                reason = msg.get('reason', 'cancelled')
                break
            if config.get('mode') == 'sequence':
                response = active.command(msg)
                if response['state'] == 'ended':
                    completed = response
                    reason = response.get('reason', 'released')
                    break
                output.put_nowait(response)
            elif msg['phase'] == 'observe':
                output.put_nowait(active.observe())
            elif msg['phase'] == 'verify':
                with active.hand.locked():
                    active.check()
                    active.current_popup()
                    output.put_nowait(packet('held', current=True))
            elif msg['phase'] == 'release':
                response = active.select(msg)
                if response['state'] == 'ended':
                    reason = 'released'
                    completed = response
                    break
                output.put_nowait(response)
            else:
                raise ValueError('bad_phase')
    except (pointer_gesture.Changed, ValueError) as exc:         # (the latter: what was asked for cannot be done as it is written)
        reason = str(exc)
    except Exception:
        reason = 'uncertain_input_or_display'
    finally:
        answer = active.finish(reason)
        if completed:
            answer.update(completed)
        try:
            cu_step.Task(config['owner']).checkpoint('held_pointer_ended', sandbox=config['sandbox'],
                reference=config['reference'], reason=reason, release_confirmed=answer['release_confirmed'], effect='UNKNOWN')
        except Exception:
            pass
        try:
            output.put_nowait(answer);output.put_nowait(None)
        except queue.Full:
            pass
        sender.join(.25)


def dispatch(api, box, args, state):
    """The public sandbox_drag phases. Other tool calls never become physical input while this hold is live."""
    from PIL import Image
    phase, who = args["hold_phase"], api.caller()

    def reject(code, words):
        err = api.ToolError(code, words)
        err.receipt = {"phase": "PRE_INPUT", "input_dispatched": False, "replay_safe": False}
        raise err

    def body(data, performed=False, dispatched=False, picture=None):
        receipt_phase = {True: "POST_INPUT", False: "PRE_INPUT", "POINTER_ONLY": "POINTER_MOVED"}.get(dispatched, "UNKNOWN")
        note = {"sandbox_id": box.id, "held_pointer": data, "performed": performed,
                "dragged": {"phase": phase, "sent": dispatched},
                "action_receipt": {"phase": receipt_phase,
                                   "input_dispatched": dispatched, "replay_safe": False}}
        content = [{"type":"text","text":json.dumps(note)}]
        if picture:
            content.append(picture)
        return content

    if not who or who != getattr(box, "owner", None) or not api.PRIVATE_ONLY or not box.gui:
        reject("HOLD_NOT_AUTHORIZED", "A held pointer needs its owning session and a private GUI.")
    if phase not in ("press","observe","release","cancel") or args.get("button","left") != "left":
        reject("INVALID_ARGUMENT", "Choose the press, observe, release or cancel phase for a left button.")
    mix = ("duration_ms","hold_ms","waypoints","modifiers","press_menu","inspect_press","to_x","to_y","to_cell")
    if any(k in args for k in mix):
        reject("INVALID_ARGUMENT", "Use a separate bounded gesture for paths, timing or modified input.")
    if phase != "press" and any(k in args for k in ("x","y","cell","hold_timeout_ms")):
        reject("INVALID_ARGUMENT", "The hold already has an observed opener.")
    if phase != "release" and any(k in args for k in ("menu_row","expect_document_write","hold_observation")):
        reject("INVALID_ARGUMENT", "Choose an observed row only at release.")
    if type(args.get("expect_document_write", False)) is not bool:
        reject("INVALID_ARGUMENT", "expect_document_write must be a boolean.")
    view = args.get("view_id")
    if not isinstance(view, str) or not view:
        reject("INVALID_ARGUMENT", "A held pointer needs the originating view_id.")
    hold = getattr(box, "held_pointer", None)
    if phase == "press":
        if "hold_id" in args or not view:
            reject("INVALID_ARGUMENT", "Begin a new press with its observed image and point.")
        if hold and hold.final is None:
            reject("HOLD_ACTIVE", "This sandbox already has a held button; no new input was sent.")
        starts = {v for v in getattr(box, "held_start_views", ()) if v in getattr(box, "views", {})}
        if view in starts:
            reject("HOLD_ALREADY_SENT", "The press for that observation already ran; it was not repeated.")
        ttl = args.get("hold_timeout_ms", 15000)
        if type(ttl) is not int or not 500 <= ttl <= 30000:
            reject("INVALID_ARGUMENT", "hold_timeout_ms must be 500 to 30000.")
        point = api.point(box, args)
        window = api.drag_pointer(box)["window"]
        context = box.views[view].get("window_context")
        surface = api.motion.top_window(context, *point)
        if not surface or len(surface) != 9 or surface[0] != window[0]:
            reject("HOLD_NOT_AUTHORIZED", "The observed point must belong to the focused private client.")
        api.require_agent(box)
        step = api.begin_step(box, "sandbox_drag", args, list(point))
        step["held_menu_open"] = True
        box.held_start_views = starts | {view}
        try:
            hold = box.held_pointer = Lease(box, who, api.epoch_of(state), view, point, ttl, window)
        except (OSError, pointer_gesture.Changed) as exc:
            reject("HOLD_UNAVAILABLE", str(exc))
        out = hold.request()
        if out["state"] != "held":
            return body(out, dispatched=out.get("input_dispatched", "UNKNOWN"))
        return body({"state":"held","hold_id":hold.token,"view_id":view,"timeout_ms":ttl,
                     "next":"Use sandbox_drag hold_phase observe with this hold_id and view_id. The button is still down."},
                    performed=True, dispatched=True)
    if not hold or getattr(hold, 'mode', 'pointer') != 'pointer' or args.get("hold_id") != hold.token or who != hold.owner or view != hold.view:
        reject("UNKNOWN_HOLD", "No matching pointer hold for this session and observation.")
    if hold.final is not None:
        return body(hold.final)
    if hold.epoch != api.epoch_of(state):
        hold.close("control_changed")
        return body(hold.final or {"state":"ended","reason":"control_changed","effect":"UNKNOWN"})
    if phase == "cancel":
        result = hold.request({"phase": "cancel"})
        return body(result, dispatched=result.get("release_confirmed", False))
    if phase == "observe":
        out = hold.request({"phase":"observe"})
        if not out.get("observed"):
            return body(out)
        img = Image.open(io.BytesIO(base64.b64decode(out["png"]))).convert("RGB")
        rows = out["rows"]
        words = api.press_popup.words(img, rows)
        if hold.final is not None or api.read_control(box).get("mode") != "agent" or api.control_epoch(box) != hold.epoch:
            return body(hold.final or {"state":"ended","effect":"UNKNOWN"})
        confirmation = hold.request({"phase": "verify"})
        if not confirmation.get("current"):
            return body(confirmation)
        hold.observation = (out["observation"], words, out["rect"], rows)
        choices = [{"row":i,"visible_text":word,"sandbox_drag":{"sandbox_id":box.id,"hold_phase":"release",
                    "view_id":view,"hold_id":hold.token,"hold_observation":out["observation"],"menu_row":i}}
                   for i,word in words.items()]
        pic,_ = api.png(api.press_popup.labelled(img, rows, api.press_popup.stamp_of(
            out["rect"], ((getattr(box, "views", None) or {}).get(view) or {}).get("geometry"))))
        api.cu_step.Task(who).checkpoint("held_pointer_observed",sandbox=box.id,reference=hold.token[-12:])
        return body({"state":"held","hold_id":hold.token,"view_id":view,"observed":True,"rows":choices,
                     "next":"Select a pictured row with its supplied arguments, or cancel. No new press is needed."},
                    picture=pic)
    row = args.get("menu_row")
    if (not hold.observation or args.get("hold_observation") != hold.observation[0]
            or type(row) is not int or row not in hold.observation[1]):
        reject("UNKNOWN_HELD_ROW", "Observe this hold, then select one of its transcribed rows.")
    token,words,rect,rows = hold.observation
    left, top, right, bottom = rows[row-1]
    end = (rect[0] + (left+right)//2, rect[1] + (top+bottom)//2)
    view_data = getattr(box, "views", {}).get(view, {})
    windows = tuple(api.motion.top_window(view_data.get("window_context"), *p) for p in (hold.point, end))
    key = (hold.point, end, "1", windows)
    previous = api.recent_document_drag(box)
    if previous and key == previous["key"] and previous["epoch"] == hold.epoch:
        out = hold.request({"phase": "cancel", "reason": "duplicate_selection"})
        result = body(out, dispatched=out.get("release_confirmed", False))
        note = json.loads(result[0]["text"])
        note.update(status="DOCUMENT_ACTION_ALREADY_SENT", selection_dispatched=False)
        result[0]["text"] = json.dumps(note)
        return api.attach_document_receipt(result, previous)
    api.guard_step(box, "select", {"name": words[row], "role": "menu item"}, args=args)
    api.require_agent(box)
    if hold.final or hold.epoch != api.control_epoch(box):
        return body(hold.final or {"state": "ended", "effect": "UNKNOWN"})
    step = api.begin_step(box, "sandbox_drag", args, [*hold.point,*end])
    probe = None
    documents = getattr(box, "documents", None)
    if args.get("expect_document_write") is True or documents:
        # A verified transient popup uses the existing leased-document release observer.
        probe = api.document_effect.Observation(documents,
                    control_valid=lambda: api.read_control(box).get("mode") == "agent" and api.control_epoch(box) == hold.epoch)
        probe.before_release()
    try:
        out = hold.request({"phase":"release","row":row,"observation":token})
        selected = out.get("selection_dispatched", "UNKNOWN")
        result = body(out, performed=selected is True, dispatched=selected)
        if probe and selected is False:
            probe.close(uncertain=True)
            return result
        if probe:
            known = out.get("reason")=="released" and out.get("release_confirmed") is True
            if known:
                probe.poll();probe.await_late()
            else:
                probe.close(uncertain=True)
            previous = getattr(box,"document_drag",None)
            if previous:
                previous["observation"].close()
            box.document_drag = {"key":key,"target":[*hold.point,*end],
                                 "step":step["id"],"epoch":hold.epoch,"at":time.monotonic(),"observation":probe}
            api.attach_document_receipt(result,box.document_drag)
        return result
    except Exception:
        if probe:
            probe.close(uncertain=True)
        raise


if __name__ == '__main__':
    main()
