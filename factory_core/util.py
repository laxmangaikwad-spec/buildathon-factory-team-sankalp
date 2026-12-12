"""Small helpers: JSON extraction, schema validation, shell runner, text tools."""
import datetime
import json
import os
import re
import signal
import subprocess
import sys
import time


def now_iso():
    return datetime.datetime.now().isoformat(timespec="seconds")


def tail(text, limit=6000):
    text = text or ""
    if len(text) <= limit:
        return text
    return "...[cut]...\n" + text[-limit:]


def head(text, limit=6000):
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[cut]..."


def extract_json(text):
    """Return the first JSON object found in text (fenced or bare), else None."""
    if not text:
        return None
    text = text[:300000]
    candidates = []
    for m in re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S):
        candidates.append(m.group(1))
    start = text.find("{")
    guard = 0
    while start != -1 and guard < 50:
        guard += 1
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            c = text[i]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
            else:
                if c == '"':
                    in_str = True
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0:
                        candidates.append(text[start:i + 1])
                        break
        start = text.find("{", start + 1)
    for c in candidates:
        try:
            obj = json.loads(c)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    return None


_TYPES = {
    "object": dict, "array": list, "string": str,
    "integer": int, "number": (int, float), "boolean": bool,
}


def validate(value, schema, path="$"):
    """Tiny JSON-Schema subset: type, enum, required, properties, items, minItems, maxItems."""
    errs = []
    t = schema.get("type")
    if t:
        py = _TYPES[t]
        bad_bool = t in ("integer", "number") and isinstance(value, bool)
        if not isinstance(value, py) or bad_bool:
            return ["%s: expected %s" % (path, t)]
    if "enum" in schema and value not in schema["enum"]:
        errs.append("%s: must be one of %s" % (path, schema["enum"]))
    if t == "object":
        for k in schema.get("required", []):
            if k not in value:
                errs.append("%s.%s: missing" % (path, k))
        for k, sub in schema.get("properties", {}).items():
            if k in value:
                errs += validate(value[k], sub, "%s.%s" % (path, k))
    if t == "array":
        if "minItems" in schema and len(value) < schema["minItems"]:
            errs.append("%s: needs at least %d items" % (path, schema["minItems"]))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errs.append("%s: at most %d items" % (path, schema["maxItems"]))
        it = schema.get("items")
        if it:
            for i, x in enumerate(value):
                errs += validate(x, it, "%s[%d]" % (path, i))
    return errs


# The factory's own secrets never reach commands the model runs or the target repo's scripts, so they
# cannot end up in transcripts, factory-logs/ or commits. (Package-registry tokens such as NPM_TOKEN stay:
# installs need them.)
FACTORY_SECRETS = ("GITHUB_TOKEN", "GH_TOKEN", "FACTORY_GIT_TOKEN", "FACTORY_FLOOR_TOKEN", "FACTORY_TOKEN",
                   "FACTORY_API_KEY", "OPENAI_API_KEY")


def run_shell(cmd, cwd, timeout=300, env=None):
    """Run a shell command. Returns (exit_code, output, timed_out). Kills the process tree on timeout."""
    full_env = {k: v for k, v in os.environ.items() if k.upper() not in FACTORY_SECRETS}
    if env:
        full_env.update(env)
    full_env.setdefault("CI", "true")
    full_env.setdefault("PYTHONIOENCODING", "utf-8")
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x00000200  # CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        p = subprocess.Popen(
            cmd, cwd=cwd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, env=full_env, **kwargs)
    except Exception as e:  # pragma: no cover
        return 127, "could not start command: %s" % e, False
    try:
        out, _ = p.communicate(timeout=timeout)
        return p.returncode, out.decode("utf-8", "replace"), False
    except subprocess.TimeoutExpired:
        _kill_tree(p)
        try:
            out, _ = p.communicate(timeout=5)
        except Exception:
            out = b""
        return 124, out.decode("utf-8", "replace") + "\n[killed: timeout after %ss]" % timeout, True


def _kill_tree(p):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.killpg(os.getpgid(p.pid), signal.SIGKILL)
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


def is_test_path(rel):
    """True if a repo-relative path looks like a test file."""
    r = rel.replace("\\", "/").lower()
    name = r.rsplit("/", 1)[-1]
    parts = r.split("/")
    if any(p in ("tests", "test", "__tests__", "spec", "specs") for p in parts[:-1]):
        return True
    if "src/test/" in r:
        return True
    if name.startswith("test_") or name.endswith("_test.py") or name.endswith("_test.go"):
        return True
    if re.search(r"\.(test|spec)\.[a-z]+$", name):
        return True
    if re.search(r"(test|tests|it|spec)\.(java|kt|cs|scala|rb|php)$", name):
        return True
    return False


def read_text(path, limit=None):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = f.read()
        return data if limit is None else data[:limit]
    except Exception:
        return ""


def write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    for _ in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: a reader holds the file
            time.sleep(0.1)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def py_cmd():
    exe = sys.executable or "python"
    return '"%s"' % exe if " " in exe else exe
