#!/usr/bin/python3
"""The Agent 屏幕 window's symbols: one picture says it all, words only in the tooltip (2026-11-12, the user, about
the window's header, empty panel, empty stage, foot and hand-over bar: "借鉴图标表示一切的风格，不需要那么多文字"; the
reference is the voice input's symbol: five round-capped bars, grey when quiet, lit when recording, red when it cannot
work).

Every symbol is drawn on a 24-unit square with round caps and joins, in one colour: the colour of the widget it is in
(its CSS `color`, which follows :hover and the state classes), or the one given. cairo draws them, so they are sharp at
any interface scale; the GTK parts show them through Glyph, the stage's backdrop through image().

  screen   a monitor: the agent screen itself (the stage's backdrop draws it large, with the agent's pointer in it)
  auto     a monitor with a bolt: a window that opens goes on the stage by itself
  stack    two windows, one behind the other: the side panel's list, empty
  cursor   the agent's pointer: the agent operates the window
  hand     an open hand: the user operates it (and the button that takes it)
  check    done: the step the agent asked for is done, the window goes back to it
  decline  a barred circle: the step cannot be done
  play     go on
  pause    two bars: paused
  question the state cannot be read
  bubble   a note for the agent
  fit      corners outward: the screen takes the window's size
  unlock   an open padlock: let go of a hold (Blender: another agent session may write)
  restart  a circling arrow: start again (Blender: restart the bridge)
  history  a clock with a turning arrow: the last recorded step, a checkpoint to go back to

The same symbols, in the same colours, are Blender's OpenCode panel (the opencode-blender add-on carries them as
pictures made from this file), so the agent's screen and Blender speak one language.
"""
import math

STROKE = 2.0


