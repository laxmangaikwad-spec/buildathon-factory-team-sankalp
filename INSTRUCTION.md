# INSTRUCTION: run the factory, start a job, follow it

This is the one page a stranger needs. Every command is given for PowerShell (Windows) and bash (Linux/macOS).
More detail: [docs/SETUP.md](docs/SETUP.md) (installation) and [docs/HOW-TO-USE.md](docs/HOW-TO-USE.md) (reference).

## 0. What the factory is

A pipeline of AI agents. You give it **a repository** and **a written problem statement**; it builds the feature with no human help:

```
baseline -> understand -> plan -> implement -> tests -> review -> final gate
```

It commits only under its own git identity (`buildathon-factory <factory@local>`), can push every green commit to `main`, picks up new GitHub issues as extra stories, asks a question when the spec is unclear (waits a few minutes, then decides and writes the decision down), keeps logs in `factory-logs/` and a `FACTORY.md` in the target repo, and can report its status to a live screen.

## 1. Requirements

| Need | Check | Notes |
|---|---|---|
| Python 3.9+ | `python --version` | Standard library only. There is nothing to `pip install`. |
| git | `git --version` | No git identity setup needed; the factory sets its own. |
| An OpenAI-compatible model URL and key | `python factory.py doctor` | Any server that speaks `/v1/chat/completions`: a hosted API, Ollama, vLLM, LM Studio, OpenRouter... |
| Node, pnpm, Docker | only if the **target repo** needs them | The factory runs the target's own install/test/build commands, so its toolchain must be installed. Docker is used only when the target has a compose file. |
| A GitHub token | only to clone a private repo, push, or read issues | Environment variable `GITHUB_TOKEN` (or `GH_TOKEN`, `FACTORY_GIT_TOKEN`). If the `gh` CLI is logged in, it is used as a fallback. |

## 2. Quick start (5 minutes)

**1. Offline self-test.** It runs the whole pipeline on a bundled repo with a fake model. No network, no key.

```powershell
python factory.py selftest
```
```bash
python3 factory.py selftest
```

It must end with `SELFTEST: ALL PASSED` (about 20-60 seconds). If not, stop and fix that first.

**2. Point it at a model.** Either environment variables or a config file (environment wins):

```powershell
$env:FACTORY_BASE_URL = "https://your-model-host/v1"
$env:FACTORY_API_KEY  = "your-key"
$env:FACTORY_MODEL    = "your-model-name"
```
```bash
export FACTORY_BASE_URL="https://your-model-host/v1"
export FACTORY_API_KEY="your-key"
export FACTORY_MODEL="your-model-name"
```

Or: copy `config.example.json` to `config.json` and edit `base_url`, `api_key`, `model`. `config.json` is git-ignored, so the key is never committed.

**3. Doctor.** Checks Python, git, that the model answers, and whether native tool calling works:

```powershell
python factory.py doctor
```
```bash
python3 factory.py doctor
```

You want `RESULT: ready`. If it says tool calling "did NOT work", set `FACTORY_TOOL_MODE=text` (or `"tool_mode": "text"` in `config.json`). See section 10 for any other failure.

## 3. Start a job

A job = a repository + a problem statement (plain English; a short paragraph or a full spec). Put the statement in a file, for example `request.txt`, or pass it inline with `--request "..."`.

### 3a. A local repository (default: no push, no issues)

The factory creates a branch `factory/<run-id>`, commits on it, and at the end fast-forwards your branch to the result. **Use a clone or a copy**, not your only copy.

```powershell
python factory.py run --repo C:\work\my-app --request-file request.txt
```
```bash
python3 factory.py run --repo ~/work/my-app --request-file request.txt
```

To leave the work on the `factory/...` branch instead of merging it: add `--finish stay`.

### 3b. A repository URL (clone, push every green commit, watch GitHub issues)

The factory clones the repo, works on it, **pushes every green commit to the main branch as it happens**, and treats **new GitHub issues** as extra stories. It needs a token with write access (for a public repo you do not own, fork it first).

```powershell
$env:GITHUB_TOKEN = "your-github-token"
python factory.py run --repo-url https://github.com/you/your-repo.git --request-file request.txt
```
```bash
export GITHUB_TOKEN="your-github-token"
python3 factory.py run --repo-url https://github.com/you/your-repo.git --request-file request.txt
```

