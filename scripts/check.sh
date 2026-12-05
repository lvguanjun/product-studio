#!/usr/bin/env bash
set -euo pipefail

uv run ruff check .
uv run ruff format --check .
uv run pyright
if [[ "${CI:-}" == "true" ]]; then
  uv run pytest
else
  uv run pytest -m "not browser"
fi
