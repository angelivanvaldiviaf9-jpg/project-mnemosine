"""v0.4.0 Phase 2 tests: L5 deduplication, safe opt-in promotion, and cross-session promotion at 0.85 utility."""

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import consolidator, engine
from tests.test_v04_phase1_deep_sleep import _make_cfg


class TestV04Phase2L5Promotion(unittest.TestCase):
    def setUp(self) -> None:
        engine.reset_dirty_check_cache()

    def tearDown(self) -> None:
        engine.reset_dirty_check_cache()

    def test_antibody_and_dpo_dedup_preserve_rule_monotonic_id_and_initial_utility(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            r1 = engine.save_fact(
                "technical",
                "consolidation",
                "antibody",
                "Missing newline before EOF broke parser",
                rule="Always end files with newline",
                scope="global_rule",
                initial_utility=0.85,
                cfg=cfg,
            )
            self.assertFalse(r1.get("duplicate", False))
            self.assertIn("Always end files with newline", cfg["antibodies_path"].read_text(encoding="utf-8"))

            r2 = engine.save_fact(
                "technical",
                "consolidation",
                "antibody",
                "missing newline before eof broke parser",
                rule="Duplicate rule",
                scope="global_rule",
                cfg=cfg,
            )
            self.assertTrue(r2.get("duplicate", False))
            self.assertEqual(r2["chunks_reindexed"], 0)

            d1 = engine.log_dpo_pair("Use tabs", "tabs", "4 spaces", category="style", initial_utility=0.85, cfg=cfg)
            self.assertEqual(d1["id"], "dpo-001")
            self.assertFalse(d1.get("duplicate", False))
            d_dup = engine.log_dpo_pair("use tabs", "different bad", "4 spaces", category="style", cfg=cfg)
            self.assertTrue(d_dup.get("duplicate", False))
            self.assertEqual(d_dup["id"], "dpo-001")
            d2 = engine.log_dpo_pair("Use single quotes", "single", "double", category="style", cfg=cfg)
            self.assertEqual(d2["id"], "dpo-002")

            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                u_ant = conn.execute("SELECT utility FROM chunks WHERE text LIKE '%Missing newline%'").fetchone()[0]
                u_dpo = conn.execute("SELECT utility FROM chunks WHERE text LIKE '%Use tabs%'").fetchone()[0]
            finally:
                conn.close()
            self.assertAlmostEqual(float(u_ant), 0.85, places=3)
            self.assertAlmostEqual(float(u_dpo), 0.85, places=3)

    def test_append_to_inbox_staging_default_and_opt_in_promote_l5(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            engine.index_all(cfg=cfg)
            payload = {
                "new_facts": [{"compartment": "technical", "project": "p1", "fact": "fact one", "scope": "global_rule"}],
                "dpo_pairs": [
                    {
                        "category": "style",
                        "prompt": "EMDASH_PROMOTE_KEY prose formatting",
                        "rejected": "text with em-dash",
                        "chosen": "clean prose without em-dash",
                    }
                ],
                "antibodies": [
                    {
                        "area": "technical",
                        "error": "EMDASH_PROMOTE_KEY broke docx check",
                        "rule": "Run validator before delivery",
                    }
                ],
            }

            # Default promote_l5=False keeps everything in staging pending (anti-poisoning)
            res_def = consolidator.append_to_inbox("sess-a", payload, cfg)
            self.assertEqual(res_def["dpo_promoted"], 0)
            self.assertEqual(res_def["antibodies_promoted"], 0)
            g_def = engine.get_task_guidance("EMDASH_PROMOTE_KEY prose docx", record_state=False, cfg=cfg)
            self.assertEqual(g_def["dpo_pairs"], [])
            self.assertEqual(g_def["antibodies"], [])

            # Explicit promote_l5=True promotes active DPO + antibody at utility=0.85
            res_pro = consolidator.append_to_inbox("sess-b", payload, cfg, promote_l5=True)
            self.assertEqual(res_pro["dpo_promoted"], 1)
            self.assertEqual(res_pro["antibodies_promoted"], 1)
            g_pro = engine.get_task_guidance("EMDASH_PROMOTE_KEY prose docx", record_state=False, cfg=cfg)
            self.assertEqual(len(g_pro["dpo_pairs"]), 1)
            self.assertEqual(len(g_pro["antibodies"]), 1)
            self.assertAlmostEqual(g_pro["dpo_pairs"][0]["utility"], 0.85, places=3)
            self.assertAlmostEqual(g_pro["antibodies"][0]["utility"], 0.85, places=3)

            # Second promote_l5 call deduplicates cleanly
            res_dup = consolidator.append_to_inbox("sess-c", payload, cfg, promote_l5=True)
            self.assertEqual(res_dup["dpo_promoted"], 0)
            self.assertEqual(res_dup["antibodies_promoted"], 0)

    def test_decay_promotes_only_distinct_sessions_at_least_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            today = datetime.now().strftime("%Y-%m-%d")
            inbox = cfg["inbox_by_compartment"]["technical"]
            inbox.write_text(
                "# Staging Inbox (technical)\n\n"
                f"## [{today} 10:00] Consolidation (same-sess | status: pending | confidence: observed_1x)\n"
                "- [antibody | technical] Error: SAME_SESS_ONLY_ERR | Rule: Ignored rule\n"
                "- [antibody | technical] Error: SAME_SESS_ONLY_ERR | Rule: Ignored rule\n\n"
                f"## [{today} 11:00] Consolidation (sess-one | status: pending | confidence: observed_1x)\n"
                "- [antibody | technical] Error: CROSS_SESS_ERR_77 | Rule: Always verify port\n"
                "- [dpo | technical] Prompt: CROSS_DPO_77 style | REJECTED: bad choice | -> APPROVED: good choice\n\n"
                f"## [{today} 12:00] Consolidation (sess-two | status: pending | confidence: observed_1x)\n"
                "- [antibody | technical] Error: CROSS_SESS_ERR_77 | Rule: Always verify port\n"
                "- [dpo | technical] Prompt: CROSS_DPO_77 style | REJECTED: bad choice -> APPROVED: good choice\n",
                encoding="utf-8",
            )
            # Clean up separator typo in line above
            inbox.write_text(
                inbox.read_text(encoding="utf-8").replace("REJECTED: bad choice | ->", "REJECTED: bad choice ->"),
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg)
            dec = consolidator.run_decay_and_promotion(cfg, expiry_days=60, dry_run=False, promote_repeated_l5=True)
            self.assertEqual(dec["l5_promoted"]["antibodies"], 1)
            self.assertEqual(dec["l5_promoted"]["dpo"], 1)
            anti_txt = cfg["antibodies_path"].read_text(encoding="utf-8") if cfg["antibodies_path"].exists() else ""
            self.assertIn("CROSS_SESS_ERR_77", anti_txt)
            self.assertNotIn("SAME_SESS_ONLY_ERR", anti_txt)
            g = engine.get_task_guidance("CROSS_SESS_ERR_77 CROSS_DPO_77", record_state=False, cfg=cfg)
            self.assertEqual(len(g["antibodies"]), 1)
            self.assertEqual(len(g["dpo_pairs"]), 1)
            self.assertAlmostEqual(g["antibodies"][0]["utility"], 0.85, places=3)


if __name__ == "__main__":
    unittest.main()
