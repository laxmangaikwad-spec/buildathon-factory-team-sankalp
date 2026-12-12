"""GitHub helpers: repo slug parsing, token discovery, secret redaction, issue watcher (stdlib only)."""
import json
import os
import re
import subprocess
import threading
import time
import urllib.request

DEFAULT_API = "https://api.github.com"

_REDACT = [
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]*@"), r"\1***@"),
    (re.compile(r"x-access-token:[^@\s'\"]+@?", re.I), "x-access-token:***"),
    (re.compile(r"\b(Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=\-]{6,}", re.I), r"\1 ***"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}"), "***"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{10,}"), "***"),
    (re.compile(r"\bllm_[A-Za-z0-9_\-]{8,}"), "llm_***"),
    (re.compile(r"\bft_[A-Za-z0-9_\-]{8,}"), "ft_***"),
]


def redact(text):
    """Hide tokens/credentials in any text. Always returns a str."""
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    for rx, rep in _REDACT:
        text = rx.sub(rep, text)
    return text


def github_slug(url):
    """(owner, repo) from a GitHub URL, ssh form or 'owner/repo'; else None."""
    u = (url or "").strip()
    if not u:
        return None
    m = re.match(r"^(?:https?://(?:[^/@]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)"
                 r"([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", u)
    if not m:
        m = re.match(r"^([A-Za-z0-9_.\-]+)/([A-Za-z0-9_.\-]+?)(?:\.git)?$", u)
    if not m:
        return None
    return m.group(1), m.group(2)


def find_token(cfg=None):
    """Token from env, else one embedded in cfg['repo_url'], else `gh auth token`, else ''."""
    for k in ("GITHUB_TOKEN", "GH_TOKEN", "FACTORY_GIT_TOKEN"):
        v = (os.environ.get(k) or "").strip()
        if v:
            return v
    m = re.match(r"^https?://(?:[^/@:]+:)?([^/@:]+)@", ((cfg or {}).get("repo_url") or "").strip())
    if m and m.group(1).lower() not in ("git", "x-access-token"):
        return m.group(1)
    try:
        p = subprocess.run(["gh", "auth", "token"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL, timeout=10)
        if p.returncode == 0:
            return p.stdout.decode("utf-8", "replace").strip()
    except Exception:
        pass
    return ""


def story_text(issue):
    labels = ", ".join(issue.get("labels") or [])
    text = "GitHub issue #%s: %s\n\n%s" % (issue.get("number"), issue.get("title", ""), (issue.get("body") or "").strip())
    if labels:
        text += "\n\nLabels: " + labels
    return text


def _norm(raw):
    labels = []
    for l in raw.get("labels") or []:
        labels.append(l.get("name", "") if isinstance(l, dict) else str(l))
    return {"number": int(raw.get("number", 0)), "title": raw.get("title") or "", "body": raw.get("body") or "",
            "labels": [l for l in labels if l], "url": raw.get("html_url") or raw.get("url") or "",
            "created_at": raw.get("created_at") or ""}


class IssueWatcher:
    def __init__(self, cfg, slug=None, token=""):
        self.cfg = cfg or {}
        self.slug = slug
        self.token = token or ""
        self.source = (self.cfg.get("issues_source") or "off").strip()
        self.api = (self.cfg.get("github_api_base") or DEFAULT_API).rstrip("/")
        self.seen = set()
        self._thread = None
        self._stop = threading.Event()
        self.last_error = ""

    def _fetch(self):
        src = self.source
        if src.startswith("file:"):
            with open(src[5:], "r", encoding="utf-8") as f:
                data = json.load(f)
        elif src == "github":
            if not self.slug:
                return []
            # newest first, so fresh issues are always in the first page however many are open
            url = "%s/repos/%s/%s/issues?state=open&sort=created&direction=desc&per_page=100" % (
                self.api, self.slug[0], self.slug[1])
            hdr = {"User-Agent": "buildathon-factory", "Accept": "application/vnd.github+json"}
            if self.token:
                hdr["Authorization"] = "Bearer " + self.token
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=10) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
        else:
            return []
        out = []
        for raw in data if isinstance(data, list) else []:
            if not isinstance(raw, dict) or "pull_request" in raw:
                continue
            try:
                out.append(_norm(raw))
            except Exception:
                continue
        out.sort(key=lambda i: (i["created_at"], i["number"]))
        return out

    def _safe_fetch(self):
        try:
            self.last_error = ""
            return self._fetch()
        except Exception as e:
            self.last_error = redact("%s: %s" % (type(e).__name__, e))
            return []

    def prime(self, include_existing=False, tries=4, pause=3.0):
        """Remember currently open issues; they are not stories unless include_existing.
        If the first fetch keeps failing, fall back to a time filter: only issues created after
        now count as new, so a network blip never turns every old issue into a story."""
        if include_existing:
            return True
        for attempt in range(max(1, tries)):
            items = self._safe_fetch()
            if not self.last_error:
                for i in items:
                    self.seen.add(i["number"])
                return True
            if attempt + 1 < tries:
                time.sleep(pause)
        self.since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return False

    def poll(self):
        new = []
        since = getattr(self, "since", None)
        for i in self._safe_fetch():
            if i["number"] in self.seen:
                continue
            self.seen.add(i["number"])
            if since and i.get("created_at") and i["created_at"] < since:
                continue                         # was already open at the start
            new.append(i)
        return new

    def start(self, callback, interval=None):
        if self._thread and self._thread.is_alive():
            return
        iv = float(interval if interval is not None else self.cfg.get("issues_poll_seconds", 30) or 30)
        self._stop.clear()

        def loop():
            while not self._stop.is_set():
                for i in self.poll():
                    try:
                        callback(i)
                    except Exception:
                        pass
                self._stop.wait(iv)

        self._thread = threading.Thread(target=loop, name="issue-watcher", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
