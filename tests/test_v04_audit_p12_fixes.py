"""Regression tests for all Phase 1-2 audit blockers and polish fixes."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import consolidator, engine, mcp_server
from tests.test_v04_phase1_deep_sleep import _make_cfg


class TestV04AuditP12Fixes(unittest.TestCase):
    def setUp(self) -> None:
        engine.reset_dirty_check_cache()
        mcp_server.reset_session_cache()

    def tearDown(self) -> None:
        engine.reset_dirty_check_cache()
        mcp_server.reset_session_cache()

    def test_stop_hook_scrubs_secret_crossing_450_char_boundary_and_accepts_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            state_dir = tmp / "state"
            cfg_path = tmp / "mnemosine.config.json"
            secret = "sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
            prefix_pad = "fix this please " + ("x" * 423) + " "
            self.assertEqual(len(prefix_pad), 440)
            payload = {
                "session_id": "alias-sess-1",
                "last_user_input": [{"type": "text", "text": f"{prefix_pad}{secret}"}],
                "stop_reason": "end_turn",
            }
            env = os.environ.copy()
            env["MNEMOSINE_CONFIG"] = str(cfg_path)
            env["MNEMOSINE_STATE_DIR"] = str(state_dir)
            stop_hook = REPO_ROOT / "templates" / "hooks" / "stop_session_capture.py"
            proc = subprocess.run(
                [sys.executable, str(stop_hook)],
                input=json.dumps(payload),
                text=True, capture_output=True, encoding="utf-8", timeout=10, env=env,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout).get("decision"), "allow")
            q_txt = (state_dir / "consolidation_queue.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("sk-ABCDEF", q_txt)
            self.assertIn("[REDACTED", q_txt)
            self.assertIn("alias-sess-1", q_txt)

    def test_l5_feedback_scopes_by_compartment_cid_internal_files_and_unverifiable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            cfg_path = tmp / "mnemosine.config.json"
            state_dir = tmp / "state"
            engine.save_fact(
                "style",
                "consolidation",
                "antibody",
                "SCOPED_STYLE_KEY em-dash",
                rule="Avoid em-dash",
                initial_utility=0.85,
                cfg=cfg,
            )
            env = os.environ.copy()
            env["MNEMOSINE_CONFIG"] = str(cfg_path)
            env["MNEMOSINE_STATE_DIR"] = str(state_dir)
            env["MNEMOSINE_HOOK_LOG"] = str(tmp / "pwc.log")
            pwc = REPO_ROOT / "templates" / "hooks" / "post_write_check.py"

            bad_java = tmp / "Demo.java"
            bad_java.write_text("public class Demo { double x = 1.0; }\n", encoding="utf-8")
            readme = tmp / "README.md"
            readme.write_text("# Readme\nClean readme text.\n", encoding="utf-8")
            mem_note = cfg["memory_dir"] / "style" / "note.md"
            mem_note.write_text("# Note\nClean note.\n", encoding="utf-8")
            corrupt_docx = tmp / "broken.docx"
            with zipfile.ZipFile(corrupt_docx, "w") as zf:
                zf.writestr("not_word.xml", "<x/>")
            bad_md = tmp / "essay.md"
            bad_md.write_text("# Essay\nLine with \u2014 dash.\n", encoding="utf-8")

            prev_state = os.environ.get("MNEMOSINE_STATE_DIR")
            os.environ["MNEMOSINE_STATE_DIR"] = str(state_dir)
            try:
                engine.get_task_guidance("SCOPED_STYLE_KEY em-dash", conversation_id="chat-A", cfg=cfg)
                # 1. FAIL in .java must NOT penalize style or consume state
                subprocess.run([sys.executable, str(pwc)], input=json.dumps({"conversationId": "chat-A", "toolCall": {"args": {"Path": str(bad_java)}}}), text=True, capture_output=True, encoding="utf-8", timeout=10, env=env)
                # 2. PASS in README.md and memory_dir must NOT consume state
                subprocess.run([sys.executable, str(pwc)], input=json.dumps({"conversationId": "chat-A", "toolCall": {"args": {"Path": str(readme)}}}), text=True, capture_output=True, encoding="utf-8", timeout=10, env=env)
                subprocess.run([sys.executable, str(pwc)], input=json.dumps({"conversationId": "chat-A", "toolCall": {"args": {"Path": str(mem_note)}}}), text=True, capture_output=True, encoding="utf-8", timeout=10, env=env)
                # 3. UNVERIFIABLE .docx must NOT penalize or consume state
                subprocess.run([sys.executable, str(pwc)], input=json.dumps({"conversationId": "chat-A", "toolCall": {"args": {"Path": str(corrupt_docx)}}}), text=True, capture_output=True, encoding="utf-8", timeout=10, env=env)
                # 4. Different conversation_id must NOT penalize or consume state
                subprocess.run([sys.executable, str(pwc)], input=json.dumps({"conversationId": "chat-B", "toolCall": {"args": {"Path": str(bad_md)}}}), text=True, capture_output=True, encoding="utf-8", timeout=10, env=env)

                g_intact = engine.get_task_guidance("SCOPED_STYLE_KEY em-dash", record_state=False, cfg=cfg)
                self.assertAlmostEqual(g_intact["antibodies"][0]["utility"], 0.85, places=3)

                # 5. Matching conversation_id + .md deliverable DOES penalize style
                subprocess.run([sys.executable, str(pwc)], input=json.dumps({"conversationId": "chat-A", "toolCall": {"args": {"Path": str(bad_md)}}}), text=True, capture_output=True, encoding="utf-8", timeout=10, env=env)
                g_pen = engine.get_task_guidance("SCOPED_STYLE_KEY em-dash", record_state=False, cfg=cfg)
                self.assertAlmostEqual(g_pen["antibodies"][0]["utility"], 0.80, places=3)
            finally:
                if prev_state is None:
                    os.environ.pop("MNEMOSINE_STATE_DIR", None)
                else:
                    os.environ["MNEMOSINE_STATE_DIR"] = prev_state

    def test_distinct_sessions_no_minute_inflation_and_cloud_day_or_sid_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            today = datetime.now().strftime("%Y-%m-%d")
            yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
            inbox = cfg["inbox_by_compartment"]["technical"]
            inbox.write_text(
                "# Staging Inbox (technical)\n\n"
                f"## [{today} 10:01] note (technical | fact | active | scope: global_rule)\n"
                "- [antibody | technical] Error: MANUAL_SAME_DAY_ERR | Rule: Do not inflate\n\n"
                f"## [{today} 10:02] note (technical | fact | active | scope: global_rule)\n"
                "- [antibody | technical] Error: MANUAL_SAME_DAY_ERR | Rule: Do not inflate\n\n"
                f"## [{yesterday} 09:00] Consolidation (cloud-model | status: pending | confidence: observed_1x)\n"
                "- [antibody | technical] Error: CLOUD_TWO_DAYS_ERR | Rule: Promote across days\n\n"
                f"## [{today} 09:00] Consolidation (cloud-model | status: pending | confidence: observed_1x)\n"
                "- [antibody | technical] Error: CLOUD_TWO_DAYS_ERR | Rule: Promote across days\n\n"
                f"## [{today} 11:00] Consolidation (cloud-model | session: s-alpha | status: pending | confidence: observed_1x)\n"
                "- [antibody | technical] Error: SID_PAIR_ERR | Rule: Promote across sids\n\n"
                f"## [{today} 11:05] Consolidation (cloud-model | session: s-beta | status: pending | confidence: observed_1x)\n"
                "- [antibody | technical] Error: SID_PAIR_ERR | Rule: Promote across sids\n",
                encoding="utf-8",
            )
            dec = consolidator.run_decay_and_promotion(cfg, expiry_days=60, dry_run=False, promote_repeated_l5=True)
            self.assertEqual(dec["l5_promoted"]["antibodies"], 2)
            anti_txt = cfg["antibodies_path"].read_text(encoding="utf-8")
            self.assertNotIn("MANUAL_SAME_DAY_ERR", anti_txt)
            self.assertIn("CLOUD_TWO_DAYS_ERR", anti_txt)
            self.assertIn("SID_PAIR_ERR", anti_txt)

    def test_seen_chunks_ignores_truncated_or_dropped_and_resets_on_initialize(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            tech = cfg["memory_dir"] / "technical"
            (tech / "long_a.md").write_text("# Long A\nSEEN_TRUNC_KEY " + ("alpha " * 200) + "\n", encoding="utf-8")
            (tech / "long_b.md").write_text("# Long B\nSEEN_TRUNC_KEY " + ("beta " * 200) + "\n", encoding="utf-8")
            engine.index_all(cfg=cfg)

            req_small = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "search_memory", "arguments": {"query": "SEEN_TRUNC_KEY", "top_k": 2, "max_tokens": 200}},
            }
            r1 = mcp_server.handle_request(req_small, cfg=cfg)
            self.assertIn("truncated to max_tokens", r1["result"]["content"][0]["text"])
            # Truncated chunk must NOT be cached as delivered
            self.assertEqual(mcp_server._SEEN_CHUNKS, {})

            req_full = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "search_memory", "arguments": {"query": "SEEN_TRUNC_KEY", "top_k": 2, "max_tokens": 1800}},
            }
            mcp_server.handle_request(req_full, cfg=cfg)
            self.assertTrue(mcp_server._SEEN_CHUNKS)
            # initialize resets session cache for next chat
            mcp_server.handle_request({"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {}}, cfg=cfg)
            self.assertEqual(mcp_server._SEEN_CHUNKS, {})

    def test_initial_utility_survives_clean_rebuild_and_symptom_dedup_ignores_rule_column(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            engine.save_fact(
                "technical",
                "consolidation",
                "antibody",
                "FIRST_SYMPTOM_ABC",
                rule="Mention UNIQUE_RULE_PHRASE_XYZ inside rule",
                initial_utility=0.85,
                cfg=cfg,
            )
            # Symptom matching another row's Rule column must NOT be treated as duplicate
            r_other = engine.save_fact(
                "technical",
                "consolidation",
                "antibody",
                "UNIQUE_RULE_PHRASE_XYZ",
                rule="Own distinct rule",
                initial_utility=0.85,
                cfg=cfg,
            )
            self.assertFalse(r_other.get("duplicate", False))
            engine.log_dpo_pair("DPO_REBUILD_KEY", "old", "new", category="style", initial_utility=0.85, cfg=cfg)

            # Wipe DB and rebuild completely from Markdown/JSONL sources
            cfg["db_path"].unlink()
            for suffix in ("-wal", "-shm"):
                p_side = cfg["db_path"].with_name(cfg["db_path"].name + suffix)
                if p_side.exists():
                    p_side.unlink()
            engine.index_all(cfg=cfg, force=True)

            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                u_ant = conn.execute("SELECT utility FROM chunks WHERE text LIKE '%FIRST_SYMPTOM_ABC%'").fetchone()[0]
                u_dpo = conn.execute("SELECT utility FROM chunks WHERE text LIKE '%DPO_REBUILD_KEY%'").fetchone()[0]
            finally:
                conn.close()
            self.assertAlmostEqual(float(u_ant), 0.85, places=3)
            self.assertAlmostEqual(float(u_dpo), 0.85, places=3)

    def test_like_internal_substring_and_score_gap_distinct_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            tech = cfg["memory_dir"] / "technical"
            (tech / "sub.md").write_text("# Sub\nContainer token prefixMIDSUBSTR99suffix here.\n", encoding="utf-8")
            (tech / "multi_a.md").write_text(
                "# Multi A1\nMULTI_GAP_PRIMARY alpha beta.\n\n## Multi A2\nMULTI_GAP_PRIMARY alpha gamma.\n",
                encoding="utf-8",
            )
            (tech / "multi_b.md").write_text("# Multi B\nMULTI_GAP_SECONDARY delta.\n", encoding="utf-8")
            engine.index_all(cfg=cfg)
            with mock.patch.object(engine, "_fts_expr", return_value='"no_fts_hit_zzz"'):
                r_sub = engine.search("midsubstr99", cfg=cfg, record_usage=False)
            self.assertEqual(len(r_sub), 1)
            self.assertIn("sub.md", r_sub[0]["path"])

            r_gap = engine.search("MULTI_GAP_PRIMARY MULTI_GAP_SECONDARY", top_k=5, cfg=cfg, record_usage=False)
            self.assertTrue(any("multi_b.md" in r["path"] for r in r_gap))


if __name__ == "__main__":
    unittest.main()
