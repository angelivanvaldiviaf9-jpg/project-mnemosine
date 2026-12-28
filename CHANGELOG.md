# Changelog

All notable changes to Project Mnemosine are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
semantic versioning.

## [Unreleased]

## [0.5.0] - 2026-12-27

### Added

- Bilingual (EN/ES) deterministic anti-slop and stylometry engine in
  `src/mnemosine/style_detect.py` (zero external dependencies): strips
  zero-width characters, skips YAML frontmatter, fenced code blocks, HTML
  comments, Markdown table separators, headers/footers, TOC dot lines, inline
  code spans, and URLs; protects abbreviations/versions in sentence splitting;
  measures sentence burstiness CV, paragraph CV/monotony, repeated openers,
  O(N) MATTR lexical diversity, forced triads, stacked hedging, serial symmetry,
  repeated connectors, and repeated content trigrams.
- Register presets (`academic`, `technical`, `informal`, `auto`) and language
  detection (`auto`, `en`, `es`, `mixed`) returning composite `0-100` scores
  (`NATURAL`, `REVIEW_RHYTHM`, `AI_TEMPLATE`, or `INSUFFICIENT_TEXT`).
- Statistical voice baselines (`--build-style-profile`, `--out`,
  `--style-profile`) storing raw-text-free metrics with strict `personal/`
  isolation (including symlink and renamed compartment directory checks).
- Custom JSON rules (`--custom-rules`) supporting `hard_rules` and `slop_tics`
  with caps (`<= 100` rules, `<= 256` chars), `ignore_case`, finite weights, and
  a static anti-ReDoS guard (nested/consecutive quantifiers, backreferences,
  empty or prefix-overlapping alternations).
- Structural OOXML checks under `validator_profile: "academic"`:
  `docx_fake_toc`, `docx_callout_overuse`, and `pptx_language_mismatch`.
- Revision comparator (`--compare BEFORE AFTER`) with exit code `1` on
  regression or failed `after` validation, plus `--max-hints` compact output.
- Optional config keys `validator_detect_in_hooks` (default `false`),
  `validator_min_score` (`70.0`), `validator_register` (`"auto"`),
  `validator_lang` (`"auto"`), `style_profile_path` (fail-closed if inside
  `personal/`), and `custom_validator_rules_path`; env var
  `MNEMOSINE_VALIDATOR_DETECT_IN_HOOKS`.
- Register-aware L5 guidance (`get_task_guidance(..., register=...)` in engine,
  `--register` CLI flag, and optional `register` enum on MCP tool
  `get_task_guidance`, keeping `MCP_TOOLS` at `972` est. tokens <= `1000`).
- Opt-in anti-slop mode in `post_write_check.py`: warns without L5 penalty on
  `REVIEW_RHYTHM`, fails and updates public L5 utility on `AI_TEMPLATE` /
  below `validator_min_score`, and applies `custom_validator_rules_path`
  `hard_rules` when `profile == "academic"`.
- Calibration corpus (`36` bilingual documents covering academic EN/ES, slop
  EN/ES, heavy tech reports with code/tables/logs, technical Spanglish, and
  short 35-65 word summaries; `59.9` pt mean gap, `47.9` pt min gap), hostile
  adversarial suites, and Suite C/F checks in `benchmark.py`.
- `--explain` flag in `style_detect.py` and `validator.py` printing the 4 score
  component breakdowns, shortest/longest sentence extremes, and the exact
  offending sentence + estimated points lost per penalty.
- Structural `.xlsx` validator (`xlsx_empty_sheet`, `xlsx_formula_error` with
  `Sheet!Cell` location, safe XML/ZIP checks) and Markdown/LaTeX markup checks
  (`markup_unclosed_fence`, `markup_unclosed_math`, `markup_broken_link`,
  `latex_orphan_ref`, `latex_unclosed_env`); `.xlsx` and `.tex` added to
  `post_write_check.py`.
- Non-destructive `mnemosine gc` subcommand (`FTS5 optimize`,
  `wal_checkpoint(TRUNCATE)`, `VACUUM`, `historical` archival of stale
  low-utility L5 entries, Jaccard near-duplicate `supersedes` report, and
  `--prune-runtime-state` for orphaned temp dirs).
