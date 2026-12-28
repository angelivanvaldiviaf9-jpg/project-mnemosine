# Security and Isolation

Security model, physical trust boundaries, and input/output hardening implemented in `project-mnemosine` (`v0.5.0`).

## Threat model

Project Mnemosine assumes:

1. **Untrusted recalled text:** Notes, inbox entries, or external pasted content indexed into SQLite may contain prompt-injection attempts, control characters, or spoofed metadata headers.
2. **Sensitive personal data:** Personal profiles, journals, and private context must never leak into public code/academic retrieval, telemetry, or SessionStart injections.
3. **Hostile local files and archives:** Documents passed to `validator.py` may be malformed, oversized zip bombs, or XML payloads containing entity expansion traps.
4. **Shared or untrusted network endpoints:** `consolidator.py` talks to an HTTP endpoint and must not follow unsafe redirects or transmit unscrubbed secrets.
5. **Destructive shell commands:** Agent hooks should intercept high-impact destructive operations before execution.

## Physical compartment isolation

Public compartments (`style`, `technical`, `academic`) and `personal` are separated at the filesystem and policy layers:

- **Separate SQLite files:** `db_path` stores only public compartments. `personal_db_path` stores only `personal`. `assert_distinct_db_paths()` rejects identical paths and hardlinks (`os.path.samefile`) across `config.py`, `engine.py`, and `doctor`. `stats` reports `personal_in_public_db` (expected `0`).
- **Default-closed policy gates:** Both `allow_personal_read` and `allow_personal_write` default to `false` in `config.py` and in `mnemosine init`.
- **Independent enforcement:**
  - `search_memory`, `search_index`, and `get_task_guidance` restrict `compartments` strictly to `["style", "technical", "academic"]`.
  - `query_personal_profile` requires `allow_personal_read` (config or `MNEMOSINE_ALLOW_PERSONAL_READ`). Denials are fail-closed and return an error without touching `personal_db_path`.
  - `get_details` blocks `priv:<hex>` UIDs and `include_personal=true` unless the personal read gate is open.
  - `save_fact` rejects `compartment="personal"` unless `allow_personal_write` is enabled.
- **No personal caching or leakage:**
  - `seen_chunks` cross-tool cache in `mcp_server.py` never stores `personal` / `priv:` chunks.
  - `mcp_telemetry.jsonl` sets `redacted_personal: true` on personal lookups and omits query content.
  - `session_start.py` skips the `personal` inbox and filters personal hints, `personal/` paths, and `priv:` UIDs when counting `consolidation_queue.jsonl`.
- **Strict compartment classification and link guards (`security.py`):** `is_personal_rel_path()` and `classify_compartment()` prioritize `personal`, Spanish `privado` aliases, nested prefixes, and `inbox_by_compartment.personal` (compiled and cached by immutable config signature). `is_link_or_junction()` blocks symlinks and Windows NTFS junctions escaping `memory_dir` or targeting `personal/` across `list_source_files()`, `doctor`, `build_style_profile()`, and `gc --prune-runtime-state`.
- **Fail-closed validator and queue boundaries:** `style_profile_path` and `custom_validator_rules_path` are rejected if they resolve inside `personal/`. `is_personal_queue_entry()` is shared by `consolidator.py` and `session_start.py` to strip personal hints from queue records.

## Text sanitization and secret scrubbing (`security.py`)

Before indexing, saving, queuing, or sending consolidation payloads:

- `strip_zero_width(text)`: removes zero-width, invisible formatting, and soft-hyphen (`U+00AD`) characters and normalizes to NFC so hidden delimiters cannot evade regex filters or spoof headings.
- `scrub_secrets(text)`: lazily compiles `_SECRET_PATTERNS` on first use via PEP 562 `__getattr__`, redacts API keys, tokens, and credential patterns, and returns `(scrubbed_text, count)` so callers record `secrets_redacted`.
- `normalize_text(text)`: normalizes Unicode and case consistently (with a pure-ASCII fast-path) across FTS5 indexing and anti-spoof checks.
- `_neutralize_meta_colons(text)`: prevents injected free text from forging structured metadata lines.
- `sanitize_free_text(...)`: combines zero-width removal, secret scrubbing, and header/metadata neutralization.

In `stop_session_capture.py`, secret scrubbing runs on up to `100,000` characters **before** slicing the captured user message to `450` characters so split secret prefixes cannot leak into `consolidation_queue.jsonl`.

## Network egress protection (`security.py`)

When `consolidator.py` calls an external or local LLM endpoint:

- `validate_endpoint_url(url, allow_insecure_remote=False)`: enforces HTTPS for non-loopback hosts unless `MNEMOSINE_ALLOW_INSECURE_HTTP` explicitly permits HTTP.
- `_SafeRedirectHandler` and `urlopen_safe(req, timeout=120)`: re-validate redirect targets before following them to block SSRF or protocol-downgrade redirects.
- Outbound payloads are scrubbed before transmission.

