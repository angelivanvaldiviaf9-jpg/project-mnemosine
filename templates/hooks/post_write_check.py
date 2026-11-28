"""Portable PostToolUse hook: runs deterministic validation on supported outputs."""

import json
import sys
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _find_src_dir() -> Path | None:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "src" / "mnemosine" / "validator.py").exists():
            return parent / "src"
    return None


def main() -> None:
    try:
        raw = sys.stdin.read()
        if raw.strip():
            payload = json.loads(raw)
            args = (payload.get("toolCall") or {}).get("args", {}) or {}
            path_str = str(args.get("Path", args.get("TargetFile", "")))
            if path_str:
                p = Path(path_str)
                if p.suffix.lower() in (".java", ".pptx", ".docx") and p.exists():
                    src_dir = _find_src_dir()
                    if src_dir is not None:
                        if str(src_dir) not in sys.path:
                            sys.path.insert(0, str(src_dir))
                        from mnemosine import validator
                        res = validator.validate_file(str(p))
                        log_path = src_dir.parent / "post_write_check.log"
                        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        status = "PASS" if res.get("ok") else f"FAIL ({len(res.get('findings', []))} findings)"
                        log_path.write_text(f"[{ts}] {p} -> {status}\n", encoding="utf-8")
    except Exception:
        pass

    sys.stdout.write("{}\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
