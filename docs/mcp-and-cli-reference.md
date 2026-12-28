# MCP and CLI Reference

Complete contract reference for `mcp_server.py` (JSON-RPC stdio) and the `mnemosine` CLI (`v0.5.0`).

## MCP server (`mnemosine-mcp` / `python -m mnemosine.mcp_server`)

`MCP_TOOLS` stays within `972/1000` estimated tokens, and `mcp_server.main()` wraps its stdio request loop in `engine.readonly_conn_pool()` to reuse read-only SQLite connections safely across calls and close every handle on exit.

### Supported JSON-RPC methods

| Method | Behavior |
|---|---|
| `initialize` | Returns `serverInfo: {"name": "project-mnemosine", "version": "0.5.0"}` and capabilities |
| `ping` | Returns `{}` |
| `tools/list` | Returns the 8 tool definitions from `MCP_TOOLS` |
| `tools/call` | Executes the requested tool with schema validation and telemetry logging |

Batch JSON-RPC requests are supported; empty batches return `-32600`.

### Error codes

| Code | Meaning |
|---:|---|
| `-32700` | Parse error: invalid JSON |
| `-32600` | Invalid Request (non-object payload, non-string `method`, empty batch) |
| `-32601` | Method not found |
| `-32602` | Invalid params (`params` is not a JSON object) |
| `-32603` | Internal or configuration error |

### Tool catalog (`MCP_TOOLS`)

#### 1. `search_index` (step 1 of progressive retrieval)
Compact public-only FTS5 lookup returning 8-column TSV:
`id`, `uid`, `comp`, `score`, `ref`, `scope`, `head`, `preview`.

| Parameter | Type | Default | Required | Notes |
|---|---|---:|---|---|
| `query` | `string` | - | Yes | Search query |
| `compartments` | `string[]` | all public | No | Enum: `style`, `technical`, `academic` |
| `top_k` | `integer` | `8` | No | Max index rows |
| `include_history` | `boolean` | `false` | No | Include `historical` / `superseded` chunks |

Zero-width characters, control characters, and Unicode line breaks are sanitized so TSV rows cannot be split.

#### 2. `get_details` (step 2 of progressive retrieval)
Fetches lossless full chunk text by integer ID or `pub:`/`priv:` UID (up to 10 items).

| Parameter | Type | Default | Required | Notes |
|---|---|---:|---|---|
| `ids` | `(integer \| string)[]` | - | Yes | Up to 10 IDs/UIDs |
| `max_tokens` | `integer` | `2000` | No | Output token budget |
| `include_personal` | `boolean` | `false` | No | Requires personal read gate for `priv:` or personal IDs |

Public, non-truncated chunks returned by `get_details` warm the session's `seen_chunks` cache so subsequent `search_memory` calls can avoid repeating identical text.

#### 3. `search_memory`
Direct public FTS5 retrieval returning formatted chunks. Prefer `search_index` -> `get_details` for lower token usage.

| Parameter | Type | Default | Required | Notes |
|---|---|---:|---|---|
| `query` | `string` | - | Yes | Search query |
| `compartments` | `string[]` | all public | No | Enum: `style`, `technical`, `academic` |
| `top_k` | `integer` | `5` | No | Max chunks |
| `max_tokens` | `integer` | config/default | No | Output token budget |
| `include_history` | `boolean` | `false` | No | Include inactive chunks |
| `force_full` | `boolean` | `false` | No | Bypass `seen_chunks` deduplication |

Adjacent chunks sharing `(path, validity, compartment)` undergo lossless exact line-by-line overlap trimming.

#### 4. `get_task_guidance` (L5 active guidance)
Returns active DPO pairs, atomic antibodies, and optional register-aware public `style_rules` before drafting or coding, and records served item IDs into `l5_state.json` for feedback attribution by `stop_session_capture.py`.

| Parameter | Type | Default | Required | Notes |
|---|---|---:|---|---|
| `task` | `string` | - | Yes | Task description |
| `compartments` | `string[]` | all public | No | Enum: `style`, `technical`, `academic` |
| `register` | `string` | - | No | Enum: `academic`, `technical`, `informal`; adds matching public `style_rules` |
| `max_pairs` | `integer` | `3` | No | Max DPO pairs |
| `max_antibodies` | `integer` | `3` | No | Max atomic antibodies |
| `max_tokens` | `integer` | `700` | No | Output token budget |

#### 5. `query_personal_profile`
Queries the isolated `personal` SQLite database. Fails closed unless `allow_personal_read` is enabled.

| Parameter | Type | Default | Required | Notes |
|---|---|---:|---|---|
| `query` | `string` | - | Yes | Personal query |
| `top_k` | `integer` | `4` | No | Max chunks |
| `max_tokens` | `integer` | `1500` | No | Output token budget |

#### 6. `save_fact`
Appends a scrubbed fact, preference, decision, antibody, or quote to the compartment inbox and incrementally reindexes.

| Parameter | Type | Default | Required | Notes |
|---|---|---:|---|---|
| `compartment` | `string` | - | Yes | Enum: `style`, `technical`, `academic`, `personal` (`personal` requires write gate) |
| `project` | `string` | - | Yes | Project or topic tag |
| `type` | `string` | - | Yes | Enum: `fact`, `preference`, `decision`, `antibody`, `quote` |
| `content` | `string` | - | Yes | Content (scrubbed before write) |
| `rule` | `string` | - | No | Atomic antibody rule (`<= 400` chars) |
| `validity` | `string` | `active` | No | Enum: `active`, `historical`, `superseded`, `pending` |
| `scope` | `string` | `one_off` | No | Enum: `one_off`, `recurring`, `global_rule`, `contextual_exception` |
| `supersedes` | `string` | - | No | Target UID/ID/label to supersede |

