"""Session: one factory job, from clone to the compulsory `done`.

    clone (or open) the repo -> Floor "pipeline" -> story loop -> publish -> Floor "done"

Story loop: the problem statement is story 1; every new GitHub issue becomes another story. Each story is
one pipeline Run (baseline -> understand -> plan -> implement -> tests -> review -> final gate). Every green
commit is pushed to origin/<main> the moment it exists, so whatever is on main at the freeze is the best
safe result so far. After each story FACTORY.md, the README block and factory-logs/ are refreshed,
committed under the factory's own identity and pushed.
"""
import datetime
import json
import os
import threading
import time
import traceback

from .pipeline import Run
from .status import Usage
from .util import now_iso, write_json

try:
    from .floor import FLOOR_STAGES, FloorReporter
except ImportError:  # older floor.py without FLOOR_STAGES
    from .floor import FloorReporter
    FLOOR_STAGES = ["intake", "baseline", "understand", "plan", "implement", "tests", "review", "final", "publish"]

PUBLISH_RESERVE_S = 240      # keep this much time at the end for docs + push


def freeze_epoch(text, now=None):
    """'HH:MM' local time -> epoch seconds of its next occurrence (tomorrow if already past today).
    None if empty; raises ValueError if it cannot be read."""
    if not text:
        return None
    hh, mm = [int(x) for x in str(text).strip().split(":")[:2]]
    if not (0 <= hh < 24 and 0 <= mm < 60):
        raise ValueError("freeze time must be HH:MM, got %r" % text)
    now = now or time.time()
    t = datetime.datetime.fromtimestamp(now).replace(hour=hh, minute=mm, second=0, microsecond=0)
    if t.timestamp() <= now:
        t += datetime.timedelta(days=1)
    return t.timestamp()


def first_line(text, n=80):
    for line in (text or "").splitlines():
        if line.strip():
            return line.strip()[:n]
    return "request"


