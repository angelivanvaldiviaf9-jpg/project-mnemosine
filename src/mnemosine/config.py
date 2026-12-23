"""Portable configuration loader for Project Mnemosine."""

import json
import os
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]


def _resolve_path(base: Path, value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else (base / p).resolve()


def _env_bool(name: str, default: bool) -> bool:
    if name not in os.environ:
        return bool(default)
    val = os.environ[name].strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off", ""):
        return False
    sys.stderr.write(f"[mnemosine] Invalid boolean value for {name}: {val!r}; using default {bool(default)}.\n")
    return bool(default)


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    if name not in os.environ:
        return max(minimum, int(default))
    val = os.environ[name].strip()
    try:
        parsed = int(val)
    except ValueError:
        sys.stderr.write(f"[mnemosine] Invalid integer value for {name}: {val!r}; using default {default}.\n")
        return max(minimum, int(default))
    if parsed < minimum:
        sys.stderr.write(f"[mnemosine] Value for {name} below {minimum}: {parsed}; using default {default}.\n")
        return max(minimum, int(default))
    return parsed


def load_config(config_path: str | Path | None = None) -> dict:
    """Loads MNEMOSINE_CONFIG, ./mnemosine.config.json, or ./mnemosine.config.example.json."""
    chosen: Path | None = None
    if config_path is not None:
        chosen = Path(config_path).resolve()
    elif os.environ.get("MNEMOSINE_CONFIG"):
        chosen = Path(os.environ["MNEMOSINE_CONFIG"]).resolve()
    elif (REPO_ROOT / "mnemosine.config.json").exists():
        chosen = (REPO_ROOT / "mnemosine.config.json").resolve()
    else:
        chosen = (REPO_ROOT / "mnemosine.config.example.json").resolve()

    raw = json.loads(chosen.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError(f"Configuration root must be a JSON object: {chosen.name}")
    ws_raw = raw.get("workspace_root", ".")
    ws_base = Path(ws_raw)
    if not ws_base.is_absolute():
        ws_base = (chosen.parent / ws_base).resolve()

    memory_dir = _resolve_path(ws_base, raw.get("memory_dir", "examples/memory"))
    db_path = _resolve_path(ws_base, raw.get("db_path", "examples/mnemosine.db"))
    default_priv_db = db_path.with_name(f"{db_path.stem}_personal{db_path.suffix}")
    personal_db_path = (
        _resolve_path(ws_base, raw["personal_db_path"])
        if raw.get("personal_db_path")
        else default_priv_db
    )

    raw_inboxes = raw.get("inbox_by_compartment") or {}
    inbox_by_compartment = {}
    for comp in ("style", "technical", "academic", "personal"):
        if raw_inboxes.get(comp):
            inbox_by_compartment[comp] = _resolve_path(ws_base, raw_inboxes[comp])
        elif comp == "technical" and raw.get("inbox_path"):
            inbox_by_compartment[comp] = _resolve_path(ws_base, raw["inbox_path"])
        else:
            inbox_by_compartment[comp] = (memory_dir / comp / "inbox.md").resolve()

    raw_thr = raw.get("consolidation_queue_threshold", 8)
    try:
        queue_thr_default = 8 if raw_thr is None else int(raw_thr)
    except (TypeError, ValueError):
        sys.stderr.write(
            f"[mnemosine] Invalid consolidation_queue_threshold {raw_thr!r}; using default 8.\n"
        )
        queue_thr_default = 8

    return {
        "config_file": chosen,
        "workspace_root": ws_base,
        "memory_dir": memory_dir,
        "db_path": db_path,
        "personal_db_path": personal_db_path,
        "inbox_path": inbox_by_compartment["technical"],
        "inbox_by_compartment": inbox_by_compartment,
        "antibodies_path": _resolve_path(ws_base, raw.get("antibodies_path", "examples/memory/technical/antibodies.md")),
        "dpo_dataset_path": _resolve_path(ws_base, raw.get("dpo_dataset_path", "examples/memory/technical/dpo_dataset.jsonl")),
        "episodes_path": _resolve_path(ws_base, raw.get("episodes_path", "examples/memory/technical/episodes.md")),
        "tasks_path": _resolve_path(ws_base, raw.get("tasks_path", "examples/tasks.md")),
        "use_embeddings": _env_bool("MNEMOSINE_USE_EMBEDDINGS", bool(raw.get("use_embeddings", False))),
        "allow_personal_read": _env_bool("MNEMOSINE_ALLOW_PERSONAL_READ", bool(raw.get("allow_personal_read", False))),
        "allow_personal_write": _env_bool("MNEMOSINE_ALLOW_PERSONAL_WRITE", bool(raw.get("allow_personal_write", False))),
        "ollama_url": str(raw.get("ollama_url", "http://127.0.0.1:11434")).rstrip("/"),
        "embed_model": str(raw.get("embed_model", "nomic-embed-text:latest")),
        "consolidator_model": str(raw.get("consolidator_model", "qwen2.5:7b")),
        "retrieval_log_path": str(
            os.environ.get("MNEMOSINE_RETRIEVAL_LOG", raw.get("retrieval_log_path", "")) or ""
        ).strip(),
        "sqlite_synchronous": str(raw.get("sqlite_synchronous", "FULL")).strip().upper() or "FULL",
        "consolidation_queue_threshold": _env_int(
            "MNEMOSINE_QUEUE_THRESHOLD",
            queue_thr_default,
            minimum=1,
        ),
        "compartments": raw.get(
            "compartments",
            {
                "style": ["style/"],
                "academic": ["academic/"],
                "personal": ["personal/"],
                "technical": ["technical/"],
            },
        ),
    }
