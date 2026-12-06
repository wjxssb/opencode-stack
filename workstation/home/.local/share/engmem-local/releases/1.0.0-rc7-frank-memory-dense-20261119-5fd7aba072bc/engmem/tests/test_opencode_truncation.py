import base64
import hashlib
import json
import time
import unittest
from engmem.retrieval import _as_read
from unittest.mock import patch

from engmem.canonical import normalize
from engmem.sources.opencode import ExportError, OpenCodeAPI, expand_message, media_archive_dir
from engmem.store import digest
from engmem.tests import test_coordinator as TC
from engmem.tests import test_retrieval_production as TRP

INLINE_SHA = "709e80c88487a2411e1ee4dfb9f22a861492d20c4765150c0c794abd70f8147c"  # sha256 of base64 "AAAA"
# The capturing server's archive as GET /api/info names it (paths.mediaArchive, absolute).
ARCHIVE = "/home/u/.local/share/opencode/media-archive"
SESSION = {"id": "ses_fixture", "projectID": "project_1", "location": {"directory": "/fixture"}, "time": {"updated": 10}}


def gaps_for(name, metadata):
    state = {"status": "completed", "input": {"path": "/fixture/a.ts"},
             "content": [{"type": "text", "text": "page"}], "metadata": metadata}
    message = {"id": "msg_1", "type": "assistant", "time": {"created": 1, "completed": 4},
               "content": [{"type": "tool", "id": "call_1", "name": name, "state": state}]}
    return [g["code"] for g in expand_message(message, SESSION, recorded_at="fixed")[1]]


class HostTruncation(unittest.TestCase):
    def test_page_or_match_limit_is_not_a_host_truncation(self):
        for name in ("read", "grep", "list"):
            self.assertNotIn("tool_output_truncated_by_host", gaps_for(name, {"truncated": True}))

    def test_byte_bounded_result_is_recorded_as_the_displayed_text(self):
        # The full body is privacy input only (sources.owner); the record is what the model saw.
        receipt = {"version": 1, "sha256": "a" * 64, "bytes": 10}
        for metadata in ({"exit": 0, "truncated": True, "outputPath": "/out/tool_1"},
                         {"exit": 0, "truncated": True, "outputReceipt": receipt},
                         {"exit": 0, "truncated": False, "outputPath": "/out/tool_1"}):
            self.assertEqual(gaps_for("shell", metadata), [])
        message = {"id": "msg_1", "type": "assistant", "time": {"created": 1, "completed": 4},
                   "content": [{"type": "tool", "id": "call_1", "name": "shell", "state": {
                       "status": "completed", "input": {}, "metadata": {"exit": 0, "truncated": True, "outputReceipt": receipt},
                       "content": [{"type": "text", "text": "visible"}, {"type": "file", "mime": "image/png", "uri": "data:image/png;base64,AAAA"}]}}]}
        records, _ = expand_message(message, SESSION, recorded_at="fixed", media_archive=ARCHIVE)
        self.assertEqual([r["content"] for r in records if r["event_type"] == "tool_result"],
                         ["visible\n[returned image/png (%s/%s.png); bytes not stored in memory]" % (ARCHIVE, INLINE_SHA)])

    def test_user_attachment_body_is_not_content_and_not_a_gap(self):
        message = {"id": "msg_u", "type": "user", "text": "see screenshot", "time": {"created": 1},
                   "files": [{"mime": "image/png", "data": "AAAA"}]}
        records, gaps = expand_message(message, SESSION, recorded_at="fixed", media_archive=ARCHIVE)
        self.assertEqual(gaps, [])
        self.assertEqual([r["content"] for r in records],
                         ["see screenshot\n[attached image/png (%s/%s.png); bytes not stored in memory]" % (ARCHIVE, INLINE_SHA)])

    def test_resized_attachment_names_its_original(self):
        message = {"id": "msg_u", "type": "user", "text": "look", "time": {"created": 1},
                   "files": [{"mime": "image/png", "data": "AAAA", "source": {"type": "inline"},
                              "description": "Resized for the model; lossless original (9 bytes): /home/u/.local/share/opencode/media-archive/ab.png"}]}
        records, _ = expand_message(message, SESSION, recorded_at="fixed")
        self.assertIn("(/home/u/.local/share/opencode/media-archive/ab.png)", records[0]["content"])

    def test_media_is_recorded_by_reference_with_its_path(self):
        # Bytes stay out of memory; the record keeps type, name and the path back to the original.
        message = {"id": "msg_u", "type": "user", "text": "", "time": {"created": 1},
                   "files": [{"mime": "video/mp4", "data": "AAAA", "name": "demo.mp4",
                              "source": {"type": "uri", "uri": "file:///home/u/demo.mp4"}}]}
        records, _ = expand_message(message, SESSION, recorded_at="fixed", media_archive=ARCHIVE)
        # ENG-2: the archived copy comes first; the source path may be a temp file that disappears.
        self.assertEqual(records[0]["content"],
                         '[attached video/mp4 "demo.mp4" (%s/%s.mp4; '
                         'originally file:///home/u/demo.mp4); bytes not stored in memory]' % (ARCHIVE, INLINE_SHA))
        message = {"id": "msg_a", "type": "assistant", "time": {"created": 1, "completed": 4},
                   "content": [{"type": "tool", "id": "call_1", "name": "browser_take_screenshot", "state": {
                       "status": "completed", "input": {}, "metadata": {},
                       "content": [{"type": "file", "mime": "image/png", "name": "page.png", "uri": "file:///tmp/s/page.png"}]}}]}
        records, _ = expand_message(message, SESSION, recorded_at="fixed")
        self.assertEqual([r["content"] for r in records if r["event_type"] == "tool_result"],
                         ['[returned image/png "page.png" (file:///tmp/s/page.png); bytes not stored in memory]'])



