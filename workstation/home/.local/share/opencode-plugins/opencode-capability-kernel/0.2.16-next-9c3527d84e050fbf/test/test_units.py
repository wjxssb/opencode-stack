"""Unit tests: store integrity, manifest/tier rules, schema validation, Kdenlive project invariants, QA helpers."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "capabilities/kdenlive"))
os.environ.setdefault("OPENCODE_CAP_ROOT", tempfile.mkdtemp(prefix="capctl-unit-"))

from capkit import capctl, imageqa  # noqa: E402
from capkit.mcp_stdio import ToolError, validate  # noqa: E402
from capkit.store import CAS, Idempotency, Ledger, atomic_write_json, read_json, sha256_bytes  # noqa: E402
import project as P  # noqa: E402


class Store(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())

    def test_atomic_json_roundtrip(self):
        atomic_write_json(self.d / "a.json", {"x": "中文"})
        self.assertEqual(read_json(self.d / "a.json"), {"x": "中文"})
        self.assertEqual([p.name for p in self.d.iterdir()], ["a.json"])  # no temp files left

    def test_cas_detects_corruption(self):
        src = self.d / "f.bin"
        src.write_bytes(b"hello")
        cas = CAS(self.d / "cas")
        h = cas.put_file(src)
        cas.get_to(h, self.d / "out.bin")
        self.assertEqual((self.d / "out.bin").read_bytes(), b"hello")
        p = cas.path(h)
        p.chmod(0o600)
        p.write_bytes(b"tampered")
        with self.assertRaises(IOError):
            cas.get_to(h, self.d / "out2.bin")

    def test_a_line_left_half_written_is_no_record_and_stops_nobody(self):
        led = Ledger(self.d / "torn.jsonl")
        led.append({"op": "a"})
        whole = led.path.read_bytes()
        for torn in (b'{"op": "b", "pre', b'{"op": "b"', b"\x00\x00\x00"):
            led.path.write_bytes(whole + torn)
            self.assertEqual([r["op"] for r in led.read()], ["a"])
            led.append({"op": "c"})
            self.assertEqual([r["op"] for r in led.read()], ["a", "c"])
            self.assertTrue(led.verify()["ok"], led.verify())
            self.assertIn(torn, (self.d / "torn.jsonl.torn").read_bytes())
        led.path.write_bytes(led.path.read_bytes()[:-1])  # only the end of the line is missing: no record either (sixth review, finding 2)
        self.assertEqual([r["op"] for r in led.read()], ["a"], "the reader goes by whole lines, as recovery does")
        led.append({"op": "d"})
        self.assertEqual([r["op"] for r in led.read()], ["a", "d"])
        self.assertTrue(led.verify()["ok"])

    def test_ledger_chain_detects_edit(self):
        led = Ledger(self.d / "l.jsonl")
        for i in range(5):
            led.append({"i": i})
        self.assertEqual(led.verify()["records"], 5)
        self.assertTrue(led.verify()["ok"])
        lines = (self.d / "l.jsonl").read_text().splitlines()
        lines[2] = lines[2].replace('"i":2', '"i":9')
        (self.d / "l.jsonl").write_text("\n".join(lines) + "\n")
        v = led.verify()
        self.assertFalse(v["ok"])
        self.assertEqual(v["broken_at"], 3)

    def test_idempotency(self):
        idem = Idempotency(self.d / "idem")
        self.assertEqual(idem.begin("k1", "t", "a", rev=2), ("run", None))
        v, rec = idem.begin("k1", "t", "a")
        self.assertEqual((v, rec["state"]), ("in_progress", "RUNNING"))  # a retry while this live process still runs it
        idem.finish("k1", {"rev": 3})
        v, rec = idem.begin("k1", "t", "a")
        self.assertEqual((v, rec["result"], rec["rev"]), ("replay", {"rev": 3}, 2))
        self.assertEqual(idem.begin("k1", "t", "other")[0], "reused")   # same key, other arguments: never the first result
        self.assertEqual(idem.begin("k1", "u", "a")[0], "reused")       # same key, other tool
        self.assertEqual(idem.begin(None, "t", "a"), ("run", None))
        # a RUNNING record of a dead process is stale; take_over makes it this process's run
        (self.d / "idem" / (sha256_bytes(b"k2")[:32] + ".json")).write_text(json.dumps(
            {"key": "k2", "tool": "t", "args": "a", "state": "RUNNING", "pid": 999999, "rev": 5}))
        v, rec = idem.begin("k2", "t", "a")
        self.assertEqual((v, rec["rev"]), ("stale", 5))
        idem.take_over("k2", "t", "a", rev=5)
        self.assertEqual(idem.begin("k2", "t", "a")[0], "in_progress")
        idem.fail("k2", {"code": "X"})
        self.assertEqual(idem.begin("k2", "t", "a")[0], "run")         # a failed attempt was rolled back: run again


class Manifest(unittest.TestCase):
    def manifest(self, **kw):
        m = {"schema": "opencode.capability/v1", "id": "audio-synth", "version": "0.1.0", "description": "d",
             "runtime": {"command": ["python3", "-B", "server.py"]}, "tools": [{"name": "music_bed", "summary": "s"}],
             "permissions": {"profile": "generated", "roots": [capctl.home("~/opencode/work/x")]},
             "tests": {"smoke": [{"tool": "music_bed", "arguments": {}}]}}
        m.update(kw)
        return m

    def test_valid(self):
        d = Path(tempfile.mkdtemp())
        (d / "server.py").write_text("")
        self.assertEqual(capctl.validate_manifest(self.manifest(), d), [])

    def test_rejects(self):
        d = Path(tempfile.mkdtemp())
        (d / "server.py").write_text("")
        errs = capctl.validate_manifest(self.manifest(id="Bad_ID", tools=[{"name": "x"}], tests={}, permissions={"shell": True}), d)
        joined = " ".join(errs)
        for want in ("id:", "tools:", "tests.smoke", "unknown permission shell"):
            self.assertIn(want, joined)

    def test_tier(self):
        self.assertEqual(capctl.tier(self.manifest(permissions={"profile": "generated", "roots": [str(capctl.ROOT / "work/audio-synth")]}))["tier"], "auto")
        self.assertEqual(capctl.tier(self.manifest())["escalations"], ["roots:" + capctl.home("~/opencode/work/x")])  # everybody's work, not its own
        self.assertEqual(capctl.tier(self.manifest(), first=True)["tier"], "auto")
        esc = capctl.tier(self.manifest(permissions={"network": True, "roots": ["/etc"]}))
        self.assertEqual(esc["tier"], "escalated")
        self.assertIn("network", esc["escalations"])
        self.assertTrue(any(e.startswith("roots:") for e in esc["escalations"]))
        media = capctl.tier(self.manifest(permissions={"profile": "media", "roots": []}))
        self.assertIn("profile:media", media["escalations"])  # generated code cannot pick the media profile on its own

    def test_check_expect(self):
        res = {"isError": False, "content": [{"type": "text", "text": "ok 12"}], "structuredContent": {"a": {"b": 5}}}
        self.assertEqual(capctl.check_expect(res, {"isError": False, "text_contains": ["ok"], "structured": {"a.b": {"min": 1, "max": 9}}}), [])
        self.assertTrue(capctl.check_expect(res, {"structured": {"a.b": {"min": 6}}}))


class BuildFromReadOnlySource(unittest.TestCase):
    def test_build_from_immutable_release_and_after_a_failed_build(self):
        src = Path(tempfile.mkdtemp()) / "cap"
        src.mkdir()
        (src / "server.py").write_text("import json\n")
        m = Manifest().manifest(id="ro-test")
        (src / "capability.json").write_text(json.dumps(m))
        for p in (src / "server.py", src / "capability.json", src):
            p.chmod(0o555 if p.is_dir() else 0o444)
        ns = lambda **k: type("A", (), {"id": None, "source": None, "version": None, "first_party": False, **k})()
        capctl.cmd_register(ns(source=str(src)))
        out = capctl.cmd_build(ns(id="ro-test"))
        self.assertTrue(out["ok"], out)
        pkg = Path(out["dir"])
        self.assertTrue((pkg / capctl.RUNTIME_DIR / "capkit" / "mcp_stdio.py").is_file())
        self.assertFalse(os.access(pkg / "server.py", os.W_OK))
        # a half-finished build leaves a read-only .tmp behind: the next build must still work
        tmp = pkg.with_name(pkg.name + ".tmp")
        tmp.mkdir()
        (tmp / "f").write_text("x")
        (tmp / "f").chmod(0o444)
        tmp.chmod(0o555)
        capctl.force_rmtree(tmp)
        self.assertFalse(tmp.exists())


class FrozenDetection(unittest.TestCase):
    def test_slow_pan_is_motion_static_is_frozen(self):
        import subprocess
        from capkit import mediaqa
        d = Path(tempfile.mkdtemp())
        src = "testsrc2=size=3840x1080:rate=30"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", src, "-vf", "crop=1920:1080:x='t*60':y=0,format=yuv420p",
                        "-t", "4", "-c:v", "libx264", "-preset", "ultrafast", str(d / "pan.mp4")], check=True)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=gray:s=1920x1080:r=30", "-t", "4",
                        "-c:v", "libx264", "-preset", "ultrafast", str(d / "still.mp4")], check=True)
        self.assertEqual(mediaqa.analyze_video(str(d / "pan.mp4"), 30.0)["frozen_spans"], [])
        self.assertTrue(mediaqa.analyze_video(str(d / "still.mp4"), 30.0)["frozen_spans"])


class DocEngineRevisions(unittest.TestCase):
    def test_edit_after_undo_keeps_its_revision_file(self):
        """2026-11-08: undo → edit → undo said 'no revision 3': the new revision's file was deleted with the redo branch."""
        import threading
        from capkit.docengine import Adapter, DocEngine
        from capkit.mcp_stdio import CallContext

        class Mem(Adapter):
            ext = "json"
            state = {"layers": []}
            def save_revision(self, doc, path): Path(path).write_text(json.dumps(self.state))
            def load_revision(self, doc, path): self.state = json.loads(Path(path).read_text())
            def fingerprint(self, doc): return json.dumps(self.state)
            def is_open(self, doc): return True
            def control_mode(self, doc): return {"mode": "agent"}
            def recover(self, doc): pass

        ad = Mem()
        eng = DocEngine(Path(tempfile.mkdtemp()), ad, version="t", capability="t")
        ctx = CallContext("t", 1, {}, threading.Event(), lambda *a, **k: None)
        eng.register("d", native=None, mode="file", session="s", ctx=ctx, origin="create")

        def add(name):
            def apply():
                ad.state = {"layers": ad.state["layers"] + [name]}
                return {}
            return eng.mutate("d", "layer_add", {"name": name}, ctx, apply)
        add("red")
        add("orange")             # rev 2
        eng.step("d", -1, ctx)    # back to rev 1
        add("amber")              # rev 2 again, replacing orange
        add("green")              # rev 3
        eng.step("d", -1, ctx)    # rev 2 must exist (it did not)
        self.assertEqual(ad.state["layers"], ["red", "amber"])
        m = eng.meta("d")
        for k in m["rev_sha256"]:
            self.assertTrue(eng.rev_path("d", int(k)).exists(), f"revision {k} listed but its file is gone")
        eng.step("d", 1, ctx)
        self.assertEqual(ad.state["layers"], ["red", "amber", "green"])

    def test_one_file_one_document(self):
        import threading
        from capkit.docengine import Adapter, DocEngine
        from capkit.mcp_stdio import CallContext, ToolError

        class Mem(Adapter):
            ext = "json"
            def save_revision(self, doc, path): Path(path).write_text("{}")
            def fingerprint(self, doc): return "x"
        eng = DocEngine(Path(tempfile.mkdtemp()), Mem(), version="t", capability="t")
        ctx = CallContext("t", 1, {}, threading.Event(), lambda *a, **k: None)
        f = Path(tempfile.mkdtemp()) / "p.kdenlive"
        f.write_text("x")
        eng.register("demo", native=str(f), mode="file", session="s", ctx=ctx, origin="open")
        with self.assertRaises(ToolError) as e:
            eng.register("demo2", native=str(f), mode="file", session="s", ctx=ctx, origin="open")
        self.assertEqual(e.exception.code, "DOC_ALREADY_MANAGED")
        self.assertIn("'demo'", e.exception.message)

    def test_pruned_revisions_leave_the_meta(self):
        import threading
        from capkit.docengine import Adapter, DocEngine
        from capkit.mcp_stdio import CallContext, ToolError

        class Mem(Adapter):
            ext = "json"
            state = {"n": 0}
            def save_revision(self, doc, path): Path(path).write_text(json.dumps(self.state))
            def load_revision(self, doc, path): self.state = json.loads(Path(path).read_text())
            def fingerprint(self, doc): return json.dumps(self.state)
            def is_open(self, doc): return True
            def control_mode(self, doc): return {"mode": "agent"}
            def recover(self, doc): pass
        ad = Mem()
        eng = DocEngine(Path(tempfile.mkdtemp()), ad, version="t", capability="t", keep_revisions=5)
        ctx = CallContext("t", 1, {}, threading.Event(), lambda *a, **k: None)
        eng.register("d", native=None, mode="file", session="s", ctx=ctx, origin="create")
        for i in range(12):
            def apply(i=i):
                ad.state = {"n": i + 1}
                return {}
            eng.mutate("d", "set", {"i": i}, ctx, apply)
        m = eng.meta("d")
        for k in m["rev_sha256"]:
            self.assertTrue(eng.rev_path("d", int(k)).exists(), k)
        self.assertEqual(sorted(int(k) for k in m["rev_sha256"]), [0, 8, 9, 10, 11, 12])
        for _ in range(4):
            eng.step("d", -1, ctx)
        with self.assertRaises(ToolError) as e:
            eng.step("d", -1, ctx)
        self.assertIn("pruned", e.exception.message)