- Zero-dependency `mnemosine watch` polling watcher reusing incremental
  dirty-checking (`--interval`, `--max-cycles`, fail-closed `--personal`).
- Extended `mnemosine doctor` from `7` to `11` checks (`db_health_and_fts5`,
  `mcp_tools_budget`, `memory_symlink_isolation`,
  `hook_latency_and_runtime_state`) with an ASCII health summary table.
- Optional `drift_extra_roots` config key for resolving cross-repo paths plus
  1st-level mentioned subproject resolution in `drift_scan` (`papelera/` and
  `__pycache__/` skipped).
- Technical reference guides `docs/architecture.md`,
  `docs/mcp-and-cli-reference.md`, and `docs/security-and-isolation.md` updated
  to `v0.5.0` and included in repository Markdown validation checks.

### Changed

- Applied 7 profiled performance optimizations across core retrieval, discovery,
  maintenance, and validation (plus `7` regression/isolation tests in
  `tests/test_v050_optimizations.py`, bringing the suite to `191` tests):
  - `os.scandir` recursive discovery reusing `DirEntry.stat()` without
    `resolve()` on regular files plus `lru_cache(64)` compiled compartment rules
    and fast-path `_normalize_rel_mem_path` (`80x classify_compartment`:
    `80.09 -> 2.41 ms`; `list_source_files`: `285.63 -> 13.49 ms`; cold
    dirty-check: `295.32 -> 18.84 ms` on Windows OneDrive NTFS).
  - Lazy `urllib` imports and lazy compilation of `_SECRET_PATTERNS` in
    `security.py` via PEP 562 `__getattr__` (`import mnemosine.security`:
    `271.87 -> 113.93 ms`; `session_start.py` cold: `322.04 -> 220.98 ms`).
  - Single-pass `.docx` ZIP/XML parsing sharing `word/document.xml` between
    block extraction and structural checks (`150`-paragraph `.docx`:
    `87.55/98.76 -> 60.54/68.20 ms`).
  - Exact rare-token Jaccard prefix-filtering in `maintenance.py`
    `_find_near_duplicates()`, removing the 400-chunk cap per compartment
    (`run_gc(dry_run=True)`: `189.68 -> 107.33 ms`).
  - Pure-ASCII fast-paths plus bounded `lru_cache(4096)` in
    `style_detect._norm_basic` and `security.normalize_text` (`CHANGELOG.md`
    validate+detect: `49.95 -> 44.98 ms`).
  - Cached token regexes (`lru_cache(2048)`), substring pre-filter, and opt-in
    `ReadOnlyConnPool` (`contextvars`, active in `mcp_server.main()`,
    invalidated before writes/`VACUUM`/quarantine; warm search:
    `15.06 -> 11.45 ms` unpooled, `6.62 ms` pooled).

### Fixed

- `resolve_runtime_dir()` keeps state inside temporary run roots when
  `db_path` lives under OS temp (eliminating leaked `%TEMP%\mnemosine_state`
  folders from tests/benchmarks) and writes `runtime_meta.json` for safe GC.
- `mnemosine doctor` probes MCP with `record_telemetry=False` so synthetic
  isolation denials no longer pollute `mcp_telemetry.jsonl`.
- `_sync_dirty_files_if_needed()` skips `_apply_supersedes` when only `mtime`
  changed without SHA-256 content changes, short-circuits `PRAGMA table_info`
  when `user_version >= 3`, and `_record_usage()` deduplicates chunk IDs.
- ReDoS alternation guard now tracks exact group start indices (including
  non-capturing `(?:...)`) so patterns like `(|foo)+` and `(a|aa)+` are always
  rejected.
- `maintenance.py` skips symlink children during temp state pruning and probes
  renamed `personal/` directory targets in `check_memory_symlinks()`.
- `repeated_opener` reports the first sentence snippet of the run instead of
  the sentence that broke the run.
- `load_style_profile` rejects non-finite or boolean values inside `mattr` and
  `punct_per_100w`.
