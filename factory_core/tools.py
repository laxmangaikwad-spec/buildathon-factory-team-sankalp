"""Sandboxed tools given to the agents. Everything stays inside the repo folder."""
import os
import re

from .util import is_test_path, run_shell, tail

SKIP_DIRS = {".git", "node_modules", "target", "build", "dist", "__pycache__", ".venv", "venv",
             ".gradle", "bin", "obj", ".idea", ".vscode", ".pytest_cache", ".next", "coverage"}
DENY = [r"\bgit\s+(push|commit|reset|checkout|clean|rebase|merge|stash|branch|tag|add)\b",
        r"\brm\s+-rf?\s+(/|~|\*|\.)", r"\bsudo\b", r"\bshutdown\b", r"\bmkfs\b", r"\bformat\s+[a-z]:",
        r"\bdel\s+/s", r"\brmdir\s+/s", r"Remove-Item\s+.*-Recurse", r"curl\s+[^|]*\|\s*(sh|bash)",
        r"\bwget\b.*\|\s*(sh|bash)"]

SPECS = {
    "list_dir": {
        "description": "List files and folders. Use depth 2-3 to see structure.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "folder relative to the repo, default '.'"},
            "depth": {"type": "integer", "description": "1-4, default 1"}}, "required": []}},
    "read_file": {
        "description": "Read a text file with line numbers. Use start_line/end_line for big files.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}},
            "required": ["path"]}},
    "search": {
        "description": "Regex search across files. Returns file:line: text.",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string"}, "path": {"type": "string", "description": "folder, default '.'"},
            "glob": {"type": "string", "description": "file name filter such as *.py"}}, "required": ["pattern"]}},
    "write_file": {
        "description": "Create or overwrite a whole file. Provide the complete content.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}},
    "replace_in_file": {
        "description": "Replace one exact piece of text in a file. 'old' must occur exactly once.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}},
            "required": ["path", "old", "new"]}},
    "run_command": {
        "description": "Run a shell command in the repo folder (build, test, quick checks). Output is cut to the last lines.",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}},
}


