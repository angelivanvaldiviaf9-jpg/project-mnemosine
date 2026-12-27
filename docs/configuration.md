# Configuration reference

Project Mnemosine is configured by a single JSON file plus a small set of
environment variables. Everything below is enforced by `src/mnemosine/config.py`
unless noted otherwise.

## Where the config is loaded from

Resolution order (first match wins):

1. `--config <path>` on the command line;
2. `MNEMOSINE_CONFIG=<path>`;
3. `./mnemosine.config.json`;
4. `./.mnemosine/mnemosine.config.json`;
5. `<repo>/mnemosine.config.json` (development checkouts only);
6. built-in `DEFAULT_CONFIG` (memory under `.mnemosine/`, no personal access).

`mnemosine.config.example.json` is **not** part of this chain: it points at the
demo `examples/` store and is only used when you pass it explicitly
(`mnemosine index --config mnemosine.config.example.json`, `benchmark.py`).
Run `mnemosine doctor` to see which file was actually loaded
(`source=` in the `config_load` check).

`workspace_root` is resolved relative to the directory containing the config
file (the "config base"). All other relative paths below (`memory_dir`,
`db_path`, `personal_db_path`, inboxes, `antibodies_path`, `dpo_dataset_path`,
`episodes_path`, and `tasks_path`) are resolved relative to the resolved
`workspace_root`.

## Config keys

| Key | Default | Meaning |
|---|---|---|
| `workspace_root` | `.` | Root used to compute workspace-relative paths stored in the index and reported by `search`/`drift`. |
| `memory_dir` | `.mnemosine/memory` | Directory scanned for `.md`/`.jsonl`/`.txt` sources. Files outside the configured compartment directories are ignored. |
| `db_path` | `.mnemosine/mnemosine.db` | Public SQLite DB (`style`, `technical`, `academic`). |
| `personal_db_path` | `<db_path stem>_personal.db` | Physically isolated DB for the `personal` compartment. |
| `tasks_path` | `tasks.md` | Task file scanned by the `SessionStart` hook for open `[HIGH]` items. |
| `inbox_path` | `<memory_dir>/technical/inbox.md` | Legacy single-inbox setting; prefer `inbox_by_compartment`. |
| `inbox_by_compartment` | `<memory_dir>/<comp>/inbox.md` per compartment | Staging inbox per compartment; must resolve inside `memory_dir` or writes are rejected. |
| `antibodies_path` | `<memory_dir>/technical/antibodies.md` | Atomic `ANT-*` registry (one chunk per row). |
| `dpo_dataset_path` | `<memory_dir>/technical/dpo_dataset.jsonl` | Append-only `[rejected -> approved]` pairs. |
| `episodes_path` | `<memory_dir>/technical/episodes.md` | 5-field episodic cards. |
| `compartments` | `{"style": ["style/"], "academic": ["academic/"], "personal": ["personal/"], "technical": ["technical/"]}` | Directory/file map used by `classify_compartment()`. Personal detection always wins. |
| `validator_profile` | `academic` (`minimal` after `mnemosine init`) | `none` skips validation, `minimal` checks OOXML/ZIP safety only, `academic` adds the prose/`.docx`/`.pptx`/`.java` rules. |
| `validator_detect_in_hooks` | `false` | Opt-in anti-slop `--detect` scoring in `post_write_check.py` (only active under `academic` for non-Java deliverables). |
| `validator_min_score` | `70.0` | Minimum `0-100` detect score enforced by hooks when `validator_detect_in_hooks` is `true`. |
| `validator_register` | `auto` | Register preset for hook detection (`auto`, `academic`, `technical`, `informal`). |
| `validator_lang` | `auto` | Language preset for hook detection (`auto`, `en`, `es`). |
| `style_profile_path` | `""` (disabled) | Optional statistical voice baseline JSON path (resolved relative to `workspace_root`; rejected fail-closed if inside `personal/`). |
| `custom_validator_rules_path` | `""` (disabled) | Optional JSON file with ReDoS-guarded `hard_rules` and `slop_tics`. |
| `use_embeddings` | `false` | Enables optional vector scoring through the embedding endpoint. FTS5 remains the default. |
| `allow_personal_read` | `false` | Gate for reading the isolated personal DB (MCP + library). |
| `allow_personal_write` | `false` | Gate for writing into the personal inbox. |
| `ollama_url` | `http://127.0.0.1:11434` | Embedding endpoint. HTTPS anywhere; plain HTTP only on loopback unless explicitly opted in. |
| `embed_model` | `nomic-embed-text:latest` | Embedding model name sent to the endpoint. |
| `consolidator_model` | `qwen2.5:7b` | Model name for the legacy Ollama consolidator path (`--legacy-ollama`). |
| `sqlite_synchronous` | `FULL` | SQLite `PRAGMA synchronous` (`OFF`/`NORMAL`/`FULL`/`EXTRA`). Lower = faster, less crash-safe. |
| `dirty_check_cooldown_sec` | `5.0` | Minimum seconds between mtime/size dirty-checks on hot reads (`>= 0`). |
| `consolidation_queue_threshold` | `8` | Pending queue items at which the `SessionStart` hook prints the `--batch-queue` reminder. |
| `drift_extra_roots` | `[]` | Extra repository roots (resolved relative to `workspace_root`) checked by `drift_scan` for cross-repo path references. |
| `retrieval_log_path` | `""` (disabled) | Optional JSONL append log of retrieval events (tool, query length, result ids, latency; never the query text). |

