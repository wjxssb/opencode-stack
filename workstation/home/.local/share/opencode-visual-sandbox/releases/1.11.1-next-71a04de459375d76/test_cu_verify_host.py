"""cu-verify/1 on a real GTK 3 program in a real sandbox (run in the bench jail: private X, private AT-SPI bus,
OPENCODE_CU_STATE under /tmp): step levels from the host's measurements, expect_state read back on the sandbox's bus, the
repeated-no-effect refusal, and a task done_condition (file + OCR) verified, while pixels alone stay pending."""
import json
import types
import os
import sys
import tempfile
import time
import unittest

import test_steps_host as base

APP = r'''
import sys, gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk
out = sys.argv[1]
w = Gtk.Window(title="Report")
w.set_default_size(700, 500)
w.move(0, 0)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
box.set_border_width(30)
bold = Gtk.CheckButton(label="Bold")
save = Gtk.Button(label="Save report")
status = Gtk.Label()
status.set_markup("<span font='28'>Status: idle</span>")
def saved(_):
    with open(out, "w") as f:
        f.write("report saved\n")
    status.set_markup("<span font='28'>Status: saved</span>")
save.connect("clicked", saved)
for x in (bold, save, status):
    box.pack_start(x, False, False, 0)
box.pack_start(Gtk.Label(label=""), True, True, 0)       # empty space: a click there does nothing
w.add(box)
w.connect("destroy", Gtk.main_quit)
w.show_all()
Gtk.main()
'''