`--repo-url` switches on `--push` and `--issues github` by default. Override with `--no-push` or `--issues off`. The clone goes to `runs/work/<repo-name>` unless you pass `--workdir DIR`. The token is passed to git through an environment variable for each network call; it is never written into the repo's git config or any log.

#### Working on a fork

When the project lives in someone else's repo and you work on your own fork, the factory pushes to the **fork** but new stories are still filed as issues on the **original** repo. Point the issue watcher there with `--issues-repo owner/name`:

```powershell
$env:GITHUB_TOKEN = "your-github-token"   # must push to the fork AND read issues of the original repo
python factory.py run --repo-url https://github.com/you/the-app.git --issues-repo original-owner/the-app --request-file request.txt --freeze-at 17:00
```
```bash
export GITHUB_TOKEN="your-github-token"
python3 factory.py run --repo-url https://github.com/you/the-app.git --issues-repo original-owner/the-app --request-file request.txt --freeze-at 17:00
```

Before starting: make the fork, and keep its main branch as the default. A fork of a private repo stays private, and the token's account needs read access to the original repo's issues.

### 3c. Useful flags

| Flag | Meaning |
|---|---|
| `--request TEXT` / `--request-file FILE` | The problem statement. One of the two is required. |
| `--minutes N` | Total time budget (default 150). The run stops cleanly and ships what is green. |
| `--freeze-at HH:MM` | Local clock time of the freeze. The factory keeps listening for new issues until then (unless `--issue-wait` is given), is finished one minute before it, and this time replaces the `--minutes` budget. A time already past today means tomorrow. |
| `--push` / `--no-push` | Push each green commit to `origin/<main>` (or not). |
| `--issues github\|off\|file:PATH` | Where new stories come from. `file:` reads a JSON list (for testing). |
| `--issues-repo owner/name` | Watch this repo's issues for new stories instead of the cloned one (use it when working on a fork). |
| `--include-existing-issues` | Also treat issues that are already open at the start as stories. By default only issues opened after the start count. |
| `--issue-wait MIN` | After the last story, wait this long for another issue before finishing (default 15). |
| `--keep-open` | Keep waiting for issues until the time budget ends, instead of `--issue-wait`. |
| `--ask-wait MIN` | How long to wait for a human answer to a question (default 3). `0` = never wait, decide at once. |
| `--finish merge\|stay` | Local repos: fast-forward your branch at the end (default) or stay on `factory/<id>`. |
| `--model M`, `--tool-mode native\|text` | Override the model name / tool-calling mode for this run. |
| `--run-id ID`, `--resume` | Name a run; resume it later (section 7). |
| `--config FILE` | Use another config file. |

## 4. Follow the job

Three places show progress. Use whichever you like.

- **Console.** The run prints its run id and the dashboard path on the first line, then stage changes, tasks, test results and (if reporting is on) `[floor]` notices. When it ends you see `=== SHIP ===`, `PARTIAL` or `REVERT` and a one-line summary.
- **Dashboard.** Open `runs/<run-id>/dashboard.html` in a browser. It refreshes every 5 seconds: stages, tasks, tests, tokens, cost, last error, event log. To browse all runs: `python factory.py serve` then open http://localhost:8765/.
- **Files** in `runs/<run-id>/`: `status.json`, `heartbeat.jsonl`, one JSON per stage, `transcripts/*.jsonl` (every model message and tool call), and at the end `summary.md`, `final.json`, `changes.patch`.

### Stage by stage

| # | Stage | What it does | What you see | What a failure looks like |
|---|---|---|---|---|
| 0 | **Baseline** | Makes branch `factory/<run-id>`, detects the stack, installs dependencies, starts services and runs setup commands if configured, runs the existing tests and a build/typecheck once, and records what passes today. | Console and dashboard stage "baseline". `baseline.json`: install/test commands, `passed`/`failed` counts. | Install or tests fail before any change: shown in `baseline.json`. Tests that already fail are remembered and are not blamed on the factory. If the test command cannot be detected the factory asks the model, then verifies it. |
| 1 | **Understand** | A read-only agent maps layout, conventions and similar features. Invented paths are removed. | `repo_map.json`. | Weak map: the run carries on with a minimal one (see the event log). |
| 2 | **Plan** | A read-only agent splits the problem into 1-8 small tasks with acceptance criteria. It may ask questions and list assumptions. | `plan.json`; `questions.json` if it asked (section 6). | Unusable plan: the whole request becomes one task. |
| 3 | **Implement** | One task at a time. After every attempt the factory runs the tests. Green and no regression: **commit** (and push, if enabled). Red: the failure goes back to the agent, up to 4 attempts, then the task is reverted and skipped. | `task_N.json`, one commit per finished task. | Task `skipped (failed)`; the run continues. |
| 4 | **Tests** | A separate agent writes tests (test files only) for the acceptance criteria. If they fail, the implementer gets 2 attempts to fix the code; tests that still fail are dropped. | `tests.json`, a commit with the new test files. | Bad tests dropped, code kept. |
| 5 | **Review** | A second agent scores the diff against `checklists/generic.md` plus the team rules in `checklists/team.md` (lines marked `TEAM:`). Blocking findings go back to the implementer once; the fix is reverted if it breaks tests. | `review.json`. | Findings listed as notes; a bad fix is reverted. |
| 6 | **Final gate** | Full test run (plus build/typecheck, and end-to-end tests if configured), compare with baseline, revert to the last green commit if anything regressed, write the reports. | `final.json`, `summary.md`, `changes.patch`. Verdict below. | Verdict `revert`: nothing unsafe is kept. |

