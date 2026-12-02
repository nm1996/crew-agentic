#!/usr/bin/env bash
# Re-run the measured reference example (docs/examples/spring-boot-crud.md) with the
# current CREW version and defaults, and print the "Agent usage" table to compare.
#
# Needs: crew, the Claude Code CLI (logged in), git, a JDK (21+) and Maven.
# Costs real money with an API key (about $1-4); on a subscription it uses plan limits.
#
# Usage: scripts/measure-reference.sh [directory]   (default: a new temporary directory)
set -euo pipefail

for tool in crew claude git mvn java; do
  command -v "$tool" >/dev/null || { echo "missing: $tool" >&2; exit 1; }
done

dir=${1:-"$(mktemp -d)/shop-crud"}
mkdir -p "$dir" && cd "$dir" && dir=$(pwd)
[ -d .git ] && { echo "$dir is already a Git repository; pass an empty directory" >&2; exit 1; }

git init -q -b main
printf '# Shop CRUD\n' > README.md
printf 'target/\n' > .gitignore
git add . && git -c user.name=crew-measure -c user.email=crew@example.invalid commit -q -m "Initial commit"

crew init --name shop-crud
crew configure \
  'execution.verification_commands=[["mvn","-q","-B","verify"]]' \
  'execution.command_timeout_seconds=1200' \
  'execution.max_run_budget_usd=25' \
  'provider.claude_code.implementer_bash_rules=["Bash(mvn -q -B verify:*)","Bash(mvn -q -B test:*)","Bash(mvn verify:*)","Bash(mvn test:*)","Bash(mvn -q -B compile:*)"]' \
  'provider.claude_code.reviewer_bash_rules=["Bash(mvn -q -B verify:*)","Bash(mvn -q -B test:*)"]' \
  >/dev/null
if command -v bwrap >/dev/null; then
  crew configure 'execution.sandbox=bwrap' 'execution.sandbox_network=true' \
    'execution.sandbox_writable_paths=["~/.m2"]' >/dev/null
fi

cat > .crew/context/project.md <<'NOTES'
# Project notes for CREW agents

- New Maven project. Use package `com.example.shop`, Spring Boot 3, Java 21 target.
- Verify with `mvn -q -B verify`. The first build downloads dependencies; that is expected.
- Do not start the server (`mvn spring-boot:run` is not allowed); integration tests use
  `@SpringBootTest` with MockMvc.
NOTES

request='Build a small Spring Boot REST service with an H2 in-memory database and full CRUD for four resources: User, Product, Order and Cart. A cart belongs to a user and contains cart items (product + quantity); an order belongs to a user and contains order items (product, quantity, unit price). Use Maven, Spring Web, Spring Data JPA, Bean Validation and H2. Expose /api/users, /api/products, /api/orders and /api/carts, each with list, get by id, create, update and delete; return 404 for unknown ids and 400 for invalid input. Add integration tests for every resource. `mvn -q -B verify` must pass and `mvn spring-boot:run` must start the service on port 8080.'

started=$(date +%s)
out=$(crew run "$request")
echo "$out" | tail -n 3
run_id=$(grep -oE '[0-9]{8}-[0-9]{6}-[0-9a-f]{4}' <<<"$out" | head -n 1)
[ -n "$run_id" ] || { echo "could not find the run id" >&2; exit 1; }

crew approve-plan "$run_id"
elapsed=$(( $(date +%s) - started ))

crew report "$run_id" >/dev/null  # regenerates final-report.md
report="$dir/.crew/runs/$run_id/final-report.md"
echo
echo "Run $run_id in $dir, $((elapsed / 60)) min $((elapsed % 60)) s"
echo "Report: $report"
echo
sed -n '/^## Agent usage/,/^## Developer decisions/p' "$report" | sed '$d'
