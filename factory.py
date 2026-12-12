#!/usr/bin/env python3
"""Buildathon software factory: command line.

  python factory.py doctor                       check Python, git, model server, tool calling
  python factory.py selftest                     run the whole pipeline on a bundled repo with a FAKE model
  python factory.py run --repo PATH --request "..."   run the factory on a repository
  python factory.py bench                        run every case in bench/cases.json and score it
  python factory.py serve                        show run dashboards at http://localhost:8765
"""
import argparse
import http.server
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from factory_core import config as cfgmod  # noqa: E402
from factory_core.llm import LLM  # noqa: E402
from factory_core.pipeline import Run  # noqa: E402
from factory_core.session import Session  # noqa: E402
from factory_core.status import Usage  # noqa: E402
from factory_core.util import read_text  # noqa: E402

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def load_cfg(args):
    cfg = cfgmod.load(getattr(args, "config", None))
    if getattr(args, "minutes", None):
        cfg["limits"]["run_minutes"] = args.minutes
    if getattr(args, "finish", None):
        cfg["finish_mode"] = args.finish
    if getattr(args, "model", None):
        cfg["model"] = args.model
    if getattr(args, "tool_mode", None):
        cfg["tool_mode"] = args.tool_mode
    return cfg


# ------------------------------------------------------------------ run
def apply_session_args(cfg, args, repo_url):
    """Turn run flags into config. --repo-url implies push + GitHub issues unless told otherwise."""
    if repo_url and not args.repo:
        cfg["push"] = True if args.push is None else args.push
        if not args.issues and (cfg.get("issues_source") or "off") == "off":
            cfg["issues_source"] = "github"
    elif args.push is not None:
        cfg["push"] = args.push
    if args.issues:
        cfg["issues_source"] = args.issues
    if args.issues_repo:
        cfg["issues_repo"] = args.issues_repo
    if args.include_existing_issues:
        cfg["issues_include_existing"] = True
    if args.issue_wait is not None:
        cfg["issue_wait_minutes"] = args.issue_wait
    if args.keep_open:
        cfg["keep_open"] = True
    if args.ask_wait is not None:
        cfg["ask_wait_minutes"] = args.ask_wait
    if args.freeze_at:
        cfg["freeze_at"] = args.freeze_at
        if args.issue_wait is None:
            cfg["keep_open"] = True   # new stories arrive during the day: listen for issues until the freeze
    if args.workdir:
        cfg["workdir"] = args.workdir
    if cfg.get("finish_mode") == "stay":
        cfg["push"] = False          # pushing needs the work merged into the main branch
    return cfg


def cmd_run(args):
    cfg = load_cfg(args)
    request = args.request or (read_text(args.request_file) if args.request_file else "")
    if not request.strip():
        print("ERROR: give --request \"...\" or --request-file FILE")
        return 2
    repo_url = args.repo_url or cfg.get("repo_url", "")
    if not args.repo and not repo_url:
        print("ERROR: give --repo PATH (a local clone) or --repo-url URL (the factory clones it)")
        return 2
    if args.repo and not os.path.isdir(args.repo):
        print("ERROR: repository folder not found: %s" % args.repo)
        return 2
    apply_session_args(cfg, args, repo_url)
    s = Session(cfg, request, repo=args.repo, repo_url=None if args.repo else repo_url,
                session_id=args.run_id, resume=args.resume)
    print("Session %s started. Run files: %s" % (s.session_id, s.dir))
    print("Each story has its own live dashboard: %s-s<N>%sdashboard.html  (or: python factory.py serve)" % (
        os.path.join(cfg["runs_dir"], s.session_id), os.sep))
    s.execute()
    return 0


