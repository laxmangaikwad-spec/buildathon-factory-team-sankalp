"""Publish human-readable proof of how the factory worked into the TARGET repo.

Writes FACTORY.md, a README block and factory-logs/ (redacted copies of run artefacts),
then commits them with git.commit_all. Generated purely from the session dict and the
run directories: no model call, nothing invented ("not recorded" when data is missing).
Never raises out of publish_docs.
"""
import glob
import json
import os
import re
import shutil

from . import ROOT

BEGIN = "<!-- factory:begin -->"
END = "<!-- factory:end -->"
MAX_FILE = 1_500_000
CAP = 15
RUN_FILES = ["plan.json", "repo_map.json", "baseline.json", "review.json", "tests.json",
             "final.json", "summary.md", "changes.patch"]

_LOCAL_PATTERNS = [
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\bbasic\s+[A-Za-z0-9+/=]{12,}"), "Basic [REDACTED]"),
    (re.compile(r"x-access-token:[^@\s\"']+@"), "x-access-token:[REDACTED]@"),
    (re.compile(r"\b(?:llm|ft)_[A-Za-z0-9_\-]{8,}"), "[REDACTED]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"), "[REDACTED]"),
]


def _redact(text):
    """Apply the shared redactor when available, then always the local patterns."""
    if not isinstance(text, str):
        text = str(text)
    try:
        from .remote import redact as _r
        text = _r(text)
    except Exception:
        pass
    for rx, rep in _LOCAL_PATTERNS:
        text = rx.sub(rep, text)
    return text


def _truncate(text, limit=MAX_FILE):
    if len(text) <= limit:
        return text
    half = limit // 2
    cut = len(text) - 2 * half
    return (text[:half] + "\n[... factory: %d characters truncated (file over %d bytes) ...]\n" % (cut, limit)
            + text[-half:])


def _read(path):
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
        return f.read()


