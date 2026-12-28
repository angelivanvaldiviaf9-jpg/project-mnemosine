# Project Mnemosine

[Leer en Español](./README.es.md)

**A 5-layer evolving memory harness for AI coding agents (`v0.5.0`): pure Python 3.10+ stdlib, one-command `mnemosine init` / `mnemosine doctor` setup, physically isolated SQLite FTS5 databases (`user_version=3`, `BEGIN IMMEDIATE`) with stable `chunk_uid` namespaces, fail-soft dirty-checking (`5.0 s` configurable cooldown), single-JOIN active-first retrieval with score-gap cutoff, compact TSV `search_index`, lossless overlap dedup, cross-tool `seen_chunks` session cache, forgetting-curve decay, incremental append indexing, 2-step progressive disclosure, safe opt-in L5 feedback loop with register-aware style rules, bilingual (EN/ES) anti-slop & stylometry validator (`--detect`, `--register`, `--style-profile`, `--custom-rules`, `--compare`), atomic distillation with strict UID `supersedes` and `--batch-queue`, rotated out-of-workspace MCP telemetry, fail-closed 8-tool MCP server (`mnemosine-mcp`, `972` est. schema tokens), and optional validator profiles (`none`, `minimal`, `academic`).**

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
- **L2 (Lossless Hybrid Engine):** Indexes Markdown (including atomic row-by-row `antibodies.md` splitting) and JSONL by section headers with `mtime_ns` + `size` fail-soft dirty-checking (`user_version=3`, configurable `dirty_check_cooldown_sec: 5.0`), partial index `idx_chunks_supersedes` (batched SQL-indexed `supersedes` resolution), `write_tx` (`BEGIN IMMEDIATE`), SHA-256 incremental updates, exact per-chunk line ranges, and 4 memory scopes (`one_off`, `recurring`, `global_rule`, `contextual_exception`). Runs single-JOIN `SQLite FTS5` reusing precomputed `text_norm` (skipping `embedding` when vectors are off, prefix wildcard `*` matching for `len >= 4`, `text_norm` LIKE fallback), active-first filtering (keeping `pending` chunks that carry `supersedes`), dynamic score-gap cutoff (`0.42` ratio / `0.28` floor), WAL-safe fast `_record_usage` (`NORMAL` only on `wal`, `FULL` on rollback), compact TSV 8-column `search_index` with `preview_only` SQL projection and boundary/casefold-safe heading stripping, lossless `(path, validity, compartment)` overlap trimming, cross-tool `seen_chunks` stubs warmed by `get_details` (never caching `personal` or truncated chunks, invalidated on `validity`/`scope`/`heading`/`text` change), `one_off` half-life forgetting decay, active reuse reinforcement, `max_per_file=2` deduplication, and `search_index` -> `get_details` 2-step progressive disclosure, while physically isolating `personal` in `mnemosine_personal.db` and scrubbing secrets on every write.
- **L3 (Style Compliance Validator & Hooks):** Enforces deterministic rules via zero-dependency validators (`.docx` body + headers/footers + fake TOC/callout structural checks, `.pptx` font size `>= 16 pt` with layout/master inheritance and language-mismatch check, `.xlsx` empty sheets + cached formula errors, Markdown/LaTeX unclosed fences/math/envs + orphan refs + broken local links, `.java` Allman braces ignoring `/* ... */` multiline comments, OOXML/ZIP bomb & XXE checks returning `UNVERIFIABLE` on invalid packages), bilingual (EN/ES) anti-slop and rhythm detection (`style_detect.py`: `--explain`, burstiness, paragraph monotony, O(N) MATTR, forced triads, hedging, register presets, voice baselines, ReDoS-guarded custom rules, `--compare`), and runtime lifecycle hooks (`SessionStart`, `PreToolUse`, `PostToolUse` with opt-in `validator_detect_in_hooks`, and `Stop`).
- **L4 (Cloud-First Consolidator & Decay):** Strictly filters user turns (`user`/`human` only, never assistant/tool messages), wraps text in `<UNTRUSTED_TRANSCRIPT_DATA>` and `<ACTIVE_SUPERSEDES_CANDIDATES>` delimiters (stripping zero-width chars), demands atomic telegraphic facts preserving technical literals, validates strict JSON schemas and exact public `pub:...` `supersedes` allowlists (blast-radius cap `3`), drains `consolidation_queue.jsonl` in bounded multiset streaming batches (`--batch-queue`), and runs `--decay` / `--days 60` to archive expired `one_off` entries and promote cross-session repeated patterns (`distinct_sessions >= 2`) only when opted in (`--promote-l5`).
- **L5 (Evolutionary Loop & Telemetry):** Converts real mistakes into atomic row-level **antibodies**, accumulates `[rejected -> approved]` pairs in `dpo_dataset.jsonl` (deduplicated, starting promoted entries at `0.85` utility), injects bounded task-specific rules via `get_task_guidance` wrapped in `<untrusted_memory_recall>`, applies scoped per-item utility feedback (`+0.05` / `-0.05`) from `PostToolUse`/`Stop`, records 5-field **Episodic Cards**, audits stale paths with `drift_scan`, logs query-free rotated MCP telemetry (`mcp_telemetry.jsonl`) surfaced by `mnemosine stats`, and gates changes with `benchmark.py` (`Gen 3`).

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
- Chunk handles are namespaced (`pub:<hex>` / `priv:<hex>`). Bare integer ids always resolve against the public DB, so a public handle can never return personal content; a bare id only reaches the personal DB when no public chunk holds it and personal reads are enabled (with a warning). Prefer UIDs when passing ids to `get_details`.