def _rounded(cr, x0, y0, x1, y1, r):
    cr.new_sub_path()
    cr.arc(x1 - r, y0 + r, r, -math.pi / 2, 0)
    cr.arc(x1 - r, y1 - r, r, 0, math.pi / 2)
    cr.arc(x0 + r, y1 - r, r, math.pi / 2, math.pi)
    cr.arc(x0 + r, y0 + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


def _line(cr, *points):
    cr.move_to(*points[0])
    for p in points[1:]:
        cr.line_to(*p)


def _monitor(cr):
    _rounded(cr, 2.5, 3.5, 21.5, 16.5, 2.5)
    cr.stroke()
    _line(cr, (12, 16.5), (12, 20.5))
    _line(cr, (8, 20.5), (16, 20.5))
    cr.stroke()


def _arrowhead(cr, x, y, k):
    """The agent's pointer, filled, its tip at (x, y), k units long."""
    _line(cr, (x, y), (x + k, y + 0.42 * k), (x + 0.55 * k, y + 0.55 * k), (x + 0.42 * k, y + k))
    cr.close_path()
    cr.fill_preserve()
    cr.stroke()


def screen(cr):
    _monitor(cr)


def agent_screen(cr):
    _monitor(cr)
    _arrowhead(cr, 9.2, 6.9, 6.2)


def auto(cr):
    _monitor(cr)
    _line(cr, (13.2, 5.6), (9.6, 10.6), (12.6, 10.6), (10.8, 14.4), (14.4, 9.4), (11.4, 9.4))
    cr.close_path()
    cr.fill_preserve()
    cr.set_line_width(1.0)
    cr.stroke()


def stack(cr):
    _line(cr, (7, 7), (7, 5.5))
    cr.arc(9.5, 5.5, 2.5, math.pi, 3 * math.pi / 2)
    _line(cr, (9.5, 3), (19, 3))
    cr.arc(19, 5.5, 2.5, 3 * math.pi / 2, 2 * math.pi)
    _line(cr, (21.5, 5.5), (21.5, 13))
    cr.arc(19, 13, 2.5, 0, math.pi / 2)
    _line(cr, (19, 15.5), (17.5, 15.5))
    cr.stroke()
    _rounded(cr, 2.5, 8, 17.5, 21, 2.5)
    cr.stroke()


def cursor(cr):
    _arrowhead(cr, 5, 4, 15)


def hand(cr):
    for x, top in ((8.4, 7.2), (11.4, 4.6), (14.4, 5.4), (17.4, 8.2)):
        _line(cr, (x, 13), (x, top))
        cr.stroke()
    cr.move_to(17.4, 11)
    cr.line_to(17.4, 15)
    cr.curve_to(17.4, 19, 14.8, 21.5, 11.6, 21.5)
    cr.line_to(11, 21.5)
    cr.curve_to(8.4, 21.5, 7, 20.3, 5.6, 18.2)
    cr.line_to(3.7, 15.1)
    cr.curve_to(3.1, 14, 4.6, 12.6, 5.7, 13.6)
    cr.line_to(8.4, 16)
    cr.line_to(8.4, 12)
    cr.stroke()


def check(cr):
    _line(cr, (4.5, 12.5), (9.5, 17.5), (19.5, 6.5))
    cr.stroke()


def decline(cr):
    cr.arc(12, 12, 8.5, 0, 2 * math.pi)
    cr.stroke()
    _line(cr, (6, 18), (18, 6))
    cr.stroke()


def play(cr):
    _line(cr, (8, 5), (19, 12), (8, 19))
    cr.close_path()
    cr.fill_preserve()
    cr.stroke()


def pause(cr):
    for x in (9, 15):
        _line(cr, (x, 6), (x, 18))
        cr.stroke()


def question(cr):
    cr.arc(12, 12, 8.5, 0, 2 * math.pi)
    cr.stroke()
    cr.arc(12, 9.6, 2.6, math.pi, 2.1 * math.pi)
    cr.curve_to(14.6, 11.4, 12, 11.6, 12, 13.6)
    cr.stroke()
    cr.arc(12, 16.9, 0.35, 0, 2 * math.pi)
    cr.stroke()


def bubble(cr):
    cr.move_to(4, 6)
    cr.arc(6, 6, 2, math.pi, 3 * math.pi / 2)
    cr.line_to(18, 4)
    cr.arc(18, 6, 2, 3 * math.pi / 2, 2 * math.pi)
    cr.line_to(20, 14)
    cr.arc(18, 14, 2, 0, math.pi / 2)
    cr.line_to(10, 16)
    cr.line_to(6, 20)
    cr.line_to(6, 16)
    cr.arc(6, 14, 2, math.pi / 2, math.pi)
    cr.close_path()
    cr.stroke()


def fit(cr):
    _line(cr, (14.5, 3.5), (20.5, 3.5), (20.5, 9.5))
    _line(cr, (20.5, 3.5), (14, 10))
    _line(cr, (9.5, 20.5), (3.5, 20.5), (3.5, 14.5))
    _line(cr, (3.5, 20.5), (10, 14))
    cr.stroke()


def unlock(cr):
    _rounded(cr, 4.5, 11, 19.5, 21, 2.5)
    cr.stroke()
    cr.move_to(8, 11)
    cr.line_to(8, 7.5)
    cr.arc(12, 7.5, 4, math.pi, 2 * math.pi)
    cr.stroke()
    cr.arc(12, 16, 0.6, 0, 2 * math.pi)
    cr.stroke()


def restart(cr):
    cr.arc(12, 12, 8.5, 0, 3 * math.pi / 2)
    cr.curve_to(14.4, 3.5, 16.7, 4.4, 18.4, 6.1)
    cr.line_to(20.5, 8)
    cr.stroke()
    _line(cr, (20.5, 3.5), (20.5, 8), (16, 8))
    cr.stroke()


def history(cr):
    cr.arc(12, 12, 8.5, math.radians(200), math.radians(200 + 320))
    cr.stroke()
    a = math.radians(200)
    tip = (12 + 8.5 * math.cos(a), 12 + 8.5 * math.sin(a))
    _line(cr, (tip[0] - 0.6, tip[1] - 4.4), tip, (tip[0] + 4.2, tip[1] - 1.4))
    cr.stroke()
    _line(cr, (12, 7.5), (12, 12), (15, 14))
    cr.stroke()


NAMES = {f.__name__: f for f in (screen, agent_screen, auto, stack, cursor, hand, check, decline, play, pause, question,
                                 bubble, fit, unlock, restart, history)}


def draw(cr, name, size, rgba, x=0.0, y=0.0, stroke=STROKE):
    """The symbol `name`, size pixels square, its corner at (x, y), in rgba (r, g, b, a in 0..1)."""
    cr.save()
    cr.translate(x, y)
    cr.scale(size / 24, size / 24)
    cr.set_line_width(stroke)
    cr.set_line_cap(1)          # round
    cr.set_line_join(1)         # round
    cr.set_source_rgba(*rgba)
    cr.new_path()
    NAMES[name](cr)
    cr.restore()


def rgba(hex_colour, alpha=1.0):
    h = hex_colour.lstrip("#")
    return (int(h[0:2], 16) / 255, int(h[2:4], 16) / 255, int(h[4:6], 16) / 255, alpha)


def image(name, size, colour, stroke=STROKE):
    """The symbol as a PIL image (RGBA, transparent around it)."""
    import cairo
    from PIL import Image
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    cr = cairo.Context(surface)
    cr.set_antialias(cairo.ANTIALIAS_BEST)
    draw(cr, name, size, rgba(colour), stroke=stroke)
    surface.flush()
    picture = Image.frombuffer("RGBA", (size, size), bytes(surface.get_data()), "raw", "BGRA", surface.get_stride(), 1)
    # cairo's pixels are premultiplied; the symbol has one colour, so only its alpha is kept
    solid = Image.new("RGB", (size, size), tuple(round(c * 255) for c in rgba(colour)[:3]))
    return Image.merge("RGBA", (*solid.split(), picture.split()[3]))

def widget_class():
    """Glyph: a GTK widget that draws one symbol in its CSS colour, redrawn when its state (hover, a class) changes.
    Imported lazily: the backdrop draws symbols without GTK."""
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk

    class Glyph(Gtk.DrawingArea):
        def __init__(self, name, size):
            super().__init__()
            self.name, self.size = name, size
            self.set_size_request(size, size)
            self.set_valign(Gtk.Align.CENTER)
            self.set_halign(Gtk.Align.CENTER)
            self.connect("draw", self.paint)
            self.connect("state-flags-changed", lambda *_: self.queue_draw())
            self.connect("style-updated", lambda *_: self.queue_draw())

        def set_name(self, name):
            if name != self.name:
                self.name = name
                self.queue_draw()

        def set_size(self, size):
            if size != self.size:
                self.size = size
                self.set_size_request(size, size)
                self.queue_draw()

        def paint(self, _widget, cr):
            context = self.get_style_context()
            colour = context.get_color(self.get_state_flags())
            width, height = self.get_allocated_width(), self.get_allocated_height()
            draw(cr, self.name, self.size, (colour.red, colour.green, colour.blue, colour.alpha),
                 (width - self.size) / 2, (height - self.size) / 2)
            return False

    return Glyph