class LongResults(unittest.TestCase):
    def test_long_result_says_truncated_and_saves_full(self):
        from capkit import mcp_stdio
        d = Path(tempfile.mkdtemp())
        os.environ["OPENCODE_CAP_STATE"] = str(d)
        out = {"layers": [{"name": f"n{i}", "box": [i, i, 10, 10]} for i in range(2000)]}
        t = mcp_stdio.result_text("image_layers_list", out)
        self.assertIn("TRUNCATED", t)
        f = Path(t.rsplit("full result is in ", 1)[1].split(" (")[0])
        self.assertEqual(json.loads(f.read_text()), out)
        self.assertEqual(mcp_stdio.result_text("x", {"a": 1}), '{"a": 1}')


class InlineImages(unittest.TestCase):
    def test_budget_downscales_and_drops(self):
        import io
        from PIL import Image
        from capkit.mcp_stdio import inline_budget, INLINE_MAX_SIDE, INLINE_MAX_PIXELS
        buf = io.BytesIO()
        Image.new("RGB", (1920, 1080), (10, 20, 30)).save(buf, "PNG")
        imgs, notes = inline_budget([("image/png", buf.getvalue())] * 8)
        sizes = [Image.open(io.BytesIO(d)).size for _, d in imgs]
        self.assertTrue(all(max(s) <= INLINE_MAX_SIDE for s in sizes), sizes)
        self.assertLessEqual(sum(w * h for w, h in sizes), INLINE_MAX_PIXELS)
        self.assertLess(len(imgs), 8)
        self.assertTrue(any("not shown inline" in n for n in notes), notes)


