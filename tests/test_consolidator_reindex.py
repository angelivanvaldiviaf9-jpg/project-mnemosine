"""Regression tests for immediate SQLite reindex after consolidation and decay."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import consolidator, engine
from mnemosine.config import load_config


def _setup_workspace(ws: Path) -> tuple[Path, dict]:
    mem = ws / "memory"
    (mem / "technical").mkdir(parents=True, exist_ok=True)
    (mem / "style").mkdir(parents=True, exist_ok=True)
    (mem / "academic").mkdir(parents=True, exist_ok=True)
    (mem / "personal").mkdir(parents=True, exist_ok=True)
    (mem / "style" / "writing-style.md").write_text(
        "# Writing Style\n- SIBLING_STYLE_MARKER always active in workspace.\n",
        encoding="utf-8",
    )

    cfg_path = ws / "mnemosine.test.json"
    cfg_path.write_text(
        json.dumps(
            {
                "workspace_root": str(ws),
                "memory_dir": "memory",
                "db_path": "pub.db",
                "personal_db_path": "priv.db",
                "inbox_by_compartment": {
                    "style": "memory/style/inbox.md",
                    "technical": "memory/technical/inbox.md",
                    "academic": "memory/academic/inbox.md",
                    "personal": "memory/personal/inbox.md",
                },
                "use_embeddings": False,
                "compartments": {
                    "style": ["style/"],
                    "academic": ["academic/"],
                    "personal": ["personal/"],
                    "technical": ["technical/"],
                },
            }
        ),
        encoding="utf-8",
    )
    return cfg_path, load_config(cfg_path)


class TestConsolidatorReindex(unittest.TestCase):
    def test_append_to_inbox_and_cli_apply_json_searchable_on_existing_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            cfg_path, cfg = _setup_workspace(ws)
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            self.assertTrue(cfg["db_path"].exists())

            res = consolidator.append_to_inbox(
                "unit-test",
                {
                    "new_facts": [
                        {
                            "compartment": "technical",
                            "project": "reindex_check",
                            "fact": "CONSOL_IMMEDIATE_ALPHA unique verification rule",
                            "scope": "one_off",
                        }
                    ],
                    "dpo_pairs": [],
                    "antibodies": [],
                },
                cfg,
            )
            self.assertGreaterEqual(res["chunks_reindexed"], 1)

            hits = engine.search(
                "CONSOL_IMMEDIATE_ALPHA",
                cfg=cfg,
                use_embeddings=False,
                record_usage=False,
            )
            self.assertEqual(len(hits), 1)
            self.assertIn("CONSOL_IMMEDIATE_ALPHA", hits[0]["text"])

            # Also verify CLI --apply-json end-to-end
            cli_payload = json.dumps(
                {
                    "new_facts": [
                        {
                            "compartment": "technical",
                            "project": "cli_check",
                            "fact": "CONSOL_CLI_BETA immediate index verification",
                            "scope": "one_off",
                        }
                    ],
                    "dpo_pairs": [],
                    "antibodies": [],
                }
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SRC_DIR / "mnemosine" / "consolidator.py"),
                    "--config",
                    str(cfg_path),
                    "--apply-json",
                    cli_payload,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            hits_cli = engine.search(
                "CONSOL_CLI_BETA",
                cfg=cfg,
                use_embeddings=False,
                record_usage=False,
            )
            self.assertEqual(len(hits_cli), 1)

    def test_append_to_inbox_when_db_missing_preserves_sibling_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            _, cfg = _setup_workspace(ws)
            self.assertFalse(cfg["db_path"].exists())

            consolidator.append_to_inbox(
                "cold-start",
                {
                    "new_facts": [
                        {
                            "compartment": "technical",
                            "project": "cold",
                            "fact": "CONSOL_COLD_START_GAMMA rule",
                            "scope": "one_off",
                        }
                    ],
                    "dpo_pairs": [],
                    "antibodies": [],
                },
                cfg,
            )

            hits_new = engine.search("CONSOL_COLD_START_GAMMA", cfg=cfg, use_embeddings=False, record_usage=False)
            hits_sibling = engine.search("SIBLING_STYLE_MARKER", cfg=cfg, use_embeddings=False, record_usage=False)
            self.assertEqual(len(hits_new), 1)
            self.assertEqual(len(hits_sibling), 1)

    def test_decay_updates_sqlite_validity_to_historical_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            _, cfg = _setup_workspace(ws)
            inbox = ws / "memory" / "technical" / "inbox.md"
            old_date = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
            inbox.write_text(
                "# Staging Inbox (technical)\n\n"
                f"## [{old_date} 10:00] legacy (technical | fact | active | scope: one_off)\n"
                "- DECAY_SYNC_OMEGA temporary note\n",
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)

            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                before = conn.execute(
                    "SELECT validity FROM chunks WHERE text LIKE '%DECAY_SYNC_OMEGA%'"
                ).fetchone()
            finally:
                conn.close()
            self.assertIsNotNone(before)
            self.assertEqual(before[0], "active")

            dec = consolidator.run_decay_and_promotion(cfg, expiry_days=60, dry_run=False)
            self.assertEqual(dec["expired"], 1)
            self.assertGreaterEqual(dec["chunks_reindexed"], 1)

            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                after = conn.execute(
                    "SELECT validity FROM chunks WHERE text LIKE '%DECAY_SYNC_OMEGA%'"
                ).fetchone()
            finally:
                conn.close()
            self.assertIsNotNone(after)
            self.assertEqual(after[0], "historical")

    def test_append_to_inbox_allow_personal_and_db_failure_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            _, cfg = _setup_workspace(ws)
            priv_inbox = ws / "memory" / "personal" / "inbox.md"
            res = consolidator.append_to_inbox(
                "personal-cold",
                {
                    "new_facts": [
                        {
                            "compartment": "personal",
                            "project": "priv",
                            "fact": "CONSOL_PERSONAL_DELTA isolated secret fact",
                            "scope": "one_off",
                        }
                    ],
                    "dpo_pairs": [],
                    "antibodies": [],
                },
                cfg,
                allow_personal=True,
            )
            self.assertGreaterEqual(res["chunks_reindexed"], 1)
            self.assertEqual(
                engine.search("CONSOL_PERSONAL_DELTA", cfg=cfg, include_personal=False, use_embeddings=False),
                [],
            )
            priv_hits = engine.search(
                "CONSOL_PERSONAL_DELTA",
                cfg={**cfg, "allow_personal_read": True},
                compartments=["personal"],
                include_personal=True,
                use_embeddings=False,
                record_usage=False,
            )
            self.assertEqual(len(priv_hits), 1)
            self.assertTrue(priv_inbox.exists())

            # Point db_path to a directory to simulate DB failure -> must NOT write technical/inbox.md
            bad_cfg = dict(cfg)
            bad_db_dir = ws / "bad_pub_db_dir"
            bad_db_dir.mkdir()
            bad_cfg["db_path"] = bad_db_dir
            tech_inbox = ws / "memory" / "technical" / "inbox.md"
            self.assertFalse(tech_inbox.exists())
            with self.assertRaises(sqlite3.OperationalError):
                consolidator.append_to_inbox(
                    "db-fail",
                    {
                        "new_facts": [
                            {
                                "compartment": "technical",
                                "project": "fail",
                                "fact": "SHOULD_NOT_WRITE_MD",
                                "scope": "one_off",
                            }
                        ],
                        "dpo_pairs": [],
                        "antibodies": [],
                    },
                    bad_cfg,
                )
            self.assertFalse(tech_inbox.exists())

    def test_decay_db_failure_does_not_mark_historical(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            _, cfg = _setup_workspace(ws)
            inbox = ws / "memory" / "technical" / "inbox.md"
            old_date = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
            inbox.write_text(
                "# Staging Inbox (technical)\n\n"
                f"## [{old_date} 10:00] legacy (technical | fact | active | scope: one_off)\n"
                "- DECAY_FAIL_ROLLBACK\n",
                encoding="utf-8",
            )
            bad_cfg = dict(cfg)
            bad_db_dir = ws / "bad_decay_db"
            bad_db_dir.mkdir()
            bad_cfg["db_path"] = bad_db_dir
            with self.assertRaises(sqlite3.OperationalError):
                consolidator.run_decay_and_promotion(bad_cfg, expiry_days=60, dry_run=False)
            self.assertNotIn("[historical]", inbox.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
