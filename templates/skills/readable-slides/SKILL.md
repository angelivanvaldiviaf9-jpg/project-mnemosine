---
name: readable-slides
description: >-
  Use when designing or auditing PowerPoint (.pptx) decks to enforce topic-matched
  palettes and body typography >= 16 pt readable from the back of the room.
---

# Topic-Matched & Readable Slide Decks

## Rules
1. Propose a 3-4 line mini-plan (topic, color palette rationale, slide outline) before building full decks.
2. Match palette and layout to the subject instead of reusing flat generic templates.
3. Enforce body font size `>= 16 pt` and title size `>= 28 pt`; avoid emojis and typographic em-dashes.
4. Validate slide XML typography before shipping:
```bash
python src/mnemosine/validator.py "<deck_path.pptx>"
```
