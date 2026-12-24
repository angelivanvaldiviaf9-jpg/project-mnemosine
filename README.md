# Project Mnemosine

[Leer en Español](./README.es.md)

**A 5-layer evolving memory harness for AI coding agents (`v0.4.0`): pure Python stdlib, physically isolated SQLite FTS5 databases (`user_version=3`, `BEGIN IMMEDIATE`) with stable `chunk_uid` namespaces, fail-soft dirty-checking, active-first retrieval with score-gap cutoff, `seen_chunks` session cache, forgetting-curve decay, incremental append indexing, 2-step progressive disclosure, safe opt-in L5 feedback loop, atomic distillation with strict UID `supersedes` and `--batch-queue`, rotated out-of-workspace MCP telemetry, fail-closed 8-tool MCP server, and Style Compliance Validator.**

Named after *57 Mnemosyne* (asteroid and Titaness of memory), **Project Mnemosine** is designed as a core star inside a modular **Constellation** of developer agent tools. Instead of stuffing bloated prompts into every chat or letting models overwrite sensitive context, Mnemosine keeps raw knowledge lossless, retrieves only what the current turn needs, and prevents regressions across generations.

---

## Why Another Agent Memory System?

Stateless coding agents suffer from three recurring failures:
1. **Lossy summarization:** Compressing rich project notes or writing samples into tiny summaries destroys nuance and style.
2. **Instruction drift:** Writing "always remember X" inside Markdown files fails silently whenever the model ignores the rule.
3. **Privacy leakage:** Keeping personal notes, work context, and technical specs in one flat store mixes unrelated data, and prompt-only tool restrictions fail when write paths or MCP clients bypass read filters.

Mnemosine solves these with **lossless chunk retrieval**, **physical database isolation**, **deterministic code gates**, **secret scrubbing**, and a **cloud-first evolutionary loop**.

---

## 5-Layer Architecture

```mermaid
flowchart TD
    L1["L1: Lightweight Router (Compact index + compartment triggers)"] --> L2
    L2["L2: Lossless Hybrid Engine (SQLite WAL + FTS5 + Physical Personal DB)"] --> L3
    L3["L3: Style Compliance Validator & Hooks (Samples + OOXML/Java + Reflexes)"] --> L4
    L4["L4: Cloud-First Consolidator (User-only filter + untrusted delimiters)"] --> L5
    L5["L5: Evolutionary Loop (Antibodies registry + DPO dataset + Benchmark)"] --> L2
```

### Layer Breakdown
- **L1 (Lightweight Router):** Keeps startup context under 85 tokens (`<= 340` chars) while routing agents to exact compartments, operational cognitive preferences (`cognitive-profile.md`), progressive skills, and a 1-line `--batch-queue` alert when pending consolidation items reach threshold (`8`).
- **L2 (Lossless Hybrid Engine):** Indexes Markdown (including atomic row-by-row `antibodies.md` splitting) and JSONL by section headers with `mtime_ns` + `size` fail-soft dirty-checking (`user_version=3`), `write_tx` (`BEGIN IMMEDIATE`), SHA-256 incremental updates, exact per-chunk line ranges, and 4 memory scopes (`one_off`, `recurring`, `global_rule`, `contextual_exception`). Runs pure `SQLite FTS5` with prefix wildcard `*` matching (`len >= 4`), `text_norm` LIKE fallback, active-first filtering (keeping `pending` chunks that carry `supersedes`), dynamic score-gap cutoff (`0.42` ratio / `0.28` floor), `seen_chunks` stubs in `search_memory` (invalidated on `validity`/`scope`/`heading`/`text` change, never in `get_details`), `one_off` half-life forgetting decay, active reuse reinforcement, `max_per_file=2` deduplication, and `search_index` -> `get_details` 2-step progressive disclosure, while physically isolating `personal` in `mnemosine_personal.db` and scrubbing secrets on every write.
- **L3 (Style Compliance Validator & Hooks):** Enforces deterministic rules via zero-dependency validators (`.docx` body + headers/footers, `.pptx` font size `>= 16 pt` with layout/master inheritance, `.java` Allman braces ignoring `/* ... */` multiline comments, OOXML/ZIP bomb & XXE checks returning `UNVERIFIABLE` on invalid packages) and runtime lifecycle hooks (`SessionStart`, `PreToolUse`, `PostToolUse`, and `Stop` hook queueing scrubbed correction signals outside the workspace).
- **L4 (Cloud-First Consolidator & Decay):** Strictly filters user turns (`user`/`human` only, never assistant/tool messages), wraps text in `<UNTRUSTED_TRANSCRIPT_DATA>` and `<ACTIVE_SUPERSEDES_CANDIDATES>` delimiters (stripping zero-width chars), demands atomic telegraphic facts preserving technical literals, validates strict JSON schemas and exact public `pub:...` `supersedes` allowlists (blast-radius cap `3`), drains `consolidation_queue.jsonl` in bounded multiset streaming batches (`--batch-queue`), and runs `--decay` / `--days 60` to archive expired `one_off` entries and promote cross-session repeated patterns (`distinct_sessions >= 2`) only when opted in (`--promote-l5`).
- **L5 (Evolutionary Loop & Telemetry):** Converts real mistakes into atomic row-level **antibodies**, accumulates `[rejected -> approved]` pairs in `dpo_dataset.jsonl` (deduplicated, starting promoted entries at `0.85` utility), injects bounded task-specific rules via `get_task_guidance` wrapped in `<untrusted_memory_recall>`, applies scoped per-item utility feedback (`+0.05` / `-0.05`) from `PostToolUse`/`Stop`, records 5-field **Episodic Cards**, audits stale paths with `drift_scan`, logs query-free rotated MCP telemetry (`mcp_telemetry.jsonl`) surfaced by `engine.py stats`, and gates changes with `benchmark.py` (`Gen 3`).

