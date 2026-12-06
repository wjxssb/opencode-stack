"""What a service holds in memory: one tokenizer per file while something uses it, and only the frame tokenizers in use."""
import gc
import json
import tempfile
import unittest
from pathlib import Path

from tokenizers import Tokenizer
from tokenizers.models import WordLevel

from engmem import memtrim, retrieval_models
from engmem.tokens import TokenCounter


class Report(unittest.TestCase):
    def test_what_each_attribute_holds_is_counted_once_and_named(self):
        class Inner:  # a service one level down
            def __init__(self):
                self.cache = {n: 'x' * 1000 + str(n) for n in range(2000)}
        Inner.__module__ = 'engmem.fake'
        class Root:
            def __init__(self):
                self.inner, self.small = Inner(), [1]
                self.shared = self.inner.cache
        found = memtrim.holders({'root': Root()})
        self.assertGreater(found['root.inner.cache'] + found['root.shared'], 2_000_000)
        self.assertLess(min(found['root.inner.cache'], found['root.shared']), 1000)
        self.assertLess(found['root.small'], 1000)

    def test_services_that_hold_each_other_end(self):
        class Service:
            pass
        Service.__module__ = 'engmem.fake'
        one, two = Service(), Service()
        one.other, two.other, two.cache = two, one, ['x' * 2000]
        self.assertGreater(memtrim.holders({'one': one})['one.other.cache'], 2000)


class Held(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = Path(self.dir.name)

    def tokenizer(self, name):
        path = self.root / f'{name}.json'
        Tokenizer(WordLevel({'a': 0, '[UNK]': 1}, unk_token='[UNK]')).save(str(path))
        return path

    def test_two_models_on_one_file_share_its_tokenizer_until_the_last_lets_go(self):
        path = self.tokenizer('t')
        first = retrieval_models._tokenizer(path, 512)
        second = retrieval_models._tokenizer(path, 512)
        self.assertIs(first, second)
        self.assertIsNot(first, retrieval_models._tokenizer(self.tokenizer('other'), 512))
        self.assertIsNot(first, retrieval_models._tokenizer(path, 64))
        del first
        gc.collect()
        self.assertIn((str(path), 512), retrieval_models._tokenizers)
        del second
        gc.collect()
        self.assertNotIn((str(path), 512), retrieval_models._tokenizers)

    def test_the_default_stays_and_only_one_other_family_is_held(self):
        config = {'tokenizer': {'families': {name: {'path': str(self.tokenizer(name))} for name in ('main', 'b', 'c')}}}
        path = self.root / 'config.json'
        path.write_text(json.dumps(config))
        counter = TokenCounter(path, default_family='main')
        counter._load('main')
        counter._load('b')
        self.assertEqual(set(counter.cache), {'main', 'b'})
        counter._load('c')
        self.assertEqual(set(counter.cache), {'main', 'c'})
        self.assertEqual(counter.count('a', 'b'), 1)
        self.assertEqual(set(counter.cache), {'main', 'b'})

    def test_one_arena_cannot_fail_a_service(self):
        memtrim.one_arena()
        memtrim.trim()


if __name__ == '__main__':
    unittest.main()