## Environment variables

| Variable | Effect |
|---|---|
| `MNEMOSINE_CONFIG` | Config file path (see resolution order). |
| `MNEMOSINE_STATE_DIR` | Overrides the runtime state directory (queue, L5 state, sessions, telemetry). |
| `MNEMOSINE_VALIDATOR_PROFILE` | Overrides `validator_profile`. |
| `MNEMOSINE_VALIDATOR_DETECT_IN_HOOKS` | Overrides `validator_detect_in_hooks` (`1`/`true`/`yes`/`on`). |
| `MNEMOSINE_USE_EMBEDDINGS` | Overrides `use_embeddings` (`1`/`true`/`yes`/`on`). |
| `MNEMOSINE_ALLOW_PERSONAL_READ` | Overrides `allow_personal_read`. |
| `MNEMOSINE_ALLOW_PERSONAL_WRITE` | Overrides `allow_personal_write`. |
| `MNEMOSINE_QUEUE_THRESHOLD` | Overrides `consolidation_queue_threshold` (minimum 1). |
| `MNEMOSINE_RETRIEVAL_LOG` | Overrides `retrieval_log_path`. |
| `MNEMOSINE_ALLOW_INSECURE_HTTP` | Permits plain-HTTP endpoints on non-loopback hosts (off by default). |
| `MNEMOSINE_CONSOLIDATOR_API_URL` | OpenAI-compatible HTTPS endpoint for cloud consolidation. |
| `MNEMOSINE_CONSOLIDATOR_API_KEY` | Optional Bearer token sent to the cloud consolidation endpoint. |
| `MNEMOSINE_CONSOLIDATOR_MODEL` | Model name for that endpoint. |
| `MNEMOSINE_NO_TELEMETRY` | `1` disables MCP telemetry writes. |
| `MNEMOSINE_NO_HOOK_STATE` | `1` disables L5 state files (hooks stop recording/consuming guidance). |
| `MNEMOSINE_HOOK_LOG` | Overrides the `PostToolUse` validator log path. |

## Runtime state directory

`resolve_runtime_dir()` places hook/MCP state under the OS temporary directory,
namespaced by user id and a hash of the DB path:

