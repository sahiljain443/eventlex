#!/usr/bin/env bash
# Install the local git hooks: scrub check on commit and push, secret scan on push.
# Point SCRUB_DENYLIST at your organisation's private pattern list (kept outside the repo).
set -euo pipefail
root="$(git rev-parse --show-toplevel)"
hooks="$root/.git/hooks"
deny="${SCRUB_DENYLIST:-}"
for h in pre-commit commit-msg pre-push; do
  {
    echo '#!/usr/bin/env bash'
    [[ -n "$deny" ]] && echo "export SCRUB_DENYLIST=\"$deny\""
    case "$h" in
      pre-commit) echo 'exec "$(git rev-parse --show-toplevel)/scripts/scrub_check.sh" --staged' ;;
      commit-msg) echo 'exec "$(git rev-parse --show-toplevel)/scripts/scrub_check.sh" --message "$1"' ;;
      pre-push)
        echo 'root="$(git rev-parse --show-toplevel)"'
        echo '"$root/scripts/scrub_check.sh" --all-commits || exit 1'
        echo 'if command -v gitleaks >/dev/null 2>&1; then gitleaks detect --source "$root" --log-opts=--all --no-banner || exit 1; else echo "pre-push: install gitleaks" >&2; exit 1; fi'
        ;;
    esac
  } > "$hooks/$h"
  chmod +x "$hooks/$h"
done
echo "hooks installed in $hooks${deny:+ (private denylist: $deny)}"
