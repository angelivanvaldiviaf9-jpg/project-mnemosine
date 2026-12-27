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

SUPPORTED_EXTS = (".java", ".pptx", ".docx", ".xlsx", ".tex", ".md", ".txt")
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

                        target_comps = _l5_compartments_for_deliverable(p, cfg) if cfg is not None else None
                        use_detect = (
                            cfg is not None
                            and profile == "academic"
                            and bool(cfg.get("validator_detect_in_hooks", False))
                            and target_comps is not None
                            and p.suffix.lower() != ".java"
                        )
                        loaded_rules = None
                        if cfg is not None and profile == "academic":
                            cr_str = str(cfg.get("custom_validator_rules_path") or "").strip()
                            if cr_str and Path(cr_str).exists():
                                try:
                                    from mnemosine import style_detect

                                    loaded_rules = style_detect.load_custom_rules(Path(cr_str), cfg=cfg)
                                except Exception as cr_exc:
                                    sys.stderr.write(f"[post_write_check] custom_rules skipped: {cr_exc}\n")
                        if use_detect:
                            from mnemosine import style_detect

                            loaded_prof = None
                            sp_str = str(cfg.get("style_profile_path") or "").strip()
                            if sp_str and Path(sp_str).exists():
                                try:
                                    loaded_prof = style_detect.load_style_profile(Path(sp_str), cfg=cfg)
                                except Exception as sp_exc:
                                    sys.stderr.write(f"[post_write_check] style_profile skipped: {sp_exc}\n")
                            res = validator.validate_file(
                                str(p),
                                profile=profile,
                                detect=True,
                                lang=str(cfg.get("validator_lang") or "auto"),
                                register=str(cfg.get("validator_register") or "auto"),
                                min_score=float(cfg.get("validator_min_score", 70.0)),
                                style_profile=loaded_prof,
                                custom_rules=loaded_rules,
                            )
                        else:
                            res = validator.validate_file(str(p), profile=profile, custom_rules=loaded_rules)
                        status = res.get("status") or ("PASS" if res.get("ok") else "FAIL")
                        findings = res.get("findings", []) or []
                        if status == "SKIPPED":
                            sys.stdout.write(json.dumps({}, ensure_ascii=False) + "\n")
                            sys.stdout.flush()
                            return

                        det = res.get("detect") or {}
                        is_warn_only = bool(res.get("ok")) and det.get("level") == "REVIEW_RHYTHM"
                        is_personal_target = False
                        if cfg is not None:
                            try:
                                from mnemosine import style_detect

                                is_personal_target = style_detect.is_personal_file_path(p, cfg=cfg)
                            except Exception:
                                is_personal_target = False
                        log_path = _resolve_log_path()
                        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        safe_p = "[REDACTED_PERSONAL_PATH]" if is_personal_target else str(p).replace("\r", " ").replace("\n", " ")
                        det_tag = f" detect={det.get('score')}/{det.get('level')}" if det and det.get("score") is not None else ""
                        line = f"[{ts}] {safe_p} -> {status} ({len(findings)} findings{det_tag})\n"
                        if not is_personal_target:
                            fsio.locked_append_text(log_path, line)
                        if (
                            cfg is not None
                            and not res.get("error")
                            and status not in ("UNVERIFIABLE", "SKIPPED")
                            and not is_warn_only
                            and os.environ.get("MNEMOSINE_NO_HOOK_STATE") != "1"
                        ):
                            try:
                                from mnemosine import engine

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
                            sys.stderr.write(f"[post_write_check] {p.name} -> {status} ({len(findings)} findings{det_tag})\n")
                            summary = [f"[Mnemosine PostToolUse] {p.name}: {status} ({len(findings)} findings{det_tag})"]
                            if res.get("error"):
                                summary.append(f"- Error: {str(res['error'])[:140]}")
                            for item in findings[:3]:
                                summary.append(f"- {item.get('location', '?')}: {item.get('rule', 'violation')}")
                            for s_item in (det.get("slop_findings") or [])[:3]:
                                summary.append(f"- [{s_item.get('type', 'slop')}] {s_item.get('location', '?')}: {s_item.get('hint', s_item.get('rule', ''))}")
                            out_obj = {"injectSteps": [{"systemMessage": {"systemMessage": "\n".join(summary)}}]}
                        elif is_warn_only:
                            summary = [f"[Mnemosine PostToolUse] {p.name}: WARN detect={det.get('score')}/100 ({det.get('level')})"]
                            for s_item in (det.get("slop_findings") or [])[:2]:
                                summary.append(f"- [{s_item.get('type', 'slop')}] {s_item.get('hint', s_item.get('rule', ''))}")
                            out_obj = {"injectSteps": [{"systemMessage": {"systemMessage": "\n".join(summary)}}]}
    except Exception as exc:
        sys.stderr.write(f"[post_write_check] Error: {type(exc).__name__}: {exc}\n")

    sys.stdout.write(json.dumps(out_obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
