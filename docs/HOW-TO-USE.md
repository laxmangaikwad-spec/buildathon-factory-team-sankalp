# How to use the factory (reference)

The short, step-by-step version is [INSTRUCTION.md](../INSTRUCTION.md). This page is the reference.

## 1. What it does (in one minute)

You give it a **repository** and a **feature request**. It runs these stages with no human help:

| # | Stage | Done by | What happens | If it fails |
|---|---|---|---|---|
| 0 | Baseline | script | Makes a branch `factory/<run>`, detects the stack, installs, runs the existing tests and records what passes today. | Falls back to asking the model "how do I run the tests?" and verifies. |
| 1 | Understand | agent (read-only) | Maps the layout, conventions and similar features. Invented file paths are removed. | Uses a minimal map and carries on. |
| 2 | Plan | agent (read-only) | Splits the request into 1-8 small tasks with acceptance criteria. | Treats the whole request as one task. |
| 3 | Implement | agent (can edit + run) | One task at a time. After each attempt the factory runs the tests. Green and no regression vs baseline: commit. Red: feed the failure back, up to 4 attempts, then revert and skip the task. | Task skipped, run continues. |
| 4 | Tests | separate agent (test files only) | Writes tests for the acceptance criteria. If they fail, the implementer gets 2 attempts to fix the code. Still failing: bad test files are dropped. | Tests dropped, code kept. |
| 5 | Review | agent (read-only) | Scores the diff against the checklist (generic + team). Blocking findings go back to the implementer once, and are reverted if the fix breaks tests. | Notes only. |
| 6 | Final gate | script | Full test run, compare with baseline, revert to the last green commit if anything regressed, write `final.json`, `summary.md`, `changes.patch`, then fast-forward your original branch. | Verdict `revert` (nothing shipped, repo untouched). |

Guarantees built into the code, not left to the model:

- Existing tests **cannot be edited or deleted** by agents (the tools refuse, and anything that slips through is restored from git).
- Agents cannot touch `.git`, leave the repo folder or run git commit/push/reset.
- Every commit on the branch is green. The final result is never worse than the baseline.
- Time budget: the whole run stops cleanly at `limits.run_minutes` (default 150). Below `reserve_minutes` (8) the optional stages are skipped so the final gate always runs.
- Bad JSON from the model is retried with the exact validation error pasted in.
- Only the factory commits, under its own git identity (`git_name` / `git_email`). Pushes never force.

### Session behaviour (with `--repo-url`)

1. Clone the repo (token from the environment, never stored in git config) and run the pipeline on the problem statement.
2. Every green commit is pushed to `origin/<main>` as it happens. A failed push is logged as one line; the run continues.
3. After each story the factory writes `FACTORY.md`, a README block and `factory-logs/` into the target repo, commits and pushes.
4. It then polls GitHub issues; each new issue becomes the next story. After `issue_wait_minutes` with nothing new (or at the time budget / `freeze_at`) it publishes once more and reports `done`.
5. If the planner finds a genuinely ambiguous point it asks (`python factory.py answer ...`), waits `ask_wait_minutes`, then decides and records the decision.


## 2. The commands

```powershell
python factory.py doctor                      # is everything ready? (model, tools, git)
python factory.py selftest                    # offline end-to-end proof, no model needed
python factory.py run --repo C:\path\to\repo --request "Add ..."      # local repository
python factory.py run --repo C:\path\to\repo --request-file request.txt
python factory.py run --repo-url https://github.com/you/repo.git --request-file request.txt   # clone, push, issues
python factory.py answer <run-id> "your answer"      # answer a question the factory asked
python factory.py bench                       # run the practice cases in bench\cases.json
python factory.py serve                       # live dashboards at http://localhost:8765
```

(On Linux/macOS use `python3` and forward slashes.)

Flags for `run`:

- `--repo PATH` or `--repo-url URL` (with optional `--workdir DIR` for the clone). `--repo` keeps the simple behaviour: merge at the end, no push, issues off. `--repo-url` implies `--push` and `--issues github`; override with `--no-push` / `--issues off`.
- `--request TEXT` or `--request-file FILE`: the problem statement.
- `--push` / `--no-push`; `--issues github|off|file:PATH`; `--include-existing-issues`; `--issue-wait MIN`; `--keep-open`.
- `--ask-wait MIN`: how long to wait for a human answer (default 3), then decide alone.
- `--freeze-at HH:MM`: local time of the freeze. The factory listens for new issues until then (unless `--issue-wait` is given) and is finished, docs pushed, one minute before. It replaces the `--minutes` budget.
- `--minutes N` (time budget); `--finish stay` (leave the work on the `factory/...` branch instead of fast-forwarding your branch); `--model NAME`; `--tool-mode text`; `--config FILE`.
- `--run-id NAME` and `--resume` (with the same `--run-id`: reuse `repo_map.json` and `plan.json` and redo only the later stages, handy while tuning prompts).

