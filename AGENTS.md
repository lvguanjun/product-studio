## Agent skills

### Issue tracker

Issues and specs are tracked as local markdown files under `.scratch/<feature>/`. See `docs/agents/issue-tracker.md`.

### Triage labels

Uses the default five canonical triage labels (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` and `docs/adr/` at the repo root). See `docs/agents/domain.md`.

### Verification

Before committing or finishing a task, run `./scripts/check.sh` (mirrors CI: Ruff lint/format, Pyright, and Pytest including Node and Chrome layout smoke tests).

### Coding standards & UI tests

Read `CODING_STANDARDS.md` during code review or when editing `src/product_studio/static/` (headless Batch logic lives in `batch_controller.js`, overlay management lives in `overlay_stack.js`, and `studio.js` is the thin DOM adapter; tests live in `tests/test_batch_controller.py`, `tests/test_overlay_stack.py`, `tests/test_ui.py`, and `tests/test_ui_browser.py`).
