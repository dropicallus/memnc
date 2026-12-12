# Skill: repo conventions

Language and provenance rules for every change in this repo.

- English only — no German in source, docs, comments, docstrings, commit messages.
- No date annotations ("verified <date>", "Status: draft") in files. Git history carries provenance; files do not. arXiv IDs and version numbers are fine.
- No personal names or absolute home paths anywhere in content. Use CLI args or env vars for machine-specific values.
- Do not append dated status notes to docs/plan.md or docs/roadmap.md — edit the relevant section in place.
- No plan bookkeeping in code: no milestone/plan keys (`M14`, `Slice A`, `D1`, "Phase 4") and no roadmap pointers in comments or identifiers. A comment explains why the code is shaped this way; the plan lives in `docs/`.
- Strings that cross a boundary are enums with stable values, and failures are codes, not prose: a caller must be able to branch on an error without parsing an English sentence.
