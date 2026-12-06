"""Every file item a session had is remembered by what it was: the absolute path of its bytes, their sha256, size, type, and
pixels or seconds when cheap (2026-11-09). Before, memory kept only a text line, and recall gave a 12-character handle.

What capture states stays beside the record, outside its identity: the text and the revision are what they were, so an old
record is the same record and stays as stored. Recall returns the identity in manual and deep frames, and, for a record
written before any was stated, the archive's own word for an archived original."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
import zlib

from engmem.canonical import SourceContext, normalize
from engmem.media_identity import Identifier, current, image_size, wav_duration
from engmem.privacy import Redactor
from engmem.retrieval import MediaArchive
from engmem.sources.opencode import expand_message
from engmem.store import IdentityConflict, Store
from engmem.tests import test_recall_references as TRR

SESSION = {"id": "ses_media", "directory": "/w", "title": "t"}


def png(width, height):
    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)
    rows = b"".join(b"\x00" + b"\x00\x00\x00" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def jpeg(width, height):
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 17, 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    return b"\xff\xd8" + app0 + sof + b"\xff\xd9"


def wav(seconds, rate=8000):
    data = b"\x00\x00" * int(rate * seconds)
    fmt = struct.pack("<HHIIHH", 1, 1, rate, rate * 2, 2, 16)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


def tool_message(*items, meta=None, created=1_790_000_000_000):
    return {"id": "msg_tool", "type": "assistant", "time": {"created": created, "completed": created + 1}, "content": [{
        "type": "tool", "id": "call_1", "name": "read", "state": {"status": "completed", "input": {"filePath": "/w/x"},
                                                                 "metadata": meta or {}, "content": list(items)}}]}


def result(records):
    return next(r for r in records if r["event_type"] == "tool_result")


class Headers(unittest.TestCase):
    def test_pixels_of_each_common_image_format(self):
        self.assertEqual(image_size(png(640, 480)), (640, 480))
        self.assertEqual(image_size(jpeg(1920, 1080)), (1920, 1080))
        self.assertEqual(image_size(b"GIF89a" + struct.pack("<HH", 33, 44) + b"\x00" * 8), (33, 44))
        self.assertEqual(image_size(b"BM" + b"\x00" * 16 + struct.pack("<ii", 12, -34)), (12, 34))
        vp8x = b"RIFF" + b"\x00" * 4 + b"WEBPVP8X" + b"\x00" * 8 + (99).to_bytes(3, "little") + (49).to_bytes(3, "little")
        self.assertEqual(image_size(vp8x), (100, 50))
        self.assertIsNone(image_size(b"not an image"))

    def test_seconds_of_a_wav_from_its_header(self):
        self.assertEqual(wav_duration(wav(1.5)), 1.5)
        self.assertIsNone(wav_duration(b"RIFF\x00\x00\x00\x00AVI "))


class Fixture:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.archive = self.root / "media-archive"
        self.archive.mkdir()
        self.identify = Identifier(str(self.archive), ffprobe="")

    def put(self, data, ext):
        sha = hashlib.sha256(data).hexdigest()
        (self.archive / f"{sha}.{ext}").write_bytes(data)
        return sha


class Capture(Fixture, unittest.TestCase):
    def test_an_inline_image_is_its_bytes_hash_size_and_pixels_and_the_text_is_unchanged(self):
        data = png(64, 48)
        sha = self.put(data, "png")
        message = tool_message({"type": "file", "mime": "image/png", "name": "shot.png",
                                "uri": "data:image/png;base64," + base64.b64encode(data).decode()})
        plain = result(expand_message(message, SESSION, recorded_at="t", media_archive=str(self.archive))[0])
        stated = result(expand_message(message, SESSION, recorded_at="t", media_archive=str(self.archive), identify=self.identify)[0])
        self.assertEqual(stated["content"], plain["content"])
        self.assertEqual(stated["source_revision"], plain["source_revision"])
        self.assertNotIn("media_identity", plain)
        [item] = stated["media_identity"]
        self.assertEqual(item, {"kind": "returned", "mime": "image/png", "name": "shot.png", "sha256": sha, "bytes": len(data),
                                "from": "inline", "file": f"{self.archive}/{sha}.png", "in_archive": True, "width": 64, "height": 48})

    def test_a_resized_image_is_its_archived_original_not_the_reduced_copy(self):
        original = jpeg(4000, 3000) + b"\x00" * 100
        sha = self.put(original, "jpeg")
        message = tool_message({"type": "file", "mime": "image/jpeg", "name": "x", "uri": "data:image/jpeg;base64,QUJD"},
                               {"type": "text", "text": '[image "x" is shown to the model resized to 1280x960 as image/jpeg; '
                                                        f'lossless original ({len(original)} bytes): media:{sha[:12]}]'})
        [item] = result(expand_message(message, SESSION, recorded_at="t", media_archive=str(self.archive), identify=self.identify)[0])["media_identity"]
        self.assertEqual((item["sha256"], item["bytes"], item["width"], item["height"], item["from"], item["file"]),
                         (sha, len(original), 4000, 3000, "archive", f"{self.archive}/{sha}.jpeg"))

    def test_an_original_the_archive_here_does_not_hold_keeps_what_its_note_says(self):
        message = tool_message({"type": "file", "mime": "image/jpeg", "name": "x", "uri": "data:image/jpeg;base64,QUJD"},
                               {"type": "text", "text": '[image "x" is shown resized; lossless original (77 bytes): media:abcabcabcabc]'})
        [item] = result(expand_message(message, SESSION, recorded_at="t", media_archive=str(self.archive), identify=self.identify)[0])["media_identity"]
        self.assertEqual({k: item.get(k) for k in ("from", "in_archive", "bytes", "sha256")},
                         {"from": "archive", "in_archive": False, "bytes": None, "sha256": None})

    def test_a_local_file_is_hashed_once_per_version_and_says_when_it_changed_after_the_event(self):
        clip = self.root / "clip.wav"
        clip.write_bytes(wav(2.0))
        past = time.time() - 3600
        os.utime(clip, (past, past))
        message = {"id": "msg_user", "type": "user", "text": "listen", "time": {"created": int((past + 60) * 1000)},
                   "files": [{"mime": "audio/wav", "name": "clip.wav", "uri": "file://" + str(clip)}]}
        expand = lambda: expand_message(message, SESSION, recorded_at="t", media_archive=str(self.archive), identify=self.identify)[0][0]
        [first] = expand()["media_identity"]
        self.assertEqual((first["file"], first["sha256"], first["bytes"], first["duration_s"], first["from"]),
                         (str(clip), hashlib.sha256(clip.read_bytes()).hexdigest(), clip.stat().st_size, 2.0, "file"))
        self.assertNotIn("modified_after_event", first)
        expand()
        self.assertEqual(self.identify.counts["hashed"], 1)  # the next cycle meets the same version: no second read
        clip.write_bytes(wav(3.0))
        [later] = expand()["media_identity"]
        self.assertEqual(self.identify.counts["hashed"], 2)
        self.assertEqual(later["duration_s"], 3.0)
        self.assertTrue(later["modified_after_event"])
        self.assertNotEqual(later["sha256"], first["sha256"])

    def test_a_path_on_another_host_is_named_and_never_looked_at_here(self):
        clip = self.root / "remote.png"
        clip.write_bytes(png(2, 2))
        message = tool_message({"type": "file", "mime": "image/png", "name": "r", "uri": "file://" + str(clip)}, meta={"host": "deb"})
        records, _ = expand_message(message, SESSION, recorded_at="t", archive_host="controller", media_archive=str(self.archive),
                                    identify=self.identify)
        [item] = result(records)["media_identity"]
        self.assertEqual(item, {"kind": "returned", "mime": "image/png", "name": "r", "origin": "deb: file://" + str(clip)})

    def test_a_server_that_cannot_name_its_archive_costs_one_question_a_minute_and_no_identity(self):
        asked = []
        def resolver():
            asked.append(1)
            raise OSError("owner busy")
        identify = Identifier(resolver, ffprobe="")
        data = png(4, 4)
        message = tool_message({"type": "file", "mime": "image/png", "data": base64.b64encode(data).decode()})
        for _ in range(3):
            [item] = result(expand_message(message, SESSION, recorded_at="t", media_archive=str(self.archive), identify=identify)[0])["media_identity"]
        self.assertEqual((item["sha256"], item["width"], "file" in item, len(asked)), (hashlib.sha256(data).hexdigest(), 4, False, 1))

    def test_a_large_file_keeps_its_size_and_is_not_hashed_in_a_cycle(self):
        big = self.root / "big.bin"
        big.write_bytes(b"x" * 4096)
        identify = Identifier(str(self.archive), ffprobe="", hash_limit=1024)
        message = {"id": "msg_user", "type": "user", "text": "", "time": {"created": 1}, "files": [{"mime": "application/octet-stream", "uri": str(big)}]}
        [item] = expand_message(message, SESSION, recorded_at="t", media_archive=str(self.archive), identify=identify)[0][0]["media_identity"]
        self.assertEqual((item["bytes"], item.get("sha256"), item["not_hashed"]), (4096, None, "over 1024 bytes"))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg not installed")
    def test_a_video_gets_its_seconds_and_pixels_from_ffprobe_on_the_cpu(self):
        film = self.root / "film.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "color=c=black:s=64x48:d=2:r=5",
                        "-c:v", "mpeg4", "-y", str(film)], check=True, timeout=60, env={"PATH": "/usr/bin:/bin", "CUDA_VISIBLE_DEVICES": ""})
        identify = Identifier(str(self.archive))
        message = {"id": "msg_user", "type": "user", "text": "", "time": {"created": 1}, "files": [{"mime": "video/mp4", "uri": str(film)}]}
        [item] = expand_message(message, SESSION, recorded_at="t", media_archive=str(self.archive), identify=identify)[0][0]["media_identity"]
        self.assertEqual((item["width"], item["height"]), (64, 48))
        self.assertAlmostEqual(item["duration_s"], 2.0, delta=0.3)


class Stored(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        from engmem.scope import resolve
        self.ctx = SourceContext("fixture", resolve("acct", str(self.root), git=False), Redactor(b"r" * 32))
        self.store = Store(self.root / "store.db")
        self.addCleanup(self.store.close)
        data = png(8, 8)
        self.sha = self.put(data, "png")
        self.message = tool_message({"type": "file", "mime": "image/png", "name": "a.png",
                                     "uri": "data:image/png;base64," + base64.b64encode(data).decode()})

    def raw(self, identify):
        return result(expand_message(self.message, SESSION, recorded_at="2026-11-09T00:00:00+00:00", media_archive=str(self.archive),
                                     identify=identify)[0])

    def test_the_identity_is_beside_the_record_not_in_its_identity(self):
        old, new = normalize(self.raw(None), self.ctx), normalize(self.raw(self.identify), self.ctx)
        self.assertEqual((old["evidence_id"], old["content_hash"]), (new["evidence_id"], new["content_hash"]))
        self.assertNotIn("media_identity", old)
        self.assertEqual(new["media_identity"][0]["sha256"], self.sha)

    def test_an_old_record_seen_again_stays_as_stored_and_a_new_one_keeps_what_it_first_stated(self):
        old, new = normalize(self.raw(None), self.ctx), normalize(self.raw(self.identify), self.ctx)
        with self.store.tx() as db:
            self.store.put_records(db, "s", [old])
        with self.store.tx() as db:
            self.assertEqual(self.store.put_records(db, "s", [new]), {"inserted": 0, "duplicates": 1})
        self.assertNotIn("media_identity", self.store.get(old["evidence_id"]))
        other = Store(self.root / "other.db")
        self.addCleanup(other.close)
        with other.tx() as db:
            other.put_records(db, "s", [new])
        with other.tx() as db:
            other.put_records(db, "s", [old])  # a release that states nothing (rollback) changes nothing either
        self.assertEqual(other.get(new["evidence_id"])["media_identity"], new["media_identity"])

    def test_an_excluded_record_names_no_file_and_a_credential_path_is_left_out(self):
        excluded = normalize({**self.raw(self.identify), "privacy_exclusion": "private_conversation_lineage"}, self.ctx)
        self.assertNotIn("media_identity", excluded)
        raw = self.raw(self.identify)
        raw["media_identity"] = [*raw["media_identity"], {"kind": "returned", "mime": "text/plain", "file": "/home/x/.ssh/id_ed25519",
                                                          "sha256": "f" * 64, "from": "file"}]
        kept = normalize(raw, self.ctx)["media_identity"]
        self.assertEqual([entry["sha256"] for entry in kept], [self.sha])
        self.assertEqual(kept[-1]["items_omitted"], 1)


class Recall(TRR.Fixture, unittest.TestCase):
    """A manual frame returns each media item's identity; an automatic one only the handle, as before."""

    def setUp(self):
        super().setUp()
        self.data = png(320, 200)
        self.sha = hashlib.sha256(self.data).hexdigest()
        (self.archive_dir / f"{self.sha}.png").write_bytes(self.data)
        self.router.__dict__.pop("_media_identifier", None)

    def captured(self, identify):
        message = tool_message({"type": "file", "mime": "image/png", "name": "aurora.png",
                                "uri": "data:image/png;base64," + base64.b64encode(self.data).decode()})
        message["content"][0]["state"]["input"] = {"command": "aurora fixture"}
        raw = result(expand_message(message, {"id": "ep_x_session", "directory": "/w"}, recorded_at="2026-01-03T00:01:00+00:00",
                                    media_archive=str(self.archive_dir), identify=identify)[0])
        raw.update(event_time="2026-01-03T00:00:00+00:00", content="aurora fixture screenshot\n" + raw["content"], tool_name="shell")
        return normalize(raw, self.ctx)

    def media(self, record, mode):
        self.episode("ep_media", [record], "aurora fixture screenshot")
        frame = self.router.frame(self.scope, "aurora fixture screenshot", mode=mode,
                                  binding={"directory": str(self.tmp.name), "session_id": "ses1"}, budget=8000)[0]
        lines = [line for item in frame["relevant_history"] for line in item.get("lines", ())]
        return [entry for line in lines for entry in line.get("media", ())]

    def test_a_manual_frame_says_where_the_file_is_its_hash_size_pixels_and_that_it_is_unchanged(self):
        [entry] = self.media(self.captured(Identifier(str(self.archive_dir), ffprobe="")), "manual")
        self.assertEqual(entry["path"], "media:" + self.sha[:12])
        self.assertEqual({k: entry.get(k) for k in ("file", "sha256", "bytes", "mime", "width", "height", "from", "now")},
                         {"file": f"{self.archive_dir}/{self.sha}.png", "sha256": self.sha, "bytes": len(self.data), "mime": "image/png",
                          "width": 320, "height": 200, "from": "inline", "now": "unchanged"})

    def test_a_record_captured_before_identities_gets_the_archives_word_for_its_original(self):
        [entry] = self.media(self.captured(None), "manual")
        self.assertEqual({k: entry.get(k) for k in ("sha256", "bytes", "width", "height", "from", "now")},
                         {"sha256": self.sha, "bytes": len(self.data), "width": 320, "height": 200, "from": "archive", "now": "unchanged"})

    def test_an_automatic_frame_keeps_the_handle_alone(self):
        [entry] = self.media(self.captured(Identifier(str(self.archive_dir), ffprobe="")), "auto")
        self.assertEqual(entry["path"], "media:" + self.sha[:12])
        self.assertFalse({"sha256", "file", "bytes", "width"} & set(entry))


