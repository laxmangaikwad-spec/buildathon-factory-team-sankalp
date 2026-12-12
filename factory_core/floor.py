"""Factory Floor reporter: sends the buildathon organisers' live-screen messages.

Protocol (from the organisers' reporting guide):
  POST <floor_url>   Authorization: Bearer <team token>   Content-Type: application/json
  1. at the start   {"type":"pipeline","stages":[...],"stage":"..."}
  2. every 60 s     {"type":"heartbeat","stage","status","now","progress","tests","usage",...}
  3. at the end     {"type":"done","message":"..."}        (compulsory)

Switch it on with two settings (nothing is sent without both):
  floor_url  in config.json, or env FACTORY_FLOOR_URL   e.g. http://SERVER:8787/v1/events
  token      env FACTORY_FLOOR_TOKEN (or FACTORY_TOKEN) only; never stored in a file.
             NOT the model token: an llm_... token is refused here.

Reporting must never hurt the run: every error is swallowed, the timeout is short, and
sending happens on a background thread. Failures are printed once as a one-line "[floor] ..."
notice so a wrong URL or token is visible. Set FLOOR_TRACE=1 for a timestamped send log.

Design notes:
  * Every heartbeat / stage_change carries the full current state, so a newer one REPLACES an
    older unsent one. A burst of fast stage changes therefore never builds a backlog.
  * "done" jumps the queue, skips the courtesy gap and is flushed before the process exits.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

MAX_PER_MINUTE = 25          # the server allows 30; stay under it
MIN_GAP_S = 1.0              # courtesy gap between two ordinary messages
STATE_TYPES = ("heartbeat", "stage_change")   # each carries full state; newer replaces older
FLOOR_STAGES = ["intake", "baseline", "understand", "plan", "implement", "tests", "review", "final", "publish"]


def _last_numbers(tests):
    """Newest 'passed=N failed=M' found in the status 'tests' dict, as {"passed": N, "failed": M}."""
    for key in ("final", "after_tests", "after_task", "baseline"):
        m = re.search(r"passed=(\d+)\s+failed=(\d+)", str((tests or {}).get(key, "")))
        if m:
            return {"passed": int(m.group(1)), "failed": int(m.group(2))}
    return None


class FloorReporter:
    def __init__(self, cfg, stages=FLOOR_STAGES):
        self.url = (cfg.get("floor_url") or "").strip()
        # FACTORY_FLOOR_TOKEN is the clear name; FACTORY_TOKEN is the organisers' example name.
        self.token = (os.environ.get("FACTORY_FLOOR_TOKEN") or os.environ.get("FACTORY_TOKEN") or "").strip()
        if self.token.startswith("llm_"):      # the MODEL token: never send it to the screen server
            print("[floor] REFUSING to report: the token looks like the LLM token (llm_...), not the "
                  "Factory Floor token. Reporting is off.", flush=True)
            self.token = ""
        self.enabled = bool(self.url and self.token)
        self.cfg = cfg
        self.stages = [s[:30] for s in stages][:20]
        self.sent = []                         # send timestamps, for the per-minute cap
        self.finished = False
        self.last_result = ""                  # last server answer or error
        self.cv = threading.Condition()
        self.pending = []                      # messages waiting to go out, oldest first
        self.inflight = False
        if self.enabled:
            threading.Thread(target=self._worker, daemon=True).start()

    # -- building messages ---------------------------------------------------
    def _links(self):
        links = {k: v for k, v in (self.cfg.get("floor_links") or {}).items() if v}
        return dict(list(links.items())[:5])

    def _snapshot_fields(self, d, usage):
        f = {}
        stage = d.get("stage")
        if stage and stage in self.stages:
            f["stage"] = stage
        events = d.get("events") or []
        if events:
            f["now"] = re.sub(r"^\d\d:\d\d:\d\d\s+", "", events[-1])[:200]
        tasks = d.get("tasks") or []
        if tasks:
            f["progress"] = {"done": sum(1 for t in tasks if t.get("status") == "done"), "total": len(tasks)}
        tests = _last_numbers(d.get("tests"))
        if tests:
            f["tests"] = tests
        f["agents_active"] = 1 if d.get("state") == "running" else 0
        f["human_interventions"] = int(self.cfg.get("human_interventions", 0))
        total = (usage or {}).get("total", {})
        if total.get("calls"):
            entry = {"model": str(self.cfg.get("model", "unknown")),
                     "input_tokens": int(total.get("tokens_in", 0)),
                     "output_tokens": int(total.get("tokens_out", 0))}
            if float(self.cfg.get("price_per_1k_in", 0)) or float(self.cfg.get("price_per_1k_out", 0)):
                entry["cost_usd"] = round(float(total.get("cost", 0.0)), 4)   # else the server prices it
            f["usage"] = {"llm_calls": int(total["calls"]), "by_model": [entry]}
        links = self._links()
        if links:
            f["links"] = links
        return f

    # -- public hooks (called by Status) -----------------------------------------
    def start(self, d, usage):
        msg = {"type": "pipeline", "stages": self.stages}
        if d.get("stage") in self.stages:
            msg["stage"] = d["stage"]
        self._put(msg)

    def beat(self, d, usage):
        if self.finished:
            return
        msg = {"type": "heartbeat", "status": self._status(d, "blocked" if d.get("last_error") and d.get("state") != "running" else "working")}
        msg.update(self._snapshot_fields(d, usage))
        self._put(msg)

    @staticmethod
    def _status(d, default):
        fs = d.get("floor_status")
        return fs if fs in ("waiting_on_human", "blocked") else default

    def stage_changed(self, d, usage):
        if self.finished:
            return
        msg = {"type": "stage_change", "status": self._status(d, "working")}
        msg.update(self._snapshot_fields(d, usage))
        self._put(msg)

    def idle(self, d, usage, text):
        """Heartbeat with a custom 'now' text (the session uses it between stories)."""
        if self.finished:
            return
        msg = {"type": "heartbeat", "status": self._status(d, "working")}
        msg.update(self._snapshot_fields(d, usage))
        msg["now"] = str(text)[:200]
        self._put(msg)

    def done(self, d, usage, flush_seconds=15):
        if self.finished:
            return
        self.finished = True
        t = _last_numbers(d.get("tests"))
        text = "Run %s: %s" % (d.get("verdict") or "finished",
                               ("%d passed, %d failed" % (t["passed"], t["failed"])) if t else "see summary")
        msg = {"type": "done", "message": text[:500]}
        if self._links():
            msg["links"] = self._links()
        self._put(msg)
        if not self.enabled:
            return
        print("[floor] sending final 'done' message", flush=True)
        end = time.time() + flush_seconds
        with self.cv:                           # wait until everything, incl. the message in flight, is out
            while (self.pending or self.inflight) and time.time() < end:
                self.cv.wait(timeout=0.2)
        if self.pending or self.inflight:
            print("[floor] WARNING: 'done' may not have been delivered: %s" % (self.last_result or "no answer"), flush=True)

    # -- sending -------------------------------------------------------------------
    def _put(self, msg):
        if not self.enabled:
            return
        with self.cv:
            kind = msg["type"]
            if kind in STATE_TYPES:                 # a newer state replaces any older unsent one
                self.pending = [m for m in self.pending if m["type"] not in STATE_TYPES]
            elif kind == "done":                    # nothing but the pipeline declaration may precede it
                self.pending = [m for m in self.pending if m["type"] == "pipeline"]
            self.pending.append(msg)
            self.cv.notify_all()

    def _trace(self, text):
        if os.environ.get("FLOOR_TRACE"):
            print("[floor-trace %.1f] %s" % (time.time() % 1000, text), flush=True)

    def _note(self):
        """Print a failure once per distinct text: a wrong URL or token is visible, never noisy."""
        r = self.last_result
        if r and not r[:1].isdigit() and r != getattr(self, "_noted", None):
            self._noted = r
            try:
                print("[floor] " + r, flush=True)
            except Exception:
                pass

    def _worker(self):
        while True:
            with self.cv:
                while not self.pending:
                    self.cv.wait()
                msg = self.pending.pop(0)
                self.inflight = True
            try:
                self._send(msg)
            except Exception as e:                  # never let reporting hurt the factory
                self.last_result = "error on %s: %s" % (msg.get("type"), e)
            finally:
                self._note()
                with self.cv:
                    self.inflight = False
                    self.cv.notify_all()

    def _send(self, msg):
        kind = msg.get("type")
        now = time.time()
        self.sent = [t for t in self.sent if now - t < 60]
        if kind != "done":
            if len(self.sent) >= MAX_PER_MINUTE:
                self._trace("dropped %s (per-minute cap)" % kind)
                return                              # the next heartbeat carries the same totals
            if self.sent and now - self.sent[-1] < MIN_GAP_S:
                time.sleep(MIN_GAP_S - (now - self.sent[-1]))
        body = json.dumps(msg).encode("utf-8")
        if len(body) > 32000:                       # server cap is 32 KB
            msg.pop("links", None)
            body = json.dumps(msg).encode("utf-8")
        # A named User-Agent is required: CDN bot protection answers urllib's default one with 403 (code 1010).
        req = urllib.request.Request(self.url, data=body, headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + self.token,
            "User-Agent": "buildathon-factory/1.0"})
        self.sent.append(time.time())
        self._trace("posting %s" % kind)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                self.last_result = "%s %s" % (r.status, kind)
                if kind == "done":
                    print("[floor] 'done' accepted by the server (%s)" % r.status, flush=True)
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                detail = ""
            self.last_result = "HTTP %s on %s %s" % (e.code, kind, detail)
