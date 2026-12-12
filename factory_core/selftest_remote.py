"""Offline checks for gitguard network helpers and remote.py (no network, no GitHub)."""
import base64
import json
import os
import shutil
import subprocess
import tempfile
import threading
import http.server

from . import remote
from .gitguard import Git

_results = []


def _check(name, cond, detail=""):
    _results.append(bool(cond))
    print("  %s  %s%s" % ("PASS" if cond else "FAIL", name, ("  -> " + detail) if (detail and not cond) else ""))


def _sh(cwd, *args):
    p = subprocess.run(["git"] + list(args), cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return p.returncode, p.stdout.decode("utf-8", "replace")


def _write(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def _check_git(tmp):
    bare = os.path.join(tmp, "origin.git")
    _sh(tmp, "init", "--bare", "-q", "-b", "main", bare)
    # seed the bare repo through a first clone
    g1 = Git.clone(bare, os.path.join(tmp, "w1"))
    _check("clone empty local bare repo", os.path.isdir(os.path.join(tmp, "w1", ".git")))
    _write(os.path.join(tmp, "w1", "a.txt"), "one\n")
    g1.run("checkout", "-B", "main")
    c1 = g1.commit_all("first")
    _check("commit_all returns hash", bool(c1))
    _, log = _sh(g1.repo, "log", "-1", "--format=%an <%ae> | %cn <%ce>")
    _check("default identity", log.strip() == "buildathon-factory <factory@local> | buildathon-factory <factory@local>", log)
    ok, msg = g1.push_commit(c1, "main")
    _check("push_commit to main", ok, msg)
    _, head = _sh(bare, "rev-parse", "main")
    _check("bare main moved", head.strip() == c1)

    # custom identity + clone with branch, remote url clean, default_branch
    g2 = Git.clone(bare, os.path.join(tmp, "w2"), name="Bot X", email="bot@example.invalid", branch="main")
    _check("clone returns Git", isinstance(g2, Git))
    _check("remote_url / default_branch", g2.remote_url() == bare and g2.default_branch() == "main",
           g2.remote_url() + " " + g2.default_branch())
    _write(os.path.join(tmp, "w2", "b.txt"), "two\n")
    c2 = g2.commit_all("second")
    _, log = _sh(g2.repo, "log", "-1", "--format=%an <%ae>")
    _check("custom identity", log.strip() == "Bot X <bot@example.invalid>", log)

    # diverge: g1 pushes first, then g2's push must be rejected, never forced
    _write(os.path.join(tmp, "w1", "c.txt"), "three\n")
    c3 = g1.commit_all("third")
    ok, msg = g1.push_commit(c3, "main")
    _check("second push fast-forward ok", ok, msg)
    ok, msg = g2.push_commit(c2, "main")
    _, head = _sh(bare, "rev-parse", "main")
    _check("non-fast-forward returns (False, reason)", (not ok) and bool(msg), msg)
    _check("remote not overwritten (no force)", head.strip() == c3)
    ok, msg = g2.fetch()
    _check("fetch ok", ok, msg)

    g2.run("branch", "feature-x", c2)
    ok, msg = g2.push_branch("feature-x")
    _, br = _sh(bare, "branch", "--list", "feature-x")
    _check("push_branch", ok and "feature-x" in br, msg)

    # bad remote -> failure, no raise, no hang
    try:
        Git.clone(os.path.join(tmp, "does-not-exist.git"), os.path.join(tmp, "w3"))
        _check("clone of missing repo raises", False)
    except RuntimeError as e:
        _check("clone of missing repo raises RuntimeError", "clone failed" in str(e))

    # auth env: only https, never argv / config
    tok = "ghp_" + "a" * 30
    gt = Git(g2.repo, token=tok)
    env = gt._net_env("https://github.com/o/r.git")
    hdr = env.get("GIT_CONFIG_VALUE_0", "")
    _check("https env header set", env.get("GIT_CONFIG_COUNT") == "1" and "extraheader" in env.get("GIT_CONFIG_KEY_0", "")
           and hdr.startswith("Authorization: Basic "))
    _check("header decodes to x-access-token:TOKEN",
           base64.b64decode(hdr.split()[-1]).decode() == "x-access-token:" + tok)
    _check("terminal prompt disabled", env.get("GIT_TERMINAL_PROMPT") == "0")
    env2 = gt._net_env(bare)
    _check("no auth env for non-https", env2.get("GIT_CONFIG_COUNT") == "0" and "GIT_CONFIG_VALUE_0" not in env2)
    code, out = gt.net("push", "origin", "%s:refs/heads/tok-test" % c2)
    cfg = open(os.path.join(g2.repo, ".git", "config"), encoding="utf-8").read()
    _check("token never in .git/config or output", tok not in cfg and tok not in out)
    # embedded credentials in clone URL are stripped before storing
    clean, secret = __import__("factory_core.gitguard", fromlist=["x"])._strip_userinfo(
        "https://user:" + tok + "@github.com/o/r.git")
    _check("userinfo stripped", clean == "https://github.com/o/r.git" and secret == tok, clean)


def _check_redact():
    llm = "llm_" + "a" * 20
    ft = "ft_" + "b" * 20
    gh = "ghp_" + "c" * 36
    pat = "github_pat_" + "d" * 30
    cases = [
        ("key=%s" % llm, llm), ("token %s here" % ft, ft), ("x %s y" % gh, gh), ("p %s" % pat, pat),
        ("Authorization: Bearer " + "e" * 25, "e" * 25), ("Authorization: Basic " + "f" * 25, "f" * 25),
        ("https://x-access-token:" + "g" * 20 + "@github.com/o/r.git", "g" * 20),
        ("https://user:" + "h" * 20 + "@host/x", "h" * 20),
        ("gho_" + "i" * 30, "i" * 30),
    ]
    for c, secret in cases:
        r = remote.redact(c)
        _check("redact: " + c[:22] + "...", secret not in r and "***" in r, r)
    _check("redact leaves plain text", remote.redact("hello world, issue #4") == "hello world, issue #4")
    _check("redact None/non-str", remote.redact(None) == "" and remote.redact(5) == "5")


def _check_slug():
    f = remote.github_slug
    _check("slug https", f("https://github.com/o/r") == ("o", "r"))
    _check("slug https .git", f("https://github.com/o/r.git") == ("o", "r"))
    _check("slug ssh", f("git@github.com:o/r.git") == ("o", "r"))
    _check("slug short", f("o/r") == ("o", "r"))
    _check("slug invalid", f("") is None and f("https://example.com/a/b") is None)
    _check("slug https with token userinfo", f("https://tok@github.com/o/r.git") == ("o", "r"))


class _H(http.server.BaseHTTPRequestHandler):
    seen_auth = []
    seen_path = []
    items = []

    def do_GET(self):
        _H.seen_auth.append(self.headers.get("Authorization"))
        _H.seen_path.append(self.path)
        body = json.dumps(_H.items).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _issue(n, title, extra=None):
    d = {"number": n, "title": title, "body": "body %d" % n, "labels": [{"name": "bug"}, {"name": "ui"}],
         "html_url": "http://x/issues/%d" % n, "created_at": "2025-01-01T00:00:%02dZ" % n}
    d.update(extra or {})
    return d


def _check_issues(tmp):
    # file source
    p = os.path.join(tmp, "issues.json")
    _write(p, json.dumps([_issue(1, "old")]))
    w = remote.IssueWatcher({"issues_source": "file:" + p})
    w.prime(False)
    _check("file: existing issues not new", w.poll() == [])
    _write(p, json.dumps([_issue(1, "old"), _issue(3, "third"), _issue(2, "second"),
                          _issue(4, "a pr", {"pull_request": {"url": "x"}})]))
    got = w.poll()
    _check("file: new issues oldest first, PR skipped", [i["number"] for i in got] == [2, 3], str(got))
    _check("file: dedup", w.poll() == [])
    _check("issue dict shape", set(got[0]) == {"number", "title", "body", "labels", "url", "created_at"}
           and got[0]["labels"] == ["bug", "ui"])
    _check("story_text", remote.story_text(got[0]) == "GitHub issue #2: second\n\nbody 2\n\nLabels: bug, ui",
           remote.story_text(got[0]))
    w2 = remote.IssueWatcher({"issues_source": "file:" + p})
    w2.prime(True)
    _check("include_existing -> all seen as new", len(w2.poll()) == 3)
    _check("missing file never raises", remote.IssueWatcher({"issues_source": "file:" + p + ".nope"}).poll() == [])
    _check("off source", remote.IssueWatcher({"issues_source": "off"}).poll() == [])
    _write(p, "not json")
    _check("bad json never raises", remote.IssueWatcher({"issues_source": "file:" + p}).poll() == [])

    # github source against a local fake API
    _H.items = [_issue(10, "pre-existing")]
    srv = http.server.HTTPServer(("127.0.0.1", 0), _H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        tok = "ghp_" + "z" * 30
        cfg = {"issues_source": "github", "github_api_base": base, "issues_poll_seconds": 1}
        w = remote.IssueWatcher(cfg, slug=("own", "rep"), token=tok)
        w.prime(False)
        _check("github: primed", w.poll() == [])
        _H.items = [_issue(10, "pre-existing"), _issue(12, "pull", {"pull_request": {}}), _issue(11, "new one")]
        got = w.poll()
        _check("github: new issue found, PR skipped", [i["number"] for i in got] == [11], str(got))
        _check("github: bearer header + path",
               _H.seen_auth[-1] == "Bearer " + tok and _H.seen_path[-1].startswith("/repos/own/rep/issues?state=open"),
               "%s %s" % (_H.seen_auth[-1], _H.seen_path[-1]))
        # background thread
        found = []
        ev = threading.Event()
        w.start(lambda i: (found.append(i["number"]), ev.set()), interval=0.2)
        _H.items = _H.items + [_issue(13, "later")]
        ev.wait(5)
        w.stop()
        _check("github: background callback", found == [13], str(found))
    finally:
        srv.shutdown()
        srv.server_close()
    dead = remote.IssueWatcher({"issues_source": "github", "github_api_base": "http://127.0.0.1:1"}, slug=("a", "b"))
    _check("github: unreachable never raises", dead.poll() == [] and bool(dead.last_error))


def run_checks():
    print("remote/gitguard checks")
    tmp = tempfile.mkdtemp(prefix="factory_remote_")
    try:
        try:
            _check_git(tmp)
        except Exception as e:
            _check("git checks crashed", False, "%s: %s" % (type(e).__name__, remote.redact(e)))
        _check_redact()
        _check_slug()
        _check_issues(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    ok = all(_results)
    print("REMOTE CHECKS: %s (%d/%d)" % ("ALL PASSED" if ok else "FAILED", sum(_results), len(_results)))
    return ok


if __name__ == "__main__":
    raise SystemExit(0 if run_checks() else 1)
