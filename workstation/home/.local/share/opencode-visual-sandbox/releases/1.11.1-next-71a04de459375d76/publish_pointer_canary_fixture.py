"""Native GTK receiver and independent XRecord witness for publish_pointer_canary.py."""
import json
import os
from pathlib import Path
import random
import subprocess
import time


COLORS = {"green": (20, 202, 122), "pink": (219, 62, 196), "blue": (14, 237, 245), "neighbor": (236, 154, 42)}


def emit(path, data):
    with path.open("a") as out:
        out.write(json.dumps(data) + "\n")


def receiver(root, cfg):
    os.environ.update(GDK_BACKEND="x11", GDK_SCALE=str(cfg["gtk_scale"]))
    subprocess.run(["xrdb", "-merge", "-nocpp"], input=("Xft.dpi: "+str(cfg["dpi"])+"\n").encode(), check=True, capture_output=True)
    import gi
    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    gi.require_version("GdkX11", "3.0")
    from gi.repository import Gdk, GdkX11, GLib, Gtk
    from Xlib import display

    d = display.Display()
    screen = d.screen()
    win = Gtk.Window(title="Pointer canary")
    canvas = Gtk.Fixed()
    win.add(canvas)
    native = {}
    layout = cfg["layout"]
    w = screen.width_in_pixels // cfg["gtk_scale"]
    h = screen.height_in_pixels // cfg["gtk_scale"]
    if layout == "windowed":
        win.set_default_size(w * 2 // 3, h * 2 // 3)
        win.move(max(41, w // 7), max(37, h // 8))
    elif layout == "maximized":
        win.maximize()
    else:
        win.fullscreen()
    rng = random.Random(cfg["seed"])
    offsets = [rng.randrange(-8, 9) for _ in range(4)]
    generation = 0

    def rect(widget):
        window = d.create_resource_object("window", widget.get_window().get_xid())
        pos = screen.root.translate_coords(window, 0, 0)
        size = window.get_geometry()
        return [pos.x, pos.y, size.width, size.height]

    def geometry():
        return {"screen": [screen.width_in_pixels, screen.height_in_pixels],
                "mm": [screen.width_in_mms, screen.height_in_mms], "dpi_requested": cfg["dpi"],
                "gtk_scale": win.get_scale_factor(), "gtk_font_dpi": Gdk.Screen.get_default().get_resolution(),
                "x11_vendor": d.display.info.vendor, "window_root": rect(win),
                "gtk_window_state": int(win.get_window().get_state()), "layout": layout, "generation": generation,
                "fullscreen": bool(win.get_window().get_state() & Gdk.WindowState.FULLSCREEN),
                "maximized": bool(win.get_window().get_state() & Gdk.WindowState.MAXIMIZED),
                "monitors": subprocess.check_output(["xrandr", "--listmonitors"], text=True).splitlines()}

    def report(widget, event, name, kind):
        if event.button != 1:
            name = "other_button"
        emit(root / "events", {"event": kind, "target": name, "server_ms": event.time,
             "button": int(event.button), "widget_root": rect(widget), "generation": generation})
        return True

    def draw(widget, cr, rgb):
        cr.set_source_rgb(*(ch / 255 for ch in rgb))
        cr.paint()
        return True

    def listen(widget, name):
        widget.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK)
        for ev in ("press", "release"):
            widget.connect("button-" + ev + "-event", report, name, ev)

    listen(win, "background")
    for name, color, width, height in (("green", COLORS["green"], 17, 19), ("pink", COLORS["pink"], 13, 15),
                                       ("blue", COLORS["blue"], 19, 17), ("right", COLORS["neighbor"], 13, 15), ("below", COLORS["neighbor"], 13, 13)):
        item = Gtk.DrawingArea()
        item.set_size_request(width, height)
        item.connect("draw", draw, color)
        listen(item, name)
        canvas.put(item, 0, 0)
        native[name] = item

    def arrange():
        a = canvas.get_allocation()
        x1 = a.width // 4 + offsets[0]
        y1 = a.height // 3 + offsets[1]
        x2 = a.width * (6 if generation == 0 else 4) // 8 + offsets[2]
        y2 = a.height * (6 if generation == 0 else 2) // 8 + offsets[3]
        for name, x, y in (("green", x1, y1), ("pink", x2, y2), ("blue", a.width*7//10+offsets[1], a.height//4+offsets[0]), ("right", x2+15, y2), ("below", x2, y2+17)):
            canvas.move(native[name], x, y)

    def ready():
        Gdk.Display.get_default().sync()
        data = geometry()
        path = root / ("ready-" + str(generation))
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(path)
        return False

    def move_once():
        nonlocal generation
        if generation or not (root / "move").exists():
            return True
        generation = 1
        if layout == "windowed" and (root/"move").read_text() != "target":
            win.move(w // 4, h // 5)
        arrange()
        GLib.timeout_add(140, ready)
        return False

    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    def init():
        arrange()
        GLib.timeout_add(100, ready)
        GLib.timeout_add(20, move_once)
        return False
    GLib.timeout_add(200, init)
    Gtk.main()


class PhysicalButtons:
    """XRecord device events arrive independently of GTK routing and application readback."""
    def __init__(self, display_name):
        import threading
        from Xlib import X, display
        from Xlib.ext import record
        from Xlib.protocol import rq
        self.stream = display.Display(display_name)
        self.control = display.Display(display_name)
        self.events = []
        self.motions = []
        ready = threading.Event()
        context = self.stream.record_create_context(0, [record.AllClients], [
            dict(core_requests=(0, 0), core_replies=(0, 0), ext_requests=(0, 0, 0, 0),
                 ext_replies=(0, 0, 0, 0), delivered_events=(0, 0), device_events=(X.ButtonPress, X.MotionNotify),
                 errors=(0, 0), client_started=False, client_died=False)])
        self.context = context
        def receive(reply):
            if reply.category == record.StartOfData:
                ready.set()
            if reply.category != record.FromServer or reply.client_swapped:
                return
            raw = reply.data
            while raw:
                event, raw = rq.EventField(None).parse_binary_value(raw, self.stream.display, None, None)
                if event.type == X.MotionNotify:
                    self.motions.append({"root":[event.root_x,event.root_y],"server_ms":event.time,"state":event.state})
                    continue
                self.events.append({"event": "press" if event.type == X.ButtonPress else "release",
                                    "button": event.detail, "root": [event.root_x, event.root_y], "server_ms": event.time})
        self.thread = threading.Thread(target=self.stream.record_enable_context, args=(context, receive), daemon=True)
        self.thread.start()
        if not ready.wait(3):
            self.close()
            raise RuntimeError("XRecord did not start")

    def native_marker(self, target, point):
        """Raw screen truth for scoring only. It never supplies the coordinate sent to sandbox_click."""
        from PIL import Image, ImageChops
        from Xlib import X
        screen=self.control.screen()
        wm,hm=screen.width_in_pixels,screen.height_in_pixels
        raw=screen.root.get_image(0,0,wm,hm,X.ZPixmap,0xffffffff)
        image=Image.frombytes("RGB",(wm,hm),raw.data,"raw","BGRX")
        color=COLORS[target]
        channels=[channel.point([255 if i==v else 0 for i in range(256)]) for channel,v in zip(image.split(),color)]
        mask=ImageChops.multiply(ImageChops.multiply(channels[0],channels[1]),channels[2])
        bounds=mask.getbbox()
        if not bounds:
            return {"present":False,"atExpected":False}
        l,t,r,b=bounds
        return {"present":True,"bounds":list(bounds),"center":[(l+r-1)/2,(t+b-1)/2],
                "atExpected":image.getpixel(tuple(point))==color}

    def pointer(self):
        p=self.control.screen().root.query_pointer()
        return {"root":[p.root_x,p.root_y],"mask":p.mask}

    def focus(self):
        from Xlib import X
        active=self.control.screen().root.get_full_property(self.control.intern_atom("_NET_ACTIVE_WINDOW"),X.AnyPropertyType)
        window=self.control.get_input_focus().focus
        return {"activeXid":int(active.value[0]) if active is not None and len(active.value) else None,
                "keyboardXid":getattr(window,"id",None)}

    def close(self):
        self.control.record_disable_context(self.context)
        self.control.flush()
        self.thread.join(2)
        self.stream.record_free_context(self.context)
        self.stream.close()
        self.control.close()


if __name__ == "__main__":
    import sys
    receiver(Path(sys.argv[1]), json.loads(sys.argv[2]))