- Two-pass adversarial security and robustness audit (36 real bugs fixed
  across Pass 1, Pass 2, and review, plus 22 regression tests):
  - OOXML/XML safety: replaced byte/string DTD scan with Expat
    `ParserCreate()` handlers (closing UTF-16BE without BOM bypass), caught
    Expat `ValueError` for unsupported multi-byte encodings as `UNVERIFIABLE`,
    enforced cumulative ZIP decompression budgets (including
    `_analyze_docx_structure` and `validate_xlsx`), propagated
    `UnverifiableFileError` in `_load_slide_inheritance`, rejected leading `/`
    or `..` before `normpath`, removed dead XML scan helpers, checked XLSX
    worksheet `Type`/`TargetMode` and `inlineStr`/`sharedStrings` error cells,
    normalized backslash `.rels` targets, and scanned `xl/sharedStrings.xml` in
    `minimal` mode.
  - Isolation and compartments: `assert_distinct_db_paths()` (including
    hardlink `os.path.samefile`) in `config.py`, `engine.py`, and `doctor`;
    `classify_compartment()` + `is_personal_rel_path()` prioritizing `personal`
    and Spanish `privado` aliases, nested prefixes, `inbox_by_compartment`, and
    `posixpath.normpath`; `is_personal_queue_entry()` shared by `consolidator`
    and `session_start`; `security._ZERO_WIDTH_RE` aligned with `style_detect`;
    `load_config()` validating `custom_validator_rules_path` and
    `style_profile_path` with `inbox_by_compartment` + `workspace_root`;
    `validator.py` CLI passing `cfg` (fail-closed if config fails to load);
    `list_source_files()` matching full relative prefixes; `is_link_or_junction()`
    with Python 3.10/3.11 Windows reparse-point fallback in
    `check_memory_symlinks()` (catching root loops, `personal`-named escapes,
    and non-indexable targets) and `build_style_profile()`.
  - ReDoS, Unicode, and markup: hardened `_check_safe_regex()` against optional
    nested quantifiers, standalone/inline flags (`(?i)`, `(?x)`), named groups,
    non-literal quantified alternations, named/escaped backreferences, and
    adjacent overlapping unbounded quantifiers (while preserving `\w+\s+\w+` and
    `\d+\.\d+`); normalized `strip_zero_width()` to NFC with soft-hyphen
    stripping; extended `EMOJI_RE` and `_CLI_PATH_RE`; fixed backslash-escaped
    backticks, multi-backtick spans, fence length/info-string rules, unclosed
    frontmatter, HTML comments, even-backslash `\$`, LaTeX verbatim parsing,
    CommonMark `<file with spaces>`, and UNC/absolute/trailing-junk link checks;
    rejected non-finite `min_score`.
  - Runtime, concurrency, and hooks: `connect_db_readonly()` refuses missing
    DBs (no 0-byte ghost files); `_stored_rel_path()` fixes external
    `memory_dir` in `get_task_guidance()` and `run_gc()`; `gc_archived`
    persists across unchanged reindex; `run_gc(dry_run=True)` opens DB
    read-only; `_prune_orphan_runtime_dirs()` keeps non-empty queues even with
    `runtime_meta.json`; `watch_memory()` initializes missing DBs and reports
    `personal_removed`; `fsio.file_lock()` parses `timeout` before `os.open`;
    `process_consolidation_queue()` holds a `.worker` lock across read/write/drain;
    `session_start.py` avoids importing `engine`/`consolidator`;
    `stop_session_capture.py` scrubs up to 100k chars before slicing and writes
    `runtime_meta.json`; `post_write_check.py` passes `cfg` and skips logging
    personal paths; `guard_destructive.py` blocks verb-position flagless
    delete aliases, `git restore` (allowing `--staged`), `git branch -D`, and
    `git push --force`.
  - Deferred intentionally: `resolve_runtime_dir()` keeps `str(resolved_db)`
    hashing to preserve existing Windows runtime directory hashes; editing
    archived chunk text creates a new content-addressed `chunk_uid`.

## [0.4.4] - 2026-12-27

### Added

- Spanish compartment alias mapping (`estilo`/`tecnico`/`escuela`) in antibodies
  and DPO JSONL parsing (commit `d28b422`).
- Regression test `test_agent_hook_dir_discovery_is_bounded` covering `.agents`,
  `.agents/hooks`, and arbitrary subdirectory isolation.

### Fixed

