"""Portable Stop hook: queues correction signals, updates L5 feedback, and syncs public index."""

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


def _find_src_dir() -> Path | None:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "src" / "mnemosine" / "engine.py").exists():
            return parent / "src"
    return None


def _extract_user_text(raw_text: str, max_chars: int = 450) -> str:
    txt = str(raw_text or "").strip()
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


def _enqueue_signal(queue_path: Path, cid: str, msg: str, fsio_mod) -> bool:
    h_sha = hashlib.sha256(f"{cid}|{msg}".encode("utf-8")).hexdigest()[:16]
    with fsio_mod.file_lock(queue_path):
        if queue_path.exists():
            for raw in queue_path.read_text(encoding="utf-8", errors="replace").splitlines():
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
            src_dir = _find_src_dir()
            if src_dir is not None:
                if str(src_dir) not in sys.path:
                    sys.path.insert(0, str(src_dir))
                from mnemosine import consolidator, engine, fsio, security
                from mnemosine.config import load_config

                cfg = load_config()
                runtime_dir = engine.resolve_runtime_dir(cfg)
                cid = str(payload.get("conversationId") or "")
                last_in = str(payload.get("lastUserInput") or "")
                msg_raw = _extract_user_text(last_in, max_chars=450)
                msg_clean, _ = security.scrub_secrets(msg_raw) if msg_raw else ("", 0)

                queued = False
                l5_adjustments = 0
                if msg_clean and consolidator.is_correction_signal(msg_clean):
                    queued = _enqueue_signal(runtime_dir / "consolidation_queue.jsonl", cid, msg_clean, fsio)
                    l5_adjustments = len(engine.apply_recent_l5_feedback(ok=False, cfg=cfg))

                synced = 0
                try:
                    sync_res = engine._sync_dirty_files_if_needed(
                        Path(cfg["db_path"]), False, cfg, cooldown_sec=0.0
                    )
                    synced = int(sync_res.get("synced") or 0)
                except Exception as sync_exc:
                    sys.stderr.write(f"[stop_session_capture] Dirty-sync skipped: {sync_exc}\n")

                ses_rec = {
                    "ts": datetime.now().isoformat(timespec="seconds"),
                    "conversation_id": cid or "unknown",
                    "termination_reason": str(payload.get("terminationReason") or ""),
                    "signal_queued": queued,
                    "l5_adjustments": l5_adjustments,
                    "public_files_synced": synced,
                }
                fsio.locked_append_text(
                    runtime_dir / "sessions.jsonl", json.dumps(ses_rec, ensure_ascii=False) + "\n"
                )
    except Exception as exc:
        sys.stderr.write(f"[stop_session_capture] Error: {type(exc).__name__}: {exc}\n")

    sys.stdout.write(json.dumps({"decision": "allow"}, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
