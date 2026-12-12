## Team engineering standards (layer 2: TypeScript full stack)

Written for a pnpm workspace with a Fastify + Drizzle + Zod API and a React + Vite web app, tested with Vitest,
Testing Library and Playwright. The reviewer treats a failed TEAM rule as blocking, and a TEAM rule beats a
generic rule. Where the repository already does something differently, the repository's own convention wins:
these rules say what to do when it is silent.

### Contract and scope
17. TEAM: Match the problem statement exactly: route paths, HTTP methods, status codes, JSON field names, error shapes, page routes and visible labels are spelled as written, because hidden tests check them literally.
18. TEAM: Do not change any existing API response, route, database column or exported name unless the request asks for it; add new fields or endpoints instead of reshaping old ones.
19. TEAM: Put each piece in the workspace package and folder where its neighbours live (API code in the API package, screens in the web package, shared types or schemas in the shared package if one exists); never duplicate a type that a shared package already exports.

### API (Fastify, Zod, Drizzle)
20. TEAM: Every new endpoint validates params, query and body with a Zod schema at the boundary and answers invalid input with the same 400 error shape the existing endpoints use.
21. TEAM: Protected endpoints use the existing JWT auth hook or decorator exactly as similar endpoints do; return 401 when not logged in and 403 when logged in but not allowed, and never trust a user id sent in the body.
22. TEAM: Database access goes through Drizzle with the existing schema and query style; schema changes come with a migration in the existing migrations folder, and any seed or sample data the feature needs is added to the existing seed script.
23. TEAM: Not-found cases return 404 with the existing error shape; unexpected errors are not swallowed, logged with secrets or returned to the client as stack traces.

### Web app (React, TanStack Query, React Router, UI library)
24. TEAM: Build screens from the team UI library's components and follow its agent rules file (llms.txt) when present; do not add another UI or CSS framework or hand-roll a component the library already provides.
25. TEAM: Fetch and change server data with TanStack Query (useQuery / useMutation) through the app's existing API client, invalidate the affected queries after a mutation, and show loading, empty and error states.
26. TEAM: New pages are registered in the existing React Router setup; forms use real labels tied to inputs, buttons have accessible names, so Testing Library and Playwright can find them by role and label.

### Tests and checks
27. TEAM: Every new endpoint gets Vitest tests next to the existing API tests covering the success case, invalid input (400), missing auth (401 or 403) and not found (404) where they apply.
28. TEAM: Every new screen or component gets a Vitest + Testing Library test that queries by role, label or text (not by CSS class or test id unless the codebase already uses test ids).
29. TEAM: TypeScript stays strict: no `any`, no `@ts-ignore` or `@ts-expect-error`, no disabled lint rules; the type check, all tests and the build pass before a change is accepted.
30. TEAM: Use the workspace's own scripts (pnpm run test, typecheck, build, db scripts) and add dependencies with pnpm to the package that needs them, only when nothing already installed does the job; never edit a lockfile by hand.

### Delivery
31. TEAM: Commit messages say what changed for the user in one short line; secrets, tokens and .env files are never committed.
32. TEAM: When the problem statement is unclear, choose the simplest behaviour consistent with the existing app, and record the assumption in the plan so it appears in FACTORY.md.

You can also list whole files in config.json -> "standards_files" (for example extra team guides as markdown files).
Those files are given to the reviewer in full (cut to 12,000 characters each) and to the implementer as a short digest.