---

## Physical Compartment Isolation & Fail-Closed MCP

| Compartment | Purpose | Storage & Default MCP Access |
|---|---|---|
| `style` | Voice samples, writing blacklists, style diffs | `mnemosine.db` (Read/Write enabled) |
| `technical` | Architecture notes, antibodies registry, DPO pairs, inbox | `mnemosine.db` (Read/Write enabled) |
| `academic` | Coursework notes, formatting rules, subject constraints | `mnemosine.db` (Read/Write enabled) |
| `personal` | Private profiles, cognitive preferences, sensitive records | `mnemosine_personal.db` (**Blocked: Read=0, Write=0**) |

Both read and write paths enforce physical separation:
- `search_memory` never opens `mnemosine_personal.db` and rejects `personal` even if requested.
- `save_fact` routes each compartment to its own inbox (`inbox_by_compartment`), blocks antibodies in `personal`, redacts keys/tokens (`sk-`, `ghp_`, `AIza`, `Bearer`, PEM blocks, URL credentials), and verifies `classify_compartment()` matches before writing.
- `query_personal_profile` and personal `save_fact` calls are **fail-closed by default** at the MCP server level unless explicitly enabled with `MNEMOSINE_ALLOW_PERSONAL_READ=1` / `--allow-personal-read` and `MNEMOSINE_ALLOW_PERSONAL_WRITE=1` / `--allow-personal-write`.

---

## Quick Start

### Requirements
- **Python 3.10+** (zero `pip` dependencies; standard library only)
- **Optional:** Cloud OpenAI-compatible HTTPS endpoint (via `MNEMOSINE_CONSOLIDATOR_API_URL` / `MNEMOSINE_CONSOLIDATOR_MODEL`) or local loopback Ollama (`http://127.0.0.1:11434`) for optional embeddings/consolidation when opted in explicitly

### 1. Clone and Run the Benchmark
```bash
git clone https://github.com/angelivanvaldiviaf9-jpg/project-mnemosine.git
cd project-mnemosine
python src/mnemosine/benchmark.py
```

### 2. CLI Usage
Copy `mnemosine.config.example.json` to `mnemosine.config.json` and point `memory_dir` to your workspace notes:
```bash
# Index memory directory into separated public and personal FTS5 DBs
python src/mnemosine/engine.py index

# Search public compartments (zero GPU, FTS5 prefix BM25)
python src/mnemosine/engine.py search "SQLite WAL FTS5"

# 2-step Progressive Disclosure (compact index first, lossless details by ID)
python src/mnemosine/engine.py search-index "writing style typography" --top-k 5
python src/mnemosine/engine.py details 1 2 --max-tokens 1200

# Active Layer 5 guidance, 5-field Episodic Cards, broken-path drift audit, and telemetry stats
python src/mnemosine/engine.py guidance "pptx slide typography 16 pt"
python src/mnemosine/engine.py drift
python src/mnemosine/engine.py stats

# Validate deliverables (text, .docx body + headers, .pptx >= 16 pt, .java Allman)
python src/mnemosine/validator.py path/to/slides.pptx

# Extract user-only delimited payload, drain queued corrections, apply validated JSON, or run decay
python src/mnemosine/consolidator.py --text "good draft, but remove em-dashes" --extract-only
python src/mnemosine/consolidator.py --batch-queue --extract-only
python src/mnemosine/consolidator.py --apply-json '{"new_facts":[{"compartment":"style","project":"docs","fact":"avoid em-dashes","scope":"global_rule"}],"dpo_pairs":[],"antibodies":[]}' --dry-run
python src/mnemosine/consolidator.py --decay --days 60 --dry-run
```

