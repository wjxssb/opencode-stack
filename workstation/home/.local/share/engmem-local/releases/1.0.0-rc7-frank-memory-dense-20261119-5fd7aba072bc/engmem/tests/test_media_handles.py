"""Core names an archived original by a short handle (media:<12 hex>, 2026-11-05) and describes what it did to an image in
detail. Capture must point at the original, not the reduced copy, for the handle and for full archive paths, which stay in
history; render must not repeat the sentence that names it."""
import unittest

from engmem.retrieval import _media
from engmem.sources.opencode import expand_message

SESSION = {"id": "ses_x", "directory": "/w", "title": "t"}
ARCHIVE = "/home/u/.local/share/opencode/media-archive"
HANDLE = "media:abc123abc123"
FULL = "%s/%s.png" % (ARCHIVE, "d" * 64)
DETAIL = ("is shown to the model resized to 1280x720 as image/jpeg quality 80 (original 4000x3000, 12345678 base64 bytes, "
          "limit exceeded: width over 1280 px, height over 720 px, base64 over 5242880 bytes)")
# The longest describeReduction can write: all three limits at their widest.
LONGEST = ("is shown to the model resized to 12800x12800 as image/jpeg quality 100 (original 12800x12800, 123456789 base64 "
           "bytes, limit exceeded: width over 12800 px, height over 12800 px, base64 over 123456789 bytes)")
REDUCED = "QUJD"  # base64 of the reduced copy history holds; its hash names no original


def tool_text(*notes):
    message = {"id": "m", "type": "assistant", "time": {"created": 1, "completed": 2}, "content": [{
        "type": "tool", "id": "c", "name": "read", "state": {"status": "completed", "input": {"filePath": "/w/x.png"}, "metadata": {}, "content": [
            {"type": "file", "mime": "image/jpeg", "name": "x", "uri": "data:image/jpeg;base64," + REDUCED},
            *({"type": "text", "text": note} for note in notes)]}}]}
    records, _ = expand_message(message, SESSION, recorded_at="fixed", media_archive=ARCHIVE)
    return next(r["content"] for r in records if r["event_type"] == "tool_result")


def attachment(description):
    message = {"id": "m", "type": "user", "text": "look", "time": {"created": 1}, "files": [
        {"mime": "image/jpeg", "data": REDUCED, "name": "a.jpg", "description": description, "source": {"type": "uri", "uri": "file:///tmp/a.jpg"}}]}
    records, _ = expand_message(message, SESSION, recorded_at="fixed", media_archive=ARCHIVE)
    return records[0]["content"]


class CapturedReference(unittest.TestCase):
    def test_every_shown_form_points_at_the_original_for_a_handle_and_a_path(self):
        for shown in ("is shown to the model resized", DETAIL, LONGEST, "shown"):
            for original in (HANDLE, FULL):
                with self.subTest(shown=shown[:40], original=original[:12]):
                    text = tool_text('[image "x" %s; lossless original (9 bytes): %s]' % (shown, original))
                    self.assertIn('[returned image/jpeg "x" (%s); bytes not stored in memory]' % original, text)

    def test_an_unnamed_image_with_a_detailed_note_points_at_the_original(self):
        message = tool_text("[image %s; lossless original (9 bytes): %s]" % (DETAIL, HANDLE))
        self.assertNotIn("(%s)" % HANDLE, message)  # its file item is named, the note is not: not the same image
        unnamed = {"id": "m", "type": "assistant", "time": {"created": 1, "completed": 2}, "content": [{
            "type": "tool", "id": "c", "name": "read", "state": {"status": "completed", "input": {}, "metadata": {}, "content": [
                {"type": "file", "mime": "image/jpeg", "uri": "data:image/jpeg;base64," + REDUCED},
                {"type": "text", "text": "[image %s; lossless original (9 bytes): %s]" % (DETAIL, HANDLE)}]}}]}
        records, _ = expand_message(unnamed, SESSION, recorded_at="fixed", media_archive=ARCHIVE)
        self.assertIn("[returned image/jpeg (%s); bytes not stored in memory]" % HANDLE, records[-1]["content"])

    def test_an_image_never_shown_still_claims_no_file_item(self):
        note = '[image "x" was not shown to the model: it could not be decoded; lossless original (9 bytes): %s]' % HANDLE
        self.assertNotIn('"x" (%s)' % HANDLE, tool_text(note))

    def test_an_attachment_names_its_original_in_each_sentence_core_writes(self):
        for sentence in ("This image %s; lossless original (9 bytes): %s" % (DETAIL, HANDLE),
                         "Resized for the model; lossless original (9 bytes): %s" % HANDLE,
                         "Lossless original (9 bytes): %s" % HANDLE):
            with self.subTest(sentence=sentence[:30]):
                self.assertIn('[attached image/jpeg "a.jpg" (%s; originally file:///tmp/a.jpg):' % HANDLE, attachment(sentence))

    def test_a_long_attachment_description_cannot_cut_the_original_away(self):
        text = attachment("y" * 400 + " — Lossless original (9 bytes): " + HANDLE)
        self.assertIn("(%s; originally file:///tmp/a.jpg)" % HANDLE, text)