- Bounded `mnemosine.config.json` discovery via `_candidate_config_paths(cwd)`
  so hooks invoked from `.agents`, `.claude`, `.opencode`, or `.gemini` (and
  their `hooks/` subdirectory) resolve the workspace config instead of falling
  back to an empty default store and splitting `sessions.jsonl`,
  `consolidation_queue.jsonl`, and `l5_state.json`. Arbitrary subdirectories
  still do not walk up parent directories.

## [0.4.3] - 2026-12-24

### Added

- 8-column TSV output for `search_index` (`id`, `uid`, `comp`, `score`, `ref`,
  `scope`, `head`, `preview`) with zero-width, control-char, and Unicode
  line-break sanitization plus boundary/casefold-safe `# <heading>` prefix
  stripping (never trims when the heading is truncated past 42 chars).
- Lossless adjacent-chunk overlap trimming in MCP result formatting, keyed by
  `(path, validity, compartment)` and requiring exact line-by-line equality.
- Cross-tool `seen_chunks` warming from `get_details` into `search_memory` for
  public chunks only (`personal` / `priv:` and `max_tokens`-truncated blocks are
  never cached).
- Partial index `idx_chunks_supersedes` on `chunks(supersedes) WHERE supersedes != ''`
  checked inside `_schema_is_current()` so existing `user_version=3` databases
  receive it automatically.
- `dirty_check_cooldown_sec` configuration key (default `5.0`, validated `>= 0`)
  and `config.py` propagation.
- Benchmark reporting for `mcp_tools_tokens_est` and `avg_latency_with_usage_ms`
  (using WAL-safe `sqlite3.backup()` for the isolated copy).
- Regression suite `tests/test_v043_efficiency.py` covering MCP budget, hostile
  TSV delimiters, overlap/heading losslessness, cross-tool `seen_chunks`,
  `preview_only` parity, WAL-safe `_record_usage`, indexed `_apply_supersedes`,
  audit fixes M1-M5, and `dirty_check_cooldown_sec`.

### Changed

- Compacted `MCP_TOOLS` schemas (`1,452 -> 952` est. tokens, `-34.4%`) while
  preserving all `enum`, `required`, `default`, `oneOf` constraints and
  imperative usage cues.
- Omitted redundant `Section:` lines when line 1 already repeats the heading
  (retaining the parent breadcrumb for `Parent > Child` headings), switched block
  separators to `\n---\n`, and shortened `seen_chunks` stubs (`133 -> 103` est.
  tokens on repeated turns, `80.2%` savings).
- `_search_conn()` executes a single FTS5 `JOIN`, reuses precomputed
  `text_norm`, omits `embedding` when vectors are disabled, and uses a
  `preview_only` SQL projection (`CASE WHEN text_norm = '' THEN text ELSE substr(text, 1, 240) END`)
  in `search_index()`.
- `_record_usage()` uses a lightweight direct SQLite connection with
  `busy_timeout=5000`, `PRAGMA synchronous=NORMAL` only when `journal_mode` is
  `wal` (`FULL` on rollback-journal DBs), and skips 0-byte files (`204.68 -> 15.43 ms`
  avg search latency with usage tracking on Windows NTFS).
- `_apply_supersedes()` resolves exact `chunk_uid`/`id` targets via SQL lookups
  (400-row batches), loads full compartments lazily only for fuzzy text tokens,
  and batches the final `UPDATE` in 400-row chunks.

### Fixed

- `docs/configuration.md`: clarified that `workspace_root` resolves relative to
  the config base while store paths resolve relative to `workspace_root`; added
  `MNEMOSINE_CONSOLIDATOR_API_KEY` and `dirty_check_cooldown_sec`; removed em-dash.
- `CHANGELOG.md`: fixed `save_memory` typo to `save_fact` and removed em-dash
  in the `0.4.2` section.
- `templates/skills/*/SKILL.md`: replaced repo-local
  `python src/mnemosine/validator.py` with portable `mnemosine validate`, and
  updated `undetectable-writing` to use `get_task_guidance` + progressive
  disclosure (`search_index` -> `get_details`).
- `README.md` and `README.es.md`: replaced `engine.py stats` with
  `mnemosine stats`, added `--config` to the `consolidate --batch-queue`
  example, synced `v0.4.3` benchmark metrics, and restored Spanish accents in
  `README.es.md`.

