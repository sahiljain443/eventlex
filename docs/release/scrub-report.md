# Scrub report

Generated 2026-09-18T00:36:42Z at commit ac0c9f9 on branch main.

| check | result |
|---|---|
| private denylist loaded | yes (path not recorded) |
| working tree | clean |
| every commit | **hits** |
| gitleaks (all commits) | clean |
| distinct author/committer identities | 1 |
| remotes | none |

## Identities in history

- Sahil Jain <sahil.jain.443@gmail.com>

## Tracked files

182 files; largest directories:

      68 eventlex
      29 tests
      23 ui
      21 docs
       9 migrations
       5 scripts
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
