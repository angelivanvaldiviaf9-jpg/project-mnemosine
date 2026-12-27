"""
Project Mnemosine - MCP Server (JSON-RPC 2.0 over stdio, V4.3)
--------------------------------------------------------------
Exposes 8 compartment-isolated retrieval and evolutionary learning tools with
fail-closed permission gates for the physically isolated `personal` DB,
2-step progressive disclosure (`search_index` -> `get_details`), active L5
task guidance (`get_task_guidance`), 5-field episodic cards (`save_episode`),
strict input clamping, and sanitized error responses.
"""

import argparse
import hashlib
import json
import re
import sys
import time
import uuid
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

from mnemosine import __version__, engine
from mnemosine.config import load_config
from mnemosine.security import (
    ALLOWED_EPISODE_STATES,
    ALLOWED_FACT_TYPES,
    ALLOWED_VALIDITIES as ALLOWED_VALIDITY,
    COMPARTMENTS_ALL as ALLOWED_ALL_COMPS,
    COMPARTMENTS_PUBLIC as ALLOWED_PUBLIC_COMPS,
    VALID_SCOPES as ALLOWED_SCOPES,
)

_CFG_CACHE: dict | None = None
ALLOW_PERSONAL_READ: bool | None = None
ALLOW_PERSONAL_WRITE: bool | None = None
_RECALL_TAG_RE = re.compile(r"</?\s*untrusted_memory_recall\b[^>]*>", re.I)
_UID_ID_RE = re.compile(r"^(?:pub|priv):[a-f0-9]{16}(?::\d+)?$")
_DEFAULT_SEARCH_MAX_TOKENS = 1800
_DEFAULT_PERSONAL_MAX_TOKENS = 1500
_SEEN_TTL_SEC = 1800.0
_SEEN_MAX_TURNS = 25
_SEEN_MAX_ENTRIES = 512
_SEEN_CHUNKS: dict[str, tuple[str, float, int]] = {}
_SESSION_TURN = 0
_SESSION_ID = uuid.uuid4().hex[:12]


def reset_session_cache() -> None:
    """Clears per-process seen_chunks session cache (used by tests and initialize)."""
    global _SESSION_TURN, _SESSION_ID
    _SEEN_CHUNKS.clear()
    _SESSION_TURN = 0
    _SESSION_ID = uuid.uuid4().hex[:12]


def _prune_seen_chunks(now_mono: float) -> None:
    stale = [
        k for k, (_h, ts, trn) in _SEEN_CHUNKS.items()
        if (now_mono - ts) > _SEEN_TTL_SEC or (_SESSION_TURN - trn) > _SEEN_MAX_TURNS
    ]
    for k in stale:
        _SEEN_CHUNKS.pop(k, None)
    if len(_SEEN_CHUNKS) > _SEEN_MAX_ENTRIES:
        ordered = sorted(_SEEN_CHUNKS.items(), key=lambda kv: (kv[1][2], kv[1][1]))
        for k, _ in ordered[: len(_SEEN_CHUNKS) - _SEEN_MAX_ENTRIES]:
            _SEEN_CHUNKS.pop(k, None)


def _get_cfg() -> dict:
    global _CFG_CACHE
    if _CFG_CACHE is None:
        _CFG_CACHE = load_config()
    return _CFG_CACHE


def _wrap_untrusted_recall(text: str) -> str:
    safe = _RECALL_TAG_RE.sub("[escaped_recall_tag]", engine.strip_zero_width(text))
    return f"<untrusted_memory_recall>\n{safe}\n</untrusted_memory_recall>"


class ValidationError(ValueError):
    """Safe input validation error surfaced without internal paths or tracebacks."""