Environment: `FACTORY_BASE_URL`, `FACTORY_API_KEY`, `FACTORY_MODEL`, `FACTORY_TOOL_MODE` (model); `FACTORY_FLOOR_URL`, `FACTORY_FLOOR_TOKEN` (live screen); `GITHUB_TOKEN` / `GH_TOKEN` / `FACTORY_GIT_TOKEN` (private clone, push, issues).

**With `--repo`, point it at a clone or copy of the repository**, not your only copy. It creates a branch, commits and (by default) fast-forwards your original branch to the result. If the folder is not a git repo, the factory initialises one.

## 3. What you get after a run (the run recorder)

Everything is in `runs/<run-id>/`:

| File | What it is |
|---|---|
| `dashboard.html` | Live status page (open it in a browser, it refreshes every 5 s). Stages, tasks, tests, tokens, cost, last error, event log. |
| `status.json`, `heartbeat.jsonl` | Machine-readable status; one snapshot per heartbeat (default every 60 s). Set `report_url` in config to POST each snapshot to a URL. |
| `summary.md` | One-page human summary: verdict, tasks, tests before/after, files changed, notes. |
| `final.json` | The same, machine-readable, plus the usage totals per agent. |
| `changes.patch` | The full diff of what the factory changed. |
| `baseline.json`, `repo_map.json`, `plan.json`, `task_N.json`, `tests.json`, `review.json` | One file per stage. |
| `questions.json`, `answers.json` | Questions the factory asked and the answers it received. |
| `transcripts/*.jsonl` | Every model message and tool call, per agent run. This is how you see why something failed. |

Verdicts: **ship** (all tasks done, no regression), **partial** (some tasks skipped, the rest shipped), **revert** (nothing safe to ship; repo left as it was).

## 3b. Reporting to the organisers' live screen (Factory Floor)

The factory can send the live-screen messages from the organisers' reporting guide: your stage list at the start, a heartbeat every 60 s (stage, what it is doing now, tasks done/total, tests passed/failed, model calls and tokens), and a final `done` (compulsory: no `done` means not finished).

Two different tokens exist: the **model token** (starts `llm_`, goes in `FACTORY_API_KEY` or `config.json`) and the **Factory Floor token** (goes in `FACTORY_FLOOR_TOKEN`). Never swap them; the reporter refuses an `llm_` token.

Switch it on with the Floor server address and token:

```powershell
$env:FACTORY_FLOOR_TOKEN = "<Factory Floor token>"                 # NOT the model token (llm_...). Environment only.
$env:FACTORY_FLOOR_URL = "http://SERVER:8787/v1/events"           # or "floor_url" in config.json
python factory.py run --repo <clone> --request-file request.txt --finish stay
```

- Off by default; with no token or no URL nothing is sent and nothing is printed.
- Reporting can never crash or slow a run: short timeout, background thread, errors swallowed. A wrong URL or token prints one `[floor] ...` line (for example `HTTP 401`), and the run carries on.
- At the end you should see `[floor] 'done' accepted by the server (202)`. If you do not, the screen does not know you finished: check the URL and token.
- Optional in `config.json`: `"floor_links": {"repo": "https://github.com/..."}` (a `deploy` link gives the tile a LIVE badge) and `"human_interventions"` (raise it honestly whenever a person types, approves or fixes something; the organisers check).
- Tokens and cost come from the factory's own usage counter. Set `price_per_1k_in` / `price_per_1k_out` if you want `cost_usd` sent; otherwise the server prices it from the model.
- `FLOOR_TRACE=1` prints a timestamped log of every message sent, for debugging.

## 4. Before the first real job (do these once)

1. `python factory.py selftest` must say ALL PASSED.
2. Connect a model (SETUP.md step 3) and run `python factory.py doctor`.
3. Try the factory on 2-3 small repos in **different stacks** (for example Node, Java/Maven, Python), each with a small feature request. List them in `bench/cases.json` and run `python factory.py bench`. Read the transcripts of anything that failed; this is where you learn how your model misbehaves and what to adjust in `prompts/`.
4. Include a repo whose tests **already have a failing test**, to check the baseline logic.
5. Put your team's rules in `checklists/team.md` (SETUP.md step 4).

## 5. A typical working session