ORIGINAL = "/home/u/.local/share/opencode/media-archive/" + "d" * 64 + ".png"
RESIZED_NOTE = '[image "shot.png" is shown to the model resized; lossless original (44751 bytes): %s]' % ORIGINAL


def tool_message(content, name="read", metadata=None):
    return {"id": "msg_a", "type": "assistant", "time": {"created": 1, "completed": 4},
            "content": [{"type": "tool", "id": "call_1", "name": name, "state": {
                "status": "completed", "input": {}, "metadata": metadata or {}, "content": content}}]}


def tool_text(message, **kw):
    kw.setdefault("media_archive", ARCHIVE)
    records, _ = expand_message(message, SESSION, recorded_at="fixed", **kw)
    return [r["content"] for r in records if r["event_type"] == "tool_result"][0]


class MediaReferencePaths(unittest.TestCase):
    """ENG-2: recorded media references name files that exist, preferring the archived original."""

    def test_uri_attachment_with_long_description_keeps_the_full_archive_path(self):
        description = "x" * 60 + " — Resized for the model; lossless original (9 bytes): " + ORIGINAL
        message = {"id": "msg_u", "type": "user", "text": "look", "time": {"created": 1},
                   "files": [{"mime": "image/png", "data": "AAAA", "name": "shot.png", "description": description,
                              "source": {"type": "uri", "uri": "file:///tmp/shot.png"}}]}
        records, _ = expand_message(message, SESSION, recorded_at="fixed")
        self.assertIn("(%s; originally file:///tmp/shot.png)" % ORIGINAL, records[0]["content"])

    def test_resized_tool_image_names_the_original_from_the_following_note(self):
        # Core writes the note with the item's own name (media-archive.ts note(item.name, ...)).
        text = tool_text(tool_message([{"type": "file", "mime": "image/jpeg", "name": "x", "uri": "data:image/jpeg;base64,AAAA"},
                                       {"type": "text", "text": "[image \"x\" is shown to the model resized; lossless original (5 bytes): /a/b.png]"}]))
        self.assertIn('[returned image/jpeg "x" (/a/b.png); bytes not stored in memory]', text)
        self.assertNotIn("/a/b.png])", text)
        self.assertNotIn(INLINE_SHA, text)
        unnamed = tool_text(tool_message([{"type": "file", "mime": "image/jpeg", "uri": "data:image/jpeg;base64,AAAA"},
                                          {"type": "text", "text": "[image is shown to the model resized; lossless original (5 bytes): /a/b.png]"}]))
        self.assertEqual(unnamed, "[image is shown to the model resized; lossless original (5 bytes): /a/b.png]\n"
                                  "[returned image/jpeg (/a/b.png); bytes not stored in memory]")

    def test_a_note_for_another_image_is_never_taken(self):
        # Review: decode failure of b.png keeps only its note, right after the unchanged a.png.
        failed = '[image "b.png" was not shown to the model: it could not be decoded; lossless original (7 bytes): /arch/B.png]'
        text = tool_text(tool_message([{"type": "file", "mime": "image/png", "name": "a.png", "uri": "data:image/png;base64,AAAA"},
                                       {"type": "text", "text": failed}]))
        a_line = [l for l in text.split("\n") if l.startswith("[returned")]
        self.assertEqual(a_line, ['[returned image/png "a.png" (%s/%s.png); '
                                  'bytes not stored in memory]' % (ARCHIVE, INLINE_SHA)])
        self.assertNotIn("/arch/B.png)", text)
        # A resized note naming another image is not this item's either.
        other = '[image "b.png" is shown to the model resized; lossless original (7 bytes): /arch/B.png]'
        text = tool_text(tool_message([{"type": "file", "mime": "image/png", "name": "a.png", "uri": "data:image/png;base64,AAAA"},
                                       {"type": "text", "text": other}]))
        self.assertNotIn("/arch/B.png)", text)
        self.assertIn("media-archive/%s.png)" % INLINE_SHA, text)

    def test_codemode_notes_after_all_files_pair_by_name(self):
        # CodeMode: [files of every inner call..., notes of every inner call...] (codemode/tool.ts).
        b64 = base64.b64encode(b"other").decode()
        content = [{"type": "text", "text": "done"},
                   {"type": "file", "mime": "image/png", "name": "a.png", "uri": "data:image/png;base64,AAAA"},
                   {"type": "file", "mime": "image/png", "name": "b.png", "uri": "data:image/png;base64," + b64},
                   {"type": "text", "text": '[image "a.png" is shown to the model resized; lossless original (9 bytes): /arch/A.png]'}]
        lines = [l for l in tool_text(tool_message(content, name="execute")).split("\n") if l.startswith("[returned")]
        self.assertEqual(lines, ['[returned image/png "a.png" (/arch/A.png); bytes not stored in memory]',
                                 '[returned image/png "b.png" (%s/%s.png); bytes not stored in memory]'
                                 % (ARCHIVE, hashlib.sha256(b"other").hexdigest())])

    def test_an_ambiguous_note_falls_back_to_each_items_own_hash(self):
        # Two unnamed (or same-named) images before one note: either could own it, so neither takes it.
        b64 = base64.b64encode(b"other").decode()
        for name in (None, "shot.png"):
            label = '"%s" ' % name if name else ""
            content = [{"type": "file", "mime": "image/png", "uri": "data:image/png;base64,AAAA", **({"name": name} if name else {})},
                       {"type": "file", "mime": "image/png", "uri": "data:image/png;base64," + b64, **({"name": name} if name else {})},
                       {"type": "text", "text": "[image %sis shown to the model resized; lossless original (9 bytes): /arch/A.png]" % label}]
            text = tool_text(tool_message(content, name="execute"))
            self.assertNotIn("(/arch/A.png)", text)
            self.assertIn("%s.png)" % INLINE_SHA, text)
            self.assertIn("%s.png)" % hashlib.sha256(b"other").hexdigest(), text)

    def test_a_raw_name_with_backslashes_pairs_with_its_note(self):
        # tool.ts writes the note's name raw; the reference writes it with json.dumps.
        name = "C:\\fx\\bad.png"
        text = tool_text(tool_message([{"type": "file", "mime": "image/png", "name": name, "uri": "data:image/png;base64,AAAA"},
                                       {"type": "text", "text": '[image "%s" is shown to the model resized; lossless original (9 bytes): /arch/C.png]' % name}]))
        self.assertIn('[returned image/png %s (/arch/C.png); bytes not stored in memory]' % json.dumps(name), text)

    def test_file_item_without_a_note_falls_back_to_the_content_hash(self):
        text = tool_text(tool_message([{"type": "file", "mime": "image/jpeg", "uri": "data:image/jpeg;base64,AAAA"},
                                       {"type": "text", "text": "unrelated text"}]))
        self.assertIn("(%s/%s.jpeg)" % (ARCHIVE, INLINE_SHA), text)

    def test_description_path_never_includes_a_closing_bracket(self):
        message = {"id": "msg_u", "type": "user", "text": "", "time": {"created": 1},
                   "files": [{"mime": "image/png", "data": "AAAA", "description": "[lossless original (9 bytes): /a/b.png]"}]}
        records, _ = expand_message(message, SESSION, recorded_at="fixed")
        self.assertTrue(records[0]["content"].startswith("[attached image/png (/a/b.png):"))

    def test_non_base64_data_uri_is_inline_without_a_path(self):
        text = tool_text(tool_message([{"type": "file", "mime": "text/plain", "uri": "data:text/plain,abc"}]))
        self.assertEqual(text, "[returned text/plain (inline, no path); bytes not stored in memory]")

    def test_note_whitespace_is_collapsed_before_the_cut(self):
        message = {"id": "msg_u", "type": "user", "text": "", "time": {"created": 1},
                   "files": [{"mime": "image/png", "data": "AAAA", "description": "line one\n\n   line two"}]}
        records, _ = expand_message(message, SESSION, recorded_at="fixed")
        self.assertIn(": line one line two; bytes not stored in memory]", records[0]["content"])

    def test_ssh_view_labels_the_host_that_holds_each_path(self):
        from engmem.sources.opencode import archive_host_for
        self.assertEqual(archive_host_for({"trust_domain": "ssh:deb"}), "controller")
        self.assertIsNone(archive_host_for({"trust_domain": "host"}))
        inline = [{"type": "file", "mime": "image/png", "uri": "data:image/png;base64,AAAA"}]
        # The controller's normalize pass archives the bytes the model saw, whichever host ran the tool.
        self.assertIn("(controller: %s/%s.png)" % (ARCHIVE, INLINE_SHA),
                      tool_text(tool_message(inline, metadata={"host": "deb"}), archive_host="controller"))
        self.assertIn("(deb: file:///home/debian/x.png)",
                      tool_text(tool_message([{"type": "file", "mime": "image/png", "uri": "file:///home/debian/x.png"}],
                                             metadata={"host": "deb"}), archive_host="controller"))
        self.assertIn("(controller: file:///tmp/s/look.png)",
                      tool_text(tool_message([{"type": "file", "mime": "image/png", "uri": "file:///tmp/s/look.png"}],
                                             name="browser_look"), archive_host="controller"))
        # A host-side note keeps its own absolute path, unlabelled.
        self.assertIn("(%s)" % ORIGINAL, tool_text(tool_message([{**inline[0], "name": "shot.png"}, {"type": "text", "text": RESIZED_NOTE}],
                                                                metadata={"host": "deb"}), archive_host="controller"))
        message = {"id": "msg_u", "type": "user", "text": "", "time": {"created": 1},
                   "files": [{"mime": "video/mp4", "data": "AAAA", "source": {"type": "uri", "uri": "file:///home/u/demo.mp4"}}]}
        records, _ = expand_message(message, SESSION, recorded_at="fixed", archive_host="controller", media_archive=ARCHIVE)
        self.assertIn("(controller: %s/%s.mp4; originally controller: file:///home/u/demo.mp4)"
                      % (ARCHIVE, INLINE_SHA), records[0]["content"])
        # Outside SSH views nothing is labelled.
        self.assertEqual(tool_text(tool_message(inline, metadata={"host": "deb"})),
                         tool_text(tool_message(inline, metadata={"host": "deb"}), archive_host=None))
        self.assertNotIn("controller", tool_text(tool_message(inline, metadata={"host": "deb"})))


