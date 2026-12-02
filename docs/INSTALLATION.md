# Installation

## Prerequisites

| Requirement | Version | Check | Notes |
|---|---|---|---|
| OS | Linux, macOS, Windows 10/11 | – | All three are tested in CI. See the platform notes below. |
| Python | ≥ 3.12 | `python3 --version` | `uv` can install it: `uv python install 3.12`. |
| uv | recent | `uv --version` | <https://docs.astral.sh/uv/getting-started/installation/> |
| Git | ≥ 2.25 | `git --version` | Needed for `git worktree`. |
| bubblewrap or Docker | optional | `bwrap --version` / `docker info` | Only for `execution.sandbox` (recommended when you configure verification commands). |
| Claude Code CLI | 2.1.x tested | `claude --version` | Only for the real provider. Install per <https://docs.claude.com/claude-code>, then run `claude` once to log in (or export `ANTHROPIC_API_KEY`). |

CREW verifies all of this for you: `crew doctor`.

## Install the `crew` command

From PyPI:

```bash
uv tool install crew-agentic     # or: pipx install crew-agentic
crew --version
```

Upgrade: `uv tool upgrade crew-agentic`.

From a clone of this repository:

```bash
git clone <this-repo-url> crew && cd crew
uv tool install .            # installs `crew` into ~/.local/bin (isolated venv)
crew --version
```

Upgrade after pulling changes: `uv tool install --reinstall .`
Uninstall: `uv tool uninstall crew-agentic` (releases up to 0.8.0 were named `crew-cli`).

Alternatives:

```bash
pipx install .               # if you prefer pipx
uv run crew --help           # run from the clone without installing (development)
```

## Set up a project

CREW works on an existing Git repository with at least one commit.

```bash
cd ~/code/my-project
crew init                    # or: crew init --provider fake   (offline demo)
crew doctor
```

`crew init` creates, and never overwrites:

```text
.crew/
  config.yaml        validated project configuration
  context/project.md notes for the Director (conventions, architecture, off-limits areas)
  crew.db            SQLite state (migrated automatically)
  runs/              per-run Markdown artifacts
  logs/crew.log      debug log (secrets redacted)
```

For a new `config.yaml` it detects the build system (uv/pytest, npm/pnpm/yarn, Maven,
Gradle, Go, Cargo) and sets the verification command and the agents' shell rules, plus
cheaper review settings; it prints what it found. See
[CONFIGURATION.md](CONFIGURATION.md#what-crew-init-sets).

It also adds `.crew/` to `.git/info/exclude` (a local, untracked file) so CREW state never
shows up in `git status` and your `.gitignore` is not touched.

If nothing was detected, or you want more checks, configure them yourself, for example
for a Python project:

```bash
crew configure 'execution.verification_commands=["uv run pytest -q"]' \
               'provider.claude_code.implementer_bash_rules=["Bash(uv run pytest:*)"]'
```

See [CONFIGURATION.md](CONFIGURATION.md).

## Platform notes

### Linux and macOS

Agent process trees run in their own session and are stopped as a group. For the
verification sandbox on Linux install bubblewrap (`sudo apt install bubblewrap`, `sudo dnf
install bubblewrap`); on macOS use `sandbox: docker`.

### Windows

- Install **Git for Windows** and enable long paths, because CREW worktrees are nested
  inside your repository:

  ```powershell
  git config --global core.longpaths true
  # and once, as administrator, if your Windows version needs it:
  New-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" `
    -Name "LongPathsEnabled" -Value 1 -PropertyType DWORD -Force
  ```

- Agent process trees are placed in Windows Job Objects, so they are always stopped
  together, also if CREW itself is killed.
- Prefer the **native Claude Code build** (`claude.exe`). With an npm install
  (`claude.cmd`), CREW runs `node …\@anthropic-ai\claude-code\cli.js` directly, because
  cmd.exe would mangle the arguments; `node` must be on `PATH`.
- Write verification commands as argument lists, e.g. `["npm", "test"]`; see
  [CONFIGURATION.md](CONFIGURATION.md#verification-commands).
- Keep projects on a local disk, not in OneDrive or on a network share (`crew doctor`
  warns): SQLite and Git worktrees are unreliable there.
- Under WSL, keep the repository inside the Linux filesystem (`~/…`), not under `/mnt/c`.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `doctor`: *Claude Code CLI not found* | Install Claude Code, make sure `claude` is on `PATH`, or set `provider.claude_code.executable` to its absolute path. |
| `doctor`: *Claude CLI flags missing* | Update Claude Code (`claude update`). CREW refuses to run agents without `--restricted` and `--strict-mcp-config`. |
| `doctor`: *… is a script shim that cannot be invoked safely* (Windows) | Install the native `claude.exe`, or put `node` on `PATH`. |
| `doctor`: *could not detect a login* | Run `claude` once interactively and log in, or export `ANTHROPIC_API_KEY`. Detection is best-effort; this is a warning only. |
| `approve-plan`: *working tree has uncommitted changes* | Commit your work. CREW never stashes or resets it for you. |
| `error: Another CREW process is currently driving this run` | Another terminal is running that run. Wait, or `crew stop <run-id>`. |
| A run was interrupted (Ctrl-C, crash, reboot) | `crew resume <run-id>`. See [USAGE.md](USAGE.md#interruption-and-recovery). |
