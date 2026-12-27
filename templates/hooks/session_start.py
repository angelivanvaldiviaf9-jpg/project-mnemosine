"""Portable SessionStart hook: injects active Layer 1 summary and high-priority public task counts."""

import hashlib
import json
import re
import sys
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

MAX_SCAN_BYTES = 2 * 1024 * 1024
MAX_L1_CHARS = 340
_PERSONAL_SKIP_HINTS = (
    "suenos-diario",
    "character-bible",
    "psychological profile",
    "perfil psicologico",
    "desahogo",
    "bfi-44",
    "personal journal",
)
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2060\ufeff\u00ad\u034f]")
_PERSONAL_PATH_RE = re.compile(r"(?:^|[\s\"'`(\[/\\])personal[/\\]", re.I)
_PRIV_UID_RE = re.compile(r"\bpriv:[a-f0-9]{16}(?::\d+)?\b", re.I)


def _count_pending_queue(
    queue_path: Path | None,
    *,
    cfg: dict | None = None,
    normalize_fn=None,
    personal_check_fn=None,
    fp_fn=None,
    strip_zw_fn=None,
) -> int:
    if not queue_path or not queue_path.exists():
        return 0
    seen_fps: set[str] = set()
    try:
        for raw_line in _iter_bounded_lines(queue_path, MAX_SCAN_BYTES):
            s = raw_line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict) or obj.get("consolidated") is True:
                continue
            raw_txt = str(obj.get("text") or "")
            txt = (strip_zw_fn(raw_txt) if strip_zw_fn else _ZERO_WIDTH_RE.sub("", raw_txt)).strip()
            if not txt:
                continue
            if personal_check_fn is not None:
                if personal_check_fn(obj, txt, cfg=cfg):
                    continue
            else:
                if str(obj.get("compartment") or "").strip().lower() == "personal" or bool(obj.get("is_personal")):
                    continue
                low = normalize_fn(txt) if normalize_fn else txt.lower()
                if (
                    any(pk in low for pk in _PERSONAL_SKIP_HINTS)
                    or _PERSONAL_PATH_RE.search(low)
                    or _PRIV_UID_RE.search(low)
                    or (cfg is not None and any(
                        (pat := (normalize_fn(str(rp).replace("\\", "/").strip()) if normalize_fn else str(rp).replace("\\", "/").strip().lower()))
                        and pat in low
                        for rp in (cfg.get("compartments") or {}).get("personal") or ()
                    ))
                ):
                    continue
            if fp_fn is not None:
                fp = fp_fn(obj, s)
            else:
                h_val = str(obj.get("hash") or "").strip()
                fp = f"h:{h_val}" if h_val else f"l:{hashlib.sha256(s.encode('utf-8', errors='replace')).hexdigest()[:24]}"
            seen_fps.add(fp)
    except Exception as exc:
        sys.stderr.write(f"[session_start] Queue scan skipped (fail-soft): {type(exc).__name__}: {exc}\n")
        return 0
    return len(seen_fps)


_INSTALL_HINT = (
    "[session_start] project-mnemosine is not installed. Run `pip install .` from the repository root. "
    "There is no PyPI release yet: `pip install mnemosine` installs an unrelated project."
)


def _is_this_project(mod: object) -> bool:
    """Rejects an unrelated `mnemosine` distribution that shadows our import name."""
    mod_file = Path(getattr(mod, "__file__", "") or "")
    return mod_file.name == "__init__.py" and (mod_file.parent / "config.py").exists()


def _ensure_mnemosine_importable() -> bool:
    try:
        import mnemosine

        if _is_this_project(mnemosine):
            return True
        sys.stderr.write(
            "[session_start] found a different 'mnemosine' package on sys.path "
            f"({getattr(mnemosine, '__file__', '?')}); refusing to use it.\n"
        )
    except ImportError:
        pass
    here = Path(__file__).resolve()
    for parent in here.parents:
        src_dir = parent / "src"
        if (src_dir / "mnemosine" / "config.py").exists():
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


def _iter_bounded_lines(path: Path, max_bytes: int = MAX_SCAN_BYTES):
    read_bytes = 0
    with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
        while read_bytes < max_bytes:
            line = fh.readline(min(65536, max_bytes - read_bytes))
            if not line:
                break
            read_bytes += len(line.encode("utf-8", errors="ignore"))
            yield line
            if read_bytes >= max_bytes:
                sys.stderr.write(f"[session_start] Truncated scan of {path.name} at {max_bytes} bytes.\n")
                break


