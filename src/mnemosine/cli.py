"""Unified CLI entry point for Project Mnemosine (`mnemosine`)."""

import argparse
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import mnemosine
from mnemosine import __version__, consolidator, engine, fsio, maintenance, mcp_server, validator
from mnemosine.config import VALIDATOR_PROFILES, assert_distinct_db_paths, load_config

_ENGINE_COMMANDS = (
    "index",
    "search",
    "search-index",
    "details",
    "guidance",
    "drift",
    "stats",
    "save",
    "episode",
)
_COMPARTMENTS = ("style", "technical", "academic", "personal")


def _recommended_gitignore_lines(rel_dir: str | None) -> list[str]:
    priv_entry = f"{rel_dir}/memory/personal/" if rel_dir else "personal/"
    return [
        "*.db",
        "*.db-wal",
        "*.db-shm",
        "*.db.corrupt.*",
        "*.db.empty.*",
        priv_entry,
    ]


def _update_gitignore_idempotent(gitignore_path: Path, entries: list[str]) -> list[str]:
    existing_raw = gitignore_path.read_text(encoding="utf-8", errors="replace") if gitignore_path.exists() else ""
    existing_lines = {line.strip() for line in existing_raw.splitlines() if line.strip()}
    missing = [e for e in entries if e not in existing_lines]
    if not missing:
        return []
    prefix = ""
    if existing_raw and not existing_raw.endswith("\n"):
        prefix = "\n"
    fsio.atomic_write_text(gitignore_path, existing_raw + prefix + "\n".join(missing) + "\n")
    return missing


