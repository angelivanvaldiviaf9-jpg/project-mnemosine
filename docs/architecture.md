# Architecture

Technical architecture of `project-mnemosine` (`v0.5.0`): pure Python 3.10+ stdlib, SQLite FTS5 indexing, physically isolated personal storage, bilingual anti-slop analysis, and zero-GPU runtime operation.

## Design principles

- **Plain-text source of truth:** Markdown and JSONL files under `memory_dir` own the durable state. SQLite databases (`mnemosine.db` and `mnemosine_personal.db`) are regenerable search indexes.
- **Physical isolation:** Public compartments (`style`, `technical`, `academic`) and `personal` live in separate SQLite files with separate read/write policy gates.
- **Progressive disclosure:** Agents inspect a compact TSV index (`search_index`) before requesting lossless bodies (`get_details`), minimizing token spend.
- **Bounded runtime state:** Telemetry, hook logs, L5 state, and the consolidation queue live outside the workspace under `<temp>/mnemosine_state/<sha256(db_path)[:16]>/` (or `MNEMOSINE_STATE_DIR`).
- **Stdlib only:** No third-party runtime packages are required. Optional local embeddings are disabled by default (`use_embeddings: false`).

## Five-layer memory model

| Layer | Purpose | Backing files and runtime state |
|---|---|---|
| **L1** | Compact session startup summary | `tasks_path`, public staging inboxes, `consolidation_queue.jsonl` (injected by `session_start.py`) |
| **L2** | Progressive retrieval index | `chunks` + `chunks_fts` (SQLite FTS5, `user_version = 3`), accessed via `search_index` -> `get_details` or `search_memory` |
| **L3** | Structured durable records | Compartment notes, staging inboxes, 5-field Episodic Cards (`episodes_path`) |
| **L4** | Distillation and lifecycle | `consolidator.py` (`--batch-queue`, `--promote`, `--decay`, `supersedes` chain) and `maintenance.py` (`mnemosine gc` compaction/L5 archival/dedup report, `mnemosine watch` incremental polling) |
| **L5** | Active feedback and guidance | `get_task_guidance` (DPO pairs + atomic antibodies + optional `register` `style_rules` from public `style/`), `l5_state.json`, `stop_session_capture.py` utility updates |

## System flow

```mermaid
flowchart LR
    Agent["AI Agent / Harness"] -->|"JSON-RPC stdio"| MCP["mcp_server.py"]
    Agent -->|"Shell"| CLI["cli.py"]
    Agent -->|"Lifecycle events"| Hooks["templates/hooks/*.py"]

    MCP --> Engine["engine.py"]
    CLI --> Engine
    CLI --> Val["validator.py"]
    CLI --> Maint["maintenance.py"]
    CLI --> Cons["consolidator.py"]
    Val --> Style["style_detect.py"]
    Maint --> Engine
    Hooks --> Sec["security.py"]
    Hooks --> Val

    Engine --> Sec
    Engine --> FSIO["fsio.py"]
    Engine --> PubDB["mnemosine.db (public)"]
    Engine --> PrivDB["mnemosine_personal.db (isolated)"]
    Engine --> MemDir["memory_dir (Markdown / JSONL)"]
    Engine --> State["<temp>/mnemosine_state/<hash>/"]
    Cons --> MemDir
    Cons --> PubDB
```

## Module map (`src/mnemosine/`)

| Module | LOC | Responsibility |
|---|---:|---|
| `config.py` | 345 | Config discovery (`_candidate_config_paths`), path resolution, `assert_distinct_db_paths`, env overrides, defaults |
| `engine.py` | 3544 | SQLite schema (`_SCHEMA_VERSION = 3`), chunking, FTS5 indexing, `os.scandir` dirty-check sync, opt-in `ReadOnlyConnPool`, retrieval, L5 feedback, stats, drift scan |
| `mcp_server.py` | 839 | JSON-RPC stdio MCP server, `MCP_TOOLS` (`972/1000` est. tokens), `readonly_conn_pool()` in `main()`, TSV formatting, lossless overlap trimming, cross-tool `seen_chunks`, telemetry |
| `consolidator.py` | 1404 | Optional HTTP consolidation, `--batch-queue`, `--promote` to L5 (`0.85` utility), `--decay`, `supersedes` handling |
| `validator.py` | 1131 | File quality and safety checks (`.docx` single-pass, `.pptx`, `.xlsx`, Markdown/LaTeX, `.java`, custom rules, OOXML zip/Expat guards) |
| `style_detect.py` | 932 | Bilingual EN/ES anti-slop analyzer, burstiness, O(N) MATTR, registers, voice profiles, anti-ReDoS guard, `--explain` |
| `benchmark.py` | 918 | Synthetic and regression benchmark harness (Suites A-F: Recall@5, MRR, anti-slop, token budget, maintenance, WAL-safe latency) |
| `security.py` | 480 | Zero-width NFC stripping, lazy `urllib` and `_SECRET_PATTERNS`, cached compiled compartment rules, NTFS junction checks, safe HTTP redirects |
| `cli.py` | 432 | Unified `mnemosine` entrypoint delegating to `init`, `doctor`, `gc`, `watch`, `validate`, `consolidate`, and `engine` commands |
| `maintenance.py` | 384 | Non-destructive `gc` (exact prefix-filter Jaccard dedup, `FTS5 optimize`, `VACUUM`), polling `watch`, and 11-check `doctor` probes |
| `fsio.py` | 189 | Cross-process file locks, atomic writes (`fsync` + retry replace), locked appends, quarantine helper |
| `__init__.py` / `__main__.py` | 6 | Package version (`0.5.0`) and `python -m mnemosine` entrypoint |