---

## Quick Start (Under 2 Minutes)

Requires **Python 3.10+** (zero `pip` dependencies; standard library only).

### 1. Install
```bash
pip install .
# Or directly from GitHub:
# pip install git+https://github.com/angelivanvaldiviaf9-jpg/project-mnemosine.git
```
> There is no PyPI release yet: `pip install mnemosine` installs an **unrelated** third-party package.
> Install from this repository until a release is published.

### 2. Initialize and Verify
```bash
mnemosine init --dir .mnemosine
mnemosine doctor --config .mnemosine/mnemosine.config.json
```
`mnemosine init` creates `.mnemosine/memory/{style,technical,academic,personal}`, writes a minimal `.mnemosine/mnemosine.config.json` with `validator_profile: "minimal"` and fail-closed `personal/` defaults, recommends `.gitignore` entries (or appends them with `--update-gitignore`), and prints the MCP config snippet.

### 3. Connect Your MCP Client (Antigravity / OpenCode / Claude Code)
Paste the printed block into `mcp_config.json` or `opencode.jsonc`:
```json
{
  "mcpServers": {
    "mnemosine": {
      "command": "mnemosine-mcp",
      "env": {
        "MNEMOSINE_CONFIG": "/absolute/path/to/.mnemosine/mnemosine.config.json",
        "MNEMOSINE_ALLOW_PERSONAL_READ": "0",
        "MNEMOSINE_ALLOW_PERSONAL_WRITE": "0"
      }
    }
  }
}
```
Exposed tools (`8`): `search_memory`, `search_index`, `get_details`, `get_task_guidance`, `query_personal_profile`, `save_fact`, `log_dpo_pair`, and `save_episode`.

### Everyday CLI Commands
```bash
mnemosine index --config .mnemosine/mnemosine.config.json
mnemosine search "SQLite WAL FTS5" --config .mnemosine/mnemosine.config.json
mnemosine search-index "architecture decisions" --top-k 5 --config .mnemosine/mnemosine.config.json
mnemosine details pub:<16hex> --max-tokens 1200 --config .mnemosine/mnemosine.config.json
mnemosine guidance "database migration safety" --register technical --config .mnemosine/mnemosine.config.json
mnemosine validate draft.md --detect --explain --register academic --min-score 80
mnemosine validate --build-style-profile .mnemosine/memory/style --out voice.json
mnemosine validate --compare before.md after.md --register academic --style-profile voice.json
mnemosine gc --dry-run --prune-runtime-state --config .mnemosine/mnemosine.config.json
mnemosine watch --interval 2.0 --config .mnemosine/mnemosine.config.json
mnemosine drift --config .mnemosine/mnemosine.config.json
mnemosine stats --config .mnemosine/mnemosine.config.json
mnemosine consolidate --batch-queue --extract-only --config .mnemosine/mnemosine.config.json
```
Every command is also reachable as `python -m mnemosine <command>`.

Reference: [`docs/architecture.md`](./docs/architecture.md) describes the 5-layer design and SQLite schema, [`docs/mcp-and-cli-reference.md`](./docs/mcp-and-cli-reference.md) documents every MCP tool and CLI command, [`docs/security-and-isolation.md`](./docs/security-and-isolation.md) details trust boundaries and hardening, [`docs/configuration.md`](./docs/configuration.md) covers every config key and environment variable, and [`CHANGELOG.md`](./CHANGELOG.md) tracks behaviour changes.

---

## Optional Presets & Skills

Project Mnemosine ships as a universal memory engine first. Style and coursework rules are opt-in via `validator_profile` (`MNEMOSINE_VALIDATOR_PROFILE` or `--profile`):

| Profile | Behavior |
|---|---|
| `none` | Skips validation (`status: "SKIPPED"`, never touches L5 utility). |
| `minimal` | Default for `mnemosine init`. Checks structural/security integrity only (OOXML/ZIP bomb limits, XXE, corrupted/encrypted archives -> `UNVERIFIABLE`). |
| `academic` | Opt-in full style preset: prose anti-AI blacklist (em-dashes, guillemets, defensive disclaimers), `.docx` body + headers/footers, `.pptx` body `>= 16 pt` with layout/master inheritance, and Java Allman braces. |

