"""v0.4.0 Phase 2 tests: Stop/PostToolUse automatic L5 feedback, queue capture, and MCP rule/docstrings."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import engine, mcp_server
from tests.test_v04_phase1_deep_sleep import _make_cfg


class TestV04Phase2HooksFeedback(unittest.TestCase):
    def setUp(self) -> None:
        engine.reset_dirty_check_cache()

    def tearDown(self) -> None:
        engine.reset_dirty_check_cache()

    def test_apply_recent_l5_feedback_is_one_shot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            state_dir = tmp / "state"
            engine.save_fact(
                "technical",
                "consolidation",
                "antibody",
                "L5_ONESHOT_KEY glitch",
                rule="Check output",
                initial_utility=0.85,
                cfg=cfg,
            )
            prev_state = os.environ.get("MNEMOSINE_STATE_DIR")
            os.environ["MNEMOSINE_STATE_DIR"] = str(state_dir)
            try:
                g = engine.get_task_guidance("L5_ONESHOT_KEY glitch", cfg=cfg)
                self.assertEqual(len(g["antibodies"]), 1)
                adj1 = engine.apply_recent_l5_feedback(ok=True, cfg=cfg)
                self.assertEqual(len(adj1), 1)
                self.assertAlmostEqual(adj1[0]["utility"], 0.90, places=3)
                # Second call must be a no-op (already applied)
                adj2 = engine.apply_recent_l5_feedback(ok=False, cfg=cfg)
                self.assertEqual(adj2, [])
            finally:
                if prev_state is None:
                    os.environ.pop("MNEMOSINE_STATE_DIR", None)
                else:
                    os.environ["MNEMOSINE_STATE_DIR"] = prev_state

    def test_post_write_check_triggers_l5_pass_and_fail_feedback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            state_dir = tmp / "state"
            cfg_path = tmp / "mnemosine.config.json"
            engine.save_fact(
                "style",
                "consolidation",
                "antibody",
                "PWC_FEEDBACK_KEY em-dash",
                rule="Avoid em-dash",
                initial_utility=0.85,
                cfg=cfg,
            )
            env = os.environ.copy()
            env["MNEMOSINE_CONFIG"] = str(cfg_path)
            env["MNEMOSINE_STATE_DIR"] = str(state_dir)
            env["MNEMOSINE_HOOK_LOG"] = str(tmp / "pwc.log")
            hook = REPO_ROOT / "templates" / "hooks" / "post_write_check.py"

            clean_md = tmp / "clean.md"
            clean_md.write_text("# Clean\nSimple plain text.\n", encoding="utf-8")
            bad_md = tmp / "bad.md"
            bad_md.write_text("# Bad\nText with \u2014 em-dash.\n", encoding="utf-8")

            prev_state = os.environ.get("MNEMOSINE_STATE_DIR")
            os.environ["MNEMOSINE_STATE_DIR"] = str(state_dir)
            try:
                engine.get_task_guidance("PWC_FEEDBACK_KEY em-dash", cfg=cfg)
                p_ok = subprocess.run(
                    [sys.executable, str(hook)],
                    input=json.dumps({"toolCall": {"args": {"Path": str(clean_md)}}}),
                    text=True, capture_output=True, encoding="utf-8", timeout=15, env=env,
                )
                self.assertEqual(p_ok.returncode, 0)
                g_after_ok = engine.get_task_guidance("PWC_FEEDBACK_KEY em-dash", cfg=cfg)
                self.assertAlmostEqual(g_after_ok["antibodies"][0]["utility"], 0.90, places=3)

                p_fail = subprocess.run(
                    [sys.executable, str(hook)],
                    input=json.dumps({"toolCall": {"args": {"Path": str(bad_md)}}}),
                    text=True, capture_output=True, encoding="utf-8", timeout=15, env=env,
                )
                self.assertEqual(p_fail.returncode, 0)
                self.assertIn("FAIL", p_fail.stdout)
                g_after_fail = engine.get_task_guidance("PWC_FEEDBACK_KEY em-dash", record_state=False, cfg=cfg)
                self.assertAlmostEqual(g_after_fail["antibodies"][0]["utility"], 0.85, places=3)
            finally:
                if prev_state is None:
                    os.environ.pop("MNEMOSINE_STATE_DIR", None)
                else:
                    os.environ["MNEMOSINE_STATE_DIR"] = prev_state

    def test_stop_hook_queues_scrubbed_correction_feedback_and_syncs_public_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp, allow_priv_read=False)
            cfg_path = tmp / "mnemosine.config.json"
            state_dir = tmp / "state"
            engine.save_fact(
                "technical",
                "consolidation",
                "antibody",
                "STOP_FB_KEY glitch",
                rule="Check carefully",
                initial_utility=0.85,
                cfg=cfg,
            )
            pub_fp = cfg["memory_dir"] / "technical" / "ext.md"
            pub_fp.write_text("# Ext\nSTOP_DIRTY_EXT_99 synced on close.\n", encoding="utf-8")
            priv_fp = cfg["memory_dir"] / "personal" / "secret.md"
            priv_fp.write_text("# Priv\nSTOP_PRIV_UNSYNCED_99\n", encoding="utf-8")

            env = os.environ.copy()
            env["MNEMOSINE_CONFIG"] = str(cfg_path)
            env["MNEMOSINE_STATE_DIR"] = str(state_dir)
            stop_hook = REPO_ROOT / "templates" / "hooks" / "stop_session_capture.py"

            prev_state = os.environ.get("MNEMOSINE_STATE_DIR")
            os.environ["MNEMOSINE_STATE_DIR"] = str(state_dir)
            try:
                engine.get_task_guidance("STOP_FB_KEY glitch", cfg=cfg)
                # 1. Short question without complaint must NOT enqueue
                p_q = subprocess.run(
                    [sys.executable, str(stop_hook)],
                    input=json.dumps({"conversationId": "c1", "lastUserInput": "should I fix this?"}),
                    text=True, capture_output=True, encoding="utf-8", timeout=15, env=env,
                )
                self.assertEqual(json.loads(p_q.stdout).get("decision"), "allow")
                q_file = state_dir / "consolidation_queue.jsonl"
                self.assertFalse(q_file.exists())

                # 2. Correction with secret -> enqueues scrubbed, deduplicates, applies -0.05 L5 feedback, syncs public
                payload = {
                    "conversationId": "c1",
                    "lastUserInput": "<USER_REQUEST>don't do that, always remove sk-1234567890abcdefghijklmnop</USER_REQUEST>",
                    "terminationReason": "idle",
                }
                p1 = subprocess.run([sys.executable, str(stop_hook)], input=json.dumps(payload), text=True, capture_output=True, encoding="utf-8", timeout=15, env=env)
                p2 = subprocess.run([sys.executable, str(stop_hook)], input=json.dumps(payload), text=True, capture_output=True, encoding="utf-8", timeout=15, env=env)
                self.assertEqual(json.loads(p1.stdout).get("decision"), "allow")
                self.assertEqual(json.loads(p2.stdout).get("decision"), "allow")
                q_lines = [l for l in q_file.read_text(encoding="utf-8").splitlines() if l.strip()]
                self.assertEqual(len(q_lines), 1)
                self.assertNotIn("sk-1234567890abcdefghijklmnop", q_lines[0])
                self.assertIn("[REDACTED_SECRET]", q_lines[0])

                g_after = engine.get_task_guidance("STOP_FB_KEY glitch", record_state=False, cfg=cfg)
                self.assertAlmostEqual(g_after["antibodies"][0]["utility"], 0.80, places=3)

                # Public external edit synced; personal DB never touched
                r_pub = engine.search("STOP_DIRTY_EXT_99", cfg=cfg, dirty_cooldown=0.0, record_usage=False)
                self.assertTrue(any("STOP_DIRTY_EXT_99" in r["text"] for r in r_pub))
                self.assertFalse(cfg["personal_db_path"].exists())
            finally:
                if prev_state is None:
                    os.environ.pop("MNEMOSINE_STATE_DIR", None)
                else:
                    os.environ["MNEMOSINE_STATE_DIR"] = prev_state

    def test_mcp_save_fact_rule_and_imperative_docstrings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            r = mcp_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "save_fact",
                        "arguments": {
                            "compartment": "technical",
                            "project": "mcp_test",
                            "type": "antibody",
                            "content": "MCP_RULE_KEY failure",
                            "rule": "Verify MCP rule passed through",
                        },
                    },
                },
                cfg=cfg,
            )
            self.assertFalse(r["result"]["isError"])
            self.assertIn("Verify MCP rule passed through", cfg["antibodies_path"].read_text(encoding="utf-8"))

            descs = {t["name"]: t["description"] for t in mcp_server.MCP_TOOLS}
            self.assertIn("Call FIRST", descs["search_index"])
            self.assertIn("Call BEFORE drafting", descs["get_task_guidance"])
            self.assertIn("Call AFTER user corrections", descs["save_fact"])
            self.assertIn("Call when closing", descs["save_episode"])


if __name__ == "__main__":
    unittest.main()
