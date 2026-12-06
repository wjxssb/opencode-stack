"""_excerpt_start with a question term longer than the window it scores (2026-11-14: KeyError, the recall answered 'unavailable')."""
import unittest

from engmem.retrieval import _excerpt_start


class ExcerptWindow(unittest.TestCase):
    def test_a_term_longer_than_the_window(self):
        long = "/very/long/path/to/some/file/that/is/longer/than/the/window/limit.txt"
        self.assertEqual(_excerpt_start("x" * 50 + long + "y" * 50 + " file", [long, "file"], 40) >= 0, True)


if __name__ == "__main__":
    unittest.main()
