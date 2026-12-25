"""1.9.0 computer-use contract: sandboxes belong to their session, parts are aimed at exactly and found again before
the input, a sensitive step needs the user's yes, a submission that already went out is never sent twice by a retry,
every input is journaled (also the ones that were not sent), and a lost sandbox can be resumed."""
import json
import os
import shutil
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

STATE = tempfile.mkdtemp(prefix="cu-test-")

import cu_step  # noqa: E402
import server as m  # noqa: E402


def part(pid, role, name, box, window=None, states=(), dest=":1.1", path=None):
    return {"id": pid, "dest": dest, "path": path or f"/org/a11y/atspi/accessible/{pid}", "role": role, "name": name,
            "box": list(box), "states": list(states), "window": window or {"role": "frame", "name": "Shop", "modal": False},
            "chain": []}


def parts_of(*items, modal=None):
    items = list(items)
    for i, p in enumerate(items, 1):
        p["id"] = f"p{i}"
    return {"gen": 1, "at": time.monotonic(), "items": items, "by_id": {p["id"]: p for p in items}, "modal": modal, "ms": 3}


class Box:
    gui = True
    command = ["/usr/bin/gapp"]
    title = "shop"

    def __init__(self, sid="sbx_00000001", owner=None):
        self.id, self.owner, self.root = sid, owner, tempfile.mkdtemp()
        self.views, self.typed_log, self.cu_step = {}, [], None
        self.operation_lock = threading.RLock()

    def geometry(self):
        return (800, 600)

    def windows(self):
        return []

    def check(self):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(STATE, ignore_errors=True)
        os.makedirs(STATE)
        root = patch.object(cu_step, "ROOT", STATE)
        root.start()
        self.addCleanup(root.stop)
        self.saved = dict(m.SANDBOXES)
        m.SANDBOXES.clear()
        m.PARENTS.clear()
        m.CALL.session = "ses_a"

    def tearDown(self):
        m.SANDBOXES.clear()
        m.SANDBOXES.update(self.saved)
        m.CALL.session = None


class ManagerAvailability(unittest.TestCase):
    def test_reachable_managers_and_absent_manager_select_the_right_backend(self):
        with patch.object(m.shutil, "which", return_value="/usr/bin/tool"):
            for state, status, expected in [(b"running", 0, True), (b"degraded", 0, True), (b"offline", 1, False),
                                            (b"offline", 0, False), (b"", 1, False), (b"", 0, False)]:
                with self.subTest(state=state, status=status), patch.object(m.subprocess, "run",
                        return_value=m.subprocess.CompletedProcess([],status,stdout=state+b"\n")):
                    self.assertEqual(m.user_scopes_available(), expected)
            with patch.object(m.subprocess, "run", side_effect=m.subprocess.TimeoutExpired("systemctl", 10)):
                self.assertFalse(m.user_scopes_available())


class Ownership(Base):
    def test_a_sandbox_of_another_session_is_refused_and_never_picked_by_default(self):
        mine, theirs = Box("sbx_mine0001", "ses_a"), Box("sbx_their001", "ses_b")
        m.SANDBOXES.update({mine.id: mine, theirs.id: theirs})
        with self.assertRaises(m.ToolError) as e:
            m.get({"sandbox_id": theirs.id})
        self.assertEqual(e.exception.code, "NOT_YOUR_SANDBOX")
        self.assertIs(m.get({}), mine)                        # omitted id: the caller's only one, not "the only one"
        m.SANDBOXES.pop(mine.id)
        with self.assertRaises(m.ToolError) as e:
            m.get({})                                         # only another session's sandbox is open: never taken
        self.assertEqual(e.exception.code, "INVALID_ARGUMENT")

    def test_missing_session_metadata_cannot_access_an_owned_sandbox(self):
        owned = Box("sbx_owned0001", "ses_a")
        m.SANDBOXES[owned.id] = owned
        m.CALL.session = None
        with self.assertRaises(m.ToolError) as e:
            m.get({"sandbox_id": owned.id})
        self.assertEqual(e.exception.code, "NOT_YOUR_SANDBOX")

    def test_a_subagent_reaches_its_parents_sandbox_and_not_the_other_way_round(self):
        parent = Box("sbx_parent01", "ses_a")
        m.SANDBOXES[parent.id] = parent
        m.PARENTS.update({"ses_child": "ses_a", "ses_a": None})
        m.CALL.session = "ses_child"
        self.assertIs(m.get({"sandbox_id": parent.id}), parent)
        child = Box("sbx_child001", "ses_child")
        m.SANDBOXES[child.id] = child
        m.CALL.session = "ses_other"
        m.PARENTS["ses_other"] = None
        with self.assertRaises(m.ToolError):
            m.get({"sandbox_id": child.id})

    def test_list_and_close_all_touch_only_the_callers_sandboxes(self):
        mine, theirs = Box("sbx_mine0001", "ses_a"), Box("sbx_their001", "ses_b")
        for b in (mine, theirs):
            b.close = lambda: None
            b.alive = lambda: False
            b.label, b.display, b.touched = b.id, 99, time.time()
            m.SANDBOXES[b.id] = b
        with patch.object(m, "journal_event"):
            listed = json.loads(m.t_list({})[0]["text"])
            closed = json.loads(m.t_close({"sandbox_id": "all"})[0]["text"])
        self.assertEqual([r["sandbox_id"] for r in listed["sandboxes"]], [mine.id])
        self.assertEqual(listed.get("other_sessions"), 1)
        self.assertIn(theirs.id, m.SANDBOXES)
        self.assertNotIn(mine.id, m.SANDBOXES)
        self.assertNotIn(theirs.id, json.dumps(closed))
        with self.assertRaises(m.ToolError) as e:
            m.t_close({"sandbox_id": theirs.id})
        self.assertEqual(e.exception.code, "NOT_YOUR_SANDBOX")


class Workspace(Base):
    def test_display_leases_cover_the_gap_before_an_x_socket_exists(self):
        with patch.object(m, "STATE_DIR", STATE):
            first, first_fd = m.lease_display()
            try:
                second, second_fd = m.lease_display()
                self.assertNotEqual(first, second)
                os.close(second_fd)
            finally:
                os.close(first_fd)
            reused, reopened_fd = m.lease_display()
            os.close(reopened_fd)
        self.assertEqual(reused, first)

    def test_canonical_gui_workspaces_and_explicit_browser_profiles_have_distinct_keys(self):
        cwd = tempfile.mkdtemp(dir=STATE)
        args = {"gui": True, "cwd": cwd, "command": ["/usr/bin/chromium", "--user-data-dir=browser"]}
        self.assertEqual(m.gui_resources(args), {("workspace", cwd), ("browser profile", os.path.join(cwd, "browser"))})
        self.assertEqual(m.gui_resources(dict(args, gui=False)), set())

    def test_a_running_gui_sandbox_cannot_share_its_explicit_working_directory(self):
        cwd = tempfile.mkdtemp(dir=STATE)
        with patch.object(m, "STATE_DIR", STATE), patch.object(m, "sweep_orphans"), patch.object(m, "available_memory_mb", return_value=5000):
            held = m.lease_gui_resources({("workspace", cwd)})
            try:
                with self.assertRaises(m.ToolError) as raised:
                    m.open_sandbox({"gui": True, "cwd": cwd, "command": ["/usr/bin/gapp"]})
                self.assertEqual(raised.exception.code, "RESOURCE_IN_USE")
            finally:
                for fd in held:
                    os.close(fd)

    def test_display_readiness_refuses_another_process_with_the_expected_path(self):
        with patch.object(m, "display_pid", return_value=4400), patch.object(m.os, "getsid", return_value=3300):
            process = type("Process", (), {"pid": 2200, "poll": lambda _: None})()
            self.assertFalse(m.display_started(process, 340))

    def test_an_isolated_gui_gets_a_per_sandbox_cwd(self):
        captured = []

        def launch(args, *, launch_leases):
            captured.append(args["cwd"])
            raise m.ToolError("APP_EXITED", "fixture did not open")

        with patch.object(m, "sweep_orphans"), patch.object(m, "available_memory_mb", return_value=5000), patch.object(m, "Sandbox", launch):
            for _ in range(2):
                with self.assertRaises(m.ToolError):
                    m.open_sandbox({"gui": True, "command": ["/usr/bin/gapp"]})
        self.assertEqual(len(set(captured)), 2)
        self.assertTrue(all(os.path.commonpath([path, cu_step.Task("ses_a").dir]) == cu_step.Task("ses_a").dir for path in captured))