from engmem.tests import test_coordinator as TC


class Committed(unittest.TestCase):
    """Through the owner projection, as production captures: the committed record carries the identity, and the same owner
    material makes the same records with or without it (its revision is what the previous release committed)."""
    setUp_base, add, sync = TC.CoordinatorBoundary.setUp, TC.CoordinatorBoundary.add, TC.CoordinatorBoundary.sync

    def setUp(self):
        self.media = tempfile.TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        self.clip = Path(self.media.name) / "clip.wav"
        self.clip.write_bytes(wav(1.0))
        self.archive = Path(self.media.name) / "media-archive"
        self.archive.mkdir()
        self.fresh()

    def fresh(self):
        self.setUp_base()
        self.coordinator.media_archive = str(self.archive)
        self.add("msg_user", "user", {"text": "Listen", "files": [{"mime": "audio/wav", "name": "clip.wav", "uri": "file://" + str(self.clip)}]}, 1)

    def records(self):
        return [json.loads(r[0]) for r in self.store.q("SELECT record_json FROM evidence ORDER BY rowid")]

    def test_a_committed_record_carries_what_its_file_was(self):
        self.assertEqual(self.sync()["state"], "CURRENT")
        [record] = self.records()
        [item] = record["media_identity"]
        self.assertEqual((item["file"], item["sha256"], item["bytes"], item["duration_s"]),
                         (str(self.clip), hashlib.sha256(self.clip.read_bytes()).hexdigest(), self.clip.stat().st_size, 1.0))

    def test_the_same_owner_material_makes_the_same_record_with_or_without_an_identity(self):
        self.cfg["capture"]["media_identity"] = False
        self.assertEqual(self.sync()["state"], "CURRENT")
        [before] = self.records()
        self.assertNotIn("media_identity", before)
        self.fresh()
        self.assertEqual(self.sync()["state"], "CURRENT")
        [after] = self.records()
        self.assertIn("media_identity", after)
        # The evidence id also binds the scope and epoch, which differ between these two stores; the revision is what it binds of the record.
        self.assertEqual({k: after[k] for k in ("source_revision", "source_hash", "content_hash", "content")},
                         {k: before[k] for k in ("source_revision", "source_hash", "content_hash", "content")})


class Now(unittest.TestCase):
    def test_a_file_is_unchanged_changed_or_missing_by_stat_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.txt"
            path.write_bytes(b"one")
            facts = Identifier(tmp, ffprobe="").local_file(str(path), "text/plain")
            self.assertEqual(current(facts), "unchanged")
            path.write_bytes(b"three")
            self.assertEqual(current(facts), "changed")
            path.unlink()
            self.assertEqual(current(facts), "missing")


class CoreStatedFiles(unittest.TestCase):
    def test_a_steps_files_keep_the_size_core_measured_with_their_hash(self):
        from engmem.sources.execution import _journal_files
        files = _journal_files({"outputs": {"files": [{"path": "/w/out.mp4", "change": "added", "after_sha256": "a" * 64, "bytes": 1234}]},
                                "inputs": {"files": [{"path": "/w/in.wav", "source": "declared", "sha256": "b" * 64, "bytes": 99}]}})
        self.assertEqual(files, [{"path": "/w/out.mp4", "sha256": "a" * 64, "bytes": 1234}, {"path": "/w/in.wav", "sha256": "b" * 64, "bytes": 99}])


if __name__ == "__main__":
    unittest.main()