class Rendered(unittest.TestCase):
    def media(self, text):
        return _media(text)

    def test_the_sentence_naming_the_original_is_not_repeated(self):
        for sentence in ("This image %s; lossless original (9 bytes): %s" % (DETAIL, HANDLE),
                         "Resized for the model; lossless original (9 bytes): %s" % HANDLE,
                         "Lossless original (9 bytes): %s" % HANDLE,
                         "Resized for the model; lossless original (9 bytes): " + FULL):
            for own in ("", "the login page — "):
                with self.subTest(sentence=sentence[:30], own=own):
                    text = '[attached image/jpeg "a.jpg" (%s): %s%s; bytes not stored in memory]' % (HANDLE, own, sentence)
                    _, media, _ = self.media(text)
                    self.assertEqual(media[0]["path"], HANDLE)
                    self.assertEqual(media[0].get("note"), own[:-3] or None)

    def test_a_sentence_capture_cut_at_its_limit_is_not_kept_either(self):
        text = attachment("This image %s; lossless original (9 bytes): %s" % (DETAIL, HANDLE))
        _, media, _ = self.media(text.split("\n", 1)[1])
        self.assertEqual(media, [{"kind": "attached", "mime": "image/jpeg", "name": "a.jpg", "path": HANDLE, "origin": "file:///tmp/a.jpg"}])

    def test_a_handle_location_parses_with_a_host_and_an_origin(self):
        _, media, _ = self.media('[attached image/png "a" (controller: %s; originally controller: file:///t/a); bytes not stored in memory]' % HANDLE)
        self.assertEqual(media, [{"kind": "attached", "mime": "image/png", "name": "a", "host": "controller", "path": HANDLE,
                                  "origin": "controller: file:///t/a"}])

    def test_the_longest_detailed_note_still_pairs_with_its_reference(self):
        text = '[image "x" %s; lossless original (9 bytes): %s]\n[returned image/jpeg "x" (/a/%s.jpeg); bytes not stored in memory]' % (LONGEST, HANDLE, "r" * 64)
        rest, media, _ = self.media(text)
        self.assertEqual(rest, "")
        self.assertEqual(media, [{"kind": "returned", "mime": "image/jpeg", "name": "x", "path": HANDLE, "original_bytes": 9}])

    def test_a_kept_note_becomes_media_in_both_forms(self):
        for written in (HANDLE, FULL):
            with self.subTest(written=written[:12]):
                rest, media, _ = self.media("wrote it [media kept: /tmp/out/x.png ⇒ %s; /tmp/y.mp4 ⇒ media:def456def456]" % written)
                self.assertEqual(rest, "wrote it")
                self.assertEqual(media, [{"kind": "kept", "name": "x.png", "path": written, "origin": "/tmp/out/x.png"},
                                         {"kind": "kept", "name": "y.mp4", "path": "media:def456def456", "origin": "/tmp/y.mp4"}])

    def test_a_kept_note_replaces_the_path_of_the_file_it_pins(self):
        text = '[returned image/png "x.png" (file:///tmp/x.png); bytes not stored in memory]\n[media kept: /tmp/x.png ⇒ %s]' % HANDLE
        rest, media, _ = self.media(text)
        self.assertEqual(rest, "")
        self.assertEqual(media, [{"kind": "returned", "mime": "image/png", "name": "x.png", "path": HANDLE, "origin": "/tmp/x.png"}])

    def test_text_that_only_looks_like_a_kept_note_stays_text(self):
        for text in ("[media kept: nothing here]", "[media kept: /a b ⇒ media:abc123abc123]", "[media kept: /a ⇒ ]", "[media kept:  ⇒ media:abc123abc123]"):
            with self.subTest(text=text):
                self.assertEqual(self.media(text), (text, [], 0))


if __name__ == "__main__":
    unittest.main()