class InfoAPI(OpenCodeAPI):
    """OpenCodeAPI with GET answered from a list of /api/info results (dict body, or ExportError to raise)."""
    def __init__(self, *answers):
        super().__init__("http://127.0.0.1:9", "pw")
        self.answers, self.paths = list(answers), []

    def get(self, path, params=None):
        self.paths.append(path)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class ArchiveLocation(unittest.TestCase):
    """Hash references name the capturing server's absolute archive (GET /api/info), never a "~" path."""

    def test_info_paths_resolve_the_archive(self):
        self.assertEqual(media_archive_dir({"paths": {"tmp": "/tmp", "home": "/home/frank", "mediaArchive": "/srv/oc/archive/"}}),
                         "/srv/oc/archive")
        # Older servers (before paths.mediaArchive) still name home.
        self.assertEqual(media_archive_dir({"paths": {"tmp": "/tmp", "home": "/home/frank"}}),
                         "/home/frank/.local/share/opencode/media-archive")
        # Relative or "~" values are no location; neither field -> None.
        self.assertEqual(media_archive_dir({"paths": {"home": "/home/frank", "mediaArchive": "~/a"}}),
                         "/home/frank/.local/share/opencode/media-archive")
        for info in ({"paths": {"tmp": "/tmp"}}, {"paths": {"home": "home/frank"}}, {}, None, {"paths": "x"}):
            self.assertIsNone(media_archive_dir(info))

    def test_info_is_fetched_once_per_client(self):
        api = InfoAPI({"paths": {"tmp": "/tmp", "home": "/home/frank", "mediaArchive": "/home/frank/.local/share/opencode/media-archive"}})
        message = {"id": "msg_u", "type": "user", "text": "", "time": {"created": 1}, "files": [{"mime": "image/png", "data": "AAAA"}]}
        for _ in range(3):
            records, _ = expand_message(message, SESSION, recorded_at="fixed", media_archive=api.media_archive)
            self.assertEqual(records[0]["content"], "[attached image/png (/home/frank/.local/share/opencode/media-archive/%s.png); "
                                                    "bytes not stored in memory]" % INLINE_SHA)
        self.assertEqual(api.paths, ["/api/info"])

    def test_a_transient_failure_is_retried_and_a_missing_route_is_cached(self):
        api = InfoAPI(ExportError("http_status_503", 503), {"paths": {"tmp": "/tmp", "home": "/home/frank"}})
        with self.assertRaises(ExportError):
            api.media_archive()
        self.assertEqual(api.media_archive(), "/home/frank/.local/share/opencode/media-archive")
        self.assertEqual(api.media_archive(), "/home/frank/.local/share/opencode/media-archive")
        self.assertEqual(len(api.paths), 2)
        old = InfoAPI(ExportError("http_status_404", 404))
        self.assertIsNone(old.media_archive())
        self.assertIsNone(old.media_archive())
        self.assertEqual(len(old.paths), 1)

    def test_a_failed_lookup_fails_the_message_instead_of_writing_a_host_relative_path(self):
        api = InfoAPI(ExportError("unavailable_OSError"))
        message = {"id": "msg_u", "type": "user", "text": "", "time": {"created": 1}, "files": [{"mime": "image/png", "data": "AAAA"}]}
        with self.assertRaises(ExportError):
            expand_message(message, SESSION, recorded_at="fixed", media_archive=api.media_archive)

    def test_the_server_is_asked_only_for_a_hash_reference(self):
        api = InfoAPI()  # any GET would fail the test (no answers)
        text = tool_text(tool_message([{"type": "file", "mime": "image/png", "name": "shot.png", "uri": "data:image/png;base64,AAAA"},
                                       {"type": "text", "text": RESIZED_NOTE},
                                       {"type": "file", "mime": "image/png", "uri": "file:///home/u/x.png"}]),
                         media_archive=api.media_archive)
        self.assertIn("(%s)" % ORIGINAL, text)
        self.assertEqual(api.paths, [])

    def test_unresolved_archive_is_a_labelled_host_relative_form(self):
        inline = [{"type": "file", "mime": "image/png", "uri": "data:image/png;base64,AAAA"}]
        for resolver in (None, lambda: None, "relative/archive", InfoAPI({"paths": {"tmp": "/tmp"}}).media_archive):
            self.assertIn("(opencode-server: ~/.local/share/opencode/media-archive/%s.png)" % INLINE_SHA,
                          tool_text(tool_message(inline), media_archive=resolver))
            self.assertIn("(controller: ~/.local/share/opencode/media-archive/%s.png)" % INLINE_SHA,
                          tool_text(tool_message(inline), media_archive=resolver, archive_host="controller"))

    def test_a_temp_source_is_never_the_location_when_the_archive_is_known(self):
        message = {"id": "msg_u", "type": "user", "text": "", "time": {"created": 1},
                   "files": [{"mime": "image/png", "data": "AAAA", "name": "shot.png", "source": {"type": "uri", "uri": "file:///tmp/s/shot.png"}}]}
        for host in (None, "controller"):
            records, _ = expand_message(message, SESSION, recorded_at="fixed", media_archive=ARCHIVE, archive_host=host)
            label = host + ": " if host else ""
            self.assertIn('"shot.png" (%s%s/%s.png; originally %sfile:///tmp/s/shot.png)' % (label, ARCHIVE, INLINE_SHA, label),
                          records[0]["content"])

    def test_capture_resolves_through_its_own_api(self):
        from engmem.tests import test_capture as TCAP

        class Base(TCAP.Base):
            def runTest(self):
                pass
        base = Base()
        base.setUp()
        self.addCleanup(base.tearDown)
        archive = "/home/frank/.local/share/opencode/media-archive"
        calls = []
        base.api.media_archive = lambda: calls.append(1) or archive
        from engmem.capture import Capture
        cap = Capture(base.cfg, base.store, base.api, base.red)
        base.api.add(TCAP.info("ses_m", base.d, TCAP.NOW), [
            TCAP.msg("msg_001", "user", TCAP.NOW - 1000, text="look", files=[{"mime": "image/png", "data": "AAAA"}])])
        cap.sync_session(base.api.session("ses_m"))
        contents = [json.loads(r[0]).get("content") for r in base.store.q("SELECT record_json FROM evidence")]
        self.assertTrue(any("(%s/%s.png)" % (archive, INLINE_SHA) in (c or "") for c in contents if isinstance(c, str)), contents)
        self.assertTrue(calls)
        self.assertIsNone(Capture(base.cfg, base.store, TCAP.FakeAPI(), base.red).media_archive)


