# Episodic Cards (Synthetic Archive)

> Structured records (`Situation -> Decision -> Result -> Principle`) linking `src/mnemosine/engine.py`, `src/mnemosine/mcp_server.py`, and operational lessons. Zero PII.

### [2026-11-28] Dual-DB Physical Isolation and Prefix FTS5
- **Tags:** `sqlite`, `fts5`, `isolation`, `privacy`, `mcp`
- **Situation:** Storing public engineering notes and private records in the same SQLite file risked accidental cross-leakage when `include_personal` toggled or MCP tools queried by row ID.
- **Decision:** Separate storage physically into `db_path` (public compartments) and `personal_db_path` (isolated personal scope) inside `src/mnemosine/engine.py`, gate reads/writes fail-closed in `src/mnemosine/mcp_server.py`, and enable FTS5 prefix queries (`*`) for tokens of length >= 4.
- **Result:** Zero cross-DB leakage under strict queries and higher top-k retrieval precision on morphological variants (`antibodies` / `antibody`) with zero vector overhead.
- **Principle:** Enforce privacy boundaries at the physical storage layer first, then layer access flags and secret scrubbing on top. (scope: global_rule)

### [2026-11-28] Atomic Antibody Splitting for L5 Task Guidance
- **Tags:** `antibodies`, `l5`, `tokens`, `validator`
- **Situation:** Indexing the entire antibody table as one markdown block pulled unrelated rows into task guidance and inflated prompt context beyond 500 tokens.
- **Decision:** Parse each `ANT-*` table row as an independent FTS5 chunk with its own `[compartment]` heading in `src/mnemosine/engine.py` and rank `get_task_guidance` by BM25 times `utility`.
- **Result:** Targeted slide tasks retrieve only `ANT-003` and `dpo-004` well under 300 tokens while keeping `src/mnemosine/validator.py` checks concise.
- **Principle:** Chunk structured rule tables per row so L5 proactive injection stays surgical and budget-bound. (scope: global_rule)