## Validator hardening (`validator.py` and `style_detect.py`)

`validator.py` treats `.docx`, `.pptx`, `.xlsx`, and other OOXML archives as untrusted inputs:

| Constant | Value | Purpose |
|---|---:|---|
| `MAX_ZIP_ENTRIES` | `500` | Rejects zip bombs with excessive entries |
| `MAX_ZIP_UNCOMPRESSED_BYTES` | `50 MiB` | Caps total cumulative uncompressed archive size |
| `MAX_XML_MEMBER_BYTES` | `10 MiB` | Caps individual XML member size |

`_assert_safe_xml_expat(raw, member_name)` uses Expat `ParserCreate()` handlers to reject `DOCTYPE` and entity declarations across UTF-8, UTF-16, and UTF-32 (with or without BOM), catching unsupported multi-byte encoding `ValueError` exceptions as `UNVERIFIABLE`. Cumulative decompression budgets are enforced across `.docx` (single-pass ZIP/XML open), `.pptx`, and `.xlsx` (including `xl/sharedStrings.xml` in `minimal` mode and backslash `.rels` path normalization). Custom JSON rules in `style_detect.py` (`<= 100` rules, `<= 256` chars) pass the static anti-ReDoS guard `_check_safe_regex()`, which rejects nested, optional, or adjacent overlapping unbounded quantifiers, backreferences, inline flag bypasses, and overlapping alternations. Unverifiable archives raise `UnverifiableFileError` rather than silently reporting `PASS`.

## Hook and runtime boundary safeguards

- **Bounded config discovery (`config.py`):** `_candidate_config_paths(cwd)` only inspects `cwd.parent` for known agent directories (`.agents`, `.claude`, `.opencode`, `.gemini`) and `cwd.parent.parent` for `<agent_dir>/hooks`. It never traverses arbitrary parent directories, preventing accidental inheritance of unrelated workspace configs.
- **Mass-purge guard (`engine.py`):** Automatic dirty-check sync refuses to delete more than `25%` of indexed files without explicit `--prune` / `prune=True`.
- **Destructive command guard (`templates/hooks/guard_destructive.py`):** Advisory `PreToolUse` hook requiring confirmation on verb-position destructive shell patterns (including flagless delete aliases, `git restore` while allowing `--staged`, `git branch -D`, and `git push --force`).
- **Write-check privacy (`templates/hooks/post_write_check.py`):** Skips logging personal paths and passes `cfg` into validator calls for fail-closed boundary checks.
- **Telemetry and lock isolation:** Runtime logs (`mcp_telemetry.jsonl`, `sessions.jsonl`, `consolidation_queue.jsonl`, `l5_state.json`) and lock files live under `<temp>/mnemosine_state*/` and `<temp>/mnemosine_locks/`, keeping them out of git working trees and cloud-synced workspace folders.
- **Shadow package rejection:** `session_start.py` verifies `mnemosine.__file__` belongs to `project-mnemosine` (contains sibling `config.py`) before importing it.

## Environment variables affecting security

| Variable | Effect |
|---|---|
| `MNEMOSINE_ALLOW_PERSONAL_READ` | Enables/disables personal DB read gate |
| `MNEMOSINE_ALLOW_PERSONAL_WRITE` | Enables/disables personal DB write gate |
| `MNEMOSINE_ALLOW_INSECURE_HTTP` | Allows non-HTTPS remote URLs in `consolidator.py` (off by default) |
| `MNEMOSINE_CONFIG` | Explicit path to `mnemosine.config.json` (highest priority after explicit API arg) |
| `MNEMOSINE_STATE_DIR` | Overrides `<temp>/mnemosine_state*/<hash>` runtime directory |
| `MNEMOSINE_NO_HOOK_STATE` | Set to `1` to disable hook state writes (used by isolated tests/dry checks) |
| `MNEMOSINE_NO_TELEMETRY` | Disables appending to `mcp_telemetry.jsonl` |
| `MNEMOSINE_VALIDATOR_PROFILE` | Overrides `validator_profile` (`none`, `minimal`, `academic`) |
| `MNEMOSINE_VALIDATOR_DETECT_IN_HOOKS` | Enables opt-in `--detect` anti-slop checks inside `post_write_check.py` |

## Operational checklist

1. Keep `allow_personal_read` and `allow_personal_write` set to `false` in shared repos and CI.
2. Run `mnemosine doctor` and confirm `personal_isolation: ... denied=True` and `personal_in_public_db: 0` in `mnemosine stats`.
3. Never commit `mnemosine.db`, `mnemosine_personal.db`, or runtime state files.
4. Keep `MNEMOSINE_ALLOW_INSECURE_HTTP` unset outside isolated local testing.
