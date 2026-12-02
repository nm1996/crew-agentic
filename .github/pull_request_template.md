## What and why

<!-- One or two sentences. Link the issue if there is one. -->

## How it was verified

- [ ] `uv run pytest`
- [ ] `uv run ruff check . && uv run ruff format --check .`
- [ ] Real Claude CLI (`CREW_CLAUDE_SMOKE=1 uv run pytest -m claude -s`), if the adapter changed

## Checklist

- [ ] PR title follows Conventional Commits (`feat:`, `fix:`, `docs:` …); it becomes the squash commit
- [ ] Docs and `CHANGELOG.md` updated where behaviour changed
- [ ] New non-obvious decisions recorded in `docs/DECISIONS.md`