## SQLite schema (`user_version = 3`)

Each database (`mnemosine.db` and `mnemosine_personal.db`) shares the same schema, verified cheaply via `_schema_is_current(conn)` on hot paths:

- **`meta(key, value)`**: stores `chunker_version` and `scrub_version` to force reindexing when chunking or scrubbing semantics change.
- **`files`**: `path`, `compartment`, `sha256`, `mtime`, `mtime_ns`, `size`, `doc_date`, `validity`.
- **`chunks`**: `id`, `chunk_uid`, `path`, `compartment`, `heading`, `line_start`, `line_end`, `doc_date`, `validity`, `scope`, `access_count`, `last_accessed`, `utility`, `supersedes`, `created_at`, `source`, `text`, `text_norm`, `embedding`.
- **`chunks_fts`**: FTS5 virtual table (`content='chunks'`, `content_rowid='id'`) indexing `text_norm` and `heading`, kept synchronized by triggers `chunks_ai`, `chunks_ad`, and `chunks_au` (`AFTER UPDATE OF text_norm, heading`).
- **Indexes**:
  - `idx_chunks_comp` on `chunks(compartment)`
  - `idx_chunks_path` on `chunks(path)`
  - `idx_chunks_uid` on `chunks(chunk_uid)`
  - `idx_chunks_supersedes` partial index on `chunks(supersedes) WHERE supersedes != ''`

### Chunk identity (`chunk_uid`)

Every chunk gets a deterministic prefixed identifier:

- `pub:<16-hex>` (or `pub:<16-hex>:<occ>` for duplicates within the same store) for public compartments.
- `priv:<16-hex>` (or `priv:<16-hex>:<occ>`) for `personal`.

Because the prefix encodes trust scope, `get_details` can reject `priv:` lookups immediately when personal read access is disabled without probing the isolated database.

## Reliability and concurrency

- **Locking and atomic writes (`fsio.py`):** Lock files live outside the workspace in `<temp>/mnemosine_locks/`. Writers use temp files, directory `fsync` (POSIX), and retry-wrapped replace (`_replace_with_retry`) to handle Windows file locks.
- **Corruption and empty-DB recovery:** `connect_db()` runs `PRAGMA quick_check(1)` when `verify=True`. Empty files or databases failing with corruption markers (`not a database`, `malformed`, `corrupt`, `quick_check failed`, `empty sqlite database`) are quarantined with `fsio.quarantine_file()` and rebuilt cleanly.
- **Hot-path open:** Usage counters and L5 bumps pass `verify=False` and rely on `_schema_is_current(conn)` plus lazy `sqlite3.DatabaseError` handling to avoid `quick_check` overhead on every MCP call.
- **Dirty-check cooldown:** Queries call incremental sync gated by `dirty_check_cooldown_sec` (default `5.0`, validated `>= 0`).
- **Mass-purge guard:** Dirty-check sync refuses to purge more than `25%` of indexed files automatically; callers must pass `--prune` / `prune=True` explicitly.

## Runtime state layout

```text
<temp>/mnemosine_state/<sha256(resolved_db_path)[:16]>/
  mcp_telemetry.jsonl        # Rotated MCP call metrics (redacts personal queries)
  l5_state.json              # Last chunk IDs served by get_task_guidance
  sessions.jsonl             # Hook Stop summaries (signal_queued, l5_adjustments, sync count)
  consolidation_queue.jsonl  # Deduplicated user correction signals pending review
  runtime_meta.json          # db_path binding used by gc --prune-runtime-state to keep active dirs
```

On POSIX hosts, the base directory is suffixed with `os.getuid()` (`mnemosine_state_<uid>`). On Windows, it is `mnemosine_state`. Setting `MNEMOSINE_STATE_DIR` overrides the location directly.

## Configuration discovery (`v0.4.4+`)

When neither an explicit `config_path` nor `MNEMOSINE_CONFIG` is supplied, `_candidate_config_paths(cwd)` checks:

1. `cwd/mnemosine.config.json` and `cwd/.mnemosine/mnemosine.config.json`
2. If `cwd.name` is `.agents`, `.claude`, `.opencode`, or `.gemini`: `cwd.parent/mnemosine.config.json` and `cwd.parent/.mnemosine/mnemosine.config.json`
3. If `cwd.name` is `hooks` and `cwd.parent.name` is one of those four agent directories: `cwd.parent.parent/mnemosine.config.json` and `cwd.parent.parent/.mnemosine/mnemosine.config.json`
4. `REPO_ROOT/mnemosine.config.json`

Arbitrary subdirectories never walk up parent trees. This prevents split-brain state when agent harnesses launch hooks with `cwd` inside `.agents/` or `.agents/hooks/` while keeping configuration scoping tight.

See [configuration.md](configuration.md) for all configuration keys, [mcp-and-cli-reference.md](mcp-and-cli-reference.md) for the MCP/CLI contracts, and [security-and-isolation.md](security-and-isolation.md) for trust boundaries.
