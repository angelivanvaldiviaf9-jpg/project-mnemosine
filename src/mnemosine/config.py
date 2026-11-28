"""Portable configuration loader for Project Mnemosine."""

import json
import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _resolve_path(base: Path, value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else (base / p).resolve()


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

    raw = json.loads(chosen.read_text(encoding="utf-8"))
    ws_raw = raw.get("workspace_root", ".")
    ws_base = Path(ws_raw)
    if not ws_base.is_absolute():
        ws_base = (chosen.parent / ws_base).resolve()

    return {
        "config_file": chosen,
        "workspace_root": ws_base,
        "memory_dir": _resolve_path(ws_base, raw.get("memory_dir", "examples/memory")),
        "db_path": _resolve_path(ws_base, raw.get("db_path", "examples/mnemosine.db")),
        "inbox_path": _resolve_path(ws_base, raw.get("inbox_path", "examples/memory/technical/inbox.md")),
        "antibodies_path": _resolve_path(ws_base, raw.get("antibodies_path", "examples/memory/technical/antibodies.md")),
        "dpo_dataset_path": _resolve_path(ws_base, raw.get("dpo_dataset_path", "examples/memory/technical/dpo_dataset.jsonl")),
        "tasks_path": _resolve_path(ws_base, raw.get("tasks_path", "examples/tasks.md")),
        "ollama_url": str(raw.get("ollama_url", "http://127.0.0.1:11434")).rstrip("/"),
        "embed_model": str(raw.get("embed_model", "nomic-embed-text:latest")),
        "consolidator_model": str(raw.get("consolidator_model", "qwen3.8:9b")),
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