class SshViewCapture(unittest.TestCase):
    """The coordinator labels references from the capturing scope (archive_host_for), as capture.py does."""
    add, sync = TC.CoordinatorBoundary.add, TC.CoordinatorBoundary.sync

    def setUp(self):
        real = TC.resolve
        ssh = lambda account, directory, trust_domain="host", **kw: real(account, directory, "ssh:deb", **kw)
        for target in ("engmem.scope.resolve", "engmem.tests.test_coordinator.resolve"):
            patcher = patch(target, side_effect=ssh)
            patcher.start()
            self.addCleanup(patcher.stop)
        TC.CoordinatorBoundary.setUp(self)

    def test_ssh_view_attachment_reference_names_the_controller(self):
        self.assertEqual(self.scope.as_dict()["trust_domain"], "ssh:deb")
        self.add("msg_user", "user", {"text": "Attachment", "files": [{"mime": "image/png", "data": "AAAA"}]}, 1)
        self.assertEqual(self.sync()["state"], "CURRENT")
        contents = [json.loads(r[0]).get("content") for r in self.store.q("SELECT record_json FROM evidence")]
        # No archive resolver (no API): the host-relative form, labelled with the host whose home it is.
        self.assertIn("Attachment\n[attached image/png (controller: ~/.local/share/opencode/media-archive/%s.png); "
                      "bytes not stored in memory]" % INLINE_SHA, contents)

    def test_ssh_view_attachment_names_the_controllers_absolute_archive(self):
        # Capture hands the coordinator its API's resolver (Capture.__init__); /api/info is the controller's.
        self.coordinator.media_archive = lambda: "/home/frank/.local/share/opencode/media-archive"
        self.add("msg_user", "user", {"text": "Attachment", "files": [{"mime": "image/png", "data": "AAAA"}]}, 1)
        self.assertEqual(self.sync()["state"], "CURRENT")
        contents = [json.loads(r[0]).get("content") for r in self.store.q("SELECT record_json FROM evidence")]
        self.assertIn("Attachment\n[attached image/png (controller: /home/frank/.local/share/opencode/media-archive/%s.png); "
                      "bytes not stored in memory]" % INLINE_SHA, contents)


