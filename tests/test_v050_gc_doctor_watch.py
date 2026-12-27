"""Phase D tests: mnemosine gc, enhanced 11-check doctor, and stdlib watch polling."""

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import cli, engine, maintenance
from tests.test_v04_phase1_deep_sleep import _make_cfg


class TestV050GcDoctorWatch(unittest.TestCase):
    def setUp(self) -> None:
        engine.reset_dirty_check_cache()

    def tearDown(self) -> None:
        engine.reset_dirty_check_cache()

    def test_gc_dry_run_apply_l5_archive_near_dups_and_orphan_prune(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as td_tmp:
            tmp = Path(td)
            cfg = _make_cfg(tmp, allow_priv_read=False)
            cfg_path = tmp / "mnemosine.config.json"

            # 1. Near-duplicate public docs (>= 20 normalized content tokens, Jaccard >= 0.82)
            shared = " ".join(f"architecture_term_{i}" for i in range(28))
            (cfg["memory_dir"] / "technical" / "dup_a.md").write_text(f"# Alpha\n{shared} unique_a.\n", encoding="utf-8")
            (cfg["memory_dir"] / "technical" / "dup_b.md").write_text(f"# Beta\n{shared} unique_b.\n", encoding="utf-8")
            # 2. Personal note must never be archived or reported in near_duplicates
            (cfg["memory_dir"] / "personal" / "priv.md").write_text(f"# Priv\n{shared} SECRET_PRIV_GC_99.\n", encoding="utf-8")
            # 3. Low-utility unused antibody
            engine.save_fact(
                "technical", "gc_test", "antibody", "GC_LOW_UTIL_SYMPTOM failure",
                rule="Stale rule", initial_utility=0.40, cfg=cfg,
            )
            engine.index_all(cfg=cfg, use_embeddings=False)

            # Build fake temp state root with 1 orphan (dead db_path) and 1 active queue dir (no meta)
            state_root = Path(td_tmp) / "mnemosine_state"
            orphan = state_root / "dead_hash_01"
            orphan.mkdir(parents=True)
            (orphan / "runtime_meta.json").write_text(json.dumps({"db_path": str(tmp / "nonexistent.db")}), encoding="utf-8")
            (orphan / "mcp_telemetry.jsonl").write_text("{}\n", encoding="utf-8")
            keep_queue = state_root / "keep_queue_02"
            keep_queue.mkdir(parents=True)
            (keep_queue / "consolidation_queue.jsonl").write_text('{"text":"keep"}\n', encoding="utf-8")

            with mock.patch.object(maintenance.tempfile, "gettempdir", return_value=str(td_tmp)):
                dry = maintenance.run_gc(cfg, dry_run=True, min_utility=0.55, prune_runtime_state=True)
                self.assertEqual(dry["l5_archived_count"], 1)
                self.assertGreaterEqual(len(dry["near_duplicates"]), 1)
                self.assertTrue(dry["near_duplicates"][0]["suggestion"].startswith("supersedes: pub:"))
                self.assertNotIn("SECRET_PRIV_GC_99", json.dumps(dry))
                self.assertEqual(dry["runtime_state"]["orphan_runtime_dirs_found"], 1)
                self.assertEqual(dry["runtime_state"]["orphan_runtime_dirs_pruned"], 0)
                self.assertTrue(orphan.exists())

                buf = io.StringIO()
                with redirect_stdout(buf):
                    with self.assertRaises(SystemExit) as cm:
                        cli.main(["gc", "--config", str(cfg_path), "--prune-runtime-state", "--json"])
                self.assertEqual(cm.exception.code, 0)
                real = json.loads(buf.getvalue())

            self.assertEqual(real["l5_archived_count"], 1)
            self.assertTrue(real["public_db"]["compacted"])
            self.assertEqual(real["runtime_state"]["orphan_runtime_dirs_pruned"], 1)
            self.assertFalse(orphan.exists())
            self.assertTrue(keep_queue.exists())

            # Archived antibody is now validity='historical' (never deleted!)
            hits = engine.search("GC_LOW_UTIL_SYMPTOM", include_history=True, cfg=cfg, record_usage=False)
            self.assertTrue(any(h["validity"] == "historical" for h in hits))

    def test_doctor_11_checks_table_and_symlink_violation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            cfg_path = tmp / "mnemosine.config.json"
            (cfg["memory_dir"] / "technical" / "doc.md").write_text("# Doc\ndoctor_v05_ok.\n", encoding="utf-8")
            (cfg["memory_dir"] / "personal" / "secret.md").write_text("# Secret\nPRIVATE_DOC_99.\n", encoding="utf-8")
            engine.index_all(cfg=cfg, use_embeddings=False)

            buf_j = io.StringIO()
            with redirect_stdout(buf_j):
                with self.assertRaises(SystemExit) as cm_j:
                    cli.main(["doctor", "--config", str(cfg_path), "--json"])
            self.assertEqual(cm_j.exception.code, 0, buf_j.getvalue())
            report = json.loads(buf_j.getvalue())
            self.assertTrue(report["ok"])
            self.assertEqual(len(report["checks"]), 11)
            names = {c["name"] for c in report["checks"]}
            self.assertTrue({"db_health_and_fts5", "mcp_tools_budget", "memory_symlink_isolation", "hook_latency_and_runtime_state"}.issubset(names))
            self.assertLessEqual(report["summary"]["mcp_tools_tokens_est"], 1000)

            buf_t = io.StringIO()
            with redirect_stdout(buf_t):
                with self.assertRaises(SystemExit) as cm_t:
                    cli.main(["doctor", "--config", str(cfg_path)])
            self.assertEqual(cm_t.exception.code, 0)
            self.assertIn("public_db", buf_t.getvalue())
            self.assertIn("mcp_tools_tok", buf_t.getvalue())

            # Symlink from style/ -> personal/ must fail memory_symlink_isolation
            bad_link = cfg["memory_dir"] / "style" / "leak.md"
            try:
                os.symlink(cfg["memory_dir"] / "personal" / "secret.md", bad_link)
            except OSError:
                pass
            else:
                sym = maintenance.check_memory_symlinks(cfg)
                self.assertFalse(sym["ok"])
                self.assertTrue(any("personal" in v for v in sym["violations"]))

    def test_watch_incremental_sync_and_personal_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp, allow_priv_read=False)
            cfg_path = tmp / "mnemosine.config.json"
            doc = cfg["memory_dir"] / "technical" / "live.md"
            doc.write_text("# Live\ninitial_watch_token.\n", encoding="utf-8")
            engine.index_all(cfg=cfg, use_embeddings=False)

            doc.write_text("# Live\nupdated_watch_token_v05.\n", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                with self.assertRaises(SystemExit) as cm:
                    cli.main(["watch", "--config", str(cfg_path), "--interval", "0.05", "--max-cycles", "2"])
            self.assertEqual(cm.exception.code, 0)
            self.assertIn("public_synced", buf.getvalue())
            hits = engine.search("updated_watch_token_v05", cfg=cfg, dirty_cooldown=0.0, record_usage=False)
            self.assertEqual(len(hits), 1)

            # Fail-closed when watching personal without opt-in
            with self.assertRaises(PermissionError):
                maintenance.watch_memory(cfg, interval_sec=0.05, max_cycles=1, include_personal=True)


if __name__ == "__main__":
    unittest.main()