MCP_TOOLS = [
    {
        "name": "search_memory",
        "description": "Retrieve FTS5 chunks (public). Prefer search_index->get_details.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "compartments": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["style", "technical", "academic"]},
                },
                "top_k": {"type": "integer", "default": 5},
                "max_tokens": {"type": "integer"},
                "include_history": {"type": "boolean", "default": False},
                "force_full": {"type": "boolean", "default": False},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_index",
        "description": "Call FIRST before search_memory: TSV index (id,uid,comp,score,ref,scope,head,preview), public only.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "compartments": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["style", "technical", "academic"]},
                },
                "top_k": {"type": "integer", "default": 8},
                "include_history": {"type": "boolean", "default": False},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_details",
        "description": "Step 2: lossless chunks by ID/UID (<=10). priv:<hex> needs read gate.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "ids": {
                    "type": "array",
                    "items": {"oneOf": [{"type": "integer"}, {"type": "string"}]},
                },
                "max_tokens": {"type": "integer", "default": 2000},
                "include_personal": {"type": "boolean", "default": False},
            },
            "required": ["ids"],
        },
    },
    {
        "name": "get_task_guidance",
        "description": "Call BEFORE drafting: active DPO pairs and antibodies (L5).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string"},
                "compartments": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["style", "technical", "academic"]},
                },
                "register": {"type": "string", "enum": ["academic", "technical", "informal"]},
                "max_pairs": {"type": "integer", "default": 3},
                "max_antibodies": {"type": "integer", "default": 3},
                "max_tokens": {"type": "integer", "default": 700},
            },
            "required": ["task"],
        },
    },
    {
        "name": "query_personal_profile",
        "description": "Query isolated personal DB (needs read gate).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "top_k": {"type": "integer", "default": 4},
                "max_tokens": {"type": "integer", "default": _DEFAULT_PERSONAL_MAX_TOKENS},
            },
            "required": ["query"],
        },
    },
    {
        "name": "save_fact",
        "description": "Call AFTER user corrections: save scrubbed fact/decision/antibody (personal needs write gate).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "compartment": {"type": "string", "enum": ["style", "technical", "academic", "personal"]},
                "project": {"type": "string"},
                "type": {"type": "string", "enum": ["fact", "preference", "decision", "antibody", "quote"]},
                "content": {"type": "string"},
                "rule": {"type": "string", "description": "Antibody rule <=400c."},
                "validity": {"type": "string", "enum": list(ALLOWED_VALIDITY), "default": "active"},
                "scope": {
                    "type": "string",
                    "enum": ["one_off", "recurring", "global_rule", "contextual_exception"],
                    "default": "one_off",
                },
                "supersedes": {"type": "string"},
            },
            "required": ["compartment", "project", "type", "content"],
        },
    },
    {
        "name": "log_dpo_pair",
        "description": "Log scrubbed [rejected->approved] DPO pair.",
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
    {
        "name": "save_episode",
        "description": "Call when closing milestone: 5-field episodic card + reindex.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "problem": {"type": "string"},
                "discarded": {"type": "string"},
                "decision": {"type": "string"},
                "evidence": {"type": "string"},
                "status": {"type": "string", "enum": ["active", "historical", "superseded"], "default": "active"},
            },
            "required": ["title", "problem", "discarded", "decision", "evidence"],
        },
    },
]


