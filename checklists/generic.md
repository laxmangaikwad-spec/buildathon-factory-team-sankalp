## Generic engineering checklist (layer 1: works for any codebase)

### Correctness
1. Every acceptance criterion of the request is implemented, and nothing extra was added.
2. Errors, empty input and edge cases are handled the way the rest of the codebase handles them.
3. No existing behaviour changed outside the request.

### Tests
4. New behaviour has automated tests, in the repository's existing framework, style and location.
5. No existing test was removed, skipped, renamed or weakened.
6. Tests are deterministic and independent of each other (no sleeps, no real network, no date or random dependence).

### Code quality
7. Naming, layering and file placement follow the repository's conventions.
8. Functions are small and single-purpose; no copy-pasted blocks.
9. No dead code, commented-out code, debug output, or leftover TODO.
10. Public interfaces have short comments or docs where the repository does so.

### Security and robustness
11. Inputs are validated at the boundary; database queries are parameterised.
12. No secrets, keys or personal data in code, logs or tests.
13. Authorisation is checked wherever similar endpoints or screens check it.

### Process
14. The change is small and focused; it touches only the files the plan listed (plus small necessary ones).
15. Commit and file naming follow the team format, if one is defined in the team layer.
16. README or docs are updated if behaviour or setup changed.
