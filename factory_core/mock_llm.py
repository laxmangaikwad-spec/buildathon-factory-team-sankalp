"""A scripted fake model, used only by `factory.py selftest`. It knows the bundled sample repo.

It lets you test the whole pipeline (git guard, tools, parsers, retries, reporting) with no real model.
Set MOCK_BUG=1 to make the implementer write a buggy first version, so the fix loop is exercised.
"""
import json
import os
import re
import sys

GOOD = '''def word_count(text):
    """Return the number of words in text. Words are separated by whitespace."""
    if text is None:
        raise ValueError("text must not be None")
    return len(text.split())
'''

BAD = '''def word_count(text):
    """Return the number of words in text."""
    return len(text)
'''

TEST = '''import unittest

from textutils import word_count


class WordCountTest(unittest.TestCase):
    def test_counts_words(self):
        self.assertEqual(word_count("hello big world"), 3)

    def test_empty_text_has_no_words(self):
        self.assertEqual(word_count(""), 0)

    def test_extra_spaces_are_ignored(self):
        self.assertEqual(word_count("  a   b  "), 2)

    def test_none_is_rejected(self):
        with self.assertRaises(ValueError):
            word_count(None)
'''


CHARS = '''def char_count(text):
    """Return the number of characters in text, spaces included."""
    if text is None:
        raise ValueError("text must not be None")
    return len(text)
'''

CHARS_TEST = '''import unittest

from textutils import char_count


class CharCountTest(unittest.TestCase):
    def test_counts_characters(self):
        self.assertEqual(char_count("abc"), 3)

    def test_spaces_count(self):
        self.assertEqual(char_count("a b"), 3)

    def test_none_is_rejected(self):
        with self.assertRaises(ValueError):
            char_count(None)
'''

# Second scenario (a GitHub issue in the session selftest): add char_count. MOCK_ASK=1 makes the planner
# ask a blocking question first, so the ask-a-human flow is exercised.
FEATURES = {
    "word_count": {"module": "textutils/stats.py", "code": GOOD, "test_path": "tests/test_stats.py", "test": TEST,
                   "import": "from .stats import word_count", "title": "Add word_count to textutils",
                   "acceptance": ["word_count('hello big world') == 3", "word_count('') == 0",
                                  "extra whitespace is ignored", "None raises ValueError"]},
    "char_count": {"module": "textutils/chars.py", "code": CHARS, "test_path": "tests/test_chars.py", "test": CHARS_TEST,
                   "import": "from .chars import char_count", "title": "Add char_count to textutils",
                   "acceptance": ["char_count('abc') == 3", "spaces count as characters", "None raises ValueError"]},
}


