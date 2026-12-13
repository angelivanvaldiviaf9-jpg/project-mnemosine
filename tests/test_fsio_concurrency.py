"""Regression tests for cross-process locking, crash atomicity, and DB-open failure safety."""

from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import consolidator, engine, fsio
from mnemosine.config import load_config


def _make_workspace_cfg(ws: Path) -> tuple[Path, dict]:
    mem = ws / "memory"
    (mem / "technical").mkdir(parents=True, exist_ok=True)
    (mem / "style").mkdir(parents=True, exist_ok=True)
    (mem / "academic").mkdir(parents=True, exist_ok=True)
    (mem / "personal").mkdir(parents=True, exist_ok=True)
    cfg_path = ws / "mnemosine.test.json"
    cfg_data = {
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
        "antibodies_path": "memory/technical/antibodies.md",
        "dpo_dataset_path": "memory/technical/dpo_dataset.jsonl",
        "episodes_path": "memory/technical/episodes.md",
        "tasks_path": "tasks.md",
        "use_embeddings": False,
        "compartments": {
            "style": ["style/"],
            "academic": ["academic/"],
            "personal": ["personal/"],
            "technical": ["technical/"],
        },
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    return cfg_path, load_config(cfg_path)


class TestFsioConcurrencyAndCrash(unittest.TestCase):
    def test_cold_start_multiprocess_append_no_duplicate_headers_or_dpo_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            cfg_path, cfg = _make_workspace_cfg(ws)
            worker_code = (
                "import sys; "
                f"sys.path.insert(0, {str(SRC_DIR)!r}); "
                "from mnemosine.config import load_config; "
                "from mnemosine import engine; "
                f"cfg = load_config({str(cfg_path)!r}); "
                "wid = sys.argv[1]; "
                "engine.save_fact('technical', 'conc', 'fact', f'FACT_MARKER_{wid}', cfg=cfg, use_embeddings=False); "
                "engine.log_dpo_pair(f'P_{wid}', f'R_{wid}', f'C_{wid}', cfg=cfg, use_embeddings=False)"
            )
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", worker_code, str(i)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for i in range(6)
            ]
            for p in procs:
                out, err = p.communicate(timeout=30)
                self.assertEqual(p.returncode, 0, msg=f"Worker failed: {out}\n{err}")

            inbox_txt = (ws / "memory" / "technical" / "inbox.md").read_text(encoding="utf-8")
            self.assertEqual(inbox_txt.count("# Staging Inbox (technical)"), 1)
            for i in range(6):
                self.assertIn(f"FACT_MARKER_{i}", inbox_txt)

            dpo_lines = [
                json.loads(line)
                for line in (ws / "memory" / "technical" / "dpo_dataset.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            dpo_ids = [row["id"] for row in dpo_lines]
            self.assertEqual(len(dpo_ids), 6)
            self.assertEqual(len(set(dpo_ids)), 6)

            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                cnt_facts = conn.execute(
                    "SELECT COUNT(*) FROM chunks WHERE path = 'memory/technical/inbox.md' AND text LIKE '%FACT_MARKER_%'"
                ).fetchone()[0]
                cnt_dpo = conn.execute(
                    "SELECT COUNT(*) FROM chunks WHERE path = 'memory/technical/dpo_dataset.jsonl'"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(cnt_facts, 6)
            self.assertEqual(cnt_dpo, 6)
            self.assertEqual(list(ws.rglob("*.lock")), [])

    def test_concurrent_append_vs_decay_storm_zero_lost_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            cfg_path, cfg = _make_workspace_cfg(ws)
            inbox = ws / "memory" / "technical" / "inbox.md"
            old_date = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
            inbox.write_text(
                "# Staging Inbox (technical)\n\n"
                f"## [{old_date} 10:00] legacy (technical | fact | active | scope: one_off)\n"
                "- EXPIRED_SEED_ENTRY\n\n",
                encoding="utf-8",
            )

            appender_code = (
                "import sys; "
                f"sys.path.insert(0, {str(SRC_DIR)!r}); "
                "from mnemosine.config import load_config; "
                "from mnemosine import engine; "
                f"cfg = load_config({str(cfg_path)!r}); "
                "wid = sys.argv[1]; "
                "[engine.save_fact('technical', 'storm', 'fact', f'STORM_{wid}_{k:02d}', cfg=cfg, use_embeddings=False) for k in range(30)]"
            )
            procs = [
                subprocess.Popen(
                    [sys.executable, "-c", appender_code, str(w)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                for w in range(2)
            ]

            for _ in range(35):
                consolidator.run_decay_and_promotion(cfg, expiry_days=60, dry_run=False)
                if all(p.poll() is not None for p in procs):
                    break

            for p in procs:
                out, err = p.communicate(timeout=45)
                self.assertEqual(p.returncode, 0, msg=f"Storm worker failed: {out}\n{err}")

            final_text = inbox.read_text(encoding="utf-8")
            self.assertIn("[historical]", final_text)
            for w in range(2):
                for k in range(30):
                    self.assertIn(f"STORM_{w}_{k:02d}", final_text)
            leftover_tmps = [p for p in inbox.parent.iterdir() if p.name.startswith(".") and p.name.endswith(".tmp")]
            self.assertEqual(leftover_tmps, [])
            self.assertEqual(list(ws.rglob("*.lock")), [])

    def test_mid_write_kill_preserves_inbox_integrity(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            _, cfg = _make_workspace_cfg(ws)
            inbox = ws / "memory" / "technical" / "inbox.md"
            old_date = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
            # Seed a >= 4 MB inbox so atomic writes span noticeable I/O time
            rows = [f"# Staging Inbox (technical)\n\n## [{old_date} 10:00] seed\n- SEED_KEEP_LINE\n"]
            rows.extend(f"- SEED_ROW_{i:05d} " + ("x" * 160) for i in range(25000))
            payload = "\n".join(rows) + "\n"
            self.assertGreaterEqual(len(payload.encode("utf-8")), 4 * 1024 * 1024)
            inbox.write_text(payload, encoding="utf-8")

            writer_code = (
                "import sys; "
                f"sys.path.insert(0, {str(SRC_DIR)!r}); "
                "from pathlib import Path; "
                "from mnemosine import fsio; "
                f"p = Path({str(inbox)!r}); "
                "txt = p.read_text(encoding='utf-8'); "
                "while True:\n"
                "    with fsio.file_lock(p):\n"
                "        fsio.atomic_write_text(p, txt)\n"
            )
            for round_idx in range(5):
                proc = subprocess.Popen(
                    [sys.executable, "-c", writer_code],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                time.sleep(0.05 + 0.03 * round_idx)
                proc.kill()
                proc.communicate(timeout=10)
                self.assertTrue(inbox.exists())
                self.assertGreater(inbox.stat().st_size, 4 * 1024 * 1024)
                head_tail = inbox.read_text(encoding="utf-8")
                self.assertIn("SEED_KEEP_LINE", head_tail)
                self.assertIn("SEED_ROW_24999", head_tail)

            # Force stale mtime on any leftover tmp and ensure cleanup_orphan_temps removes it
            stale_tmp = inbox.parent / ".inbox.md.orphan.tmp"
            stale_tmp.write_text("partial", encoding="utf-8")
            old_ts = time.time() - 600.0
            os.utime(stale_tmp, (old_ts, old_ts))
            removed = fsio.cleanup_orphan_temps(inbox.parent, max_age_seconds=300.0)
            self.assertGreaterEqual(removed, 1)
            self.assertFalse(stale_tmp.exists())

    def test_db_open_failure_does_not_write_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            _, cfg = _make_workspace_cfg(ws)
            bad_db_dir = ws / "not_a_file_db"
            bad_db_dir.mkdir()
            inbox = ws / "memory" / "technical" / "inbox.md"
            self.assertFalse(inbox.exists())

            with self.assertRaises(sqlite3.OperationalError):
                engine.save_fact(
                    "technical",
                    "fail_test",
                    "fact",
                    "SHOULD_NOT_BE_WRITTEN",
                    cfg=cfg,
                    db_path=bad_db_dir,
                    use_embeddings=False,
                )
            self.assertFalse(inbox.exists())

    def test_dpo_id_monotonic_after_line_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            _, cfg = _make_workspace_cfg(ws)
            r1 = engine.log_dpo_pair("p1", "r1", "c1", cfg=cfg, use_embeddings=False)
            r2 = engine.log_dpo_pair("p2", "r2", "c2", cfg=cfg, use_embeddings=False)
            self.assertEqual(r1["id"], "dpo-001")
            self.assertEqual(r2["id"], "dpo-002")
            dpo_path = cfg["dpo_dataset_path"]
            lines = dpo_path.read_text(encoding="utf-8").splitlines()
            # Delete the first line leaving dpo-002 in place
            dpo_path.write_text(lines[1] + "\n", encoding="utf-8")
            r3 = engine.log_dpo_pair("p3", "r3", "c3", cfg=cfg, use_embeddings=False)
            self.assertEqual(r3["id"], "dpo-003")


if __name__ == "__main__":
    unittest.main()
