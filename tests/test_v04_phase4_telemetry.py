"""Tests for Project Mnemosine v0.4.0 Phase 4: rotated out-of-workspace MCP telemetry and engine stats."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import mnemosine
from mnemosine import engine, mcp_server
from mnemosine.config import load_config


def _make_workspace(tmp: Path) -> tuple[Path, dict, Path]:
    ws = tmp / "ws"
    mem = ws / "memory"
    for comp in ("style", "technical", "academic", "personal"):
        (mem / comp).mkdir(parents=True, exist_ok=True)
    state_dir = tmp / "external_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg_data = {
        "workspace_root": str(ws),
        "memory_dir": "memory",
        "db_path": "public.db",
        "personal_db_path": "personal.db",
        "antibodies_path": "memory/technical/antibodies.md",
        "dpo_dataset_path": "memory/technical/dpo_dataset.jsonl",
        "episodes_path": "memory/technical/episodes.md",
        "tasks_path": "tasks.md",
        "allow_personal_read": True,
        "allow_personal_write": True,
        "use_embeddings": False,
    }
    cfg_path = ws / "mnemosine.config.json"
    cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")
    return cfg_path, load_config(cfg_path), state_dir


class TestV04Phase4Telemetry(unittest.TestCase):
    def test_rotation_and_no_telemetry_opt_out(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _, cfg, state_dir = _make_workspace(tmp)
            tel_path = state_dir / "mcp_telemetry.jsonl"
            with patch.dict(os.environ, {"MNEMOSINE_STATE_DIR": str(state_dir), "MNEMOSINE_NO_TELEMETRY": "1"}):
                engine.record_mcp_telemetry(cfg, tool="search_memory", latency_ms=2.5, hits=1, tokens_est=40)
            self.assertFalse(tel_path.exists())

            with patch.dict(os.environ, {"MNEMOSINE_STATE_DIR": str(state_dir)}, clear=False):
                os.environ.pop("MNEMOSINE_NO_TELEMETRY", None)
                for i in range(12):
                    engine.record_mcp_telemetry(
                        cfg,
                        tool="search_memory",
                        latency_ms=1.0 + i,
                        hits=1,
                        tokens_est=50,
                        session_id=f"s-{i:02d}",
                        max_bytes=1024,
                    )
            rot_path = state_dir / "mcp_telemetry.jsonl.1"
            self.assertTrue(tel_path.exists())
            self.assertTrue(rot_path.exists())
            leftovers = [p for p in state_dir.iterdir() if p.suffix in (".lock", ".tmp")]
            self.assertEqual(leftovers, [])
            # Workspace stays clean (telemetry lives outside workspace)
            ws_hits = list(cfg["workspace_root"].rglob("mcp_telemetry*"))
            self.assertEqual(ws_hits, [])

    def test_mcp_telemetry_personal_redaction_and_engine_stats_cli(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_path, cfg, state_dir = _make_workspace(tmp)
            (cfg["memory_dir"] / "technical" / "note.md").write_text(
                "# Tech Note\nKeep unique_phase4_token enabled.\n", encoding="utf-8"
            )
            (cfg["memory_dir"] / "personal" / "diary.md").write_text(
                "# Diary\nSECRET_PERSONAL_CANARY_44\n", encoding="utf-8"
            )
            engine.index_all(cfg=cfg, use_embeddings=False)

            env_patch = {"MNEMOSINE_STATE_DIR": str(state_dir)}
            with patch.dict(os.environ, env_patch):
                os.environ.pop("MNEMOSINE_NO_TELEMETRY", None)
                init_resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, cfg=cfg)
                self.assertEqual(init_resp["result"]["serverInfo"]["version"], mnemosine.__version__)

                # Miss -> zero_hit=True
                mcp_server.handle_request(
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search_memory", "arguments": {"query": "nonexistent_phase4_xyz"}}},
                    cfg=cfg,
                )
                # Hit then repeated hit -> seen_cache_hits=1
                mcp_server.handle_request(
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_memory", "arguments": {"query": "unique_phase4_token"}}},
                    cfg=cfg,
                )
                mcp_server.handle_request(
                    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "search_memory", "arguments": {"query": "unique_phase4_token"}}},
                    cfg=cfg,
                )
                # Write -> writes=1
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "save_fact",
                            "arguments": {"compartment": "technical", "project": "p4", "type": "fact", "content": "Telemetry active."},
                        },
                    },
                    cfg=cfg,
                )
                # Personal query -> redacted_personal=True, zero query leak
                mcp_server.handle_request(
                    {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "query_personal_profile", "arguments": {"query": "SECRET_PERSONAL_CANARY_44"}}},
                    allow_personal_read=True,
                    cfg=cfg,
                )
                # Personal read denied -> logged as error + redacted_personal=True
                denied = mcp_server.handle_request(
                    {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "query_personal_profile", "arguments": {"query": "SECRET_PERSONAL_CANARY_44"}}},
                    allow_personal_read=False,
                    cfg=cfg,
                )
                self.assertTrue(denied["result"]["isError"])

            tel_path = state_dir / "mcp_telemetry.jsonl"
            raw_tel = tel_path.read_text(encoding="utf-8")
            self.assertNotIn("SECRET_PERSONAL_CANARY_44", raw_tel)
            self.assertNotIn("nonexistent_phase4_xyz", raw_tel)
            self.assertNotIn("unique_phase4_token", raw_tel)
            recs = [json.loads(ln) for ln in raw_tel.splitlines() if ln.strip()]
            self.assertTrue(any(r["tool"] == "query_personal_profile" and r["redacted_personal"] for r in recs))
            self.assertTrue(any(r["tool"] == "query_personal_profile" and r["is_error"] and r["redacted_personal"] for r in recs))

            # Add a hook-closed session in sessions.jsonl (distinct ID namespace from MCP session_id)
            (state_dir / "sessions.jsonl").write_text(
                json.dumps({"conversation_id": "idle-session-99", "termination_reason": "done", "signal_queued": True}) + "\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(SRC_DIR / "mnemosine" / "engine.py"), "--config", str(cfg_path), "stats"],
                text=True,
                capture_output=True,
                env={**os.environ, "MNEMOSINE_STATE_DIR": str(state_dir)},
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            stats = json.loads(proc.stdout)
            tel = stats["telemetry"]
            self.assertEqual(tel["total_calls"], 6)
            self.assertEqual(tel["error_calls"], 1)
            self.assertEqual(tel["zero_hit_calls"], 1)
            self.assertEqual(tel["seen_cache_hits"], 1)
            self.assertEqual(tel["write_calls"], 1)
            self.assertEqual(tel["mcp_sessions"], 1)
            self.assertEqual(tel["mcp_sessions_zero_reads"], 0)
            self.assertEqual(tel["mcp_sessions_zero_writes"], 0)
            self.assertEqual(tel["sessions_logged"], 1)
            self.assertEqual(tel["sessions_zero_reads"], 0)
            self.assertEqual(tel["sessions_zero_writes"], 0)
            self.assertEqual(tel["hook_sessions_logged"], 1)
            self.assertEqual(tel["hook_sessions_with_signal"], 1)

    def test_seen_cache_hits_not_overcounted_when_truncated(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _, cfg, state_dir = _make_workspace(tmp)
            # Chunk A (small, delivered first and cached as seen_chunks)
            (cfg["memory_dir"] / "technical" / "small.md").write_text(
                "# Small\nshared_trunc_tok alpha_small.\n", encoding="utf-8"
            )
            # Chunk B (new large chunk whose block exceeds max_tokens=200 on second call)
            big_body = "shared_trunc_tok big_filler " * 45
            (cfg["memory_dir"] / "technical" / "big.md").write_text(
                f"# Big\n{big_body}\n", encoding="utf-8"
            )
            engine.index_all(cfg=cfg, use_embeddings=False)
            with patch.dict(os.environ, {"MNEMOSINE_STATE_DIR": str(state_dir)}, clear=False):
                os.environ.pop("MNEMOSINE_NO_TELEMETRY", None)
                mcp_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"}, cfg=cfg)
                # First call caches small.md (unique query)
                r1 = mcp_server.handle_request(
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search_memory", "arguments": {"query": "alpha_small", "max_tokens": 500}}},
                    cfg=cfg,
                )
                self.assertIn("alpha_small", r1["result"]["content"][0]["text"])
                # Second call ranks big.md first (fits alone? no, truncated at max_tokens=200)
                # so the stub for small.md is NOT included in the response text.
                r2 = mcp_server.handle_request(
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_memory", "arguments": {"query": "shared_trunc_tok", "max_tokens": 200}}},
                    cfg=cfg,
                )
                txt2 = r2["result"]["content"][0]["text"]
                self.assertNotIn("already delivered", txt2)

            recs = [json.loads(ln) for ln in (state_dir / "mcp_telemetry.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(recs), 2)
            self.assertEqual(recs[1]["seen_cache_hits"], 0)


if __name__ == "__main__":
    unittest.main()
