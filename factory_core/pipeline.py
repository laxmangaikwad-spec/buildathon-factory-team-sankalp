"""The factory pipeline: baseline -> understand -> plan -> implement -> tests -> review -> final gate."""
import glob
import json
import os
import re
import time
import traceback

from . import ROOT
from . import stack as stackmod
from .agent import run_agent
from .gitguard import Git
from .llm import LLM
from .stack import detect, regressed, run_build, run_tests, summary_line, PARSERS
from .status import Status, Usage
from .tools import SKIP_DIRS, Toolbox
from .util import head, is_test_path, read_json, read_text, run_shell, tail, write_json

STR_LIST = {"type": "array", "items": {"type": "string"}}

SCHEMAS = {
    "discover": {"type": "object", "required": ["test_cmd"], "properties": {"test_cmd": {"type": "string"}}},
    "understand": {"type": "object", "required": ["layout", "conventions", "test_style", "likely_files"],
                   "properties": {"layout": {"type": "string"}, "conventions": STR_LIST,
                                  "test_style": {"type": "string"}, "likely_files": STR_LIST}},
    "planner": {"type": "object", "required": ["tasks"], "properties": {
        "questions": {"type": "array", "maxItems": 3, "items": {
            "type": "object", "required": ["question"],
            "properties": {"question": {"type": "string"}, "assumed_answer": {"type": "string"},
                           "why": {"type": "string"}, "blocking": {"type": "boolean"}}}},
        "tasks": {"type": "array", "minItems": 1, "maxItems": 12, "items": {
            "type": "object", "required": ["id", "title", "files", "acceptance"],
            "properties": {"title": {"type": "string"}, "files": STR_LIST, "acceptance": dict(STR_LIST, minItems=1)}}}}},
    "implementer": {"type": "object", "required": ["summary"], "properties": {"summary": {"type": "string"}}},
    "tester": {"type": "object", "required": ["tests_added"], "properties": {"tests_added": {"type": "array"}}},
    "reviewer": {"type": "object", "required": ["checks", "blocking_count"], "properties": {
        "checks": {"type": "array", "items": {"type": "object", "required": ["rule", "result"],
                                              "properties": {"rule": {"type": "string"},
                                                             "result": {"type": "string", "enum": ["pass", "fail", "n/a"]}}}}}},
}


# ------------------------------------------------------------------ helpers

def render(name, **vars):
    """Load prompts/<name>.md, fill {{vars}}, split into (system, user)."""
    shared = read_text(os.path.join(ROOT, "prompts", "_shared.md"))
    raw = read_text(os.path.join(ROOT, "prompts", name + ".md"))
    sys_part, _, user_part = raw.partition("---USER---")

    def fill(text):
        return re.sub(r"\{\{(\w+)\}\}", lambda m: str(vars.get(m.group(1), "")), text)

    return shared.strip() + "\n\n" + fill(sys_part).strip(), fill(user_part).strip()


def repo_snapshot(repo, max_lines=120):
    base = os.path.abspath(repo)
    lines = []
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        rel = os.path.relpath(root, base)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth > 3:
            dirs[:] = []
            continue
        if rel != ".":
            lines.append("  " * (depth - 1) + os.path.basename(root) + "/")
        for f in sorted(files)[:12]:
            lines.append("  " * depth + f)
        if len(files) > 12:
            lines.append("  " * depth + "... (%d more files)" % (len(files) - 12))
        if len(lines) >= max_lines:
            lines.append("...(cut)")
            break
    text = "\n".join(lines)
    for n in ("README.md", "README.rst", "README.txt", "README"):
        p = os.path.join(base, n)
        if os.path.exists(p):
            text += "\n\n--- %s (start) ---\n%s" % (n, read_text(p, 1500))
            break
    return text


def bullets(items):
    return "\n".join("- %s" % i for i in items) if items else "- (none)"