#### 7. `log_dpo_pair`
Appends a scrubbed `[rejected -> approved]` preference pair to `dpo_dataset_path`.

| Parameter | Type | Default | Required | Notes |
|---|---|---:|---|---|
| `prompt` | `string` | - | Yes | Scenario prompt |
| `rejected` | `string` | - | Yes | Rejected behavior |
| `chosen` | `string` | - | Yes | Approved behavior |
| `category` | `string` | `style` | No | Enum: `style`, `technical`, `academic` |

#### 8. `save_episode`
Writes a 5-field technical Episodic Card to `episodes_path` and incrementally reindexes.

| Parameter | Type | Default | Required | Notes |
|---|---|---:|---|---|
| `title` | `string` | - | Yes | Short milestone title |
| `problem` | `string` | - | Yes | Problem statement |
| `discarded` | `string` | - | Yes | Discarded options and why |
| `decision` | `string` | - | Yes | Final technical decision |
| `evidence` | `string` | - | Yes | Verification output or metrics |
| `status` | `string` | `active` | No | Enum: `active`, `historical`, `superseded` |

### Telemetry format (`mcp_telemetry.jsonl`)

Each tool call appends one JSON line with: `ts`, `session_id`, `tool`, `hits`, `zero_hit`, `tokens_est`, `seen_cache_hits`, `writes`, `latency_ms`, `is_error`, and `redacted_personal`. Denied personal-gate calls appear with `is_error: true`, `latency_ms` near `0`, and `redacted_personal: true`.

---

## CLI reference (`mnemosine` / `python -m mnemosine`)

### Top-level commands

```text
mnemosine [--version] <command> [args...]
```

| Command | Handler | Purpose |
|---|---|---|
| `init` | `cli.py` | Scaffold `.mnemosine/` config and compartment directories (`--dir`, `--update-gitignore`, `--force`) |
| `doctor` | `cli.py` / `maintenance.py` | Run 11 health checks (Python, FTS5, package, config, temp WAL+FTS5, personal isolation, MCP ping, DB/FTS5 parity, `MCP_TOOLS <= 1000` token budget, symlink/junction isolation, hook latency and runtime state) plus ASCII summary table |
| `gc` | `maintenance.py` | Non-destructive maintenance: `FTS5 optimize`, WAL truncate, `VACUUM`, stale low-utility L5 archival, exact prefix-filtered Jaccard near-duplicate report, and `--prune-runtime-state` (`--dry-run` supported) |
| `watch` | `maintenance.py` | Zero-dependency incremental polling watcher (`--interval`, `--max-cycles`, fail-closed `--personal`) |
| `index` | `engine.py` | Index `memory_dir` into public and personal SQLite FTS5 databases |
| `search` | `engine.py` | Search memory across allowed compartments |
| `search-index` | `engine.py` | Step 1 progressive compact index lookup |
| `details` | `engine.py` | Step 2 fetch full chunk text by IDs or UIDs |
| `guidance` | `engine.py` | Active L5 DPO pairs, atomic antibodies, and optional `--register {academic,technical,informal}` style rules |
| `save` | `engine.py` | Save a scrubbed fact or antibody to its compartment inbox and reindex |
| `episode` | `engine.py` | Record a 5-field technical Episodic Card |
| `drift` | `engine.py` | Scan active public notes for broken workspace path references |
| `stats` | `engine.py` | Report DB counts, `personal_in_public_db`, MCP telemetry, and hook session metrics |
| `validate` | `validator.py` / `style_detect.py` | Validate `.md`/`.rmd`/`.tex`, `.docx`, `.pptx`, `.xlsx`, and `.java` deliverables (`--detect`, `--explain`, `--register`, `--lang`, `--min-score`, `--build-style-profile`, `--style-profile`, `--custom-rules`, `--compare`, `--max-hints`) |
| `consolidate` | `consolidator.py` | Distill staging/queue entries, promote recurring rules to L5 (`--promote`), or apply decay (`--decay`, `--days`, `--dry-run`) |

`cli.py` hoists `--config <path>` automatically if passed after an engine subcommand. Expected runtime errors (`PermissionError`, `JSONDecodeError`, `ValueError`, `sqlite3.Error`, `OSError`) print one-line diagnostics and exit with code `2`.

### Common examples

```bash
# Diagnostics, maintenance, and metrics
mnemosine doctor
mnemosine gc --dry-run --prune-runtime-state
mnemosine watch --interval 2.0
mnemosine stats
mnemosine drift

# Validate prose rhythm and explain penalties
mnemosine validate draft.md --detect --explain --register academic

# Progressive retrieval
mnemosine search-index "sqlite wal backup"
mnemosine details pub:bc48475cfcc8d3da

# Record an episodic card (status must be active, historical, or superseded)
mnemosine episode \
  --title "Fix hook config discovery" \
  --problem "Hooks launched from .agents/ fell back to default store." \
  --discarded "Unbounded parent traversal weakens config scoping." \
  --decision "Resolve parent config only for known agent dirs and hooks/." \
  --evidence "127/127 tests OK; session_start resolves canonical runtime dir." \
  --status active

# Preview decay without modifying files
mnemosine consolidate --decay --days 60 --dry-run
```

See [architecture.md](architecture.md) for schema and runtime layout details, [security-and-isolation.md](security-and-isolation.md) for trust boundaries, and [configuration.md](configuration.md) for config keys.