def _cmd_init(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mnemosine init", description="Initialize a local Project Mnemosine store.")
    parser.add_argument("--dir", default=".mnemosine", help="Directory for config, DBs, and memory folders.")
    parser.add_argument(
        "--validator-profile",
        choices=VALIDATOR_PROFILES,
        default="minimal",
        help="Default validator profile written to mnemosine.config.json (default: minimal).",
    )
    parser.add_argument("--force", action="store_true", help="Overwrite an existing mnemosine.config.json.")
    parser.add_argument(
        "--update-gitignore",
        action="store_true",
        help="Idempotently append DB and personal/ ignore rules to .gitignore when .git is present.",
    )
    args = parser.parse_args(argv)

    cwd = Path.cwd().resolve()
    raw_dir = Path(args.dir)
    target_dir = raw_dir.resolve() if raw_dir.is_absolute() else (cwd / raw_dir).resolve()
    mem_dir = target_dir / "memory"
    for comp in _COMPARTMENTS:
        (mem_dir / comp).mkdir(parents=True, exist_ok=True)

    rel_dir: str | None = None
    if target_dir.is_relative_to(cwd):
        rel_dir = target_dir.relative_to(cwd).as_posix()
        ws_rel = os.path.relpath(str(cwd), str(target_dir)).replace("\\", "/")
        mem_val = f"{rel_dir}/memory" if rel_dir != "." else "memory"
        db_val = f"{rel_dir}/mnemosine.db" if rel_dir != "." else "mnemosine.db"
        priv_db_val = f"{rel_dir}/mnemosine_personal.db" if rel_dir != "." else "mnemosine_personal.db"
    else:
        ws_rel = str(target_dir)
        mem_val = "memory"
        db_val = "mnemosine.db"
        priv_db_val = "mnemosine_personal.db"

    cfg_path = target_dir / "mnemosine.config.json"
    cfg_payload = {
        "workspace_root": ws_rel,
        "memory_dir": mem_val,
        "db_path": db_val,
        "personal_db_path": priv_db_val,
        "validator_profile": args.validator_profile,
        "allow_personal_read": False,
        "allow_personal_write": False,
    }
    if cfg_path.exists() and not args.force:
        print(f"[mnemosine] Kept existing config: {cfg_path} (use --force to overwrite)")
    else:
        fsio.atomic_write_text(cfg_path, json.dumps(cfg_payload, indent=2) + "\n")
        print(f"[mnemosine] Wrote config: {cfg_path}")

    if (cwd / ".git").exists():
        gi_lines = _recommended_gitignore_lines(rel_dir if rel_dir and rel_dir != "." else None)
        if args.update_gitignore:
            added = _update_gitignore_idempotent(cwd / ".gitignore", gi_lines)
            if added:
                print(f"[mnemosine] Updated .gitignore with: {', '.join(added)}")
            else:
                print("[mnemosine] .gitignore already contains recommended rules.")
        else:
            print("[mnemosine] Git repo detected. Recommended .gitignore entries (or pass --update-gitignore):")
            for line in gi_lines:
                print(f"  {line}")

    mcp_snippet = {
        "mcpServers": {
            "mnemosine": {
                "command": "mnemosine-mcp",
                "env": {
                    "MNEMOSINE_CONFIG": str(cfg_path.resolve()),
                    "MNEMOSINE_ALLOW_PERSONAL_READ": "0",
                    "MNEMOSINE_ALLOW_PERSONAL_WRITE": "0",
                },
            }
        }
    }
    print("\nPaste into mcp_config.json / opencode.jsonc:")
    print(json.dumps(mcp_snippet, indent=2))
    return 0


def _cmd_doctor(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mnemosine doctor", description="Run installation and safety checks.")
    parser.add_argument("--config", default=None, help="Path to mnemosine.config.json")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON report.")
    args = parser.parse_args(argv)

    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str, fix: str = "") -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail, "fix": fix})

    py_ok = sys.version_info >= (3, 10)
    add(
        "python_version",
        py_ok,
        f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "" if py_ok else "Upgrade to Python 3.10 or newer.",
    )

    try:
        mem_conn = sqlite3.connect(":memory:")
        try:
            mem_conn.execute("CREATE VIRTUAL TABLE _t USING fts5(x)")
            mem_conn.execute("INSERT INTO _t(x) VALUES ('mnemosine fts5 check')")
            row = mem_conn.execute("SELECT x FROM _t WHERE _t MATCH 'fts5'").fetchone()
            fts_ok = row is not None
        finally:
            mem_conn.close()
        add("sqlite_fts5", fts_ok, "FTS5 virtual tables available", "" if fts_ok else "Install Python built with SQLite FTS5.")
    except sqlite3.Error as exc:
        add("sqlite_fts5", False, str(exc), "Install Python built with SQLite FTS5.")

    pkg_file = Path(getattr(mnemosine, "__file__", "") or "")
    pkg_ok = bool(__version__) and pkg_file.exists()
    add("package_resolution", pkg_ok, f"v{__version__} at {pkg_file}", "" if pkg_ok else "Reinstall with `pip install .`.")

    cfg: dict | None = None
    try:
        cfg = load_config(args.config)
        cfg_source = cfg.get("config_file") or "<embedded defaults>"
        add(
            "config_load",
            True,
            f"source={cfg_source} memory_dir={cfg['memory_dir']} validator_profile={cfg['validator_profile']}",
            "",
        )
    except Exception as exc:
        add("config_load", False, f"{type(exc).__name__}: {exc}", "Run `mnemosine init` or pass a valid --config path.")

    try:
        with tempfile.TemporaryDirectory() as td:
            tmp_db = Path(td) / "doctor.db"
            conn = engine.connect_db(tmp_db)
            try:
                with engine.write_tx(conn):
                    conn.execute(
                        "INSERT INTO chunks (chunk_uid, path, compartment, heading, line_start, line_end, "
                        "doc_date, validity, scope, text, text_norm) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        ("pub:0000000000000001", "doctor.md", "technical", "Doctor", 1, 1, "2026-01-01", "active", "one_off", "ok", "ok"),
                    )
                hit = conn.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH 'ok'").fetchone()
                rw_ok = hit is not None
            finally:
                conn.close()
        add("temp_db_rw", rw_ok, "Temp SQLite WAL+FTS5 write_tx OK", "" if rw_ok else "Verify temp directory permissions and SQLite.")
    except Exception as exc:
        add("temp_db_rw", False, f"{type(exc).__name__}: {exc}", "Verify temp directory write permissions and SQLite build.")

    if cfg is not None:
        try:
            denied = mcp_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 99,
                    "method": "tools/call",
                    "params": {"name": "query_personal_profile", "arguments": {"query": "doctor check"}},
                },
                allow_personal_read=False,
                cfg=cfg,
                record_telemetry=False,
            )
            is_err = bool(((denied or {}).get("result") or {}).get("isError"))
            defaults_safe = (not cfg.get("allow_personal_read", False)) and (not cfg.get("allow_personal_write", False))
            distinct_dbs = True
            try:
                assert_distinct_db_paths(cfg["db_path"], cfg["personal_db_path"])
            except ValueError:
                distinct_dbs = False
            iso_ok = defaults_safe and is_err and distinct_dbs
            detail = (
                f"allow_personal_read={cfg.get('allow_personal_read')} "
                f"allow_personal_write={cfg.get('allow_personal_write')} denied={is_err} distinct_dbs={distinct_dbs}"
            )
            fix = "" if iso_ok else "Keep allow_personal_read/write false and db_path != personal_db_path."
            add("personal_isolation", iso_ok, detail, fix)
        except Exception as exc:
            add("personal_isolation", False, f"{type(exc).__name__}: {exc}", "Verify mcp_server configuration.")
    else:
        add("personal_isolation", False, "Skipped because config_load failed", "Fix config_load first.")

    if cfg is not None:
        try:
            init_resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, cfg=cfg, record_telemetry=False)
            ping_resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"}, cfg=cfg, record_telemetry=False)
            ver = (((init_resp or {}).get("result") or {}).get("serverInfo") or {}).get("version")
            mcp_ok = (ver == __version__) and ((ping_resp or {}).get("result") == {})
            add(
                "mcp_initialize_ping",
                mcp_ok,
                f"serverInfo.version={ver} ping={ping_resp.get('result') if ping_resp else None}",
                "" if mcp_ok else "Reinstall matching project-mnemosine version.",
            )
        except Exception as exc:
            add("mcp_initialize_ping", False, f"{type(exc).__name__}: {exc}", "Check mcp_server.py installation.")
        finally:
            mcp_server.reset_session_cache()
    else:
        add("mcp_initialize_ping", False, "Skipped because config_load failed", "Fix config_load first.")

    summary: dict = {}
    if cfg is not None:
        pub_h = maintenance.inspect_db_health(Path(cfg["db_path"]))
        priv_h = maintenance.inspect_db_health(Path(cfg["personal_db_path"]))
        db_ok = pub_h["ok"] and priv_h["ok"] and (pub_h["personal_chunks"] == 0)
        summary["public_db"] = pub_h
        summary["personal_db"] = priv_h
        add(
            "db_health_and_fts5",
            db_ok,
            f"pub={pub_h['size_kb']}KB/{pub_h['chunks']}ch(fts={'ok' if pub_h['fts_parity'] else 'mismatch'}) "
            f"priv={priv_h['size_kb']}KB/{priv_h['chunks']}ch(fts={'ok' if priv_h['fts_parity'] else 'mismatch'}) "
            f"personal_in_pub={pub_h['personal_chunks']}",
            "" if db_ok else "Run `mnemosine index --force` or `mnemosine gc` to repair/inspect stores.",
        )

        mcp_tok = len(json.dumps(mcp_server.MCP_TOOLS, ensure_ascii=False)) // 4
        summary["mcp_tools_tokens_est"] = mcp_tok
        add("mcp_tools_budget", mcp_tok <= 1000, f"{mcp_tok}/1000 est. tokens", "" if mcp_tok <= 1000 else "Compact MCP_TOOLS schemas.")

        sym_res = maintenance.check_memory_symlinks(cfg)
        summary["symlinks"] = sym_res
        sym_ok = sym_res["ok"] and (pub_h["personal_chunks"] == 0)
        add(
            "memory_symlink_isolation",
            sym_ok,
            "no symlink escapes or personal cross-links" if sym_ok else "; ".join(sym_res["violations"][:3]),
            "" if sym_ok else "Remove symlinks pointing outside memory_dir or into personal/.",
        )

        rt_res = maintenance.measure_hook_latency_and_state(cfg)
        summary["runtime"] = rt_res
        add(
            "hook_latency_and_runtime_state",
            rt_res["ok"],
            f"guard={rt_res['guard_latency_ms']}ms queue={rt_res['queue_pending']} temp_state_dirs={rt_res['temp_state_dirs']}",
            "" if rt_res["ok"] else "Inspect templates/hooks/guard_destructive.py.",
        )
    else:
        for nm in ("db_health_and_fts5", "mcp_tools_budget", "memory_symlink_isolation", "hook_latency_and_runtime_state"):
            add(nm, False, "Skipped because config_load failed", "Fix config_load first.")

    all_ok = all(c["ok"] for c in checks)
    if args.json:
        print(json.dumps({"ok": all_ok, "version": __version__, "checks": checks, "summary": summary}, indent=2))
    else:
        for c in checks:
            tag = "PASS" if c["ok"] else "FAIL"
            print(f"[{tag}] {c['name']}: {c['detail']}")
            if not c["ok"] and c["fix"]:
                print(f"       fix: {c['fix']}")
        if summary:
            pub_c = summary["public_db"].get("compartments") or {}
            priv_c = summary["personal_db"].get("compartments") or {}
            print("\n+-----------------+------------+---------+")
            print("| Component       | Size / Val | Chunks  |")
            print("+-----------------+------------+---------+")
            print(f"| public_db       | {summary['public_db']['size_kb']:>7.1f} KB | {summary['public_db']['chunks']:>7} |")
            print(f"| personal_db     | {summary['personal_db']['size_kb']:>7.1f} KB | {summary['personal_db']['chunks']:>7} |")
            for comp in ("style", "technical", "academic"):
                print(f"|   {comp:<13} | {'public':>10} | {pub_c.get(comp, 0):>7} |")
            print(f"|   {'personal':<13} | {'isolated':>10} | {priv_c.get('personal', 0):>7} |")
            print(f"| mcp_tools_tok   | {summary['mcp_tools_tokens_est']:>6}/1000 | {'ok':>7} |")
            print(f"| guard_hook_ms   | {str(summary['runtime']['guard_latency_ms']):>7} ms | {'ok':>7} |")
            print(f"| temp_state_dirs | {summary['runtime']['temp_state_dirs']:>10} | {'queue=' + str(summary['runtime']['queue_pending']):>7} |")
            print("+-----------------+------------+---------+")
    return 0 if all_ok else 1


