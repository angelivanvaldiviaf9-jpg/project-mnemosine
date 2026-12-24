# Changelog

All notable changes to Project Mnemosine are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
semantic versioning.

## [Unreleased]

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
  made every target invalid — the list silently degraded to fuzzy text matching
  and retired nothing. Lists are now split on `,` before clipping
  (`clip_supersedes()`), applied consistently to markdown chunking, `save_fact`
  (CLI `mnemosine save --supersedes`) and the `save_memory` MCP tool.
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