def main() -> None:
    try:
        _ = sys.stdin.read()
    except Exception as exc:
        sys.stderr.write(f"[session_start] stdin read warning: {exc}\n")

    pkg_ok = _ensure_mnemosine_importable()

    cfg: dict | None = None
    tasks_file: Path | None = None
    public_inboxes: list[Path] = []
    queue_file: Path | None = None
    queue_threshold = 8
    normalize_fn = None
    personal_check_fn = None
    fp_fn = None
    strip_zw_fn = None
    config_failed = not pkg_ok
    if pkg_ok:
        try:
            from mnemosine import security as mn_security
            from mnemosine.config import load_config, resolve_runtime_dir

            cfg = load_config()
            tasks_file = Path(cfg["tasks_path"])
            inbox_map = cfg.get("inbox_by_compartment") or {}
            # Never touch `personal` inbox in SessionStart
            public_inboxes = [Path(inbox_map[c]) for c in ("style", "technical", "academic") if c in inbox_map]
            queue_threshold = max(1, int(cfg.get("consolidation_queue_threshold", 8)))
            queue_file = resolve_runtime_dir(cfg) / "consolidation_queue.jsonl"
            normalize_fn = mn_security.normalize_text
            strip_zw_fn = mn_security.strip_zero_width

            def _fast_personal_check(obj: dict, text: str, cfg: dict | None = None) -> bool:
                if str(obj.get("compartment") or "").strip().lower() == "personal" or bool(obj.get("is_personal")):
                    return True
                path_val = str(obj.get("path") or obj.get("file") or "").replace("\\", "/").strip()
                if path_val:
                    p_low = mn_security.normalize_text(path_val)
                    if _PERSONAL_PATH_RE.search(p_low) or any(pref in p_low for pref in mn_security._PERSONAL_STEM_PREFIXES):
                        return True
                low = mn_security.normalize_text(text)
                if any(pk in low for pk in _PERSONAL_SKIP_HINTS) or _PERSONAL_PATH_RE.search(low) or _PRIV_UID_RE.search(low):
                    return True
                if any(pref in low for pref in mn_security._PERSONAL_STEM_PREFIXES):
                    return True
                if cfg:
                    for raw_pat in (cfg.get("compartments") or {}).get("personal") or ():
                        pat = mn_security.normalize_text(str(raw_pat).replace("\\", "/").strip())
                        if pat and pat in low:
                            return True
                return False

            personal_check_fn = _fast_personal_check
        except Exception as exc:
            config_failed = True
            sys.stderr.write(f"[session_start] Config load error (skipping examples fallback): {type(exc).__name__}: {exc}\n")

    high_lines: list[int] = []
    if tasks_file and tasks_file.exists():
        for lineno, line in enumerate(_iter_bounded_lines(tasks_file), start=1):
            if re.match(r"^- \[ \].*\[(?:HIGH|ALTA)\]", line, re.I):
                high_lines.append(lineno)

    inbox_count = 0
    for inbox_file in public_inboxes:
        if inbox_file.exists():
            for l in _iter_bounded_lines(inbox_file):
                if l.startswith("## ["):
                    low = l.lower()
                    if "[historical" not in low and "[superseded" not in low:
                        inbox_count += 1

    queue_count = (
        _count_pending_queue(
            queue_file,
            cfg=cfg,
            normalize_fn=normalize_fn,
            personal_check_fn=personal_check_fn,
            fp_fn=fp_fn,
            strip_zw_fn=strip_zw_fn,
        )
        if not config_failed
        else 0
    )

    parts = [
        "[Project Mnemosine L1] Compartments: search_memory (style, technical, academic) | query_personal_profile (physically isolated).",
    ]
    if config_failed:
        parts.append("Warning: configuration could not be loaded; task and inbox counts skipped.")
    if high_lines and tasks_file:
        sample = ", ".join(str(n) for n in high_lines[:5])
        parts.append(f"Open [HIGH] tasks: {len(high_lines)} (see {tasks_file.name} lines {sample})")
    if inbox_count:
        parts.append(f"Pending public staging observations: {inbox_count}")
    if queue_count >= queue_threshold:
        parts.append(f"Consolidation queue: {queue_count} pending (run consolidator --batch-queue)")

    msg = "\n".join(parts)
    if len(msg) > MAX_L1_CHARS and high_lines and tasks_file:
        sample = ", ".join(str(n) for n in high_lines[:3])
        parts = [
            f"Open [HIGH] tasks: {len(high_lines)} (see {tasks_file.name} lines {sample})"
            if p.startswith("Open [HIGH] tasks:")
            else p
            for p in parts
        ]
        msg = "\n".join(parts)
    if len(msg) > MAX_L1_CHARS and high_lines:
        parts = [
            f"Open [HIGH] tasks: {len(high_lines)}"
            if p.startswith("Open [HIGH] tasks:")
            else p
            for p in parts
        ]
        msg = "\n".join(parts)
    if len(msg) > MAX_L1_CHARS:
        msg = msg[:MAX_L1_CHARS]

    out = {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
