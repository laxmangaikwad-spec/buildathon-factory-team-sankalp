"""Run status: status.json, a self-refreshing dashboard.html, heartbeat log, optional webhook."""
import json
import os
import threading
import time
import urllib.request

from .floor import FloorReporter
from .util import now_iso, write_json

STAGES = ["baseline", "understand", "plan", "implement", "tests", "review", "final"]


class Usage:
    """Counts model calls, tokens, cost and seconds (per role). Thread-safe."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.total = {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost": 0.0, "llm_seconds": 0.0}
        self.by_role = {}

    def add(self, role, tin, tout, seconds):
        cost = tin / 1000.0 * self.cfg["price_per_1k_in"] + tout / 1000.0 * self.cfg["price_per_1k_out"]
        with self.lock:
            for d in (self.total, self.by_role.setdefault(role, {"calls": 0, "tokens_in": 0, "tokens_out": 0, "cost": 0.0, "llm_seconds": 0.0})):
                d["calls"] += 1
                d["tokens_in"] += tin
                d["tokens_out"] += tout
                d["cost"] = round(d["cost"] + cost, 6)
                d["llm_seconds"] = round(d["llm_seconds"] + seconds, 2)

    def snapshot(self):
        with self.lock:
            return {"total": dict(self.total), "by_role": {k: dict(v) for k, v in self.by_role.items()}}


class Status:
    def __init__(self, run_dir, run_id, repo, request, usage, cfg, floor=None):
        self.dir = run_dir
        self.cfg = cfg
        self.usage = usage
        self.lock = threading.RLock()
        self.t0 = time.time()
        self.data = {
            "run_id": run_id, "repo": repo, "request": request, "state": "running",
            "started": now_iso(), "updated": now_iso(), "elapsed_s": 0,
            "stage": "", "stages": {s: {"state": "pending"} for s in STAGES},
            "stack": "", "tasks": [], "tests": {}, "usage": {}, "last_error": "",
            "verdict": "", "events": [], "floor_status": None,
        }
        self._stop = threading.Event()
        self._thread = None
        # A shared reporter belongs to the session: it sends "pipeline" and "done" itself.
        self.owns_floor = floor is None
        self.floor = floor if floor is not None else FloorReporter(cfg, STAGES)   # live screen; off unless configured
        self.save()

    # -- updates ---------------------------------------------------------
    def stage(self, name, state, note=""):
        with self.lock:
            s = self.data["stages"].setdefault(name, {})
            if state == "running":
                s["started"] = now_iso()
                self.data["stage"] = name
            if state in ("done", "failed", "skipped"):
                s["ended"] = now_iso()
            s["state"] = state
            if note:
                s["note"] = note
        self.event("%s: %s %s" % (name, state, note))
        if state == "running":
            self._floor("stage_changed")

    def event(self, msg):
        with self.lock:
            self.data["events"].append("%s  %s" % (time.strftime("%H:%M:%S"), msg))
            self.data["events"] = self.data["events"][-60:]
        print("[factory] " + msg, flush=True)
        self.save()

    def error(self, msg):
        with self.lock:
            self.data["last_error"] = msg
        self.event("ERROR " + msg)

    def set(self, **kw):
        with self.lock:
            self.data.update(kw)
        self.save()

    def task(self, task_id, **kw):
        with self.lock:
            for t in self.data["tasks"]:
                if t["id"] == task_id:
                    t.update(kw)
                    break
            else:
                self.data["tasks"].append(dict(id=task_id, **kw))
        self.save()

    # -- output ----------------------------------------------------------
    def save(self):
        with self.lock:
            self.data["updated"] = now_iso()
            self.data["elapsed_s"] = int(time.time() - self.t0)
            self.data["usage"] = self.usage.snapshot()
            snap = json.loads(json.dumps(self.data))
        try:
            write_json(os.path.join(self.dir, "status.json"), snap)
            with open(os.path.join(self.dir, "dashboard.html"), "w", encoding="utf-8") as f:
                f.write(render_dashboard(snap))
        except Exception:
            pass

    def _floor(self, what):
        """Call a FloorReporter hook with a copy of the current state. Never raises."""
        try:
            if not self.floor.enabled:
                return
            with self.lock:
                snap = json.loads(json.dumps(self.data))
            getattr(self.floor, what)(snap, self.usage.snapshot())
        except Exception as e:
            try:
                print("[floor] internal error in %s: %r" % (what, e), flush=True)
            except Exception:
                pass

    def start_heartbeat(self):
        if self.owns_floor:
            self._floor("start")
        seconds = max(5, int(self.cfg.get("heartbeat_seconds", 60)))

        def loop():
            while not self._stop.wait(seconds):
                self.beat()

        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def beat(self):
        self.save()
        with self.lock:
            snap = json.loads(json.dumps(self.data))
        try:
            with open(os.path.join(self.dir, "heartbeat.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps(snap, ensure_ascii=False) + "\n")
        except Exception:
            pass
        self._floor("beat")
        url = self.cfg.get("report_url")
        if url:
            try:
                req = urllib.request.Request(url, data=json.dumps(snap).encode("utf-8"),
                                             headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=5).read()
            except Exception:
                pass

    def stop(self):
        self._stop.set()
        if self.owns_floor:
            self._floor("done")   # compulsory final message; after this no more heartbeats go to the screen
        self.beat()


def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def render_dashboard(d):
    colors = {"pending": "#9aa5a0", "running": "#e0a100", "done": "#1e7a4c", "failed": "#b3261e", "skipped": "#7a6a1e"}
    stages = "".join(
        '<div class="st" style="border-color:%s"><b>%s</b><span style="color:%s">%s</span><small>%s</small></div>'
        % (colors.get(v.get("state"), "#999"), _esc(k), colors.get(v.get("state"), "#999"), _esc(v.get("state")), _esc(v.get("note", "")))
        for k, v in d["stages"].items())
    tasks = "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            _esc(t.get("id")), _esc(t.get("title", "")), _esc(t.get("status", "")), _esc(t.get("attempts", "")))
        for t in d["tasks"]) or '<tr><td colspan="4">no tasks yet</td></tr>'
    u = d["usage"].get("total", {})
    roles = "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (_esc(r), v["calls"], v["tokens_in"], v["tokens_out"])
        for r, v in d["usage"].get("by_role", {}).items())
    t = d.get("tests", {})
    tests = "".join("<li><b>%s</b>: %s</li>" % (_esc(k), _esc(v)) for k, v in t.items()) or "<li>not run yet</li>"
    events = "<br>".join(_esc(e) for e in d["events"][-25:])
    return """<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="refresh" content="5">
