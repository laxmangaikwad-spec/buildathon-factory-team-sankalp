"""Fixture-based checks for factory_core.stack (no pnpm, docker or network needed)."""
import json
import os
import shutil
import sys
import tempfile

from . import stack

ESC = "\x1b"

VITEST_PNPM = (
    "packages/shared test: " + ESC + "[1m" + ESC + "[46m RUN " + ESC + "[49m" + ESC + "[22m v4.0.1 /work/packages/shared\n"
    "packages/shared test:  " + ESC + "[32m✓" + ESC + "[39m src/a.test.ts (3 tests) 4ms\n"
    "packages/shared test:  " + ESC + "[2m Test Files " + ESC + "[22m " + ESC + "[1m" + ESC + "[32m1 passed" + ESC + "[39m" + ESC + "[22m" + ESC + "[90m (1)" + ESC + "[39m\n"
    "packages/shared test:       " + ESC + "[2m Tests " + ESC + "[22m " + ESC + "[1m" + ESC + "[32m3 passed" + ESC + "[39m" + ESC + "[22m" + ESC + "[90m (3)" + ESC + "[39m\n"
    "packages/api test:  " + ESC + "[31m×" + ESC + "[39m orders > rejects empty cart 12ms\n"
    "packages/api test:  " + ESC + "[31m×" + ESC + "[39m orders > totals 3ms\n"
    "packages/api test:       " + ESC + "[2m Tests " + ESC + "[22m " + ESC + "[1m" + ESC + "[31m2 failed" + ESC + "[39m" + ESC + "[22m | " + ESC + "[1m" + ESC + "[32m5 passed" + ESC + "[39m" + ESC + "[22m" + ESC + "[90m (7)" + ESC + "[39m\n"
    "packages/web test: Test Files  2 passed (2)\n"
    "packages/web test:       Tests  4 passed (4)\n"
)

VITEST_PLAIN_SINGLE = " Test Files  1 passed (1)\n      Tests  1 failed | 4 passed (5)\n"

JEST_MULTI = (
    "PASS src/a.test.js\n"
    "Tests:       3 passed, 3 total\n"
    "Test Suites: 1 passed, 1 total\n"
    "FAIL src/b.test.js\n"
    "  ✕ adds numbers (5 ms)\n"
    "Tests:       1 failed, 2 skipped, 3 passed, 6 total\n"
)

PW_OUT = "Running 8 tests using 2 workers\n  1 failed\n    [chromium] checkout.spec.ts\n  7 passed (12.0s)\n"


class _T:
    def __init__(self):
        self.ok = True

    def check(self, name, cond, detail=""):
        print("  %s %s%s" % ("PASS" if cond else "FAIL", name, ("  -> " + str(detail)) if (detail and not cond) else ""))
        if not cond:
            self.ok = False


def _write(root, rel, text=""):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text)


def _mk(files):
    root = tempfile.mkdtemp(prefix="stackfx_")
    for rel, text in files.items():
        _write(root, rel, json.dumps(text) if isinstance(text, (dict, list)) else text)
    return root


def _cfg(**kw):
    c = {"limits": {"test_timeout_s": 60, "install_timeout_s": 60}}
    c.update(kw)
    return c


def _which(found):
    return lambda name, *a, **k: ("/usr/bin/" + name) if name in found else None


