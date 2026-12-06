from __future__ import annotations

import asyncio
import unittest

from asrnode import protocol as P


class FramingTest(unittest.IsolatedAsyncioTestCase):
    async def test_round_trip(self) -> None:
        reader = asyncio.StreamReader()
        reader.feed_data(P.encode_json({"type": "x", "text": "把 V100"}) + P.encode_audio(b"\x01\x02" * 320))
        reader.feed_eof()
        kind, payload = await P.read_frame(reader)
        self.assertEqual((kind, P.parse_json(payload)["text"]), (P.T_JSON, "把 V100"))
        kind, payload = await P.read_frame(reader)
        self.assertEqual((kind, len(payload)), (P.T_AUDIO, P.FRAME_BYTES))
        self.assertIsNone(await P.read_frame(reader))

    async def test_truncated_and_bad(self) -> None:
        for data, code in ((b"J\x00\x00", "BAD_FRAME"), (b"J\x00\x00\x00\x09{}", "BAD_FRAME"),
                           (b"Q\x00\x00\x00\x00", "BAD_FRAME"), (b"A\x00\x01\x00\x01", "FRAME_TOO_LARGE")):
            reader = asyncio.StreamReader()
            reader.feed_data(data)
            reader.feed_eof()
            with self.assertRaises(P.ProtocolError) as ctx:
                await P.read_frame(reader)
            self.assertEqual(ctx.exception.code, code)
        for payload in (b"\xff", b"[]", b'{"type":1}'):
            with self.assertRaises(P.ProtocolError) as ctx:
                P.parse_json(payload)
            self.assertEqual(ctx.exception.code, "BAD_MESSAGE")


class RulesTest(unittest.TestCase):
    def test_negotiate(self) -> None:
        self.assertEqual(P.negotiate([1]), 1)
        self.assertEqual(P.negotiate([3, 1]), 1)
        for bad, code in (([2], "PROTOCOL_UNSUPPORTED"), ("1", "BAD_MESSAGE"), ([True], "BAD_MESSAGE"), (None, "BAD_MESSAGE")):
            with self.assertRaises(P.ProtocolError) as ctx:
                P.negotiate(bad)
            self.assertEqual(ctx.exception.code, code)

    def test_tokens(self) -> None:
        token = P.new_token()
        self.assertGreaterEqual(len(token), 43)
        self.assertTrue(P.token_matches(token, token))
        for given in (None, "", token[:-1], token + "x", 5):
            self.assertFalse(P.token_matches(given, token))
        self.assertFalse(P.token_matches(token, None))
        self.assertFalse(P.token_matches("", ""))

    def test_error_table(self) -> None:
        for code in P.ERRORS:
            self.assertRegex(code, r"^[A-Z][A-Z0-9_]+$")
            message = P.error_message(code)
            self.assertEqual((message["retryable"], message["fatal"]), P.ERRORS[code])

    def test_error_table_matches_the_document(self) -> None:
        import os
        import re
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "PROTOCOL.md")
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        rows = re.findall(r"^\| `([A-Z_]+)` \| (yes|no) \| (yes|no) \|", text, re.M)
        self.assertEqual({code: (r == "yes", f == "yes") for code, r, f in rows}, P.ERRORS)
        for key in P.LOG_KEYS:
            self.assertIn(f"`{key}`", text)
        for name, value in P.LIMITS.items():
            self.assertIn(f'"{name}":{value}', text)

    def test_flags_as_one_word_for_the_log(self) -> None:
        self.assertIn("TOKEN_BUDGET", P.FLAGS)
        self.assertIsNone(P.flags_word([]))
        self.assertIsNone(P.flags_word(None))
        self.assertEqual(P.flags_word(["NO_SPEECH"]), "NO_SPEECH")
        self.assertEqual(P.flags_word(["TOKEN_BUDGET", "made up", "FORCED_CUT"]), "TOKEN_BUDGET.FORCED_CUT")
        self.assertRegex(P.flags_word(list(P.FLAGS)), P.ID_RE)      # every flag at once still fits a log value
        for flag in P.FLAGS:
            self.assertIn(f"`{flag}`", open(__file__.replace("tests/test_protocol.py", "PROTOCOL.md"), encoding="utf-8").read())

    def test_start_defaults_and_limits(self) -> None:
        params = P.validate_start({"type": "start"})
        self.assertEqual((params["language"], params["vocabulary"], params["partials"], params["tier"]), ("auto", [], True, "auto"))
        self.assertTrue(params["session"].startswith("s-"))
        with self.assertRaises(P.ProtocolError) as ctx:
            P.validate_start({"vocabulary": ["字" * 700]})
        self.assertEqual(ctx.exception.code, "VOCABULARY_TOO_LARGE")
        self.assertEqual(P.validate_transcribe({"audio": {"bytes": 64}})["allow_fallback"], False)
        self.assertEqual(P.validate_transcribe({"audio": {"bytes": 64}})["tier"], "gpu")

    def test_joint(self) -> None:
        self.assertEqual(P.joint("run checkpoint", "now"), " now")
        self.assertEqual(P.joint("跑一遍", "checkpoint"), "checkpoint")
        self.assertEqual(P.joint("checkpoint", "之后"), "之后")
        self.assertEqual(P.joint("", "OpenCode"), "OpenCode")
        self.assertEqual(P.joint("V100", "2 个"), " 2 个")

    def test_identity_digest_ignores_load_time(self) -> None:
        record = {"tier": "gpu", "model": "m", "dtype": "float16", "loaded_at": "a"}
        other = dict(record, loaded_at="b", digest="x", type="identity")
        self.assertEqual(P.identity_digest(record), P.identity_digest(other))
        self.assertNotEqual(P.identity_digest(record), P.identity_digest(dict(record, dtype="float32")))


if __name__ == "__main__":
    unittest.main()
