# Buildathon software factory

A pipeline of AI agents. Give it a repository and a written problem statement; it plans the feature, codes it, tests it and reviews it against engineering checklists with no human help. It commits only under its own git identity, pushes every green commit, picks up new GitHub issues as extra stories, asks questions when the spec is unclear, and leaves its proof (`FACTORY.md`, `factory-logs/`) in the target repo.

Licence: MIT (see [LICENSE](LICENSE)). Python standard library only; nothing to install.

- **How to run it, start a job and follow it: [INSTRUCTION.md](INSTRUCTION.md)**
- Installation details: [docs/SETUP.md](docs/SETUP.md)
- Reference, stage table, reporting, settings: [docs/HOW-TO-USE.md](docs/HOW-TO-USE.md)

Quick start:

```powershell
python factory.py selftest        # offline proof that the whole pipeline works
python factory.py doctor          # check the model connection
python factory.py run --repo C:\path\to\repo --request-file request.txt
python factory.py run --repo-url https://github.com/you/repo.git --request-file request.txt   # clone, push, watch issues
```
```bash
python3 factory.py selftest
python3 factory.py doctor
python3 factory.py run --repo ~/path/to/repo --request-file request.txt
python3 factory.py run --repo-url https://github.com/you/repo.git --request-file request.txt
```

Works with any OpenAI-compatible model URL and key (`FACTORY_BASE_URL`, `FACTORY_API_KEY`, `FACTORY_MODEL`).

Design in one paragraph: a plain-code orchestrator runs the stages (baseline, understand, plan, implement, tests, review, final gate); the agents only do the work inside a stage. Safety lives in code: a git branch per run, a commit per green step, revert on any regression against the baseline, existing tests protected, only the factory commits, strict JSON with validation and repair, time and step budgets, and a dashboard plus run recorder for every run. The team's own rules go in `checklists/team.md` as lines starting with `TEAM:`.

Provenance note: the orchestrator, tools and prompt pack were written before the event; model-specific tuning and the team standards were added during it. Every run's own history is in the git log and `factory-logs/` of the repo it worked on.