class Run:
    def __init__(self, cfg, repo, request, run_id=None, resume=False, *, usage=None, floor=None,
                 deadline=None, on_green=None, story=None):
        self.cfg = cfg
        self.repo = os.path.abspath(repo)
        self.request = request.strip()
        self.run_id = run_id or time.strftime("%Y%m%d-%H%M%S")
        self.dir = os.path.join(cfg["runs_dir"], self.run_id)
        os.makedirs(self.dir, exist_ok=True)
        self.t0 = time.time()
        self.deadline = deadline if deadline else self.t0 + cfg["limits"]["run_minutes"] * 60
        self.usage = usage if usage is not None else Usage(cfg)
        self.on_green = on_green
        self.story = story
        self.status = Status(self.dir, self.run_id, self.repo, self.request, self.usage, cfg, floor=floor)
        if story:
            self.status.data["story"] = story
        self.baseline_build_ok = False
        self.decisions = []
        self.stuck = []
        self.commits = []
        self.review_result = None
        self.build_state = "n/a"
        self.typecheck_state = "n/a"
        self.e2e_result = None
        self.llm = LLM(cfg, self.usage)
        self.git = Git(self.repo)
        self.resume = resume
        self.info = {"stack": "unknown", "install_cmd": "", "build_cmd": "", "test_cmd": "", "notes": []}
        self.baseline = {"exit": 0, "timed_out": False, "passed": None, "failed": None, "failing": [], "tail": "", "ran": False}
        self.repo_map = {}
        self.plan = {"tasks": []}
        self.protected = set()
        self.base = ""
        self.last_green = ""
        self.original_branch = ""
        self.branch = ""
        self.task_results = []
        self.notes = []
        self.test_files_added = []

    def mark_green(self, commit):
        """Record a green commit and tell the session (which may push it). Never raises."""
        if not commit:
            return
        self.last_green = commit
        if commit not in self.commits:
            self.commits.append(commit)
        if self.on_green:
            try:
                self.on_green(commit)
            except Exception as e:
                try:
                    self.status.event("on_green callback failed: %s" % str(e)[:120])
                except Exception:
                    pass

    # -- time ----------------------------------------------------------------
    def out_of_time(self):
        return time.time() > self.deadline

    def time_left(self):
        return self.deadline - time.time()

    def optional_ok(self):
        return self.time_left() > self.cfg["limits"]["reserve_minutes"] * 60

    # -- context text --------------------------------------------------------
    def extra_context(self):
        parts = []
        for p in self.cfg.get("extra_context_files", []):
            t = read_text(p, 6000)
            if t:
                parts.append("--- %s ---\n%s" % (os.path.basename(p), t))
        text = ("\nADDITIONAL CONTEXT:\n" + "\n\n".join(parts)) if parts else ""
        return text + self.ui_rules_text()

    def ui_rules_text(self):
        """Contents of UI library rule files found in the repo (cfg ui_rules_globs), cached per run."""
        cached = getattr(self, "_ui_rules", None)
        if cached is not None:
            return cached
        blocks, seen = [], set()
        try:
            for pat in self.cfg.get("ui_rules_globs") or []:
                for p in sorted(glob.glob(os.path.join(self.repo, pat))):
                    if p in seen or not os.path.isfile(p):
                        continue
                    seen.add(p)
                    rel = os.path.relpath(p, self.repo).replace(os.sep, "/")
                    t = read_text(p, 6000)
                    if t:
                        blocks.append("--- %s (full file: %s, read it with the read tool for more) ---\n%s" % (rel, rel, t))
        except Exception:
            blocks = []
        self._ui_rules = ("\nUI LIBRARY RULES (follow them for every screen)\n" + "\n\n".join(blocks)) if blocks else ""
        return self._ui_rules

    def standards_full(self):
        text = read_text(os.path.join(ROOT, "checklists", "generic.md")) + "\n\n" + read_text(os.path.join(ROOT, "checklists", "team.md"))
        for p in self.cfg.get("standards_files", []):
            t = read_text(p, 12000)
            if t:
                text += "\n\n## %s\n%s" % (os.path.basename(p), t)
        return text

    def standards_short(self):
        team = [l.strip() for l in read_text(os.path.join(ROOT, "checklists", "team.md")).splitlines() if "TEAM:" in l and "<rule text" not in l]
        extra = ""
        for p in self.cfg.get("standards_files", []):
            extra += read_text(p, 1500) + "\n"
        return ("\n".join(team) + "\n" + extra).strip() or "(follow the conventions of the existing code)"

    def map_text(self):
        return head(json.dumps(self.repo_map, indent=1, ensure_ascii=False), 5000)

    # -- main ----------------------------------------------------------------
    def execute(self):
        st = self.status
        st.start_heartbeat()
        try:
            self.setup_git()
            self.safe("baseline", self.stage_baseline)
            self.safe("understand", self.stage_understand)
            self.safe("plan", self.stage_plan)
            self.safe("implement", self.stage_implement)
            if self.optional_ok():
                self.safe("tests", self.stage_tests)
            else:
                st.stage("tests", "skipped", "not enough time left")
            if self.optional_ok():
                self.safe("review", self.stage_review)
            else:
                st.stage("review", "skipped", "not enough time left")
        except Exception as e:
            st.error("pipeline error: %s" % e)
            with open(os.path.join(self.dir, "error.txt"), "a", encoding="utf-8") as f:
                f.write(traceback.format_exc())
        final = {}
        try:
            final = self.stage_final()
        except Exception as e:
            st.error("final stage error: %s" % e)
            with open(os.path.join(self.dir, "error.txt"), "a", encoding="utf-8") as f:
                f.write(traceback.format_exc())
        st.set(state="finished")
        st.stop()
        return final

    def safe(self, name, fn):
        st = self.status
        st.stage(name, "running")
        try:
            note = fn() or ""
            if st.data["stages"][name].get("state") == "running":
                st.stage(name, "done", note)
        except Exception as e:
            st.error("%s failed: %s" % (name, e))
            st.stage(name, "failed", str(e)[:120])
            with open(os.path.join(self.dir, "error.txt"), "a", encoding="utf-8") as f:
                f.write("[%s]\n%s\n" % (name, traceback.format_exc()))

    # -- git -------------------------------------------------------------------
    def setup_git(self):
        g = self.git
        created = g.ensure_repo()
        self.original_branch = g.branch()
        self.branch = "factory/" + self.run_id
        g.create_branch(self.branch)
        if g.has_changes():
            g.commit_all("factory: snapshot of existing changes")
        self.base = g.head()
        self.last_green = self.base
        self.protected = g.tracked_test_files()
        self.status.event("branch %s from %s (%s)%s" % (self.branch, self.original_branch, self.base[:8],
                                                        ", repo initialised by the factory" if created else ""))

    # -- stage 0 ---------------------------------------------------------------
    def stage_baseline(self):
        cfg = self.cfg
        info = detect(self.repo, cfg)
        if not info["test_cmd"]:
            info = self.discover(info)
        self.info = info
        self.status.set(stack=info["stack"])
        if info["install_cmd"]:
            self.status.event("installing: %s" % info["install_cmd"])
            code, out, _ = run_shell(info["install_cmd"], self.repo, timeout=cfg["limits"]["install_timeout_s"])
            if code != 0:
                self.notes.append("install command failed (exit %d)" % code)
                self.status.event("install failed (exit %d), continuing" % code)
        setup_results = []
        run_setup = getattr(stackmod, "run_setup", None)
        if run_setup:
            try:
                setup_results = run_setup(self.repo, info, cfg) or []
                for r in setup_results:
                    self.status.event("setup: %s -> exit %s" % (r.get("cmd"), r.get("exit")))
                    if r.get("exit") not in (0, None):
                        self.notes.append("setup command failed (exit %s): %s" % (r.get("exit"), r.get("cmd")))
            except Exception as e:
                self.status.event("setup failed: %s" % str(e)[:120])
        self.status.event("baseline tests: %s" % (info["test_cmd"] or "(none)"))
        self.baseline = run_tests(self.repo, info, cfg)
        try:
            bcode, bout = run_build(self.repo, info, cfg)
        except Exception as e:
            bcode, bout = 1, str(e)
        self.baseline_build_ok = (bcode == 0)
        if not self.baseline_build_ok:
            self.notes.append("the build/typecheck already fails before any change; build failures are not counted as regressions")
            self.status.event("baseline build/typecheck fails (exit %s); it will not block changes" % bcode)
        write_json(os.path.join(self.dir, "baseline.json"), {
            "stack": info["stack"], "install_cmd": info["install_cmd"], "build_cmd": info["build_cmd"],
            "test_cmd": info["test_cmd"], "notes": info["notes"],
            "typecheck_cmd": info.get("typecheck_cmd", ""), "services_cmd": info.get("services_cmd", ""),
            "setup": setup_results, "build_ok": self.baseline_build_ok, "build_tail": tail(bout or "", 800),
            "e2e_cmd": info.get("e2e_cmd", ""),
            "tests": {k: self.baseline[k] for k in ("exit", "passed", "failed", "failing", "timed_out")},
            "last_green_commit": self.base})
        self.status.set(tests={"baseline": summary_line(self.baseline)})
        if not info["test_cmd"]:
            self.notes.append("no test command found: nothing can be checked automatically")
        return summary_line(self.baseline)

    def discover(self, info):
        tb = Toolbox(self.repo, self.cfg)
        system, user = render("discover", snapshot=repo_snapshot(self.repo))
        res, _ = run_agent(self, "discover", system, user, tb, SCHEMAS["discover"], "discover")
        if res and res.get("test_cmd"):
            info["test_cmd"] = res["test_cmd"].strip()
            info["install_cmd"] = info["install_cmd"] or (res.get("install_cmd") or "").strip()
            info["build_cmd"] = info["build_cmd"] or (res.get("build_cmd") or "").strip()
            guess = (res.get("stack") or "").lower()
            info["stack"] = next((k for k in PARSERS if k in guess), "custom")
            info["notes"].append("commands found by the model, not by marker files")
        return info

    # -- stage 1 ---------------------------------------------------------------
    def stage_understand(self):
        path = os.path.join(self.dir, "repo_map.json")
        if self.resume and os.path.exists(path):
            self.repo_map = read_json(path, {})
            return "reused"
        tb = Toolbox(self.repo, self.cfg)
        system, user = render("understand", request=self.request, stack=self.info["stack"],
                              test_cmd=self.info["test_cmd"], snapshot=repo_snapshot(self.repo),
                              extra_context=self.extra_context(),
                              max_steps=self.cfg["limits"]["steps"]["understand"])
        res, info = run_agent(self, "understand", system, user, tb, SCHEMAS["understand"], "understand")
        if res is None:
            self.status.error("understand failed (%s); using a minimal map" % info["error"])
            res = {"layout": head(repo_snapshot(self.repo), 600), "conventions": [],
                   "similar_features": [], "test_style": "unknown: read the existing tests first", "likely_files": []}
            self.status.stage("understand", "failed", "minimal map used")
        else:
            good = []
            for sf in res.get("similar_features", []) or []:
                if isinstance(sf, dict):
                    files = [f for f in sf.get("files", []) if isinstance(f, str) and os.path.exists(os.path.join(self.repo, f))]
                    good.append({"name": sf.get("name", ""), "files": files})
            res["similar_features"] = good
        self.repo_map = res
        write_json(path, res)
        return "map ready"

    # -- stage 2 ---------------------------------------------------------------
    def stage_plan(self):
        path = os.path.join(self.dir, "plan.json")
        if self.resume and os.path.exists(path):
            self.plan = read_json(path, {"tasks": []})
            self.publish_tasks()
            return "reused"
        res, info = self.run_planner(self.request, "planner")
        questions = self.clean_questions((res or {}).get("questions"))
        blocking = [q for q in questions if q["blocking"]]
        if res is not None and blocking and (self.cfg.get("ask_wait_minutes") or 0) > 0:
            answers = self.ask_human(blocking)
            got = [(q, a) for q, a in zip(blocking, answers) if a]
            if got and not self.out_of_time():
                extra = "\n\nCLARIFICATIONS FROM THE HUMAN:\n" + "\n".join("- Q: %s A: %s" % (q["question"], a) for q, a in got)
                res2, info2 = self.run_planner(self.request + extra, "planner2")
                if res2 is not None:
                    res = res2
                else:
                    self.status.event("re-planning with the answers failed; keeping the first plan")
            blocking_ids = {id(q) for q in blocking}
        else:
            blocking_ids = set()
        if res is not None:
            for q in questions:
                if id(q) not in blocking_ids:
                    self.decisions.append({"kind": "assumption", "text": "%s -> assumed: %s" % (q["question"], q["assumed_answer"]),
                                           "why": q["why"]})
            for a in res.get("assumptions") or []:
                if isinstance(a, str) and a.strip():
                    self.decisions.append({"kind": "assumption", "text": a.strip(), "why": "the request did not say"})
        if res is None:
            self.status.error("planner failed (%s); using one task for the whole request" % info["error"])
            res = {"summary": "single task", "assumptions": ["the planner failed; the whole request is one task"],
                   "tasks": [{"id": 1, "title": self.request[:80], "files": self.repo_map.get("likely_files", [])[:3],
                              "acceptance": [self.request], "tests_to_add": [], "depends_on": []}]}
            self.status.stage("plan", "failed", "single-task fallback")
        res["tasks"] = self.normalise_tasks(res["tasks"])
        self.plan = res
        write_json(path, res)
        self.publish_tasks()
        return "%d tasks" % len(res["tasks"])

    def run_planner(self, request, tag):
        tb = Toolbox(self.repo, self.cfg)
        system, user = render("planner", request=request, repo_map=self.map_text(),
                              snapshot=head(repo_snapshot(self.repo), 3000), max_tasks=self.cfg["limits"]["max_tasks"],
                              extra_context=self.extra_context())
        return run_agent(self, "planner", system, user, tb, SCHEMAS["planner"], tag)

    @staticmethod
    def clean_questions(raw):
        out = []
        for i, q in enumerate((raw or [])[:3], 1):
            if isinstance(q, str):
                q = {"question": q}
            if not isinstance(q, dict) or not str(q.get("question", "")).strip():
                continue
            out.append({"id": i, "question": str(q["question"]).strip()[:300],
                        "assumed_answer": str(q.get("assumed_answer") or "the most conventional choice")[:300],
                        "why": str(q.get("why") or "")[:300], "blocking": bool(q.get("blocking"))})
        return out

    def ask_human(self, questions):
        """Ask the human the given (blocking) questions and wait up to cfg ask_wait_minutes for answers.

        Writes <run_dir>/questions.json, polls <run_dir>/answers.json every 2 s. Answers are
        {"answers": ["text", ...]} (in order) or {"1": "text"} keyed by question id.
        Records decisions (question_answered / question_defaulted), bumps cfg["human_interventions"]
        when anything was answered, and always clears floor_status. Returns a list with one
        answer string (or None when defaulted) per question. Never raises.
        """
        st = self.status
        qs = [dict(q) for q in questions]
        for i, q in enumerate(qs, 1):
            q.setdefault("id", i)
            q.setdefault("assumed_answer", "the most conventional choice")
            q.setdefault("why", "")
        qpath = os.path.join(self.dir, "questions.json")
        apath = os.path.join(self.dir, "answers.json")
        answers = [None] * len(qs)
        try:
            if os.path.exists(apath):       # stale answers from an earlier attempt must not answer new questions
                os.replace(apath, apath + ".old")
            write_json(qpath, [{"id": q["id"], "question": q["question"], "assumed_answer": q["assumed_answer"],
                                "why": q["why"], "status": "open"} for q in qs])
            wait_s = float(self.cfg.get("ask_wait_minutes") or 0) * 60
            first = qs[0]["question"]
            st.set(floor_status="waiting_on_human")
            st.event("Waiting for a human: %s" % first[:160])
            st._floor("stage_changed")
            cmd = 'python factory.py answer %s "<your answer>"' % self.run_id
            print("\n" + "=" * 70 +
                  "\n  THE FACTORY NEEDS A HUMAN DECISION (waiting up to %.1f min, then it uses its assumption)\n" % (wait_s / 60.0) +
                  "".join("   %s. %s\n      assumed if no answer: %s\n" % (q["id"], q["question"], q["assumed_answer"]) for q in qs) +
                  "  Answer with:\n    %s\n" % cmd +
                  "  (with several questions give one quoted answer each, in order)\n" +
                  "=" * 70 + "\n", flush=True)
            end = time.time() + wait_s
            poll = float(self.cfg.get("ask_poll_seconds", 2))
            while True:
                got = self.read_answers(apath, qs)
                if got and any(got):
                    answers = got
                    break
                if time.time() >= end or self.out_of_time():
                    break
                time.sleep(max(0.05, min(poll, end - time.time())))
        except Exception as e:
            st.event("ask_human error: %s" % str(e)[:120])
        finally:
            st.set(floor_status=None)
        any_answer = False
        for q, a in zip(qs, answers):
            if a:
                any_answer = True
                self.decisions.append({"kind": "question_answered", "text": "Q: %s A: %s" % (q["question"], a),
                                       "why": q["why"] or "asked because the request was ambiguous"})
            else:
                self.decisions.append({"kind": "question_defaulted",
                                       "text": "Q: %s -> assumed: %s" % (q["question"], q["assumed_answer"]),
                                       "why": "no human answered in time"})
        if any_answer:
            self.cfg["human_interventions"] = int(self.cfg.get("human_interventions", 0)) + 1
        try:
            write_json(qpath, [{"id": q["id"], "question": q["question"], "assumed_answer": q["assumed_answer"],
                                "why": q["why"], "status": "answered" if a else "defaulted", "answer": a}
                               for q, a in zip(qs, answers)])
        except Exception:
            pass
        st.event("human %s; continuing" % ("answered" if any_answer else "did not answer, using assumptions"))
        st._floor("stage_changed")
        return answers

    @staticmethod
    def read_answers(path, qs):
        """Parse answers.json into a list aligned with qs (None where missing). None if unreadable."""
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return None   # maybe half-written; try again on the next poll
        out = [None] * len(qs)
        if isinstance(data, list):
            data = {"answers": data}
        if not isinstance(data, dict):
            return None
        if isinstance(data.get("answers"), list):
            for i, a in enumerate(data["answers"][:len(qs)]):
                if a is not None and str(a).strip():
                    out[i] = str(a).strip()
        for i, q in enumerate(qs):
            v = data.get(str(q["id"]))
            if v is not None and str(v).strip():
                out[i] = str(v).strip()
        return out

    def redirect_protected(self, files, tid):
        """Existing test files cannot be edited. If the planner lists one, point the task at a NEW test file
        beside it instead (src/App.test.tsx -> src/App.task2.test.tsx), so the implementer is not told to
        change a file it may not touch."""
        if self.cfg.get("allow_edit_existing_tests"):
            return files
        out = []
        for f in files:
            norm = f.replace("\\", "/").lstrip("./") if f.startswith("./") else f.replace("\\", "/")
            if norm in self.protected:
                folder, name = os.path.split(norm)
                stem, dot, rest = name.partition(".")
                new = "%s.task%s.%s" % (stem, tid, rest) if dot else "%s.task%s" % (stem, tid)
                f = (folder + "/" + new) if folder else new
                self.notes.append("task %s: existing test file %s is protected; using new file %s" % (tid, norm, f))
            if f not in out:
                out.append(f)
        return out

    def normalise_tasks(self, tasks):
        out, seen = [], set()
        for i, t in enumerate(tasks[: self.cfg["limits"]["max_tasks"]], 1):
            try:
                tid = int(t.get("id", i))
            except Exception:
                tid = i
            if tid in seen:
                tid = max(seen) + 1
            seen.add(tid)
            out.append({"id": tid, "title": str(t.get("title", "task %d" % tid))[:120],
                        "files": self.redirect_protected([f for f in (t.get("files") or []) if isinstance(f, str)], tid),
                        "acceptance": [a for a in (t.get("acceptance") or []) if isinstance(a, str)] or [self.request],
                        "tests_to_add": [a for a in (t.get("tests_to_add") or []) if isinstance(a, str)],
                        "depends_on": t.get("depends_on") or []})
        ids = {t["id"] for t in out}
        for t in out:
            deps = []
            for d in t["depends_on"]:
                try:
                    d = int(d)
                except Exception:
                    continue
                if d in ids and d != t["id"]:
                    deps.append(d)
            t["depends_on"] = deps
        ordered, placed = [], set()
        for _ in range(len(out) + 1):
            for t in out:
                if t["id"] not in placed and all(d in placed for d in t["depends_on"]):
                    ordered.append(t)
                    placed.add(t["id"])
        for t in out:  # cycles: append the rest as independent
            if t["id"] not in placed:
                t["depends_on"] = []
                ordered.append(t)
        return ordered

    def publish_tasks(self):
        for t in self.plan["tasks"]:
            self.status.task(t["id"], title=t["title"], status="waiting", attempts=0)

    # -- stage 3 ---------------------------------------------------------------
    def stage_implement(self):
        done = set()
        for t in self.plan["tasks"]:
            if self.out_of_time():
                self.status.task(t["id"], status="skipped (time)")
                self.task_results.append({"task_id": t["id"], "status": "skipped", "reason": "time"})
                continue
            if any(d not in done for d in t["depends_on"]):
                self.status.task(t["id"], status="skipped (dependency)")
                self.task_results.append({"task_id": t["id"], "status": "skipped", "reason": "dependency"})
                continue
            r = self.implement_task(t)
            self.task_results.append(r)
            write_json(os.path.join(self.dir, "task_%s.json" % t["id"]), r)
            if r["status"] == "done":
                done.add(t["id"])
        ok = sum(1 for r in self.task_results if r["status"] == "done")
        return "%d of %d tasks done" % (ok, len(self.plan["tasks"]))

    def failure_block(self, feedback):
        if not feedback:
            return ""
        return ("PREVIOUS ATTEMPT FAILED\n%s\n\nYour earlier changes are still in the repository. "
                "Read the changed files, find the ROOT CAUSE and fix it. Do not repeat the same change." % head(feedback, 5000))

    def code_agent(self, task, feedback, tag):
        tb = Toolbox(self.repo, self.cfg, can_write=True, can_run=True, protected=self.protected)
        system, user = render(
            "implementer", test_cmd=self.info["test_cmd"] or "(none)", task_id=task["id"], task_title=task["title"],
            task_files=", ".join(task["files"]) or "(decide from the repository map)",
            task_acceptance=bullets(task["acceptance"]), request=self.request, repo_map=self.map_text(),
            standards_short=self.standards_short(), extra_context=self.extra_context(),
            failure_block=self.failure_block(feedback))
        return run_agent(self, "implementer", system, user, tb, SCHEMAS["implementer"], tag)

    def check_state(self, since):
        """Protect old tests, build, run tests. Returns (changed, regressed, reason, run, feedback)."""
        restored = self.git.restore_protected(self.protected, since)
        if restored:
            self.notes.append("restored protected test files: %s" % ", ".join(restored))
        changed = self.git.changed_files(since)
        if not changed:
            return False, False, "", None, "You made no file changes. Use write_file or replace_in_file to change the repository."
        code, out = run_build(self.repo, self.info, self.cfg)
        if code != 0 and self.baseline_build_ok:
            return True, True, "build failed", None, "The build failed:\n" + out
        run = run_tests(self.repo, self.info, self.cfg)
        reg, why = regressed(self.baseline, run)
        fb = ("Tests regressed: %s\nTest output (tail):\n%s" % (why, run["tail"])) if reg else ""
        return True, reg, why, run, fb

    def implement_task(self, t):
        st = self.status
        limits = self.cfg["limits"]
        base = self.last_green
        feedback = ""
        st.task(t["id"], status="running")
        attempts = 0
        for attempt in range(1, limits["implement_attempts"] + 1):
            if self.out_of_time():
                break
            attempts = attempt
            st.task(t["id"], status="running", attempts=attempt)
            res, info = self.code_agent(t, feedback, "task%s_a%d" % (t["id"], attempt))
            if info["error"]:
                st.event("task %s attempt %d: agent said: %s" % (t["id"], attempt, info["error"]))
            changed, reg, why, run, fb = self.check_state(base)
            if not changed:
                feedback = fb
                continue
            if not reg:
                msg = "factory: task %s - %s" % (t["id"], t["title"])
                commit = self.git.commit_all(msg[:100])
                if commit:
                    self.mark_green(commit)
                extra = [f for f in self.git.changed_files(base) if f not in t["files"] and not is_test_path(f)]
                st.task(t["id"], status="done", attempts=attempt)
                st.set(tests=dict(st.data.get("tests", {}), after_task=summary_line(run) if run else "n/a"))
                return {"task_id": t["id"], "status": "done", "attempts": attempt, "commit": commit,
                        "summary": (res or {}).get("summary", ""), "notes": (res or {}).get("notes", ""),
                        "files_outside_plan": extra[: self.cfg["limits"]["max_extra_files"] * 3]}
            feedback = fb
            st.event("task %s attempt %d regressed: %s" % (t["id"], attempt, why))
        self.git.reset_to(base)
        st.task(t["id"], status="skipped (failed)", attempts=attempts)
        return {"task_id": t["id"], "status": "skipped", "reason": "failed", "attempts": attempts, "last_feedback": head(feedback, 1500)}

    def fix_code(self, feedback, label, since):
        """Ask the implementer to fix the code after a failing check. Returns (regressed, reason, run, fb)."""
        pseudo = {"id": label, "title": "Fix the problems listed below", "files": [],
                  "acceptance": ["All previously passing tests still pass", "The new tests pass"]}
        self.code_agent(pseudo, feedback, "fix_%s" % label)
        changed, reg, why, run, fb = self.check_state(since)
        return reg, why, run, fb

    # -- stage 4 ---------------------------------------------------------------
    def stage_tests(self):
        done = [t for t in self.plan["tasks"] if any(r["task_id"] == t["id"] and r["status"] == "done" for r in self.task_results)]
        if not done:
            self.status.stage("tests", "skipped", "no finished task")
            return ""
        cfg = self.cfg
        pre = self.last_green
        acceptance = []
        for t in done:
            acceptance += t["acceptance"]
        tb = Toolbox(self.repo, cfg, can_write=True, can_run=True, protected=self.protected, write_filter=is_test_path)
        system, user = render("tester", test_cmd=self.info["test_cmd"] or "(none)", request=self.request,
                              acceptance=bullets(acceptance), test_style=self.repo_map.get("test_style", "follow existing tests"),
                              diff=self.git.diff(self.base, 12000), extra_context=self.extra_context())
        res, info = run_agent(self, "tester", system, user, tb, SCHEMAS["tester"], "tester")
        if info["error"]:
            self.status.event("tester: %s" % info["error"])
        self.git.restore_protected(self.protected, pre)
        new_files = [p for p, s in self.git.changed_files(pre).items() if s == "A" and is_test_path(p)]
        if not new_files:
            self.notes.append("the tester wrote no new test files")
            self.git.reset_to(pre)
            return "no tests written"
        code, out = run_build(self.repo, self.info, cfg)
        run = run_tests(self.repo, self.info, cfg)
        reg, why = regressed(self.baseline, run)
        if code != 0 and self.baseline_build_ok:
            reg, why, run = True, "build failed", run
        fb = "New tests fail or break the suite: %s\n%s" % (why, run["tail"] if run else "")
        for k in range(1, cfg["limits"]["fix_attempts"] + 1):
            if not reg or self.out_of_time():
                break
            self.status.event("tests stage: fixing code, attempt %d (%s)" % (k, why))
            reg, why, run2, fb2 = self.fix_code(fb, "tests%d" % k, pre)
            if run2:
                run, fb = run2, fb2
            elif fb2:
                fb = fb2
        if reg:
            bad = self.bad_test_files(new_files, run)
            self.status.event("tests stage: dropping failing new test files: %s" % (", ".join(bad) or "all"))
            self.notes.append("dropped failing tests: %s" % (", ".join(bad) or "all new tests"))
            if bad and len(bad) < len(new_files):
                for f in bad:
                    try:
                        os.remove(os.path.join(self.repo, f))
                    except OSError:
                        pass
                run = run_tests(self.repo, self.info, cfg)
                reg, why = regressed(self.baseline, run)
            if reg:
                self.git.reset_to(pre)
                self.status.set(tests=dict(self.status.data.get("tests", {}), new_tests="dropped (failing)"))
                return "tests dropped"
        commit = self.git.commit_all("factory: tests for the feature")
        if commit:
            self.mark_green(commit)
        self.test_files_added = [p for p, s in self.git.changed_files(self.base).items() if s == "A" and is_test_path(p)]
        write_json(os.path.join(self.dir, "tests.json"), {"files": self.test_files_added, "result": summary_line(run),
                                                         "tester": res})
        self.status.set(tests=dict(self.status.data.get("tests", {}), after_tests=summary_line(run),
                                   new_test_files=len(self.test_files_added)))
        return "%d new test files, %s" % (len(self.test_files_added), summary_line(run))

    def bad_test_files(self, new_files, run):
        text = "\n".join(run.get("failing", [])) if run else ""
        if not text:
            return []
        bad = []
        for f in new_files:
            stem = os.path.splitext(os.path.basename(f))[0]
            if f in text or stem in text:
                bad.append(f)
        return bad

    # -- stage 5 ---------------------------------------------------------------
    def stage_review(self):
        cfg = self.cfg
        if self.last_green == self.base:
            self.status.stage("review", "skipped", "nothing to review")
            return ""
        last = None
        for rnd in range(1, cfg["limits"]["review_rounds"] + 1):
            if self.out_of_time():
                break
            files = sorted(self.git.changed_files(self.base).keys())
            tb = Toolbox(self.repo, cfg)
            system, user = render("reviewer", request=self.request, checklist=self.standards_full(),
                                  files=", ".join(files), diff=self.git.diff(self.base, 14000))
            res, info = run_agent(self, "reviewer", system, user, tb, SCHEMAS["reviewer"], "reviewer%d" % rnd)
            if res is None:
                self.notes.append("review could not be completed: %s" % info["error"])
                break
            last = res
            self.review_result = {"checks": len(res["checks"]),
                                  "failed": sum(1 for c in res["checks"] if c.get("result") == "fail")}
            write_json(os.path.join(self.dir, "review.json"), res)
            blocking = [c for c in res["checks"] if c.get("result") == "fail" and c.get("blocking")]
            self.status.event("review round %d: %d blocking" % (rnd, len(blocking)))
            if not blocking or rnd == cfg["limits"]["review_rounds"]:
                break
            pre = self.last_green
            fb = "The code review found blocking problems. Fix exactly these:\n" + "\n".join(
                "- %s | evidence: %s | fix: %s" % (c.get("rule"), c.get("evidence", ""), c.get("fix", "")) for c in blocking)
            reg, why, run, _ = self.fix_code(fb, "review%d" % rnd, pre)
            if reg:
                self.git.reset_to(pre)
                self.notes.append("review fixes were reverted because they broke tests: %s" % why)
                break
            commit = self.git.commit_all("factory: review fixes")
            if commit:
                self.mark_green(commit)
        if last is None:
            return "no review"
        fails = [c for c in last["checks"] if c.get("result") == "fail"]
        return "%d checks, %d failed" % (len(last["checks"]), len(fails))

    # -- stage 6 ---------------------------------------------------------------
    def stage_final(self):
        st = self.status
        st.stage("final", "running")
        cfg = self.cfg
        g = self.git
        g.reset_to(self.last_green)  # drop any uncommitted leftovers
        run = run_tests(self.repo, self.info, cfg)
        reg, why = regressed(self.baseline, run)
        bcode, bout = run_build(self.repo, self.info, cfg)
        self.set_build_states(bcode, bout)
        if bcode != 0 and self.baseline_build_ok and not reg:
            reg, why = True, "build failed"
        if reg:
            st.error("final gate: regression (%s); reverting to the base commit" % why)
            self.stuck.append("final gate regression (%s): everything was reverted to the base commit" % why)
            g.reset_to(self.base)
            self.last_green = self.base
            run = run_tests(self.repo, self.info, cfg)
            bcode, bout = run_build(self.repo, self.info, cfg)
            self.set_build_states(bcode, bout)
        e2e_cmd = (self.info or {}).get("e2e_cmd", "")
        run_e2e = getattr(stackmod, "run_e2e", None)
        if e2e_cmd and run_e2e and self.last_green != self.base:
            try:
                st.event("e2e: %s" % e2e_cmd)
                self.e2e_result = run_e2e(self.repo, self.info, cfg)
                if self.e2e_result and self.e2e_result.get("ran") and self.e2e_result.get("exit") not in (0, None):
                    self.stuck.append("e2e tests failed (exit %s)" % self.e2e_result.get("exit"))
            except Exception as e:
                self.e2e_result = {"ran": False, "exit": -1, "passed": None, "failed": None, "tail": str(e)[:300]}
        done = sum(1 for r in self.task_results if r["status"] == "done")
        total = len(self.plan["tasks"])
        shipped = self.last_green != self.base
        verdict = "revert" if not shipped else ("ship" if done == total and total > 0 else "partial")
        changed = g.changed_files(self.base)
        new_tests = [p for p, s in changed.items() if s == "A" and is_test_path(p)]
        patch = g.diff(self.base, 400000)
        with open(os.path.join(self.dir, "changes.patch"), "w", encoding="utf-8") as f:
            f.write(patch)
        merged = ""
        if shipped and cfg["finish_mode"] == "merge" and self.original_branch not in ("", "HEAD"):
            ok, merged = g.merge_into(self.original_branch, self.branch)
        elif not shipped and self.original_branch not in ("", "HEAD"):
            g.checkout(self.original_branch)
            merged = "nothing shipped; back on %s" % self.original_branch
        final = {
            "run_id": self.run_id, "verdict": verdict,
            "tests": {"baseline": summary_line(self.baseline), "final": summary_line(run), "regressions": [] if not reg else [why]},
            "tasks_done": done, "tasks_total": total, "tasks": self.task_results,
            "new_test_files": new_tests, "files_changed": sorted(changed.keys()),
            "branch": self.branch, "finish": merged or "stayed on the factory branch",
            "final_commit": g.head(), "notes": self.notes,
            "usage": self.usage.snapshot(), "elapsed_s": int(time.time() - self.t0),
        }
        for r in self.task_results:
            if r.get("status") == "skipped":
                self.stuck.append("task %s skipped: %s%s" % (r.get("task_id"), r.get("reason", ""),
                                                              (" - " + str(r.get("last_feedback"))[:200].replace("\n", " ")) if r.get("last_feedback") else ""))
        for e in (st.data.get("last_error"),):
            if e and e not in self.stuck:
                self.stuck.append("last error: %s" % str(e)[:300])
        final.update({
            "story": self.story, "decisions": self.decisions, "stuck": self.stuck,
            "build": self.build_state, "typecheck": self.typecheck_state, "e2e": self.e2e_result,
            "review": self.review_result, "commits": self.commits if shipped else [],
        })
        write_json(os.path.join(self.dir, "final.json"), final)
        self.write_summary(final)
        st.set(verdict=verdict, tests=dict(st.data.get("tests", {}), final=summary_line(run)))
        st.stage("final", "done", verdict)
        return final

    def set_build_states(self, code, out):
        info = self.info or {}
        has_tc, has_build = bool(info.get("typecheck_cmd")), bool(info.get("build_cmd"))
        failed_tc = code != 0 and (out or "").lstrip().startswith("[typecheck]")
        if not has_tc and not has_build:
            self.build_state = self.typecheck_state = "n/a"
        else:
            self.typecheck_state = ("failed" if failed_tc else "ok") if has_tc else "n/a"
            if has_build:
                self.build_state = "ok" if code == 0 else ("n/a" if failed_tc else "failed")
            else:
                self.build_state = "n/a"

    def write_summary(self, f):
        u = f["usage"]["total"]
        lines = ["# Factory run %s" % f["run_id"], "", "**Request:** %s" % self.request, "",
                 "**Verdict:** %s  |  tasks %d/%d  |  %d s  |  %d model calls, %d tokens in, %d out" % (
                     f["verdict"], f["tasks_done"], f["tasks_total"], f["elapsed_s"], u["calls"], u["tokens_in"], u["tokens_out"]),
                 "", "Tests: baseline `%s` -> final `%s`" % (f["tests"]["baseline"], f["tests"]["final"]),
                 "", "New test files: %s" % (", ".join(f["new_test_files"]) or "none"),
                 "", "Files changed: %s" % (", ".join(f["files_changed"]) or "none"),
                 "", "Finish: %s" % f["finish"], "", "## Tasks"]
        for r in f["tasks"]:
            lines.append("- task %s: %s%s" % (r["task_id"], r["status"], " (%s)" % r["reason"] if r.get("reason") else ""))
        lines += ["", "Build: %s  |  Typecheck: %s  |  E2E: %s" % (
            f.get("build", "n/a"), f.get("typecheck", "n/a"),
            ("exit %s" % f["e2e"].get("exit")) if f.get("e2e") and f["e2e"].get("ran") else "not run")]
        if f.get("decisions"):
            lines += ["", "## Decisions"] + ["- [%s] %s%s" % (d["kind"], d["text"], (" (" + d["why"] + ")") if d.get("why") else "")
                                             for d in f["decisions"]]
        if f.get("stuck"):
            lines += ["", "## Where it got stuck"] + ["- %s" % s for s in f["stuck"]]
        if f["notes"]:
            lines += ["", "## Notes"] + ["- %s" % n for n in f["notes"]]
        with open(os.path.join(self.dir, "summary.md"), "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
