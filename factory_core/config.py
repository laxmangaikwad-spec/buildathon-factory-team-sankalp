"""Configuration: defaults < config.json < environment variables."""
import copy
import json
import os

from . import ROOT

DEFAULTS = {
    # --- model access -------------------------------------------------
    # provider: "openai" (any OpenAI-compatible server: Ollama, vLLM, llama.cpp, LM Studio,
    #           OpenRouter, ...), "cli" (drive an external agent CLI), "mock" (offline self-test)
    "provider": "openai",
    "base_url": "http://localhost:11434/v1",
    "api_key": "",
    "model": "qwen2.5-coder:14b",
    "role_models": {},          # e.g. {"planner": "bigger-model", "implementer": "coder-model"}
    "tool_mode": "native",      # "native" = OpenAI tool calling, "text" = JSON-in-text protocol
    "temperature": 0.1,
    "max_tokens": 4096,
    "request_timeout_s": 300,
    "llm_retries": 6,               # busy or shared model servers (429/503) are retried with growing waits
    "llm_retry_max_wait_s": 60,
    "min_call_interval_s": 0,       # e.g. 3 for a free-tier model limited to about 20 calls a minute
    "price_per_1k_in": 0.0,
    "price_per_1k_out": 0.0,
    "cli_command": "",          # provider=cli: command containing {prompt_file}
    # --- limits ---------------------------------------------------------
    "limits": {
        "run_minutes": 150,
        "reserve_minutes": 8,   # below this the optional stages are skipped
        "steps": {"discover": 12, "understand": 25, "planner": 15,
                  "implementer": 40, "tester": 30, "reviewer": 15},
        "implement_attempts": 4,
        "fix_attempts": 2,
        "review_rounds": 2,
        "repair_tries": 2,
        "max_tasks": 8,
        "test_timeout_s": 900,
        "install_timeout_s": 900,
        "command_timeout_s": 180,
        "max_extra_files": 4,
    },
    # --- reporting ------------------------------------------------------
    "heartbeat_seconds": 60,
    "report_url": "",           # optional: POST status JSON here at every heartbeat
    # Factory Floor (organisers' live screen). Needs floor_url AND env FACTORY_TOKEN, else it is off.
    "floor_url": "",            # e.g. http://SERVER:8787/v1/events  (or env FACTORY_FLOOR_URL)
    "floor_links": {},          # e.g. {"repo": "https://github.com/..."}  (max 5; "deploy" gives a LIVE badge)
    "human_interventions": 0,   # raise this honestly if a person types, approves or fixes anything
    # --- session (clone, push, issues, questions) ----------------------------
    "git_name": "buildathon-factory",   # identity of every commit the factory makes
    "git_email": "factory@local",
    "repo_url": "",             # clone this (private) repo; token from GITHUB_TOKEN / GH_TOKEN / FACTORY_GIT_TOKEN
    "workdir": "",              # where to clone (default: <runs_dir>/work/<repo name>)
    "push": False,              # push every green commit to origin/<main branch>
    "issues_source": "off",     # "github" | "file:<path.json>" | "off"
    "issues_repo": "",             # owner/name (or URL) to watch for new issues; default: the cloned repo. Set it when working on a fork
    "issues_poll_seconds": 30,
    "issues_include_existing": False,   # treat issues already open at the start as stories too
    "issue_wait_minutes": 15,   # after the last story, wait this long for new issues before finishing
    "keep_open": False,         # wait for issues until the deadline instead of issue_wait_minutes
    "ask_wait_minutes": 3,      # wait this long for a human answer to a blocking question, then decide
    "freeze_at": "",            # "HH:MM" local time: stop starting new work and publish docs by then
    "logs_dir_name": "factory-logs",
    # --- stack extras (auto-detected when empty) -----------------------------
    "services_cmd": "",         # e.g. "docker compose up -d --wait"
    "setup_cmds": [],           # e.g. ["pnpm db:migrate", "pnpm db:seed"], run once after install
    "typecheck_cmd": "",        # e.g. "pnpm -r typecheck"
    "e2e_cmd": "",              # e.g. "pnpm exec playwright test"; recorded, not blocking
    "ui_rules_globs": ["node_modules/@*/*/agents/llms.txt"],   # UI library agent rules, given to every agent
    # --- behaviour ------------------------------------------------------
    "standards_files": [],      # extra markdown files (team skills pack) given to the reviewer
    "extra_context_files": [],  # markdown files given to every agent
    "allow_edit_existing_tests": False,
    "finish_mode": "merge",     # "merge" = fast-forward the original branch, "stay" = stay on factory branch
    "install_cmd": "",
    "build_cmd": "",
    "test_cmd": "",
    "runs_dir": "",
}

ENV_MAP = {
    "FACTORY_PROVIDER": "provider",
    "FACTORY_BASE_URL": "base_url",
    "FACTORY_API_KEY": "api_key",
    "FACTORY_MODEL": "model",
    "FACTORY_TOOL_MODE": "tool_mode",
    "FACTORY_FLOOR_URL": "floor_url",
    "OPENAI_BASE_URL": "base_url",
    "OPENAI_API_KEY": "api_key",
}


def _merge(base, extra):
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _merge(base[k], v)
        else:
            base[k] = v
    return base


def load(path=None):
    cfg = copy.deepcopy(DEFAULTS)
    candidates = [path] if path else [os.path.join(ROOT, "config.json")]
    for p in candidates:
        if p and os.path.exists(p):
            with open(p, "r", encoding="utf-8-sig") as f:
                _merge(cfg, json.load(f))
    # lower-priority env names first so FACTORY_* wins
    for env in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "FACTORY_PROVIDER", "FACTORY_BASE_URL",
                "FACTORY_API_KEY", "FACTORY_MODEL", "FACTORY_TOOL_MODE", "FACTORY_FLOOR_URL"):
        if os.environ.get(env):
            cfg[ENV_MAP[env]] = os.environ[env]
    if not cfg["runs_dir"]:
        cfg["runs_dir"] = os.path.join(ROOT, "runs")
    return cfg
