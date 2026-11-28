"""Portable PreToolUse hook: prompts confirmation before destructive shell commands."""

import json
import re
import sys

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DESTRUCTIVE_RE = re.compile(
    r"(?:\bRemove-Item\b|\brm\s+-(?:[a-z]*[rf][a-z]*)\b|\bdel\s+/(?:f|s|q)\b|\brmdir\s+/s\b|\bformat\s+[a-z]:|\bgit\s+reset\s+--hard\b)",
    re.I,
)
SAFE_TMP_RE = re.compile(r"(?:__pycache__|\.tmp|Temp)", re.I)


def main() -> None:
    cmd = ""
    try:
        raw = sys.stdin.read()
        if raw.strip():
            payload = json.loads(raw)
            cmd = str((payload.get("toolCall") or {}).get("args", {}).get("CommandLine", ""))
    except Exception:
        pass

    if cmd and DESTRUCTIVE_RE.search(cmd) and not SAFE_TMP_RE.search(cmd):
        resp = {
            "decision": "ask",
            "reason": "Mnemosine guardrail: destructive command detected. Confirm before proceeding.",
        }
    else:
        resp = {"decision": "allow"}

    sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
