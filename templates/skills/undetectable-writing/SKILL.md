---
name: undetectable-writing
description: >-
  Use when drafting reports, essays, or technical documentation so outputs
  sound natural, match the user's real voice, and pass deterministic anti-AI checks.
---

# Natural & Undetectable Writing Workflow

## Workflow
1. For large deliverables, propose a 3-4 line mini-plan (topic, tone, sections) before drafting.
2. Query the `style` compartment via `search_memory` to load canonical samples and style diffs.
3. Lead directly with the thesis; avoid filler intros, typographic em-dashes (`—`), guillemets (`« »`), emojis, and defensive LLM disclaimers.
4. Run the deterministic validator before finishing:
```bash
python src/mnemosine/validator.py "<output_path>"
```
