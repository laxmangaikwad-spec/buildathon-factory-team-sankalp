"""Git safety: branch per run, commit per green step, revert on red, protect existing tests."""
import base64
import os
import re
import subprocess
from urllib.parse import urlsplit, urlunsplit

from .util import is_test_path

IGNORE_DIRS = ["node_modules", ".venv", "venv", "target", "build", "dist", "__pycache__", ".gradle",
               "bin", "obj", ".pytest_cache", ".idea", ".vscode"]

def _junk(path):
    """True if a repo-relative path sits inside an ignored dir (e.g. tests/__pycache__/x.pyc)."""
    return any(p in IGNORE_DIRS for p in path.replace("\\", "/").split("/")[:-1])


DEFAULT_NAME = "buildathon-factory"
DEFAULT_EMAIL = "factory@local"
NET_TIMEOUT = 120


def _ident(name, email):
    return ["-c", "user.name=%s" % name, "-c", "user.email=%s" % email,
            "-c", "core.autocrlf=false", "-c", "core.safecrlf=false"]


IDENT = _ident(DEFAULT_NAME, DEFAULT_EMAIL)  # kept for backwards compatibility


def _redact(text):
    try:
        from .remote import redact
        return redact(text)
    except Exception:
        return re.sub(r"(?i)(bearer|basic)\s+\S+|x-access-token:\S+|\b(gh[pousr]_|github_pat_|llm_|ft_)\w+",
                      "***", text or "")


def _strip_userinfo(url):
    """Return (clean_url, secret_found_in_url)."""
    try:
        sp = urlsplit(url)
        if sp.scheme in ("http", "https") and "@" in sp.netloc:
            cred, host = sp.netloc.rsplit("@", 1)
            secret = cred.split(":", 1)[1] if ":" in cred else cred
            return urlunsplit((sp.scheme, host, sp.path, sp.query, sp.fragment)), secret
    except Exception:
        pass
    return url, ""


