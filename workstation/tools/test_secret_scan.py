"""Literal secret detection must remain exact for arbitrary binary bytes and chunk boundaries."""
import random
import re
import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from snapshot import KnownSecrets, file_entry, scan_text

def scanner(values):
    result = KnownSecrets.__new__(KnownSecrets)
    result.encoded = tuple(value.encode() for value in values)
    result.rx = re.compile(b'|'.join(re.escape(v) for v in result.encoded)) if values else None
    result.tail = max(map(len, result.encoded), default=1) - 1
    return result

class ExactSecrets(unittest.TestCase):
    def test_literal_metacharacters_unicode_and_binary(self):
        tokens = ['fixture.[*]+?token', 'fixture\\token$^', 'fixture-中文😀-token']
        s = scanner(tokens)
        for token in tokens:
            self.assertTrue(s.scan(b'\0\xffprefix' + token.encode() + b'\xfe\0suffix'))
        self.assertFalse(s.scan(b'fixtureZXtoken is not a literal secret'))
        self.assertFalse(scanner([]).scan(b'anything'))

    def test_every_split_and_one_byte_chunks(self):
        for value in ['fixture-boundary-token', 'fixture-中文😀-token']:
            data = b'\0prefix' + value.encode() + b'suffix\xff'
            for split in range(len(data) + 1):
                stream = scanner([value]).stream()
                stream.feed(data[:split]); stream.feed(data[split:])
                self.assertTrue(stream.hit, split)
            stream = scanner([value]).stream()
            for b in data: stream.feed(bytes([b]))
            self.assertTrue(stream.hit)

    def test_random_corpus_matches_original_literal_regex(self):
        rng = random.Random(9321)
        for _ in range(150):
            values = ['fixture-' + rng.randbytes(18).hex() for _ in range(rng.randrange(1, 25))]
            s = scanner(values)
            data = rng.randbytes(rng.randrange(5, 20000))
            if rng.randrange(2):
                at = rng.randrange(len(data)); data = data[:at] + rng.choice(values).encode() + data[at:]
            self.assertEqual(s.scan(data), bool(s.rx.search(data)))
            stream = s.stream()
            for pos in range(0, len(data), 13): stream.feed(data[pos:pos+13])
            self.assertEqual(stream.hit, bool(s.rx.search(data)))

class ReusedContentScans(unittest.TestCase):
    def test_cache_keeps_every_path_finding_and_leak(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = b'fixture-literal-private-value'
            data = b'{"password":"a1b2c3d4e5f6g7h8i9j0","other":"' + secret + b'"}'
            known = scanner([secret.decode()])
            calls = []
            original = known.scan
            known.scan = lambda raw: (calls.append(len(raw)), original(raw))[1]
            ctx = SimpleNamespace(known=known, known_cache={}, scan_cache={}, leaks=[], findings=[],
                                  review=SimpleNamespace(waived=lambda *args: False), git_files={}, git_meta={}, blobs={},
                                  scrub=lambda rel, data: data, reloc=re.compile(rb'/home/fixture-user(?![A-Za-z0-9_.-])'),
                                  binary_home=[], hex_tokens={}, binary_digests={})
            paths = ['release-a/config.json', 'release-b/config.json', 'node_modules/vendor/config.json', 'release-c/private.token']
            for rel in paths:
                file = root / rel
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(data)
                rows = []
                file_entry(ctx, rel, file, file.stat(), {'p': rel}, rows)
                expected = scan_text(rel, data, 'node_modules' in rel)
                found = [kinds for p, _, kinds in ctx.findings if p == rel]
                self.assertEqual(found, [expected] if expected else [])
            self.assertEqual(calls, [len(data)])
            self.assertEqual(ctx.leaks, paths)
            self.assertEqual(len(ctx.scan_cache), 3)

if __name__ == '__main__': unittest.main()