def _cmd_gc(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mnemosine gc", description="Non-destructive compaction, L5 archival, dedup report, and temp pruning.")
    parser.add_argument("--config", default=None, help="Path to mnemosine.config.json")
    parser.add_argument("--dry-run", action="store_true", help="Report actions without modifying DBs or temp state.")
    parser.add_argument("--min-utility", type=float, default=0.55, help="Archive unused L5 rules at or below this utility (default: 0.55).")
    parser.add_argument("--stale-days", type=int, default=45, help="Minimum days without access before L5 archival (default: 45).")
    parser.add_argument("--dedup-threshold", type=float, default=0.82, help="Jaccard threshold for near-duplicate suggestions (default: 0.82).")
    parser.add_argument("--prune-runtime-state", action="store_true", help="Remove orphaned temp mnemosine_state directories.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    res = maintenance.run_gc(
        cfg,
        dry_run=args.dry_run,
        min_utility=args.min_utility,
        stale_days=args.stale_days,
        dedup_threshold=args.dedup_threshold,
        prune_runtime_state=args.prune_runtime_state,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        mode = "DRY-RUN" if res["dry_run"] else "APPLIED"
        pub, priv, rt = res["public_db"], res["personal_db"], res["runtime_state"]
        print(f"[GC {mode}] public_saved={pub['bytes_saved']}B personal_saved={priv['bytes_saved']}B l5_archived={res['l5_archived_count']} near_dups={len(res['near_duplicates'])} orphans={rt['orphan_runtime_dirs_pruned']}/{rt['orphan_runtime_dirs_found']}")
    return 0


def _cmd_watch(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="mnemosine watch", description="Zero-dependency polling watcher for incremental reindexing.")
    parser.add_argument("--config", default=None, help="Path to mnemosine.config.json")
    parser.add_argument("--interval", type=float, default=2.0, help="Polling interval in seconds (default: 2.0).")
    parser.add_argument("--max-cycles", type=int, default=None, help="Stop after N polling cycles (default: run until Ctrl+C).")
    parser.add_argument("--personal", action="store_true", help="Also watch isolated personal DB (requires read gate).")
    parser.add_argument("--allow-personal-read", action="store_true", help="Explicitly opt into personal read for this watcher run.")
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    if args.allow_personal_read:
        cfg["allow_personal_read"] = True
    res = maintenance.watch_memory(
        cfg,
        interval_sec=args.interval,
        max_cycles=args.max_cycles,
        include_personal=args.personal,
        on_sync=lambda cyc, info: print(f"[watch] cycle={cyc} synced={info.get('synced', 0)} removed={info.get('removed', 0)}", flush=True),
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0


def _delegate(prog: str, fn, argv: list[str]) -> int:
    prev = sys.argv
    sys.argv = [prog, *argv]
    try:
        fn()
        return 0
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if code is None else 1)
    finally:
        sys.argv = prev


_PERSONAL_HINT = (
    "personal access is opt-in: pass --allow-personal-read / --allow-personal-write "
    "or set allow_personal_read / allow_personal_write in mnemosine.config.json."
)


def _report_cli_error(exc: BaseException) -> None:
    """Renders expected failure modes as one-line diagnostics instead of tracebacks."""
    if isinstance(exc, PermissionError):
        sys.stderr.write(f"[mnemosine] {exc}\n[mnemosine] {_PERSONAL_HINT}\n")
    elif isinstance(exc, json.JSONDecodeError):
        sys.stderr.write(
            f"[mnemosine] Invalid JSON in configuration file: {exc.msg} "
            f"(line {exc.lineno}, column {exc.colno}).\n"
            f"[mnemosine] Fix the file or run `mnemosine init --force` to regenerate it.\n"
        )
    elif isinstance(exc, ValueError):
        sys.stderr.write(f"[mnemosine] {exc}\n")
    elif isinstance(exc, sqlite3.Error):
        sys.stderr.write(
            f"[mnemosine] SQLite error: {exc}\n"
            "[mnemosine] Run `mnemosine doctor` to check the store; corrupt databases are quarantined "
            "and rebuilt automatically.\n"
        )
    elif isinstance(exc, OSError):
        sys.stderr.write(f"[mnemosine] Filesystem error: {exc}\n")
    else:
        sys.stderr.write(f"[mnemosine] {exc}\n")


def main(argv: list[str] | None = None) -> None:
    try:
        _main_impl(argv)
    except SystemExit:
        raise
    except (PermissionError, json.JSONDecodeError, ValueError, RuntimeError, sqlite3.Error, OSError) as exc:
        _report_cli_error(exc)
        sys.exit(2)


def _main_impl(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(
            f"project-mnemosine {__version__}\n"
            "Usage: mnemosine [--version] <command> [args...]\n"
            "Commands: init, doctor, gc, watch, index, search, search-index, details, "
            "guidance, drift, stats, save, episode, validate, consolidate"
        )
        return
    if args[0] == "--version":
        print(f"project-mnemosine {__version__}")
        return

    cmd, rest = args[0], args[1:]
    if cmd == "init":
        sys.exit(_cmd_init(rest))
    if cmd == "doctor":
        sys.exit(_cmd_doctor(rest))
    if cmd == "gc":
        sys.exit(_cmd_gc(rest))
    if cmd == "watch":
        sys.exit(_cmd_watch(rest))
    if cmd == "validate":
        sys.exit(_delegate("mnemosine-validator", validator.main, rest))
    if cmd == "consolidate":
        sys.exit(_delegate("mnemosine-consolidator", consolidator.main, rest))
    if cmd in _ENGINE_COMMANDS:
        # Engine expects `--config <path>` before the subcommand; hoist it if provided after.
        cfg_flags: list[str] = []
        sub_args: list[str] = []
        i = 0
        while i < len(rest):
            if rest[i] == "--config" and i + 1 < len(rest):
                cfg_flags = ["--config", rest[i + 1]]
                i += 2
            else:
                sub_args.append(rest[i])
                i += 1
        sys.exit(_delegate("mnemosine-engine", engine.main, [*cfg_flags, cmd, *sub_args]))

    sys.stderr.write(f"[mnemosine] Unknown command: {cmd!r}. Run `mnemosine --help`.\n")
    sys.exit(2)


if __name__ == "__main__":
    main()
