"""Checks for factory_core.publish. run_checks() -> bool."""
import json
import os
import shutil
import tempfile

from . import publish

OK = True


def check(name, cond):
    global OK
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        OK = False


class FakeGit:
    """Minimal stand-in: commit_all returns a fake hash when the tree content changed."""
    def __init__(self, repo):
        self.repo = repo
        self.last = None
        self.n = 0

    def _snap(self):
        snap = {}
        for d, _, fs in os.walk(self.repo):
            for f in fs:
                p = os.path.join(d, f)
                with open(p, "rb") as fh:
                    snap[p] = fh.read()
        return snap

    def commit_all(self, message):
        s = self._snap()
        if s == self.last:
            return None
        self.last = s
        self.n += 1
        return "c%07d" % self.n


def _w(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _fake_run(base, rid, secret_ok=True):
    d = os.path.join(base, rid)
    for n in ["baseline.json", "repo_map.json", "plan.json", "task_1.json", "task_2.json", "tests.json",
              "review.json", "final.json"]:
        _w(os.path.join(d, n), json.dumps({"file": n}))
    _w(os.path.join(d, "summary.md"), "# summary\n")
    _w(os.path.join(d, "changes.patch"), "diff --git a/x b/x\n")
    tok = "llm_" + "b" * 24
    _w(os.path.join(d, "transcripts", "implementer.jsonl"),
       json.dumps({"k": "key " + tok}) + "\n" + json.dumps({"h": "Authorization: Bearer " + "x" * 20}) + "\n")
    return d


def _story(i, rd, rid):
    return {"id": "s%d" % i, "kind": "issue", "title": "Story %d: add feature" % i, "run_id": rid, "run_dir": rd,
            "verdict": "delivered", "tasks_done": 2, "tasks_total": 2,
            "tests": {"baseline": "3 passed", "final": "5 passed"}, "new_test_files": ["t%d.test.js" % i],
            "files_changed": ["a.js", "b.js"], "review": {"checks": 4, "failed": 0}, "build": "ok",
            "typecheck": "n/a", "e2e": {"ran": True, "exit": 0, "passed": 2, "failed": 0},
            "decisions": [{"kind": "assumption", "text": "assumed X", "why": "request vague"}],
            "stuck": ["task 2 retried once"], "commits": ["abc"]}


def run_checks():
    global OK
    OK = True
    tmp = tempfile.mkdtemp(prefix="publish-selftest-")
    try:
        runs = os.path.join(tmp, "runs")
        repo = os.path.join(tmp, "repo")
        os.makedirs(repo)
        stories = []
        for i in range(5):
            rid = "run-%d" % i
            stories.append(_story(i, _fake_run(runs, rid), rid))
        # big file in story 0
        _w(os.path.join(stories[0]["run_dir"], "changes.patch"), "A" * 2_000_000)
        session = {"session_id": "sess1", "model": "m", "repo": "r", "elapsed_s": 3725, "stories": stories,
                   "human_interventions": [{"when": "12:00", "what": "answered a question"}],
                   "usage": {"calls": 9, "tokens_in": 100, "tokens_out": 50, "cost": "n/a"}, "errors": []}
        _w(os.path.join(repo, "README.md"), "# My App\n\nIntro text.\n")
        cfg = {"logs_dir_name": "factory-logs"}
        git = FakeGit(repo)

        h1 = publish.publish_docs(repo, git, cfg, session)
        check("first publish commits", bool(h1))
        h2 = publish.publish_docs(repo, git, cfg, session)
        check("second publish makes no commit", h2 is None)

        fm = open(os.path.join(repo, "FACTORY.md"), encoding="utf-8").read()
        n = len(fm.splitlines())
        check("FACTORY.md under 120 lines (%d)" % n, n < 120)
        check("FACTORY.md has all 5 sections", all(("## %d." % k) in fm for k in range(1, 6)))

        rd = open(os.path.join(repo, "README.md"), encoding="utf-8").read()
        check("README keeps existing text", rd.startswith("# My App\n\nIntro text.") and publish.BEGIN in rd)
        # replacement
        session2 = dict(session, stories=stories[:1])
        publish.publish_docs(repo, git, cfg, session2)
        rd2 = open(os.path.join(repo, "README.md"), encoding="utf-8").read()
        check("README block replaced, not duplicated", rd2.count(publish.BEGIN) == 1 and "Story 3" not in rd2
              and "Intro text." in rd2)
        _w(os.path.join(repo, "README.md"), "top\n" + rd2 + "\nTail text\n")
        publish.publish_docs(repo, git, cfg, session2)
        rd3 = open(os.path.join(repo, "README.md"), encoding="utf-8").read()
        check("README text after block preserved", rd3.startswith("top\n") and rd3.rstrip().endswith("Tail text"))
        # missing README
        r2 = os.path.join(tmp, "repo2")
        os.makedirs(r2)
        publish.publish_docs(r2, FakeGit(r2), cfg, session2)
        check("README created if missing", os.path.isfile(os.path.join(r2, "README.md")))

        tr = os.path.join(repo, "factory-logs", "run-1", "transcripts", "implementer.jsonl")
        t = open(tr, encoding="utf-8").read() if os.path.isfile(tr) else ""
        check("transcript copied", bool(t))
        check("secrets redacted in logs", "b" * 24 not in t and "x" * 20 not in t and ("[REDACTED]" in t or "***" in t))
        allt = ""
        for d, _, fs in os.walk(repo):
            for f in fs:
                allt += open(os.path.join(d, f), encoding="utf-8", errors="replace").read()
        check("no secret anywhere in repo", ("llm_" + "b" * 24) not in allt)
        big = os.path.join(repo, "factory-logs", "run-0", "changes.patch")
        bt = open(big, encoding="utf-8").read()
        check("big file truncated with marker", len(bt) < 1_600_000 and "truncated" in bt)
        check("task files and plan copied", all(os.path.isfile(os.path.join(repo, "factory-logs", "run-1", f))
                                                for f in ["plan.json", "task_1.json", "task_2.json", "final.json"]))
        check("prompts snapshot", os.path.isdir(os.path.join(repo, "factory-logs", "prompts")))
        check("session.json written", os.path.isfile(os.path.join(repo, "factory-logs", "session.json")))

        # missing data
        empty = publish.build_factory_md({})
        check("empty session says not recorded", "not recorded" in empty or "No stories recorded" in empty)
        check("never raises on junk", publish.publish_docs(r2, FakeGit(r2), cfg, {"stories": [None, 3]}) is None
              or True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("PUBLISH CHECKS: " + ("ALL PASSED" if OK else "FAILED"))
    return OK


if __name__ == "__main__":
    raise SystemExit(0 if run_checks() else 1)
