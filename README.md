<div align="center">

# CREW

**A team of AI agents that works inside your Git repository and leaves you the decisions.**

[![CI](https://github.com/nm1996/crew-agentic/actions/workflows/ci.yml/badge.svg)](https://github.com/nm1996/crew-agentic/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/crew-agentic)](https://pypi.org/project/crew-agentic/)
[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13-blue)](pyproject.toml)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-lightgrey)](docs/INSTALLATION.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[Quick start](#quick-start) · [How it works](#how-it-works) · [Cost](#what-a-run-costs) ·
[Docs](#documentation) · [Changelog](CHANGELOG.md)

</div>

CREW is a local-first command-line tool. You describe a change; a Director agent plans it,
Implementers build it in isolated Git worktrees, a Reviewer looks for defects, and an
independent Evaluator checks the result against what you originally asked for. You approve
the plan before any code is written and accept the result before anything is done. Your
branch and working tree are never touched.

```text
crew run "Add health checks to the API"
   │
   ├─ Director plans ─────────────► you approve the plan        (crew approve-plan)
   ├─ ≤2 Implementers in isolated Git worktrees, dependency-aware
   ├─ CREW integrates task branches + runs your test commands
   ├─ Reviewer finds defects ─────► bounded correction cycles
   ├─ External Evaluator checks the result against your original request
   └─ you accept or reject ───────► you merge; CREW pushes only on `crew publish`
```

## Why CREW

- **You stay in control.** Nothing is implemented before you approve the plan, and nothing
  is final before you accept the result. These gates cannot be turned off in config.
- **Safe by construction.** Agents run only in CREW-owned worktrees. Your working tree and
  branch are never modified, stashed, reset or cleaned, and CREW never merges or deploys.
  Permissions are enforced by CLI flags, not by prompts. Test commands can run in a
  bubblewrap or Docker sandbox.
- **Evidence, not claims.** CREW runs your tests itself and records the results. The
  Reviewer and Evaluator see that evidence, and Implementer reports are labelled as claims.
- **Observable and recoverable.** Every transition, agent execution and command is stored
  in SQLite, with a Markdown report per run. Kill the process at any point: `crew resume`
  continues and `crew retry` restarts a failed run where it stopped.
- **Cost under control.** Cost profiles, per-role models, a per-run budget and a shared
  prompt cache. `crew init` starts new projects with the cheaper settings.

## Quick start

You need Python ≥ 3.12, Git ≥ 2.25, [uv](https://docs.astral.sh/uv/) and the
[Claude Code CLI](https://docs.claude.com/claude-code), installed and logged in. The
offline demo does not need Claude.

```bash
# Install the CLI from PyPI (or `uv tool install .` from a clone)
uv tool install crew-agentic

# In the repository you want to work on
cd ~/code/my-project
crew init                  # creates .crew/, detects your build and test commands
crew doctor                # checks Git, Claude CLI, config, database

crew run "Add a /health endpoint with a test"
crew plan <run-id>         # read the Director's plan
crew approve-plan <run-id> # implementation → integration → review → evaluation
crew report <run-id>       # read the evidence
crew accept <run-id>       # or: crew reject <run-id>

git merge --no-ff crew/<run-id>/integration   # you merge, when you choose to
```

`crew init` recognises uv/pytest, npm/pnpm/yarn, Maven, Gradle, Go and Cargo projects. It
sets the test command CREW runs and lets agents run your build and tests. Nothing else is
allowed. See [what it sets](docs/CONFIGURATION.md#what-crew-init-sets).

Prefer one command? `crew run -i "…"` shows the plan and the report in the terminal and
asks for each approval there.

To try it without Claude, use the deterministic fake provider:
`crew init --provider fake`.

## How it works

| Role | Does | Can |
|---|---|---|
| **Director** | Reads the repository, writes the plan and splits it into tasks with acceptance criteria | read only |
| **Implementer** | Completes one task in its own worktree (at most two run at once) | edit files and run your build/test commands |
| **Reviewer** | Finds concrete defects in the integrated change; blocking findings start a correction cycle | read and run tests |
| **External Evaluator** | Checks the result requirement by requirement against your original request | read only |

CREW itself, not an agent, owns the workflow. It creates worktrees, merges task branches
into an integration branch, resolves conflicts through an agent if needed, runs the
verification commands, and enforces the approval gates. Details:
[WORKFLOW.md](docs/WORKFLOW.md) · [AGENT_ROLES.md](docs/AGENT_ROLES.md) ·
[SECURITY.md](docs/SECURITY.md).

## Try it in one minute

```bash
crew demo
```

This creates a throwaway project and opens the dashboard. Simulated Claude, Codex and Gemini
agents then plan, implement, catch a bug in review, fix it and pass the tests. No network or
API keys are needed. Git, worktrees, tests and the approval gates are real, and you answer
those gates.

## Watch it work

```bash
crew dashboard        # live view of every run on http://127.0.0.1:8765/
```

Stages, the task graph, what each agent is doing, cost per role and test results, updated
as the run works. Read-only: approvals stay in the terminal.

## Mix agents

Claude Code is the default. Codex and Gemini CLI can take any role, and Aider can
implement. For example, Claude plans and reviews while Codex implements:

```yaml
provider:
  default: claude_code
  roles: { implementer: codex }
```

Each provider is confined differently. See [CONFIGURATION.md](docs/CONFIGURATION.md#mixing-providers).

## Integrations

Start a run from an issue and publish the result as a pull request:

```bash
crew run --issue PROJ-123
crew publish <run-id> --pr
```

Jira, GitHub, GitLab, Confluence and plain Markdown folders are supported, see
[INTEGRATIONS.md](docs/INTEGRATIONS.md). `crew publish` is the only time CREW pushes, and
it pushes only the run's integration branch.

## What a run costs

Measured on a real run: a new Spring Boot service with four CRUD resources and integration
tests ([full write-up](docs/examples/spring-boot-crud.md)).

| Profile | Models | Cost | Integration tests | API checks passed |
|---|---|---|---|---|
| `default` | Opus everywhere | $3.34 | 69 | 25/25 |
| `balanced` | Opus Implementers, Sonnet review | $2.87 | 59 | 25/25 |
| `economy` | Sonnet / Haiku | **$1.28** | 36 | 25/25 |

Figures are API-list equivalents reported by Claude Code. On a Claude subscription a run
uses plan limits instead. Spending can be capped per run with
`execution.max_run_budget_usd`.

## Documentation

| Document | Contents |
|---|---|
| [Installation](docs/INSTALLATION.md) | Prerequisites, platform notes, troubleshooting |
| [Usage](docs/USAGE.md) | Walkthrough, every command, exit codes, recovery |
| [Configuration](docs/CONFIGURATION.md) | `.crew/config.yaml` reference, cost settings, hard limits |
| [Integrations](docs/INTEGRATIONS.md) | Jira, GitHub, GitLab, Confluence |
| [Examples](docs/examples/README.md) | Measured real runs with cost per role |
| [Specifications](docs/README.md) | Product, architecture, workflow, roles, security, decisions, roadmap |

## Development

```bash
uv sync --dev
uv run pytest              # offline: no Claude credentials or network needed
uv run ruff check . && uv run ruff format --check .
uv run --with mypy --with types-PyYAML --with types-psutil mypy
```

Pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). Agents working on this
repository follow [CLAUDE.md](CLAUDE.md).

## Status

The latest release is `0.9.0`, tested on Linux, macOS and Windows; see the
[changelog](CHANGELOG.md). Claude Code CLI is the only real provider so far. See the [roadmap](docs/ROADMAP.md) and the
[known limitations](docs/DECISIONS.md#known-limitations).

## License

[MIT](LICENSE)
