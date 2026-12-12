# Setup: get the factory running on a new machine

Time needed: about 15 minutes, plus the time to get a model. The factory uses only the Python standard library, so there is nothing to `pip install`. The short version is in [INSTRUCTION.md](../INSTRUCTION.md).

## 1. What the machine needs

| Need | Check with | Notes |
|---|---|---|
| Python 3.9 or newer | `python --version` | Developed on Windows 11; the code is plain stdlib Python and uses no OS-specific features, but Linux/macOS are less tested. |
| git | `git --version` | The factory makes its own branch and commits under its own identity, so no git identity setup is needed. |
| A model server | see step 3 | Any OpenAI-compatible endpoint (URL + key). |
| Tools for the target codebase | depends | Java/Maven, Node, etc. The factory runs the repo's own tests, so the repo's toolchain must be installed. Docker is used only if the target has a compose file. |
| A GitHub token | `echo $GITHUB_TOKEN` | Only for private repos, pushing, or reading issues (`GITHUB_TOKEN`, `GH_TOKEN` or `FACTORY_GIT_TOKEN`; the `gh` CLI login is a fallback). |

## 2. Get the code

```bash
git clone <this repository's URL> buildathon-factory
cd buildathon-factory
```

Or download and unzip it. `config.json`, `runs/`, `factory-logs/` and `work/` are in `.gitignore`, so no secrets or run output are ever committed.

Check it works with the offline self-test (no model needed):

```powershell
python factory.py selftest
```

You should end with `SELFTEST: ALL PASSED`. It runs the whole pipeline on a small bundled repo with a **fake** model: normal, text-mode tool calling, a "tests fail then the code is fixed" loop, a "breaks an existing test so everything is reverted" case, and the multi-story session flow (push, issues, questions). It takes under a minute. If this fails, fix it before anything else.

## 3. Connect a model

The factory talks to any server that speaks the OpenAI chat API (`/v1/chat/completions`). Three ways:

### A. A hosted OpenAI-compatible endpoint

Set three environment variables (PowerShell, current window only; in bash use `export NAME="value"`):

```powershell
$env:FACTORY_BASE_URL = "https://<your-endpoint>/v1"
$env:FACTORY_API_KEY  = "<your key>"
$env:FACTORY_MODEL    = "<model name>"
```

Or copy `config.example.json` to `config.json` and edit `base_url`, `api_key`, `model`. Environment variables win over `config.json`.

### B. A model on your own machine with Ollama

```powershell
winget install Ollama.Ollama
ollama pull qwen2.5-coder:14b      # or a smaller one if the laptop is weak, e.g. qwen2.5-coder:7b
```
Ollama serves `http://localhost:11434/v1` by default, which is already the factory's default `base_url`. Set `FACTORY_MODEL` to the model name you pulled. Other servers work the same way (LM Studio, vLLM, llama.cpp server, OpenRouter): just change `base_url`.

### C. An external agent CLI (only if there is no API)

Set `"provider": "cli"` and `"cli_command"` to a command containing `{prompt_file}`. The factory writes each agent prompt to that file, runs the command inside the repo and reads the final JSON from its output. This is a fallback: the built-in agent loop (A and B) is more controllable.

### Check it

```powershell
python factory.py doctor
```

It prints whether Python, git and the model server are fine, and **tests whether native tool calling works**. If it says it did not work, set `"tool_mode": "text"` in `config.json` (or `FACTORY_TOOL_MODE=text`). The factory also switches to text mode by itself if the server rejects tool calls, but setting it up front saves a failed call per agent.

## 4. Put in your team's standards (optional)

1. Open `checklists/team.md` and paste your team's rules, one per line, each starting with `TEAM:`. A failed TEAM rule counts as blocking in the review, and beats a generic rule.
2. For long documents, list the files in `config.json`:
   ```json
   "standards_files": ["C:/path/to/standards.md"],
   "extra_context_files": ["C:/path/to/project-notes.md"]
   ```
   `standards_files` go to the reviewer in full (12,000 characters each) and a short digest goes to the implementer. `extra_context_files` go to every agent (6,000 characters each).

## 5. Folder map

```
buildathon-factory/
  INSTRUCTION.md        how to run it, start a job and follow it (read this first)
  LICENSE               MIT
  factory.py            the command line (doctor, selftest, run, answer, bench, serve)
  config.example.json   copy to config.json and edit
  prompts/              one prompt per agent (edit these to tune behaviour)
  checklists/           generic.md (works anywhere) + team.md (you fill in)
  factory_core/         the code
    pipeline.py         the stages and their rules (start here to read the logic)
    agent.py            the model <-> tools loop, JSON validation and repair
    tools.py            the sandboxed tools agents can use
    stack.py            stack detection, test commands, test-output parsers
    gitguard.py         branch per run, commit per green step, revert on red, authenticated push
    remote.py           GitHub slug/token helpers, issue watcher, secret redaction
    session.py          clone, story loop (problem statement, then new issues), push, publish
    publish.py          writes FACTORY.md, README block and factory-logs/ into the target repo
    status.py           status.json, dashboard.html, heartbeat
    llm.py              the model client
    mock_llm.py         the fake model for selftest only
  bench/                sample repo + cases.json for practice runs
  runs/                 created automatically: one folder per run (the run recorder); clones go to runs/work/
```

## 6. Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| `python` not found | Install Python and tick "Add to PATH", or use `py` instead of `python`. |
| `model: NOT reachable` | Wrong `base_url` (it must end in `/v1`), wrong key, VPN or firewall, or the server is not running. Test the URL in a browser. |
| Doctor says tool calling did not work | Set `"tool_mode": "text"`. |
| Every task ends `skipped (failed)` | Read `runs/<id>/transcripts/` for that task. Common causes: the test command is wrong (check `baseline.json`), or the model is too weak for the prompt (shorten the task in the prompt or try a bigger model for `implementer` via `role_models`). |
| Baseline shows `passed=None` | The test output format was not recognised, so only the exit code is used. It still works, but regressions are caught less precisely. Set `test_cmd` in `config.json` if detection chose the wrong command. |
| Install step fails | Run the install command from `baseline.json` by hand once. Some repos need a specific JDK, Node version or network access. |
| Tests time out | Raise `limits.test_timeout_s` (default 900 s). |
| Windows: file in use errors | Close editors or terminals sitting inside the target repo while it runs. |
| 401 / 403 from the model | Wrong key. Re-set `FACTORY_API_KEY`. |
| 404 from the model | `base_url` must end in `/v1`; check the model name. |
| 502 / 503 | Model server busy; the factory retries. Wait or switch model. |
| Slow model, timeouts | Raise `request_timeout_s` and `limits.test_timeout_s`. |
| Push rejected | Token lacks write access or `main` is protected. The factory never force-pushes; work on a fork or use another token. |
| `docker` / `pnpm` not found | Only needed when the target repo uses them. Install them or override `services_cmd` / `install_cmd` / `test_cmd`. |

More in [INSTRUCTION.md](../INSTRUCTION.md) section 12.