class Session:
    def __init__(self, cfg, request, repo=None, repo_url=None, session_id=None, resume=False):
        self.cfg = cfg
        self.request = (request or "").strip()
        self.repo_path = repo
        self.repo_url = repo_url or cfg.get("repo_url", "")
        self.session_id = session_id or time.strftime("%Y%m%d-%H%M%S")
        self.resume = resume
        self.dir = os.path.join(cfg["runs_dir"], self.session_id)
        os.makedirs(self.dir, exist_ok=True)
        self.t0 = time.time()
        self.started = now_iso()
        self.started_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.t0))
        self.notes = []
        deadline = self.t0 + cfg["limits"]["run_minutes"] * 60
        try:
            fz = freeze_epoch(cfg.get("freeze_at"))
        except Exception as e:
            fz = None
            self.notes.append("freeze time ignored (%s); using the %s-minute budget" % (e, cfg["limits"]["run_minutes"]))
        if fz:
            deadline = fz - 60            # the freeze is the real limit: be done a minute before it
            self.notes.append("freeze at %s: finishing by %s" % (
                cfg.get("freeze_at"), time.strftime("%H:%M", time.localtime(deadline))))
        self.deadline = deadline
        self.usage = Usage(cfg)
        self.floor = FloorReporter(cfg, FLOOR_STAGES)
        self.lock = threading.Lock()
        self.queue = []
        self.stories = []
        self.errors = []
        self.events = []
        self.human = []
        self.git = None
        self.repo = None
        self.main = ""
        self.watcher = None
        self.token = ""
        self.push = bool(cfg.get("push"))
        self.stage = "intake"
        self.last_beat = 0.0

    # -- small helpers ---------------------------------------------------------------
    def time_left(self):
        return self.deadline - time.time()

    def log(self, msg):
        try:
            from .remote import redact
            msg = redact(msg)
        except Exception:
            pass
        line = "%s  %s" % (time.strftime("%H:%M:%S"), msg)
        with self.lock:
            self.events.append(line)
            self.events = self.events[-80:]
        print("[session] " + msg, flush=True)

    def error(self, msg):
        self.errors.append(msg)
        self.log("ERROR " + msg)

    def snap(self, now_text=None, floor_status=None):
        done = sum(1 for s in self.stories if s.get("verdict") in ("ship", "partial"))
        d = {"stage": self.stage, "state": "running", "floor_status": floor_status,
             "events": list(self.events[-1:]) if not now_text else ["00:00:00  " + now_text],
             "tasks": [{"id": i + 1, "status": "done" if s.get("verdict") in ("ship", "partial") else "skipped"}
                       for i, s in enumerate(self.stories)],
             "tests": {"final": (self.stories[-1].get("tests") or {}).get("final", "")} if self.stories else {}}
        d["verdict"] = "%d of %d stories delivered" % (done, len(self.stories)) if self.stories else "nothing delivered"
        return d

    def beat(self, text):
        """Heartbeat between stories (the pipeline's own heartbeat covers the time inside a story)."""
        self.last_beat = time.time()
        try:
            fn = getattr(self.floor, "idle", None)
            if fn:
                fn(self.snap(text), self.usage.snapshot(), text)
            else:
                self.floor.beat(self.snap(text), self.usage.snapshot())
        except Exception:
            pass

    def set_stage(self, name):
        self.stage = name
        try:
            self.floor.stage_changed(self.snap(), self.usage.snapshot())
        except Exception:
            pass

    # -- repository ----------------------------------------------------------------------
    def open_repo(self):
        from .gitguard import Git
        try:
            from .remote import find_token
        except ImportError:
            find_token = lambda cfg=None: ""      # noqa: E731
        cfg = self.cfg
        name, email = cfg.get("git_name") or "buildathon-factory", cfg.get("git_email") or "factory@local"
        need_token = bool(self.repo_url) or self.push or cfg.get("issues_source") == "github"
        if self.repo_url:
            cfg["repo_url"] = self.repo_url
        self.token = find_token(cfg) if need_token else ""
        if self.repo_url:
            dest = cfg.get("workdir") or os.path.join(cfg["runs_dir"], "work", self._repo_name(self.repo_url))
            if os.path.isdir(os.path.join(dest, ".git")) and \
                    self._same_repo(Git(dest).remote_url(), self.repo_url):
                self.log("reusing existing clone at %s" % dest)
                self.git = Git(dest, name=name, email=email, token=self.token)
                ok, msg = self.git.fetch()
                if not ok:
                    self.log("fetch failed (continuing with the local clone): %s" % msg)
                self.clean_start(sync_remote=ok)
            else:
                if os.path.exists(dest):       # something else lives there: never reuse a clone of another repo
                    dest = "%s-%s" % (dest, self.session_id)
                self.log("cloning %s into %s" % (self.repo_url, dest))
                self.git = Git.clone(self.repo_url, dest, token=self.token, name=name, email=email)
            self.repo = dest
        else:
            self.repo = os.path.abspath(self.repo_path)
            self.git = Git(self.repo, name=name, email=email, token=self.token)
            self.git.ensure_repo()
            if self.git.branch().startswith("factory/"):     # left behind by a crashed run
                self.clean_start(sync_remote=False)
        # every commit in this clone, whoever makes it, carries the factory identity
        self.git.run("config", "user.name", name)
        self.git.run("config", "user.email", email)
        self.main = self.git.branch()
        if self.main in ("", "HEAD") or self.main.startswith("factory/"):
            self.main = self.git.default_branch()
        self.log("working in %s on branch %s%s" % (self.repo, self.main, " (push on)" if self.push else ""))

    @staticmethod
    def _repo_name(url):
        base = url.rstrip("/").split("/")[-1].split(":")[-1]
        return base[:-4] if base.endswith(".git") else (base or "repo")

    @staticmethod
    def _same_repo(a, b):
        def norm(u):
            u = (u or "").strip().rstrip("/")
            u = u[:-4] if u.endswith(".git") else u
            u = u.replace("\\", "/").lower()
            for p in ("https://", "http://", "ssh://", "git@"):
                if u.startswith(p):
                    u = u[len(p):]
            u = u.split("@", 1)[-1] if "@" in u.split("/", 1)[0] else u    # drop credentials
            return u.replace(":", "/", 1) if "/" not in u.split(":", 1)[0] else u
        return bool(a) and norm(a) == norm(b)

    def clean_start(self, sync_remote):
        """A clone left by an earlier (crashed) run: back to the main branch, nothing half-done in the tree.
        Pushed work lives on origin, so with push on the local branch is moved to origin's state."""
        main = self.git.default_branch()
        self.git.run("checkout", "-f", main)
        if sync_remote and self.push:
            self.git.run("reset", "--hard", "origin/" + main)
        self.git.run("clean", "-fd")
        self.log("cleaned the working copy: on %s at %s" % (main, self.git.head()[:8]))

    def restore_main(self):
        """After a crash or Ctrl+C inside a story: drop half-done work, back on main."""
        try:
            self.git.run("checkout", "-f", self.main)
            self.git.run("reset", "--hard", "HEAD")
            self.git.run("clean", "-fd")
        except Exception as e:
            self.error("could not restore %s: %s" % (self.main, e))

    def push_commit(self, commit, label):
        if not (self.push and commit and self.main):
            return
        try:
            ok, msg = self.git.push_commit(commit, self.main)
            self.log("push %s %s to origin/%s: %s" % (label, commit[:8], self.main, "ok" if ok else msg))
            if ok:
                self.last_pushed = commit
            else:
                self.errors.append("push of %s failed: %s" % (commit[:8], msg))
        except Exception as e:
            self.error("push failed: %s" % e)

    def heal_remote(self, n):
        """Green commits are pushed as they happen. If the final gate later reverted them, origin/main holds
        work the local branch no longer has. Never force-push: add one commit on top of what was pushed whose
        tree is the safe local state, move the local branch onto it and push it."""
        pushed = getattr(self, "last_pushed", "")
        if not (self.push and pushed):
            return
        try:
            head = self.git.head()
            code, _ = self.git.run("merge-base", "--is-ancestor", pushed, head)
            if code == 0:
                return                                   # local history already contains what was pushed
            code, new = self.git.run("commit-tree", head + "^{tree}", "-p", pushed, "-m",
                                     "factory: undo story %d changes the final gate rejected" % n)
            new = new.strip()
            if code != 0 or not new:
                self.error("could not build the undo commit: %s" % new[-200:])
                return
            self.git.run("reset", "--hard", new)
            self.log("story %d was reverted after its commits were pushed: pushing an undo commit" % n)
            self.push_commit(new, "undo")
        except Exception as e:
            self.error("healing origin/%s failed: %s" % (self.main, e))

    def on_green(self, commit):
        self.push_commit(commit, "green commit")

    # -- issues --------------------------------------------------------------------------
    def start_issues(self):
        src = self.cfg.get("issues_source", "off") or "off"
        if src == "off":
            return
        try:
            from .remote import IssueWatcher, github_slug
        except ImportError as e:
            self.error("issue watcher unavailable: %s" % e)
            return
        # a fork pushes to its own repo, but new stories are filed on the original (upstream) repo
        where = self.cfg.get("issues_repo") or self.repo_url or self.git.remote_url()
        slug = github_slug(where) if src == "github" else None
        if src == "github" and not slug:
            self.error("issues: cannot tell the GitHub repo from %r; issue watching is off" % where)
            return
        if slug:
            self.log("new stories come from issues on %s/%s" % slug)
        self.watcher = IssueWatcher(self.cfg, slug, self.token)
        include = bool(self.cfg.get("issues_include_existing"))
        known = {s.get("issue_number") for s in self.queue + self.stories if s.get("issue_number")}
        if self.resume and getattr(self, "first_started_utc", ""):
            # restart: everything opened since the ORIGINAL start is still a story, unless already handled
            for issue in self.watcher._safe_fetch():
                if issue["number"] in known:
                    self.watcher.seen.add(issue["number"])
                elif not issue.get("created_at") or issue["created_at"] >= self.first_started_utc or include:
                    self.watcher.seen.add(issue["number"])
                    self.add_issue(issue)
                else:
                    self.watcher.seen.add(issue["number"])
            if self.watcher.last_error:
                self.watcher.since = self.first_started_utc
        else:
            if not self.watcher.prime(include):
                self.log("could not read the open issues at the start (%s); only issues created from now on count"
                         % self.watcher.last_error)
            if include:
                for issue in self.watcher.poll():
                    self.add_issue(issue)
        self.watcher.seen.update(known)
        self.watcher.start(self.add_issue, self.cfg.get("issues_poll_seconds", 30))
        self.log("watching issues (%s)" % src)

    def add_issue(self, issue):
        from .remote import story_text
        with self.lock:
            if any(s.get("issue_number") == issue["number"] for s in self.queue + self.stories):
                return
            self.queue.append({"kind": "issue", "issue_number": issue["number"],
                               "title": "#%d %s" % (issue["number"], issue.get("title", ""))[:100],
                               "request": story_text(issue), "url": issue.get("url", "")})
        self.log("new story from issue #%d: %s" % (issue["number"], issue.get("title", "")[:80]))

    def next_story(self):
        with self.lock:
            return self.queue.pop(0) if self.queue else None

    def wait_for_story(self):
        """Wait for a new issue; returns a story or None when the wait is over."""
        if not self.watcher:
            return None
        limit = self.deadline - PUBLISH_RESERVE_S if self.cfg.get("keep_open") else \
            min(self.deadline - PUBLISH_RESERVE_S, time.time() + float(self.cfg.get("issue_wait_minutes", 15)) * 60)
        hb = max(5, int(self.cfg.get("heartbeat_seconds", 60)))
        self.stage = "intake"
        while time.time() < limit:
            s = self.next_story()
            if s:
                return s
            if time.time() - self.last_beat >= hb:
                self.beat("Waiting for new GitHub issues (%d min left)" % max(0, int((limit - time.time()) / 60)))
            time.sleep(1)
        return None

    # -- stories -----------------------------------------------------------------------
    def run_story(self, story):
        n = len(self.stories) + 1
        run_id = story.get("run_id") or "%s-s%d" % (self.session_id, n)
        self.log("story %d (%s): %s" % (n, story["kind"], story["title"]))
        record = {"id": n, "kind": story["kind"], "title": story["title"], "request": story["request"],
                  "issue_number": story.get("issue_number"), "url": story.get("url", ""), "run_id": run_id,
                  "run_dir": os.path.join(self.cfg["runs_dir"], run_id), "verdict": "running"}
        self.stories.append(record)
        self.save_state()
        resume = bool(story.get("resume")) and os.path.isdir(record["run_dir"])
        try:
            run = Run(self.cfg, self.repo, story["request"], run_id=run_id, resume=resume,
                      usage=self.usage, floor=self.floor, deadline=self.deadline - PUBLISH_RESERVE_S,
                      on_green=self.on_green, story={"id": n, "kind": story["kind"], "title": story["title"]})
            final = run.execute() or {}
        except KeyboardInterrupt:
            record["verdict"] = "stopped"
            self.restore_main()
            self.heal_remote(n)
            raise
        except Exception as e:
            self.error("story %d crashed: %s" % (n, e))
            with open(os.path.join(self.dir, "error.txt"), "a", encoding="utf-8") as f:
                f.write(traceback.format_exc())
            final = {"verdict": "error"}
            self.restore_main()      # never leave half-done work or a factory branch behind
        try:
            for k in ("verdict", "tasks_done", "tasks_total", "tests", "new_test_files", "files_changed", "notes",
                      "decisions", "stuck", "review", "build", "typecheck", "e2e", "commits"):
                if k in final:
                    record[k] = final[k]
            if record["verdict"] == "running":
                record["verdict"] = "error"
            for dcs in record.get("decisions") or []:
                if dcs.get("kind") == "question_answered":
                    self.human.append({"when": now_iso(),
                                       "what": ("answered a question in story %d: %s" % (n, dcs.get("text", "")))[:300]})
            if self.git.branch() != self.main:
                self.restore_main()
            self.heal_remote(n)
            if self.push and record.get("verdict") in ("ship", "partial"):
                self.push_commit(self.git.head(), "story %d result" % n)
        except Exception as e:
            self.error("after story %d: %s" % (n, e))
        self.publish("after story %d" % n)
        return record

    # -- restart support --------------------------------------------------------------------
    def save_state(self):
        try:
            d = self.session_dict()
            with self.lock:
                d["queue"] = list(self.queue)
            d["started_utc"] = getattr(self, "first_started_utc", "") or self.started_utc
            write_json(os.path.join(self.dir, "session.json"), d)
        except Exception as e:
            print("[session] could not save session.json: %s" % e, flush=True)

    def load_state(self):
        """--resume: carry on where the earlier session stopped. Returns True if the problem statement is done."""
        path = os.path.join(self.dir, "session.json")
        self.first_started_utc = self.started_utc
        if not os.path.exists(path):
            return False
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
        except Exception as e:
            self.log("could not read the earlier session.json (%s); starting fresh" % e)
            return False
        self.first_started_utc = old.get("started_utc") or self.started_utc
        self.human = list(old.get("human_interventions") or []) + self.human
        stories = [s for s in old.get("stories") or [] if isinstance(s, dict)]
        unfinished = [s for s in stories if s.get("verdict") in ("running", "stopped", "error", None)]
        self.stories = [s for s in stories if s not in unfinished]
        # renumber the finished ones; unfinished ones go back to the front of the queue with their old run dirs
        for i, s in enumerate(self.stories, 1):
            s["id"] = i
        requeue = [{"kind": s.get("kind", "issue"), "title": s.get("title", ""), "request": s.get("request", ""),
                    "issue_number": s.get("issue_number"), "url": s.get("url", ""),
                    "run_id": s.get("run_id"), "resume": True} for s in unfinished if s.get("request")]
        self.queue = requeue + [q for q in old.get("queue") or [] if isinstance(q, dict) and q.get("request")]
        problem_done = any(s.get("kind") == "problem" for s in self.stories) or \
            any(q.get("kind") == "problem" for q in self.queue)
        self.log("resuming: %d stories done, %d to (re)do" % (len(self.stories), len(self.queue)))
        return problem_done

    # -- proof: FACTORY.md, README block, factory-logs/ ------------------------------------------
    def session_dict(self):
        u = self.usage.snapshot().get("total", {})
        return {"session_id": self.session_id, "model": self.cfg.get("model"), "repo": self.repo_url or self.repo,
                "started": self.started, "elapsed_s": int(time.time() - self.t0), "stages": FLOOR_STAGES,
                "human_interventions": list(self.human), "errors": list(self.errors),
                "usage": {"calls": u.get("calls", 0), "tokens_in": u.get("tokens_in", 0),
                          "tokens_out": u.get("tokens_out", 0), "cost": u.get("cost", 0.0)},
                "stories": self.stories}

    def publish(self, label):
        self.set_stage("publish")
        try:
            from .publish import publish_docs
        except ImportError as e:
            self.error("publisher unavailable: %s" % e)
            return
        try:
            if self.git.branch() != self.main:
                self.git.checkout(self.main)
            commit = publish_docs(self.repo, self.git, self.cfg, self.session_dict())
            if commit:
                self.log("docs and logs committed (%s) %s" % (commit[:8], label))
                self.push_commit(commit, "docs")
        except Exception as e:
            self.error("publishing docs failed: %s" % e)
        self.save_state()

    # -- main ------------------------------------------------------------------------------
    def execute(self):
        cfg = self.cfg
        if self.resume:
            cfg["human_interventions"] = int(cfg.get("human_interventions", 0)) + 1
            self.human.append({"when": now_iso(), "what": "a person restarted the factory (--resume)"})
        try:
            self.floor.start({"stage": "intake"}, self.usage.snapshot())
        except Exception:
            pass
        self.beat("Reading the problem statement")
        stopped = False
        for note in self.notes:
            self.log(note)
        try:
            problem_done = self.load_state() if self.resume else False
            if not self.resume:
                self.first_started_utc = self.started_utc
            cfg["human_interventions"] = max(int(cfg.get("human_interventions", 0)), len(self.human))
            self.open_repo()
            if self.request and not problem_done:
                self.queue.insert(0, {"kind": "problem", "title": first_line(self.request), "request": self.request})
            self.start_issues()
            while self.time_left() > PUBLISH_RESERVE_S + cfg["limits"]["reserve_minutes"] * 60:
                story = self.next_story() or self.wait_for_story()
                if not story:
                    break
                try:
                    self.run_story(story)
                except KeyboardInterrupt:
                    raise
                except Exception as e:          # one bad story must not end the session
                    self.error("story failed: %s" % e)
                    self.restore_main()
            if self.queue:
                self.log("%d stories left unstarted: out of time" % len(self.queue))
                self.errors.append("out of time with %d stories not started: %s" % (
                    len(self.queue), ", ".join(s["title"] for s in self.queue)[:300]))
        except KeyboardInterrupt:
            stopped = True
            self.human.append({"when": now_iso(), "what": "a person stopped the factory (Ctrl+C)"})
            cfg["human_interventions"] = int(cfg.get("human_interventions", 0)) + 1
            self.log("stopped by a person: publishing what is done")
            if self.git is not None:
                self.restore_main()
                self.heal_remote(len(self.stories))
        except Exception as e:
            self.error("session error: %s" % e)
            with open(os.path.join(self.dir, "error.txt"), "a", encoding="utf-8") as f:
                f.write(traceback.format_exc())
            if self.git is not None and self.main:
                self.restore_main()
        finally:
            if self.watcher:
                try:
                    self.watcher.stop()
                except Exception:
                    pass
        if self.git is not None:
            self.publish("final")
            if self.push:
                self.push_commit(self.git.head(), "final")
        self.save_state()
        summary = self.session_dict()
        delivered = sum(1 for s in self.stories if s.get("verdict") in ("ship", "partial"))
        d = self.snap()
        d["verdict"] = "%d of %d stories delivered%s" % (delivered, len(self.stories), " (stopped by a person)" if stopped else "")
        try:
            self.floor.done(d, self.usage.snapshot())
        except Exception:
            pass
        self.print_summary(delivered)
        return summary

    def print_summary(self, delivered):
        u = self.usage.snapshot().get("total", {})
        print("\n=== SESSION %s: %d of %d stories delivered ===" % (self.session_id, delivered, len(self.stories)))
        for s in self.stories:
            t = s.get("tests") or {}
            print("  story %d [%s] %s | tests %s -> %s" % (s["id"], s.get("verdict"), s["title"][:60],
                                                         t.get("baseline", "?"), t.get("final", "?")))
        print("repo: %s (branch %s)%s" % (self.repo, self.main, " pushed to origin" if self.push else ""))
        print("model calls %s | tokens in %s out %s | %ss" % (u.get("calls", 0), u.get("tokens_in", 0),
                                                              u.get("tokens_out", 0), int(time.time() - self.t0)))
        if self.errors:
            print("problems: %d (see %s)" % (len(self.errors), os.path.join(self.dir, "session.json")))
        print("proof: FACTORY.md and %s/ in the repo; run files in %s" % (self.cfg.get("logs_dir_name", "factory-logs"), self.dir))
