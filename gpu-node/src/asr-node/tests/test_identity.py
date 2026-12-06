from __future__ import annotations

import hashlib
import os
import tempfile
import unittest

from asrnode import identity
from asrnode import protocol as P
from asrnode.engines.base import cut_repetition


class ManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        os.makedirs(os.path.join(self.dir, "sub"))
        for name, data in (("config.json", b"{}"), ("sub/weights.bin", b"\x00" * 1000), (".revision", b"repo@abc\n")):
            with open(os.path.join(self.dir, name), "wb") as handle:
                handle.write(data)
        os.makedirs(os.path.join(self.dir, ".cache"))
        with open(os.path.join(self.dir, ".cache", "junk"), "wb") as handle:
            handle.write(b"junk")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_manifest_lists_model_files_only_and_is_stable(self) -> None:
        rows, digest = identity.model_manifest(self.dir)
        self.assertEqual([r[0] for r in rows], ["config.json", "sub/weights.bin"])
        self.assertEqual(rows[1][1:], (1000, hashlib.sha256(b"\x00" * 1000).hexdigest()))
        expected = "".join(f"{p}\t{s}\t{h}\n" for p, s, h in rows)
        self.assertEqual(digest, hashlib.sha256(expected.encode()).hexdigest())
        self.assertEqual(identity.model_manifest(self.dir)[1], digest)

    def test_one_changed_byte_changes_the_manifest(self) -> None:
        before = identity.model_manifest(self.dir)[1]
        with open(os.path.join(self.dir, "sub", "weights.bin"), "r+b") as handle:
            handle.seek(500)
            handle.write(b"\x01")
        self.assertNotEqual(identity.model_manifest(self.dir)[1], before)

    def test_lock_and_code(self) -> None:
        self.assertEqual(identity.lock_sha256(None), identity.MISSING)
        self.assertEqual(identity.lock_sha256(os.path.join(self.dir, "nope.lock")), identity.MISSING)
        lock = os.path.join(self.dir, "requirements.lock")
        with open(lock, "w") as handle:
            handle.write("torch==2.14.0+cu126\n")
        self.assertEqual(identity.lock_sha256(lock), hashlib.sha256(b"torch==2.14.0+cu126\n").hexdigest())
        code = identity.code_sha256()
        self.assertEqual(len(code), 64)
        self.assertEqual(code, identity.code_sha256())
        self.assertEqual(identity.runtime_sha256("a" * 64, "b" * 64), hashlib.sha256(("a" * 64 + "b" * 64).encode()).hexdigest())

    def test_record_digest_depends_on_what_changes_output(self) -> None:
        def record(**changes):
            base = dict(tier="gpu", engine="e", model="m", model_revision="r", manifest_sha256="1" * 64, code="2" * 64,
                        lock="3" * 64, dtype="float16", device={"kind": "cuda", "uuid": "GPU-x", "name": "V100"},
                        decoding={"beam": 1}, timestamp_basis="vad_segment_bounds")
            base.update(changes)
            return identity.build(**base)

        first = record()
        self.assertEqual(first["digest"], P.identity_digest(first))
        self.assertEqual(first["digest"], record()["digest"])
        for change in (dict(dtype="float32"), dict(device={"kind": "cuda", "uuid": "GPU-y", "name": "V100"}),
                       dict(decoding={"beam": 3}), dict(manifest_sha256="9" * 64), dict(lock="0" * 64),
                       dict(timestamp_basis="clip_bounds")):
            self.assertNotEqual(record(**change)["digest"], first["digest"], change)
        with self.assertRaises(AssertionError):
            record(timestamp_basis="word_times")


class RepetitionTest(unittest.TestCase):
    def test_loops_are_cut_and_ordinary_text_is_kept(self) -> None:
        self.assertEqual(cut_repetition("好的" * 30), ("好的", True))
        self.assertEqual(cut_repetition("先看 trace，" + "然后重启。" * 9), ("先看 trace，然后重启。", True))
        self.assertEqual(cut_repetition("thank you. " * 12), ("thank you.", True))
        self.assertEqual(cut_repetition("啊" * 40), ("啊", True))
        for text in ("哈哈哈哈", "对对对，就是这样", "888888", "很好很好很好", "the the the cat", "一二三四五六七八九十",
                     "把 media-analysis 的模型换到 Debian 的 V100 上，然后给 OpenCode 加上语音输入。", ""):
            self.assertEqual(cut_repetition(text), (text, False), text)


if __name__ == "__main__":
    unittest.main()
