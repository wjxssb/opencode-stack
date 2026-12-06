"""OpenCode Blender Bridge — a framed, stateful bridge between OpenCode agents and a live GUI Blender.

Install as a legacy add-on directory (scripts/addons/opencode_blender_bridge/). It listens on 127.0.0.1:$OBB_PORT
(default 9880, token in ~/.local/state/opencode-blender/token) next to any other Blender add-on; it does not
replace or touch the "MCP for Blender" add-on on 9876.
"""
bl_info = {
    "name": "OpenCode Blender Bridge",
    "author": "OpenCode (local)",
    "version": (1, 3, 0),
    "blender": (4, 2, 0),
    "location": "View3D > Sidebar > OpenCode",
    "description": "Revisioned, transactional, verified bridge for OpenCode agents (scene revisions, step history with checkpoints, measured audits, AI pause)",
    "category": "Interface",
}

import os
import time

import bpy

from . import runtime as rt
from . import see
from . import edit as ed
from . import inspect_ops as io_
from . import history as hist
from . import target as tg

DEFAULT_PORT = 9880
SERVER = [None]


def _dispatch():
    return {
        "capsule": lambda p: rt.capsule(p.get("targets") or None),
        "inspect": io_.inspect,
        "see": see.see,
        "edit": ed.edit,
        "verify": ed.verify_op,
        "txn": ed.txn_op,
        "lookup": io_.lookup,
        "exec_read": ed.exec_read,
        "history": hist.history_op,
        "audit": ed.audit_op,
        "gates": ed.gates_op,
        "silhouette": tg.silhouette_op,
    }


def _port():
    try:
        return int(os.environ.get("OBB_PORT") or bpy.context.preferences.addons[__name__].preferences.port)
    except Exception:
        return DEFAULT_PORT


def start_server():
    from . import transport
    if bpy.app.background and not os.environ.get("OBB_ALLOW_BACKGROUND"):
        print("OpenCode Blender Bridge: background mode, bridge not started (a GUI Blender is needed for views)")
        return None
    if SERVER[0] is not None and SERVER[0].running:
        return None
    try:
        rt.register_handlers()
        s = transport.Server(_port(), _dispatch())
        s.start()
        SERVER[0] = s
        print(f"OpenCode Blender Bridge {rt.RUNTIME_VERSION} listening on 127.0.0.1:{s.port}")
        if not bpy.app.timers.is_registered(_warm_capture):
            bpy.app.timers.register(_warm_capture, first_interval=2.0)
    except OSError as e:
        print(f"OpenCode Blender Bridge: cannot listen on {_port()}: {e}")
        SERVER[0] = None
    return None


def _warm_capture():
    """Draw once offscreen shortly after start: the first draw compiles shaders (3.6 s measured on llvmpipe), which
    would otherwise land on the agent's first look. Nothing is kept or sent; the scene is not touched."""
    try:
        see.see({"views": ["viewport", "front"], "max_size": 560})
    except Exception:
        pass
    rt.SHARED.update(warmed=True)
    return None


def stop_server():
    if SERVER[0] is not None:
        SERVER[0].stop()
        SERVER[0] = None
    rt.unregister_handlers()


class OBBPreferences(bpy.types.AddonPreferences):
    bl_idname = __name__
    port: bpy.props.IntProperty(name="Port", default=DEFAULT_PORT, min=1024, max=65535)

    def draw(self, context):
        self.layout.prop(self, "port")
        self.layout.label(text=f"Token file: {os.path.join(rt.state_dir(), 'token')}")


class OBB_OT_toggle_pause(bpy.types.Operator):
    bl_idname = "obb.toggle_pause"
    bl_label = "Pause / resume AI writes"
    bl_description = "While paused, AI agents can still look at the scene but cannot change it"

    def execute(self, context):
        rt.SHARED.update(paused=not rt.SHARED.data.get("paused"))
        for area in context.screen.areas:
            area.tag_redraw()
        return {"FINISHED"}