```
<tmp>/mnemosine_state_<uid>/<db-hash>/
    consolidation_queue.jsonl
    sessions.jsonl
    l5_state.json
    mcp_telemetry.jsonl
```

That means the queue is **not durable across reboots or tmp cleanup**. Set
`MNEMOSINE_STATE_DIR` (for example `~/.local/state/mnemosine`) if queued
corrections must survive restarts.

## Security-relevant behaviour

- **Secret scrubbing** runs on every write path. Zero-width characters are always
  removed, even when no secret pattern matches.
- **Compartment isolation**: `personal` lives in its own SQLite file. MCP tools
  never open it unless `MNEMOSINE_ALLOW_PERSONAL_READ` / `--allow-personal-read`
  is enabled.
- **Chunk handles**: `pub:<hex>` / `priv:<hex>` UIDs are unambiguous. Bare integer
  ids resolve against the public DB first; a bare id only reaches the personal DB
  when no public chunk holds that id *and* personal reads are enabled (a warning
  is printed). Prefer UIDs.
- **Write destinations** must resolve (after symlink resolution) inside
  `memory_dir` *and* classify to the expected compartment, otherwise the write is
  rejected before touching disk.
- **`supersedes` blast radius**: explicit targets are the escape hatch, fuzzy
  text matches are the risk. A free-text `supersedes:` value is capped at 8
  matched chunks per memory line (3 for consolidator-generated lines); when it
  would exceed the cap the fuzzy matches are dropped and reported on stderr,
  never silently applied. Explicit `pub:`/`priv:` UIDs and `id:` numbers are
  always honored (up to 64 per line) and are not subject to that cap, so
  "retire exactly these" keeps working. A caller-supplied `max_affected`
  (consolidator output, `--strict-supersedes`) still bounds the combined set and
  aborts the whole line instead of applying part of it. Reference lists are
  stored whole-token up to 1024 characters; the last complete token is kept, so
  a long list never degrades into a truncated UID that matches nothing.
- **`templates/hooks/guard_destructive.py` is advisory**, not a sandbox: it is a
  denylist over shell command text and can be bypassed by obfuscation. Treat it as
  a speed bump that prompts for confirmation on the common destructive patterns.

## Performance notes

- `connect_db()` verifies the schema with `PRAGMA user_version`, column, meta,
  and `idx_chunks_supersedes` partial-index checks, so the DDL/migration script
  only runs when the schema is stale (and upgrades existing `user_version=3`
  databases automatically). `verify=True` additionally runs
  `PRAGMA quick_check(1)`, which scales with DB size (~50 ms per 36 MB);
  hot-path maintenance opens with `verify=False`, and corruption is still
  caught lazily and quarantined.
- Retrieval records `access_count` via a lightweight direct SQLite connection
  (`busy_timeout=5000`, `PRAGMA synchronous=NORMAL` only when `journal_mode` is
  `wal`, `FULL` on rollback-journal DBs, skipping 0-byte files) with one tiny
  `BEGIN IMMEDIATE` write per search (~15 ms avg with usage tracking on Windows
  NTFS, down from ~205 ms). On read-only media this fails soft with a one-line
  warning.
- `_search_conn()` runs a single FTS5 `JOIN`, reuses precomputed `text_norm`,
  and skips `embedding` when vectors are disabled. `search_index()` uses a
  `preview_only` SQL projection (`CASE WHEN text_norm = '' THEN text ELSE substr(text, 1, 240) END`)
  to avoid loading large chunk bodies while preserving score parity.

## Lifecycle hooks

`templates/hooks/hooks.example.json` shows the event → command mapping
(`SessionStart`, `PreToolUse`, `PostToolUse`, `Stop`) in the `{"hooks": {...}}`
shape used by Claude Code style settings files. Antigravity/OpenCode style configs
may need the same mapping nested differently; merge the commands into your
harness settings rather than copying the file verbatim, and verify with a dry run
(`echo '{}' | python templates/hooks/session_start.py`).
