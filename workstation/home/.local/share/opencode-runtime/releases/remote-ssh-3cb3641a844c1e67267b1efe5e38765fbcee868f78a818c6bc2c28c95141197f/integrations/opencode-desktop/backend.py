"""Direct, snapshot-scoped AT-SPI access. No shell, input synthesis, or planner.

GI is loaded lazily so contracts can be tested with an injected provider.  The
provider supplies desktop(), identity(node), states(node), and bounds(node).
Public methods return JSON-safe evidence; BackendError carries an error code.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable


class BackendError(RuntimeError):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code, self.message, self.details = code, message, details or {}

    def as_dict(self):
        return {"code": self.code, "message": self.message, "details": self.details}


class GIProvider:
    def __init__(self):
        self.atspi = None
        self.address = None
        self.native_init_failed = False

    def _ready(self):
        if self.native_init_failed:
            raise BackendError('unavailable','AT-SPI native initialization previously failed; reconnect the desktop MCP before semantic use.')
        # libatspi uses a fatal native log when its advertised bus socket is
        # missing. Probe a real authenticated connection before entering it;
        # readiness failure must leave doctor/window-pixel routing usable.
        try:
            import gi
            from gi.repository import Gio, GLib
        except (ImportError, ValueError) as exc:
            raise BackendError('unavailable', 'GI accessibility dependencies are unavailable; semantic actions are disabled.') from exc
        cancel=Gio.Cancellable();watchdog=threading.Timer(1.5,cancel.cancel);watchdog.daemon=True
        probe=None;watchdog.start()
        try:
            address=os.environ.get('AT_SPI_BUS_ADDRESS')
            if not address:
                bus=Gio.bus_get_sync(Gio.BusType.SESSION,cancel)
                reply=bus.call_sync('org.a11y.Bus','/org/a11y/bus','org.a11y.Bus','GetAddress',
                    None,GLib.VariantType.new('(s)'),Gio.DBusCallFlags.NONE,1000,cancel)
                address=reply.unpack()[0]
            if not address or not address.startswith('unix:') or not Gio.dbus_is_address(address):
                raise ValueError('Local accessibility bus address unavailable')
            probe=Gio.DBusConnection.new_for_address_sync(address,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT|Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,None,cancel)
            if self.address is not None and self.address!=address:
                raise BackendError('unavailable','Accessibility bus identity changed; reconnect the desktop MCP before reusing semantic refs.')
            if self.atspi is None:
                # Bind libatspi to the exact bus just authenticated. A stale
                # X11 AT_SPI_BUS property must not redirect native init to a
                # different address after the successful probe.
                os.environ['AT_SPI_BUS_ADDRESS']=address
                gi.require_version('Atspi','2.0')
                from gi.repository import Atspi
                # libatspi marks itself initialized even when initialization
                # returns failure. A later retry can return "already init"
                # with a null bus; keep this process fail-closed instead.
                self.native_init_failed=True
                if Atspi.init() not in (0,1):
                    raise BackendError('unavailable','AT-SPI initialization failed; reconnect the desktop MCP after the accessibility service recovers.')
                Atspi.set_timeout(800,1500)
                self.atspi=Atspi;self.address=address
                self.native_init_failed=False
        except BackendError:raise
        except Exception as exc:
            raise BackendError('unavailable','AT-SPI bus unavailable or unreachable; no semantic action was sent. Check desktop_doctor after the accessibility service recovers.') from exc
        finally:
            watchdog.cancel()
            if probe is not None:
                try:probe.close_sync(None)
                except Exception:pass

    def desktop(self):
        self._ready()
        return self.atspi.get_desktop(0)

    def identity(self, node):
        pid = int(node.get_process_id())
        # Process start time protects against PID reuse across an app restart.
        try:
            start = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        except (OSError, IndexError):
            start = "unavailable"
        return (pid, start, str(node.path))

    def states(self, node):
        return sorted(s.value_nick.lower().replace("_", "-")
                      for s in node.get_state_set().get_states())

    def read_text(self, node, limit):
        # Accessible.get_text() is a deprecated interface accessor whose Python
        # name shadows Text.get_text(start, end). Use explicit interface dispatch.
        count = self.atspi.Text.get_character_count(node)
        return self.atspi.Text.get_text(node, 0, min(count, limit)), count > limit

    def bounds(self, node):
        iface = node.get_component_iface()
        if iface is None:
            return None
        rect = iface.get_extents(self.atspi.CoordType.SCREEN)
        return {"x": rect.x, "y": rect.y, "width": rect.width, "height": rect.height,
                "coordinate_space": "screen"}


@dataclass
class Window:
    window_id: str
    node: Any
    app: Any
    identity: tuple
    app_name: str


@dataclass
class Snapshot:
    snapshot_id: str
    window: Window
    created: float
    nodes: dict
    truncated: bool
    bounds: dict | None


class DesktopBackend:
    """One instance belongs to one MCP process; refs never survive reconnection."""
    def __init__(self, provider=None, clock: Callable = time.monotonic, ttl: float = 120):
        self.provider = provider or GIProvider()
        self.clock, self.ttl = clock, ttl
        self.instance_id = secrets.token_hex(12)
        self._windows: dict[str, Window] = {}
        self._snapshots: dict[str, Snapshot] = {}
        self._latest: dict[str, str] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _safe(fn, default=None):
        try:
            return fn()
        except Exception:
            return default

    @staticmethod
    def _check_cancel(cancelled):
        if cancelled and cancelled():
            raise BackendError("cancelled", "Action cancelled before its next operation.")

    def _read_guard(self, cancelled=None, deadline=None):
        self._check_cancel(cancelled)
        if deadline is not None and self.clock() >= deadline:
            raise BackendError("read_budget", "Accessibility read deadline reached.")

    @staticmethod
    def _clear(node):
        try:
            node.clear_cache()
        except AttributeError:
            pass  # Test providers may not cache.

    def _identity(self, node):
        try:
            return tuple(self.provider.identity(node))
        except Exception as exc:
            raise BackendError("stale_reference", "Target identity is no longer readable.") from exc

    def _states(self, node):
        try:
            return list(self.provider.states(node))
        except Exception as exc:
            raise BackendError("stale_reference", "Target state is no longer readable.") from exc

    def _bounds(self, node):
        return self._safe(lambda: self.provider.bounds(node))

    def _fingerprint(self, node):
        return (node.get_role_name(), node.get_name(),
                self._safe(node.get_accessible_id, ""))

    def _window_info(self, window, cancelled=None, deadline=None):
        def guard():
            self._check_cancel(cancelled)
            if deadline is not None and self.clock() >= deadline:
                raise BackendError("read_budget", "Window inventory read budget reached.")
        guard()
        self._clear(window.node)
        guard()
        title = window.node.get_name()
        guard()
        role = window.node.get_role_name()
        guard()
        bounds = self._bounds(window.node)
        guard()
        states = self._states(window.node)
        return {"window_id": window.window_id, "pid": window.identity[0],
                "app": window.app_name, "title": title, "role": role,
                "atspi_path": window.identity[-1], "bounds": bounds, "states": states}

    def list_windows(self, cancelled=None):
        with self._lock:
            self._check_cancel(cancelled)
            root = self.provider.desktop()
            if root is None:
                raise BackendError("unavailable", "AT-SPI desktop registry is unavailable.")
            found, errors, truncated = {}, [], False
            start = self.clock()
            root_count = root.get_child_count()
            for i in range(min(root_count, 256)):
                self._check_cancel(cancelled)
                if self.clock() - start > 6:
                    truncated = True
                    break
                try:
                    app = root.get_child_at_index(i)
                    if app is None:
                        continue
                    self._clear(app)
                    name = app.get_name()
                    count = app.get_child_count()
                    truncated |= count > 256
                    for j in range(min(count, 256)):
                        self._check_cancel(cancelled)
                        if self.clock() - start > 6:
                            truncated = True
                            break
                        node = app.get_child_at_index(j)
                        if node is None:
                            continue
                        self._clear(node)
                        if self.clock() - start > 6:
                            truncated = True
                            break
                        role = node.get_role_name().lower()
                        if role not in {"frame", "window", "dialog", "alert", "file chooser"}:
                            continue
                        self._check_cancel(cancelled)
                        if self.clock() - start > 6:
                            truncated = True
                            break
                        if "defunct" in self._states(node):
                            continue
                        if self.clock() - start > 6:
                            truncated = True
                            break
                        identity = self._identity(node)
                        key = "w-" + hashlib.sha256(repr(identity).encode()).hexdigest()[:24]
                        found[key] = Window(key, node, app, identity, name)
                except BackendError as exc:
                    if exc.code == "cancelled":
                        raise
                    errors.append({"app_index": i, "error": exc.code})
                except Exception as exc:
                    errors.append({"app_index": i, "error": type(exc).__name__})
            self._windows = found
            result = []
            for window in found.values():
                self._check_cancel(cancelled)
                if self.clock() - start > 6:
                    truncated = True
                    break
                try:
                    result.append(self._window_info(window, cancelled, start + 6))
                except BackendError as exc:
                    if exc.code == "cancelled":
                        raise
                    if exc.code == "read_budget":
                        truncated = True
                        break
                    errors.append({"window_id": window.window_id, "error": exc.code})
                except Exception:
                    errors.append({"window_id": window.window_id, "error": "unreadable"})
            return {"instance_id": self.instance_id, "windows": result,
                    "truncated": truncated or root_count > 256, "errors": errors,
                    "complete": not (truncated or root_count > 256 or errors),
                    "read_budget_seconds": 6}

    def _window(self, window_id, cancelled=None):
        inventory = self.list_windows(cancelled=cancelled)
        window = self._windows.get(window_id)
        if window is None:
            if not inventory["complete"]:
                raise BackendError("incomplete_observation", "Window inventory is incomplete; absence does not prove the target closed.")
            raise BackendError("window_closed", "Window is not present in the current AT-SPI inventory.",
                               {"window_id": window_id})
        return window

    def get_window(self, window_id, cancelled=None):
        with self._lock:
            return self._window_info(self._window(window_id, cancelled))

    @staticmethod
    def _interfaces(node):
        return {str(x).rsplit(".", 1)[-1] for x in node.get_interfaces()}

    def _text(self, node, limit=16384):
        if hasattr(self.provider, "read_text"):
            return self.provider.read_text(node, limit)
        iface = node.get_text_iface()
        if iface is None:
            return None, False
        count = iface.get_character_count()
        return iface.get_text(0, min(count, limit)), count > limit

    def _action_names(self, node, cancelled=None, deadline=None, require_complete=False):
        """Bound every remote action-name read; incomplete lists cannot dispatch."""
        deadline = self.clock() + 4 if deadline is None else deadline
        self._read_guard(cancelled, deadline)
        iface = node.get_action_iface()
        self._read_guard(cancelled, deadline)
        count = iface.get_n_actions()
        if not isinstance(count, int) or count < 0:
            raise BackendError("incomplete_observation", "Invalid accessibility action count.")
        limit = 64
        names, reason = [], "max_actions" if count > limit else None
        if require_complete and reason:
            raise BackendError("incomplete_observation", "Too many actions to prove a unique action within the read bound.",
                               {"actions_total": count, "action_read_limit": limit})
        for index in range(min(count, limit)):
            try:
                self._read_guard(cancelled, deadline)
                names.append(iface.get_action_name(index))
                self._read_guard(cancelled, deadline)
            except BackendError as exc:
                if exc.code == "cancelled":
                    raise
                reason = "time_budget"
                break
            except Exception:
                reason = "unreadable_action"
                break
        if require_complete and reason:
            raise BackendError("incomplete_observation", "Action names could not be read completely; no action dispatched.",
                               {"actions_total": count, "actions_read": len(names), "reason": reason})
        return iface, names, count, reason

    def _describe(self, node, cancelled=None, deadline=None, include_actions=True):
        deadline = self.clock() + 4 if deadline is None else deadline
        guard = lambda: self._read_guard(cancelled, deadline)
        guard()
        self._clear(node)
        guard()
        states = self._states(node)
        guard()
        role = node.get_role_name()
        guard()
        name = node.get_name()
        guard()
        accessible_id = self._safe(node.get_accessible_id, "")
        guard()
        interfaces = self._interfaces(node)
        guard()
        bounds = self._bounds(node)
        secret = "password" in role.lower() or "protected" in states
        result = {"role": role, "name": name, "accessible_id": accessible_id,
                  "states": states, "bounds": bounds,
                  "editable": "EditableText" in interfaces and not secret,
                  "sensitive_text": secret, "actions": [],
                  "actions_observed": include_actions, "actions_truncated": False}
        if include_actions and "Action" in interfaces:
            _, names, count, reason = self._action_names(node, cancelled, deadline)
            result.update(actions=names, actions_total=count, actions_truncated=reason is not None)
            if reason:
                result["actions_truncation_reason"] = reason
                if reason == "time_budget":
                    result["unread_fields"] = [key for key, iface_name in (("text", "Text"), ("value", "Value"))
                                             if iface_name in interfaces and not secret]
                    return result
        guard()
        if "Text" in interfaces and not secret:
            text, truncated = self._text(node)
            result.update(text=text, text_truncated=truncated)
        guard()
        if "Value" in interfaces and not secret:
            iface = node.get_value_iface()
            guard()
            result["value"] = iface.get_current_value()
        guard()
        return result

    def observe(self, window_id, max_nodes=400, max_depth=20, cancelled=None):
        if not isinstance(max_nodes, int) or not 1 <= max_nodes <= 2000:
            raise BackendError("invalid_argument", "max_nodes must be between 1 and 2000.")
        if not isinstance(max_depth, int) or not 1 <= max_depth <= 64:
            raise BackendError("invalid_argument", "max_depth must be between 1 and 64.")
        with self._lock:
            self._check_cancel(cancelled)
            window = self._window(window_id, cancelled)
            now = self.clock()
            deadline = now + 6
            window_info = self._window_info(window, cancelled, deadline)
            sid = self.instance_id + "-" + secrets.token_hex(12)
            stack = [(window.node, (), None)]
            tree, records, reasons = [], {}, set()
            while stack:
                self._check_cancel(cancelled)
                if len(tree) >= max_nodes:
                    reasons.add("max_nodes")
                    break
                if self.clock() - now >= 6:
                    reasons.add("time_budget")
                    break
                node, path, parent = stack.pop()
                if node is None:
                    reasons.add("unreadable_node")
                    continue
                try:
                    self._read_guard(cancelled, deadline)
                    identity = self._identity(node)
                    info = self._describe(node, cancelled, deadline)
                    if info.get("actions_truncated"):
                        reasons.add("action_metadata_incomplete")
                    if "defunct" in info["states"]:
                        reasons.add("defunct_node")
                        continue
                    ref = sid + ":" + str(len(tree))
                    info.update(ref=ref, parent_ref=parent, depth=len(path))
                    tree.append(info)
                    records[ref] = {"path": path, "identity": identity,
                                    "fingerprint": (info["role"], info["name"], info["accessible_id"]), "info": info}
                    self._read_guard(cancelled, deadline)
                    count = node.get_child_count()
                    self._read_guard(cancelled, deadline)
                    if count < 0:
                        raise BackendError("incomplete_observation", "Invalid child count.")
                    if len(path) >= max_depth:
                        if count:
                            reasons.add("max_depth")
                        continue
                    remaining = max_nodes - len(tree)
                    if count > remaining:
                        reasons.add("max_nodes")
                    # Limit *reads* too: a broken child must not cause huge walks.
                    children = []
                    for i in range(min(count, remaining)):
                        self._check_cancel(cancelled)
                        if self.clock() - now >= 6:
                            reasons.add("time_budget")
                            break
                        children.append(node.get_child_at_index(i))
                    for i in range(len(children) - 1, -1, -1):
                        stack.append((children[i], path + (i,), ref))
                except BackendError as exc:
                    if exc.code == "cancelled":
                        raise
                    if exc.code == "read_budget":
                        reasons.add("time_budget")
                        break
                    reasons.add("unreadable_node")
                except Exception:
                    reasons.add("unreadable_node")
            if not tree:
                raise BackendError("unavailable", "Window accessibility tree could not be read.")
            previous = self._latest.get(window_id)
            if previous:
                self._snapshots.pop(previous, None)
            for key, value in list(self._snapshots.items()):
                if now - value.created >= self.ttl:
                    del self._snapshots[key]
            if len(self._snapshots) >= 32:
                oldest = min(self._snapshots, key=lambda k: self._snapshots[k].created)
                del self._snapshots[oldest]
            bounds = window_info["bounds"]
            self._snapshots[sid] = Snapshot(sid, window, now, records, bool(reasons), bounds)
            self._latest[window_id] = sid
            return {"instance_id": self.instance_id, "snapshot_id": sid,
                    "window_id": window_id, "window": window_info,
                    "captured_at": time.time(), "expires_in": max(0, self.ttl - (self.clock() - now)),
                    "tree": tree, "truncated": bool(reasons),
                    "truncation_reason": sorted(reasons), "focus_changed": False}

    def _snapshot(self, snapshot_id):
        snap = self._snapshots.get(snapshot_id)
        if snap is None:
            raise BackendError("stale_reference", "Snapshot is unknown, superseded, or invalidated; observe again.")
        if self.clock() - snap.created >= self.ttl:
            self._snapshots.pop(snapshot_id, None)
            raise BackendError("stale_reference", "Snapshot expired; observe again.")
        return snap

    def validate_snapshot(self, snapshot_id, require_geometry=False, cancelled=None):
        """Public guard for X11: returns current window identity and snapshot bounds."""
        with self._lock:
            snap = self._snapshot(snapshot_id)
            window = self._window(snap.window.window_id, cancelled)
            if window.identity != snap.window.identity:
                raise BackendError("stale_reference", "Window instance changed.")
            info = self._window_info(window)
            if require_geometry and info["bounds"] != snap.bounds:
                raise BackendError("stale_reference", "Window geometry changed; observe and capture again.")
            return {"snapshot_id": snapshot_id, "window": info, "snapshot_bounds": snap.bounds}

    def invalidate(self, snapshot_id):
        with self._lock:
            self._snapshots.pop(snapshot_id, None)

    def _resolve(self, snapshot_id, ref=None, role=None, name=None, cancelled=None):
        self._check_cancel(cancelled)
        snap = self._snapshot(snapshot_id)
        if ref is not None:
            record = snap.nodes.get(ref)
            if record is None:
                raise BackendError("stale_reference", "Reference is outside this snapshot.")
            if (role is not None and record['info']['role'] != role) or (name is not None and record['info']['name'] != name):
                raise BackendError('target_mismatch','The explicit reference does not match the supplied role/name assertions.')
        else:
            if role is None and name is None:
                raise BackendError("invalid_argument", "A ref or role/name selector is required.")
            if snap.truncated:
                raise BackendError("incomplete_observation", "Cannot prove selector uniqueness in a truncated tree; use an explicit ref.")
            matches = [r for r in snap.nodes.values()
                       if (role is None or r["info"]["role"] == role)
                       and (name is None or r["info"]["name"] == name)]
            if len(matches) != 1:
                raise BackendError("ambiguous_target" if matches else "target_not_found",
                                   "Selector must match exactly one element.",
                                   {"matches": [{"ref": r["info"]["ref"], "role": r["info"]["role"],
                                                 "name": r["info"]["name"]} for r in matches[:20]]})
            record = matches[0]
        window = self._window(snap.window.window_id, cancelled)
        if window.identity != snap.window.identity:
            raise BackendError("stale_reference", "Window instance changed.")
        if ref is None:
            # New same-name controls can appear after observation without moving
            # the old target. Prove live uniqueness instead of trusting cache.
            stack, matches, reads, started = [window.node], [], 0, self.clock()
            while stack:
                self._check_cancel(cancelled)
                if reads >= 2000 or self.clock() - started >= 4:
                    raise BackendError("incomplete_observation", "Live selector uniqueness exceeded its read budget; observe or use an explicit ref.")
                current = stack.pop()
                try:
                    self._clear(current)
                    reads += 1
                    if ((role is None or current.get_role_name() == role)
                            and (name is None or current.get_name() == name)):
                        matches.append(self._identity(current))
                        if len(matches) > 1:
                            raise BackendError("ambiguous_target", "Selector now matches multiple live controls; observe again.")
                    self._read_guard(cancelled, started + 4)
                    count = current.get_child_count()
                    self._read_guard(cancelled, started + 4)
                    if count < 0:
                        raise BackendError("incomplete_observation", "Invalid live child count.")
                    if count > 2000 - reads:
                        raise BackendError("incomplete_observation", "Live tree is too large to prove selector uniqueness.")
                    for i in range(count):
                        self._check_cancel(cancelled)
                        if self.clock() - started >= 4:
                            raise BackendError("incomplete_observation", "Live selector read exceeded its time budget.")
                        stack.append(current.get_child_at_index(i))
                except BackendError:
                    raise
                except Exception as exc:
                    raise BackendError("incomplete_observation", "Live selector uniqueness could not be established.") from exc
            if matches != [record["identity"]]:
                raise BackendError("stale_reference", "Live selector target changed; observe again.")
        node = window.node
        try:
            for index in record["path"]:
                self._check_cancel(cancelled)
                self._clear(node)
                node = node.get_child_at_index(index)
                if node is None:
                    raise BackendError("stale_reference", "Element path no longer exists.")
            self._clear(node)
            if self._identity(node) != record["identity"] or self._fingerprint(node) != record["fingerprint"]:
                raise BackendError("stale_reference", "Element at the observed path changed; observe again.")
            states = self._states(node)
            if "defunct" in states:
                raise BackendError("stale_reference", "Element is defunct.")
        except BackendError:
            raise
        except Exception as exc:
            raise BackendError("stale_reference", "Element could not be revalidated.") from exc
        return snap, node, record

    def target_info(self, snapshot_id, ref=None, role=None, name=None, cancelled=None):
        with self._lock:
            snap, node, record = self._resolve(snapshot_id, ref, role, name, cancelled)
            return {"window": self._window_info(snap.window, cancelled), "element": self._describe(node, cancelled),
                    "ref": record["info"]["ref"]}

    def pin_target(self, snapshot_id, ref=None, role=None, name=None, cancelled=None):
        """Internal sequence identity, never a client-created permanent ref."""
        with self._lock:
            snap, node, record = self._resolve(snapshot_id, ref, role, name, cancelled)
            return {"window_id": snap.window.window_id, "window_identity": snap.window.identity,
                    "identity": record["identity"], "path": record["path"],
                    "fingerprint": record["fingerprint"]}

    def rebind_target(self, snapshot_id, pin, cancelled=None):
        """Explicitly refresh only the same object at the same path after verification."""
        with self._lock:
            snap = self._snapshot(snapshot_id)
            if (snap.window.window_id != pin["window_id"] or
                    snap.window.identity != pin["window_identity"]):
                raise BackendError("stale_reference", "Sequence window instance changed.")
            matches = [r for r in snap.nodes.values() if
                       all(r[k] == pin[k] for k in ("identity", "path", "fingerprint"))]
            if len(matches) != 1:
                raise BackendError("stale_reference", "Sequence target was removed, rebuilt or moved in its tree.")
            ref = matches[0]["info"]["ref"]
            self._resolve(snapshot_id, ref=ref, cancelled=cancelled)
            return {"ref": ref}

    def focus_target(self, snapshot_id, ref=None, role=None, name=None, cancelled=None):
        with self._lock:
            snap, node, record = self._resolve(snapshot_id, ref, role, name, cancelled)
            info = self._mutable(node, cancelled=cancelled)
            if "focusable" not in info["states"]:
                raise BackendError("not_interactable", "Target cannot receive focus.")
            self._check_cancel(cancelled)
            accepted = node.get_component_iface().grab_focus()
            self._clear(node)
            verified = "focused" in self._states(node)
            return self._finish(snap, "focus_target", {"status": "verified" if verified else "unknown",
                                "performed": bool(accepted), "verified": verified}, cancelled)

    def focused_target(self, snapshot_id, ref=None, role=None, name=None, cancelled=None):
        with self._lock:
            snap, node, record = self._resolve(snapshot_id, ref, role, name, cancelled)
            element = self._mutable(node, editable=True, cancelled=cancelled)
            # Text/metadata RPCs above can take time. Clear cached states and
            # check control focus last, after all other target description.
            self._check_cancel(cancelled)
            self._clear(node)
            states = self._states(node)
            self._check_cancel(cancelled)
            if "focused" not in states or "defunct" in states:
                raise BackendError("focus_mismatch", "Explicit editable target does not hold AT-SPI focus.")
            element["states"] = states
            return {"window": {"window_id": snap.window.window_id}, "element": element,
                    "ref": record["info"]["ref"]}

    def _mutable(self, node, editable=False, cancelled=None, deadline=None):
        info = self._describe(node, cancelled, deadline, include_actions=False)
        states = info["states"]
        if "enabled" not in states or "sensitive" not in states:
            raise BackendError("not_interactable", "Target is disabled or insensitive.")
        if info["sensitive_text"]:
            raise BackendError("sensitive_target", "Password text is not exposed or changed by semantic text tools.")
        if editable and not info["editable"]:
            raise BackendError("not_editable", "Target does not expose editable text.")
        return info

    def _finish(self, snap, operation, result, cancelled):
        self.invalidate(snap.snapshot_id)
        result.update(operation=operation, window_id=snap.window.window_id,
                      snapshot_invalidated=True, focus_requested=False, focus_changed=None)
        if cancelled and cancelled():
            result["status"] = "cancelled"
            result["performed"] = True
            result["message"] = "Cancellation arrived after dispatch; no further action was sent. Readback may be incomplete."
        return result

    def _text_mutation(self, snapshot_id, text, insert, ref=None, role=None, name=None, cancelled=None):
        if not isinstance(text, str) or len(text) > 131072:
            raise BackendError("invalid_argument", "text must be a string of at most 131072 characters.")
        with self._lock:
            self._check_cancel(cancelled)
            snap, node, record = self._resolve(snapshot_id, ref, role, name, cancelled)
            self._mutable(node, editable=True, cancelled=cancelled)
            before, truncated = self._text(node, 262144)
            if before is None or truncated:
                raise BackendError("unverifiable", "Cannot read the complete field before editing.")
            iface = node.get_editable_text_iface()
            caret = node.get_text_iface().get_caret_offset() if insert else None
            if insert and (caret is None or not 0 <= caret <= len(before)):
                raise BackendError("unverifiable", "Editable caret position is invalid.")
            expected = before[:caret] + text + before[caret:] if insert else text
            self._check_cancel(cancelled)
            # Once dispatched, a D-Bus failure has unknown application outcome.
            try:
                # AT-SPI caret offsets count Unicode characters, whereas this
                # API's length argument counts UTF-8 bytes.
                accepted = iface.insert_text(caret, text, len(text.encode('utf-8'))) if insert else iface.set_text_contents(text)
            except Exception as exc:
                return self._finish(snap, "insert_text" if insert else "set_text",
                                    {"status": "unknown", "performed": None, "error": type(exc).__name__,
                                     "message": "AT-SPI call failed after dispatch; observe before retrying."}, cancelled)
            after = None
            if not (cancelled and cancelled()):
                try:
                    self._clear(node)
                    after, after_truncated = self._text(node, 262144)
                    if after_truncated:
                        after = None
                except Exception:
                    pass
            status = "verified" if after == expected else ("partial" if after is not None and after != before else ("failed" if not accepted and after == before else "unknown"))
            return self._finish(snap, "insert_text" if insert else "set_text",
                                {"status": status, "performed": bool(accepted), "readback": after,
                                 "expected_length": len(expected), "verified": after == expected}, cancelled)

    def set_text(self, snapshot_id, text, ref=None, role=None, name=None, cancelled=None):
        return self._text_mutation(snapshot_id, text, False, ref, role, name, cancelled)

    def insert_text(self, snapshot_id, text, ref=None, role=None, name=None, cancelled=None):
        return self._text_mutation(snapshot_id, text, True, ref, role, name, cancelled)

    def set_value(self, snapshot_id, value, ref=None, role=None, name=None, cancelled=None):
        with self._lock:
            self._check_cancel(cancelled)
            snap, node, record = self._resolve(snapshot_id, ref, role, name, cancelled)
            info = self._mutable(node, cancelled=cancelled)
            if "Value" not in self._interfaces(node):
                if info["editable"]:
                    return self.set_text(snapshot_id, str(value), ref, role, name, cancelled)
                raise BackendError("unsupported", "Target has neither Value nor EditableText interface.")
            try:
                numeric = float(value)
            except (TypeError, ValueError) as exc:
                raise BackendError("invalid_argument", "Value must be numeric.") from exc
            if not math.isfinite(numeric):
                raise BackendError("invalid_argument", "Value must be finite.")
            iface = node.get_value_iface()
            minimum, maximum = iface.get_minimum_value(), iface.get_maximum_value()
            if not minimum <= numeric <= maximum:
                raise BackendError("invalid_argument", "Value is outside the control range.", {"minimum": minimum, "maximum": maximum})
            self._check_cancel(cancelled)
            try:
                accepted = iface.set_current_value(numeric)
            except Exception as exc:
                return self._finish(snap, "set_value", {"status": "unknown", "performed": None,
                                    "error": type(exc).__name__}, cancelled)
            after = None
            if not (cancelled and cancelled()):
                try:
                    self._clear(node)
                    after = iface.get_current_value()
                except Exception:
                    pass
            verified = after is not None and math.isclose(after, numeric, rel_tol=1e-9, abs_tol=1e-9)
            return self._finish(snap, "set_value", {"status": "verified" if verified else "unknown",
                                "performed": bool(accepted), "readback": after, "verified": verified}, cancelled)

    def action(self, snapshot_id, action="click", ref=None, role=None, name=None, expected=None, cancelled=None):
        with self._lock:
            self._check_cancel(cancelled)
            snap, node, record = self._resolve(snapshot_id, ref, role, name, cancelled)
            deadline = self.clock() + 4
            info = self._mutable(node, cancelled=cancelled, deadline=deadline)
            self._read_guard(cancelled, deadline)
            if "Action" not in self._interfaces(node):
                raise BackendError("unsupported", "Target exposes no semantic action; explicit pointer fallback is required.")
            iface, names, _, _ = self._action_names(node, cancelled, deadline, require_complete=True)
            normalized = [n.lower().replace("_", "-") for n in names]
            requested = action.lower().replace("_", "-")
            # Click must never silently become Entry activate, select, or jump.
            candidates = [i for i, n in enumerate(normalized) if n == requested]
            if requested == "click" and not candidates:
                candidates = [i for i, n in enumerate(normalized) if n in {"press", "toggle"}]
            if len(candidates) != 1:
                raise BackendError("ambiguous_action" if candidates else "unsupported",
                                   "Requested semantic action is not uniquely available.", {"actions": names})
            if expected is not None:
                allowed = {"text", "name", "value", "states"}
                if not isinstance(expected, dict) or not expected or set(expected) - allowed:
                    raise BackendError("invalid_argument", "expected may contain text, name, value, or states.")
            self._read_guard(cancelled, deadline)
            # A dynamic action list must not redirect a saved index.
            if iface.get_action_name(candidates[0]) != names[candidates[0]]:
                raise BackendError("stale_reference", "Semantic action changed before dispatch; observe again.")
            self._read_guard(cancelled, deadline)
            try:
                accepted = iface.do_action(candidates[0])
            except Exception as exc:
                return self._finish(snap, action, {"status": "unknown", "performed": None,
                                    "error": type(exc).__name__}, cancelled)
            output = {"status": "performed" if accepted else "failed", "performed": bool(accepted),
                      "verified": False, "semantic_action": names[candidates[0]]}
            if expected and not (cancelled and cancelled()):
                after = self._safe(lambda: self._describe(node, cancelled, include_actions=False))
                matches = after is not None and all(
                    (set(v).issubset(after.get(k, [])) if k == "states" else after.get(k) == v)
                    for k, v in expected.items())
                output.update(status="verified" if matches else "unknown", verified=bool(matches))
                if after is not None:
                    output["observed"] = {key: after.get(key) for key in expected}
            return self._finish(snap, action, output, cancelled)

    def scroll(self, snapshot_id, direction, ref=None, role=None, name=None, cancelled=None):
        if direction not in {"up", "down", "left", "right"}:
            raise BackendError("invalid_argument", "Scroll direction must be up/down/left/right.")
        # Only an exposed direction-specific action is semantic scrolling.
        return self.action(snapshot_id, "scroll-" + direction, ref, role, name, cancelled=cancelled)