# ------------------------------------------------------------------ answer
def write_answers(run_dir, answers):
    path = os.path.join(run_dir, "answers.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"answers": list(answers), "when": time.strftime("%Y-%m-%dT%H:%M:%S")}, f, indent=2)
    for attempt in range(10):      # atomic: the factory never reads a half-written file
        try:
            os.replace(tmp, path)
            break
        except PermissionError:    # Windows: the factory may be reading it this very moment
            if attempt == 9:
                raise
            time.sleep(0.3)
    return path


def cmd_answer(args):
    cfg = load_cfg(args)
    run_dir = os.path.join(cfg["runs_dir"], args.run_id)
    if not os.path.isdir(run_dir):
        print("ERROR: no run folder %s (copy the run id from the question banner)" % run_dir)
        return 2
    qpath = os.path.join(run_dir, "questions.json")
    if os.path.exists(qpath):
        try:
            qs = json.load(open(qpath, encoding="utf-8"))
            for i, q in enumerate(qs, 1):
                ans = args.answers[i - 1] if i <= len(args.answers) else "(no answer: the factory will use its assumption)"
                print("Q%d: %s\n   -> %s" % (i, q.get("question", ""), ans))
        except Exception:
            pass
    print("answers written to %s" % write_answers(run_dir, args.answers))
    return 0


# ------------------------------------------------------------------ doctor
def cmd_doctor(args):
    cfg = load_cfg(args)
    ok = True
    print("Python  : %s" % sys.version.split()[0], "OK" if sys.version_info >= (3, 9) else "TOO OLD (need 3.9+)")
    g = subprocess.run(["git", "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print("git     : %s" % g.stdout.decode().strip())
    ok &= g.returncode == 0
    print("config  : provider=%s  model=%s  base_url=%s  tool_mode=%s" % (
        cfg["provider"], cfg["model"], cfg["base_url"], cfg["tool_mode"]))
    if cfg["provider"] == "openai":
        llm = LLM(cfg, Usage(cfg))
        good, msg = llm.ping()
        if good and "pong" not in msg.lower():
            # answers, but not sensibly (a broken or overloaded model server can return repeated junk)
            print("model   : reachable but its answer is WRONG (asked for 'pong', got %r): the model is not working" % msg[:60])
            good = False
        else:
            print("model   : %s  (%s)" % ("reachable" if good else "NOT reachable", msg))
        ok &= good
        if good:
            tools = [{"name": "echo", "description": "Return the text.",
                      "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}]
            try:
                r = llm.chat("doctor", [{"role": "user", "content": "Call the echo tool with the text hello."}], tools)
                native = bool(r["tool_calls"])
            except Exception as e:
                native = False
                print("          tool-call probe error: %s" % e)
            print("tools   : native tool calling %s" % (
                "WORKS (keep tool_mode=native)" if native else "did NOT work -> set \"tool_mode\": \"text\" in config.json"))
    elif cfg["provider"] == "cli":
        print("cli     : %s" % (cfg["cli_command"] or "cli_command is empty!"))
        ok &= "{prompt_file}" in cfg["cli_command"]
    print("runs dir: %s" % cfg["runs_dir"])
    print("\nRESULT: %s" % ("ready" if ok else "fix the items above"))
    return 0 if ok else 1


# ------------------------------------------------------------------ selftest
def selftest_one(name, mode, bug, brk=False):
    cfg = cfgmod.load(None)
    cfg.update(provider="mock", tool_mode=mode, finish_mode="merge")
    cfg["runs_dir"] = os.path.join(tempfile.gettempdir(), "factory-selftest-runs")
    cfg["limits"]["run_minutes"] = 30
    os.environ["MOCK_BUG"] = "1" if bug else "0"
    os.environ["MOCK_BREAK"] = "1" if brk else "0"
    work = tempfile.mkdtemp(prefix="factory-selftest-")
    repo = os.path.join(work, "repo")
    shutil.copytree(os.path.join(HERE, "bench", "sample_repo"), repo)
    request = json.load(open(os.path.join(HERE, "bench", "cases.json"), encoding="utf-8"))[0]["request"]
    print("\n##### selftest: %s (tool mode %s, bug=%s) #####" % (name, mode, bug))
    run = Run(cfg, repo, request, run_id="selftest-%s-%d" % (name, int(time.time())))
    final = run.execute()
    checks = []
    checks.append(("verdict is %s" % ("revert" if brk else "ship"), final.get("verdict") == ("revert" if brk else "ship")))
    checks.append(("branch is back on the original", subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo, stdout=subprocess.PIPE).stdout.decode().strip() in ("master", "main")))
    has_stats = os.path.exists(os.path.join(repo, "textutils", "stats.py"))
    checks.append(("stats.py %s" % ("was reverted away" if brk else "exists"), (not has_stats) if brk else has_stats))
    if brk:
        checks.append(("existing slugify.py is intact", "re.sub" in open(os.path.join(repo, "textutils", "slugify.py")).read()))
    else:
        checks.append(("new test file added", any("test_stats" in f for f in final.get("new_test_files", []))))
    code = subprocess.run([sys.executable, "-m", "unittest", "discover"], cwd=repo,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT).returncode
    checks.append(("all tests pass in the repo afterwards", code == 0))
    checks.append(("old test file untouched", "test_slugify" not in " ".join(final.get("files_changed", []))))
    checks.append(("usage was counted", final.get("usage", {}).get("total", {}).get("calls", 0) > 0))
    checks.append(("dashboard written", os.path.exists(os.path.join(run.dir, "dashboard.html"))))
    allok = True
    for label, good in checks:
        print("  [%s] %s" % ("PASS" if good else "FAIL", label))
        allok &= good
    shutil.rmtree(work, ignore_errors=True)
    return allok


def _git(cwd, *args):
    p = subprocess.run(["git"] + list(args), cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return p.stdout.decode("utf-8", "replace").strip()


def selftest_session(ask):
    """Whole session offline: clone a local bare 'origin', build the problem statement, pick up a new
    issue from a file, (optionally) ask a question that a background 'human' answers, push to main."""
    import threading
    name = "session-ask" if ask else "session"
    print("\n##### selftest: %s (clone, issue, push%s) #####" % (name, ", question" if ask else ""))
    cfg = cfgmod.load(None)
    cfg.update(provider="mock", tool_mode="native", finish_mode="merge")
    work = tempfile.mkdtemp(prefix="factory-selftest-")
    cfg["runs_dir"] = os.path.join(work, "runs")
    cfg["limits"]["run_minutes"] = 30
    cfg.update(push=True, issues_poll_seconds=1, issue_wait_minutes=0.15, ask_wait_minutes=0.5 if ask else 0.02,
               workdir=os.path.join(work, "clone"), floor_url="")
    os.environ["MOCK_BUG"], os.environ["MOCK_BREAK"] = "0", "0"
    os.environ["MOCK_ASK"] = "1" if ask else "0"
    # origin: a bare repo seeded from the sample project, written by "someone else"
    seed = os.path.join(work, "seed")
    shutil.copytree(os.path.join(HERE, "bench", "sample_repo"), seed)
    _git(seed, "init", "-q", "-b", "main")
    _git(seed, "add", "-A")
    _git(seed, "-c", "user.name=organiser", "-c", "user.email=org@example.com", "commit", "-qm", "starter")
    origin = os.path.join(work, "origin.git")
    _git(work, "clone", "-q", "--bare", seed, origin)
    issues = os.path.join(work, "issues.json")
    with open(issues, "w", encoding="utf-8") as f:
        json.dump([{"number": 1, "title": "old issue, already open", "body": "ignore me"}], f)
    cfg["issues_source"] = "file:" + issues
    request = json.load(open(os.path.join(HERE, "bench", "cases.json"), encoding="utf-8"))[0]["request"]
    s = Session(cfg, request, repo_url=origin, session_id="selftest-%s-%d" % (name, int(time.time())))

    stop = threading.Event()

    def organiser():
        """Posts a new issue once story 1 is under way; answers questions like a human would."""
        posted = False
        while not stop.is_set():
            if not posted and s.stories:
                with open(issues, "w", encoding="utf-8") as f:
                    json.dump([{"number": 1, "title": "old issue, already open", "body": "ignore me"},
                               {"number": 7, "title": "Add char_count", "labels": [{"name": "story"}],
                                "body": "Add char_count(text) to textutils: number of characters. None raises ValueError."}], f)
                posted = True
            for st in s.stories:
                q = os.path.join(st["run_dir"], "questions.json")
                a = os.path.join(st["run_dir"], "answers.json")
                if os.path.exists(q) and not os.path.exists(a):
                    time.sleep(1)
                    write_answers(st["run_dir"], ["Yes, spaces count"])
            time.sleep(0.3)

    t = threading.Thread(target=organiser, daemon=True)
    t.start()
    try:
        summary = s.execute()
    finally:
        stop.set()
        os.environ["MOCK_ASK"] = "0"
    stories = summary.get("stories", [])
    check_dir = os.path.join(work, "check")
    _git(work, "clone", "-q", origin, check_dir)
    authors = set(_git(check_dir, "log", "--format=%an <%ae>").splitlines())
    factory_authors = authors - {"organiser <org@example.com>"}
    code = subprocess.run([sys.executable, "-m", "unittest", "discover"], cwd=check_dir,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT).returncode
    checks = [
        ("two stories ran (problem statement + new issue #7)", len(stories) == 2 and stories[1].get("issue_number") == 7),
        ("the already-open issue #1 was ignored", all(st.get("issue_number") != 1 for st in stories)),
        ("both stories shipped", [st.get("verdict") for st in stories] == ["ship", "ship"]),
        ("origin/main has both features", all(os.path.exists(os.path.join(check_dir, "textutils", p)) for p in ("stats.py", "chars.py"))),
        ("tests pass on what was pushed", code == 0),
        ("FACTORY.md and factory-logs/ pushed", os.path.exists(os.path.join(check_dir, "FACTORY.md"))
         and os.path.isdir(os.path.join(check_dir, cfg["logs_dir_name"]))),
        ("README has the factory block", "<!-- factory:begin -->" in read_text(os.path.join(check_dir, "README.md"))),
        ("factory commits use only the factory identity", factory_authors == {"buildathon-factory <factory@local>"}),
        ("no token or remote secret in the clone config", "extraheader" not in read_text(os.path.join(s.repo, ".git", "config"))),
    ]
    if ask:
        decisions = stories[1].get("decisions") or [] if len(stories) > 1 else []
        checks.append(("question asked and the human answer used", any(d.get("kind") == "question_answered" for d in decisions)))
        checks.append(("human intervention counted", len(summary.get("human_interventions", [])) >= 1))
    allok = True
    for label, good in checks:
        print("  [%s] %s" % ("PASS" if good else "FAIL", label))
        allok &= bool(good)
    if not allok:
        print("  (kept for inspection: %s)" % work)
    else:
        shutil.rmtree(work, ignore_errors=True)
    return allok


def cmd_selftest(args):
    results = [
        selftest_one("native", "native", False),
        selftest_one("text", "text", False),
        selftest_one("fixloop", "native", True),
        selftest_one("revert", "native", False, brk=True),
        selftest_session(ask=False),
        selftest_session(ask=True),
    ]
    for modname in ("selftest_remote", "selftest_publish", "selftest_stack"):
        try:
            mod = __import__("factory_core." + modname, fromlist=["run_checks"])
            print("\n##### selftest: %s #####" % modname)
            results.append(bool(mod.run_checks()))
        except Exception as e:
            print("  [FAIL] %s crashed: %s" % (modname, e))
            results.append(False)
    print("\nSELFTEST: %s" % ("ALL PASSED" if all(results) else "FAILED"))
    return 0 if all(results) else 1


# ------------------------------------------------------------------ bench
def cmd_bench(args):
    cfg = load_cfg(args)
    cases = json.load(open(args.cases or os.path.join(HERE, "bench", "cases.json"), encoding="utf-8"))
    out = []
    for case in cases:
        if args.only and args.only not in case["name"]:
            continue
        work = tempfile.mkdtemp(prefix="factory-bench-")
        repo = os.path.join(work, "repo")
        src = case["repo"]
        if src.startswith(("http://", "https://", "git@")):
            subprocess.run(["git", "clone", "--depth", "1", src, repo], check=True)
        else:
            shutil.copytree(src if os.path.isabs(src) else os.path.join(HERE, src), repo)
        print("\n##### bench: %s #####" % case["name"])
        t0 = time.time()
        run = Run(dict(cfg), repo, case["request"], run_id="bench-%s-%d" % (case["name"], int(t0)))
        final = run.execute()
        check = None
        if case.get("check_cmd"):
            code = subprocess.run(case["check_cmd"], cwd=repo, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT).returncode
            check = code == 0
        u = final.get("usage", {}).get("total", {})
        out.append({"case": case["name"], "verdict": final.get("verdict"), "check_passed": check,
                    "seconds": int(time.time() - t0), "calls": u.get("calls"), "tokens_in": u.get("tokens_in"),
                    "tokens_out": u.get("tokens_out"), "cost": u.get("cost"), "run_dir": run.dir})
    path = os.path.join(cfg["runs_dir"], "bench_results.json")
    os.makedirs(cfg["runs_dir"], exist_ok=True)
    json.dump(out, open(path, "w", encoding="utf-8"), indent=2)
    print("\n%-28s %-8s %-8s %6s %6s" % ("case", "verdict", "check", "secs", "calls"))
    for r in out:
        print("%-28s %-8s %-8s %6s %6s" % (r["case"], r["verdict"], r["check_passed"], r["seconds"], r["calls"]))
    print("saved: %s" % path)
    return 0


# ------------------------------------------------------------------ serve
def cmd_serve(args):
    cfg = load_cfg(args)
    os.makedirs(cfg["runs_dir"], exist_ok=True)
    os.chdir(cfg["runs_dir"])

    class H(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("", args.port), H) as httpd:
        print("Serving %s\nOpen http://localhost:%d/  then pick a run and open dashboard.html" % (cfg["runs_dir"], args.port))
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


def main():
    p = argparse.ArgumentParser(description="Buildathon software factory")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp):
        sp.add_argument("--config", help="path to config.json (default: ./config.json)")
        sp.add_argument("--model")
        sp.add_argument("--tool-mode", dest="tool_mode", choices=["native", "text"])

    r = sub.add_parser("run", help="run the factory on a repository")
    common(r)
    r.add_argument("--repo", help="path to a local clone of the repository")
    r.add_argument("--repo-url", dest="repo_url", help="clone this repo (private: set GITHUB_TOKEN); implies --push and GitHub issues")
    r.add_argument("--workdir", help="where to clone --repo-url (default: runs/work/<name>)")
    r.add_argument("--request", help="the problem statement / feature request text")
    r.add_argument("--request-file", help="a file containing the problem statement")
    r.add_argument("--run-id", help="session id (default: a timestamp); stories get <id>-s1, -s2, ...")
    r.add_argument("--resume", action="store_true", help="restart: reuse the first story's repo map and plan of this --run-id")
    r.add_argument("--minutes", type=int, help="total time budget in minutes")
    r.add_argument("--freeze-at", dest="freeze_at", help="HH:MM local time: be finished (docs pushed) one minute before")
    r.add_argument("--finish", choices=["merge", "stay"], help="merge (default) into the branch you started on, or stay on the factory branch")
    r.add_argument("--push", dest="push", action="store_true", default=None, help="push every green commit to origin/<main>")
    r.add_argument("--no-push", dest="push", action="store_false", help="never push")
    r.add_argument("--issues", help="github | off | file:PATH  (where new stories come from)")
    r.add_argument("--issues-repo", dest="issues_repo",
                   help="owner/name of the repo whose issues are new stories (when you work on a fork: the original repo)")
    r.add_argument("--include-existing-issues", dest="include_existing_issues", action="store_true",
                   help="treat issues already open at the start as stories too")
    r.add_argument("--issue-wait", dest="issue_wait", type=float, help="minutes to wait for new issues after the last story")
    r.add_argument("--keep-open", dest="keep_open", action="store_true", help="wait for new issues until the deadline")
    r.add_argument("--ask-wait", dest="ask_wait", type=float, help="minutes to wait for a human answer (0 = never ask)")
    r.set_defaults(fn=cmd_run)

    a = sub.add_parser("answer", help="answer the factory's open question(s)")
    a.add_argument("--config", help="path to config.json (default: ./config.json)")
    a.add_argument("run_id", help="the story run id shown in the question banner, e.g. 20261212-101500-s1")
    a.add_argument("answers", nargs="+", help="one answer per question, in order")
    a.set_defaults(fn=cmd_answer)

    d = sub.add_parser("doctor", help="check the setup")
    common(d)
    d.set_defaults(fn=cmd_doctor)
    s = sub.add_parser("selftest", help="end-to-end test with a fake model")
    s.set_defaults(fn=cmd_selftest)
    b = sub.add_parser("bench", help="run bench cases")
    common(b)
    b.add_argument("--cases")
    b.add_argument("--only")
    b.set_defaults(fn=cmd_bench)
    v = sub.add_parser("serve", help="serve run dashboards")
    common(v)
    v.add_argument("--port", type=int, default=8765)
    v.set_defaults(fn=cmd_serve)

    args = p.parse_args()
    sys.exit(args.fn(args))


if __name__ == "__main__":
    main()
