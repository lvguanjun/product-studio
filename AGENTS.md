## Agent skills

### Issue tracker

Issues and specs are tracked as local markdown files under `.scratch/<feature>/`. See `docs/agents/issue-tracker.md`.

### Triage labels

Uses the default five canonical triage labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root). See `docs/agents/domain.md`.

### Verification

Before committing or finishing a task, run `./scripts/check.sh` as-is (Ruff lint/format, Pyright, and Pytest) with `yield_time_ms >= 15000` (or omit it for the default timeout) so checks complete in one turn. Browser tests (`tests/test_ui_browser.py`, `@pytest.mark.browser`) are CI-only: verify frontend changes locally with the Node unit tests (`tests/test_batch_controller.py`, `tests/test_overlay_stack.py`, `tests/test_ui.py`) and leave browser runs to CI (do not search for local Chrome/Playwright binaries or spoof `CI` env vars).

### Commits

Use Conventional Commits (`<type>(<scope>): <subject>`), enforced by `.githooks/commit-msg` (`git config core.hooksPath .githooks`).

### Coding standards & UI tests

Read `CODING_STANDARDS.md` during code review or when editing `src/product_studio/static/`.