- **Lifecycle Hooks (`templates/hooks/`):** Copy `*.py` next to your harness settings and merge the `SessionStart`/`PreToolUse`/`PostToolUse`/`Stop` commands from `hooks.example.json` (Antigravity + Claude Code payload formats, honoring `validator_profile`). Hooks import the installed `mnemosine` package first and verify it is this project. `guard_destructive.py` is an **advisory** denylist that prompts for confirmation on common destructive shell patterns, not a sandbox.
- **Progressive Skills (`templates/skills/`):** Optional domain skills (`academic`, Word TOC, PPTX legibility, Java Allman) kept decoupled from the core memory server.
- **Optional Consolidation/Embeddings Endpoint:** Set `MNEMOSINE_CONSOLIDATOR_API_URL` and `MNEMOSINE_CONSOLIDATOR_MODEL` for cloud OpenAI-compatible HTTPS consolidation, or use `--legacy-ollama` against loopback (`http://127.0.0.1:11434`).

---

## Verified Benchmark & Test Results (`v0.5.0` / `Gen 3`)

Run `python -W default -m unittest discover -s tests` for all **191** unit, security, concurrency, recovery, hook, evolution, telemetry, adoption, efficiency, calibration, maintenance, performance, and adversarial suites (run in CI on Ubuntu and Windows across Python `3.10`-`3.13`, plus wheel builds and out-of-repo `pip install` + MCP smoke tests). Benchmark measured in isolated temporary directories on `examples/` with pure SQLite FTS5 (`9` files, `36` chunks across `academic`, `style`, `technical`, and isolated `personal`) on Windows NTFS:

| Suite | Scope | Result (`v0.5.0`) |
|---|---|---|
| **Suite A** | Pure FTS5 retrieval (10 queries + 4 multi-topic), `MRR`, `max_per_file=2`, contradiction/decay | `10/10` (`Recall@5 1.0`, `MRR 0.95`, `multi_topic_recall 1.0`, `5.40 ms` avg, `15.83 ms` with `record_usage=True`) |
| **Suite B** | Physical read + write isolation, secret scrubbing, and `scope` persistence | `0` personal rows in public DB, `0` leaks (`PASS`) |
| **Suite C** | Style Compliance & V5.0 Anti-Slop (prose, Java `/* ... */`, `.docx`/`.xlsx`/Markdown structure, EN/ES separation, tech fences, style profile) | `13/13` (`55.0` pt EN/ES gap, tech `98.0`, voice match `100.0`, `PASS`) |
| **Suite D** | Compact `MCP_TOOLS`, TSV Progressive Disclosure + `seen_chunks` session cache | `MCP_TOOLS 972` tok, `66.5%` progressive (`169` vs `506`), `80.2%` seen cache (`103` vs `519`, `PASS`) |
| **Suite E** | 8-tool fail-closed MCP, zero ID collision, consolidator `--decay`, and hooks incl. `Stop` | `9/9` (`PASS`) |
| **Suite F** | Synthetic + repo `drift_scan`, atomic L5 guidance, utility clamp, `gc` dry-run, `watch` cycle | `6/6` (`7` scanned, `0` broken, L5 `96` tokens, `PASS`) |

### `v0.3.1` vs `v0.4.3` vs `v0.5.0` Comparison

| Metric | `v0.3.1` | `v0.4.3` | `v0.5.0` |
|---|---|---|---|
| Setup & Packaging | Manual JSON + script paths | `pip install .`, `mnemosine init`/`doctor` | `pip install .`, `mnemosine init`/`doctor` |
| Schema / Write TX | `user_version=2` (`DEFERRED`) | `user_version=3` + `idx_chunks_supersedes` | `user_version=3` + `idx_chunks_supersedes` |
| `MCP_TOOLS` est. tokens | `~1,452` | `952` (`-34.4%`) | `972` (`<= 1,000` budget, +`register`) |
| `search_memory` top-5 est. tokens | `636` | `506` (`-20.4%` vs `v0.3.1`) | `506` (`66.5%` prog TSV) |
| Anti-slop / Voice layer | Blacklist regex only | Blacklist regex only | Bilingual EN/ES `--detect`, registers, profiles, `--compare` |
| Repeated `search_memory` turn tokens | `565` (full re-send) | `103` (`80.2%` savings) | `103` (`80.2%` savings) |
| Latency with `record_usage=True` (Win NTFS) | n/a | `15.43 ms` | `15.83 ms` |
| Avg latency without usage (pure FTS5) | `3.96 ms` | `5.89 ms` Win NTFS | `5.40 ms` Win NTFS |
| Physical isolation leaks | `0` | `0` (`personal_in_public_db: 0`) | `0` (`personal_in_public_db: 0`) |
| Automated test count | Baseline CI suite | `125/125` (`0` `ResourceWarning`) | `191/191` (`0` `ResourceWarning`) |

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
