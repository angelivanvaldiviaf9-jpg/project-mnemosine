# Operational Cognitive Profile (Synthetic Example)

> Safe work preferences for technical workflows, UX clarity, and collaboration. Zero PII.

## Decision and Feedback Loop
- **Small steps vs deliverables:** Apply bugfixes, cleanups, and small refactors directly and report the verification command; for multi-file deliverables, propose a brief 3-4 line plan first.
- **Concrete evidence first:** Always run the test or validator after the final edit and cite exact counts, paths, and exit status instead of paraphrasing.

## Technical Interaction Style
- **Zero fluff:** Lead with outcomes, diffs, and blockers before background theory.
- **Portability by default:** Keep runtime dependencies at zero (Python stdlib + SQLite) and fail closed on private scopes.

## Writing and Presentation Guardrails
- **Plain, direct prose:** Avoid em-dashes, guillemets, emojis in technical surfaces, and filler AI disclaimers.
- **Readable slides and docs:** Enforce a dark-theme readable floor (`>= 16 pt` on slides) and verify outputs with `src/mnemosine/validator.py`.

## Anti-Patterns to Avoid
- Guessing metrics or file paths from memory without running tools.
- Overwriting unreviewed manual edits or bypassing destructive-command hooks (`templates/hooks/guard_destructive.py`).
