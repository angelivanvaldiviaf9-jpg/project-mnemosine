"""Portable configuration loader for Project Mnemosine."""

import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parents[2]
VALIDATOR_PROFILES = ("none", "minimal", "academic")
VALIDATOR_LANGS = ("auto", "en", "es")
VALIDATOR_REGISTERS = ("auto", "academic", "technical", "informal")

DEFAULT_CONFIG: dict = {
    "workspace_root": ".",
    "memory_dir": ".mnemosine/memory",
    "db_path": ".mnemosine/mnemosine.db",
    "personal_db_path": ".mnemosine/mnemosine_personal.db",
    "tasks_path": "tasks.md",
    "validator_profile": "academic",
    "validator_detect_in_hooks": False,
    "validator_min_score": 70.0,
    "validator_register": "auto",
    "validator_lang": "auto",
    "style_profile_path": "",
    "custom_validator_rules_path": "",
    "use_embeddings": False,
    "allow_personal_read": False,
    "allow_personal_write": False,
    "ollama_url": "http://127.0.0.1:11434",
    "embed_model": "nomic-embed-text:latest",
    "consolidator_model": "qwen2.5:7b",
    "retrieval_log_path": "",
    "sqlite_synchronous": "FULL",
    "dirty_check_cooldown_sec": 5.0,
    "consolidation_queue_threshold": 8,
    "drift_extra_roots": [],
    "compartments": {
        "style": ["style/"],
        "academic": ["academic/"],
        "personal": ["personal/"],
        "technical": ["technical/"],
    },
}


def assert_distinct_db_paths(db_path: Path | str, personal_db_path: Path | str) -> None:
    """Ensures public and personal SQLite databases never resolve to the same file or hardlink."""
    pub = Path(db_path).resolve(strict=False)
    priv = Path(personal_db_path).resolve(strict=False)
    if os.path.normcase(str(pub)) == os.path.normcase(str(priv)):
        raise ValueError("Configuration error: db_path and personal_db_path must resolve to distinct files.")
    try:
        if pub.exists() and priv.exists() and os.path.samefile(pub, priv):
            raise ValueError("Configuration error: db_path and personal_db_path refer to the same file (hardlink).")
    except OSError:
        pass


