---
name: undetectable-writing
description: >-
  Use when drafting reports, essays, or technical documentation so outputs
  sound natural, match the user's real voice, and pass deterministic anti-AI checks.
---

# Natural & Undetectable Writing Workflow

## Workflow
1. For large deliverables, propose a 3-4 line mini-plan (topic, tone, sections) before drafting.
2. Call `get_task_guidance` and use progressive disclosure (`search_index` -> `get_details`) on the `style` compartment to load canonical samples and style diffs.
3. Lead directly with the thesis; avoid filler intros, typographic em-dashes (`U+2014`), guillemets (`U+00AB` / `U+00BB`), emojis, and defensive LLM disclaimers.
4. Run the deterministic validator with anti-slop scoring before finishing:
```bash
mnemosine validate "<output_path>" --detect --register academic --min-score 80
```
