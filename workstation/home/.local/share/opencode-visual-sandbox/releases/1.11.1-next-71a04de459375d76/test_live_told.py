"""The instant channel's lines: measured live events and the video model's answers as they reach the agent."""
import json, time, unittest

import server as m


class LiveTold(unittest.TestCase):
    def test_measured_events_and_answers_are_told_apart_with_their_times(self):
        now = time.time()
        evs = [{"kind": "object", "type": "jump", "track": 3, "frm": [735, 233], "to": [120, 120], "distance_px": 627.4,
                "dt_s": 0.033, "captured_at": now - 2.0, "frame": 1202, "frame_before": 1201},
               {"kind": "object", "type": "appeared", "track": 5, "at": [400, 300], "captured_at": now - 1.0, "frame": 1230},
               {"kind": "analysis", "about": [now - 9, now - 3], "after_event_s": 19.2,
                "moments": [{"n": 1, "interpretation": "a teleport to the top left - image 4"}]}]
        [part] = m.live_told(evs, now=now)
        text = "\n".join(json.loads(part["text"])["live"]["since_last_step"])
        self.assertIn("object 3 jumped from (735, 233) to (120, 120), 627.4 px in 0.033 s (measured; frames 1201->1202, 2.0 s ago)", text)
        self.assertIn("object 5 appeared at (400, 300)", text)
        self.assertIn("V100 about", text)
        self.assertIn("history, not now", text)
        self.assertIn("moment 1: a teleport to the top left", text)

    def test_nothing_new_adds_nothing(self):
        self.assertEqual(m.live_told([]), [])

    def test_a_burst_is_capped_and_says_where_the_rest_is(self):
        now = time.time()
        evs = [{"kind": "object", "type": "lost", "track": i, "at": [i, i], "captured_at": now} for i in range(20)]
        [part] = m.live_told(evs, now=now)
        live = json.loads(part["text"])["live"]
        self.assertEqual(len(live["since_last_step"]), 8)
        self.assertEqual(live["earlier_not_shown"], "12 (sandbox_live events)")

    def test_it_folds_into_the_answers_note(self):
        now = time.time()
        told = m.live_told([{"kind": "object", "type": "lost", "track": 1, "at": [5, 5], "captured_at": now}], now=now)
        out = m.one_note([{"type": "text", "text": json.dumps({"clicked": True})}] + told)
        self.assertEqual(len(out), 1)
        note = json.loads(out[0]["text"])
        self.assertTrue(note["clicked"])
        self.assertEqual(len(note["live"]["since_last_step"]), 1)


if __name__ == "__main__":
    unittest.main()
