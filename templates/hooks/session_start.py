"""Portable SessionStart hook: injects active Layer 1 summary and high-priority public tasks."""

import json
import re
import sys
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def _find_repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "src" / "mnemosine" / "config.py").exists():
            return parent
    return Path.cwd()


def main() -> None:
    try:
        _ = sys.stdin.read()
    except Exception:
        pass

    root = _find_repo_root()
    src_dir = root / "src"
    if src_dir.exists() and str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))

    tasks_file = root / "examples" / "tasks.md"
    public_inboxes = [
        root / "examples" / "memory" / "style" / "inbox.md",
        root / "examples" / "memory" / "technical" / "inbox.md",
        root / "examples" / "memory" / "academic" / "inbox.md",
    ]
    try:
        from mnemosine.config import load_config
        cfg = load_config()
        tasks_file = cfg["tasks_path"]
        inbox_map = cfg.get("inbox_by_compartment") or {}
        # Never touch `personal` inbox in SessionStart
        public_inboxes = [Path(inbox_map[c]) for c in ("style", "technical", "academic") if c in inbox_map]
    except Exception:
        pass

    high_tasks = []
    if tasks_file.exists():
        for line in tasks_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if re.match(r"^- \[ \].*\[(?:HIGH|ALTA)\]", line, re.I):
                high_tasks.append(line[6:].strip())
                if len(high_tasks) >= 5:
                    break

    inbox_count = 0
    for inbox_file in public_inboxes:
        if inbox_file.exists():
            inbox_count += sum(
                1 for l in inbox_file.read_text(encoding="utf-8", errors="replace").splitlines()
                if l.startswith("## [")
            )

    parts = [
        "[Project Mnemosine L1] Compartments: search_memory (style, technical, academic) | query_personal_profile (physically isolated).",
    ]
    if high_tasks:
        parts.append("Open [HIGH] tasks (" + str(len(high_tasks)) + "): " + " ; ".join(high_tasks))
    if inbox_count:
        parts.append(f"Pending public staging observations: {inbox_count}")

    out = {"injectSteps": [{"systemMessage": {"systemMessage": "\n".join(parts)}}]}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
