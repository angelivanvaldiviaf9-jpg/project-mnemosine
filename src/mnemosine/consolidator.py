"""
Project Mnemosine - Offline Session Consolidator (Layer 4)
----------------------------------------------------------
Reads conversation transcripts or raw text, prioritizes user correction turns,
and extracts candidate facts, DPO pairs, and antibodies via a local Ollama model
into a staging inbox without mutating baseline profile files.
"""

import argparse
import json
import re
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine.config import load_config

CORRECTION_HINTS = (
    "but", "instead", "don't", "do not", "remove", "looks like ai", "not like that",
    "pero", "mejor", "asi no", "parece ia", "quitale", "no pongas", "siempre", "nunca",
)


def extract_transcript_excerpt(path: Path, max_chars: int = 5800) -> str:
    priority_turns = []
    general_turns = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        role = str(obj.get("role") or obj.get("sender") or obj.get("type") or "").lower()
        content = obj.get("content") or obj.get("text") or obj.get("message") or ""
        if isinstance(content, list):
            content = "\n".join(str(p.get("text", p)) if isinstance(p, dict) else str(p) for p in content)
        content = str(content).strip()
        if not content or len(content) > 2000:
            continue
        line = f"{role or 'msg'}: {content}"
        if any(h in content.lower() for h in CORRECTION_HINTS):
            priority_turns.append(line)
        elif "user" in role or "human" in role:
            general_turns.append(line)
    return "\n".join(priority_turns + general_turns)[:max_chars]


def _parse_json_output(raw_text: str) -> dict:
    cleaned = re.sub(r"<think>.*?</think>", "", raw_text, flags=re.S).strip()
    m = re.search(r"\{.*\}", cleaned, flags=re.S)
    if not m:
        raise ValueError(f"Model response did not contain valid JSON: {cleaned[:200]}")
    data = json.loads(m.group(0))
    return {
        "new_facts": data.get("new_facts") or [],
        "dpo_pairs": data.get("dpo_pairs") or [],
        "antibodies": data.get("antibodies") or [],
    }


def analyze_excerpt(excerpt: str, cfg: dict) -> dict:
    system_prompt = (
        "You are the offline memory consolidator for Project Mnemosine. "
        "Extract ONLY verifiable user preferences, corrections, and failure modes as a strict JSON object with 3 arrays: "
        "`new_facts` (objects with `compartment`, `project`, `fact`), "
        "`dpo_pairs` (objects with `category`, `prompt`, `rejected`, `chosen`), and "
        "`antibodies` (objects with `area`, `error`, `rule`). "
        "Leave an array empty [] if nothing clear is present. Do not invent facts or use emojis."
    )
    payload = {
        "model": cfg["consolidator_model"],
        "think": False,
        "stream": False,
        "format": "json",
        "options": {"num_ctx": 8192, "temperature": 0.2},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Session excerpt:\n{excerpt[:5800]}"},
        ],
    }
    req = urllib.request.Request(
        f"{cfg['ollama_url']}/api/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    content = (data.get("message") or {}).get("content", "")
    return _parse_json_output(content)


def append_to_inbox(source: str, result: dict, cfg: dict) -> int:
    total = len(result["new_facts"]) + len(result["dpo_pairs"]) + len(result["antibodies"])
    if total == 0:
        return 0
    inbox: Path = cfg["inbox_path"]
    inbox.parent.mkdir(parents=True, exist_ok=True)
    if not inbox.exists():
        inbox.write_text("# Staging Inbox\n> Extracted offline by local model; requires review before promotion.\n\n", encoding="utf-8")

    ts = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [f"## [{ts}] Consolidation ({source} | confidence: observed_1x)"]
    for f_item in result["new_facts"]:
        if isinstance(f_item, dict):
            lines.append(f"- [fact | {f_item.get('compartment', 'technical')} | {f_item.get('project', 'general')}] {f_item.get('fact', '')}")
        else:
            lines.append(f"- [fact] {f_item}")
    for d_item in result["dpo_pairs"]:
        if isinstance(d_item, dict):
            lines.append(f"- [dpo | {d_item.get('category', 'style')}] Prompt: {d_item.get('prompt', '')} | REJECTED: {d_item.get('rejected', '')} -> APPROVED: {d_item.get('chosen', '')}")
        else:
            lines.append(f"- [dpo] {d_item}")
    for a_item in result["antibodies"]:
        if isinstance(a_item, dict):
            lines.append(f"- [antibody | {a_item.get('area', 'technical')}] Error: {a_item.get('error', '')} | Rule: {a_item.get('rule', '')}")
        else:
            lines.append(f"- [antibody] {a_item}")
    lines.append("")
    with inbox.open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return total


def main() -> None:
    parser = argparse.ArgumentParser(description="Project Mnemosine Offline Consolidator (Layer 4)")
    parser.add_argument("--config", help="Path to mnemosine config JSON")
    parser.add_argument("--file", help="Path to transcript .jsonl or .txt file")
    parser.add_argument("--text", help="Direct text excerpt to consolidate")
    parser.add_argument("--dry-run", action="store_true", help="Print extracted JSON without writing")
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.text:
        res = analyze_excerpt(args.text, cfg)
        if not args.dry_run:
            append_to_inbox("cli-text", res, cfg)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.file:
        p = Path(args.file)
        excerpt = extract_transcript_excerpt(p) if p.suffix.lower() == ".jsonl" else p.read_text(encoding="utf-8", errors="replace")[:5800]
        res = analyze_excerpt(excerpt, cfg)
        written = 0 if args.dry_run else append_to_inbox(p.name, res, cfg)
        print(json.dumps({"file": str(p), "items_saved": written, "result": res}, ensure_ascii=False, indent=2))
        return

    parser.error("Provide either --file or --text")


if __name__ == "__main__":
    main()
