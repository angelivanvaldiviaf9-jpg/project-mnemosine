"""Portable PreToolUse hook: prompts confirmation before destructive shell commands."""

import json
import re
import shlex
import sys
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DESTRUCTIVE_RE = re.compile(
    r"(?:\b(?:Remove-Item|ri|Clear-Content|clc)\b|"
    r"(?:^|[;|&(\n\r]\s*|\bcmd(?:\.exe)?\s+/c\s+|\bpowershell(?:\.exe)?\s+-(?:c|command)\s+)(?:rm|rmdir|rd|del|erase)(?=[/\s]|$)|"
    r"\bformat\s+[a-z]:|"
    r"\bgit\b[^\n;|&]*\s+(?:"
    r"reset\b[^\n;|&]*\s--hard\b|"
    r"clean\b[^\n;|&]*\s(?:-[a-z]*f[a-z]*\b|--force\b)|"
    r"checkout\b[^\n;|&]*\s(?:--(?:\s|$)|-[a-z]*f\b|--force\b)|"
    r"restore\b(?![^\n;|&]*--staged\b)|"
    r"branch\b[^\n;|&]*\s+(?-i:-D\b)|"
    r"push\b[^\n;|&]*\s(?:--force\b|--force-with-lease\b|-[a-z]*f\b)"
    r")|"
    r"\bfind\b[^\n;|&]*\s-delete\b|"
    r"\bshutil\.rmtree\b|\bos\.(?:remove|unlink|rmdir)\b|\.unlink\s*\(|"
    r"\bdd\b[^\n;|&]*\bof=|\bshred\b|\btruncate\s+-s\s*0\b)",
    re.I,
)
_SHELL_META_CHARS = (";", "|", "&", "\n", "\r", "#", "`", "$", "(", ")", "{", "}", "@", ",", ">", "<", "..", "*", "?")
_ALLOWED_CLEANUP_VERBS = {"rm", "ri", "rmdir", "remove-item"}
_SAFE_EPHEMERAL_NAME_RE = re.compile(r"^(?:__pycache__|[a-z0-9_.\-]+\.tmp)$", re.I)
_ALLOWED_CLEANUP_FLAGS = {
    "-r", "-f", "-rf", "-fr", "--recursive", "--force", "-recurse", "-force", "/s", "/q",
}


def _extract_command(payload: dict) -> tuple[str, bool]:
    """Extracts command string from known hook payload schemas; returns (cmd, valid_type)."""
    candidates: list[object] = []
    for root_key in ("toolCall", "tool_call"):
        tc = payload.get(root_key)
        if isinstance(tc, dict):
            for arg_key in ("args", "arguments"):
                args = tc.get(arg_key)
                if isinstance(args, dict):
                    for k in ("CommandLine", "command", "cmd"):
                        if k in args:
                            candidates.append(args[k])
    for top_key in ("tool_input", "input"):
        sub = payload.get(top_key)
        if isinstance(sub, dict):
            for k in ("CommandLine", "command", "cmd"):
                if k in sub:
                    candidates.append(sub[k])

    for val in candidates:
        if val is None:
            continue
        if not isinstance(val, str):
            return "", False
        if val.strip():
            return val, True
    return "", True


def _is_safe_ephemeral_cleanup(cmd: str) -> bool:
    """Allows recursive delete ONLY when every parsed target is `__pycache__` or `*.tmp`."""
    if not cmd or any(ch in cmd for ch in _SHELL_META_CHARS):
        return False
    try:
        raw_tokens = shlex.split(cmd, posix=False)
    except ValueError:
        return False
    tokens = [t.strip("\"'") for t in raw_tokens if t.strip("\"'")]
    if len(tokens) < 2:
        return False
    verb = Path(tokens[0]).stem.lower()
    if verb not in _ALLOWED_CLEANUP_VERBS:
        return False

    targets: list[str] = []
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if low in ("-path", "-literalpath"):
            if i + 1 >= len(tokens):
                return False
            nxt = tokens[i + 1]
            if not nxt or nxt.startswith("-"):
                return False
            targets.append(nxt)
            i += 2
            continue
        if tok.startswith("-") or (tok.startswith("/") and low in ("/s", "/q")):
            if low not in _ALLOWED_CLEANUP_FLAGS:
                return False
            i += 1
            continue
        targets.append(tok)
        i += 1

    if not targets:
        return False
    for target in targets:
        base = Path(target.rstrip("/\\")).name.lower()
        if not _SAFE_EPHEMERAL_NAME_RE.match(base):
            return False
    return True


def _ask(reason: str) -> None:
    sys.stdout.write(json.dumps({"decision": "ask", "reason": reason}, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    try:
        raw = sys.stdin.read()
    except Exception:
        _ask("Mnemosine guardrail: unable to read hook payload, confirm execution.")
        return

    if not raw.strip():
        sys.stdout.write(json.dumps({"decision": "allow"}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return

    try:
        payload = json.loads(raw)
    except Exception:
        _ask("Mnemosine guardrail: malformed JSON hook payload, confirm execution.")
        return

    if not isinstance(payload, dict):
        _ask("Mnemosine guardrail: invalid hook payload structure, confirm execution.")
        return

    cmd, type_ok = _extract_command(payload)
    if not type_ok:
        _ask("Mnemosine guardrail: invalid command field type in hook payload, confirm execution.")
        return

    if cmd and DESTRUCTIVE_RE.search(cmd) and not _is_safe_ephemeral_cleanup(cmd):
        _ask("Mnemosine guardrail: destructive command detected. Confirm before proceeding.")
        return

    sys.stdout.write(json.dumps({"decision": "allow"}, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