def run_checks():
    t = _T()
    made = []
    real_which = shutil.which

    def mk(files):
        r = _mk(files)
        made.append(r)
        return r

    try:
        # ---- pnpm workspace
        ws_pkg = {
            "packageManager": "pnpm@10.0.0",
            "scripts": {"test": "pnpm -r run test", "build": "pnpm -r run build", "typecheck": "tsc -b",
                        "db:migrate": "drizzle-kit migrate", "db:seed": "tsx seed.ts",
                        "test:e2e": "playwright test"},
        }
        files = {
            "package.json": ws_pkg,
            "pnpm-workspace.yaml": "packages:\n  - 'packages/*'\n",
            "pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
            "playwright.config.ts": "export default {}\n",
            "docker-compose.yml": "services: {}\n",
            "packages/api/package.json": {"name": "api", "scripts": {"test": "vitest"}},
        }
        r = mk(files)
        stack.shutil.which = _which({"docker"})
        info = stack.detect(r, _cfg())
        t.check("pnpm detected", info["package_manager"] == "pnpm" and info["stack"] == "node", info)
        t.check("pnpm frozen install", info["install_cmd"] == "pnpm install --frozen-lockfile", info["install_cmd"])
        t.check("pnpm test cmd", info["test_cmd"] == "pnpm run test", info["test_cmd"])
        t.check("pnpm build cmd", info["build_cmd"] == "pnpm run build", info["build_cmd"])
        t.check("typecheck root script", info["typecheck_cmd"] == "pnpm run typecheck", info["typecheck_cmd"])
        t.check("services with docker", info["services_cmd"] == "docker compose up -d --wait", info["services_cmd"])
        t.check("setup cmds migrate then seed", info["setup_cmds"] == ["pnpm run db:migrate", "pnpm run db:seed"], info["setup_cmds"])
        t.check("e2e cmd", info["e2e_cmd"] == "pnpm run test:e2e", info["e2e_cmd"])

        # docker missing
        stack.shutil.which = _which(set())
        info = stack.detect(r, _cfg())
        t.check("no docker -> no services", info["services_cmd"] == "", info["services_cmd"])
        t.check("no docker -> note", any("docker" in n for n in info["notes"]), info["notes"])
        stack.shutil.which = real_which

        # no lockfile, no root test script, workspace fallback, package-level typecheck
        r = mk({"package.json": {"name": "root"}, "pnpm-workspace.yaml": "packages:\n  - packages/*\n",
                "packages/a/package.json": {"scripts": {"test": "vitest", "typecheck": "tsc --noEmit", "build": "vite build"}}})
        info = stack.detect(r, _cfg())
        t.check("pnpm without lockfile", info["install_cmd"] == "pnpm install", info["install_cmd"])
        t.check("workspace test fallback", info["test_cmd"] == "pnpm -r --if-present run test", info["test_cmd"])
        t.check("workspace typecheck fallback", info["typecheck_cmd"] == "pnpm -r --if-present run typecheck", info["typecheck_cmd"])
        t.check("workspace build fallback", info["build_cmd"] == "pnpm -r --if-present run build", info["build_cmd"])
        t.check("no e2e without playwright", info["e2e_cmd"] == "" and info["setup_cmds"] == [], info)

        # db:reset wins over migrate/seed; tsc fallback; e2e needs both config and script
        r = mk({"package.json": {"packageManager": "pnpm@10.1.0", "scripts": {"test": "vitest run", "db:reset": "x", "db:migrate": "y", "db:seed": "z", "e2e": "playwright test"},
                                 "devDependencies": {"typescript": "^5"}},
                "tsconfig.json": "{}"})
        info = stack.detect(r, _cfg())
        t.check("packageManager field -> pnpm", info["package_manager"] == "pnpm", info["package_manager"])
        t.check("db:reset only", info["setup_cmds"] == ["pnpm run db:reset"], info["setup_cmds"])
        t.check("tsc exec fallback", info["typecheck_cmd"] == "pnpm exec tsc --noEmit", info["typecheck_cmd"])
        t.check("e2e script without playwright config ignored", info["e2e_cmd"] == "", info["e2e_cmd"])

        # config overrides win
        stack.shutil.which = _which({"docker"})
        info = stack.detect(r, _cfg(install_cmd="I", build_cmd="B", test_cmd="T", typecheck_cmd="TC", services_cmd="S",
                                    e2e_cmd="E", setup_cmds=["a", "b"]))
        t.check("config overrides", (info["install_cmd"], info["build_cmd"], info["test_cmd"], info["typecheck_cmd"],
                                     info["services_cmd"], info["e2e_cmd"], info["setup_cmds"]) == ("I", "B", "T", "TC", "S", "E", ["a", "b"]), info)
        stack.shutil.which = real_which

        # ---- previous behaviours
        r = mk({"package.json": {"scripts": {"test": "vitest", "build": "tsc"}}, "package-lock.json": "{}"})
        info = stack.detect(r, _cfg())
        t.check("npm project unchanged", (info["package_manager"], info["install_cmd"], info["test_cmd"], info["build_cmd"]) ==
                ("npm", "npm ci", "npm test --silent -- --run", "npm run build --silent"), info)
        r = mk({"package.json": {"scripts": {"test": "jest"}}})
        info = stack.detect(r, _cfg())
        t.check("npm install and plain test", info["install_cmd"] == "npm install" and info["test_cmd"] == "npm test --silent", info)
        r = mk({"package.json": {"scripts": {}}})
        info = stack.detect(r, _cfg())
        t.check("no test script note", info["test_cmd"] == "" and info["notes"], info)
        r = mk({"pom.xml": "<project/>"})
        info = stack.detect(r, _cfg())
        t.check("maven marker", info["stack"] == "maven" and info["test_cmd"].endswith("-B -q test") and info["package_manager"] == "", info)
        r = mk({"calc.py": "x = 1\n", "test_calc.py": "def test_x():\n    assert True\n", "requirements.txt": "pytest\n"})
        info = stack.detect(r, _cfg())
        t.check("python project", info["stack"] in ("pytest", "unittest") and "pytest" in info["test_cmd"] or info["stack"] == "unittest", info)
        t.check("python has new keys", info["typecheck_cmd"] == "" and info["setup_cmds"] == [] and info["e2e_cmd"] == "", info)

        # ---- parsers
        p, f, failing = stack._parse_node(VITEST_PNPM)
        t.check("sum vitest multi-package", (p, f) == (12, 2), (p, f))
        t.check("failing names normalised", failing == ["orders > rejects empty cart", "orders > totals"], failing)
        p, f, _ = stack._parse_node(VITEST_PLAIN_SINGLE)
        t.check("single vitest summary", (p, f) == (4, 1), (p, f))
        p, f, failing = stack._parse_node(JEST_MULTI)
        t.check("sum jest summaries", (p, f) == (6, 1), (p, f))
        t.check("jest failing name", "adds numbers" in failing, failing)
        p, f, _ = stack._parse_node("# pass 5\n# fail 0\n")
        t.check("node:test fallback", (p, f) == (5, 0), (p, f))

        # ---- run_build ordering and early stop (python -c as commands, Windows safe)
        py = '"%s"' % sys.executable
        log = os.path.join(tempfile.gettempdir(), "stackfx_order_%d.txt" % os.getpid())
        if os.path.exists(log):
            os.remove(log)

        def step(name, code):
            return '%s -c "open(%r,\'a\').write(\'%s\\n\'); print(\'%s out\'); raise SystemExit(%d)"' % (
                py, log.replace("\\", "/"), name, name, code)

        repo = mk({"x.txt": "x"})
        cfg = _cfg()
        code, out = stack.run_build(repo, {"typecheck_cmd": step("tc", 0), "build_cmd": step("bd", 0)}, cfg)
        order = open(log, encoding="utf-8").read().split()
        t.check("typecheck runs before build", code == 0 and order == ["tc", "bd"], (code, order))
        t.check("output prefixed", "[typecheck]" in out and "[build]" in out and out.index("[typecheck]") < out.index("[build]"), out)
        os.remove(log)
        code, out = stack.run_build(repo, {"typecheck_cmd": step("tc", 3), "build_cmd": step("bd", 0)}, cfg)
        order = open(log, encoding="utf-8").read().split()
        t.check("stops at first failure", code == 3 and order == ["tc"] and "[build]" not in out, (code, order, out))
        t.check("neither set", stack.run_build(repo, {}, cfg) == (0, ""))
        os.remove(log)
        code, out = stack.run_build(repo, {"build_cmd": step("bd", 0)}, cfg)
        t.check("build only", code == 0 and out.startswith("[build]"), out)

        # ---- run_setup
        res = stack.run_setup(repo, {"services_cmd": step("svc", 1), "setup_cmds": [step("s1", 0)]}, cfg)
        t.check("setup stops after failing services", len(res) == 1 and res[0]["exit"] == 1, res)
        res = stack.run_setup(repo, {"services_cmd": "", "setup_cmds": [step("s1", 0), step("s2", 2)]}, cfg)
        t.check("setup runs all cmds", [x["exit"] for x in res] == [0, 2] and all(set(x) == {"cmd", "exit", "tail"} for x in res), res)
        res = stack.run_setup(repo, {}, cfg)
        t.check("setup empty is skipped with note", len(res) == 1 and res[0]["exit"] == 0 and "nothing" in res[0]["tail"], res)
        res = stack.run_setup(repo, {"setup_cmds": [step("s1", 0)]}, {})  # bad cfg must not raise
        t.check("setup never raises", isinstance(res, list) and res, res)

        # ---- run_e2e
        e = stack.run_e2e(repo, {}, cfg)
        t.check("e2e not configured", e["ran"] is False and e["exit"] == 0, e)
        e = stack.run_e2e(repo, {"e2e_cmd": '%s -c "print(%r); raise SystemExit(1)"' % (py, PW_OUT.replace("\n", " | "))}, cfg)
        t.check("e2e runs and fails cleanly", e["ran"] and e["exit"] == 1 and set(e) >= {"ran", "exit", "passed", "failed", "tail"}, e)
        e = stack.run_e2e(repo, {"e2e_cmd": "x"}, {})  # bad cfg must not raise
        t.check("e2e never raises", isinstance(e, dict) and e["ran"], e)

        # ---- regression helpers still behave
        base = {"exit": 0, "failing": [], "passed": 5, "failed": 0, "timed_out": False}
        cur = {"exit": 1, "failing": ["a"], "passed": 4, "failed": 1, "timed_out": False, "ran": True}
        t.check("regressed unchanged", stack.regressed(base, cur)[0] is True)
    except Exception as e:  # a crash is a failure, not a traceback
        import traceback
        traceback.print_exc()
        t.check("no unexpected exception", False, e)
    finally:
        stack.shutil.which = real_which
        for d in made:
            shutil.rmtree(d, ignore_errors=True)
    print("stack checks: %s" % ("PASSED" if t.ok else "FAILED"))
    return t.ok


if __name__ == "__main__":
    sys.exit(0 if run_checks() else 1)
