"""Portable PostToolUse hook: runs deterministic validation and surfaces actionable feedback."""

import json
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SUPPORTED_EXTS = (".java", ".pptx", ".docx", ".md", ".txt")
_INTERNAL_FILENAMES = {
    "readme.md",
    "readme.es.md",
    "tasks.md",
    "agents.md",
    "claude.md",
    "gemini.md",
    "apuntes.md",
}
_INTERNAL_DIR_PARTS = {".git", ".agents", "hooks"}


def _l5_compartments_for_deliverable(p: Path, cfg: dict) -> list[str] | None:
    if p.name.lower() in _INTERNAL_FILENAMES:
        return None
    parts_low = {seg.lower() for seg in p.parts}
    if parts_low & _INTERNAL_DIR_PARTS:
        return None
    try:
        p_res = p.resolve()
        mem_res = Path(cfg["memory_dir"]).resolve()
        if p_res.is_relative_to(mem_res):
            return None
    except OSError:
        pass
    ext = p.suffix.lower()
    if ext == ".java":
        return ["technical", "academic"]
    if ext in (".docx", ".pptx", ".md", ".txt"):
        return ["style", "academic"]
    return None


_INSTALL_HINT = (
    "[post_write_check] project-mnemosine is not installed. Run `pip install .` from the repository root. "
    "There is no PyPI release yet: `pip install mnemosine` installs an unrelated project."
)


def _is_this_project(mod: object) -> bool:
    """Rejects an unrelated `mnemosine` distribution that shadows our import name."""
    mod_file = Path(getattr(mod, "__file__", "") or "")
    return mod_file.name == "__init__.py" and (mod_file.parent / "validator.py").exists()


def _ensure_mnemosine_importable() -> bool:
    try:
        import mnemosine

        if _is_this_project(mnemosine):
            return True
        sys.stderr.write(
            "[post_write_check] found a different 'mnemosine' package on sys.path "
            f"({getattr(mnemosine, '__file__', '?')}); refusing to use it.\n"
        )
    except ImportError:
        pass
    here = Path(__file__).resolve()
    for parent in here.parents:
        src_dir = parent / "src"
        if (src_dir / "mnemosine" / "validator.py").exists():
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


def _extract_file_path(payload: dict) -> str:
    for root_key in ("toolCall", "tool_call"):
        tc = payload.get(root_key)
        if isinstance(tc, dict):
            for arg_key in ("args", "arguments"):
                args = tc.get(arg_key)
                if isinstance(args, dict):
                    for k in ("Path", "TargetFile", "file_path", "path"):
                        val = args.get(k)
                        if isinstance(val, str) and val.strip():
                            return val.strip()
    for top_key in ("tool_input", "input"):
        sub = payload.get(top_key)
        if isinstance(sub, dict):
            for k in ("file_path", "path", "Path", "TargetFile"):
                val = sub.get(k)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return ""


def _resolve_log_path() -> Path:
    env_log = os.environ.get("MNEMOSINE_HOOK_LOG", "").strip()
    if env_log:
        return Path(env_log)
    dir_name = f"mnemosine_logs_{os.getuid()}" if hasattr(os, "getuid") else "mnemosine_logs"
    return Path(tempfile.gettempdir()) / dir_name / "post_write_check.log"


def main() -> None:
    out_obj: dict = {}
    try:
        raw = sys.stdin.read()
        if raw.strip():
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("Hook payload must be a JSON object.")
            cid = str(payload.get("conversationId") or payload.get("conversation_id") or payload.get("session_id") or "")
            path_str = _extract_file_path(payload)
            if path_str:
                p = Path(path_str)
                if p.suffix.lower() in SUPPORTED_EXTS and p.exists():
                    if _ensure_mnemosine_importable():
                        from mnemosine import fsio, validator
                        from mnemosine.config import load_config

                        cfg: dict | None = None
                        profile = "minimal"
                        try:
                            cfg = load_config()
                            profile = str(cfg.get("validator_profile") or "minimal")
                        except Exception as cfg_exc:
                            sys.stderr.write(f"[post_write_check] Config fallback to minimal: {cfg_exc}\n")

                        res = validator.validate_file(str(p), profile=profile)
                        status = res.get("status") or ("PASS" if res.get("ok") else "FAIL")
                        findings = res.get("findings", []) or []
                        if status == "SKIPPED":
                            sys.stdout.write(json.dumps({}, ensure_ascii=False) + "\n")
                            sys.stdout.flush()
                            return

                        log_path = _resolve_log_path()
                        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        safe_p = str(p).replace("\r", " ").replace("\n", " ")
                        line = f"[{ts}] {safe_p} -> {status} ({len(findings)} findings)\n"
                        fsio.locked_append_text(log_path, line)
                        if (
                            cfg is not None
                            and not res.get("error")
                            and status not in ("UNVERIFIABLE", "SKIPPED")
                            and os.environ.get("MNEMOSINE_NO_HOOK_STATE") != "1"
                        ):
                            try:
                                from mnemosine import engine

                                target_comps = _l5_compartments_for_deliverable(p, cfg)
                                if target_comps:
                                    engine.apply_recent_l5_feedback(
                                        ok=bool(res.get("ok")),
                                        cfg=cfg,
                                        compartments=target_comps,
                                        conversation_id=cid,
                                        db_timeout=2.0,
                                    )
                            except Exception as l5_exc:
                                sys.stderr.write(f"[post_write_check] L5 feedback skipped: {l5_exc}\n")
                        if not res.get("ok"):
                            sys.stderr.write(f"[post_write_check] {p.name} -> {status} ({len(findings)} findings)\n")
                            summary = [f"[Mnemosine PostToolUse] {p.name}: {status} ({len(findings)} findings)"]
                            if res.get("error"):
                                summary.append(f"- Error: {str(res['error'])[:140]}")
                            for item in findings[:3]:
                                summary.append(f"- {item.get('location', '?')}: {item.get('rule', 'violation')}")
                            out_obj = {"injectSteps": [{"systemMessage": {"systemMessage": "\n".join(summary)}}]}
    except Exception as exc:
        sys.stderr.write(f"[post_write_check] Error: {type(exc).__name__}: {exc}\n")

    sys.stdout.write(json.dumps(out_obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
