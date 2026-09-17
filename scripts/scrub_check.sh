#!/usr/bin/env bash
# scrub_check.sh — refuse content that must never reach a public repository.
#
# Patterns are extended regexes, case-insensitive, one per line, loaded from:
#   $SCRUB_DENYLIST               your organisation's PRIVATE list (kept outside the repo)
#   scripts/scrub_denylist.txt    generic patterns shipped with the project
# Matches are then filtered through scripts/scrub_allowlist.txt.
#
# Modes:
#   scrub_check.sh               tracked + untracked (unignored) files in the tree
#   scrub_check.sh --staged      staged blobs and staged path names (pre-commit hook)
#   scrub_check.sh --message F   a commit-message file (commit-msg hook)
#   scrub_check.sh --all-commits every diff, message, author and committer in history
# Exit 0 = clean, 1 = hits found, 2 = misconfigured.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)" || exit 2
mode="${1:-tree}"
self_exclude='^(scripts/scrub_denylist\.txt|scripts/scrub_allowlist\.txt)$'

load() {
  local f="$1"; [[ -n "$f" && -f "$f" ]] || return 0
  while IFS= read -r line; do
    [[ -z "$line" || "$line" == \#* ]] && continue
    printf '%s\n' "$line"
  done < "$f"
}
deny=$(load "${SCRUB_DENYLIST:-}"; load scripts/scrub_denylist.txt)
allow=$(load scripts/scrub_allowlist.txt)
[[ -n "$deny" ]] || { echo "scrub: no denylist patterns loaded (set SCRUB_DENYLIST)" >&2; exit 2; }
deny_re=$(printf '%s\n' "$deny" | paste -sd'|' -)
allow_re=$(printf '%s\n' "$allow" | paste -sd'|' -)
if [[ -z "${SCRUB_DENYLIST:-}" || ! -f "${SCRUB_DENYLIST:-}" ]]; then
  echo "scrub: WARNING private SCRUB_DENYLIST not set; generic patterns only" >&2
fi

filter() { if [[ -n "$allow_re" ]]; then grep -v -i -E -- "$allow_re"; else cat; fi; }
hits=0
report() {  # $1 label, $2 filtered content
  [[ -z "$2" ]] && return 0
  hits=1; echo "== $1"; printf '%s\n' "$2" | head -80
}

case "$mode" in
  tree)
    found=$(git ls-files -co --exclude-standard -z | grep -z -v -E -- "$self_exclude" \
      | xargs -0 -r grep -I -n -i -H -E -- "$deny_re" 2>/dev/null | filter)
    report "working tree" "$found" ;;
  --staged)
    while IFS= read -r -d '' path; do
      [[ "$path" =~ $self_exclude ]] && continue
      found=$(git show ":$path" 2>/dev/null | grep -I -n -i -E -- "$deny_re" | sed "s|^|$path:|" | filter)
      report "staged: $path" "$found"
    done < <(git diff --cached --name-only -z --diff-filter=AMR)
    found=$(git diff --cached --name-only -z | tr '\0' '\n' | grep -i -E -- "$deny_re" | filter)
    report "staged path names" "$found" ;;
  --message)
    found=$(grep -n -i -E -- "$deny_re" "${2:?message file}" | filter)
    report "commit message" "$found" ;;
  --all-commits)
    found=$(git log --all -p --format='commit %H%nAuthor: %an <%ae>%nCommit: %cn <%ce>%n%B' \
              -- . ":(exclude)scripts/scrub_denylist.txt" ":(exclude)scripts/scrub_allowlist.txt" 2>/dev/null \
            | grep -n -i -E -- "$deny_re" | filter)
    report "history (diffs, messages, identities)" "$found"
    found=$(git ls-tree -r --name-only HEAD 2>/dev/null | grep -i -E -- "$deny_re" | filter)
    report "path names at HEAD" "$found"
    echo "identities in history:"; git log --all --format='  %an <%ae> | %cn <%ce>' 2>/dev/null | sort -u ;;
  *) echo "usage: scrub_check.sh [--staged | --message FILE | --all-commits]" >&2; exit 2 ;;
esac
if [[ $hits -ne 0 ]]; then echo "scrub: FAILED ($mode)" >&2; exit 1; fi
echo "scrub: clean ($mode)"