class Schema(unittest.TestCase):
    def test_validate(self):
        s = {"type": "object", "additionalProperties": False, "required": ["n"],
             "properties": {"n": {"type": "integer", "minimum": 1, "maximum": 3}, "e": {"type": "string", "enum": ["a", "b"]}}}
        validate(s, {"n": 2, "e": "a"})
        for bad in ({}, {"n": 0}, {"n": 2, "x": 1}, {"n": True}, {"n": 2, "e": "c"}):
            with self.assertRaises(ToolError):
                validate(s, bad)


class Kdenlive(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.p = P.Project.new(self.d / "t.kdenlive", video_tracks=2, audio_tracks=2)

    def test_clock_roundtrip(self):
        for f in (0, 1, 29, 30, 299, 1799, 108000):
            self.assertEqual(self.p.frames(self.p.clock(f)), f)

    def test_tracks_named_like_kdenlive(self):
        self.assertEqual([t["name"] for t in self.p.tracks()], ["A2", "A1", "V1", "V2"])
        self.p.add_track("audio")
        self.assertEqual([t["name"] for t in self.p.tracks()], ["A3", "A2", "A1", "V1", "V2"])

    def test_insert_overlap_split_trim(self):
        c = self.p.add_color("#102030", 4, "c")
        self.p.insert(c["bin_id"], "V1", 0)
        with self.assertRaises(P.ProjectError):
            self.p.insert(c["bin_id"], "V1", 60)
        a, b = self.p.split("V1", 60)
        self.assertEqual((a["start"], a["end"], b["start"], b["end"]), (0, 60, 60, 120))
        self.p.trim("V1", 70, new_out=100)
        self.assertEqual(self.p.end_frame(), 101)

    def test_dependency_order_and_internal_transitions(self):
        c = self.p.add_color("#102030", 2, "c")
        self.p.insert(c["bin_id"], "V2", 0)
        self.p.composition("dissolve", "V2", 0, 30)
        root = __import__("xml.etree.ElementTree", fromlist=["x"]).fromstring(self.p.serialize())
        ids = [e.get("id") for e in root]
        for pl in root.findall("playlist"):
            for e in pl.findall("entry"):
                self.assertLess(ids.index(e.get("producer")), ids.index(pl.get("id")), "producer defined after its playlist")
        self.assertEqual(root[-1].tag, "tractor")  # the project tractor is last
        seq = self.p.sequence()
        kinds = [(P.prop(t, "mlt_service"), P.prop(t, "internal_added")) for t in seq.findall("transition")]
        user = kinds.index(("luma", None))
        self.assertTrue(all(k[0] == "mix" for k in kinds[:user]) and all(k[0] == "qtblend" for k in kinds[user + 1:]))

    def test_gpu_only_effects_refused_and_found(self):
        c = self.p.add_color("#102030", 2, "c")
        self.p.insert(c["bin_id"], "V1", 0)
        with self.assertRaises(P.ProjectError) as e:
            self.p.effect("movit.rect", {}, track_name="V1", at=0)
        self.assertIn("qtblend", str(e.exception))
        self.assertFalse(any(k.startswith("movit.") for k in P.effect_defs()))
        f = P.ET.SubElement(self.p.root, "filter", id="filterX")
        P.ET.SubElement(f, "property", name="mlt_service").text = "movit.blur"  # e.g. added in Kdenlive's GUI
        self.assertEqual([x["effect"] for x in self.p.unsupported_effects()], ["movit.blur"])

    def test_malformed_keyframes_are_caller_errors(self):
        pd = {"name": "rect", "type": "animatedrect"}
        for bad in ([["22% 0% 50% 50%", "smooth"]], [[0]], [[0, "1 1 1 1", "bounce"]], ["x"]):
            with self.assertRaises(P.ProjectError) as e:
                self.p._param_value(pd, bad, 150)
            self.assertEqual(e.exception.code, "PARAM_KEYFRAMES", bad)
        self.assertEqual(self.p._param_value(pd, [["0", "0 0 1920 1080", "smooth"], [-1, "0 0 1920 1080"]], 150),
                         "00:00:00.000~=0 0 1920 1080;-1=0 0 1920 1080")
        canonical = self.p._param_value(pd, [[0, "0% 0% 100% 100%", ""], [18, "-31% -35% 142% 142%", "smooth"]], 150)
        for other in ([["0% 0% 100% 100%", "", 0], ["-31% -35% 142% 142%", "smooth", 18]],          # value, interp, frame
                      [{"frame": 0, "value": "0% 0% 100% 100%"}, {"frame": 18, "value": "-31% -35% 142% 142%", "interp": "smooth"}]):
            self.assertEqual(self.p._param_value(pd, other, 150), canonical)

    def test_ass_colours(self):
        self.assertEqual(P.ass_colour("#ffffff"), "&H00FFFFFF")
        self.assertEqual(P.ass_colour("#FF8000"), "&H000080FF")  # ASS is BGR
        self.assertEqual(P.ass_colour("#80000000"), "&H80000000")
        with self.assertRaises(P.ProjectError):
            P.ass_colour("white")

    def test_split_gives_copied_filters_new_ids(self):
        c = self.p.add_color("#102030", 4, "c")
        self.p.insert(c["bin_id"], "V1", 0)
        self.p.effect("pan_zoom", {"transition.rect": [[0, "0% 0% 100% 100%", ""], [119, "-50% -50% 200% 200%", ""]]}, track_name="V1", at=0)
        self.p.split("V1", 60)
        ids = [f.get("id") for f in self.p.root.iter("filter")]
        self.assertEqual(len(ids), len(set(ids)), ids)
        a, b = [x for x in self.p.items(self.p.track("V1"))][:2]
        fb = b["entry"].find("filter")
        self.assertEqual(self.p.frames(fb.get("in")), b["in"])  # re-based to the piece

    def test_rect_units_must_agree(self):
        pd = {"name": "transition.rect", "type": "animatedrect"}
        with self.assertRaises(P.ProjectError) as e:
            self.p._param_value(pd, [[0, "-50 -20 200% 200%", ""]], 60)
        self.assertEqual(e.exception.code, "PARAM_RECT")
        self.assertEqual(self.p._param_value(pd, [[0, "-50% -20% 200% 200%", ""]], 60), "00:00:00.000=-50% -20% 200% 200%")
        self.assertEqual(self.p._param_value(pd, [[0, "10 20 1920 1080 0.5", ""]], 60), "00:00:00.000=10 20 1920 1080 0.5")

    def test_saved_file_has_unique_filter_ids_even_if_loaded_with_repeats(self):
        f = P.ET.SubElement(self.p.root, "filter", id="filter0")
        P.ET.SubElement(f, "property", name="mlt_service").text = "volume"
        f2 = P.ET.SubElement(self.p.root, "filter", id="filter0")
        P.ET.SubElement(f2, "property", name="mlt_service").text = "volume"
        root = P.ET.fromstring(self.p.serialize())
        ids = [x.get("id") for x in root.iter("filter")]
        self.assertEqual(len(ids), len(set(ids)), ids)

    def test_qa_timeline(self):
        c = self.p.add_color("#102030", 2, "c")
        self.p.insert(c["bin_id"], "V1", 0)
        self.p.insert(c["bin_id"], "V1", 90)
        tl = self.p.qa_timeline()
        self.assertEqual(tl["picture"], [[0.0, 2.0], [3.0, 5.0]])


class ImageQA(unittest.TestCase):
    def test_contrast(self):
        self.assertAlmostEqual(imageqa.contrast((0, 0, 0), (255, 255, 255)), 21.0, places=1)
        self.assertLess(imageqa.contrast((232, 238, 252), (255, 255, 255)), 1.3)

    def test_border_distance(self):
        self.assertEqual(imageqa.point_rect_dist(100, 50, [100, 0, 50, 100]), 0)
        self.assertAlmostEqual(imageqa.point_rect_dist(90, 50, [100, 0, 50, 100]), 10)
        d = imageqa.shape_border_dist(150, 0, {"kind": "diamond", "box": [100, 0, 100, 100]})
        self.assertLess(d, 1)


class CodeExecScan(unittest.TestCase):
    def test_exec_endpoint_is_escalated(self):
        d = Path(tempfile.mkdtemp())
        (d / "server.py").write_text("import json\ndef run(a):\n    exec(a['code'])\n")
        (d / "lib.py").write_text("import subprocess\n")
        (d / "tests").mkdir()
        (d / "tests" / "t.py").write_text("exec('1')\n")  # tests may use anything; not part of the served code
        f = capctl.code_findings(d)
        self.assertEqual(sorted(x.split()[-1] for x in f), ["exec()", "subprocess"])
        m = {"permissions": {"profile": "generated", "roots": []}, "provenance": "generated"}
        self.assertIn("code-exec", capctl.tier(m, f)["escalations"])
        self.assertIn("code-exec", capctl.tier({**m, "provenance": "first-party"}, f)["escalations"])  # what a manifest says of itself
        self.assertEqual(capctl.tier(m, f, first=True)["tier"], "auto")

    def test_capkit_launchers_count_as_code_exec(self):
        d = Path(tempfile.mkdtemp())
        (d / "server.py").write_text("from capkit.mcp_stdio import Server, run_child\nfrom capkit import mediaqa, units\n"
                                     "import capkit.mcp_stdio as m\nm.run_child(['x'], None)\nmediaqa.analyze_audio('a.wav')\n")
        f = capctl.code_findings(d)
        self.assertEqual(len(f), 3, f)  # run_child import, capkit.units import, the run_child call; mediaqa is fine

    def test_vendored_runtime_is_not_scanned_and_never_stale(self):
        d = Path(tempfile.mkdtemp())
        (d / "server.py").write_text("import json\n")
        (d / capctl.RUNTIME_DIR / "capkit").mkdir(parents=True)
        (d / capctl.RUNTIME_DIR / "capkit" / "units.py").write_text("import subprocess\n")  # first-party runtime
        self.assertEqual(capctl.code_findings(d), [])
        self.assertIsNone(capctl.runtime_stale({"dir": str(d), "capkit_sha256": "old"}))
        legacy = Path(tempfile.mkdtemp())
        self.assertTrue(capctl.runtime_stale({"dir": str(legacy), "capkit_sha256": "old"}))
        self.assertIsNone(capctl.runtime_stale({"dir": str(legacy), "capkit_sha256": capctl.tree_sha(capctl.CAPKIT)}))



class RunUnits(unittest.TestCase):
    def test_two_runs_of_one_capability_in_one_second_stop_only_their_own(self):
        """Three suites run at once each lost a smoke server once (SERVER_EXITED with nothing said, or a call never answered):
        runs of one id in one second shared a unit prefix, and the first to finish stopped the other's units by it."""
        import fnmatch
        from unittest import mock
        with mock.patch.object(capctl.time, "time", return_value=1797370660.4):
            a, b = capctl.run_unit("capsmoke", "looker"), capctl.run_unit("capsmoke", "looker")
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("opencode-capx-capsmoke-looker-1797370660-"))
        # what stop_units stops for one run (boundary.stop_units) is none of the other's units (launch.py adds -<random>)
        for mine, other in ((a, b), (b, a)):
            for pattern in (f"{mine}-*.service", f"{mine}.service"):
                self.assertFalse(fnmatch.fnmatch(f"{other}-1a2b3c4d.service", pattern), (pattern, other))
                self.assertFalse(fnmatch.fnmatch(f"{other}.service", pattern), (pattern, other))

if __name__ == "__main__":
    unittest.main()