Verdicts: **ship** (all tasks done, no regression), **partial** (some tasks skipped, the rest shipped), **revert** (no safe result; repo left as it was).

With `--repo-url`, after each story the factory also writes `FACTORY.md`, a short README block and `factory-logs/` into the target repo, commits them under its identity and pushes. Then it waits for more issues (section 8), and finally publishes once more and reports `done`.

## 5. The safety rules (enforced in code, not by prompting)

- One git branch per run, one commit per green step, an automatic revert on any regression against the baseline.
- Existing tests cannot be edited or deleted by agents (tools refuse; anything that slips through is restored from git).
- Agents cannot touch `.git`, leave the repo folder, or run git commit/push/reset. Only the factory commits, under `buildathon-factory <factory@local>` (change with `git_name`/`git_email` in config).
- The result is never worse than the baseline.
- Time budget with a reserve: optional stages are skipped when time is short so the final gate always runs.

## 6. Answer its questions

When the planner finds the problem statement genuinely ambiguous in a way that changes behaviour, it asks (at most 3 questions). The run prints a banner like:

```
*** WAITING FOR A HUMAN: <question> ***
Answer with:  python factory.py answer <run-id> "your answer"
```

Answer from a second terminal:

```powershell
python factory.py answer <run-id> "Use the existing users table; no new table."
```
```bash
python3 factory.py answer <run-id> "Use the existing users table; no new table."
```

Give one answer per question, in order: `python factory.py answer <run-id> "answer 1" "answer 2"`. The factory polls for the answer for `ask_wait_minutes` (default 3). If you answer, it re-plans with your answer. If not, it **decides by itself** using its stated assumption and records it as a decision. Either way the decision, the reason and whether a human or the factory made it appear in `summary.md` and `FACTORY.md`. The dashboard and live screen show "waiting for a human" while it waits.

Questions are saved in `runs/<run-id>/questions.json`; your answers in `runs/<run-id>/answers.json`.

## 7. Stop, restart, resume

- **Stop:** press Ctrl+C in the console. Work already committed stays on the branch (and on `main` if it was pushed). Nothing half-done is merged.
- **Time limit:** `--minutes N` or `--freeze-at HH:MM` end the run cleanly on their own.
- **Resume:** give a run an id the first time, then reuse it:

```powershell
python factory.py run --repo C:\work\my-app --request-file request.txt --run-id demo1
# ... later, after changing a prompt or the config:
python factory.py run --repo C:\work\my-app --request-file request.txt --run-id demo1 --resume
```
```bash
python3 factory.py run --repo ~/work/my-app --request-file request.txt --run-id demo1
python3 factory.py run --repo ~/work/my-app --request-file request.txt --run-id demo1 --resume
```

`--resume` reuses `repo_map.json` and `plan.json` and redoes only the later stages. Use the same `--run-id` and the same request.

## 8. New issues (extra stories)

With `--repo-url` (or `--issues github`), the factory polls the repository's GitHub issues every `issues_poll_seconds` (30). Each **new** issue (pull requests are ignored) becomes the next story and runs through the same pipeline; its commits are pushed as they go green. Issues that were already open when the job started are ignored unless you pass `--include-existing-issues`.

To test it: start a job, open an issue in the repo, and watch a new story begin in the console. After the last story the factory waits `--issue-wait` minutes (default 15; `--keep-open` waits until the time budget ends), then publishes and finishes. For offline tests use `--issues file:issues.json` with a JSON list of `{"number", "title", "body", "labels", "url", "created_at"}`.