class Git:
    def __init__(self, repo, name=None, email=None, token=None):
        self.repo = repo
        self.name = name or DEFAULT_NAME
        self.email = email or DEFAULT_EMAIL
        self.token = token or ""
        self._ident = _ident(self.name, self.email)

    def run(self, *args, check=False):
        p = subprocess.run(["git"] + self._ident + list(args), cwd=self.repo, stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        out = p.stdout.decode("utf-8", "replace")
        if check and p.returncode != 0:
            raise RuntimeError("git %s failed: %s" % (" ".join(args), out[-500:]))
        return p.returncode, out

    # ---- network ----
    def _net_env(self, url):
        env = dict(os.environ)
        env["GIT_TERMINAL_PROMPT"] = "0"
        env["GCM_INTERACTIVE"] = "never"
        for k in ("GIT_ASKPASS", "SSH_ASKPASS"):
            env.pop(k, None)
        env["GIT_CONFIG_COUNT"] = "0"
        if self.token and url and url.lower().startswith("https://"):
            netloc = urlsplit(url).netloc.rsplit("@", 1)[-1]
            cred = base64.b64encode(("x-access-token:%s" % self.token).encode("utf-8")).decode("ascii")
            env["GIT_CONFIG_COUNT"] = "1"
            # scoped to this host so the header is never sent elsewhere (e.g. on a redirect)
            env["GIT_CONFIG_KEY_0"] = "http.https://%s/.extraheader" % netloc
            env["GIT_CONFIG_VALUE_0"] = "Authorization: Basic %s" % cred
        return env

    def _target_url(self, args):
        for a in args:
            if isinstance(a, str) and re.match(r"^https?://", a, re.I):
                return a
        if self.repo and os.path.isdir(self.repo):
            code, out = self.run("remote", "get-url", "origin")
            if code == 0:
                return out.strip()
        return ""

    def net(self, *args, cwd=None):
        """Networked git command (clone/fetch/push). Auth only via env; output redacted. -> (code, out)."""
        env = self._net_env(self._target_url(args))
        try:
            p = subprocess.run(["git"] + self._ident + list(args), cwd=cwd or self.repo, env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                               timeout=NET_TIMEOUT)
        except subprocess.TimeoutExpired:
            return 124, "git %s timed out after %ds" % (args[0] if args else "", NET_TIMEOUT)
        except Exception as e:
            return 1, _redact("git %s could not run: %s" % (args[0] if args else "", e))
        out = _redact(p.stdout.decode("utf-8", "replace"))
        if self.token:
            out = out.replace(self.token, "***")
        return p.returncode, out

    @staticmethod
    def clone(url, dest, token=None, name=None, email=None, branch=None):
        """Clone url into dest (token via env only). Returns a Git for dest; raises RuntimeError (redacted)."""
        clean, embedded = _strip_userinfo(url)
        tok = token or embedded or ""
        dest = os.path.abspath(dest)
        parent = os.path.dirname(dest) or "."
        os.makedirs(parent, exist_ok=True)
        g = Git(dest, name=name, email=email, token=tok)
        args = ["clone", "-q"]
        if branch:
            args += ["--branch", branch]
        args += [clean, dest]
        code, out = g.net(*args, cwd=parent)
        if code != 0:
            raise RuntimeError("git clone failed: %s" % _redact(out.strip())[-500:])
        return g

    def remote_url(self, name="origin"):
        code, out = self.run("remote", "get-url", name)
        return _redact(out.strip()) if code == 0 else ""

    def default_branch(self):
        code, out = self.run("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
        if code == 0 and out.strip():
            b = out.strip()
            return b[len("origin/"):] if b.startswith("origin/") else b
        code, out = self.run("rev-parse", "--abbrev-ref", "HEAD")
        b = out.strip()
        if code == 0 and b and b != "HEAD":
            return b
        return "main"

    def fetch(self):
        code, out = self.net("fetch", "--prune", "origin")
        return code == 0, out.strip()[-300:]

    def push_commit(self, commit, branch):
        """Push `commit` to origin/<branch>. Never forces. -> (ok, message)."""
        code, out = self.net("push", "origin", "%s:refs/heads/%s" % (commit, branch))
        if code == 0:
            return True, "pushed %s to %s" % (commit[:8], branch)
        low = out.lower()
        if "non-fast-forward" in low or "rejected" in low or "fetch first" in low:
            self.fetch()
            return False, "rejected (remote has newer commits; not forcing): %s" % out.strip()[-200:]
        return False, "push failed: %s" % out.strip()[-300:]

    def push_branch(self, branch):
        code, out = self.net("push", "origin", "%s:refs/heads/%s" % (branch, branch))
        if code == 0:
            return True, "pushed branch %s" % branch
        return False, "push failed: %s" % out.strip()[-300:]

    def is_repo(self):
        """True only if self.repo is itself the top level of a git repo (not a folder inside a bigger one)."""
        code, out = self.run("rev-parse", "--show-toplevel")
        if code != 0:
            return False
        top = os.path.normcase(os.path.realpath(out.strip().splitlines()[-1]))
        return top == os.path.normcase(os.path.realpath(self.repo))

    def ensure_repo(self):
        """Make sure there is a repo with at least one commit. Returns True if we created it."""
        created = False
        if not self.is_repo():
            self.run("init", check=True)
            created = True
        code, _ = self.run("rev-parse", "HEAD")
        if code != 0:
            self.commit_all("factory: initial snapshot")
        return created

    def branch(self):
        code, out = self.run("rev-parse", "--abbrev-ref", "HEAD")
        if code == 0 and out.strip():
            return out.strip()
        code, out = self.run("symbolic-ref", "--short", "HEAD")      # unborn branch (empty repo)
        return out.strip() if code == 0 else ""

    def head(self):
        _, out = self.run("rev-parse", "HEAD")
        return out.strip()

    def create_branch(self, name):
        self.run("checkout", "-B", name, check=True)

    def checkout(self, name):
        return self.run("checkout", name)

    def has_changes(self):
        _, out = self.run("status", "--porcelain")
        return bool(out.strip())

    def commit_all(self, message):
        """Stage everything (minus junk dirs) and commit. Returns the new hash, or None if nothing changed."""
        spec = ["add", "-A", "--", "."] + [":(exclude,glob)**/%s/**" % d for d in IGNORE_DIRS]
        self.run(*spec)
        if not self.has_changes():
            return None
        code, out = self.run("commit", "-q", "-m", message)
        if code != 0:
            # nothing staged (e.g. only ignored files changed)
            return None
        return self.head()

    def reset_to(self, commit):
        self.run("reset", "--hard", commit)
        args = ["clean", "-fd"]
        for d in IGNORE_DIRS:
            args += ["-e", d]
        self.run(*args)

    def tracked_files(self):
        _, out = self.run("ls-files")
        return [l.strip() for l in out.splitlines() if l.strip()]

    def tracked_test_files(self):
        return set(f for f in self.tracked_files() if is_test_path(f))

    def changed_files(self, since):
        """Files changed in the working tree or commits since `since` -> {path: status}."""
        res = {}
        _, out = self.run("diff", "--name-status", since)
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and not _junk(parts[-1]):
                res[parts[-1]] = parts[0][0]
        _, out = self.run("ls-files", "--others", "--exclude-standard")
        for line in out.splitlines():
            path = line.strip()
            if path and not _junk(path):
                res[path] = "A"
        return res

    def restore_protected(self, protected, since):
        """Undo edits/deletions of protected (existing test) files. Returns the list restored."""
        fixed = []
        for path, st in self.changed_files(since).items():
            if path in protected and st in ("M", "D", "R", "T"):
                self.run("checkout", since, "--", path)
                fixed.append(path)
        return fixed

    def diff(self, since, limit=14000):
        skip = [":(exclude,glob)**/%s/**" % d for d in IGNORE_DIRS]
        self.run("add", "-A", "-N", "--", ".", *skip)
        _, out = self.run("diff", since, "--", ".", *skip)
        if len(out) > limit:
            out = out[:limit] + "\n...[diff cut: %d more characters]..." % (len(out) - limit)
        return out

    def merge_into(self, original, factory_branch):
        """Fast-forward `original` to the factory branch. Returns (ok, message)."""
        code, out = self.run("checkout", original)
        if code != 0:
            return False, "could not check out %s: %s" % (original, out[-200:])
        code, out = self.run("merge", "--ff-only", factory_branch)
        if code != 0:
            self.run("checkout", factory_branch)
            return False, "fast-forward failed: %s" % out[-200:]
        return True, "merged into %s" % original