class OBB_OT_release_lease(bpy.types.Operator):
    bl_idname = "obb.release_lease"
    bl_label = "Release AI write lease"
    bl_description = "Let another agent session write (the current holder loses its lease)"

    def execute(self, context):
        rt.LEASE.release(by_user=True)
        return {"FINISHED"}


class OBB_OT_restart(bpy.types.Operator):
    bl_idname = "obb.restart"
    bl_label = "Restart bridge"

    def execute(self, context):
        stop_server()
        start_server()
        return {"FINISHED"}


class OBB_PT_panel(bpy.types.Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "OpenCode"
    bl_label = "OpenCode Agent"

    def draw(self, context):
        lay = self.layout
        s = SERVER[0]
        data = rt.SHARED.data
        col = lay.column(align=True)
        col.label(text=(f"Listening 127.0.0.1:{s.port} · {len(s.clients)} client(s)" if s and s.running else "Bridge stopped"),
                  icon="LINKED" if s and s.running else "UNLINKED")
        col.label(text=f"Scene revision {data['scene_revision']} · context {data['context_revision']}")
        act = data.get("activity") or {}
        col.label(text=f"Activity: {act.get('state', 'idle')}", icon="USER" if act.get("human_active") else "NONE")
        paused = data.get("paused")
        lay.operator("obb.toggle_pause", text="Resume AI writes" if paused else "Pause AI writes",
                     icon="PLAY" if paused else "PAUSE", depress=bool(paused))
        lease = rt.LEASE.view()
        if lease:
            box = lay.box()
            box.label(text=f"Write lease: {str(lease['session'])[:22]}")
            box.operator("obb.release_lease", icon="UNLOCKED")
        recent = [rt.TXN.items[i] for i in list(rt.TXN.order)[-5:] if i in rt.TXN.items]
        if recent:
            box = lay.box()
            box.label(text="Recent AI edits (Ctrl+Z undoes them)")
            for t in reversed(recent):
                box.label(text=f"{t['state'][:10]:<10} {str(t.get('intent') or '')[:34]}")
            snap = next((t.get("snapshot") for t in reversed(recent) if t.get("snapshot")), None)
            if snap:
                box.label(text=f"Checkpoint: {os.path.basename(snap['path'])}", icon="FILE_BLEND")
        try:
            last = hist.STEPS.latest() if hist.STEPS.loaded else None
        except Exception:
            last = None
        if last:
            lay.label(text=f"Step {last['step']} · {str(last.get('kind') or '')} · {str(last.get('state') or '')[:10]}", icon="RECOVER_LAST")
        lay.operator("obb.restart", icon="FILE_REFRESH")


CLASSES = (OBBPreferences, OBB_OT_toggle_pause, OBB_OT_release_lease, OBB_OT_restart, OBB_PT_panel)


def _panel_refresh():
    """Keep the panel's revision/activity current without user interaction (cheap: tags only the sidebar)."""
    try:
        for win in bpy.context.window_manager.windows:
            for area in win.screen.areas:
                if area.type == "VIEW_3D":
                    for region in area.regions:
                        if region.type == "UI":
                            region.tag_redraw()
    except Exception:
        pass
    return 1.0


@bpy.app.handlers.persistent
def _ensure_server(*_args):
    """After any file load: the bridge keeps (or gets) its listener."""
    if (SERVER[0] is None or not SERVER[0].running) and not bpy.app.timers.is_registered(start_server):
        bpy.app.timers.register(start_server, first_interval=0.2, persistent=True)


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    # persistent: Blender drops the other timers when it loads the .blend it was started with (`blender scene.blend`,
    # a double-clicked file, model_control launch with a file), and such a Blender never got a bridge (2026-11-07)
    bpy.app.timers.register(start_server, first_interval=0.2, persistent=True)
    bpy.app.timers.register(_panel_refresh, first_interval=1.0, persistent=True)
    if _ensure_server not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_ensure_server)


def unregister():
    if _ensure_server in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_ensure_server)
    if bpy.app.timers.is_registered(start_server):
        bpy.app.timers.unregister(start_server)
    if bpy.app.timers.is_registered(_panel_refresh):
        bpy.app.timers.unregister(_panel_refresh)
    stop_server()
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
