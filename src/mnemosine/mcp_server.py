"""
Project Mnemosine - MCP Server (JSON-RPC 2.0 over stdio)
--------------------------------------------------------
Exposes compartment-isolated retrieval and evolutionary learning tools
compatible with Antigravity, OpenCode, Claude Code, and other MCP clients.
"""

import json
import sys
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

from mnemosine import engine
from mnemosine.config import load_config

CFG = load_config()

MCP_TOOLS = [
    {
        "name": "search_memory",
        "description": (
            "Search lossless raw chunks in Project Mnemosine using hybrid SQLite FTS5 + local embeddings. "
            "Searches only `style`, `technical`, and `academic` compartments; never exposes `personal` records."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Topic or query to retrieve."},
                "compartments": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["style", "technical", "academic"]},
                    "description": "Optional subset of non-personal compartments.",
                },
                "top_k": {"type": "integer", "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "name": "query_personal_profile",
        "description": (
            "Explicitly query the isolated `personal` compartment. Use ONLY when the user "
            "discusses personal, cognitive, or private preference topics."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "top_k": {"type": "integer", "default": 4},
            },
            "required": ["query"],
        },
    },
    {
        "name": "save_fact",
        "description": "Append a new observation, decision, or antibody and reindex incrementally.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "compartment": {"type": "string", "enum": ["style", "technical", "academic", "personal"]},
                "project": {"type": "string"},
                "type": {"type": "string", "enum": ["fact", "preference", "decision", "antibody", "quote"]},
                "content": {"type": "string"},
                "validity": {"type": "string", "enum": ["active", "historical"], "default": "active"},
            },
            "required": ["compartment", "project", "type", "content"],
        },
    },
    {
        "name": "log_dpo_pair",
        "description": "Append an evolutionary [rejected -> approved] preference pair to the DPO dataset.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "rejected": {"type": "string"},
                "chosen": {"type": "string"},
                "category": {"type": "string", "enum": ["style", "technical", "academic"], "default": "style"},
            },
            "required": ["prompt", "rejected", "chosen"],
        },
    },
]


def send_response(resp_obj: dict) -> None:
    sys.stdout.write(json.dumps(resp_obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _format_results(items: list[dict]) -> str:
    if not items:
        return "No matching records in queried compartments."
    blocks = []
    for i, r in enumerate(items, 1):
        blocks.append(
            f"[{i}] ({r['compartment']} | score={r['score']} | {r['path']}:{r['lines']} | {r['validity']})\n"
            f"Section: {r['heading']}\n"
            f"{r['text']}"
        )
    return "\n\n---\n\n".join(blocks)


def handle_request(req: dict) -> dict | None:
    method = req.get("method", "")
    req_id = req.get("id")
    params = req.get("params", {}) or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "project-mnemosine", "version": "0.1.0"},
            },
        }
    if method.startswith("notifications/"):
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments", {}) or {}
        orig_stdout = sys.stdout
        sys.stdout = sys.stderr
        try:
            if name == "search_memory":
                res = engine.search(
                    query=args.get("query", ""),
                    compartments=args.get("compartments"),
                    include_personal=False,
                    top_k=int(args.get("top_k", 5)),
                    cfg=CFG,
                )
                text = _format_results(res)
            elif name == "query_personal_profile":
                res = engine.search(
                    query=args.get("query", ""),
                    compartments=["personal"],
                    include_personal=True,
                    top_k=int(args.get("top_k", 4)),
                    cfg=CFG,
                )
                text = _format_results(res)
            elif name == "save_fact":
                res = engine.save_fact(
                    compartment=args.get("compartment", "technical"),
                    project=args.get("project", "general"),
                    fact_type=args.get("type", "fact"),
                    content=args.get("content", ""),
                    validity=args.get("validity", "active"),
                    cfg=CFG,
                )
                text = json.dumps(res, ensure_ascii=False)
            elif name == "log_dpo_pair":
                res = engine.log_dpo_pair(
                    prompt=args.get("prompt", ""),
                    rejected=args.get("rejected", ""),
                    chosen=args.get("chosen", ""),
                    category=args.get("category", "style"),
                    cfg=CFG,
                )
                text = json.dumps(res, ensure_ascii=False)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": False},
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": f"Mnemosine error: {e}"}], "isError": True},
            }
        finally:
            sys.stdout = orig_stdout

    if req_id is not None:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return None


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            resp = handle_request(req)
            if resp is not None:
                send_response(resp)
        except Exception as e:
            sys.stderr.write(f"[mnemosine-mcp] Parse error: {e}\n")


if __name__ == "__main__":
    main()
