"""Stack detection, test commands, and test-output parsers.

Every parser returns the same shape:
    {"exit": int, "timed_out": bool, "passed": int|None, "failed": int|None,
     "failing": [names], "tail": str}
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys

from .util import py_cmd, read_text, run_shell, tail


def _exists(repo, *names):
    return any(os.path.exists(os.path.join(repo, n)) for n in names)


def _glob_ext(repo, ext, depth=2):
    base = os.path.abspath(repo)
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "target", "bin", "obj", ".venv", "venv")]
        if root[len(base):].count(os.sep) >= depth:
            dirs[:] = []
        if any(f.endswith(ext) for f in files):
            return True
    return False


def _pytest_available(repo):
    code, out, _ = run_shell('%s -m pytest --version' % py_cmd(), repo, timeout=60)
    return code == 0


def detect(repo, cfg):
    """Return {"stack", "install_cmd", "build_cmd", "test_cmd", "notes", "package_manager",
    "typecheck_cmd", "services_cmd", "setup_cmds", "e2e_cmd"}."""
    info = {"stack": "unknown", "install_cmd": "", "build_cmd": "", "test_cmd": "", "notes": [],
            "package_manager": "", "typecheck_cmd": "", "services_cmd": "", "setup_cmds": [], "e2e_cmd": ""}
    if _exists(repo, "pom.xml"):
        mvn = "mvnw.cmd" if os.name == "nt" and _exists(repo, "mvnw.cmd") else ("./mvnw" if _exists(repo, "mvnw") else "mvn")
        info.update(stack="maven", test_cmd="%s -B -q test" % mvn)
    elif _exists(repo, "build.gradle", "build.gradle.kts"):
        g = "gradlew.bat" if os.name == "nt" and _exists(repo, "gradlew.bat") else ("./gradlew" if _exists(repo, "gradlew") else "gradle")
        info.update(stack="gradle", test_cmd="%s test --console=plain" % g)
    elif _exists(repo, "package.json"):
        _detect_node(repo, info)
    elif _exists(repo, "go.mod"):
        info.update(stack="go", test_cmd="go test ./...")
    elif _exists(repo, "Cargo.toml"):
        info.update(stack="cargo", test_cmd="cargo test")
    elif _exists(repo, "pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini", "requirements.txt") or _glob_ext(repo, ".py"):
        if _exists(repo, "requirements.txt") and not _exists(repo, ".venv", "venv"):
            info["install_cmd"] = "%s -m pip install -q -r requirements.txt" % py_cmd()
        if _pytest_available(repo) or "pytest" in read_text(os.path.join(repo, "requirements.txt")) + read_text(os.path.join(repo, "pyproject.toml")):
            info.update(stack="pytest", test_cmd="%s -m pytest -q -p no:cacheprovider" % py_cmd())
        else:
            info.update(stack="unittest", test_cmd="%s -m unittest discover -v" % py_cmd())
    elif _exists(repo, "global.json") or _glob_ext(repo, ".csproj") or _glob_ext(repo, ".sln"):
        info.update(stack="dotnet", test_cmd="dotnet test --nologo")
    # services: a compose file at the root, and docker available
    compose = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
    if _exists(repo, *compose):
        if shutil.which("docker"):
            info["services_cmd"] = "docker compose up -d --wait"
        else:
            info["notes"].append("compose file found but docker is not on PATH: services (database) will not be started")
    # explicit overrides always win
    for k in ("install_cmd", "build_cmd", "test_cmd", "typecheck_cmd", "services_cmd", "e2e_cmd"):
        if cfg.get(k):
            info[k] = cfg[k]
    if cfg.get("setup_cmds"):
        info["setup_cmds"] = list(cfg["setup_cmds"])
    return info


def _workspace_globs(repo, pkg):
    globs = []
    p = os.path.join(repo, "pnpm-workspace.yaml")
    if os.path.exists(p):
        in_pk = False
        for line in read_text(p).splitlines():
            if re.match(r"^packages\s*:", line):
                in_pk = True
                continue
            if in_pk:
                m = re.match(r"^\s*-\s*['\"]?([^'\"#\s]+)", line)
                if m:
                    globs.append(m.group(1))
                elif line.strip() and not line.lstrip().startswith("#") and not line.startswith((" ", "\t")):
                    in_pk = False
    ws = pkg.get("workspaces")
    if isinstance(ws, dict):
        ws = ws.get("packages")
    if isinstance(ws, list):
        globs += [g for g in ws if isinstance(g, str)]
    return globs


def _workspace_scripts(repo, pkg):
    """Union of script names declared by workspace packages."""
    names = set()
    for g in _workspace_globs(repo, pkg):
        if g.startswith("!"):
            continue
        for d in glob.glob(os.path.join(repo, g)):
            pj = os.path.join(d, "package.json")
            if os.path.isfile(pj) and "node_modules" not in d:
                try:
                    names.update((json.loads(read_text(pj) or "{}").get("scripts") or {}).keys())
                except Exception:
                    pass
    return names


def _detect_node(repo, info):
    try:
        pkg = json.loads(read_text(os.path.join(repo, "package.json")) or "{}")
        if not isinstance(pkg, dict):
            pkg = {}
    except Exception:
        pkg = {}
    scripts = pkg.get("scripts") or {}
    if not isinstance(scripts, dict):
        scripts = {}
    declared = str(pkg.get("packageManager") or "")
    pnpm_ws = _exists(repo, "pnpm-workspace.yaml")
    pnpm_lock = _exists(repo, "pnpm-lock.yaml")
    if pnpm_lock or pnpm_ws or declared.startswith("pnpm"):
        pm = "pnpm"
    elif _exists(repo, "yarn.lock") and not _exists(repo, "package-lock.json"):
        pm = "yarn"
    else:
        pm = "npm"
    info["package_manager"] = pm
    if pm == "pnpm":
        install = "pnpm install --frozen-lockfile" if pnpm_lock else "pnpm install"
    elif _exists(repo, "package-lock.json"):
        install = "npm ci"
    elif pm == "yarn":
        install = "yarn install --frozen-lockfile"
    else:
        install = "npm install"
    if not os.path.isdir(os.path.join(repo, "node_modules")):
        info["install_cmd"] = install
    workspace = pnpm_ws or bool(_workspace_globs(repo, pkg))
    ws_scripts = _workspace_scripts(repo, pkg) if workspace else set()
    run = {"pnpm": "pnpm run", "yarn": "yarn run", "npm": "npm run"}[pm]
    execc = {"pnpm": "pnpm exec", "yarn": "yarn exec", "npm": "npx"}[pm]

    # tests
    if "test" in scripts:
        if pm == "pnpm":
            test = "pnpm run test"
        else:
            test = "npm test --silent"
            if "vitest" in scripts["test"] and "run" not in scripts["test"] and "--run" not in scripts["test"]:
                test = "npm test --silent -- --run"
        info.update(stack="node", test_cmd=test)
    elif pm == "pnpm" and workspace:
        info.update(stack="node", test_cmd="pnpm -r --if-present run test")
    else:
        info.update(stack="node", test_cmd="")
        info["notes"].append("package.json has no test script")
    # build
    if "build" in scripts:
        info["build_cmd"] = "pnpm run build" if pm == "pnpm" else "npm run build --silent"
    elif pm == "pnpm" and "build" in ws_scripts:
        info["build_cmd"] = "pnpm -r --if-present run build"
    # type check
    tc = [n for n in ("typecheck", "type-check", "check-types", "tsc") if n in scripts]
    if tc:
        info["typecheck_cmd"] = "%s %s" % (run, tc[0])
    elif pm == "pnpm" and workspace and ({"typecheck", "type-check", "check-types"} & ws_scripts):
        name = [n for n in ("typecheck", "type-check", "check-types") if n in ws_scripts][0]
        info["typecheck_cmd"] = "pnpm -r --if-present run %s" % name
    elif _exists(repo, "tsconfig.json"):
        deps = {}
        deps.update(pkg.get("dependencies") or {})
        deps.update(pkg.get("devDependencies") or {})
        if "typescript" in deps:
            info["typecheck_cmd"] = "%s tsc --noEmit" % execc
    # database setup
    for one in ("db:reset", "db:setup"):
        if one in scripts:
            info["setup_cmds"] = ["%s %s" % (run, one)]
            break
    else:
        cmds = []
        for group in (("db:migrate", "db:push"), ("db:seed", "seed")):
            for n in group:
                if n in scripts:
                    cmds.append("%s %s" % (run, n))
                    break
        info["setup_cmds"] = cmds
    # browser tests
    if glob.glob(os.path.join(repo, "playwright.config.*")):
        for n in ("test:e2e", "e2e"):
            if n in scripts:
                info["e2e_cmd"] = "%s %s" % (run, n)
                break


# ---------------------------------------------------------------- parsers

def _int(m, i=1):
    try:
        return int(m.group(i))
    except Exception:
        return None


def _parse_pytest(out):
    passed = failed = None
    m = re.search(r"(\d+) passed", out)
    if m:
        passed = int(m.group(1))
    failed = 0
    m = re.search(r"(\d+) failed", out)
    if m:
        failed += int(m.group(1))
    m = re.search(r"(\d+) error", out)
    if m:
        failed += int(m.group(1))
    if passed is None and re.search(r"no tests ran", out):
        passed = 0
    failing = re.findall(r"^(?:FAILED|ERROR)\s+(\S+)", out, re.M)
    return passed, failed, failing


def _parse_unittest(out):
    m = re.search(r"Ran (\d+) tests?", out)
    total = int(m.group(1)) if m else None
    failing = re.findall(r"^(?:FAIL|ERROR): (\S+ \([^)]+\))", out, re.M)
    fails = len(failing)
    m = re.search(r"FAILED \((.*?)\)", out)
    if m:
        fails = sum(int(x) for x in re.findall(r"=(\d+)", m.group(1)))
    passed = (total - fails) if total is not None else None
    return passed, (fails if total is not None else None), failing


def _parse_maven(out):
    runs = re.findall(r"Tests run: (\d+), Failures: (\d+), Errors: (\d+)", out)
    passed = failed = None
    if runs:
        t, f, e = runs[-1]
        failed = int(f) + int(e)
        passed = int(t) - failed
    failing = re.findall(r"^\[ERROR\]\s+([\w$.]+\.[\w$]+:\d+|[\w$.]+\.[\w$]+)\s", out, re.M)
    failing += re.findall(r"^\[ERROR\]\s+([A-Za-z_][\w$]*\.[\w$]+)\b", out, re.M)
    return passed, failed, sorted(set(x.split(":")[0] for x in failing))


def _parse_gradle(out):
    failing = re.findall(r"^(\S+ > \S.* FAILED)$", out, re.M)
    m = re.search(r"(\d+) tests? completed, (\d+) failed", out)
    if m:
        t, f = int(m.group(1)), int(m.group(2))
        return t - f, f, failing
    return None, (len(failing) if failing else None), failing


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _parse_node(out):
    passed = failed = None
    out = _ANSI.sub("", out)  # colour codes break line-start patterns
    # pnpm workspaces prefix lines with "packages/api test:"; drop it so line-start patterns match
    out = re.sub(r"^[^\s:]+(?: [\w:.-]+)?:\s+(?=(?:Tests\b|Test Files|✕|×|✗|FAIL\b))", "", out, flags=re.M)
    jest = re.findall(r"^\s*Tests:\s+([^\n]*)$", out, re.M)  # jest: "Tests: 1 failed, 3 passed, 4 total"
    vit = re.findall(r"^\s*Tests\s+([^\n]*)$", out, re.M)  # vitest: "Tests  1 failed | 4 passed (5)"
    lines = [x for x in (jest + vit) if re.search(r"\d+ (?:passed|failed)", x)]
    if lines:
        passed = failed = 0
        for ln in lines:
            vp = re.search(r"(\d+) passed", ln)
            vf = re.search(r"(\d+) failed", ln)
            passed += int(vp.group(1)) if vp else 0
            failed += int(vf.group(1)) if vf else 0
    else:  # mocha / node:test / anything else
        mp = re.search(r"(\d+) passed", out) or re.search(r"# pass (\d+)", out)
        mf = re.search(r"(\d+) failed", out) or re.search(r"# fail (\d+)", out)
        if mp:
            passed = int(mp.group(1))
        if mf:
            failed = int(mf.group(1))
        if passed is not None and failed is None:
            failed = 0
    failing = re.findall(r"^\s*(?:✕|×|✗|FAIL)\s+(.+?)$", out, re.M)
    # drop timings ("(12 ms)", "9ms") so the same failure has the same name in every run
    names = [re.sub(r"\s+\(?\d+(?:\.\d+)? ?ms\)?$", "", f.strip()) for f in failing]
    return passed, failed, list(dict.fromkeys(n for n in names if n))


def _parse_go(out):
    failing = re.findall(r"^\s*--- FAIL: (\S+)", out, re.M)
    pkgs_fail = re.findall(r"^FAIL\s+(\S+)", out, re.M)
    passed = len(re.findall(r"^\s*--- PASS: ", out, re.M)) or len(re.findall(r"^ok\s+", out, re.M)) or None
    return passed, len(failing) + (0 if failing else len(pkgs_fail)), failing or pkgs_fail


def _parse_cargo(out):
    passed = failed = 0
    seen = False
    for m in re.finditer(r"test result: \w+\. (\d+) passed; (\d+) failed", out):
        seen = True
        passed += int(m.group(1))
        failed += int(m.group(2))
    failing = re.findall(r"^test (\S+) \.\.\. FAILED", out, re.M)
    return (passed if seen else None), (failed if seen else None), failing


def _parse_dotnet(out):
    m = re.search(r"(?:Passed|Failed)!\s+-\s+Failed:\s+(\d+),\s+Passed:\s+(\d+)", out)
    failing = re.findall(r"^\s*Failed (\S+)", out, re.M)
    if m:
        return int(m.group(2)), int(m.group(1)), failing
    return None, None, failing


PARSERS = {
    "pytest": _parse_pytest, "unittest": _parse_unittest, "maven": _parse_maven,
    "gradle": _parse_gradle, "node": _parse_node, "go": _parse_go,
    "cargo": _parse_cargo, "dotnet": _parse_dotnet,
}


def run_tests(repo, info, cfg):
    cmd = info.get("test_cmd")
    if not cmd:
        return {"exit": 0, "timed_out": False, "passed": None, "failed": None, "failing": [],
                "tail": "(no test command)", "ran": False}
    code, out, timed = run_shell(cmd, repo, timeout=cfg["limits"]["test_timeout_s"])
    parser = PARSERS.get(info.get("stack"))
    passed = failed = None
    failing = []
    if parser:
        try:
            passed, failed, failing = parser(out)
        except Exception:
            pass
    return {"exit": code, "timed_out": timed, "passed": passed, "failed": failed,
            "failing": sorted(set(failing)), "tail": tail(out, 8000), "ran": True}


def run_build(repo, info, cfg):
    """Run the type check, then the build; stop at the first failure. Returns (code, output)."""
    steps = [("typecheck", info.get("typecheck_cmd")), ("build", info.get("build_cmd"))]
    steps = [(n, c) for n, c in steps if c]
    if not steps:
        return 0, ""
    parts = []
    for name, cmd in steps:
        code, out, _ = run_shell(cmd, repo, timeout=cfg["limits"]["test_timeout_s"])
        parts.append("[%s] %s\n%s" % (name, cmd, tail(out, 6000)))
        if code != 0:
            return code, tail("\n".join(parts), 6000)
    return 0, tail("\n".join(parts), 6000)


def run_setup(repo, info, cfg):
    """Start services, then run setup commands. Never raises. Returns [{"cmd","exit","tail"}]."""
    results = []
    try:
        timeout = cfg["limits"].get("install_timeout_s", 900)
        services = info.get("services_cmd") or ""
        if services:
            code, out, _ = run_shell(services, repo, timeout=timeout)
            results.append({"cmd": services, "exit": code, "tail": tail(out, 2000)})
            if code != 0:
                return results
        for cmd in info.get("setup_cmds") or []:
            code, out, _ = run_shell(cmd, repo, timeout=timeout)
            results.append({"cmd": cmd, "exit": code, "tail": tail(out, 2000)})
        if not results:
            results.append({"cmd": "", "exit": 0, "tail": "(nothing to set up)"})
    except Exception as e:
        results.append({"cmd": "setup", "exit": 1, "tail": "setup error: %s" % e})
    return results


def run_e2e(repo, info, cfg):
    """Run the browser tests, if any. Never raises."""
    cmd = info.get("e2e_cmd") or ""
    if not cmd:
        return {"ran": False, "exit": 0, "passed": None, "failed": None, "tail": "(no e2e command)"}
    try:
        code, out, _ = run_shell(cmd, repo, timeout=cfg["limits"]["test_timeout_s"])
        clean = _ANSI.sub("", out)
        passed = failed = None
        mp = re.search(r"^\s*(\d+) passed", clean, re.M)
        mf = re.search(r"^\s*(\d+) failed", clean, re.M)
        if mp:
            passed = int(mp.group(1))
        if mf:
            failed = int(mf.group(1))
        if (mp or mf) and failed is None:
            failed = 0
        return {"ran": True, "exit": code, "passed": passed, "failed": failed, "tail": tail(clean, 4000)}
    except Exception as e:
        return {"ran": True, "exit": 1, "passed": None, "failed": None, "tail": "e2e error: %s" % e}


def regressed(base, cur):
    """Compare a test run with the baseline. Returns (bool, reason)."""
    if not cur.get("ran", True):
        return False, ""
    if cur.get("timed_out"):
        return True, "the test command timed out"
    new = sorted(set(cur["failing"]) - set(base["failing"]))
    if new:
        return True, "new failing tests: " + ", ".join(new[:15])
    if cur["failed"] is not None and base["failed"] is not None and cur["failed"] > base["failed"]:
        return True, "more tests fail than before (%d vs %d)" % (cur["failed"], base["failed"])
    if cur["passed"] is not None and base["passed"] is not None and cur["passed"] < base["passed"]:
        return True, "fewer tests pass than before (%d vs %d)" % (cur["passed"], base["passed"])
    if base["exit"] == 0 and cur["exit"] != 0:
        return True, "the test command now fails (exit code %d)" % cur["exit"]
    if base["exit"] != 0 and cur["exit"] != 0 and cur["passed"] is None and base["passed"] is None:
        # nothing parseable and it was already red: cannot tell, do not block
        return False, ""
    return False, ""


def summary_line(run):
    if not run.get("ran", True):
        return "no tests"
    return "passed=%s failed=%s exit=%s" % (run["passed"], run["failed"], run["exit"])