## [0.4.2] - 2026-12-23

### Fixed

- `get_details()` no longer routes bare integer ids into the personal DB when
  `include_personal=True`. Public ids always resolve against the public DB, which
  removes a cross-compartment misrouting where a public handle could return a
  personal chunk with the same `AUTOINCREMENT` id. Personal chunks are addressed
  with `priv:` UIDs; a bare id falls back to the personal DB only when the public
  DB has no such id (and a warning is printed).
- `scrub_secrets()` now always removes zero-width formatting characters, even when
  no secret pattern matches. Previously the un-stripped input was returned, so
  invisible characters survived into `chunks.text`/`text_norm` and broke FTS
  matching.
- The MCP stdio server always answers: non-object payloads, `params` that is not
  an object, malformed JSON and JSON-RPC batch arrays now produce
  `-32600`/`-32602`/`-32700` responses (or an array of responses) instead of
  silence, which made conforming clients hang until their own timeout.
- `mnemosine` CLI maps expected failures (disabled personal access, invalid config
  JSON, missing memory directory, SQLite errors) to a one-line diagnostic and exit
  code `2` instead of a traceback.
- `connect_db` no longer re-runs the full DDL/migration script on every open: a
  cheap `user_version` + column + meta-version check short-circuits it once the
  schema is current. Together with `connect_db(..., verify=False)` (which skips
  `PRAGMA quick_check(1)` for usage counters and L5 utility updates) this drops
  the per-connection cost on a 36 MB / 30k-chunk store from ~48 ms to ~0.5 ms and
  removes the ~40 ms/query write-path overhead from every retrieval.
- Incremental dirty-checks inherit `use_embeddings` from the config, so files
  reindexed during a session no longer lose their vectors until the next
  `index --force`.
- `chunks.embedding` is now part of the `ALTER TABLE` migration list, and
  `mnemosine stats` degrades gracefully on pre-`embedding` schemas instead of
  raising `no such column`.
- `supersedes` resolution now has a default blast-radius cap (8 chunks per line,
  3 for consolidator output), so a fuzzy match can no longer silently retire an
  unbounded number of chunks. The cap applies to fuzzy text matches only:
  explicit `pub:`/`priv:` UID and `id:` targets are always honored (bounded at 64
  per line), and an explicit over-cap list no longer aborts the whole line.
- Explicit `supersedes` reference lists longer than 120 characters are no longer
  sliced in half. `_SUPERSEDES_RE` returns the whole comma-separated list as a
  single match, so the previous fixed-width `[:120]` clip cut the last UID and
  made every target invalid: the list silently degraded to fuzzy text matching
  and retired nothing. Lists are now split on `,` before clipping
  (`clip_supersedes()`), applied consistently to markdown chunking, `save_fact`
  (CLI `mnemosine save --supersedes`) and the `save_fact` MCP tool.
- Hook scripts validate that the imported `mnemosine` module is this project and
  print an accurate install instruction. The previous message pointed at
  `pip install project-mnemosine`, which does not exist on PyPI, while
  `pip install mnemosine` installs an unrelated package.
- `atomic_write_text()` fsyncs the parent directory, matching its "crash-atomic"
  contract on POSIX filesystems.

### Changed

- `mnemosine.config.example.json` is no longer part of config discovery; a dev
  checkout no longer silently indexes the demo `examples/` store.
- `mnemosine search --compartments <typo>` fails with a usage error instead of
  silently returning no results, and text-mode search prints `No matches` when the
  result set is empty.
- `templates/hooks/hooks.example.json` uses one consistent
  `{"hooks": {...}}` structure for all four events.
- `mnemosine doctor` reports which config file was loaded.

### Added

- `python -m mnemosine` entry point (`src/mnemosine/__main__.py`).
- `py.typed` marker, package classifiers, and project URLs in `pyproject.toml`.
- `docs/configuration.md`: full config-key and environment-variable reference,
  runtime state directory semantics, and security notes.
- Regression tests for cross-partition id routing, zero-width scrubbing, MCP
  malformed/batch payloads, CLI exit codes, the `embedding` migration, and the
  `supersedes` cap.