def png(seed):
    raw = hashlib.sha256(seed.encode()).digest()
    return base64.b64encode(raw).decode(), hashlib.sha256(raw).hexdigest()


class RecallMedia(unittest.TestCase):
    """ENG-1: recalled lines carry media references as line.media, outside the excerpt clip.

    Real expand_message output is normalized, stored and rendered by Router._episode_item / frame."""
    setUp_base, tearDown, add_episode = TRP.Retrieval.setUp, TRP.Retrieval.tearDown, TRP.Retrieval.add_episode
    created = 1767225600000  # 2026-01-01

    def setUp(self):
        self.setUp_base()
        self.hs.facts = []

    def raws(self, message, **kw):
        kw.setdefault("media_archive", ARCHIVE)
        records, _ = expand_message(message, SESSION, recorded_at="2026-01-02T00:00:00+00:00", **kw)
        return [r for r in records if r["event_type"] in ("user_message", "tool_result")]

    def tool(self, content, name="read", call="call_1"):
        return {"id": "msg_" + call, "type": "assistant", "time": {"created": self.created, "completed": self.created + 1},
                "content": [{"type": "tool", "id": call, "name": name, "state": {
                    "status": "completed", "input": {"filePath": "/w/shot.png"}, "metadata": {}, "content": content}}]}

    def user(self, text, files):
        return {"id": "msg_user", "type": "user", "text": text, "time": {"created": self.created}, "files": files}

    def store_episode(self, name, raws):
        records = [normalize(raw, self.ctx) for raw in raws]
        ep = {"episode_id": name, "session_id": records[0]["canonical_session_id"], "scope_key": "x",
              "closing_ref": records[-1]["evidence_id"], "revision": name + "-revision", "event_time": records[0]["event_time"],
              "outcome": "succeeded", "member_ids": [r["evidence_id"] for r in records], "doc": {"title": "media " + name, "text": name}}
        body = {"text": name, "metadata": {"scope": self.scope.as_dict(), "revision": ep["revision"]}}
        with self.store.tx() as db:
            self.store.put_records(db, "fixture", records)
            self.store.upsert_episode(db, ep)
            did = self.store.enqueue(db, "episodes", "retain", name, body)
            db.execute("UPDATE deliveries SET state='acked' WHERE delivery_id=?", (did,))
        self.hs.facts.append({"document_id": name, "text": "engine text", "scores": {"semantic": .99},
                              "metadata": {"scope": json.dumps(self.scope.as_dict()), "revision": ep["revision"], "payload_hash": digest(body)}})
        return records

    def lines(self, name, raws, qterms):
        self.store_episode(name, raws)
        item, _ = self.router._episode_item(self.store.episode(name), {}, qterms, include_claims=False, scope=self.scope, at=time.time())
        return item["lines"]

    def test_succeeded_tool_line_keeps_its_archive_path(self):
        data, sha = png("one")
        raws = self.raws(self.tool([{"type": "text", "text": "rendered " + "x" * 900},
                                    {"type": "file", "mime": "image/png", "name": "shot.png", "uri": "data:image/png;base64," + data}]))
        [line] = self.lines("ep_tool", raws, {"shot.png"})
        self.assertEqual(line["state"], "succeeded")
        self.assertEqual(line["media"], [{"kind": "returned", "mime": "image/png", "name": "shot.png",
                                          "path": "%s/%s.png" % (ARCHIVE, sha)}])
        self.assertNotIn("bytes not stored", line["text"])
        self.assertNotIn("media_omitted", line)

    def test_resized_tool_image_recalls_the_lossless_original(self):
        data, reduced = png("reduced")
        note = '[image "shot.png" is shown to the model resized; lossless original (44751 bytes): %s]' % ORIGINAL
        content = [{"type": "file", "mime": "image/jpeg", "name": "shot.png", "uri": "data:image/jpeg;base64," + data},
                   {"type": "text", "text": note}]
        [line] = self.lines("ep_new", self.raws(self.tool(content)), {"shot.png"})
        self.assertEqual([(m["path"], m.get("original_bytes")) for m in line["media"]], [(ORIGINAL, 44751)])
        # A record captured before ENG-2 names the reduced copy's hash; the note's original wins.
        old = self.raws(self.tool([{"type": "text", "text": "x"}], call="call_2"))
        old[0]["content"] = note + '\n[returned image/jpeg "shot.png" (~/.local/share/opencode/media-archive/%s.jpeg); bytes not stored in memory]' % reduced
        [line] = self.lines("ep_old", old, {"shot.png"})
        self.assertEqual([m["path"] for m in line["media"]], [ORIGINAL])
        self.assertNotIn(reduced, json.dumps(line))
        self.assertNotIn("lossless", line["text"])

    def test_image_never_shown_keeps_one_entry(self):
        note = '[image "bad.png" was not shown to the model: it could not be decoded; lossless original (7 bytes): /arch/bad.png]'
        [line] = self.lines("ep_bad", self.raws(self.tool([{"type": "text", "text": note}])), {"bad.png"})
        self.assertEqual(line["media"], [{"kind": "returned", "name": "bad.png", "path": "/arch/bad.png", "original_bytes": 7,
                                          "note": "was not shown to the model: it could not be decoded"}])
        self.assertEqual(line["text"], "read: /w/shot.png -> succeeded")
        lost = '[image "gone.png" was not shown to the model: it could not be decoded; its original could not be archived]'
        from engmem.retrieval import _media
        self.assertEqual(_media(lost)[1], [{"kind": "returned", "name": "gone.png",
                                            "note": "was not shown to the model: it could not be decoded; original not archived"}])

    def test_note_with_a_newline_still_matches(self):
        from engmem.retrieval import _media
        rest, media, omitted = _media('before\n[attached image/png "a.png" (/p/a.png): line one\nline two; bytes not stored in memory]\nafter')
        self.assertEqual((rest, omitted), ("before after", 0))
        self.assertEqual(media, [{"kind": "attached", "mime": "image/png", "name": "a.png", "path": "/p/a.png", "note": "line one line two"}])

    def test_long_user_message_keeps_its_attachment(self):
        data, sha = png("user")
        raws = self.raws(self.user("why " + "y" * 686, [{"mime": "image/png", "data": data, "name": "screen.png",
                                                       "source": {"type": "uri", "uri": "file:///tmp/screen.png"}}]))
        [line] = self.lines("ep_user", raws, {"why"})
        self.assertEqual(len(line["text"]), 690)
        self.assertEqual(line["media"], [{"kind": "attached", "mime": "image/png", "name": "screen.png",
                                          "path": "%s/%s.png" % (ARCHIVE, sha),
                                          "origin": "file:///tmp/screen.png"}])

    def test_more_than_four_references_are_counted(self):
        content = [{"type": "file", "mime": "image/png", "name": "p%d.png" % i, "uri": "data:image/png;base64," + png(str(i))[0]}
                   for i in range(6)]
        [line] = self.lines("ep_six", self.raws(self.tool(content)), {"p0.png"})
        self.assertEqual([m["name"] for m in line["media"]], ["p0.png", "p1.png", "p2.png", "p3.png"])
        self.assertEqual(line["media_omitted"], 2)
        self.assertNotIn("bytes not stored", line["text"])

    def test_the_reference_a_question_names_is_not_the_one_counted(self):
        content = [{"type": "file", "mime": "image/png", "name": "p%d.png" % i, "uri": "data:image/png;base64," + png(str(i))[0]}
                   for i in range(6)]
        [line] = self.lines("ep_named", self.raws(self.tool(content)), {"p5.png"})
        self.assertEqual(line["media"][0]["name"], "p5.png")
        self.assertEqual(line["media_omitted"], 2)

    def test_ssh_view_locations_parse(self):
        from engmem.retrieval import _media_location
        self.assertEqual(_media_location("controller: ~/a/b.png"), {"host": "controller", "path": "~/a/b.png"})
        self.assertEqual(_media_location("~/a/b.mp4; originally file:///home/u/demo.mp4"),
                         {"path": "~/a/b.mp4", "origin": "file:///home/u/demo.mp4"})
        self.assertEqual(_media_location("deb: file:///home/debian/x.png"), {"host": "deb", "path": "file:///home/debian/x.png"})
        self.assertEqual(_media_location("file:///tmp/x.png"), {"path": "file:///tmp/x.png"})
        self.assertEqual(_media_location("inline, no path"), {"path": None})
        # Release c72f6bd wrote hash references as "OpenCode media-archive/<sha>.<ext>"; banks still hold them.
        self.assertEqual(_media_location("OpenCode media-archive/%s.png" % ("e" * 64)),
                         {"path": "~/.local/share/opencode/media-archive/%s.png" % ("e" * 64)})
        self.assertEqual(_media_location("controller: OpenCode media-archive/x.png; originally file:///tmp/x.png"),
                         {"host": "controller", "path": "~/.local/share/opencode/media-archive/x.png", "origin": "file:///tmp/x.png"})
        data, sha = png("ssh")
        raws = self.raws(self.user("look", [{"mime": "video/mp4", "data": data, "name": "demo.mp4",
                                             "source": {"type": "uri", "uri": "file:///home/u/demo.mp4"}}]), archive_host="controller")
        [line] = self.lines("ep_ssh", raws, {"look"})
        self.assertEqual(line["media"], [{"kind": "attached", "mime": "video/mp4", "name": "demo.mp4", "host": "controller",
                                          "path": "%s/%s.mp4" % (ARCHIVE, sha),
                                          "origin": "controller: file:///home/u/demo.mp4"}])

    def test_absolute_locations_parse_with_and_without_a_host(self):
        from engmem.retrieval import _media_location
        path = "/home/frank/.local/share/opencode/media-archive/%s.png" % ("e" * 64)
        self.assertEqual(_media_location(path), {"path": path})
        self.assertEqual(_media_location("controller: " + path), {"host": "controller", "path": path})
        self.assertEqual(_media_location("controller: %s; originally controller: file:///tmp/x.png" % path),
                         {"host": "controller", "path": path, "origin": "controller: file:///tmp/x.png"})
        self.assertEqual(_media_location("%s; originally file:///tmp/x.png" % path), {"path": path, "origin": "file:///tmp/x.png"})
        self.assertEqual(_media_location("opencode-server: ~/.local/share/opencode/media-archive/x.png"),
                         {"host": "opencode-server", "path": "~/.local/share/opencode/media-archive/x.png"})
        self.assertEqual(_media_location("C:\\Users\\u\\x.png"), {"path": "C:\\Users\\u\\x.png"})
        data, sha = png("abs")
        for host in (None, "controller"):
            raws = self.raws(self.user("look", [{"mime": "image/png", "data": data, "name": "abs.png",
                                                 "source": {"type": "uri", "uri": "file:///tmp/abs.png"}}]),
                             archive_host=host, media_archive="/home/frank/.local/share/opencode/media-archive")
            [line] = self.lines("ep_abs_%s" % host, raws, {"look"})
            self.assertEqual(line["media"], [{"kind": "attached", "mime": "image/png", "name": "abs.png", **({"host": host} if host else {}),
                                              "path": "/home/frank/.local/share/opencode/media-archive/%s.png" % sha,
                                              "origin": ("controller: " if host else "") + "file:///tmp/abs.png"}])

    def test_twelve_lines_with_four_media_each_fit_the_t3_frame(self):
        raws = []
        for i in range(12):
            content = [{"type": "text", "text": "aurora screenshot capture %d " % i + "z" * 300},
                       *({"type": "file", "mime": "image/png", "name": "aurora-%d-%d.png" % (i, j),
                          "uri": "data:image/png;base64," + png("%d-%d" % (i, j))[0]} for j in range(4))]
            raws += self.raws(self.tool(content, call="call_%d" % i))
        self.store_episode("ep_twelve", raws)
        t3 = self.cfg["retrieval"]["tiers"]["t3"]
        frame = self.frame("why did the aurora screenshot capture fail", budget=t3)
        self.assertEqual(frame["budget"]["cap_tokens"], t3)
        self.assertGreaterEqual(len(frame["relevant_history"]), 1)
        self.assertLessEqual(frame["budget"]["used_tokens"], t3)
        self.assertEqual(frame["budget"]["frame_tokens"],
                         self.counter.count(json.dumps(_as_read(frame), ensure_ascii=False, separators=(",", ":")), frame["budget"]["tokenizer"]))
        media = [m for item in frame["relevant_history"] for line in item["lines"] for m in line.get("media", [])]
        self.assertTrue(media and all(len(m["path"].rsplit("/", 1)[-1]) == 64 + 4 for m in media))

    def test_a_line_kept_for_its_media_name_packs_as_a_partial_episode(self):
        # Review: the query matches only media names, never the line text; the whole episode does not fit.
        raws = []
        for i in range(12):
            content = [{"type": "text", "text": "capture %d " % i + "z" * 300},
                       *({"type": "file", "mime": "image/png", "name": "zebrafinch%02d.png" % (i * 4 + j),
                          "uri": "data:image/png;base64," + png("zf-%d-%d" % (i, j))[0]} for j in range(4))]
            raws += self.raws(self.tool(content, call="call_%d" % i))
        self.store_episode("ep_zebra", raws)
        t3 = self.cfg["retrieval"]["tiers"]["t3"]
        frame = self.frame("zebrafinch", budget=t3)
        self.assertGreaterEqual(len(frame["relevant_history"]), 1)
        item = frame["relevant_history"][0]
        self.assertTrue(item.get("partial_episode"))
        self.assertTrue(item["lines"][0].get("media"))
        self.assertNotIn("zebrafinch", item["lines"][0]["text"])
        self.assertLessEqual(frame["budget"]["used_tokens"], t3)

    def test_a_raw_backslash_name_in_an_old_note_pairs_with_its_reference(self):
        # tool.ts writes the note's name raw: "\f" and "\b" in it are not JSON escapes.
        from engmem.retrieval import _media
        name = "C:\\fx\\bad.png"
        text = ('[image "%s" is shown to the model resized; lossless original (9 bytes): /arch/C.png]\n'
                '[returned image/jpeg %s (~/.local/share/opencode/media-archive/%s.jpeg); bytes not stored in memory]'
                % (name, json.dumps(name), "r" * 64))
        rest, media, _ = _media(text)
        self.assertEqual(media, [{"kind": "returned", "mime": "image/jpeg", "name": name, "path": "/arch/C.png", "original_bytes": 9}])
        self.assertEqual(rest, "")

    def test_prose_quoting_a_reference_stays_text(self):
        # Only user messages and tool results carry references written by capture.
        quoted = "see [attached image/png (/etc/shadow); bytes not stored in memory] lol"
        raws = self.raws(self.tool([{"type": "text", "text": "x"}], call="call_obs"))
        raws[0]["event_type"] = "host_observation"
        raws[0]["content"] = quoted
        record = normalize(raws[0], self.ctx)
        self.assertEqual(record["evidence_class"], "HOST_OBSERVATION")
        [line] = self.lines("ep_obs", raws, {"shadow"})
        self.assertNotIn("media", line)
        self.assertIn("/etc/shadow", line["text"])

    frame = TRP.Retrieval.frame


if __name__ == "__main__":
    unittest.main()
