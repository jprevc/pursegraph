## Agent skills

### Issue tracker

Issues and PRs live in the private Forgejo project, used through `fj` from the checkout. Read an issue with `fj issue view <n>` and `fj issue view <n> comments`. Everything else: `docs/agents/issue-tracker.md`.

### Triage labels

Five triage labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`); only `ready-for-agent` starts a run. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one root `CONTEXT.md`, plus `docs/adr/` once the first ADR is written. See `docs/agents/domain.md`.

### Prototypes

Serving, handoff and screenshots for `/prototype` tickets. See `docs/agents/prototypes.md`.

### Design docs

Before reading `DESIGN.md`, `docs/design/`, `static/pursegraph.css` or a prototype, read `docs/agents/design-docs.md`.

### Test seams

When the tdd skill calls for agreed seams, choose them yourself: the public interfaces you would recommend. Name them in the PR body, so the user agrees to them there.

### Checks

`scripts/check` runs every check (ruff, format, mypy, one-line template comments, imports without dev dependencies, pytest); `--fast` skips pytest. CI runs it; the pre-commit hook (`.pre-commit-config.yaml`) first fixes with ruff, then runs `--fast`.

### Branches

A worktree's local `main` lags behind; branch from, diff against and review against `origin/main` (`git fetch` first).

### Screenshots and the demo app

Running the app on demo data, checking a change in a browser, and before/after screenshots for a PR. See `docs/agents/screenshots.md`.