def resolve_runtime_dir(cfg: dict | None = None, db_path: Path | None = None) -> Path:
    """Returns a runtime state directory outside the workspace (honors MNEMOSINE_STATE_DIR).

    When the target DB lives inside a temporary subdirectory (tests/benchmarks),
    places runtime state under that temp root so TemporaryDirectory cleans it up.
    """
    env_dir = os.environ.get("MNEMOSINE_STATE_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if db_path is not None:
        target_db = Path(db_path)
    elif cfg is not None and cfg.get("db_path"):
        target_db = Path(cfg["db_path"])
    else:
        target_db = Path(load_config()["db_path"])
    resolved_db = target_db.resolve()
    base_name = f"mnemosine_state_{os.getuid()}" if hasattr(os, "getuid") else "mnemosine_state"
    db_hash = hashlib.sha256(str(resolved_db).encode("utf-8")).hexdigest()[:16]
    try:
        tmp_root = Path(tempfile.gettempdir()).resolve()
        if resolved_db.is_relative_to(tmp_root):
            rel_parts = resolved_db.relative_to(tmp_root).parts
            if len(rel_parts) >= 2 and rel_parts[0].lower() not in (base_name.lower(), "mnemosine_state", "mnemosine_logs"):
                return tmp_root / rel_parts[0] / ".mnemosine_runtime" / db_hash
    except OSError:
        pass
    return Path(tempfile.gettempdir()) / base_name / db_hash


def _resolve_path(base: Path, value: str) -> Path:
    p = Path(value)
    return p if p.is_absolute() else (base / p).resolve()


def _parse_bool(val: object, default: bool = False, name: str = "value") -> bool:
    if val is None:
        return bool(default)
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    sys.stderr.write(f"[mnemosine] Invalid boolean value for {name}: {val!r}; using default {bool(default)}.\n")
    return bool(default)


def _env_bool(name: str, default: bool) -> bool:
    if name not in os.environ:
        return bool(default)
    return _parse_bool(os.environ[name], default=default, name=name)


def _parse_choice(val: object, choices: tuple[str, ...], default: str, name: str) -> str:
    if val is None:
        return default
    if isinstance(val, str):
        low = val.strip().lower()
        if low in choices:
            return low
    sys.stderr.write(f"[mnemosine] Invalid {name} {val!r}; expected one of {choices}, using {default!r}.\n")
    return default


def _parse_score(val: object, default: float = 70.0) -> float:
    if val is None:
        return default
    try:
        if isinstance(val, bool):
            raise ValueError("bool not allowed")
        parsed = float(val)
        if not (0.0 <= parsed <= 100.0):
            raise ValueError("out of range")
        return parsed
    except (TypeError, ValueError):
        sys.stderr.write(f"[mnemosine] Invalid validator_min_score {val!r}; using default {default}.\n")
        return default


def _parse_validator_profile(val: object, default: str = "academic") -> str:
    return _parse_choice(val, VALIDATOR_PROFILES, default, "validator_profile")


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


_AGENT_HOOK_DIRS = frozenset({".agents", ".claude", ".opencode", ".gemini"})


def _candidate_config_paths(cwd: Path) -> list[Path]:
    """Builds bounded config discovery candidates without walking arbitrary parent trees."""
    candidates = [
        cwd / "mnemosine.config.json",
        cwd / ".mnemosine" / "mnemosine.config.json",
    ]
    if cwd.name.lower() in _AGENT_HOOK_DIRS and cwd.parent != cwd:
        candidates.extend(
            (
                cwd.parent / "mnemosine.config.json",
                cwd.parent / ".mnemosine" / "mnemosine.config.json",
            )
        )
    elif (
        cwd.name.lower() == "hooks"
        and cwd.parent != cwd
        and cwd.parent.name.lower() in _AGENT_HOOK_DIRS
        and cwd.parent.parent != cwd.parent
    ):
        candidates.extend(
            (
                cwd.parent.parent / "mnemosine.config.json",
                cwd.parent.parent / ".mnemosine" / "mnemosine.config.json",
            )
        )
    candidates.append(REPO_ROOT / "mnemosine.config.json")
    return candidates


def load_config(config_path: str | Path | None = None) -> dict:
    """Loads config from arg, MNEMOSINE_CONFIG, cwd (or agent hook parent), repo root, or DEFAULT_CONFIG.

    `mnemosine.config.example.json` is intentionally NOT part of the discovery
    chain: it points at the demo `examples/` store, so picking it up silently
    made a dev checkout index and write into the repository.
    """
    chosen: Path | None = None
    if config_path is not None:
        chosen = Path(config_path).resolve()
    elif os.environ.get("MNEMOSINE_CONFIG"):
        chosen = Path(os.environ["MNEMOSINE_CONFIG"]).resolve()
    else:
        cwd = Path.cwd().resolve()
        for cand in _candidate_config_paths(cwd):
            if cand.exists():
                chosen = cand.resolve()
                break

    if chosen is not None:
        raw = json.loads(chosen.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError(f"Configuration root must be a JSON object: {chosen.name}")
        base_dir = chosen.parent
    else:
        raw = dict(DEFAULT_CONFIG)
        base_dir = Path.cwd().resolve()

    ws_raw = raw.get("workspace_root", ".")
    ws_base = Path(ws_raw)
    if not ws_base.is_absolute():
        ws_base = (base_dir / ws_base).resolve()

    memory_dir = _resolve_path(ws_base, raw.get("memory_dir", ".mnemosine/memory"))
    db_path = _resolve_path(ws_base, raw.get("db_path", ".mnemosine/mnemosine.db"))
    default_priv_db = db_path.with_name(f"{db_path.stem}_personal{db_path.suffix}")
    personal_db_path = (
        _resolve_path(ws_base, raw["personal_db_path"])
        if raw.get("personal_db_path")
        else default_priv_db
    )
    assert_distinct_db_paths(db_path, personal_db_path)

    raw_inboxes = raw.get("inbox_by_compartment") or {}
    inbox_by_compartment = {}
    for comp in ("style", "technical", "academic", "personal"):
        if raw_inboxes.get(comp):
            inbox_by_compartment[comp] = _resolve_path(ws_base, raw_inboxes[comp])
        elif comp == "technical" and raw.get("inbox_path"):
            inbox_by_compartment[comp] = _resolve_path(ws_base, raw["inbox_path"])
        else:
            inbox_by_compartment[comp] = (memory_dir / comp / "inbox.md").resolve()

    antibodies_path = (
        _resolve_path(ws_base, raw["antibodies_path"])
        if raw.get("antibodies_path")
        else (memory_dir / "technical" / "antibodies.md").resolve()
    )
    dpo_dataset_path = (
        _resolve_path(ws_base, raw["dpo_dataset_path"])
        if raw.get("dpo_dataset_path")
        else (memory_dir / "technical" / "dpo_dataset.jsonl").resolve()
    )
    episodes_path = (
        _resolve_path(ws_base, raw["episodes_path"])
        if raw.get("episodes_path")
        else (memory_dir / "technical" / "episodes.md").resolve()
    )
    tasks_path = (
        _resolve_path(ws_base, raw["tasks_path"])
        if raw.get("tasks_path")
        else (ws_base / "tasks.md").resolve()
    )

    raw_thr = raw.get("consolidation_queue_threshold", 8)
    try:
        queue_thr_default = 8 if raw_thr is None else int(raw_thr)
    except (TypeError, ValueError):
        sys.stderr.write(
            f"[mnemosine] Invalid consolidation_queue_threshold {raw_thr!r}; using default 8.\n"
        )
        queue_thr_default = 8

    raw_cd = raw.get("dirty_check_cooldown_sec", 5.0)
    try:
        if isinstance(raw_cd, bool) or raw_cd is None:
            raise ValueError("must be numeric")
        dirty_cooldown_val = float(raw_cd)
        if dirty_cooldown_val < 0.0:
            raise ValueError("must be >= 0")
    except (TypeError, ValueError):
        sys.stderr.write(
            f"[mnemosine] Invalid dirty_check_cooldown_sec {raw_cd!r}; using default 5.0.\n"
        )
        dirty_cooldown_val = 5.0

    val_prof_raw = os.environ.get("MNEMOSINE_VALIDATOR_PROFILE", raw.get("validator_profile", "academic"))
    comp_map = raw.get(
        "compartments",
        {
            "style": ["style/"],
            "academic": ["academic/"],
            "personal": ["personal/"],
            "technical": ["technical/"],
        },
    )
    guard_cfg = {
        "memory_dir": memory_dir,
        "workspace_root": ws_base,
        "compartments": comp_map,
        "inbox_by_compartment": inbox_by_compartment,
    }
    style_profile_resolved = ""
    raw_sp = str(raw.get("style_profile_path") or "").strip()
    if raw_sp:
        cand_sp = _resolve_path(ws_base, raw_sp)
        from mnemosine.style_detect import is_personal_file_path

        if is_personal_file_path(cand_sp, cfg=guard_cfg):
            sys.stderr.write("[mnemosine] Rejected style_profile_path inside personal compartment (fail-closed).\n")
        else:
            style_profile_resolved = str(cand_sp)
    custom_rules_resolved = ""
    raw_cr = str(raw.get("custom_validator_rules_path") or "").strip()
    if raw_cr:
        cand_cr = _resolve_path(ws_base, raw_cr)
        from mnemosine.style_detect import is_personal_file_path

        if is_personal_file_path(cand_cr, cfg=guard_cfg):
            sys.stderr.write("[mnemosine] Rejected custom_validator_rules_path inside personal compartment (fail-closed).\n")
        else:
            custom_rules_resolved = str(cand_cr)
    raw_extra = raw.get("drift_extra_roots") or []
    drift_extra_roots: list[str] = []
    if isinstance(raw_extra, list):
        for item in raw_extra:
            if isinstance(item, str) and item.strip():
                drift_extra_roots.append(str(_resolve_path(ws_base, item.strip())))
    else:
        sys.stderr.write("[mnemosine] Invalid drift_extra_roots (expected list); ignoring.\n")

    return {
        "config_file": chosen,
        "workspace_root": ws_base,
        "memory_dir": memory_dir,
        "db_path": db_path,
        "personal_db_path": personal_db_path,
        "inbox_path": inbox_by_compartment["technical"],
        "inbox_by_compartment": inbox_by_compartment,
        "antibodies_path": antibodies_path,
        "dpo_dataset_path": dpo_dataset_path,
        "episodes_path": episodes_path,
        "tasks_path": tasks_path,
        "validator_profile": _parse_validator_profile(val_prof_raw, default="academic"),
        "validator_detect_in_hooks": _env_bool(
            "MNEMOSINE_VALIDATOR_DETECT_IN_HOOKS",
            _parse_bool(raw.get("validator_detect_in_hooks"), default=False, name="validator_detect_in_hooks"),
        ),
        "validator_min_score": _parse_score(raw.get("validator_min_score", 70.0), default=70.0),
        "validator_register": _parse_choice(raw.get("validator_register", "auto"), VALIDATOR_REGISTERS, "auto", "validator_register"),
        "validator_lang": _parse_choice(raw.get("validator_lang", "auto"), VALIDATOR_LANGS, "auto", "validator_lang"),
        "style_profile_path": style_profile_resolved,
        "custom_validator_rules_path": custom_rules_resolved,
        "use_embeddings": _env_bool(
            "MNEMOSINE_USE_EMBEDDINGS",
            _parse_bool(raw.get("use_embeddings"), default=False, name="use_embeddings"),
        ),
        "allow_personal_read": _env_bool(
            "MNEMOSINE_ALLOW_PERSONAL_READ",
            _parse_bool(raw.get("allow_personal_read"), default=False, name="allow_personal_read"),
        ),
        "allow_personal_write": _env_bool(
            "MNEMOSINE_ALLOW_PERSONAL_WRITE",
            _parse_bool(raw.get("allow_personal_write"), default=False, name="allow_personal_write"),
        ),
        "ollama_url": str(raw.get("ollama_url", "http://127.0.0.1:11434")).rstrip("/"),
        "embed_model": str(raw.get("embed_model", "nomic-embed-text:latest")),
        "consolidator_model": str(raw.get("consolidator_model", "qwen2.5:7b")),
        "retrieval_log_path": str(
            os.environ.get("MNEMOSINE_RETRIEVAL_LOG", raw.get("retrieval_log_path", "")) or ""
        ).strip(),
        "sqlite_synchronous": str(raw.get("sqlite_synchronous", "FULL")).strip().upper() or "FULL",
        "dirty_check_cooldown_sec": dirty_cooldown_val,
        "consolidation_queue_threshold": _env_int(
            "MNEMOSINE_QUEUE_THRESHOLD",
            queue_thr_default,
            minimum=1,
        ),
        "drift_extra_roots": drift_extra_roots,
        "compartments": comp_map,
    }