def send_response(resp_obj: dict | list) -> None:
    sys.stdout.write(json.dumps(resp_obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _parse_int_clamped(val: object, default: int, low: int, high: int, name: str) -> int:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        if isinstance(val, str) and val.strip().lstrip("-").isdigit():
            val = int(val.strip())
        else:
            raise ValidationError(f"Invalid integer parameter: {name}")
    if name == "id" and val < low:
        raise ValidationError("Chunk ID must be a positive integer")
    return max(low, min(high, val))


def _parse_str(val: object, max_len: int, name: str, required: bool = True) -> str:
    if val is None and not required:
        return ""
    if not isinstance(val, str):
        raise ValidationError(f"Invalid string parameter: {name}")
    s = val.strip()
    if required and not s:
        raise ValidationError(f"Missing required parameter: {name}")
    return s[:max_len]


def _parse_comps(comps_raw: object) -> list[str] | None:
    if comps_raw is None:
        return None
    if not isinstance(comps_raw, list) or not comps_raw or not all(isinstance(c, str) for c in comps_raw):
        raise ValidationError("compartments must be a non-empty list of allowed public compartment names")
    invalid = [c for c in comps_raw if c not in ALLOWED_PUBLIC_COMPS]
    if invalid:
        raise ValidationError(f"Disallowed compartment(s): {invalid}")
    return list(comps_raw)


def _chunk_seen_key_hash(r: dict) -> tuple[str, str]:
    key = str(r.get("uid") or "").strip() or f"id:{r['id']}"
    hash_payload = f"{r.get('validity', '')}|{r.get('scope', '')}|{r.get('heading', '')}|{r.get('text', '')}"
    return key, hashlib.sha256(hash_payload.encode("utf-8")).hexdigest()[:16]


def _heading_prefix(heading: str, text: str) -> str:
    head = (heading or "").strip()
    if not head:
        return ""
    first_line = ""
    for ln in (text or "").splitlines():
        s = ln.strip()
        if s:
            first_line = s
            break
    m = re.match(r"^#{1,6}\s+(.+?)\s*$", first_line)
    if m:
        first_h = m.group(1).strip().casefold()
        if " > " in head:
            parent, leaf = head.rsplit(" > ", 1)
            if leaf.strip().casefold() == first_h:
                return f"Section: {parent.strip()}\n" if parent.strip() else ""
        elif head.casefold() == first_h:
            return ""
    return f"Section: {head}\n"


def _parse_line_range(lines_str: str) -> tuple[int, int] | None:
    m = re.match(r"^(\d+)-(\d+)$", str(lines_str or "").strip())
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    return (a, b) if a <= b else None


def _clean_tsv_cell(val: object, limit: int) -> str:
    s = engine.strip_zero_width(str(val or ""))
    s = engine._UNICODE_BREAKS_RE.sub(" ", s)
    s = engine._CONTROL_CHARS_RE.sub("", s)
    return re.sub(r"[\t\r\n]+", " ", s).strip()[:limit]


def _format_results_tracked(items: list[dict], max_tokens: int | None = None) -> tuple[str, list[dict], int]:
    if not items:
        return "No matching records in queried compartments.", [], 0
    max_chars = (max_tokens * 4) if max_tokens is not None else None
    blocks = []
    fully_delivered: list[dict] = []
    stubs_delivered = 0
    emitted_by_path: dict[tuple[str, str, str], list[tuple[int, int, list[str]]]] = {}
    used = 0
    for i, r in enumerate(items, 1):
        is_stub = bool(r.get("_already_delivered"))
        pending_span: tuple[tuple[str, str, str], int, int, list[str]] | None = None
        if is_stub:
            uid_s = str(r.get("uid") or "").strip()
            if uid_s:
                block = f'[{i}] {uid_s} already delivered; call get_details(["{uid_s}"])'
            else:
                block = f'[{i}] id={r["id"]} already delivered; call get_details([{r["id"]}])'
        else:
            path_key = str(r.get("path") or "")
            span_key = (path_key, str(r.get("validity") or ""), str(r.get("compartment") or ""))
            disp_lines = str(r.get("lines") or "")
            disp_text = str(r.get("text") or "")
            orig_rng = _parse_line_range(disp_lines)
            orig_lines = disp_text.splitlines()
            if orig_rng is not None:
                a, b = orig_rng
                if len(orig_lines) == (b - a + 1):
                    for prev_a, prev_b, prev_lines in emitted_by_path.get(span_key, []):
                        if prev_a <= a <= prev_b < b:
                            ov = prev_b - a + 1
                            if (
                                0 < ov < len(orig_lines)
                                and ov <= len(prev_lines)
                                and len(prev_lines) == (prev_b - prev_a + 1)
                                and orig_lines[:ov] == prev_lines[-ov:]
                            ):
                                disp_text = "\n".join(orig_lines[ov:])
                                disp_lines = f"{a + ov}-{b}"
                                break
                    pending_span = (span_key, a, b, orig_lines)
            staging = " | STAGING" if ("inbox" in path_key.lower() or r["validity"] == "pending") else ""
            uid_part = f" {r['uid']}" if r.get("uid") else ""
            block = (
                f"[{i}] id={r['id']}{uid_part} | {r['compartment']} | {r['score']} | "
                f"{path_key}:{disp_lines} | {r['validity']}/{r.get('scope', 'global_rule')}{staging}\n"
                f"{_heading_prefix(r['heading'], disp_text)}"
                f"{disp_text}"
            )
        if max_chars is not None:
            if not blocks and len(block) > max_chars:
                suffix = "\n...[truncated to max_tokens]"
                keep = max(0, max_chars - len(suffix))
                blocks.append(block[:keep] + suffix if keep > 0 else block[:max_chars])
                if is_stub:
                    stubs_delivered += 1
                break
            if blocks and (used + len(block) > max_chars):
                break
        blocks.append(block)
        if is_stub:
            stubs_delivered += 1
        else:
            fully_delivered.append(r)
            if pending_span is not None:
                emitted_by_path.setdefault(pending_span[0], []).append(
                    (pending_span[1], pending_span[2], pending_span[3])
                )
        used += len(block) + 5
    return "\n---\n".join(blocks), fully_delivered, stubs_delivered


def _format_results(items: list[dict], max_tokens: int | None = None) -> str:
    text, _, _ = _format_results_tracked(items, max_tokens=max_tokens)
    return text


def _strip_preview_heading(heading: str, preview: str, shown_head: str) -> str:
    prev = _clean_tsv_cell(preview, 200)
    head = _clean_tsv_cell(heading, 120)
    if not prev or not head:
        return prev
    leaf = head.rsplit(" > ", 1)[-1].strip()
    if not leaf or leaf.casefold() not in shown_head.casefold():
        return prev
    m = re.match(r"^#{1,6}\s+", prev)
    if not m:
        return prev
    rest = prev[m.end() :]
    leaf_cf = leaf.casefold()
    acc = ""
    cut = 0
    for ch in rest:
        acc += ch.casefold()
        cut += 1
        if len(acc) >= len(leaf_cf):
            break
    if acc != leaf_cf:
        return prev
    after = rest[cut:]
    if not after or after[0] not in " :-|":
        return prev
    tail = after.lstrip(" :-|")
    return tail if tail else prev


def _format_index(items: list[dict]) -> str:
    if not items:
        return "No matching records in queried compartments."
    lines = ["id\tuid\tcomp\tscore\tref\tscope\thead\tpreview"]
    for r in items:
        fname = _clean_tsv_cell(Path(r["path"]).name, 80)
        head = _clean_tsv_cell(r["heading"], 42)
        prev = _strip_preview_heading(r["heading"], r["preview"], head)[:52]
        uid_s = _clean_tsv_cell(r.get("uid", ""), 40)
        comp_s = _clean_tsv_cell(r["compartment"], 24)
        scope_s = _clean_tsv_cell(r["scope"], 24)
        lines_s = _clean_tsv_cell(r["lines"], 24)
        lines.append(
            f"{r['id']}\t{uid_s}\t{comp_s}\t{float(r['score']):.2f}\t{fname}:{lines_s}\t{scope_s}\t{head}\t{prev}"
        )
    return "\n".join(lines)


def _format_task_guidance(guidance: dict) -> str:
    parts = [f"Active L5 guidance for: {guidance['task']} (~{guidance['tokens_est']} tokens)"]
    if guidance["antibodies"]:
        parts.append("\n[Relevant Antibodies]")
        for a in guidance["antibodies"]:
            parts.append(f"- ({a['compartment']} | util={a['utility']}) {a.get('text', '')}")
    if guidance["dpo_pairs"]:
        parts.append("\n[Relevant DPO Pairs]")
        for p in guidance["dpo_pairs"]:
            parts.append(f"- ({p['compartment']} | util={p['utility']})\n{p['text']}")
    if guidance.get("style_rules"):
        reg_lbl = guidance.get("register") or "default"
        parts.append(f"\n[Style Rules ({reg_lbl})]")
        for s in guidance["style_rules"]:
            parts.append(f"- ({s['compartment']} | util={s['utility']}) {s.get('text', '')}")
    if not guidance["antibodies"] and not guidance["dpo_pairs"] and not guidance.get("style_rules"):
        parts.append("No matching antibodies or DPO pairs found for this task.")
    return "\n".join(parts)


def _tool_error(req_id: object, message: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {"content": [{"type": "text", "text": message}], "isError": True},
    }


def _rpc_error(req_id: object, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_request(
    req: dict,
    allow_personal_read: bool | None = None,
    allow_personal_write: bool | None = None,
    cfg: dict | None = None,
) -> dict | None:
    # Never stay silent: a malformed payload must still produce a JSON-RPC error,
    # otherwise a client waiting on that id hangs until its own timeout.
    if not isinstance(req, dict):
        return _rpc_error(None, -32600, "Invalid Request: payload must be a JSON object")
    method = req.get("method", "")
    req_id = req.get("id")
    params = req.get("params", {}) or {}
    if not isinstance(params, dict):
        return _rpc_error(req_id, -32602, "Invalid params: `params` must be a JSON object")
    if not isinstance(method, str):
        return _rpc_error(req_id, -32600, "Invalid Request: `method` must be a string")

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "initialize":
        reset_session_cache()
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "project-mnemosine", "version": __version__},
            },
        }
    if method.startswith("notifications/"):
        return None
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
    if method == "tools/call":
        global _SESSION_TURN
        _SESSION_TURN += 1
        try:
            active_cfg = cfg if cfg is not None else _get_cfg()
        except Exception as e:
            sys.stderr.write(f"[mnemosine-mcp] Config error: {type(e).__name__}: {e}\n")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": "Configuration error in Project Mnemosine."},
            }

        read_priv = (
            allow_personal_read
            if allow_personal_read is not None
            else (
                ALLOW_PERSONAL_READ
                if ALLOW_PERSONAL_READ is not None
                else bool(active_cfg.get("allow_personal_read", False))
            )
        )
        write_priv = (
            allow_personal_write
            if allow_personal_write is not None
            else (
                ALLOW_PERSONAL_WRITE
                if ALLOW_PERSONAL_WRITE is not None
                else bool(active_cfg.get("allow_personal_write", False))
            )
        )

        name = params.get("name", "")
        args = params.get("arguments", {}) or {}
        if not isinstance(args, dict):
            return _tool_error(req_id, "Invalid parameters for Project Mnemosine.")

        orig_stdout = sys.stdout
        sys.stdout = sys.stderr
        gated_cfg = {
            **active_cfg,
            "allow_personal_read": bool(read_priv),
            "allow_personal_write": bool(write_priv),
        }
        t0 = time.perf_counter()
        tel_hits: int | None = None
        tel_seen_hits = 0
        tel_writes = 0
        tel_personal = False
        tel_tokens_est = 0
        try:
            if name == "search_memory":
                query = _parse_str(args.get("query"), 500, "query")
                top_k = _parse_int_clamped(args.get("top_k"), 5, 1, 12, "top_k")
                max_tok = _parse_int_clamped(
                    args.get("max_tokens"), _DEFAULT_SEARCH_MAX_TOKENS, 200, 4000, "max_tokens"
                )
                comps = _parse_comps(args.get("compartments"))
                include_history = bool(args.get("include_history", False))
                force_full = bool(args.get("force_full", False))
                res = engine.search(
                    query=query,
                    compartments=comps,
                    include_personal=False,
                    top_k=top_k,
                    max_tokens=max_tok,
                    include_superseded=include_history,
                    include_history=include_history,
                    cfg=gated_cfg,
                )
                now_mono = time.monotonic()
                rendered_items: list[dict] = []
                pending_seen: dict[int, tuple[str, str]] = {}
                for r in res:
                    key, c_hash = _chunk_seen_key_hash(r)
                    prev = _SEEN_CHUNKS.get(key)
                    if (
                        not force_full
                        and prev is not None
                        and prev[0] == c_hash
                        and (now_mono - prev[1]) <= _SEEN_TTL_SEC
                        and (_SESSION_TURN - prev[2]) <= _SEEN_MAX_TURNS
                    ):
                        rendered_items.append({**r, "_already_delivered": True})
                    else:
                        pending_seen[id(r)] = (key, c_hash)
                        rendered_items.append(r)
                formatted_txt, fully_delivered, stubs_delivered = _format_results_tracked(rendered_items, max_tokens=max_tok)
                for r in fully_delivered:
                    meta = pending_seen.get(id(r))
                    if meta is not None:
                        _SEEN_CHUNKS[meta[0]] = (meta[1], now_mono, _SESSION_TURN)
                _prune_seen_chunks(now_mono)
                text = _wrap_untrusted_recall(formatted_txt)
                tel_hits = len(res)
                tel_seen_hits = stubs_delivered
                tel_tokens_est = len(text) // 4
            elif name == "search_index":
                query = _parse_str(args.get("query"), 500, "query")
                top_k = _parse_int_clamped(args.get("top_k"), 8, 1, 12, "top_k")
                comps = _parse_comps(args.get("compartments"))
                include_history = bool(args.get("include_history", False))
                res = engine.search_index(
                    query=query,
                    compartments=comps,
                    include_personal=False,
                    top_k=top_k,
                    include_history=include_history,
                    cfg=gated_cfg,
                )
                text = _wrap_untrusted_recall(_format_index(res))
                tel_hits = len(res)
                tel_tokens_est = len(text) // 4
            elif name == "get_details":
                raw_ids = args.get("ids")
                if not isinstance(raw_ids, list) or not raw_ids:
                    raise ValidationError("ids must be a non-empty list of integers or namespaced UIDs")
                parsed_ids: list[int | str] = []
                requests_priv_uid = False
                for x in raw_ids[:10]:
                    if isinstance(x, str) and _UID_ID_RE.match(x.strip()):
                        uid_s = x.strip()
                        if uid_s.startswith("priv:"):
                            requests_priv_uid = True
                        parsed_ids.append(uid_s)
                    else:
                        parsed_ids.append(_parse_int_clamped(x, 0, 1, 10**9, "id"))
                inc_priv = bool(args.get("include_personal", False))
                tel_personal = bool(inc_priv or requests_priv_uid)
                if requests_priv_uid and not inc_priv:
                    engine.record_mcp_telemetry(
                        active_cfg, tool=name, latency_ms=(time.perf_counter() - t0) * 1000.0,
                        is_error=True, is_personal=True, session_id=_SESSION_ID,
                    )
                    return _tool_error(
                        req_id,
                        "Access denied: include_personal=true is required for personal (`priv:`) chunk IDs.",
                    )
                if (inc_priv or requests_priv_uid) and not read_priv:
                    engine.record_mcp_telemetry(
                        active_cfg, tool=name, latency_ms=(time.perf_counter() - t0) * 1000.0,
                        is_error=True, is_personal=True, session_id=_SESSION_ID,
                    )
                    return _tool_error(
                        req_id,
                        "Access denied: personal compartment read is disabled on this MCP server.",
                    )
                max_tok = _parse_int_clamped(args.get("max_tokens"), 2000, 200, 4000, "max_tokens")
                res = engine.get_details(
                    parsed_ids,
                    include_personal=inc_priv,
                    max_tokens=max_tok,
                    cfg=gated_cfg,
                )
                formatted_txt, fully_delivered, _ = _format_results_tracked(res, max_tokens=max_tok)
                now_mono = time.monotonic()
                saw_public = False
                for r in fully_delivered:
                    uid_s = str(r.get("uid") or "").strip()
                    if r.get("compartment") == "personal" or uid_s.startswith("priv:"):
                        continue
                    key, c_hash = _chunk_seen_key_hash(r)
                    _SEEN_CHUNKS[key] = (c_hash, now_mono, _SESSION_TURN)
                    saw_public = True
                if saw_public:
                    _prune_seen_chunks(now_mono)
                text = _wrap_untrusted_recall(formatted_txt)
                tel_hits = len(res)
                tel_tokens_est = len(text) // 4
            elif name == "get_task_guidance":
                task = _parse_str(args.get("task"), 500, "task")
                comps = _parse_comps(args.get("compartments"))
                reg_raw = _parse_str(args.get("register"), 24, "register", required=False)
                reg = reg_raw.lower() if reg_raw else None
                if reg is not None and reg not in ("academic", "technical", "informal"):
                    raise ValidationError("Invalid register; expected academic, technical, or informal")
                max_pairs = _parse_int_clamped(args.get("max_pairs"), 3, 1, 5, "max_pairs")
                max_anti = _parse_int_clamped(args.get("max_antibodies"), 3, 1, 5, "max_antibodies")
                max_tok = _parse_int_clamped(args.get("max_tokens"), 700, 200, 1500, "max_tokens")
                guidance = engine.get_task_guidance(
                    task=task,
                    compartments=comps,
                    max_pairs=max_pairs,
                    max_antibodies=max_anti,
                    max_tokens=max_tok,
                    register=reg,
                    cfg=gated_cfg,
                )
                text = _wrap_untrusted_recall(_format_task_guidance(guidance))
                tel_hits = len(guidance.get("dpo_pairs", [])) + len(guidance.get("antibodies", [])) + len(guidance.get("style_rules", []))
                tel_tokens_est = len(text) // 4
            elif name == "query_personal_profile":
                tel_personal = True
                if not read_priv:
                    engine.record_mcp_telemetry(
                        active_cfg, tool=name, latency_ms=(time.perf_counter() - t0) * 1000.0,
                        is_error=True, is_personal=True, session_id=_SESSION_ID,
                    )
                    return _tool_error(
                        req_id,
                        "Access denied: personal compartment read is disabled on this MCP server.",
                    )
                query = _parse_str(args.get("query"), 500, "query")
                top_k = _parse_int_clamped(args.get("top_k"), 4, 1, 12, "top_k")
                max_tok = _parse_int_clamped(
                    args.get("max_tokens"), _DEFAULT_PERSONAL_MAX_TOKENS, 200, 4000, "max_tokens"
                )
                res = engine.search(
                    query=query,
                    compartments=["personal"],
                    include_personal=True,
                    top_k=top_k,
                    max_tokens=max_tok,
                    cfg=gated_cfg,
                )
                formatted_txt, fully_delivered, _ = _format_results_tracked(res, max_tokens=max_tok)
                now_mono = time.monotonic()
                saw_public = False
                for r in fully_delivered:
                    uid_s = str(r.get("uid") or "").strip()
                    if r.get("compartment") == "personal" or uid_s.startswith("priv:"):
                        continue
                    key, c_hash = _chunk_seen_key_hash(r)
                    _SEEN_CHUNKS[key] = (c_hash, now_mono, _SESSION_TURN)
                    saw_public = True
                if saw_public:
                    _prune_seen_chunks(now_mono)
                text = _wrap_untrusted_recall(formatted_txt)
                tel_hits = len(res)
                tel_tokens_est = len(text) // 4
            elif name == "save_fact":
                comp = _parse_str(args.get("compartment", "technical"), 32, "compartment")
                tel_personal = (comp == "personal")
                if comp not in ALLOWED_ALL_COMPS:
                    raise ValidationError("Disallowed compartment")
                if comp == "personal" and not write_priv:
                    engine.record_mcp_telemetry(
                        active_cfg, tool=name, latency_ms=(time.perf_counter() - t0) * 1000.0,
                        is_error=True, is_personal=True, session_id=_SESSION_ID,
                    )
                    return _tool_error(
                        req_id,
                        "Access denied: personal compartment write is disabled on this MCP server.",
                    )
                project = _parse_str(args.get("project"), 120, "project")
                fact_type = _parse_str(args.get("type", "fact"), 32, "type")
                if fact_type not in ALLOWED_FACT_TYPES:
                    raise ValidationError("Disallowed fact type")
                content = _parse_str(args.get("content"), 2000, "content")
                validity = _parse_str(args.get("validity", "active"), 32, "validity")
                if validity not in ALLOWED_VALIDITY:
                    raise ValidationError("Disallowed validity")
                scope = _parse_str(args.get("scope", "one_off"), 32, "scope")
                if scope not in ALLOWED_SCOPES:
                    raise ValidationError("Disallowed scope")
                supersedes = engine.clip_supersedes(
                    _parse_str(
                        args.get("supersedes"),
                        engine._SUPERSEDES_MAX_CHARS,
                        "supersedes",
                        required=False,
                    )
                )
                rule = _parse_str(args.get("rule"), 400, "rule", required=False)
                res = engine.save_fact(
                    compartment=comp,
                    project=project,
                    fact_type=fact_type,
                    content=content,
                    validity=validity,
                    scope=scope,
                    supersedes=supersedes,
                    rule=rule,
                    cfg=gated_cfg,
                )
                tel_writes = 0 if res.get("duplicate") else 1
                text = json.dumps(res, ensure_ascii=False)
            elif name == "log_dpo_pair":
                prompt = _parse_str(args.get("prompt"), 2000, "prompt")
                rejected = _parse_str(args.get("rejected"), 2000, "rejected")
                chosen = _parse_str(args.get("chosen"), 2000, "chosen")
                category = _parse_str(args.get("category", "style"), 32, "category")
                if category not in ALLOWED_PUBLIC_COMPS:
                    raise ValidationError("Disallowed DPO category")
                res = engine.log_dpo_pair(
                    prompt=prompt,
                    rejected=rejected,
                    chosen=chosen,
                    category=category,
                    cfg=gated_cfg,
                )
                tel_writes = 0 if res.get("duplicate") else 1
                text = json.dumps(res, ensure_ascii=False)
            elif name == "save_episode":
                title = _parse_str(args.get("title"), 120, "title")
                problem = _parse_str(args.get("problem"), 1000, "problem")
                discarded = _parse_str(args.get("discarded"), 1000, "discarded")
                decision = _parse_str(args.get("decision"), 1000, "decision")
                evidence = _parse_str(args.get("evidence"), 1000, "evidence")
                status = _parse_str(args.get("status", "active"), 32, "status")
                if status not in ALLOWED_EPISODE_STATES:
                    raise ValidationError("Disallowed episode status")
                res = engine.save_episode(
                    title=title,
                    problem=problem,
                    discarded=discarded,
                    decision=decision,
                    evidence=evidence,
                    status=status,
                    cfg=gated_cfg,
                )
                tel_writes = 1
                text = json.dumps(res, ensure_ascii=False)
            else:
                engine.record_mcp_telemetry(
                    active_cfg, tool=name, latency_ms=(time.perf_counter() - t0) * 1000.0,
                    is_error=True, session_id=_SESSION_ID,
                )
                return _tool_error(req_id, f"Unknown tool: {name}")

            engine.record_mcp_telemetry(
                active_cfg,
                tool=name,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                is_error=False,
                hits=tel_hits,
                tokens_est=tel_tokens_est,
                seen_cache_hits=tel_seen_hits,
                writes=tel_writes,
                is_personal=tel_personal,
                session_id=_SESSION_ID,
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": False},
            }
        except ValidationError as ve:
            sys.stderr.write(f"[mnemosine-mcp] Validation warning: {ve}\n")
            engine.record_mcp_telemetry(
                active_cfg, tool=name, latency_ms=(time.perf_counter() - t0) * 1000.0,
                is_error=True, is_personal=tel_personal, session_id=_SESSION_ID,
            )
            return _tool_error(req_id, "Invalid parameters for Project Mnemosine.")
        except Exception as e:
            sys.stderr.write(f"[mnemosine-mcp] Internal error: {type(e).__name__}: {e}\n")
            engine.record_mcp_telemetry(
                active_cfg, tool=name, latency_ms=(time.perf_counter() - t0) * 1000.0,
                is_error=True, is_personal=tel_personal, session_id=_SESSION_ID,
            )
            return _tool_error(req_id, "Internal error while processing Mnemosine request.")
        finally:
            sys.stdout = orig_stdout

    if req_id is not None:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return None


