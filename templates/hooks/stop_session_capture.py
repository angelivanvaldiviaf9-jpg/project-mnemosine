"""Portable Stop hook: scrubs before truncating, queues corrections, scopes L5 feedback, and syncs public index."""

import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

MAX_QUEUE_SCAN_BYTES = 2 * 1024 * 1024
_STYLE_HINTS_RE = re.compile(r"\b(?:docx|word|pptx|slide|slides|em-dash|guillemet|tone|style|estilo|diapositiva)\b", re.I)
_TECH_HINTS_RE = re.compile(r"\b(?:java|python|sqlite|fts5|hook|mcp|commit|bug|error|test|allman|codigo|código)\b", re.I)


_INSTALL_HINT = (
    "[stop_session_capture] project-mnemosine is not installed. Run `pip install .` from the repository root. "
    "There is no PyPI release yet: `pip install mnemosine` installs an unrelated project."
)


def _is_this_project(mod: object) -> bool:
    """Rejects an unrelated `mnemosine` distribution that shadows our import name."""
    mod_file = Path(getattr(mod, "__file__", "") or "")
    return mod_file.name == "__init__.py" and (mod_file.parent / "engine.py").exists()


def _ensure_mnemosine_importable() -> bool:
    try:
        import mnemosine

        if _is_this_project(mnemosine):
            return True
        sys.stderr.write(
            "[stop_session_capture] found a different 'mnemosine' package on sys.path "
            f"({getattr(mnemosine, '__file__', '?')}); refusing to use it.\n"
        )
    except ImportError:
        pass
    here = Path(__file__).resolve()
    for parent in here.parents:
        src_dir = parent / "src"
        if (src_dir / "mnemosine" / "engine.py").exists():
            if str(src_dir) not in sys.path:
                sys.path.insert(0, str(src_dir))
            try:
                import mnemosine

                if _is_this_project(mnemosine):
                    return True
            except ImportError:
                break
    sys.stderr.write(_INSTALL_HINT + "\n")
    return False


def _coerce_text(val: object) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts = []
        for item in val:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(p for p in parts if p)
    if isinstance(val, dict):
        return _coerce_text(val.get("text") or val.get("content") or "")
    return ""


def _extract_user_text(raw_val: object, max_chars: int = 4096) -> str:
    txt = _coerce_text(raw_val).strip()
    if not txt:
        return ""
    reqs = re.findall(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", txt, flags=re.S)
    if reqs:
        cleaned = "\n".join(r.strip() for r in reqs if r.strip())
    else:
        cleaned = re.sub(r"<SYSTEM_MESSAGE>.*?</SYSTEM_MESSAGE>", " ", txt, flags=re.S)
        cleaned = re.sub(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", " ", cleaned, flags=re.S)
        cleaned = re.sub(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", " ", cleaned, flags=re.S)
        cleaned = cleaned.strip()
    return cleaned[:max_chars]


def _infer_feedback_compartments(msg: str) -> list[str] | None:
    has_style = bool(_STYLE_HINTS_RE.search(msg))
    has_tech = bool(_TECH_HINTS_RE.search(msg))
    if has_style and not has_tech:
        return ["style", "academic"]
    if has_tech and not has_style:
        return ["technical", "academic"]
    return None


def _enqueue_signal(queue_path: Path, cid: str, msg: str, fsio_mod) -> bool:
    h_sha = hashlib.sha256(f"{cid}|{msg}".encode("utf-8")).hexdigest()[:16]
    with fsio_mod.file_lock(queue_path, timeout=2.0):
        if queue_path.exists():
            read_bytes = 0
            with queue_path.open("r", encoding="utf-8-sig", errors="replace") as fh:
                while read_bytes < MAX_QUEUE_SCAN_BYTES:
                    raw = fh.readline(min(65536, MAX_QUEUE_SCAN_BYTES - read_bytes))
                    if not raw:
                        break
                    read_bytes += len(raw.encode("utf-8", errors="ignore"))
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        if json.loads(raw).get("hash") == h_sha:
                            return False
                    except json.JSONDecodeError:
                        continue
        rec = {
            "hash": h_sha,
            "ts": datetime.now().isoformat(timespec="seconds"),
            "conversation_id": cid or "unknown",
            "source": "stop_hook",
            "text": msg,
            "consolidated": False,
        }
        fsio_mod._append_unlocked(queue_path, json.dumps(rec, ensure_ascii=False) + "\n")
    return True


def main() -> None:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("Stop hook payload must be a JSON object.")

        if payload and os.environ.get("MNEMOSINE_NO_HOOK_STATE") != "1":
            if _ensure_mnemosine_importable():
                from mnemosine import consolidator, engine, fsio, security
                from mnemosine.config import load_config

                cfg = load_config()
                runtime_dir = engine.resolve_runtime_dir(cfg)
                cid = str(
                    payload.get("conversationId")
                    or payload.get("conversation_id")
                    or payload.get("session_id")
                    or ""
                )
                last_in = (
                    payload.get("lastUserInput")
                    or payload.get("last_user_input")
                    or payload.get("prompt")
                    or payload.get("message")
                    or ""
                )
                reason = str(
                    payload.get("terminationReason")
                    or payload.get("termination_reason")
                    or payload.get("stop_reason")
                    or payload.get("reason")
                    or ""
                )
                msg_raw = _extract_user_text(last_in, max_chars=100_000)
                # Scrub secrets on the full extracted turn BEFORE truncating to 450 chars so split tokens never leak.
                msg_scrubbed, _ = (
                    security.scrub_secrets(security.strip_zero_width(msg_raw))
                    if msg_raw
                    else ("", 0)
                )
                msg_clean = msg_scrubbed[:450]

                queued = False
                l5_adjustments = 0
                if msg_clean and consolidator.is_correction_signal(msg_clean, cfg=cfg):
                    queued = _enqueue_signal(runtime_dir / "consolidation_queue.jsonl", cid, msg_clean, fsio)
                    target_comps = _infer_feedback_compartments(msg_clean)
                    l5_adjustments = len(
                        engine.apply_recent_l5_feedback(
                            ok=False,
                            cfg=cfg,
                            compartments=target_comps,
                            conversation_id=cid,
                            db_timeout=2.0,
                        )
                    )

                synced = 0
                try:
                    sync_res = engine._sync_dirty_files_if_needed(
                        Path(cfg["db_path"]), False, cfg, cooldown_sec=0.0, db_timeout=2.0
                    )
                    synced = int(sync_res.get("synced") or 0)
                except Exception as sync_exc:
                    sys.stderr.write(f"[stop_session_capture] Dirty-sync skipped: {sync_exc}\n")

                ses_rec = {
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "conversation_id": cid or "unknown",
                    "termination_reason": reason,
                    "signal_queued": queued,
                    "l5_adjustments": l5_adjustments,
                    "public_files_synced": synced,
                }
                fsio.locked_append_text(
                    runtime_dir / "sessions.jsonl",
                    json.dumps(ses_rec, ensure_ascii=False) + "\n",
                    timeout=2.0,
                )
                engine._write_runtime_meta(runtime_dir, cfg=cfg)
    except Exception as exc:
        sys.stderr.write(f"[stop_session_capture] Error: {type(exc).__name__}: {exc}\n")

    sys.stdout.write(json.dumps({"decision": "allow"}, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