def _write(path, text):
    """Write only when changed. Returns True if written."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if os.path.isfile(path):
        try:
            if _read(path) == text:
                return False
        except Exception:
            pass
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return True


def _copy_redacted(src, dst):
    try:
        _write(dst, _truncate(_redact(_read(src))))
    except Exception as e:
        print("[publish] could not copy %s: %s" % (os.path.basename(src), _redact(str(e))))


# ------------------------------------------------------------------ helpers for text
def _g(d, k, default=None):
    return d.get(k, default) if isinstance(d, dict) else default


def _s(v, default="not recorded"):
    if v is None or v == "" or v == []:
        return default
    return _redact(str(v)).replace("\r", " ").replace("\n", " ").strip() or default


def _short(v, n=160):
    t = _s(v)
    return t if len(t) <= n else t[:n - 3] + "..."


def _capped(items, fmt, cap=CAP):
    items = list(items or [])
    out = [fmt(x) for x in items[:cap]]
    if len(items) > cap:
        out.append("- ...and %d more" % (len(items) - cap))
    return out


def _fmt_secs(s):
    try:
        s = int(float(s))
    except Exception:
        return "not recorded"
    return "%dh %02dm" % (s // 3600, s % 3600 // 60) if s >= 3600 else "%dm %02ds" % (s // 60, s % 60)


def _tests(story):
    t = _g(story, "tests") or {}
    return _s(_g(t, "baseline")), _s(_g(t, "final"))


def _e2e_text(e):
    if not isinstance(e, dict):
        return "not recorded"
    if not e.get("ran"):
        return "not run"
    return "exit %s, passed %s, failed %s" % (_s(e.get("exit")), _s(e.get("passed")), _s(e.get("failed")))


# ------------------------------------------------------------------ FACTORY.md
def build_factory_md(session, cfg=None):
    session = session if isinstance(session, dict) else {}
    cfg = cfg or {}
    stories = [s for s in (session.get("stories") or []) if isinstance(s, dict)]
    L = []
    L.append("# FACTORY.md - how this repository was built")
    L.append("")
    L.append("Generated from the factory's own session record (no model call). Where a value was not "
             "captured it says `not recorded`.")
    L.append("")
    L.append("- Session: %s | Model: %s | Duration: %s" % (
        _s(session.get("session_id")), _s(session.get("model")), _fmt_secs(session.get("elapsed_s"))))
    L.append("- Stories: %d | Repo: %s" % (len(stories), _s(session.get("repo"))))
    L.append("")

    L.append("## 1. How this factory works")
    L.append("")
    L.append("Each story runs the same stages. Progress is written to disk after every step, so a run can resume.")
    L.append("")
    L.append("| Stage | What happens |")
    L.append("|---|---|")
    for st, what in [
        ("intake", "request or GitHub issue turned into a story"),
        ("baseline", "install, set up services, run existing tests and build once to learn what already passes"),
        ("understand", "read-only agent maps the repo (repo_map.json)"),
        ("plan", "planner splits the story into small tasks, lists assumptions and questions"),
        ("implement", "an implementer agent does one task at a time"),
        ("tests", "a separate tester agent writes tests for the new behaviour"),
        ("review", "a second agent reviews the change against checklists"),
        ("final", "full test, build, typecheck and e2e gate, then merge"),
        ("publish", "this file, a README block and factory-logs/ are written and committed")]:
        L.append("| %s | %s |" % (st, what))
    L.append("")
    L.append("Safety guarantees:")
    L.append("- Every run works on its own branch; the default branch only moves when the final gate passes.")
    L.append("- One commit per green step (task, tests, review fix); a step that breaks tests is reverted.")
    L.append("- Regressions against the baseline are reverted; existing tests are protected from edits.")
    L.append("- A second agent reviews the work, separate from the one that wrote it.")
    L.append("- Only the factory commits, under its own git identity (%s)." % _s(
        "%s <%s>" % (cfg.get("git_name", "buildathon-factory"), cfg.get("git_email", "factory@local"))))
    L.append("")

    L.append("## 2. How it tested its own work")
    L.append("")
    if not stories:
        L.append("No stories recorded.")
    else:
        L.append("| Story | Verdict | Tasks | Tests before -> after | Review | Build | Typecheck | E2E |")
        L.append("|---|---|---|---|---|---|---|---|")
        for s in stories[:CAP]:
            b, f = _tests(s)
            rv = _g(s, "review")
            rvt = ("%s checks, %s failed" % (_s(rv.get("checks")), _s(rv.get("failed")))) if isinstance(rv, dict) else "not recorded"
            td, tt = s.get("tasks_done"), s.get("tasks_total")
            tasks = "%s/%s" % (td, tt) if td is not None and tt is not None else "not recorded"
            L.append("| %s | %s | %s | %s -> %s | %s | %s | %s | %s |" % (
                _short(s.get("title") or s.get("id"), 50).replace("|", "/"), _s(s.get("verdict")), tasks, b, f, rvt,
                _s(s.get("build")), _s(s.get("typecheck")), _e2e_text(s.get("e2e"))))
        if len(stories) > CAP:
            L.append("")
            L.append("- ...and %d more stories" % (len(stories) - CAP))
        L.append("")
        for s in stories[:CAP]:
            nt = s.get("new_test_files") or []
            if nt:
                shown = ", ".join("`%s`" % _s(x) for x in nt[:5])
                more = " (+%d more)" % (len(nt) - 5) if len(nt) > 5 else ""
                L.append("- New tests for \"%s\": %s%s" % (_short(s.get("title") or s.get("id"), 50), shown, more))
    L.append("")

    L.append("## 3. Decisions and why")
    L.append("")
    decs = []
    for s in stories:
        for d in (s.get("decisions") or []):
            if isinstance(d, dict):
                decs.append((s, d))
    if not decs:
        L.append("No decisions recorded.")
    else:
        L.extend(_capped(decs, lambda sd: "- [%s] %s%s (story: %s)" % (
            _s(sd[1].get("kind")), _short(sd[1].get("text"), 200),
            (" - why: " + _short(sd[1].get("why"), 160)) if sd[1].get("why") else "",
            _short(sd[0].get("title") or sd[0].get("id"), 40))))
    L.append("")

    L.append("## 4. Where it got stuck and what was done")
    L.append("")
    stuck = []
    for s in stories:
        for x in (s.get("stuck") or []):
            stuck.append((s, x))
    if stuck:
        L.extend(_capped(stuck, lambda sx: "- %s: %s" % (_short(sx[0].get("title") or sx[0].get("id"), 40), _short(sx[1], 220))))
    else:
        L.append("Nothing recorded as stuck.")
    errs = session.get("errors") or []
    if errs:
        L.append("")
        L.append("Errors:")
        L.extend(_capped(errs, lambda e: "- %s" % _short(e, 200)))
    L.append("")
    hi = [h for h in (session.get("human_interventions") or []) if h is not None]
    L.append("Human interventions: %d" % len(hi) if hi else "Human interventions: none recorded")
    if hi:
        L.extend(_capped(hi, lambda h: "- %s: %s" % (_s(_g(h, "when")), _short(_g(h, "what") if isinstance(h, dict) else h, 200))))
    L.append("")

    L.append("## 5. Cost and usage")
    L.append("")
    u = session.get("usage")
    if isinstance(u, dict):
        L.append("- Model calls: %s | Tokens in/out: %s / %s | Cost: %s" % (
            _s(u.get("calls")), _s(u.get("tokens_in")), _s(u.get("tokens_out")), _s(u.get("cost"))))
    else:
        L.append("- Usage: not recorded")
    L.append("- Wall time: %s" % _fmt_secs(session.get("elapsed_s")))
    L.append("")
    L.append("Raw evidence (transcripts, plans, test results, patches) is in `%s/`." % (cfg.get("logs_dir_name") or "factory-logs"))
    L.append("")
    return "\n".join(L)


# ------------------------------------------------------------------ README block
def build_readme_block(session, cfg=None):
    stories = [s for s in ((session or {}).get("stories") or []) if isinstance(s, dict)]
    L = [BEGIN, "## Built by the factory", "",
         "Delivered stories (details in [FACTORY.md](FACTORY.md)):", ""]
    if not stories:
        L.append("- none recorded")
    for s in stories[:CAP]:
        files = s.get("files_changed") or []
        fl = ", ".join("`%s`" % _s(f) for f in files[:4]) + (" +%d more" % (len(files) - 4) if len(files) > 4 else "")
        L.append("- **%s** - %s%s" % (_short(s.get("title") or s.get("id"), 80), _s(s.get("verdict")),
                                      (" - files: " + fl) if files else ""))
    if len(stories) > CAP:
        L.append("- ...and %d more" % (len(stories) - CAP))
    L.append("")
    L.append(END)
    return "\n".join(L)


def _apply_block(existing, block):
    if existing is None:
        return block + "\n"
    i = existing.find(BEGIN)
    j = existing.find(END, i + 1) if i >= 0 else -1
    if i >= 0 and j >= 0:
        return existing[:i] + block + existing[j + len(END):]
    sep = "" if not existing else ("\n" if existing.endswith("\n") else "\n\n")
    if existing and not existing.endswith("\n\n"):
        sep = "\n\n" if existing.endswith("\n") else "\n\n"
    return existing + sep + block + "\n"


# ------------------------------------------------------------------ logs
def _safe_name(x):
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(x))[:80] or "run"


def _copy_run(run_dir, dest):
    if not run_dir or not os.path.isdir(run_dir):
        return
    for name in RUN_FILES:
        p = os.path.join(run_dir, name)
        if os.path.isfile(p):
            _copy_redacted(p, os.path.join(dest, name))
    for p in sorted(glob.glob(os.path.join(run_dir, "task_*.json"))):
        _copy_redacted(p, os.path.join(dest, os.path.basename(p)))
    for p in sorted(glob.glob(os.path.join(run_dir, "transcripts", "*.jsonl"))):
        _copy_redacted(p, os.path.join(dest, "transcripts", os.path.basename(p)))


def _copy_prompts(logs):
    for sub in ("prompts", "checklists"):
        for p in sorted(glob.glob(os.path.join(ROOT, sub, "*.md"))):
            _copy_redacted(p, os.path.join(logs, "prompts", sub, os.path.basename(p)))


def publish_docs(repo, git, cfg, session):
    """Write FACTORY.md, README block and factory-logs/, then commit. Returns hash or None."""
    try:
        cfg = cfg or {}
        session = session if isinstance(session, dict) else {}
        logs_name = cfg.get("logs_dir_name") or "factory-logs"
        logs = os.path.join(repo, logs_name)
        _write(os.path.join(repo, "FACTORY.md"), _redact(build_factory_md(session, cfg)))
        rp = os.path.join(repo, "README.md")
        existing = _read(rp) if os.path.isfile(rp) else None
        _write(rp, _apply_block(existing, build_readme_block(session, cfg)))
        for s in (session.get("stories") or []):
            if not isinstance(s, dict):
                continue
            rd = s.get("run_dir")
            if rd:
                _copy_run(rd, os.path.join(logs, _safe_name(s.get("run_id") or os.path.basename(rd.rstrip("/\\")))))
        _copy_prompts(logs)
        _write(os.path.join(logs, "session.json"),
               _redact(json.dumps(session, indent=2, sort_keys=True, default=str)) + "\n")
        return git.commit_all("factory: docs and logs")
    except Exception as e:
        print("[publish] failed: %s" % _redact(str(e)))
        return None
