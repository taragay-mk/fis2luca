# Agent Guidelines

## Git & PR Workflow

- Never push directly to `main`. Always work on a feature/chore branch.
- Run `uv run ruff check .` and `uv run pytest` locally and ensure both pass before opening a pull request with `gh pr create --fill`.
- Never self-merge pull requests; wait for CI checks and review approval.
