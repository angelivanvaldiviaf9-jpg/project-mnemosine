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
from mnemosine import __version__, consolidator, engine, fsio, mcp_server, validator
from mnemosine.config import VALIDATOR_PROFILES, load_config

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
            iso_ok = defaults_safe and is_err
            detail = (
                f"allow_personal_read={cfg.get('allow_personal_read')} "
                f"allow_personal_write={cfg.get('allow_personal_write')} denied={is_err}"
            )
            fix = "" if iso_ok else "Keep allow_personal_read and allow_personal_write set to false by default."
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

    all_ok = all(c["ok"] for c in checks)
    if args.json:
        print(json.dumps({"ok": all_ok, "version": __version__, "checks": checks}, indent=2))
    else:
        for c in checks:
            tag = "PASS" if c["ok"] else "FAIL"
            print(f"[{tag}] {c['name']}: {c['detail']}")
            if not c["ok"] and c["fix"]:
                print(f"       fix: {c['fix']}")
    return 0 if all_ok else 1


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
            "Commands: init, doctor, index, search, search-index, details, "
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