1. Write the problem statement into `request.txt` (plain English).
2. Start the run: `python factory.py run --repo <clone> --request-file request.txt --finish stay` (local), or `--repo-url <url>` (clone, push, watch issues). See INSTRUCTION.md sections 3-8.
3. Watch `runs/<id>/dashboard.html`. When it finishes, read `summary.md`, then the transcript of anything that went wrong. Fix the cause in `prompts/*.md` or `config.json` rather than in the code, if you can.
4. Re-run after each change. Use `--resume --run-id <same id>` when you only changed later stages.
5. Typical fixes, in order of how often they help:
   - Model ignores the JSON format: shorten the prompt, set `"tool_mode": "text"`, lower `temperature` to 0.
   - Model wastes steps wandering: lower `limits.steps.understand`, make the task list smaller (`limits.max_tasks`).
   - Wrong test command: set `test_cmd` (and `install_cmd`) in `config.json`.
   - One agent is too weak: give it a bigger model with `"role_models": {"implementer": "bigger-model"}`.
6. Check by hand that the failure paths behave: a task the model cannot do (it should skip and carry on), a change that breaks an existing test (it should revert), a run stopped by the time budget (use `--minutes 12`).
7. Read a `review.json` against your team rules. If the reviewer misses obvious violations, quote the rule text more exactly in `checklists/team.md`.
8. Run `python factory.py selftest` again after any change to the code.

## 6. Running unattended

- It never prompts. With `--request-file` and settings from environment variables (no `config.json`), it runs from any current directory.
- `run` exits 0 whenever it finishes; the verdict is in `final.json` (and printed). Change `cmd_run` at the bottom of `factory.py` if your harness needs a non-zero exit for `revert`.
- Make sure `config.json` with your API key is **not** committed (it is in `.gitignore`).

## 7. Settings you may want to change (`config.json`)

| Setting | Default | When to change |
|---|---|---|
| `limits.run_minutes` | 150 | The time budget for one run. |
| `limits.implement_attempts` | 4 | More attempts help weak models but cost time. |
| `limits.fix_attempts` | 2 | Attempts to fix code after the new tests fail. |
| `limits.review_rounds` | 2 | Set to 1 to review without a fix pass. |
| `limits.max_tasks` | 8 | Lower = simpler plans. |
| `limits.steps.<agent>` | see `config.py` | Maximum tool calls per agent run. |
| `limits.test_timeout_s` | 900 | Slow test suites. |
| `tool_mode` | native | Set `text` for models without tool calling. |
| `role_models` | {} | A different model for a particular agent. |
| `allow_edit_existing_tests` | false | Only if the feature genuinely changes old behaviour (rare). |
| `finish_mode` | merge | `stay` keeps the work on the factory branch. |
| `git_name`, `git_email` | `buildathon-factory`, `factory@local` | Identity of every factory commit. |
| `push` | false | Push every green commit to `origin/<main>` (on by default with `--repo-url`). |
| `issues_source` | off | `github`, `file:<path.json>` or `off`. |
| `issues_poll_seconds`, `issue_wait_minutes`, `keep_open` | 30, 15, false | How the factory waits for new issues. |
| `ask_wait_minutes` | 3 | How long to wait for a human answer before deciding alone. |
| `freeze_at` | "" | `HH:MM` local time: stop new work and publish docs by then. |
| `logs_dir_name` | factory-logs | Folder for the logs written into the target repo. |
| `services_cmd`, `setup_cmds`, `typecheck_cmd`, `e2e_cmd` | auto-detected | Override what the stack detector picks (compose services, DB migrate/seed, typecheck, end-to-end tests). |
| `ui_rules_globs` | one UI-library rules path | Files (relative to the repo) with UI rules that are given to every agent. |
| `install_cmd`, `build_cmd`, `test_cmd` | auto-detected | Override detection. |

## 8. Honest limits (read this before relying on it)

- The pipeline, git safety, parsers, tool sandbox, retry and revert logic are covered by `selftest`, which uses a **fake model**. How well the prompts work depends on the real model you connect, so expect to tune them (section 5).
- Test-output parsers cover pytest, unittest, Maven, Gradle, Jest/Vitest/Node, Go, Cargo and .NET. Several were verified on sample text only, not on real projects. If a parser misses, the factory falls back to exit codes.
- Whole-suite test runs after each attempt are slow on big projects. If the target suite takes minutes, lower `implement_attempts` or raise `test_timeout_s`.
- End-to-end tests are recorded but never block a result. Services (docker compose) and database setup are started only when detected or configured.
- The only tests of the factory itself are `selftest` and the checks it runs. If you extend the code, run `selftest` after each change.
