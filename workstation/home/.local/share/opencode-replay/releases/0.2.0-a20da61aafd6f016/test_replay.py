import base64
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import opencode_replay as m

SESSION, CALL, DIRECTORY = "ses_fixture", "call_render", "/work/project"


def png():
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), "navy").save(buf, "PNG")
    return buf.getvalue()


class Replay(unittest.TestCase):
    """One turn: a render call that wrote a file, returned an image and has a Trace receipt."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        image = png()
        self.sha = hashlib.sha256(image).hexdigest()
        (self.root / "archive").mkdir()
        (self.root / "archive" / f"{self.sha}.png").write_bytes(image)
        (self.root / "execution").mkdir()
        rows = [
            {"step_id": "step_1", "state": "RUNNING", "session_id": SESSION, "call_id": CALL, "tool": "model_see"},
            {"step_id": "step_1", "state": "COMMITTED", "duration_ms": 1500, "refs": {"checkpoint": "ckpt-uuid"},
             "outputs": {"files": [{"path": "/work/project/render.png", "change": "added", "after_sha256": "ab" * 32}]}},
            {"step_id": "other", "state": "RUNNING", "session_id": "ses_other", "call_id": "call_other"},
        ]
        (self.root / "execution" / "journal-1-1.sealed").write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        ledger_dir = self.root / "trace" / hashlib.sha256(DIRECTORY.encode()).hexdigest() / hashlib.sha256(SESSION.encode()).hexdigest()
        ledger_dir.mkdir(parents=True)
        con = sqlite3.connect(ledger_dir / "ledger.sqlite")
        con.execute("create table ledger(id integer primary key, json text)")
        con.execute("create table receipts(seq integer primary key, kind text, at integer, json text, category text)")
        con.execute("create table checkpoints(id text primary key, seq integer, json text)")
        con.execute("insert into ledger values (1, ?)", (json.dumps({"objective": "Render the shuttle", "progress_state": "completed",
                                                                       "blockers": ["fin too short"]}),))
        con.execute("insert into receipts values (1, 'tool', 0, ?, 'tool')", (json.dumps({
            "tool_call_id": CALL, "ref": "r1", "outcome": "success", "result_summary": "rev 18 frame",
            "intent": "Run model_see for the current plan step.", "intent_source": "auto"}),))
        con.execute("insert into checkpoints values ('c1', 1, ?)", (json.dumps({"phase": "modeling", "checkpoint_id": "c1"}),))
        con.execute("create table refs(ref text primary key, json text)")
        con.execute("insert into refs values ('ref_nasa', ?)", (json.dumps({
            "ref": "ref_nasa", "title": "NASA three-view", "kind": "image", "mime": "image/jpeg", "sha256": "cd" * 32,
            "media": f"media:{self.sha[:12]}", "origin": {"path": "/work/project/ref/1-8.jpg"},
            "anchors": [{"fragment": "xywh=10,20,300,120", "note": "fin outline", "media": f"media:{self.sha[:12]}", "sha256": self.sha},
                        {"fragment": "xywh=0,0,5,5", "note": "dropped", "removed_at": "x"}]}),))
        con.commit()
        con.close()
        self.export = {"info": {"title": "Shuttle", "location": {"directory": DIRECTORY}, "time": {"created": 0, "updated": 1}},
                       "messages": [
                           {"type": "user", "id": "msg_u", "time": {"created": 0}, "text": "render it"},
                           {"type": "assistant", "id": "msg_a", "time": {"created": 1}, "model": {"providerID": "p", "id": "m"},
                            "content": [{"type": "text", "text": "Rendering."},
                                        {"type": "tool", "id": CALL, "name": "model_see", "time": {"created": 1},
                                         "state": {"status": "completed", "input": {"shading": "MATERIAL"}, "content": [
                                             {"type": "file", "mime": "image/png", "name": "obs-38.png",
                                              "uri": "data:image/png;base64," + base64.b64encode(image).decode()}]}}]}]}

    def build(self):
        with patch.object(m, "JOURNAL", self.root / "execution"), patch.object(m, "ARCHIVE", self.root / "archive"), \
                patch.object(m, "TRACE", self.root / "trace"), patch.object(m, "load_export", return_value=self.export):
            return m.build(SESSION)

    def test_a_call_joins_its_journal_files_trace_receipt_and_archived_media(self):
        path = self.build()
        call = next(e for e in path["events"] if e["kind"] == "call")
        self.assertEqual(call["summary"], "shading MATERIAL")
        self.assertEqual((call["state"], call["duration_ms"], call["checkpoint"]), ("COMMITTED", 1500, "ckpt-uuid"))
        self.assertEqual(call["writes"], [{"path": "/work/project/render.png", "change": "added", "sha256": "ab" * 32}])
        self.assertEqual(call["trace"], {"outcome": "success", "result_summary": "rev 18 frame", "ref": "r1"})
        media = call["media"][0]
        self.assertEqual((media["sha256"], media["size"]), (self.sha, [64, 48]))
        self.assertEqual(media["archive"], str(self.root / "archive" / f"{self.sha}.png"))
        self.assertEqual(path["missing"], [])

    def test_the_readme_keeps_goal_gaps_and_every_path_by_absolute_path_and_hash(self):
        text = m.markdown(self.build())
        for expected in ("Render the shuttle", "阻塞：fin too short", "**modeling**", "`/work/project/render.png`",
                         self.sha, "64×48", "Trace r1：success：rev 18 frame", "`ref_nasa#xywh=10,20,300,120` fin outline",
                         f"摘录 `{self.root / 'archive' / (self.sha + '.png')}`", "来自 `/work/project/ref/1-8.jpg`"):
            self.assertIn(expected, text)
        self.assertNotIn("current plan step", text)
        self.assertNotIn("dropped", text)

    def test_the_page_shows_references_with_their_key_moments(self):
        page = m.page(self.build())
        self.assertIn("ref_nasa#xywh=10,20,300,120", page)
        self.assertIn(f"file://{self.root / 'archive' / (self.sha + '.png')}", page)
        self.assertNotIn("dropped", page)

    def with_gui_step(self):
        """A visual-sandbox click whose result names step sbx_00c0ffee:3, recorded in the screen journal with its frames,
        a change the agent screen recorded for it, and the user's take-over afterwards."""
        frames = self.root / "screen" / "objects"
        frames.mkdir(parents=True)
        before, after = frames / "before.png", frames / "after.png"
        Image.new("RGB", (64, 48), "gray").save(before)
        Image.new("RGB", (64, 48), "green").save(after)
        con = sqlite3.connect(self.root / "screen" / "journal.db")
        con.execute("create table event(id integer primary key, t real, kind text, source text, card text, owner text, "
                    "session text, actor text, step text, keyframe integer, data text)")
        rows = [(10.0, "step", "visual-sandbox", "sbx_00c0ffee", SESSION, "agent", "sbx_00c0ffee:3",
                 {"tool": "sandbox_click", "intent": "press the button", "expect": "it turns green",
                  "changed": {"share": 0.04, "boxes": [[16, 16, 32, 16]]},
                  "frames": {"before": {"sha256": "aa" * 32, "path": str(before)}, "after": {"sha256": "bb" * 32, "path": str(after)},
                             "during": [{"sha256": "cc" * 32, "path": str(after), "at": 0.1}]}}),
                (10.5, "change", "recorder", "sbx_00c0ffee", None, "agent", "sbx_00c0ffee:3",
                 {"frames": {"context": {"sha256": "dd" * 32, "path": str(after)}}}),
                (20.0, "control", "recorder", "sbx_00c0ffee", None, "human", None, {"mode": "human", "by": "human-bar"})]
        con.executemany("insert into event(t, kind, source, owner, session, actor, step, data) values (?,?,?,?,?,?,?,?)",
                        [(*r[:7], json.dumps(r[7])) for r in rows])
        con.commit()
        con.close()
        self.export["messages"][1]["content"].append(
            {"type": "tool", "id": "call_click", "name": "visual-sandbox_sandbox_click", "time": {"created": 2},
             "state": {"status": "completed", "input": {"x": 10, "y": 10, "intent": "press the button"},
                       "output": {"sandbox_id": "sbx_00c0ffee", "step": {"id": "sbx_00c0ffee:3"}}}})

    def test_a_gui_step_brings_its_intent_frames_and_the_users_take_over(self):
        self.with_gui_step()
        with patch.object(m, "SCREEN", self.root / "screen"):
            path = self.build()
        click = next(e for e in path["events"] if e.get("call") == "call_click")
        screen = click["screen"]
        self.assertEqual((screen["intent"], screen["expect"], screen["changed_share"]), ("press the button", "it turns green", 0.04))
        self.assertEqual((screen["before"], screen["after"]), (str(self.root / "screen/objects/before.png"),
                                                               str(self.root / "screen/objects/after.png")))
        self.assertEqual(len(screen["during"]), 1)
        self.assertEqual(len(screen["seen_by_user"]), 1)
        self.assertEqual(path["screen"]["control"][0]["by"], "human-bar")
        text = m.markdown(path)
        self.assertIn("屏幕步骤 `sbx_00c0ffee:3`：press the button → 期望 it turns green · 变化 4.0%（1 处）", text)
        self.assertIn(f"前 `{self.root / 'screen/objects/before.png'}`", text)
        self.assertIn("控制权 → human（human-bar）", text)
        self.assertIn("屏幕步骤 sbx_00c0ffee:3", m.page(path))
        self.assertEqual(path["missing"], [])

    def test_gui_steps_without_a_screen_journal_say_so(self):
        self.with_gui_step()
        with patch.object(m, "SCREEN", self.root / "nowhere"):
            path = self.build()
        self.assertTrue(any("screen journal" in item for item in path["missing"]))

    def test_an_intent_the_tool_stated_is_kept(self):
        con = sqlite3.connect(next((self.root / "trace").glob("*/*/ledger.sqlite")))
        con.execute("update receipts set json = ?", (json.dumps({"tool_call_id": CALL, "ref": "r1", "outcome": "success",
                                                                 "intent": "render the side view", "intent_source": "tool_why"}),))
        con.commit()
        con.close()
        call = next(e for e in self.build()["events"] if e["kind"] == "call")
        self.assertEqual(call["trace"]["intent"], "render the side view")

    def test_a_missing_store_is_named_not_guessed(self):
        with patch.object(m, "JOURNAL", self.root / "nowhere"), patch.object(m, "ARCHIVE", self.root / "archive"), \
                patch.object(m, "TRACE", self.root / "nowhere"), patch.object(m, "load_export", return_value=self.export):
            path = m.build(SESSION)
        self.assertTrue(any("execution journal" in item for item in path["missing"]))
        self.assertTrue(any("Trace ledger" in item for item in path["missing"]))


if __name__ == "__main__":
    unittest.main()