### 3. Connect as an MCP Server (Antigravity / OpenCode / Claude Code)
Add `mnemosine` to your MCP config (`mcp_config.json` or `opencode.jsonc`):
```json
{
  "mcpServers": {
    "mnemosine": {
      "command": "python",
      "args": ["/absolute/path/to/project-mnemosine/src/mnemosine/mcp_server.py"],
      "env": {
        "MNEMOSINE_ALLOW_PERSONAL_READ": "0",
        "MNEMOSINE_ALLOW_PERSONAL_WRITE": "0"
      }
    }
  }
}
```
Exposed tools (`8`): `search_memory`, `search_index`, `get_details`, `get_task_guidance`, `query_personal_profile`, `save_fact`, `log_dpo_pair`, and `save_episode`.

### 4. Lifecycle Hooks & Skills
Copy `templates/hooks/hooks.example.json` and `templates/hooks/*.py` into `.agents/` (plus `templates/skills/*` into `.agents/skills/`) to enable automatic startup task injection across public inboxes, destructive command gating, and post-write validation.

---

## Verified Benchmark & Test Results (`v0.4.0` / `Gen 3`)

Run `python -W default -m unittest discover -s tests` for all **88** unit, security, concurrency, recovery, hook, evolution, and telemetry regression suites (also run in CI on Ubuntu and Windows via `.github/workflows/ci.yml`). Benchmark measured in isolated temporary directories on `examples/` with pure SQLite FTS5 (`9` files, `36` chunks across `academic`, `style`, `technical`, and isolated `personal`):

| Suite | Scope | Result (`v0.4.0`) |
|---|---|---|
| **Suite A** | Pure FTS5 retrieval (10 queries + 4 multi-topic), `MRR`, `max_per_file=2`, contradiction/decay | `10/10` (`Recall@5 1.0`, `MRR 0.95`, `multi_topic_recall 1.0`, `5.07 ms` avg) |
| **Suite B** | Physical read + write isolation, secret scrubbing, and `scope` persistence | `0` personal rows in public DB, `0` leaks (`PASS`) |
| **Suite C** | Style Compliance Validator (prose, Java `/* ... */`, `.docx` headers, V4.3 fixtures) | `7/7` (`PASS`) |
| **Suite D** | Progressive Disclosure + `seen_chunks` session cache token reduction | `65.1%` progressive (`193` vs `552`), `76.4%` seen cache (`133` vs `565`, `PASS`) |
| **Suite E** | 8-tool fail-closed MCP, zero ID collision, consolidator `--decay`, and hooks incl. `Stop` | `9/9` (`PASS`) |
| **Suite F** | Synthetic + repo `drift_scan`, atomic L5 task guidance (`ANT-003`), utility clamp | `4/4` (`7` scanned, `0` broken, L5 `96` tokens, `PASS`) |

### `v0.3.1` vs `v0.4.0` Comparison

| Metric | `v0.3.1` | `v0.4.0` |
|---|---|---|
| Schema / Write TX | `user_version=2` (`DEFERRED`) | `user_version=3` (`mtime_ns`, `size`, `BEGIN IMMEDIATE`) |
| `search_memory` top-5 est. tokens | `636` | `552` (`-13.2%` active-first + score-gap) |
| `search_index` est. tokens | `214` | `193` (`65.1%` progressive savings) |
| Repeated `search_memory` turn tokens | `565` (full re-send) | `133` (`76.4%` `seen_chunks` stub savings) |
| Retrieval `Recall@5` / `MRR` | `1.0` / `0.95` | `1.0` / `0.95` (`multi_topic_recall 1.0`) |
| Avg latency (pure FTS5) | `3.96 ms` | `5.07 ms` (includes fail-soft dirty-check) |
| Physical isolation leaks | `0` | `0` (`personal_in_public_db: 0`) |
| Automated test count | Baseline CI suite | `88/88` (`0` `ResourceWarning`) |

---

## Inspiration & Credits

- **[rsc-harness](https://github.com/ericrisco/rsc-harness)** by Eric Risco de la Torre: inspired deterministic runtime **reflexes (lifecycle hooks)**, single-source config synchronization, and **progressive skill loading** rather than relying solely on passive prompt instructions.
- **[rohitg00/agentmemory](https://github.com/rohitg00/agentmemory)**: inspired automatic **write-path secret scrubbing** before committing memories to disk.
- **[thedotmack/claude-mem](https://github.com/thedotmack/claude-mem)**: inspired **2-step Progressive Disclosure** (`search_index` -> `get_details`) to cut retrieval token overhead before fetching lossless chunks.
- **[ipiton/agent-memory-mcp](https://github.com/ipiton/agent-memory-mcp)**: inspired explicit **memory scopes**, **semantic/structural chunk separation**, and utility feedback weighting.
- **[Emmimal/memory-decay-engine](https://github.com/Emmimal/memory-decay-engine)**: inspired **forgetting-curve half-life decay** for ephemeral `one_off` observations combined with active reuse reinforcement.

---

## License

[MIT](./LICENSE)