class Parts(Base):
    def setUp(self):
        super().setUp()
        self.box = Box("sbx_parts001", "ses_a")
        m.SANDBOXES[self.box.id] = self.box

    def resolve(self, now, **args):
        with patch.object(m, "read_parts", lambda box, why="look", until=None: now):
            return m.resolve_part(self.box, args)

    def test_a_name_is_found_now_and_aimed_at_its_middle(self):
        now = parts_of(part("", "push button", "Save", (100, 200, 80, 30)), part("", "push button", "Cancel", (200, 200, 80, 30)))
        x, y, p = self.resolve(now, name="save")
        self.assertEqual((x, y, p["name"]), (140, 215, "Save"))

    def test_two_parts_with_the_same_words_are_ambiguous_with_their_ids(self):
        now = parts_of(part("", "push button", "Delete", (10, 10, 50, 20)), part("", "push button", "Delete", (10, 50, 50, 20)))
        with self.assertRaises(m.ToolError) as e:
            self.resolve(now, name="Delete")
        self.assertEqual(e.exception.code, "AMBIGUOUS")
        self.assertIn("p1", e.exception.message)
        self.assertEqual(self.resolve(now, name="Delete", nth=2)[1], 60)

    def test_an_open_dialog_blocks_a_part_behind_it(self):
        dialog = {"role": "dialog", "name": "Unsaved changes", "modal": True, "active": True}
        now = parts_of(part("", "push button", "Discard", (300, 300, 80, 30), window=dialog),
                       part("", "push button", "Save", (100, 200, 80, 30)), modal=dialog)
        with self.assertRaises(m.ToolError) as e:
            self.resolve(now, name="Save")
        self.assertEqual(e.exception.code, "BLOCKED_BY_DIALOG")
        self.assertEqual(self.resolve(now, name="Discard")[2]["name"], "Discard")

    def test_an_id_from_the_last_list_is_found_again_or_refused_as_gone(self):
        self.box.parts = parts_of(part("", "push button", "Next", (500, 500, 80, 30), path="/n"))
        moved = parts_of(part("", "label", "Step 2", (10, 10, 60, 20)), part("", "push button", "Next", (520, 540, 80, 30), path="/n"))
        x, y, _ = self.resolve(moved, part="p1")
        self.assertEqual((x, y), (560, 555))                   # where it is now, not where it was
        with self.assertRaises(m.ToolError) as e:
            self.resolve(parts_of(part("", "label", "Done", (10, 10, 60, 20))), part="p1")
        self.assertEqual(e.exception.code, "PART_GONE")

    def test_a_button_without_words_is_told_with_its_cell_and_can_be_pressed(self):
        now = parts_of(part("", "push button", "", (600, 500, 60, 40), path="/play"), part("", "push button", "Save", (0, 0, 80, 30)),
                       part("", "push button", "", (0, 0, 40, 40), path="/lost"))
        now["items"][2]["located"] = False
        note = m.parts_note(self.box, now)
        self.assertEqual(note["parts"], ["p1 button (no words, cell J8)", "p2 button “Save”", "p3 button (no words)"])
        x, y, p = self.resolve(now, part="p1")
        self.assertEqual((x, y, p["path"]), (630, 520, "/play"))
        for args, k, cell in (({}, 1, "J8"), ({"scale": .4}, .4, "G6"), ({"max_side": 320}, .4, "G6"), ({"_vision": {"maxSide": 320}}, .4, "G6")):
            self.assertIn(f"p1 button (no words, cell {cell})", m.parts_note(self.box, now, args)["parts"], args)      # the cell on the picture of this call
            size = round(800 * k), round(600 * k)
            grid = dict(zip(("columns", "rows"), m.grid_shape(*size)))
            cx, cy = m.cell_centre({"grid": grid, "width": size[0], "height": size[1]}, cell)
            self.assertTrue(abs(cx / k - 630) <= 400 / grid["columns"] and abs(cy / k - 520) <= 300 / grid["rows"])

    def field(self, rows, columns, more=(), left=40, name="", without=()):
        """A board of buttons without words, with a label beside every second row."""
        out = []
        for r in range(rows):
            out += [part("", "push button", "", (left + 48 * c, 100 + 48 * r, 47, 47), path=f"/{name}{r + 1}.{c + 1}") for c in range(columns) if (r + 1, c + 1) not in without]
            out += [part("", "label", f"beside {r}", (left + 460, 110 + 48 * r, 60, 20))] if r % 2 == 0 else []
        return parts_of(*more, *out)

    def test_buttons_without_words_that_stand_in_rows_are_named_by_row_and_column(self):
        """A mine field: three of its buttons had one name; as numbers they were counted a row off, then one off in the row (2026-12-23)."""
        now = self.field(3, 4, more=[part("", "push button", "", (700, 10, 20, 20)), part("", "push button", "Menu", (740, 10, 60, 20))])
        note = m.parts_note(self.box, now)
        self.assertEqual(note["parts"], ["p1 button (no words, cell K1)", "p2 button “Menu”",
                                         "12 buttons without words in 3 rows and 4 columns, cells A2 to D4: part \"r1c1\" is the top left one, "
                                         "\"r3c4\" the bottom right one, by row and column", "p7 label “beside 0”", "p16 label “beside 2”"])
        for named in "r2c3", "p10", "1:r2c3", "r02c03":
            x, y, p = self.resolve(now, part=named)
            self.assertEqual((x, y, p["path"]), (40 + 48 * 2 + 23, 100 + 48 + 23, "/2.3"), named)
        self.assertEqual(m.describe(p), {"part": "p10", "place": "r2c3", "role": "push button", "name": "", "window": "Shop"})
        for nowhere in "r4c1", "r1c5", "2:r1c1", "r0c1":
            with self.assertRaises(m.ToolError) as e:
                self.resolve(now, part=nowhere)
            self.assertEqual((e.exception.code, "is not in this sandbox's last parts list" in e.exception.message), ("PART_GONE", True))
        # one that has words, one that is gone and one that is pressed keep their places; a wide field is one line, whatever there is besides
        now = self.field(8, 8)
        gone = next(i for i, p in enumerate(now["items"]) if p["path"] == "/1.2")
        now["items"][gone]["located"] = False
        now["items"][gone + 1].update(name="3")
        now["items"][gone + 2].update(states=["pressed"])
        lines = m.parts_note(self.box, now)["parts"]
        self.assertEqual(lines[0], "62 buttons without words in 8 rows and 8 columns, cells A2 to F7: part \"r1c1\" is the top left one, "
                                   "\"r8c8\" the bottom right one, by row and column; none at r1c2; pressed: r1c4")
        self.assertIn("p3 button “3” (r1c3)", lines)
        self.assertNotIn("parts_more", m.parts_note(self.box, now))
        # a field whose width does not divide evenly
        uneven = parts_of(*(part("", "push button", "", (45 * c + c // 2, 100 + 46 * r, 45 + c % 2, 46)) for r in range(3) for c in range(4)))
        self.assertEqual([line.split(",")[0] for line in m.parts_note(self.box, uneven)["parts"]], ["12 buttons without words in 3 rows and 4 columns"])

    def test_a_place_on_a_board_stays_the_same_button_while_others_come_and_go(self):
        """A program presses many in a row, and each answer lists the parts anew: a number of the list was another button's once a label had come before it."""
        listed = lambda now: next(line for line in m.parts_note(self.box, now)["parts"] if "rows" in line)
        listed(self.field(4, 4))
        menu = part("", "push button", "New", (0, 10, 60, 20))
        opened = {(1, c) for c in range(1, 5)} | {(3, c) for c in range(1, 5)} | {(2, 1), (4, 1), (4, 3)}     # the first and third rows and the first column are gone
        now = self.field(4, 4, more=[menu], without=opened)
        self.assertEqual(listed(now).split(": ", 1)[1], 'part "r2c2" is the top left one, "r4c4" the bottom right one, by row and column; none at r1c1-c4 r2c1 r3c1-c4 r4c1 r4c3')
        self.assertEqual(self.resolve(now, part="r4c4")[2]["path"], "/4.4")
        m.parts_note(self.box, parts_of(menu))                                                       # a dialog, for a moment, instead of the board
        self.assertIn('part "r2c2" is the top left one', listed(now))
        self.assertEqual(self.resolve(now, part="r2c2")[2]["path"], "/2.2")
        fresh = self.field(4, 4, name="new")                                                         # a new game: other buttons, counted anew
        self.assertIn('"r1c1" is the top left one, "r4c4" the bottom right', listed(fresh))
        self.assertEqual(self.resolve(fresh, part="r1c1")[2]["path"], "/new1.1")

    def test_each_of_two_boards_has_its_own_names(self):
        small = [part("", "push button", "", (600 + 24 * c, 100 + 24 * r, 23, 23), path=f"/b{r + 1}.{c + 1}") for r in range(3) for c in range(3)]
        now = parts_of(*self.field(3, 3)["items"], *small)
        lines = [line for line in m.parts_note(self.box, now)["parts"] if "rows" in line]
        self.assertEqual([line.split(": ", 1)[1].split(" is ")[0] for line in lines], ['part "r1c1"', 'part "2:r1c1"'])
        self.assertEqual([self.resolve(now, part=named)[2]["path"] for named in ("r2c3", "2:r2c3")], ["/2.3", "/b2.3"])
        alone = parts_of(*small)                                                                     # the first is gone: the second keeps its name
        self.assertIn('part "2:r1c1"', "".join(m.parts_note(self.box, alone)["parts"]))
        self.assertEqual(self.resolve(alone, part="2:r3c1")[2]["path"], "/b3.1")
        # one that comes up above a board leaves that its name
        m.parts_note(self.box, self.field(3, 3, name="d"))
        above = parts_of(*(dict(p, box=(p["box"][0], p["box"][1] - 90, *p["box"][2:])) for p in small), *self.field(3, 3, name="d")["items"])
        m.parts_note(self.box, above)
        self.assertEqual([self.resolve(above, part=named)[2]["path"] for named in ("r2c3", "2:r2c3")], ["/d2.3", "/b2.3"])
        # two fields of the same buttons, side by side, are one with a gap in it
        beside = parts_of(*self.field(3, 3)["items"], *(p for p in self.field(3, 3, left=400, name="c")["items"] if p["role"] != "label"))
        line = next(line for line in m.parts_note(self.box, beside)["parts"] if "rows" in line)
        self.assertRegex(line, '3 rows and 6 columns.*"r3c6" the bottom right one, by row and column; a gap after c3$')
        self.assertEqual(self.resolve(beside, part="r2c4")[2]["path"], "/c2.1")

    def test_a_place_is_taken_wherever_a_target_is_named(self):
        self.assertEqual(m.act_step(1, {"do": "click", "on": "r2c3"}), {"do": "click", "part": "r2c3"})
        self.assertEqual(m.act_step(1, {"do": "click", "on": "2:r2c3"}), {"do": "click", "part": "2:r2c3"})
        self.assertEqual(m.act_step(1, {"do": "click", "on": "Save"}), {"do": "click", "name": "Save"})
        now = self.field(3, 4)
        m.parts_note(self.box, now)
        box = self.box
        with patch.object(m, "read_parts", return_value=now), patch.object(m, "require_app"), patch.object(m, "guard_point"), \
             patch.object(m.coordinate_mapping, "ensure_calibrated"), patch.object(box, "gui", True, create=True):
            self.assertEqual(m.point(box, {"cell": "r2c3"}), (40 + 48 * 2 + 23, 100 + 48 + 23))      # (the picture's own grid has cells like C4)
            self.assertEqual(box.target["place"], "r2c3")
        # a row of icons; and some that only have their size in common are named one by one, as before
        icons = parts_of(*(part("", "toggle button", "", (30 * n, 5, 24, 24)) for n in range(5)))
        self.assertEqual(m.parts_note(self.box, icons)["parts"], ["5 toggles without words, cells A1 to B1, from the left: p1 p2 p3 p4 p5"])
        strewn = parts_of(*(part("", "push button", "", (90 * n, 70 * n, 24, 24)) for n in range(5)))
        self.assertEqual(len(m.parts_note(self.box, strewn)["parts"]), 5)

    def test_the_labels_of_the_grid_leave_the_picture_to_be_seen(self):
        """A tile of a game, zoomed to 170×165 pixels, lay under 144 labels: the model took it for an empty one (2026-12-23)."""
        from PIL import Image
        for size, shape in (((1280, 800), (12, 8)), ((480, 480), (12, 12)), ((170, 165), (4, 4)), ((290, 295), (7, 7)), ((220, 70), (5, 2)), ((1280, 50), (12, 1)),
                            ((1280, 240), (12, 3)), ((330, 740), (8, 18)), ((24, 24), (1, 1))):
            self.assertEqual(m.grid_shape(*size), shape, size)
            grid = dict(zip(("columns", "rows"), shape))
            plain = Image.new("RGB", size, (138, 226, 52))
            drawn = m.draw_grid(plain, grid)
            left = sum(a == b for a, b in zip(plain.getdata(), drawn.getdata())) / (size[0] * size[1])
            self.assertGreater(left, 0.5 if min(size) < 40 else 0.75, size)
            view = {"grid": grid, "width": size[0], "height": size[1]}
            for c in range(shape[0]):                                                         # every cell has a name that leads to it
                x, y = m.cell_centre(view, m.cell_label(c, shape[1] - 1))
                self.assertTrue(c * size[0] / shape[0] < x < (c + 1) * size[0] / shape[0] and size[1] * (1 - 1 / shape[1]) < y < size[1])

    def test_where_not_all_fit_what_has_words_is_listed_first(self):
        strewn = [part("", "push button", "", (10 * i, 8 * i, 9, 9)) for i in range(m.PARTS_SHOWN)]
        note = m.parts_note(self.box, parts_of(*strewn, part("", "push button", "Save", (0, 40, 80, 30))))
        self.assertEqual((len(note["parts"]), note["parts"][-1]), (m.PARTS_SHOWN, f"p{m.PARTS_SHOWN + 1} button “Save”"))
        self.assertIn("1 more", note["parts_more"])

    def test_repurposed_accessibility_path_is_not_clicked(self):
        self.box.listed_parts = parts_of(part("", "push button", "Next", (20, 20, 80, 30), path="/n"))
        self.box.parts = parts_of(part("", "push button", "Delete", (20, 20, 80, 30), path="/n"))
        changed = self.box.parts
        with self.assertRaises(m.ToolError) as e:
            self.resolve(changed, part="p1")
        self.assertEqual(e.exception.code, "PART_GONE")

    def test_a_disabled_part_is_not_clicked(self):
        with self.assertRaises(m.ToolError) as e:
            self.resolve(parts_of(part("", "push button", "Pay", (10, 10, 50, 20), states=["disabled"])), name="Pay")
        self.assertEqual(e.exception.code, "PART_DISABLED")

    def test_no_accessibility_says_so(self):
        with self.assertRaises(m.ToolError) as e:
            self.resolve(None, name="OK")
        self.assertEqual(e.exception.code, "NO_PARTS")


class Guard(Base):
    UNREAD = {"role": "unknown field", "name": ""}

    def setUp(self):
        super().setUp()
        self.box = Box("sbx_guard001", "ses_a")
        m.SANDBOXES[self.box.id] = self.box
        self.box.parts = parts_of(part("", "label", "New message", (10, 10, 100, 20)))

    def step(self, action, name, role="push button", answer=None, **args):
        target = {"role": role, "name": name, "window": {"role": "frame", "name": "Mail"}}
        asked = []

        def ask(message, title, options):
            asked.append(message)
            return answer if answer else (None, "no_form")
        with patch.object(m, "ask_user", ask):
            sid = m.guard_step(self.box, action, target, args.pop("typed", ""), args)
        return sid, asked

    def test_a_low_step_goes_without_a_question_and_is_journaled(self):
        sid, asked = self.step("click", "Bold")
        self.assertEqual(asked, [])
        m.end_guarded(self.box, [{"type": "text", "text": json.dumps({"performed": True})}])
        rows = cu_step.Journal("ses_a").steps()
        self.assertEqual((rows[-1]["dispatched"], rows[-1]["risk"]), ("yes", "low"))

    def test_a_send_needs_the_users_yes_and_a_no_is_remembered(self):
        with self.assertRaises(m.ToolError) as e:
            self.step("type", "Send a message", role="entry", answer=("no", None), typed="hello\n")
        self.assertEqual(e.exception.code, "AUTH_DECLINED")
        with self.assertRaises(m.ToolError) as e:
            self.step("type", "Send a message", role="entry", answer=("once", None), typed="hello\n")   # still no
        self.assertEqual(e.exception.code, "AUTH_DECLINED")

    def test_typing_where_the_field_was_not_read_is_asked_each_time_and_grants_no_login(self):
        # Codex round 35: the unread field's question offered "login" for the whole task, and a later password went unasked
        seen = []

        def ask(message, title, options):
            seen.append((message, [o[0] for o in options]))
            return ("task", None) if "task" in [o[0] for o in options] else ("once", None)
        with patch.object(m, "ask_user", ask):
            m.guard_step(self.box, "type", {"role": "unknown field", "name": ""}, "a note for the report", {})
            m.end_guarded(self.box, [{"type": "text", "text": json.dumps({"performed": True})}])
            self.assertIn("a note for the report", seen[0][0])         # the person sees what would be typed
            self.assertNotIn("task", seen[0][1])                       # and cannot give it for the whole task
            self.assertFalse(cu_step.Task("ses_a").allows("login"))
            self.assertIsNone(m.quick.why_ask(self.box))
            m.guard_step(self.box, "type", {"role": "password text", "name": "Password"}, "hunter2", {})
            self.assertEqual(len(seen), 2)                             # a known password field: its own question
            self.assertIn("登录过", m.quick.why_ask(self.box))         # and fast control asks its own from here on
            m.end_guarded(self.box, [{"type": "text", "text": json.dumps({"performed": True})}])
            m.guard_step(self.box, "type", {"role": "unknown field", "name": ""}, "more of the note", {})
            self.assertEqual(len(seen), 3)                             # and the next unread field is asked again

    def test_text_typed_where_no_parts_are_told_may_have_been_an_account(self):
        """A mail address and a password typed into a window that tells no parts: nothing asked, and nothing kept of it (review, 2026-12-23)."""
        field = {"role": "entry", "name": "Search"}
        for action, target, typed, why in (("type", field, "cats", None), ("key", None, "n", None), ("key", None, "Return", None), ("type", None, "me@example.org", "输入过文字")):
            m.guard_step(self.box, action, target, typed, {})
            m.end_guarded(self.box, [{"type": "text", "text": json.dumps({"performed": True})}])
            self.assertIn(why or "None", str(m.quick.why_ask(self.box)), (action, typed))

    def test_what_a_model_calls_itself_in_a_game_is_no_account(self):
        """Neverball asks who plays; the model typed "agent", and fast control then waited for a person's yes (a trial, 2026-12-23). Only such words: a password may
        look like a name, and be all that is typed where the name of the account is there already (a review of "one name is none")."""
        for texts, why in ((["agent\n"], None), (["P1", "Player 12", "AAA", "玩家", "\n", "y"], None),
                           (["hunter12"], "输入过文字"), (["WDJBMJHT"], "输入过文字"), (["admin", "admin"], "输入过文字"), (["frank"], "输入过文字"), (["Player", "letmein"], "输入过文字"),
                           (["agent\thunter\n"], "输入过文字"), (["agent007"], "输入过文字"), (["4711"], "输入过文字"), (["47"], "输入过文字")):
            self.box.how = None
            for text in texts:
                m.guard_step(self.box, "type", None, text, {})
                m.end_guarded(self.box, [{"type": "text", "text": json.dumps({"performed": True})}])
            self.assertIn(why or "None", str(m.quick.why_ask(self.box)), texts)

    def test_another_text_into_the_same_field_is_not_a_repeat_but_the_same_text_is(self):
        # Codex round 35: an uncertain "alpha", then "beta" past the recent typing window, was refused as its duplicate
        with patch.object(m, "ask_user", lambda *a: ("once", None)):
            m.guard_step(self.box, "type", {"role": "unknown field", "name": ""}, "alpha", {})
            m.end_guarded(self.box, None, error=m.ToolError("INPUT_UNCERTAIN", "no measured effect"))
            self.box.typed_log = []                                    # past the recent typing window
            m.guard_step(self.box, "type", {"role": "unknown field", "name": ""}, "beta", {})
            m.end_guarded(self.box, None, error=m.ToolError("INPUT_UNCERTAIN", "no measured effect"))
            with self.assertRaises(m.ToolError) as e:
                m.guard_step(self.box, "type", {"role": "unknown field", "name": ""}, "alpha", {})
            self.assertEqual(e.exception.code, "ALREADY_DISPATCHED")

    def test_printable_keys_into_an_unread_field_are_typing_however_they_come(self):
        # Codex rounds 36, 37: a gesture's key, Shift+a, a named printable key, the key tool: all went as low-risk keys
        for chord in ("a", "shift+a", "space", "period", "KP_1", "shift+A"):
            self.assertEqual(cu_step.risk("key", "", "unknown field", "", chord), ("sensitive", "unread"), chord)
            self.assertEqual(cu_step.risk("key", "", "password", "", chord), ("sensitive", "login"), chord)
        for chord in ("ctrl+a", "Left", "Tab", "BackSpace", "F5", "alt+f", "Escape", "shift+Tab"):
            self.assertNotEqual(cu_step.risk("key", "", "unknown field", "", chord)[1], "unread", chord)
        self.assertEqual(cu_step.risk("key", "", "entry", "", "a"), ("low", None))       # a field that was read
        import composite_action
        fake = types.SimpleNamespace(
            focused_part=lambda box, refresh=False: m.UNKNOWN_FOCUS, describe=m.describe, cu_step=cu_step,
            window_context=lambda box, target: "", target_identity=lambda part: None)
        self.assertEqual(composite_action.target_risk(fake, self.box, ("key", None, "shift+a"))[3], "sensitive")
        seen = []
        with patch.object(m, "ask_user", lambda message, *a: seen.append(message) or ("once", None)):
            m.guard_step(self.box, "key", self.UNREAD, "shift+a", {})          # the key tool's own path
        self.assertIn("press the keys shift+a", seen[-1])

    def test_a_gesture_without_a_view_id_means_the_last_whole_picture_and_a_refusal_says_what_is_missing(self):
        import composite_action

        class Stop(Exception):
            pass

        def views(box, step):
            if not box.returned_view:
                return False
            step["view_id"], step["_view_assumed"] = box.returned_view, True
            return True

        def app(_):
            raise Stop
        fake = types.SimpleNamespace(ToolError=m.ToolError, assume_view=views, require_app=app)
        with patch.object(self.box, "gui", True, create=True), patch.object(self.box, "returned_view", "view_9", create=True):
            for step in ({"do": "gesture", "events": []}, {"do": "gesture", "events": [], "view_id": None}, {"do": "gesture", "events": [], "view_id": "view_1"}):
                with self.assertRaises(Stop):           # past these checks
                    composite_action.run(fake, self.box, step, {})
            self.box.returned_view = None
            for step, word in (({"do": "gesture", "events": []}, "sandbox_screenshot"), ({"do": "gesture", "events": [], "view_id": "v", "x": 1}, "a gesture takes events")):
                with self.assertRaises(m.ToolError) as e:
                    composite_action.run(fake, self.box, step, {})
                self.assertIn(word, e.exception.message)
                self.assertIn("nothing was sent", e.exception.message)

    def test_a_click_and_a_gesture_in_one_call_are_told_how_to_be_one(self):
        """Core used to stop it with "Unrecognized AppSandbox action sequence": the model could only guess what was wrong (2026-12-23)."""
        keys = [{"op": "key_down", "key": "Up"}, {"op": "key_up", "key": "Up"}]
        with patch.object(m, "get", lambda args: self.box), self.assertRaises(m.ToolError) as e:
            m.t_act({"steps": [{"do": "click", "name": "Start"}, {"do": "gesture", "events": keys}]})
        self.assertEqual(e.exception.code, "INVALID_ARGUMENT")
        for word in ("nothing was sent", "button_down", "a call of their own"):
            self.assertIn(word, e.exception.message)

    def test_the_unread_question_shows_every_key_as_it_goes_and_comes_again_on_a_resend(self):
        # Codex rounds 36, 37: a long text was cut short, Returns were stripped, and a resend skipped the question
        seen = []

        def ask(message, title, options):
            seen.append(message)
            return ("once", None)
        long = "x" * 1500 + " the end"
        with patch.object(m, "ask_user", ask):
            m.guard_step(self.box, "type", self.UNREAD, long + "\n", {})
            m.end_guarded(self.box, None, error=m.ToolError("INPUT_UNCERTAIN", "no measured effect"))
            self.assertIn(long + "⏎", seen[-1])
            self.assertIn("pressed 1 times", seen[-1])
            reason = "the field still shows nothing of it after a fresh reading"
            m.guard_step(self.box, "type", self.UNREAD, long + "\n", {"resend_reason": reason})
            self.assertIn(long + "⏎", seen[-1])                     # the resend is asked with what goes, too
            m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
            # text ending in Returns, then a submit: every one shown
            m.guard_step(self.box, "type", self.UNREAD, "abc\n\n" + "\n", {})
            self.assertIn("“abc⏎⏎⏎”", seen[-1])
            self.assertIn("pressed 3 times", seen[-1])
            m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
            m.guard_step(self.box, "type", self.UNREAD, "a\tb\x1bc⏎", {})
            self.assertIn("“a⇥b[U+001B]c[U+23CE]”", seen[-1])
            m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
            for over in ("y" * (m.UNREAD_SHOWN + 1), "y" + "\n" * m.UNREAD_SHOWN):
                with self.assertRaises(m.ToolError) as e:
                    m.guard_step(self.box, "type", self.UNREAD, over, {})
                self.assertEqual(e.exception.code, "TOO_LONG_TO_ASK")

    def test_characters_that_may_have_gone_are_a_resend_and_ones_that_arrived_are_new(self):
        # Codex round 36: the step put its own text in the recent typing, and its retry looked like another step.
        # Codex round 37: the next "l" of "hello", or one text into a second field, was refused as a repeat.
        with patch.object(m, "ask_user", lambda *a: ("once", None)):
            m.guard_step(self.box, "type", self.UNREAD, "alpha", {})
            m.end_guarded(self.box, None, error=m.ToolError("INPUT_UNCERTAIN", "no measured effect"))
            self.box.typed_log = [(time.monotonic(), "alpha", "whatever")]       # as t_type notes it
            for between in ((), ("beta",)):
                if between:
                    m.guard_step(self.box, "type", self.UNREAD, "beta", {})
                    m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
                    self.box.typed_log.append((time.monotonic(), "beta", None))
                with self.assertRaises(m.ToolError) as e:                       # at once, and after other typing
                    m.guard_step(self.box, "type", self.UNREAD, "alpha", {})
                self.assertEqual(e.exception.code, "ALREADY_DISPATCHED")
            for chord in ("l", "l"):                                             # arrived, then the next one
                m.guard_step(self.box, "key", self.UNREAD, chord, {})
                m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
            for _ in range(2):                                                   # one text into two fields
                m.guard_step(self.box, "type", self.UNREAD, "same", {})
                m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
            m.guard_step(self.box, "type", self.UNREAD, "sent\n", {})            # a submission: never twice
            m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
            with self.assertRaises(m.ToolError) as e:
                m.guard_step(self.box, "type", self.UNREAD, "sent\n", {})
            self.assertEqual(e.exception.code, "ALREADY_DISPATCHED")
        journal = cu_step.Journal("ses_a")
        rows = open(journal.path).read() if os.path.exists(getattr(journal, "path", "")) else ""
        self.assertNotIn("alpha", rows)

    def test_a_modifier_let_go_over_a_held_key_is_judged_as_what_the_key_now_types(self):
        # Codex round 38: ctrl+a, judged a shortcut, became "a" when Ctrl went up, and repeated
        import composite_action
        plan = [{"op": "key_down", "key": "Control_L"}, {"op": "key_down", "key": "a"},
                {"op": "key_up", "key": "Control_L"}, {"op": "key_up", "key": "a"}]
        ops, _ = composite_action.operations(plan)
        self.assertEqual([(a, t) for a, _, t in ops], [(None, ""), ("key", "ctrl+a"), ("key", "a"), (None, "")])
        self.assertEqual(cu_step.risk("key", "", "unknown field", "", ops[2][2]), ("sensitive", "unread"))
        shift = [{"op": "key_down", "key": "a"}, {"op": "key_down", "key": "Shift_L"}, {"op": "key_up", "key": "Shift_L"}, {"op": "key_up", "key": "a"}]
        self.assertEqual([t for _, _, t in composite_action.operations(shift)[0]], ["a", "shift+a", "a", ""])

    def test_keys_that_type_cannot_follow_keys_that_may_move_the_keyboard_in_one_call(self):
        # Codex round 38: ["Tab", "a"] was judged where the keyboard was before Tab
        pressed = []
        with patch.object(m, "get", return_value=self.box), patch.object(m, "run", side_effect=lambda a, **k: pressed.append(a)):
            for keys in (["Tab", "a"], ["ctrl+l", "x"], ["a", "Tab", "b"], ["a", "b"]):
                with self.assertRaises(m.ToolError) as e:
                    m.t_key({"keys": keys})
                self.assertEqual(e.exception.code, "INVALID_ARGUMENT", keys)
        self.assertEqual(pressed, [])

    def test_a_key_that_is_none_is_refused_before_any_is_pressed(self):
        """Answered as pressed, and nothing arrived: "/", ":", "foo"; "12" pressed a 3 and "type" typed "sleep0.1keyuptype" (2026-12-24)."""
        for asked, key in (("/", "slash"), (":", "colon"), ("+", "plus"), ("ctrl++", "ctrl+plus"), ("ctrl+-", "ctrl+minus"), ("a", "a"), ("A", "A"), ("5", "5"), ("esc", "Escape"),
                           ("Backspace", "BackSpace"), ("f5", "F5"), ("KP_Enter", "KP_Enter"), ("XF86AudioPlay", "XF86AudioPlay"), ("cmd+shift+z", "super+shift+z"), ("shift", "shift")):
            self.assertEqual(m.xkey(asked), key)
        pressed = []
        with patch.object(m, "get", return_value=self.box), patch.object(m, "run", side_effect=lambda a, **k: pressed.append(a)):
            for keys in ("foo", "12", "type", "sleep", "é", ["Left", "foo"], "Left Left"):
                with self.assertRaisesRegex(m.ToolError, "there is no key"):
                    m.t_key({"keys": keys})
            with self.assertRaisesRegex(m.ToolError, "there is no key 'foo'"):
                m.t_act({"steps": [{"do": "key", "keys": "Left"}, {"do": "key", "keys": ["Up", "foo"]}]})
            with self.assertRaises(m.ToolError) as e:
                m.t_key({"keys": ["Left", "Delete", "y"]})
            self.assertIn("What comes after Delete goes in a call of its own", e.exception.action)
        self.assertEqual(pressed, [])

    def test_such_keys_in_one_call_become_steps_each_with_a_look_of_its_own(self):
        def steps(keys, gui=True, name="sandbox_key", **more):
            asked = m.keys_by_step(types.SimpleNamespace(gui=gui), name, {"sandbox_id": "sbx_1", "keys": keys, "intent": "why", **more})
            self.assertEqual({**(asked or {}), "steps": 0}, {"sandbox_id": "sbx_1", "intent": "why", "steps": 0} if asked else {"steps": 0})
            return asked and [(s["do"], s["keys"]) for s in asked["steps"]]
        self.assertEqual(steps(["Left", "Left", "space"]), [("key", ["Left", "Left"]), ("key", ["space"])])
        self.assertEqual(steps(["a", "Tab", "ctrl+l", "b", "c", "Return"]),
                         [("key", ["a"]), ("key", ["Tab", "ctrl+l"]), ("key", ["b"]), ("key", ["c"]), ("key", ["Return"])])
        for as_it_is in (["Left", "Down"], ["a"], [], "a", [1, "a"], ["a"] * (m.ACT_MAX + 1), ["Left", "x", "Delete", "y"], ["Return", "x"], ["x", "Return", "Left"]):       # (what sends or deletes comes last)
            self.assertIsNone(steps(as_it_is), as_it_is)
        self.assertIsNone(steps(["Left", "a"], gui=False))                      # a terminal has one place for its keys
        self.assertIsNone(steps(["Left", "a"], name="sandbox_type"))
        for one_step_s in ("resend_reason", "expect_state"):
            self.assertIsNone(m.keys_by_step(types.SimpleNamespace(gui=True), "sandbox_key", {"keys": ["Left", "a"], one_step_s: "x"}))

    def test_characters_that_went_in_part_are_to_be_reconciled_not_taken_as_arrived(self):
        # Codex round 38: 24 of 100 characters went, the step was noted as sent, and the whole was typed again without a question
        text = "p" * 100
        with patch.object(m, "ask_user", lambda *a: ("once", None)):
            m.guard_step(self.box, "type", self.UNREAD, text, {})
            taken = m.ToolError("USER_TOOK_OVER", "taken over")
            taken.receipt = {"phase": "POST_INPUT", "input_dispatched": True, "typed_characters": 24}
            m.end_guarded(self.box, None, error=taken)
            row = cu_step.Journal("ses_a").steps()[-1]
            self.assertEqual((row["dispatched"], row["effect"], row["partial"]), ("unknown", "partial", 24))
            with self.assertRaises(m.ToolError) as e:
                m.guard_step(self.box, "type", self.UNREAD, text, {})
            self.assertEqual(e.exception.code, "ALREADY_DISPATCHED")

    def test_a_send_is_the_same_step_whatever_became_known_of_other_steps_since(self):
        # Codex round 38: typing confirmed after a send changed the send's identity, and its retry went without a question
        target = {"role": "push button", "name": "Send", "window": {"role": "frame", "name": "Mail"}}
        with patch.object(m, "ask_user", lambda *a: ("once", None)):
            typing = m.guard_step(self.box, "type", self.UNREAD, "alpha", {})
            self.box.typed_log = [(time.monotonic(), "alpha", typing)]
            m.end_guarded(self.box, None, error=m.ToolError("OUTCOME_UNKNOWN", "no measured effect"))
            m.guard_step(self.box, "click", target, "", {})
            m.end_guarded(self.box, None, error=m.ToolError("OUTCOME_UNKNOWN", "no measured effect"))
            self.assertTrue(cu_step.Journal("ses_a").confirm_delivered(typing, {"kind": "test"}))   # the typing found to have arrived
            with self.assertRaises(m.ToolError) as e:
                m.guard_step(self.box, "click", target, "", {})
            self.assertEqual(e.exception.code, "ALREADY_DISPATCHED")
            # and a send by Return of other words in this window, while it is not known: settled first
            with self.assertRaises(m.ToolError) as e:
                m.guard_step(self.box, "type", {"role": "entry", "name": "Send a message", "window": {"role": "frame", "name": "Mail"}}, "beta\n", {})
            self.assertEqual(e.exception.code, "ALREADY_DISPATCHED")

    MAIL = {"role": "frame", "name": "Mail"}

    def send(self, how, text="", box=None):
        box = box or self.box
        if how == "button":
            return m.guard_step(box, "click", {"role": "push button", "name": "Send", "window": self.MAIL}, "", {})
        return m.guard_step(box, "type", {"role": "entry", "name": "Send a message", "window": self.MAIL}, text + "\n", {})

    def journal_step(self, n=-1):
        return [s for s in cu_step.Journal("ses_a").steps() if s.get("submission")][n]

    def view_after(self, box=None):
        box = box or self.box
        vid = f"v{len(getattr(box, 'views', None) or {}) + 1}_{box.id}"
        box.views = {**(getattr(box, "views", None) or {}), vid: {"view_id": vid, "sha256": "ab" * 32, "time": time.monotonic() + 1}}
        return vid

    def test_a_send_not_known_to_have_gone_holds_the_next_however_it_is_made_and_a_report_needs_a_screenshot(self):
        # Codex rounds 39-41: nothing is rebuilt from typing or titles; what the sandbox knows (the input may not have gone) holds
        with patch.object(m, "ask_user", lambda *a: ("task", None)):
            self.send("button")
            m.end_guarded(self.box, None, error=m.ToolError("OUTCOME_UNKNOWN", "no receipt"))
            first = self.journal_step()["step"]
            other = {"role": "push button", "name": "Send", "window": {"role": "frame", "name": "Alice — 1 new message"}}
            for call in (lambda: self.send("return", "alpha"), lambda: self.send("button"),
                         lambda: m.guard_step(self.box, "click", other, "", {})):      # a window whose title changed
                with self.assertRaises(m.ToolError) as e:
                    call()
                self.assertEqual(e.exception.code, "ALREADY_DISPATCHED")
                self.assertIn("view_id", e.exception.action)
            # prose alone settles nothing; a screenshot taken since does, as the agent's report, never as verified
            with self.assertRaises(m.ToolError):
                m.update_task({"action": "confirm_delivered", "step": first, "detail": "maybe"})
            m.update_task({"action": "confirm_delivered", "step": first, "detail": "shows in the chat", "view_id": self.view_after()})
            self.assertEqual((self.journal_step(0)["settled"], self.journal_step(0)["dispatched"]), ("reported", "unknown"))
            self.send("return", "alpha")
            m.end_guarded(self.box, [{"type": "text", "text": "{}"}])

    def test_sends_whose_input_went_follow_one_another_under_the_task_scope(self):
        # Codex round 41: an ordinary conversation was held at each message
        asked = []
        with patch.object(m, "ask_user", lambda message, *a: asked.append(message) or ("task", None)):
            for text in ("hi", "how are you", "see you"):
                self.send("return", text)
                m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
            self.send("button")
            m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
        self.assertEqual(len(asked), 1)

    def test_every_payment_is_asked_and_says_what_went_before(self):
        # Codex rounds 40, 41: a payment past a time limit, or under the task's scope, went again unasked
        pay = {"role": "push button", "name": "Pay now", "window": self.MAIL}
        asked = []
        with patch.object(m, "ask_user", lambda message, title, options: asked.append((message, [o[0] for o in options])) or ("once", None)):
            m.guard_step(self.box, "click", pay, "", {})
            m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
            later = time.time() + 86400
            with patch.object(m.time, "time", lambda: later):
                m.guard_step(self.box, "click", pay, "", {})
            m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
        self.assertEqual(len(asked), 2)
        self.assertNotIn("task", asked[0][1])
        self.assertIn("made 1 payment step(s) in this sandbox before", asked[1][0])

    def test_a_person_letting_one_send_past_an_unknown_one_leaves_it_unknown(self):
        # Codex round 41: a released row took the protection off the first for good
        asked = []
        with patch.object(m, "ask_user", lambda message, *a: asked.append(message) or ("task" if len(asked) == 1 else "once", None)):
            self.send("return", "Thanks")
            m.end_guarded(self.box, None, error=m.ToolError("OUTCOME_UNKNOWN", "no receipt"))
            first = self.journal_step()["step"]
            m.guard_step(self.box, "type", {"role": "entry", "name": "Send a message", "window": self.MAIL}, "Thanks\n",
                         {"resend_reason": "this one is for Bob, the first went to Alice"})
            m.end_guarded(self.box, [{"type": "text", "text": json.dumps({"performed": False})}])      # it did not go
            self.assertIn("Bob", asked[-1])
            self.assertIn("could not confirm their input was sent", asked[-1])
            with self.assertRaises(m.ToolError) as e:
                self.send("return", "Thanks")
            self.assertIn(first, e.exception.action)

    def test_an_unknown_send_holds_its_resumed_sandbox_for_good_and_no_other(self):
        # Codex rounds 39-41: another sandbox was held; then the resume link fell out of the rolling checkpoints
        other = Box("sbx_guard002", "ses_a")
        resumed = Box("sbx_guard003", "ses_a")
        for b in (other, resumed):
            m.SANDBOXES[b.id] = b
            b.parts = self.box.parts
        with patch.object(m, "ask_user", lambda *a: ("task", None)):
            self.send("return", "one")
            m.end_guarded(self.box, None, error=m.ToolError("OUTCOME_UNKNOWN", "no measured effect"))
            self.send("return", "two", box=other)                                       # another sandbox: goes
            m.end_guarded(other, [{"type": "text", "text": "{}"}])
            task, _ = m.task_of()
            task.checkpoint("resumed", sandbox=self.box.id, replacement=resumed.id)
            task.resumed(self.box.id, resumed.id)
            for i in range(210):
                task.checkpoint("checkpoint", detail=str(i))
            with self.assertRaises(m.ToolError) as e:                                   # the first, resumed: settled first
                self.send("button", box=resumed)
            self.assertEqual(e.exception.code, "ALREADY_DISPATCHED")

    def test_a_no_stands_before_any_question_and_where_nothing_is_read_is_asked_again_once(self):
        # Codex rounds 39-41
        asked = []
        with patch.object(m, "ask_user", lambda message, *a: asked.append(message) or ("no", None)):
            for _ in range(2):
                with self.assertRaises(m.ToolError) as e:
                    m.guard_step(self.box, "type", self.UNREAD, "alpha", {"resend_reason": "a different field this time"})
                self.assertEqual(e.exception.code, "AUTH_DECLINED")
            self.assertIn("you said no to these same characters before", asked[-1])
            with self.assertRaises(m.ToolError) as e:
                m.guard_step(self.box, "type", self.UNREAD, "alpha", {"resend_reason": "a different field this time"})
            self.assertEqual(e.exception.code, "AUTH_DECLINED")
        self.assertEqual(len(asked), 2)
        # a button send declined: the composer may hold another message next time, asked again once
        with patch.object(m, "ask_user", lambda message, *a: asked.append(message) or ("no", None)):
            for _ in range(3):
                with self.assertRaises(m.ToolError):
                    self.send("button")
        self.assertEqual(len(asked), 4)
        self.assertIn("you said no to this before", asked[-1])

    def test_a_no_is_asked_again_whatever_the_task_allows_and_never_undone_by_a_yes_for_another(self):
        # Codex round 42: a task-wide yes for B let a declined button send A go unasked
        asked = []
        answers = iter([("no", None), ("task", None), ("once", None), ("once", None)])
        with patch.object(m, "ask_user", lambda message, *a: asked.append(message) or next(answers)):
            with self.assertRaises(m.ToolError):
                self.send("button")                                                     # A: no
            self.send("return", "B")                                                    # B: for the whole task
            m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
            self.send("button")                                                         # A again: asked, told of the no
            m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
            self.send("button")                                                         # and again: the yes undid nothing
            m.end_guarded(self.box, [{"type": "text", "text": "{}"}])
        self.assertEqual(len(asked), 4)
        self.assertIn("you said no to this before", asked[2])
        self.assertIn("you said no to this before", asked[3])

    def test_every_send_not_known_to_have_gone_is_weighed_none_stands_for_the_rest(self):
        # Codex round 42: an exact retry of A was weighed against A alone, and went past an unknown B
        asked = []
        with patch.object(m, "ask_user", lambda message, *a: asked.append(message) or ("task" if len(asked) == 1 else "once", None)):
            self.send("return", "A")
            m.end_guarded(self.box, None, error=m.ToolError("TIMEOUT", "no receipt"))
            a = self.journal_step()["step"]
            m.guard_step(
                self.box, "type", {"role": "entry", "name": "Send a message", "window": self.MAIL}, "B\n",
                {"resend_reason": "B is a different message to another person"})
            m.end_guarded(self.box, None, error=m.ToolError("TIMEOUT", "no receipt"))
            b = self.journal_step()["step"]
            m.guard_step(self.box, "type", {"role": "entry", "name": "Send a message", "window": self.MAIL}, "A\n",
                         {"resend_reason": "A did not arrive: the chat shows no A"})
        self.assertIn(a, asked[-1])
        self.assertIn(b, asked[-1])
        # one appearing while the question is open holds it
        journal = cu_step.Journal("ses_a")
        held = journal.uncertain_submissions(self.box_lineage(), "send")
        self.assertIsNotNone(journal.begin_if_current("x:1", "appsandbox", "type", {}, "sensitive", "send", "k", guarded=True,
                                                      prior=held[-1], held_by=(self.box_lineage(), "send"),
                                                      known=[s["step"] for s in held[:-1]], sandbox=self.box.id))

    def box_lineage(self):
        task, _ = m.task_of()
        return task.ancestors(self.box.id)

    def test_a_reported_payment_is_still_not_known_to_have_been_sent(self):
        # Codex round 42: the report made its input "sent", and the next question said so
        pay = {"role": "push button", "name": "Pay now", "window": self.MAIL}
        asked = []
        with patch.object(m, "ask_user", lambda message, *a: asked.append(message) or ("once", None)):
            m.guard_step(self.box, "click", pay, "", {})
            m.end_guarded(self.box, None, error=m.ToolError("TIMEOUT", "no receipt"))
            first = [s for s in cu_step.Journal("ses_a").steps() if s.get("kind") == "pay"][-1]["step"]
            m.update_task({"action": "confirm_delivered", "step": first, "detail": "the order page shows it", "view_id": self.view_after()})
            m.guard_step(self.box, "click", pay, "", {})
        self.assertIn("its input not confirmed sent; the agent reported it arrived", asked[-1])

    def test_the_same_button_in_another_sandbox_is_not_held(self):
        # Codex round 42: an unscoped key coupled independent sandboxes
        other = Box("sbx_guard004", "ses_a")
        m.SANDBOXES[other.id] = other
        other.parts = self.box.parts
        with patch.object(m, "ask_user", lambda *a: ("task", None)):
            self.send("button")
            m.end_guarded(self.box, None, error=m.ToolError("TIMEOUT", "no receipt"))
            self.send("button", box=other)

    def test_every_link_of_a_lineage_is_kept_and_a_resume_past_the_bound_is_refused_before_anything_opens(self):
        # Codex rounds 42-44: links let go or shortened past a sandbox left out what was done there (a reported input, a payment)
        task, _ = m.task_of()
        task.resumed("sbx_a", "sbx_b")
        task.resumed("sbx_b", "sbx_c")
        for i in range(300):
            task.checkpoint("step", detail=str(i))                  # the rolling checkpoints with the resumes in them go
        t = cu_step.Task("ses_a")
        self.assertEqual(t.ancestors("sbx_c"), ["sbx_c", "sbx_b", "sbx_a"])
        self.assertEqual(m.sandbox_lineage(t, "sbx_a")[-1], "sbx_c")
        for i in range(cu_step.Task.LINEAGE_MAX - 2):
            task.resumed(f"sbx_x{i}", f"sbx_y{i}")
        box = Box("sbx_lost0002", "ses_a")
        box.args = {"command": ["/usr/bin/gapp"], "gui": True, "title": "form"}
        box.width, box.height = 800, 600
        m.keep_resource(box, box.args)
        with patch.object(m, "open_sandbox", side_effect=AssertionError("nothing is opened")):
            with self.assertRaises(m.ToolError) as e:
                m.t_open({"resume": box.id})
        self.assertEqual(e.exception.code, "TASK_LINEAGE_FULL")
        self.assertIn("new session", e.exception.message if hasattr(e.exception, "message") else str(e.exception))
        self.assertEqual(len(cu_step.Task("ses_a").data["lineage"]), cu_step.Task.LINEAGE_MAX)

    def test_links_of_a_task_from_before_are_kept_before_its_checkpoints_roll_out(self):
        # Codex round 45: a task written by the released sandbox has its resume links only in its rolling checkpoints
        task, _ = m.task_of()
        def old(data):
            for key in ("lineage", "lineage_kept"):
                data.pop(key, None)
            data["checkpoints"] = [{"t": 1, "what": "resumed", "sandbox": "sbx_a", "replacement": "sbx_b"}]
        with cu_step.file_lock(task.lock_path):
            data = cu_step._read_json(task.path, None); old(data); cu_step._write_json(task.path, data)
        t = cu_step.Task("ses_a")
        t.resumed("sbx_b", "sbx_c")
        for i in range(300):
            t.checkpoint("step", detail=str(i))
        t = cu_step.Task("ses_a")
        self.assertEqual(t.ancestors("sbx_c"), ["sbx_c", "sbx_b", "sbx_a"])
        self.assertTrue(t.lineage_complete())

    def test_a_task_from_before_whose_checkpoints_may_have_rolled_out_weighs_every_sandbox(self):
        # Codex round 45: links already gone cannot be found again: every sandbox the task had counts, and no procedure
        task, journal = m.task_of()
        journal.begin("sbx_old:1", "appsandbox", "click", {}, "low", None, "k1", sandbox="sbx_old")
        with cu_step.file_lock(task.lock_path):
            data = cu_step._read_json(task.path, None)
            for key in ("lineage", "lineage_kept"):
                data.pop(key, None)
            data["checkpoints"] = [{"t": i, "what": "step"} for i in range(200)]
            cu_step._write_json(task.path, data)
        t = cu_step.Task("ses_a")
        self.assertFalse(t.lineage_complete())
        self.assertIn("sbx_old", t.ancestors("sbx_new"))

    def test_a_link_only_a_checkpoint_records_is_kept_and_stands_over_a_shortcut(self):
        # Codex round 46: a stop between the checkpoint and the link; an unreleased sandbox's link that skipped one
        task, _ = m.task_of()
        task.checkpoint("resumed", sandbox="sbx_a", replacement="sbx_b")     # as a stop after the checkpoint left it
        t = cu_step.Task("ses_a")
        t.resumed("sbx_b", "sbx_c")
        self.assertEqual(cu_step.Task("ses_a").ancestors("sbx_c"), ["sbx_c", "sbx_b", "sbx_a"])
        with cu_step.file_lock(task.lock_path):
            data = cu_step._read_json(task.path, None)
            data.pop("lineage_kept")
            data["lineage"] = {"sbx_c": "sbx_a"}                               # compacted past sbx_b
            data["checkpoints"] = [{"t": 1, "what": "resumed", "sandbox": "sbx_a", "replacement": "sbx_b"},
                                   {"t": 2, "what": "resumed", "sandbox": "sbx_b", "replacement": "sbx_c"}]
            cu_step._write_json(task.path, data)
        t = cu_step.Task("ses_a")
        self.assertEqual(t.ancestors("sbx_c")[:3], ["sbx_c", "sbx_b", "sbx_a"])
        self.assertEqual(m.sandbox_lineage(t, "sbx_a"), ["sbx_a", "sbx_b", "sbx_c"])
        self.assertTrue(t.lineage_complete())
        with cu_step.file_lock(task.lock_path):
            data = cu_step._read_json(task.path, None)
            data.pop("lineage_kept")
            data["lineage"] = {"sbx_c": "sbx_a"}
            data["checkpoints"] = []                                           # the real links gone
            cu_step._write_json(task.path, data)
        self.assertFalse(cu_step.Task("ses_a").lineage_complete())

    def test_the_bound_is_read_as_the_task_is_now(self):
        # Codex round 46: a task object read before another resume filled the lineage
        task, _ = m.task_of()
        stale = cu_step.Task("ses_a")
        for i in range(cu_step.Task.LINEAGE_MAX):
            task.resumed(f"sbx_x{i}", f"sbx_y{i}")
        self.assertFalse(stale.resumable())

    def test_a_reported_step_is_no_may_have_for_the_same_characters_elsewhere_and_the_summary_says_reported(self):
        # Codex round 43
        with patch.object(m, "ask_user", lambda *a: ("once", None)):
            m.guard_step(self.box, "type", self.UNREAD, "alpha", {})
            m.end_guarded(self.box, None, error=m.ToolError("TIMEOUT", "no receipt"))
            step = [s for s in cu_step.Journal("ses_a").steps() if s.get("kind") == "unread"][-1]["step"]
            m.update_task({"action": "confirm_delivered", "step": step, "detail": "it shows", "view_id": self.view_after()})
            m.guard_step(self.box, "type", self.UNREAD, "alpha", {})                  # not held as a resend
        last = cu_step.summary("ses_a")["last"]
        self.assertIn("reported", [s.get("settled") for s in last])

    def test_no_form_means_not_sent_and_says_why(self):
        with self.assertRaises(m.ToolError) as e:
            self.step("click", "Send")
        self.assertEqual(e.exception.code, "AUTH_UNAVAILABLE")
        self.assertFalse([s for s in cu_step.Journal("ses_a").steps() if s.get("dispatched") == "yes"])

    def test_allowing_for_the_task_covers_the_next_send_but_never_one_past_a_send_not_known_to_have_gone(self):
        sid, asked = self.step("click", "Send", answer=("task", None))
        self.assertEqual(len(asked), 1)
        m.end_guarded(self.box, error=m.ToolError("TIMEOUT", "no receipt"))       # its input may or may not have gone
        with self.assertRaises(m.ToolError) as e:
            self.step("click", "Send", answer=("task", None))       # the very same send again: a retry
        self.assertEqual(e.exception.code, "ALREADY_DISPATCHED")
        reason = "the Sent folder does not have it and the server reports it was not delivered"
        with self.assertRaises(m.ToolError) as e:
            self.step("click", "Send", answer=("no", None), resend_reason=reason)
        self.assertEqual(e.exception.code, "ALREADY_DISPATCHED")
        resent, asked = self.step("click", "Send", answer=("once", None), resend_reason=reason)
        self.assertEqual(len(asked), 1)
        self.assertNotEqual(resent, sid)

    def test_an_uncertain_submission_also_blocks_a_blind_retry(self):
        sid, _ = self.step("click", "Place order", answer=("once", None))
        failed = m.ToolError("TIMEOUT", "no answer")
        failed.receipt = {"phase": "DURING_INPUT", "input_dispatched": "UNKNOWN"}
        m.end_guarded(self.box, error=failed)
        with self.assertRaises(m.ToolError) as e:
            self.step("click", "Place order", answer=("once", None))
        self.assertEqual(e.exception.code, "ALREADY_DISPATCHED")

    def test_missing_receipt_after_begin_is_uncertain(self):
        self.step("click", "Send", answer=("once", None))
        m.end_guarded(self.box, error=m.ToolError("TIMEOUT", "did the request arrive?"))
        self.assertEqual(cu_step.Journal("ses_a").steps()[-1]["dispatched"], "unknown")
        with self.assertRaises(m.ToolError) as e:
            self.step("click", "Send", answer=("once", None))
        self.assertEqual(e.exception.code, "ALREADY_DISPATCHED")

    def test_concurrent_guard_reserves_only_one_submission(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        journal = cu_step.Journal("ses_a")
        barrier = Barrier(2)

        def reserve(i):
            barrier.wait(timeout=2)
            return journal.begin_if_current(str(i), "appsandbox", "click", {}, "sensitive", "send", "same",
                                            guarded=True, prior=None)

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(reserve, range(2)))
        self.assertEqual(sum(result is None for result in results), 1)
        self.assertEqual(len(journal.steps()), 1)

    def test_an_input_that_was_not_sent_is_journaled_as_not_sent(self):
        self.step("click", "Submit", role="push button", answer=("once", None))
        m.end_guarded(self.box, [{"type": "text", "text": json.dumps({"performed": False, "status": "NOT_SENT_OUTSIDE_THE_IMAGE"})}])
        self.assertEqual(cu_step.Journal("ses_a").steps()[-1]["dispatched"], "no")
        self.step("click", "Submit", role="push button", answer=("once", None))   # so a later real try is not "a duplicate"

    def test_typing_a_password_is_sensitive(self):
        with self.assertRaises(m.ToolError) as e:
            self.step("type", "Password", role="password text", typed="hunter2")
        self.assertEqual(e.exception.code, "AUTH_UNAVAILABLE")


class Resume(Base):
    def test_a_lost_sandbox_is_named_with_how_to_resume_it(self):
        box = Box("sbx_lost0001", "ses_a")
        box.args = {"command": ["/usr/bin/gapp", "--scenario", "form"], "gui": True, "title": "form"}
        box.width, box.height = 800, 600
        m.keep_resource(box, box.args)
        with self.assertRaises(m.ToolError) as e:
            m.get({"sandbox_id": box.id})                          # this server never had it (it restarted)
        self.assertEqual(e.exception.code, "SANDBOX_LOST")
        self.assertIn("resume", e.exception.action)
        again = m.resume_args({"resume": box.id})
        self.assertEqual(again["command"], ["/usr/bin/gapp", "--scenario", "form"])
        with patch.object(m, "open_sandbox", side_effect=m.ToolError("APP_EXITED", "startup failed")):
            for _ in range(2):
                with self.assertRaises(m.ToolError) as e:
                    m.t_open({"resume": box.id})
                self.assertEqual(e.exception.code, "APP_EXITED")
                self.assertIn(box.id, cu_step.Task("ses_a").data["resources"])
            with self.assertRaises(m.ToolError) as e:
                m.t_open({"resume": box.id})
            self.assertEqual(e.exception.code, "RESUME_LIMIT")

    def test_configure_checkpoint_cancel_and_reopen_are_persisted(self):
        m.t_task({"action": "configure", "goal": "Fill form", "done_when": "Confirmation number appears"})
        m.t_task({"action": "checkpoint", "detail": "Entered the form fields"})
        m.t_task({"action": "cancelled", "detail": "Stopped by caller"})
        task = cu_step.Task("ses_a")
        self.assertEqual(task.data["goal"], "Fill form")
        self.assertEqual(task.data["done_when"], "Confirmation number appears")
        self.assertEqual(task.data["state"], "cancelled")
        with self.assertRaises(m.ToolError) as e:
            m.guard_step(Box(), "click")
        self.assertEqual(e.exception.code, "TASK_CLOSED")
        m.t_task({"action": "configure", "goal": "New form", "done_when": "Confirmation appears"})
        self.assertEqual(cu_step.Task("ses_a").data["state"], "running")


class TaskCompletion(Base):
    def setUp(self):
        super().setUp()
        self.box = Box(owner="ses_a")
        m.SANDBOXES[self.box.id] = self.box
        self.condition = {"sandbox_id": self.box.id, "role": "label", "name": "Saved", "state": "visible"}

    def task(self, action, **arguments):
        return json.loads(m.t_task({"action": action, **arguments})[0]["text"])

    def configure(self):
        return self.task("configure", goal="Save the changes", done_when="Saved label appears", native_condition=self.condition)

    def input_step(self, box=None):
        journal = cu_step.Journal("ses_a")
        step_id = f"step-{len(journal.steps())}"
        journal.begin(step_id, "appsandbox", "click", {}, "low", "edit", "test", sandbox=box or self.box.id)
        journal.end(step_id, "yes", "unknown")
        journal.measured(step_id, conditions={"native": "absent"}, screen="changed")

    def test_free_text_is_pending_and_old_done_is_explicitly_unverified(self):
        got = self.task("done", detail="all done")
        self.assertEqual((got["state"], got["completion_verification"]["status"]), ("running", "pending_verification"))
        self.assertEqual(self.task("status")["completion_verification"], got["completion_verification"])
        cu_step.Task("ses_a").update(lambda d: d.update(state="done", completion_verification=None))
        self.assertEqual(self.task("status")["completion_verification"]["status"], "unverified_legacy")

    def test_target_transition_requires_this_sandbox_input_and_keeps_a_hashed_receipt(self):
        before = parts_of(part("", "label", "Ready", (1, 1, 40, 20)))
        after = parts_of(part("", "label", "Saved", (1, 1, 40, 20)))
        with patch.object(m, "read_parts", side_effect=[before, after, after]):
            self.configure()
            self.input_step("sbx_wrong")
            self.assertEqual(self.task("done", detail="saved")["state"], "running")
            self.input_step()
            end = self.task("done", detail="saved")
        self.assertEqual(end["state"], "done")
        receipt = end["completion_verification"]
        with open(receipt["evidence"], "rb") as stream:
            self.assertEqual(m.hashlib.sha256(stream.read()).hexdigest(), receipt["sha256"])
        self.assertEqual(self.task("done", detail="again")["completion_verification"], receipt)
        self.assertEqual([r["what"] for r in end["checkpoints"]], ["verification_pending", "done"])

    def test_already_present_partial_ambiguous_and_foreign_conditions_never_verify(self):
        row = part("", "label", "Saved", (1, 1, 40, 20))
        for before in [parts_of(row.copy()), dict(parts_of(), partial=True), parts_of(row.copy(), row.copy())]:
            with patch.object(m, "read_parts", side_effect=[before, parts_of(row.copy())]):
                self.configure()
                self.input_step()
                self.assertEqual(self.task("done", detail="saved")["state"], "running")
                self.task("cancelled", detail="complete this iteration")
        m.CALL.session = "ses_foreign"
        m.PARENTS["ses_foreign"] = None
        with self.assertRaises(m.ToolError) as denied:
            self.configure()
        self.assertEqual(denied.exception.code, "NOT_YOUR_SANDBOX")


class Steps(unittest.TestCase):
    def test_risk_words(self):
        self.assertEqual(cu_step.risk("click", "Send", "push button")[0], "sensitive")
        self.assertEqual(cu_step.risk("click", "Cancel", "push button")[0], "low")
        self.assertEqual(cu_step.risk("click", "Delete", "push button")[0], "sensitive")
        self.assertEqual(cu_step.risk("click", "Next", "push button")[0], "commit")    # a wizard page: look after it
        self.assertEqual(cu_step.risk("click", "Bold", "toggle button")[0], "low")
        self.assertEqual(cu_step.risk("type", "Password", "password text", "", "x"), ("sensitive", "login"))
        self.assertEqual(cu_step.risk("key", "", "push button", "Send", "Return Escape"), ("sensitive", "send"))
        self.assertEqual(cu_step.risk("key", "File", "list item", "", "shift+Delete"), ("sensitive", "delete"))

    def test_openers_are_not_sends(self):
        # 2026-12-07 bench: a toolbar "Share JSON" asked the user as if it sent something; share/reply/forward open a dialog
        for name in ("Share JSON", "Reply", "Forward", "分享"):
            self.assertNotEqual(cu_step.risk("click", name, "push button")[0], "sensitive", name)
        self.assertEqual(cu_step.risk("click", "Send", "push button", "Share with", "")[0], "sensitive")

    def test_classify_is_bounded(self):
        for code in ("PART_GONE", "TIMEOUT", "SANDBOX_LOST", "AUTH_DECLINED", "ALREADY_DISPATCHED"):
            self.assertLessEqual(cu_step.classify(code)["retries_allowed"], 3, code)
        self.assertEqual(cu_step.classify("AUTH_DECLINED")["retries_allowed"], 0)
        self.assertEqual(cu_step.classify("ALREADY_DISPATCHED")["kind"], "uncertain")


if __name__ == "__main__":
    unittest.main()


class Unchanged(Base):
    def test_words_instead_of_a_picture_only_for_a_view_the_caller_says_it_holds(self):
        from PIL import Image
        box = Box("sbx_same0001", "ses_a")
        box.views = {}
        image = Image.new("RGB", (64, 48), "white")
        box.capture = lambda: image.copy()
        box.geometry = lambda: (64, 48)
        box.windows = lambda: []
        m.SANDBOXES[box.id] = box
        with patch.object(m, "settle", lambda *a, **k: None), patch.object(m, "read_parts", lambda *a, **k: None), \
                patch.object(m, "see", lambda b, detail=False: image.copy()):
            first = m.t_screenshot({"sandbox_id": box.id})
            view = json.loads(first[0]["text"])["image"]["view_id"]
            again = m.t_screenshot({"sandbox_id": box.id})              # asked plainly: always a picture
            self.assertTrue(any(c.get("type") == "image" for c in again))
            self.assertEqual(json.loads(again[0]["text"]).get("unchanged_since"), view)
            held = m.t_screenshot({"sandbox_id": box.id, "if_changed_since": view})
            self.assertFalse(any(c.get("type") == "image" for c in held))
            self.assertIn("unchanged", json.loads(held[0]["text"]))


class BigContainers(unittest.TestCase):
    """2026-12-08: a 2000-link page cost 2-5 s per look (every child read); only the children on the screen are walked."""
    def test_only_children_on_the_screen_and_a_few_past_it(self):
        import parts
        from types import SimpleNamespace as NS
        reads = []

        class Child:
            def __init__(self, j):
                self.j = j

            def get_extents(self, _):
                reads.append(self.j)
                return NS(x=0, y=self.j * 20 - 4000, width=100, height=18)   # rows 0..199 are above the screen

        class Node:
            def get_child_at_index(self, j):
                return Child(j)
        got = parts.visible_children(Node(), 2000, (1200, 800))
        self.assertEqual(got[0], 200)                                        # row 199 ends at y -2: above the screen
        self.assertTrue(all(j * 20 - 4000 < 800 + 3 * 20 for j in got))
        self.assertLess(len(reads), 120)                                     # not 2000
        self.assertEqual(parts.visible_children(Node(), 10, (1200, 800)), list(range(10)))


class AppExited(Base):
    def test_an_input_into_a_sandbox_whose_program_is_gone_says_how_to_resume(self):
        from unittest.mock import Mock
        box = Box("sbx_dead0001", "ses_a")
        box.app = Mock(); box.app.poll.return_value = -9
        with self.assertRaises(m.ToolError) as e:
            m.require_app(box)
        self.assertEqual(e.exception.code, "APP_EXITED")
        self.assertIn('resume: "sbx_dead0001"', e.exception.action)
        reply = m.result_error(e.exception)
        self.assertIn('resume: "sbx_dead0001"', json.loads(reply["content"][0]["text"])["next_action"])
        box.app.poll.return_value = None
        m.require_app(box)                                   # running: nothing to say
        box.app.poll.return_value = 0
        box.windows = lambda: [{"window": 1}]
        m.require_app(box)                                   # a launcher that exited 0 and left its window: fine
