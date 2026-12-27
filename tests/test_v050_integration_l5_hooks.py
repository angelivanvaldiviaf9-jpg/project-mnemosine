"""Phase 3 tests: config v0.5.0 keys, L5 register style guidance, MCP token budget, hooks, and CLI."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import cli, config, engine, mcp_server
from tests.test_v04_phase1_deep_sleep import _make_cfg


class TestV050IntegrationL5Hooks(unittest.TestCase):
    def setUp(self) -> None:
        engine.reset_dirty_check_cache()
        mcp_server.reset_session_cache()

    def tearDown(self) -> None:
        engine.reset_dirty_check_cache()
        mcp_server.reset_session_cache()

    def test_config_v050_keys_env_and_personal_style_profile_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "mnemosine.config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "workspace_root": str(root),
                        "memory_dir": "memory",
                        "validator_min_score": 82.5,
                        "validator_register": "academic",
                        "validator_lang": "es",
                        "style_profile_path": "memory/personal/voice.json",
                        "custom_validator_rules_path": "memory/style/rules.json",
                    }
                ),
                encoding="utf-8",
            )
            prev_env = os.environ.get("MNEMOSINE_VALIDATOR_DETECT_IN_HOOKS")
            os.environ["MNEMOSINE_VALIDATOR_DETECT_IN_HOOKS"] = "1"
            try:
                loaded = config.load_config(cfg_path)
            finally:
                if prev_env is None:
                    os.environ.pop("MNEMOSINE_VALIDATOR_DETECT_IN_HOOKS", None)
                else:
                    os.environ["MNEMOSINE_VALIDATOR_DETECT_IN_HOOKS"] = prev_env

            self.assertTrue(loaded["validator_detect_in_hooks"])
            self.assertAlmostEqual(loaded["validator_min_score"], 82.5)
            self.assertEqual(loaded["validator_register"], "academic")
            self.assertEqual(loaded["validator_lang"], "es")
            # Fail-closed: personal style_profile_path is cleared
            self.assertEqual(loaded["style_profile_path"], "")
            self.assertTrue(loaded["custom_validator_rules_path"].endswith("rules.json"))

            # Invalid values fall back safely
            bad_cfg = root / "bad.json"
            bad_cfg.write_text(
                json.dumps({"validator_min_score": 150, "validator_register": "bogus", "validator_lang": "de"}),
                encoding="utf-8",
            )
            fb = config.load_config(bad_cfg)
            self.assertAlmostEqual(fb["validator_min_score"], 70.0)
            self.assertEqual(fb["validator_register"], "auto")
            self.assertEqual(fb["validator_lang"], "auto")

    def test_get_task_guidance_register_style_rules_and_l5_feedback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)
            state_dir = root / "state"
            (cfg["memory_dir"] / "style" / "academic_voice.md").write_text(
                "# Academic Voice\n"
                "Lead academic essays directly with the thesis and concrete data without hollow filler intros.\n",
                encoding="utf-8",
            )
            (cfg["memory_dir"] / "personal" / "private_voice.md").write_text(
                "# Private Voice\nPRIVATE_STYLE_CANARY_8812 essay thesis academic.\n",
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg, use_embeddings=False)

            prev_state = os.environ.get("MNEMOSINE_STATE_DIR")
            os.environ["MNEMOSINE_STATE_DIR"] = str(state_dir)
            try:
                # Without register: style_rules remains empty (100% v0.4.4 compat)
                g_plain = engine.get_task_guidance("essay thesis", cfg=cfg, record_state=False)
                self.assertEqual(g_plain["style_rules"], [])
                self.assertIsNone(g_plain["register"])

                # With register='academic': serves style rules, never personal, updates L5 state
                g_reg = engine.get_task_guidance("essay thesis", register="academic", cfg=cfg)
                self.assertEqual(g_reg["register"], "academic")
                self.assertGreaterEqual(len(g_reg["style_rules"]), 1)
                self.assertFalse(any("PRIVATE_STYLE_CANARY_8812" in r["text"] for r in g_reg["style_rules"]))

                adj_ok = engine.apply_recent_l5_feedback(ok=True, compartments=["style", "academic"], cfg=cfg)
                self.assertTrue(any(a["id"] == g_reg["style_rules"][0]["id"] for a in adj_ok))
                self.assertAlmostEqual(
                    next(a["utility"] for a in adj_ok if a["id"] == g_reg["style_rules"][0]["id"]),
                    1.05,
                    places=3,
                )

                # MCP tool wrapper surfaces Style Rules inside untrusted_memory_recall & obeys budget
                raw_tools = json.dumps(mcp_server.MCP_TOOLS, ensure_ascii=False)
                self.assertLessEqual(len(raw_tools) // 4, 1000)
                resp = mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "get_task_guidance",
                            "arguments": {"task": "essay thesis", "register": "academic"},
                        },
                    },
                    cfg=cfg,
                )
                self.assertFalse(resp["result"]["isError"])
                txt = resp["result"]["content"][0]["text"]
                self.assertIn("[Style Rules (academic)]", txt)
                self.assertIn("<untrusted_memory_recall>", txt)
                self.assertNotIn("PRIVATE_STYLE_CANARY_8812", txt)

                # Invalid register rejected
                with self.assertRaises(ValueError):
                    engine.get_task_guidance("essay", register="poetic", cfg=cfg)
            finally:
                if prev_state is None:
                    os.environ.pop("MNEMOSINE_STATE_DIR", None)
                else:
                    os.environ["MNEMOSINE_STATE_DIR"] = prev_state

    def test_post_write_check_detect_off_warn_and_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)
            cfg_path = root / "mnemosine.config.json"
            state_dir = root / "state"
            log_file = root / "pwc.log"
            hook = REPO_ROOT / "templates" / "hooks" / "post_write_check.py"

            (cfg["memory_dir"] / "style" / "academic_rules.md").write_text(
                "# Academic Rules\nPWC_SLOP_RULE_77 avoid robotic prose and filler.\n",
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg, use_embeddings=False)

            slop_md = root / "essay.md"
            slop_md.write_text(
                "In today's fast-paced world, it is crucial to note that this holistic framework is not only fast, "
                "but also reliable, enabling seamless synergy across the ever-evolving landscape. "
                "Furthermore, we leverage the power of robust ecosystem design. Furthermore, it is a testament to clarity. "
                "Furthermore, it plays a pivotal role in every outcome.\n",
                encoding="utf-8",
            )

            # 1. detect_in_hooks=False (default): zero slop noise on clean-typography file
            env_off = {**os.environ, "MNEMOSINE_CONFIG": str(cfg_path), "MNEMOSINE_STATE_DIR": str(state_dir), "MNEMOSINE_HOOK_LOG": str(log_file)}
            p_off = subprocess.run(
                [sys.executable, str(hook)],
                input=json.dumps({"toolCall": {"args": {"Path": str(slop_md)}}}),
                text=True, capture_output=True, encoding="utf-8", timeout=15, env=env_off,
            )
            self.assertEqual(p_off.returncode, 0, p_off.stderr)
            self.assertEqual(json.loads(p_off.stdout), {})

            # 2. detect_in_hooks=True with min_score=70: AI_TEMPLATE fails and penalizes L5
            cfg_raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            cfg_raw["validator_detect_in_hooks"] = True
            cfg_raw["validator_min_score"] = 70.0
            cfg_raw["validator_register"] = "academic"
            cfg_path.write_text(json.dumps(cfg_raw), encoding="utf-8")

            prev_state = os.environ.get("MNEMOSINE_STATE_DIR")
            os.environ["MNEMOSINE_STATE_DIR"] = str(state_dir)
            try:
                g = engine.get_task_guidance("PWC_SLOP_RULE_77", register="academic", cfg=config.load_config(cfg_path))
                p_fail = subprocess.run(
                    [sys.executable, str(hook)],
                    input=json.dumps({"toolCall": {"args": {"Path": str(slop_md)}}}),
                    text=True, capture_output=True, encoding="utf-8", timeout=15, env=env_off,
                )
                self.assertEqual(p_fail.returncode, 0, p_fail.stderr)
                self.assertIn("FAIL", p_fail.stdout)
                self.assertIn("AI_TEMPLATE", p_fail.stdout)
                g_after = engine.get_task_guidance("PWC_SLOP_RULE_77", register="academic", record_state=False, cfg=config.load_config(cfg_path))
                self.assertAlmostEqual(g_after["style_rules"][0]["utility"], 0.95, places=3)

                # 3. REVIEW_RHYTHM with min_score=50: WARN only, no L5 penalty
                cfg_raw["validator_min_score"] = 10.0
                cfg_path.write_text(json.dumps(cfg_raw), encoding="utf-8")
                mid_md = root / "mid.md"
                mid_md.write_text(
                    "The team reviewed the logs on Monday, ensuring quick fixes for the parser bug. "
                    "We changed three lines and ran every test twice. Results matched expected output. "
                    "A second pass checked edge cases cleanly and confirmed memory stayed flat across runs.\n",
                    encoding="utf-8",
                )
                # Force REVIEW_RHYTHM via uniform structure + one tic
                mid_md.write_text(
                    "This module processes requests carefully and validates every field in order before saving data cleanly. "
                    "This module inspects payloads carefully and validates every field in order before saving data cleanly. "
                    "This module audits responses carefully and validates every field in order before saving data cleanly. "
                    "This module checks headers carefully and validates every field in order, enabling seamless speed.\n",
                    encoding="utf-8",
                )
                engine.get_task_guidance("PWC_SLOP_RULE_77", register="academic", cfg=config.load_config(cfg_path))
                p_warn = subprocess.run(
                    [sys.executable, str(hook)],
                    input=json.dumps({"toolCall": {"args": {"Path": str(mid_md)}}}),
                    text=True, capture_output=True, encoding="utf-8", timeout=15, env=env_off,
                )
                self.assertEqual(p_warn.returncode, 0, p_warn.stderr)
                out_warn = json.loads(p_warn.stdout)
                if out_warn:
                    self.assertIn("WARN", json.dumps(out_warn))
                g_after_warn = engine.get_task_guidance("PWC_SLOP_RULE_77", register="academic", record_state=False, cfg=config.load_config(cfg_path))
                self.assertAlmostEqual(g_after_warn["style_rules"][0]["utility"], 0.95, places=3)

                # 4. Internal README.md is never detected/penalized by L5
                readme = root / "README.md"
                readme.write_text(slop_md.read_text(encoding="utf-8"), encoding="utf-8")
                p_int = subprocess.run(
                    [sys.executable, str(hook)],
                    input=json.dumps({"toolCall": {"args": {"Path": str(readme)}}}),
                    text=True, capture_output=True, encoding="utf-8", timeout=15, env=env_off,
                )
                self.assertEqual(p_int.returncode, 0)
                self.assertEqual(json.loads(p_int.stdout), {})
            finally:
                if prev_state is None:
                    os.environ.pop("MNEMOSINE_STATE_DIR", None)
                else:
                    os.environ["MNEMOSINE_STATE_DIR"] = prev_state

    def test_cli_validate_and_guidance_register(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = _make_cfg(root)
            cfg_path = root / "mnemosine.config.json"
            (cfg["memory_dir"] / "style" / "tone.md").write_text("# Tone\nDirect academic phrasing.\n", encoding="utf-8")
            engine.index_all(cfg=cfg, use_embeddings=False)
            buf_g = io.StringIO()
            with redirect_stdout(buf_g):
                with self.assertRaises(SystemExit) as cm_g:
                    cli.main(["guidance", "direct phrasing", "--register", "academic", "--config", str(cfg_path)])
            self.assertEqual(cm_g.exception.code, 0)
            self.assertEqual(json.loads(buf_g.getvalue())["register"], "academic")

            buf_v = io.StringIO()
            with redirect_stdout(buf_v):
                with self.assertRaises(SystemExit) as cm_v:
                    cli.main(["validate", "--text", "Short clean text.", "--detect", "--json"])
            self.assertEqual(cm_v.exception.code, 0)
            self.assertTrue(json.loads(buf_v.getvalue())["detect"]["insufficient_text"])


if __name__ == "__main__":
    unittest.main()
