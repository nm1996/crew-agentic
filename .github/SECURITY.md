# Security policy

CREW runs AI agents and test commands on your machine, so security reports are taken
seriously.

## Reporting a vulnerability

Please report it privately through
[GitHub security advisories](https://github.com/nm1996/crew-agentic/security/advisories/new),
not as a public issue. Include the CREW and Claude Code versions, your OS, and the steps
or configuration that reproduce it. If that form is not available, open an issue asking
for a private contact, without any details of the vulnerability.

Reports are especially welcome for ways an agent could:

- write outside its CREW-owned worktree or change your branch;
- run a command its permission rules do not allow;
- read files excluded as secrets, or leak secrets into logs, the database or reports;
- get around an approval gate.

## Supported versions

Only the latest release gets security fixes.

The threat model and safety requirements are in [docs/SECURITY.md](../docs/SECURITY.md).
