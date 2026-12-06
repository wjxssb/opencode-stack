"""The private-set scorer against the fake daemon (the text is scripted, so
only the mechanics are tested: pairing, both variants, numbers-only report)."""
from __future__ import annotations

import argparse
import json
import os
import wave

from eval import score_private
from tests.test_fake import FakeCase, pcm


class ScorePrivateTest(FakeCase):
    async def test_report_has_numbers_and_no_transcripts_by_default(self) -> None:
        folder = os.path.join(self.dir.name, "private")
        os.makedirs(folder)
        for name, text in (("0001", "把 media-analysis 的模型换到 Debian 的 V100 上"), ("0002", "打开 OpenCode 的 MCP")):
            with wave.open(os.path.join(folder, name + ".wav"), "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(16000)
                handle.writeframes(pcm(2400))
            with open(os.path.join(folder, name + ".txt"), "w", encoding="utf-8") as handle:
                handle.write(text + "\n")
        with open(os.path.join(folder, "0003.wav"), "wb") as handle:  # no transcript: ignored
            handle.write(b"")
        args = argparse.Namespace(dir=folder, socket=self.socket, token_file=self.token_file, tier="gpu",
                                  glossary=None, no_vocabulary=False, show_text=False, out=None)
        report = await score_private.run(args)
        self.assertEqual(report["clips"], 2)
        self.assertEqual(set(report["variants"]), {"without_vocabulary", "with_vocabulary"})
        entry = report["variants"]["with_vocabulary"]
        self.assertEqual(entry["mixed_error_rate"]["utterances"], 2)
        # the first scripted sentence equals reference 0001: its terms are found
        self.assertEqual(entry["per_term"]["V100"], {"said": 1, "recognised": 1})
        self.assertEqual(entry["per_term"]["Debian"], {"said": 1, "recognised": 1})
        self.assertIn("p95", entry["latency_ms"])
        self.assertNotIn("text", entry)
        self.assertNotIn("模型", json.dumps(report, ensure_ascii=False))
        args.show_text = True
        shown = await score_private.run(args)
        self.assertEqual(len(shown["variants"]["without_vocabulary"]["text"]), 2)