class MockLLM:
    def __init__(self):
        self.bug = os.environ.get("MOCK_BUG") == "1"

    def chat(self, role, messages, tools):
        sys_text = messages[0]["content"]
        m = re.search(r"\[\[ROLE:(\w+)\]\]", sys_text)
        r = m.group(1) if m else role
        n = sum(1 for x in messages if x["role"] == "tool" or (x["role"] == "user" and x["content"].startswith("TOOL RESULT")))
        first_user = messages[1]["content"]
        kind, a, b = self.script(r, n, first_user)
        if kind == "final":
            return {"content": json.dumps(a), "tool_calls": []}
        if tools is not None:  # native tool calling
            return {"content": "", "tool_calls": [{"id": "call_%d" % n, "name": a, "arguments": b}]}
        return {"content": "```tool\n%s\n```" % json.dumps({"tool": a, "args": b}), "tool_calls": []}

    def script(self, r, n, user):
        if "char_count" in user and r in ("planner", "implementer", "tester"):
            return self.script_chars(r, n, user)
        py = '"%s"' % sys.executable
        if r == "discover":
            return "final", {"stack": "unittest", "test_cmd": py + " -m unittest discover", "notes": "mock"}, None
        if r == "understand":
            if n == 0:
                return "tool", "list_dir", {"path": ".", "depth": 2}
            return "final", {
                "layout": "A tiny Python package textutils with unittest tests under tests/.",
                "conventions": ["one function per module", "functions exported in textutils/__init__.py", "unittest style tests"],
                "similar_features": [{"name": "slugify", "files": ["textutils/slugify.py", "tests/test_slugify.py", "does/not/exist.py"]}],
                "test_style": "unittest classes in tests/test_<module>.py",
                "likely_files": ["textutils/stats.py", "textutils/__init__.py"]}, None
        if r == "planner":
            if n == 0:
                return "tool", "read_file", {"path": "textutils/__init__.py"}
            return "final", {"summary": "add word_count", "assumptions": ["words are whitespace separated"], "tasks": [
                {"id": 1, "title": "Add word_count to textutils", "files": ["textutils/stats.py", "textutils/__init__.py"],
                 "acceptance": ["word_count('hello big world') == 3", "word_count('') == 0",
                                "extra whitespace is ignored", "None raises ValueError"],
                 "tests_to_add": ["counts, empty, spaces, None"], "depends_on": []}]}, None
        if r == "implementer":
            fixing = "Fix the problems listed below" in user
            if fixing:
                if n == 0:
                    return "tool", "write_file", {"path": "textutils/stats.py", "content": GOOD}
                return "final", {"summary": "fixed word_count", "notes": ""}, None
            if n == 0:
                return "tool", "read_file", {"path": "textutils/__init__.py"}
            if n == 1:
                return "tool", "replace_in_file", {"path": "textutils/__init__.py", "old": "from .slugify import slugify",
                                                    "new": "from .slugify import slugify\nfrom .stats import word_count"}
            if n == 2:
                return "tool", "write_file", {"path": "textutils/stats.py", "content": BAD if self.bug else GOOD}
            if n == 3 and os.environ.get("MOCK_BREAK") == "1":  # sabotage an existing feature
                return "tool", "write_file", {"path": "textutils/slugify.py", "content": "def slugify(text):\n    return ''\n"}
            return "final", {"task_id": 1, "files_changed": ["textutils/stats.py", "textutils/__init__.py"],
                             "summary": "added word_count", "notes": ""}, None
        if r == "tester":
            if n == 0:
                return "tool", "read_file", {"path": "tests/test_slugify.py"}
            if n == 1:
                return "tool", "write_file", {"path": "tests/test_stats.py", "content": TEST}
            if n == 2:
                return "tool", "run_command", {"command": py + " -m unittest discover"}
            return "final", {"tests_added": ["tests/test_stats.py::WordCountTest"], "result": {"passed": 4, "failed": 0},
                             "suspected_code_bugs": []}, None
        if r == "reviewer":
            return "final", {"checks": [
                {"rule": "Every acceptance criterion is implemented", "result": "pass", "evidence": "", "fix": "", "blocking": False},
                {"rule": "No existing test was changed", "result": "pass", "evidence": "", "fix": "", "blocking": False},
                {"rule": "New behaviour has tests", "result": "pass", "evidence": "", "fix": "", "blocking": False}],
                "blocking_count": 0}, None
        return "final", {"error": "mock does not know role %s" % r}, None

    def script_chars(self, r, n, user):
        f = FEATURES["char_count"]
        py = '"%s"' % sys.executable
        if r == "planner":
            plan = {"summary": "add char_count", "assumptions": ["text is a Python str"], "tasks": [
                {"id": 1, "title": f["title"], "files": [f["module"], "textutils/__init__.py"],
                 "acceptance": f["acceptance"], "tests_to_add": ["counts, spaces, None"], "depends_on": []}]}
            if os.environ.get("MOCK_ASK") == "1" and "CLARIFICATIONS FROM THE HUMAN" not in user:
                plan["questions"] = [{"question": "Should spaces count as characters?",
                                      "assumed_answer": "Yes, every character counts, spaces included",
                                      "why": "the issue does not say, and it changes the result for 'a b'",
                                      "blocking": True}]
            return "final", plan, None
        if r == "implementer":
            if n == 0:
                return "tool", "read_file", {"path": "textutils/__init__.py"}
            if n == 1:
                return "tool", "replace_in_file", {"path": "textutils/__init__.py", "old": "from .slugify import slugify",
                                                    "new": "from .slugify import slugify\n" + f["import"]}
            if n == 2:
                return "tool", "write_file", {"path": f["module"], "content": f["code"]}
            return "final", {"task_id": 1, "files_changed": [f["module"], "textutils/__init__.py"],
                             "summary": "added char_count", "notes": ""}, None
        # tester
        if n == 0:
            return "tool", "write_file", {"path": f["test_path"], "content": f["test"]}
        if n == 1:
            return "tool", "run_command", {"command": py + " -m unittest discover"}
        return "final", {"tests_added": [f["test_path"] + "::CharCountTest"], "result": {"passed": 3, "failed": 0},
                         "suspected_code_bugs": []}, None