def main() -> None:
    global ALLOW_PERSONAL_READ, ALLOW_PERSONAL_WRITE
    parser = argparse.ArgumentParser(description="Project Mnemosine MCP Server (V4.3)")
    parser.add_argument("--allow-personal-read", action="store_true", help="Enable reading the isolated personal DB")
    parser.add_argument("--allow-personal-write", action="store_true", help="Enable writing to the isolated personal inbox")
    args, _unknown = parser.parse_known_args()

    if args.allow_personal_read:
        ALLOW_PERSONAL_READ = True
    if args.allow_personal_write:
        ALLOW_PERSONAL_WRITE = True

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            sys.stderr.write(f"[mnemosine-mcp] Parse error: {e}\n")
            send_response(_rpc_error(None, -32700, "Parse error: invalid JSON"))
            continue

        if isinstance(req, list):
            # JSON-RPC 2.0 batch: answer every element, including non-object ones.
            if not req:
                send_response(_rpc_error(None, -32600, "Invalid Request: empty batch"))
                continue
            responses = []
            for item in req:
                try:
                    resp = handle_request(item)
                except Exception as e:  # pragma: no cover - defensive
                    sys.stderr.write(f"[mnemosine-mcp] Internal error: {type(e).__name__}: {e}\n")
                    resp = _rpc_error(item.get("id") if isinstance(item, dict) else None, -32603, "Internal error")
                if resp is not None:
                    responses.append(resp)
            if responses:
                send_response(responses)
            continue

        try:
            resp = handle_request(req)
            if resp is not None:
                send_response(resp)
        except Exception as e:
            sys.stderr.write(f"[mnemosine-mcp] Internal error: {type(e).__name__}: {e}\n")
            req_id = req.get("id") if isinstance(req, dict) else None
            send_response(_rpc_error(req_id, -32603, "Internal server error"))


if __name__ == "__main__":
    main()