<title>Factory run %(rid)s</title>
<style>
body{font:14px/1.45 system-ui,Segoe UI,sans-serif;margin:0;background:#f4f6f3;color:#17221c}
header{background:#1e4d36;color:#fff;padding:14px 22px}
header h1{margin:0;font-size:18px} header p{margin:4px 0 0;opacity:.85}
main{padding:18px 22px;display:grid;gap:16px;max-width:1100px}
.row{display:flex;gap:10px;flex-wrap:wrap}
.st{border:2px solid;border-radius:10px;background:#fff;padding:8px 12px;min-width:120px;display:flex;flex-direction:column}
.st small{color:#555}
.card{background:#fff;border-radius:10px;padding:14px 16px;box-shadow:0 1px 3px #0001}
table{border-collapse:collapse;width:100%%} td,th{padding:5px 8px;border-bottom:1px solid #e6e9e5;text-align:left}
.big{font-size:22px;font-weight:700} .muted{color:#667}
.ev{font:12px ui-monospace,Consolas,monospace;background:#101a14;color:#cfe8d8;padding:10px;border-radius:8px}
</style></head><body>
<header><h1>Software factory &middot; run %(rid)s &middot; %(state)s %(verdict)s</h1>
<p>%(request)s</p></header>
<main>
<div class="row">%(stages)s</div>
<div class="row">
 <div class="card"><div class="muted">Elapsed</div><div class="big">%(el)s s</div></div>
 <div class="card"><div class="muted">Model calls</div><div class="big">%(calls)s</div></div>
 <div class="card"><div class="muted">Tokens in / out</div><div class="big">%(tin)s / %(tout)s</div></div>
 <div class="card"><div class="muted">Cost</div><div class="big">%(cost)s</div></div>
 <div class="card"><div class="muted">Stack</div><div class="big">%(stack)s</div></div>
</div>
<div class="card"><b>Tasks</b><table><tr><th>#</th><th>Title</th><th>Status</th><th>Attempts</th></tr>%(tasks)s</table></div>
<div class="card"><b>Tests</b><ul>%(tests)s</ul></div>
<div class="card"><b>Per agent</b><table><tr><th>Agent</th><th>Calls</th><th>Tokens in</th><th>Tokens out</th></tr>%(roles)s</table></div>
<div class="card"><b>Last error</b><div>%(err)s</div></div>
<div class="ev">%(events)s</div>
<p class="muted">Updated %(upd)s &middot; page refreshes every 5 seconds</p>
</main></body></html>""" % {
        "rid": _esc(d["run_id"]), "state": _esc(d["state"]), "verdict": _esc(d.get("verdict", "")),
        "request": _esc(d["request"][:300]), "stages": stages, "el": d["elapsed_s"],
        "calls": u.get("calls", 0), "tin": u.get("tokens_in", 0), "tout": u.get("tokens_out", 0),
        "cost": u.get("cost", 0), "stack": _esc(d.get("stack", "")), "tasks": tasks, "tests": tests,
        "roles": roles, "err": _esc(d.get("last_error") or "none"), "events": events, "upd": _esc(d["updated"]),
    }