## 9. Where the proof lives

| Where | What it proves |
|---|---|
| `FACTORY.md` in the target repo | How the factory works, how each story was tested (baseline vs final tests, new test files, review, build/typecheck/e2e), the decisions it made and why, where it got stuck, every human intervention, cost and usage. |
| `factory-logs/` in the target repo | Per run: transcripts, plan, repo map, baseline, review, tests, per-task files, summary, patch; the prompts and checklists used; `session.json`. Secrets are redacted. |
| `git log` of the target repo | Every commit is by `buildathon-factory <factory@local>`; one per green step. `git log --format="%h %an %s"` |
| `runs/<run-id>/` in the factory folder | The full local recorder (section 4). |

## 10. Switching models

The factory works with any OpenAI-compatible URL and key. Change only these three values (environment or `config.json`):

| Setting | Environment | `config.json` |
|---|---|---|
| URL (ends in `/v1`) | `FACTORY_BASE_URL` | `base_url` |
| Key | `FACTORY_API_KEY` | `api_key` |
| Model name | `FACTORY_MODEL` | `model` |

Then run `python factory.py doctor`. For a model without tool calling, set `tool_mode` to `text`. To give one agent a stronger model: `"role_models": {"implementer": "bigger-model", "planner": "bigger-model"}`. Local example with Ollama: `base_url` `http://localhost:11434/v1`, model `qwen2.5-coder:14b`. Set `price_per_1k_in` / `price_per_1k_out` if you want cost figures.

## 11. Live screen reporting (optional)

The factory can report its stages, a heartbeat every 60 s and a final `done` to a live status server. It is off unless both are set:

```powershell
$env:FACTORY_FLOOR_URL   = "http://SERVER:8787/v1/events"
$env:FACTORY_FLOOR_TOKEN = "your-status-token"      # not the model key
```
```bash
export FACTORY_FLOOR_URL="http://SERVER:8787/v1/events"
export FACTORY_FLOOR_TOKEN="your-status-token"
```

Reporting never crashes or slows a run (background thread, short timeout, errors swallowed). A bad URL or token prints one `[floor] ...` line. At the end you should see `[floor] 'done' accepted by the server`. The reporter refuses a token that looks like a model key. Details: HOW-TO-USE.md section 3b.

## 12. Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `401` / `403` from the model | Wrong or missing `FACTORY_API_KEY`, or the key is not valid for that model. Re-check it; run `doctor`. |
| `404` from the model | `base_url` is wrong (it must end in `/v1`, not `/v1/chat/completions`) or the model name does not exist on that server. |
| `502` / `503` / `429` | The model server is overloaded or restarting. The factory retries (`llm_retries`, default 3). If it persists, wait, or lower the load, or switch model. |
| Timeouts, very slow model | Raise `request_timeout_s` (default 300) and `limits.test_timeout_s` (900); lower `max_tokens`; give the planner/implementer a bigger model via `role_models`; use `--minutes` generously. |
| `doctor`: tool calling did NOT work | `FACTORY_TOOL_MODE=text`. |
| Baseline install fails | Run the install command shown in `runs/<id>/baseline.json` by hand. The target may need a specific Node/JDK version or network access. Override with `install_cmd` / `test_cmd` / `build_cmd` in `config.json`. |
| `pnpm` / `node` not found | Install them (the target repo needs them). Or set `install_cmd` / `test_cmd` for the tool you do have. |
| `docker` not found | Only needed if the target has a compose file. Install Docker, or start the services yourself and set `"services_cmd": "echo skip"`. The run continues with a note either way. |
| Every task ends `skipped (failed)` | Read `runs/<id>/transcripts/` for that task. Usually the test command is wrong (see `baseline.json`) or the model is too weak for the task. |
| Push rejected | The token lacks write access, `main` is protected, or someone else pushed first (the factory never force-pushes). Use a token with `contents: write`, work on a fork, or push to an unprotected branch. A rejected push is logged as one line and the run carries on locally; your commits are safe on the branch. |
| Clone fails | Private repo without a token, or a typo in the URL. Set `GITHUB_TOKEN` and retry. |
| Issues not picked up | Only issues opened **after** the start count (add `--include-existing-issues` otherwise); check `GITHUB_TOKEN` for private repos; the GitHub API rate-limits unauthenticated calls. |
| Windows "file in use" | Close editors or terminals sitting inside the target repo. |
