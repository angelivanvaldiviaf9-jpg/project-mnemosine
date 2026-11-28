# Antibodies Registry (Layer 5 - Vaccinated Failure Modes)

| ID | Area | Failure / Symptom | Verifiable Rule |
|---|---|---|---|
| ANT-001 | style | Em-dashes (`—`) or guillemets (`« »`) in deliverables | Block in `validator.py` before shipping. |
| ANT-002 | style | Defensive LLM disclaimers ("hypothetical scenario", "word count:") | Strip meta-notes and verify with `validator.py`. |
| ANT-003 | style | Small body text `< 16 pt` in `.pptx` slides | Inspect `a:rPr/@sz` in slide XML; fail below `16.0 pt`. |
| ANT-004 | technical | Destructive shell delete commands executed silently | Gate `rm -rf` / `Remove-Item` via `PreToolUse` hook. |
| ANT-005 | technical | Private personal records leaking into work/academic search | Hard-isolate `personal` compartment unless `include_personal=True`. |
