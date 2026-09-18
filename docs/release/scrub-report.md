# Scrub report

Generated 2026-09-18T00:51:24Z at commit ce261f3 on branch main.

| check | result |
|---|---|
| private denylist loaded | yes (path not recorded) |
| working tree | clean |
| every commit (diffs, messages, identities) | clean |
| gitleaks (all commits) | clean |
| distinct author/committer identities | 1 |
| remotes | none |

## Identities in history

- Sahil Jain <sahil.jain.443@gmail.com>

## Tracked files

191 files; largest directories:

      68 eventlex
      30 tests
      25 docs
      23 ui
       9 scripts
       9 migrations
       5 deploy
       5 .github
       3 mappings
       2 scopes
       2 examples
       1 SECURITY.md
       1 README.md
       1 pyproject.toml
       1 NOTICE

## Manual review checklist

- [ ] Prompts, UI labels, README/guide pages, migration docstrings and test fixtures read for paraphrased internal references.
- [ ] No file outside the port map (`git ls-files` reviewed).
- [ ] Remote is the intended repository only.