class VerifyHost(base.StepsHost):
    def command(self):
        d = tempfile.mkdtemp()
        self.out = os.path.join(d, "report.txt")
        script = os.path.join(d, "report_app.py")
        with open(script, "w") as f:
            f.write(APP)
        return [sys.executable, script, self.out]

    # the inherited Chromium-page tests are test_steps_host's own; here only this program's
    test_a_click_recorded_by_the_sandbox_and_the_agent_screen_under_one_step = None
    test_a_click_into_a_text_field_whose_only_effect_is_its_caret_is_no_miss = None
    test_parts_of_an_ordinary_app_are_never_judged_unlocated = None
    test_a_click_beside_the_button_is_answered_with_the_click_that_hits_it = None

    def setUp(self):
        super().setUp()
        session = "ses_cuverify" + self._testMethodName[5:17]     # a task of its own per test
        self.m.CALL.session = session
        self.box.owner = session                    # opened before the session was set: hand it to the test's session
        self.m.CALL.traceparent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"

    def look(self):
        shot = json.loads(self.m.t_screenshot({"sandbox_id": self.box.id})[0]["text"])
        parts = self.m.read_parts(self.box, "aim")["items"]
        return shot["image"], parts

    def part(self, parts, role, name):
        return next(p for p in parts if p["role"] == role and p["name"] == name)

    def click(self, **args):
        return json.loads(self.m.run_tool("sandbox_click", {"sandbox_id": self.box.id, **args}, self.box)[0]["text"])["step"]

    def to_image(self, image, x, y):
        w, h = self.box.geometry()
        return round(x * image["width"] / w), round(y * image["height"] / h)

    def test_levels_expect_state_and_repeat_refusal(self):
        image, parts = self.look()
        bold = self.part(parts, "check box", "Bold")
        # aimed through accessibility, read back through accessibility: the expected state, not independent
        step = self.click(name="Bold", expect_state={"role": "check box", "name": "Bold", "state": "checked"},
                          intent="turn bold on", expect="Bold is ticked")
        print("by name:", json.dumps(step.get("verification")))
        self.assertEqual(step["verification"]["level"], "expected_state")
        # aimed by pixels: unticks it, so "checked" is observed false
        image, parts = self.look()
        x, y = self.to_image(image, bold["box"][0] + 10, bold["box"][1] + bold["box"][3] // 2)
        step = self.click(view_id=image["view_id"], x=x, y=y, expect_state={"role": "check box", "name": "Bold", "state": "checked"})
        print("by pixels, unticked:", json.dumps(step.get("verification")))
        self.assertEqual(step["verification"]["level"], "failed")
        # by pixels again: ticked, and read back through another source than the aim
        image, parts = self.look()
        step = self.click(view_id=image["view_id"], x=x, y=y, expect_state={"role": "check box", "name": "Bold", "state": "checked"})
        print("by pixels, ticked:", json.dumps(step.get("verification")))
        self.assertEqual(step["verification"]["level"], "independently_verified")
        # empty space: the first click may move the focus away (a real change); after that the same click changes
        # nothing, and once two of them in a row changed nothing the next identical one is not sent
        levels, refused = [], None
        for i in range(5):
            image, _ = self.look()
            ex, ey = self.to_image(image, 350, 430)               # the window's own empty lower part, the very same point
            try:
                step = self.click(view_id=image["view_id"], x=ex, y=ey)
            except self.m.ToolError as err:
                refused = err
                break
            levels.append((step["verification"]["level"], step.get("changed")))
        print("empty:", json.dumps(levels))
        self.assertIsNotNone(refused, levels)
        self.assertEqual(refused.code, "REPEATED_NO_EFFECT")
        self.assertIs(refused.receipt["input_dispatched"], False)
        self.assertEqual([lv for lv, _ in levels[-2:]], ["sent", "sent"])
        self.assertLessEqual(len(levels), 3, "refused right after two no-effect clicks (the first may move the focus)")
        caught = types.SimpleNamespace(exception=refused)
        print("third:", caught.exception.code)

    def test_done_needs_a_file_and_text_not_pixels_alone(self):
        image, parts = self.look()
        status = next(p for p in parts if p["role"] == "label" and p["name"].startswith("Status"))
        w, _ = self.box.geometry()
        region = {"x": 0, "y": max(0, status["box"][1] - 6), "width": w, "height": status["box"][3] + 12}    # the whole row
        task = lambda **a: json.loads(self.m.t_task(a)[0]["text"])
        # pixels alone: the status line will change, but that is no verified result
        task(action="configure", goal="save the report (pixels only)", done_when="the status line changes",
             done_condition=[{"kind": "roi", "sandbox_id": self.box.id, "region": region}])
        self.click(name="Save report", intent="save", expect="status says saved")
        got = task(action="done", detail="saved, the status line changed")
        print("pixels only:", json.dumps(got.get("completion_verification", {}).get("reason")))
        self.assertEqual(got["completion_verification"]["status"], "pending_verification")
        self.assertEqual(got["completion_verification"]["reason"], "pixels_only")
        # a new goal: the saved file (read back) and the words on screen (OCR)
        os.remove(self.out)
        task(action="configure", goal="Save the report to a file", done_when="the file exists and the status says saved",
             done_condition=[{"kind": "file", "sandbox_id": self.box.id, "path": self.out, "state": "contains", "text": "report saved"},
                             {"kind": "text", "sandbox_id": self.box.id, "region": region, "words": "Status: saved"}])
        self.click(name="Save report", intent="save", expect="status says saved")
        time.sleep(0.5)
        got = task(action="done", detail="saved the report")
        cv = got["completion_verification"]
        print("file + ocr:", json.dumps({k: cv.get(k) for k in ("status", "reason", "families")}),
              json.dumps(got.get("procedure_offer")))
        # the status line read "saved" before this goal too: the OCR condition has no initial difference, so done waits
        self.assertEqual(cv["status"], "pending_verification")
        self.assertEqual([c["status"] for c in cv["constraints"]], ["met", "no_initial_difference"])

    def test_done_verified_with_file_and_ocr(self):
        image, parts = self.look()
        status = next(p for p in parts if p["role"] == "label" and p["name"].startswith("Status"))
        # the label's whole row: "Status: saved" is centred and wider than "Status: idle", so it starts further left
        w, _ = self.box.geometry()
        region = {"x": 0, "y": max(0, status["box"][1] - 6), "width": w, "height": status["box"][3] + 12}
        task = lambda **a: json.loads(self.m.t_task(a)[0]["text"])
        task(action="configure", goal="Save the report to a file", done_when="the file exists and the status says saved",
             done_condition=[{"kind": "file", "sandbox_id": self.box.id, "path": self.out, "state": "contains", "text": "report saved"},
                             {"kind": "text", "sandbox_id": self.box.id, "region": region, "words": "Status: saved"}])
        lookup = (self.m.CALL.procedure or {}).get("opencode.cu.procedure_lookup.v1")
        self.assertTrue(lookup and lookup["goal"] and lookup["app"]["fingerprint"])
        self.click(name="Save report", intent="save", expect="status says saved")
        time.sleep(0.5)
        self.m.CALL.procedure = None
        got = task(action="done", detail="saved the report")
        cv = got["completion_verification"]
        print("file + ocr:", json.dumps({k: cv.get(k) for k in ("status", "reason", "families")}),
              json.dumps(got.get("procedure_offer")))
        crop = self.m._crop(self.box.capture(), region)
        print("ocr row:", region, [r[:80] for r in self.m.ocr_reads(crop)])
        if os.environ.get("EVIDENCE_DIR"):
            crop.save(os.path.join(os.environ["EVIDENCE_DIR"], "ocr-row.png"))
        self.assertEqual(cv["status"], "verified", cv)
        self.assertEqual(cv["families"], ["file_output", "pixels"])
        self.assertEqual(got["state"], "done")
        record = (self.m.CALL.procedure or {}).get("opencode.cu.procedure.v1")
        self.assertTrue(got["procedure_offer"]["offered"], got["procedure_offer"])
        self.assertEqual([s["semantic_class"] for s in record["steps"]], ["file.save"])
        self.assertNotIn("Save report", json.dumps(record))
        evidence = os.environ.get("EVIDENCE_DIR")
        if evidence:
            with open(os.path.join(evidence, "procedure-v1.json"), "w") as f:
                json.dump({"completion": cv, "procedure": record, "lookup": lookup}, f, indent=1, default=str)


if __name__ == "__main__":
    unittest.main()
