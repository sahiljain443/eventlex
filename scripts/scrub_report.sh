#!/usr/bin/env bash
# Produce docs/release/scrub-report.md — the evidence that a tree and its full history contain no
# organisation-specific content or secrets. Run before every push; commit the report.
# Requires: git, gitleaks, and SCRUB_DENYLIST pointing at your private pattern list.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)" || exit 2
out="docs/release/scrub-report.md"
mkdir -p "$(dirname "$out")"
fail=0
{
  echo "# Scrub report"
  echo
  echo "Generated $(date -u +%Y-%m-%dT%H:%M:%SZ) at commit $(git rev-parse --short HEAD) on branch $(git rev-parse --abbrev-ref HEAD)."
  echo
  echo "| check | result |"
  echo "|---|---|"
  if [[ -n "${SCRUB_DENYLIST:-}" && -f "${SCRUB_DENYLIST:-}" ]]; then
    echo "| private denylist loaded | yes (path not recorded) |"
  else
    echo "| private denylist loaded | **no — generic patterns only** |"; fail=1
  fi
  if scripts/scrub_check.sh >/tmp/scrub_tree.log 2>&1; then echo "| working tree | clean |"; else echo "| working tree | **hits** |"; fail=1; fi
  if scripts/scrub_check.sh --all-commits >/tmp/scrub_hist.log 2>&1; then echo "| every commit (diffs, messages, identities) | clean |"; else echo "| every commit | **hits** |"; fail=1; fi
  if command -v gitleaks >/dev/null 2>&1; then
    if gitleaks detect --source . --log-opts=--all --no-banner --redact >/tmp/gitleaks.log 2>&1; then echo "| gitleaks (all commits) | clean |"; else echo "| gitleaks (all commits) | **findings** |"; fail=1; fi
  else
    echo "| gitleaks | **not installed** |"; fail=1
  fi
  ids=$(git log --all --format='%an <%ae>%n%cn <%ce>' | sort -u)
  n=$(printf '%s\n' "$ids" | wc -l | tr -d ' ')
  echo "| distinct author/committer identities | $n |"
  remotes=$(git remote -v | awk '{print $2}' | sort -u | tr '\n' ' ')
  echo "| remotes | ${remotes:-none} |"
  echo
  echo "## Identities in history"
  echo
  printf '%s\n' "$ids" | sed 's/^/- /'
  echo
  echo "## Tracked files"
  echo
  echo "$(git ls-files | wc -l | tr -d ' ') files; largest directories:"
  echo
  git ls-files | awk -F/ '{print $1}' | sort | uniq -c | sort -rn | head -15 | sed 's/^/    /'
  echo
  echo "## Manual review checklist"
  echo
  echo "- [ ] Prompts, UI labels, README/guide pages, migration docstrings and test fixtures read for paraphrased internal references."
  echo "- [ ] All tracked files reviewed (\`git ls-files\`) for unintended artifacts."
  echo "- [ ] Remote is the intended repository only."
} > "$out"
echo "wrote $out"
[[ $fail -eq 0 ]] && echo "scrub report: ALL CLEAN" || { echo "scrub report: ATTENTION NEEDED (see $out and /tmp/scrub_*.log)"; exit 1; }
