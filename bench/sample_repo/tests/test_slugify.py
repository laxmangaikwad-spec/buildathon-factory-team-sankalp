import unittest

from textutils import slugify


class SlugifyTest(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(slugify("Hello World"), "hello-world")

    def test_symbols(self):
        self.assertEqual(slugify("  A & B!  "), "a-b")
