"""Portable SessionStart hook: injects active Layer 1 summary and high-priority public task counts."""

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


def _count_pending_queue(queue_path: Path | None, normalize_fn=None) -> int:
    if not queue_path or not queue_path.exists():
        return 0
    count = 0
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
            if str(obj.get("compartment") or "").strip().lower() == "personal" or bool(obj.get("is_personal")):
                continue
            txt = str(obj.get("text") or "").strip()
            if not txt:
                continue
            low = normalize_fn(txt) if normalize_fn else txt.lower()
            if any(pk in low for pk in _PERSONAL_SKIP_HINTS):
                continue
            count += 1
    except Exception as exc:
        sys.stderr.write(f"[session_start] Queue scan skipped (fail-soft): {type(exc).__name__}: {exc}\n")
        return 0
    return count


def _find_repo_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "src" / "mnemosine" / "config.py").exists():
            return parent
    return Path.cwd()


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

    root = _find_repo_root()
    src_dir = root / "src"
    if src_dir.exists() and str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))

    tasks_file: Path | None = None
    public_inboxes: list[Path] = []
    queue_file: Path | None = None
    queue_threshold = 8
    normalize_fn = None
    config_failed = False
    try:
        from mnemosine.config import load_config
        from mnemosine import engine as mn_engine
        cfg = load_config()
        tasks_file = Path(cfg["tasks_path"])
        inbox_map = cfg.get("inbox_by_compartment") or {}
        # Never touch `personal` inbox in SessionStart
        public_inboxes = [Path(inbox_map[c]) for c in ("style", "technical", "academic") if c in inbox_map]
        queue_threshold = max(1, int(cfg.get("consolidation_queue_threshold", 8)))
        queue_file = mn_engine.resolve_runtime_dir(cfg) / "consolidation_queue.jsonl"
        normalize_fn = mn_engine.normalize_text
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

    queue_count = _count_pending_queue(queue_file, normalize_fn=normalize_fn) if not config_failed else 0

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
    if len(msg) > MAX_L1_CHARS:
        msg = msg[:MAX_L1_CHARS]

    out = {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