class Toolbox:
    def __init__(self, repo, cfg, can_write=False, can_run=False, protected=None, write_filter=None):
        self.repo = os.path.abspath(repo)
        self.cfg = cfg
        self.can_write = can_write
        self.can_run = can_run
        self.protected = set(protected or [])
        self.write_filter = write_filter
        self.written = set()
        self.calls = 0

    # -- catalogue ------------------------------------------------------
    def names(self):
        n = ["list_dir", "read_file", "search"]
        if self.can_write:
            n += ["write_file", "replace_in_file"]
        if self.can_run:
            n += ["run_command"]
        return n

    def specs(self):
        return [dict(name=n, **SPECS[n]) for n in self.names()]

    def describe(self):
        lines = []
        for s in self.specs():
            props = ", ".join("%s%s" % (k, "" if k in s["parameters"].get("required", []) else "?")
                              for k in s["parameters"]["properties"])
            lines.append("- %s(%s): %s" % (s["name"], props, s["description"]))
        return "\n".join(lines)

    # -- helpers --------------------------------------------------------
    def _abs(self, rel):
        rel = (rel or ".").replace("\\", "/").lstrip("/")
        p = os.path.abspath(os.path.join(self.repo, rel))
        if os.path.commonpath([p, self.repo]) != self.repo:
            raise ValueError("path is outside the repository")
        parts = os.path.relpath(p, self.repo).replace("\\", "/").split("/")
        if parts[0] == ".git":
            raise ValueError("the .git folder is off limits")
        return p

    def _rel(self, p):
        return os.path.relpath(p, self.repo).replace("\\", "/")

    # -- dispatch -------------------------------------------------------
    def call(self, name, args):
        self.calls += 1
        if name not in self.names():
            return "ERROR: unknown or not allowed tool '%s'. Allowed: %s" % (name, ", ".join(self.names()))
        if not isinstance(args, dict) or "_raw" in args:
            return "ERROR: the tool arguments were not valid JSON. Send a JSON object."
        try:
            return getattr(self, "t_" + name)(**args)
        except TypeError as e:
            return "ERROR: bad arguments for %s: %s" % (name, e)
        except ValueError as e:
            return "ERROR: %s" % e
        except Exception as e:
            return "ERROR: %s: %s" % (type(e).__name__, e)

    # -- tools ----------------------------------------------------------
    def t_list_dir(self, path=".", depth=1):
        root = self._abs(path)
        if not os.path.isdir(root):
            return "ERROR: not a folder: %s" % path
        depth = max(1, min(int(depth or 1), 4))
        out = []

        def walk(d, level):
            try:
                names = sorted(os.listdir(d))
            except OSError:
                return
            for n in names:
                if n in SKIP_DIRS:
                    continue
                full = os.path.join(d, n)
                isdir = os.path.isdir(full)
                out.append("  " * level + n + ("/" if isdir else ""))
                if isdir and level + 1 < depth and len(out) < 300:
                    walk(full, level + 1)

        walk(root, 0)
        if len(out) >= 300:
            out = out[:300] + ["...[list cut at 300 entries; use a deeper path]"]
        return "\n".join(out) or "(empty)"

    def t_read_file(self, path, start_line=1, end_line=None):
        p = self._abs(path)
        if not os.path.isfile(p):
            return "ERROR: file not found: %s" % path
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        s = max(1, int(start_line or 1))
        e = int(end_line) if end_line else min(len(lines), s + 399)
        e = min(e, s + 599, len(lines))
        body = "\n".join("%d: %s" % (i + 1, lines[i]) for i in range(s - 1, e))
        note = "" if e >= len(lines) else "\n...[file has %d lines; use start_line=%d to continue]" % (len(lines), e + 1)
        return (body or "(empty file)") + note

    def t_search(self, pattern, path=".", glob=None):
        root = self._abs(path)
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return "ERROR: bad regex: %s" % e
        gl = None
        if glob:
            gl = re.compile("^" + re.escape(glob).replace(r"\*", ".*").replace(r"\?", ".") + "$")
        hits = []
        base = root if os.path.isdir(root) else os.path.dirname(root)
        files = [root] if os.path.isfile(root) else []
        if not files:
            for r, dirs, fs in os.walk(base):
                dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
                for f in fs:
                    if gl is None or gl.match(f):
                        files.append(os.path.join(r, f))
        for fp in files:
            try:
                if os.path.getsize(fp) > 600000:
                    continue
                with open(fp, "r", encoding="utf-8") as fh:
                    for i, line in enumerate(fh, 1):
                        if rx.search(line):
                            hits.append("%s:%d: %s" % (self._rel(fp), i, line.strip()[:160]))
                            if len(hits) >= 60:
                                return "\n".join(hits) + "\n...[more matches, narrow the search]"
            except (UnicodeDecodeError, OSError):
                continue
        return "\n".join(hits) or "(no matches)"

    def _check_write(self, rel):
        if rel in self.protected and not self.cfg.get("allow_edit_existing_tests"):
            raise ValueError("%s is an existing test file and must not be changed. Add a NEW test file instead." % rel)
        if self.write_filter and not self.write_filter(rel):
            raise ValueError("you may only write test files in this stage; %s is not one." % rel)

    def t_write_file(self, path, content):
        p = self._abs(path)
        rel = self._rel(p)
        self._check_write(rel)
        if os.path.isdir(p):
            return "ERROR: %s is a folder" % path
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        self.written.add(rel)
        return "OK: wrote %s (%d lines)" % (rel, content.count("\n") + 1)

    def t_replace_in_file(self, path, old, new):
        p = self._abs(path)
        rel = self._rel(p)
        self._check_write(rel)
        if not os.path.isfile(p):
            return "ERROR: file not found: %s" % path
        with open(p, "r", encoding="utf-8", errors="replace", newline="") as f:
            text = f.read()
        n = text.count(old)
        if n == 0:
            old2 = old.replace("\n", "\r\n")
            if old2 != old and text.count(old2) == 1:
                old, new, n = old2, new.replace("\n", "\r\n"), 1
        if n != 1:
            return "ERROR: 'old' text must appear exactly once; it appears %d times. Read the file and copy the exact text." % n
        with open(p, "w", encoding="utf-8", newline="") as f:
            f.write(text.replace(old, new, 1))
        self.written.add(rel)
        return "OK: edited %s" % rel

    def t_run_command(self, command):
        for pat in DENY:
            if re.search(pat, command, re.I):
                return "ERROR: that command is not allowed (version control and destructive commands are blocked)."
        code, out, timed = run_shell(command, self.repo, timeout=self.cfg["limits"]["command_timeout_s"])
        return "exit code %d%s\n%s" % (code, " (timed out)" if timed else "", tail(out, 5000))
