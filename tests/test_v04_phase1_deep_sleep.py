"""v0.4.0 Phase 1 (Deep Sleep) tests: schema v3, write_tx, dirty-check, active-first, score-gap, and seen_chunks."""

import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import engine
from mnemosine.config import load_config


def _make_cfg(tmp: Path, *, allow_priv_read: bool = False, allow_priv_write: bool = False) -> dict:
    mem = tmp / "memory"
    for sub in ("style", "technical", "academic", "personal"):
        (mem / sub).mkdir(parents=True, exist_ok=True)
    cfg_path = tmp / "mnemosine.config.json"
    cfg_data = {
        "workspace_root": str(tmp),
        "memory_dir": "memory",
        "db_path": "pub.db",
        "personal_db_path": "priv.db",
        "inbox_by_compartment": {
            "style": "memory/style/inbox.md",
            "technical": "memory/technical/inbox.md",
            "academic": "memory/academic/inbox.md",
            "personal": "memory/personal/inbox.md",
        },
        "antibodies_path": "memory/technical/antibodies.md",
        "dpo_dataset_path": "memory/technical/dpo_dataset.jsonl",
        "episodes_path": "memory/technical/episodes.md",
        "tasks_path": "tasks.md",
        "use_embeddings": False,
        "allow_personal_read": allow_priv_read,
        "allow_personal_write": allow_priv_write,
        "compartments": {"style": ["style/"], "technical": ["technical/"], "academic": ["academic/"], "personal": ["personal/"]},
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    (tmp / "tasks.md").write_text("# Tasks\n", encoding="utf-8")
    return load_config(cfg_path)


class TestV04Phase1DeepSleep(unittest.TestCase):
    def setUp(self) -> None:
        engine.reset_dirty_check_cache()

    def tearDown(self) -> None:
        engine.reset_dirty_check_cache()

    def test_v2_to_v3_migration_adds_mtime_ns_and_size(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "legacy_v2.db"
            raw = sqlite3.connect(str(db))
            raw.executescript(
                "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "CREATE TABLE files (path TEXT PRIMARY KEY, compartment TEXT NOT NULL, sha256 TEXT NOT NULL, "
                "mtime REAL NOT NULL, doc_date TEXT NOT NULL, validity TEXT NOT NULL);"
                "INSERT INTO files VALUES ('a.md', 'technical', 'abc', 1.0, '2026-12-01', 'active');"
                "PRAGMA user_version = 2;"
            )
            raw.commit()
            raw.close()

            conn = engine.connect_db(db)
            try:
                ver = conn.execute("PRAGMA user_version;").fetchone()[0]
                fcols = {r["name"] for r in conn.execute("PRAGMA table_info(files);").fetchall()}
                row = conn.execute("SELECT mtime_ns, size FROM files WHERE path='a.md'").fetchone()
            finally:
                conn.close()
            self.assertEqual(ver, 3)
            self.assertIn("mtime_ns", fcols)
            self.assertIn("size", fcols)
            self.assertEqual((row["mtime_ns"], row["size"]), (0, 0))

    def test_write_tx_rollback_and_chained_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "tx.db"
            conn = engine.connect_db(db)
            try:
                with engine.write_tx(conn):
                    conn.execute("INSERT INTO meta (key, value) VALUES ('k1', 'v1')")
                with self.assertRaises(RuntimeError):
                    with engine.write_tx(conn):
                        conn.execute("INSERT INTO meta (key, value) VALUES ('k2', 'v2')")
                        raise RuntimeError("boom")
                with engine.write_tx(conn):
                    conn.execute("INSERT INTO meta (key, value) VALUES ('k3', 'v3')")
                rows = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            finally:
                conn.close()
            self.assertEqual(rows.get("k1"), "v1")
            self.assertNotIn("k2", rows)
            self.assertEqual(rows.get("k3"), "v3")

            # Concurrent writers using write_tx must not hit transaction errors
            errors: list[Exception] = []

            def _worker(idx: int) -> None:
                c = engine.connect_db(db)
                try:
                    for j in range(5):
                        with engine.write_tx(c):
                            c.execute(
                                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                                (f"w{idx}_{j}", "ok"),
                            )
                except Exception as exc:
                    errors.append(exc)
                finally:
                    c.close()

            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])

    def test_dirty_check_detects_edit_new_and_single_delete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            f1 = cfg["memory_dir"] / "technical" / "doc1.md"
            f2 = cfg["memory_dir"] / "technical" / "doc2.md"
            f3 = cfg["memory_dir"] / "technical" / "doc3.md"
            f4 = cfg["memory_dir"] / "technical" / "doc4.md"
            f5 = cfg["memory_dir"] / "technical" / "doc5.md"
            for i, fp in enumerate((f1, f2, f3, f4, f5), 1):
                fp.write_text(f"# Doc {i}\nALPHA_INIT_{i} baseline content.\n", encoding="utf-8")
            engine.index_all(cfg=cfg)

            # External edit
            f1.write_text("# Doc 1\nBRAVO_EDITED_991 updated content.\n", encoding="utf-8")
            # External new file
            fnew = cfg["memory_dir"] / "technical" / "new_note.md"
            fnew.write_text("# New Note\nCHARLIE_NEW_882 added externally.\n", encoding="utf-8")
            # External single delete (1/5 <= 25% purge guard)
            f5.unlink()

            # Cooldown=0 triggers dirty check immediately in search()
            res_edit = engine.search("BRAVO_EDITED_991", cfg=cfg, dirty_cooldown=0.0, record_usage=False)
            self.assertTrue(any("BRAVO_EDITED_991" in r["text"] for r in res_edit))
            res_new = engine.search("CHARLIE_NEW_882", cfg=cfg, dirty_cooldown=0.0, record_usage=False)
            self.assertTrue(any("CHARLIE_NEW_882" in r["text"] for r in res_new))
            res_del = engine.search("ALPHA_INIT_5", cfg=cfg, dirty_cooldown=0.0, record_usage=False)
            self.assertEqual(res_del, [])

            # Also verify get_details and get_task_guidance trigger dirty sync
            anti = cfg["antibodies_path"]
            anti.write_text(
                "# Antibodies\n\n| ID | Area | Failure | Rule |\n|---|---|---|---|\n"
                "| ANT-901 | technical | DIRTY_ANTI_XYZ glitch | Fix it cleanly |\n",
                encoding="utf-8",
            )
            guidance = engine.get_task_guidance("DIRTY_ANTI_XYZ glitch", cfg=cfg, dirty_cooldown=0.0)
            self.assertTrue(any("ANT-901" in a["text"] for a in guidance["antibodies"]))

            target_uid = res_edit[0]["uid"]
            f1.write_text("# Doc 1\nDELTA_DETAIL_773 refreshed.\n", encoding="utf-8")
            det = engine.get_details([target_uid], cfg=cfg, dirty_cooldown=0.0)
            # Old UID replaced after edit; verify DB now has DELTA_DETAIL_773
            self.assertEqual(det, [])
            det_after = engine.search("DELTA_DETAIL_773", cfg=cfg, dirty_cooldown=0.0, record_usage=False)
            self.assertTrue(any("DELTA_DETAIL_773" in r["text"] for r in det_after))

    def test_dirty_check_purge_guard_fail_soft_and_no_personal_stat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp, allow_priv_read=False)
            tech = cfg["memory_dir"] / "technical"
            priv = cfg["memory_dir"] / "personal"
            for i in range(4):
                (tech / f"t{i}.md").write_text(f"# T{i}\nKEEP_PURGE_{i} note.\n", encoding="utf-8")
            priv_file = priv / "secret.md"
            priv_file.write_text("# Secret\nPRIVATE_STAT_CANARY\n", encoding="utf-8")
            engine.index_all(cfg=cfg)

            # Delete 3/4 files -> purge guard (>25%) must refuse deleting them
            for i in range(3):
                (tech / f"t{i}.md").unlink()
            res_kept = engine.search("KEEP_PURGE_0", cfg=cfg, dirty_cooldown=0.0, record_usage=False)
            self.assertTrue(any("KEEP_PURGE_0" in r["text"] for r in res_kept))

            # Spy on Path.stat to ensure personal/ is NEVER statted when include_personal=False
            orig_stat = Path.stat
            statted_personal: list[str] = []

            def _spy_stat(self_p: Path, *args, **kwargs):
                s = str(self_p).replace("\\", "/").lower()
                if "/personal/" in s or s.endswith("/personal"):
                    statted_personal.append(s)
                return orig_stat(self_p, *args, **kwargs)

            with mock.patch.object(Path, "stat", _spy_stat):
                engine.reset_dirty_check_cache()
                engine.search("KEEP_PURGE_3", cfg=cfg, include_personal=False, dirty_cooldown=0.0, record_usage=False)
            self.assertEqual(statted_personal, [])

            # Fail-soft when connect_db raises OperationalError during dirty sync
            (tech / "t3.md").write_text("# T3\nMODIFIED_LOCKED_FILE\n", encoding="utf-8")
            with mock.patch.object(engine, "connect_db", side_effect=sqlite3.OperationalError("database is locked")):
                res_fs = engine.search("KEEP_PURGE_3", cfg=cfg, dirty_cooldown=0.0, record_usage=False)
            self.assertTrue(any("KEEP_PURGE_3" in r["text"] for r in res_fs))

    def test_active_first_defaults_and_score_gap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            tech = cfg["memory_dir"] / "technical"
            (tech / "active_main.md").write_text(
                "# Orbital Protocol\nDate: 2026-12-01 | Status: active | scope: global_rule\n"
                "Orbital protocol calibration alpha beta gamma delta.\n",
                encoding="utf-8",
            )
            (tech / "old_sup.md").write_text(
                "# Orbital Protocol Old [superseded]\nDate: 2026-01-01 | Status: superseded | scope: one_off\n"
                "Orbital protocol calibration legacy.\n",
                encoding="utf-8",
            )
            (tech / "old_hist.md").write_text(
                "# Orbital Protocol Hist [historical]\nDate: 2026-01-01 | Status: historical | scope: one_off\n"
                "Orbital protocol calibration archived.\n",
                encoding="utf-8",
            )
            (tech / "hist_only.md").write_text(
                "# Legacy Only [historical]\nDate: 2026-01-01 | Status: historical | scope: one_off\n"
                "UNIQ_HIST_ONLY_991 archived note.\n",
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg)

            # Default excludes superseded and omits historical when strong active exists
            r_def = engine.search("orbital protocol calibration", cfg=cfg, record_usage=False)
            self.assertTrue(r_def)
            self.assertTrue(all(r["validity"] == "active" for r in r_def))

            # include_history=True brings back superseded and historical
            r_hist = engine.search("orbital protocol calibration", include_history=True, top_k=5, cfg=cfg, record_usage=False)
            vals = {r["validity"] for r in r_hist}
            self.assertIn("superseded", vals)
            self.assertIn("historical", vals)

            # Fallback returns historical when NO strong active exists
            r_only_hist = engine.search("UNIQ_HIST_ONLY_991", cfg=cfg, record_usage=False)
            self.assertEqual(len(r_only_hist), 1)
            self.assertEqual(r_only_hist[0]["validity"], "historical")

            # Score-gap preserves top 2 >= 0.28 and trims weak rank 3+
            (tech / "topic_a.md").write_text(
                "# Topic A\nDate: 2026-12-01 | Status: active | scope: global_rule\n"
                "NEBULA_TOPIC_A telemetry calibration alpha.\n",
                encoding="utf-8",
            )
            (tech / "topic_b.md").write_text(
                "# Topic B\nDate: 2026-12-01 | Status: active | scope: global_rule\n"
                "QUASAR_TOPIC_B telemetry calibration beta.\n",
                encoding="utf-8",
            )
            (tech / "weak_noise.md").write_text(
                "# Weak Noise\nDate: 2026-12-01 | Status: active | scope: global_rule\n"
                "Unrelated filler text repeated filler filler filler filler with one mention of beta.\n",
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg)
            r_gap = engine.search("NEBULA_TOPIC_A QUASAR_TOPIC_B telemetry beta", top_k=5, cfg=cfg, record_usage=False)
            paths = [r["path"] for r in r_gap]
            self.assertTrue(any("topic_a.md" in p for p in paths[:2]))
            self.assertTrue(any("topic_b.md" in p for p in paths[:2]))
            self.assertFalse(any("weak_noise.md" in p for p in paths))

    def test_like_fallback_matches_text_norm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            fp = cfg["memory_dir"] / "technical" / "body_only.md"
            fp.write_text("# Generic Title\nPayload contains zzxyq_internal_token_99 inside body text.\n", encoding="utf-8")
            engine.index_all(cfg=cfg)
            # Force FTS5 empty result to verify LIKE fallback scans text_norm
            with mock.patch.object(engine, "_fts_expr", return_value='"nonexistent_fts_term_000"'):
                res = engine.search("zzxyq_internal_token_99", cfg=cfg, record_usage=False)
            self.assertEqual(len(res), 1)
            self.assertIn("body_only.md", res[0]["path"])


if __name__ == "__main__":
    unittest.main()
