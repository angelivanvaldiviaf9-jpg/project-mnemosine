"""Sprint 2 tests: incremental append indexing, decay archive, anti-FP, Unicode, drift_scan, and retrieval log."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import consolidator, engine, mcp_server
from mnemosine.config import load_config


def _make_cfg(ws: Path, *, retrieval_log: Path | None = None) -> dict:
    mem = ws / "memory"
    for comp in ("style", "technical", "academic", "personal"):
        (mem / comp).mkdir(parents=True, exist_ok=True)
    cfg_data = {
        "workspace_root": str(ws),
        "memory_dir": "memory",
        "db_path": "pub.db",
        "personal_db_path": "priv.db",
        "inbox_by_compartment": {c: f"memory/{c}/inbox.md" for c in ("style", "technical", "academic", "personal")},
        "antibodies_path": "memory/technical/antibodies.md",
        "dpo_dataset_path": "memory/technical/dpo_dataset.jsonl",
        "episodes_path": "memory/technical/episodes.md",
        "tasks_path": "tasks.md",
        "use_embeddings": False,
        "retrieval_log_path": str(retrieval_log) if retrieval_log else "",
        "compartments": {c: [f"{c}/"] for c in ("style", "technical", "academic", "personal")},
    }
    cfg_path = ws / "mnemosine.test.json"
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    return load_config(cfg_path)


class TestSprint2ScaleAndRetrieval(unittest.TestCase):
    def test_incremental_append_preserves_existing_chunk_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            cfg = _make_cfg(ws)
            inbox = ws / "memory" / "technical" / "inbox.md"
            lines = ["# Staging Inbox (technical)\n\n"]
            for i in range(100):
                lines.append(f"## [2026-12-01 10:00] seed{i} (technical | fact | active | scope: one_off)\n- Seed fact number {i} SEED_KEEP_{i}\n\n")
            inbox.write_text("".join(lines), encoding="utf-8")
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)

            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                old_ids = dict(
                    conn.execute("SELECT chunk_uid, id FROM chunks WHERE path = 'memory/technical/inbox.md'").fetchall()
                )
            finally:
                conn.close()
            self.assertEqual(len(old_ids), 101)

            engine.save_fact("technical", "inc_proj", "fact", "INCREMENTAL_NEW_MARKER_777", cfg=cfg)

            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                new_ids = dict(
                    conn.execute("SELECT chunk_uid, id FROM chunks WHERE path = 'memory/technical/inbox.md'").fetchall()
                )
            finally:
                conn.close()
            self.assertEqual(len(new_ids), 102)
            for uid, oid in old_ids.items():
                self.assertEqual(new_ids.get(uid), oid)

            hits = engine.search("INCREMENTAL_NEW_MARKER_777", cfg=cfg, record_usage=False)
            self.assertEqual(len(hits), 1)

            # Episode & DPO incremental append
            engine.save_episode("EP1", "prob1", "disc1", "dec1", "ev1", cfg=cfg)
            ep1_hits = engine.search("prob1", cfg=cfg, record_usage=False)
            ep1_id = ep1_hits[0]["id"]
            engine.save_episode("EP2", "prob2", "disc2", "dec2", "ev2", cfg=cfg)
            self.assertEqual(engine.search("prob1", cfg=cfg, record_usage=False)[0]["id"], ep1_id)

            r_dpo1 = engine.log_dpo_pair("DPO_FIRST_P", "bad1", "good1", cfg=cfg)
            self.assertTrue(r_dpo1["id"].startswith("dpo-"))
            dpo1_id = engine.search("DPO_FIRST_P", cfg=cfg, record_usage=False)[0]["id"]
            engine.log_dpo_pair("DPO_SECOND_P", "bad2", "good2", cfg=cfg)
            self.assertEqual(engine.search("DPO_FIRST_P", cfg=cfg, record_usage=False)[0]["id"], dpo1_id)

            consolidator.append_to_inbox(
                "inc-test",
                {"new_facts": [{"compartment": "technical", "project": "p", "fact": "CONSOL_INC_MARKER_99", "scope": "one_off"}], "dpo_pairs": [], "antibodies": []},
                cfg,
            )
            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                after_consol = dict(
                    conn.execute("SELECT chunk_uid, id FROM chunks WHERE path = 'memory/technical/inbox.md'").fetchall()
                )
            finally:
                conn.close()
            self.assertEqual(len(after_consol), 103)
            for uid, oid in old_ids.items():
                self.assertEqual(after_consol.get(uid), oid)

    def test_decay_archive_moves_historical_out_of_inbox_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            cfg = _make_cfg(ws)
            old_date = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
            new_date = datetime.now().strftime("%Y-%m-%d")
            inbox = ws / "memory" / "technical" / "inbox.md"
            inbox.write_text(
                "# Staging Inbox (technical)\n\n"
                f"## [{old_date} 10:00] old (technical | fact | active | scope: one_off)\n- OLD_ARCHIVE_TOKEN\n\n"
                f"## [{new_date} 10:00] fresh (technical | fact | active | scope: one_off)\n- FRESH_KEEP_TOKEN\n",
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            dec = consolidator.run_decay_and_promotion(cfg, expiry_days=60, dry_run=False, archive=True)
            self.assertEqual(dec["expired"], 1)
            self.assertEqual(dec["archived"], 1)

            arch_file = ws / "memory" / "backups" / "archive" / "technical_archive.md"
            self.assertTrue(arch_file.exists())
            self.assertIn("OLD_ARCHIVE_TOKEN", arch_file.read_text(encoding="utf-8"))
            self.assertNotIn("OLD_ARCHIVE_TOKEN", inbox.read_text(encoding="utf-8"))
            self.assertEqual(engine.search("OLD_ARCHIVE_TOKEN", cfg=cfg, record_usage=False), [])
            self.assertEqual(len(engine.search("FRESH_KEEP_TOKEN", cfg=cfg, record_usage=False)), 1)

    def test_anti_fp_unicode_long_jsonl_and_mcp_max_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            rlog = ws / "retrieval.jsonl"
            cfg = _make_cfg(ws, retrieval_log=rlog)
            (ws / "memory" / "style" / "diffs.md").write_text(
                "# Style Diffs\nKeep technical writing concise and avoid recent filler phrases.\n",
                encoding="utf-8",
            )
            (ws / "memory" / "technical" / "i18n.md").write_text(
                "# International\nПамять агента работает стабильно.\n日本語のテストメモです。\n",
                encoding="utf-8",
            )
            long_val = "LONGWORD " * 350
            (ws / "memory" / "technical" / "big.md").write_text(f"# Big\n{long_val}\n", encoding="utf-8")
            (ws / "memory" / "technical" / "dpo_dataset.jsonl").write_text(
                json.dumps({"category": "style", "prompt": "BIG_JSONL", "rejected": "x" * 1200, "chosen": "y" * 1200}) + "\n",
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)

            # Unrelated query must not return bogus high-scoring hits
            fp_hits = engine.search("receta de paella valenciana", cfg=cfg, record_usage=False)
            self.assertTrue(len(fp_hits) == 0 or fp_hits[0]["score"] < 0.25)

            # Non-Latin Unicode retrieval works
            ru_hits = engine.search("Память агента", cfg=cfg, record_usage=False)
            self.assertGreaterEqual(len(ru_hits), 1)
            self.assertIn("i18n.md", ru_hits[0]["path"])

            # Long JSONL line is split into multiple chunks
            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                j_cnt = conn.execute(
                    "SELECT COUNT(*) FROM chunks WHERE path = 'memory/technical/dpo_dataset.jsonl'"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertGreaterEqual(j_cnt, 2)

            # MCP search_memory strictly respects max_tokens even on the first large block
            resp = mcp_server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "search_memory", "arguments": {"query": "LONGWORD", "max_tokens": 200}},
                },
                cfg=cfg,
            )
            txt = resp["result"]["content"][0]["text"]
            self.assertLessEqual(len(txt), 200 * 4 + 120)

            # Retrieval log captured without leaking query text
            self.assertTrue(rlog.exists())
            logged = [json.loads(l) for l in rlog.read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertGreaterEqual(len(logged), 1)
            self.assertNotIn("paella", rlog.read_text(encoding="utf-8"))

    def test_drift_scan_blocks_traversal_outside_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir) / "ws"
            cfg = _make_cfg(ws)
            outside = Path(tmpdir) / "secret.txt"
            outside.write_text("top secret", encoding="utf-8")
            (ws / "src").mkdir()
            (ws / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
            (ws / "memory" / "technical" / "refs.md").write_text(
                "# Refs\nValid: `src/ok.py`\nTraversal: `src/../../secret.txt`\n",
                encoding="utf-8",
            )
            dr = engine.drift_scan(cfg=cfg)
            self.assertEqual(dr["total_broken"], 0)
            self.assertEqual(dr["refs_verified"], 1)


if __name__ == "__main__":
    unittest.main()
