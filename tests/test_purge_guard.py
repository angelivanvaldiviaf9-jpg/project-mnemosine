"""Regression tests for mass index purge guard when memory_dir is missing or truncated."""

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

from mnemosine import engine
from mnemosine.config import load_config


def _setup_five_file_workspace(ws: Path) -> tuple[dict, list[Path]]:
    mem = ws / "memory"
    tech = mem / "technical"
    tech.mkdir(parents=True, exist_ok=True)
    (mem / "personal").mkdir(parents=True, exist_ok=True)
    files: list[Path] = []
    for i in range(5):
        fp = tech / f"note_{i}.md"
        fp.write_text(
            f"# Technical Note {i}\n- Unique token GUARD_TOKEN_{i} for retrieval and utility tracking.\n",
            encoding="utf-8",
        )
        files.append(fp)
    (mem / "personal" / "priv.md").write_text("# Priv\n- Private entry.\n", encoding="utf-8")

    cfg_path = ws / "mnemosine.test.json"
    cfg_data = {
        "workspace_root": str(ws),
        "memory_dir": "memory",
        "db_path": "pub.db",
        "personal_db_path": "priv.db",
        "use_embeddings": False,
        "compartments": {
            "style": ["style/"],
            "academic": ["academic/"],
            "personal": ["personal/"],
            "technical": ["technical/"],
        },
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    return load_config(cfg_path), files


def _read_chunk_stats(db_path: Path, path_fragment: str) -> tuple[int, int, float]:
    conn = sqlite3.connect(str(db_path))
    try:
        total = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        row = conn.execute(
            "SELECT access_count, utility FROM chunks WHERE path LIKE ? LIMIT 1",
            (f"%{path_fragment}%",),
        ).fetchone()
    finally:
        conn.close()
    return total, int(row[0]), float(row[1])


class TestPurgeGuard(unittest.TestCase):
    def test_missing_and_empty_memory_dir_preserve_chunks_and_usage(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            cfg, _ = _setup_five_file_workspace(ws)
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)

            hits = engine.search("GUARD_TOKEN_0", cfg=cfg, record_usage=True, use_embeddings=False)
            self.assertEqual(len(hits), 1)
            cid = hits[0]["id"]
            engine.record_l5_utility(cid, 0.65, cfg=cfg)
            total_before, acc_before, util_before = _read_chunk_stats(cfg["db_path"], "note_0.md")
            self.assertEqual(total_before, 5)
            self.assertGreaterEqual(acc_before, 1)
            self.assertAlmostEqual(util_before, 1.65, places=3)

            mem_dir = cfg["memory_dir"]
            moved_dir = ws / "memory_moved"
            mem_dir.rename(moved_dir)
            with self.assertRaises(RuntimeError):
                engine.index_all(cfg=cfg, use_embeddings=False)

            total_after_missing, acc_m, util_m = _read_chunk_stats(cfg["db_path"], "note_0.md")
            self.assertEqual(total_after_missing, 5)
            self.assertEqual(acc_m, acc_before)
            self.assertAlmostEqual(util_m, util_before, places=3)

            mem_dir.mkdir()
            with self.assertRaises(RuntimeError):
                engine.index_all(cfg=cfg, use_embeddings=False)

            total_after_empty, acc_e, util_e = _read_chunk_stats(cfg["db_path"], "note_0.md")
            self.assertEqual(total_after_empty, 5)
            self.assertEqual(acc_e, acc_before)
            self.assertAlmostEqual(util_e, util_before, places=3)

    def test_mass_deletion_threshold_and_explicit_prune(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            cfg, files = _setup_five_file_workspace(ws)
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)

            # Deleting 1/5 (20% <= 25%) should succeed normally
            files[4].unlink()
            res_20 = engine.index_all(cfg=cfg, use_embeddings=False)
            self.assertEqual(res_20["removed"], 1)

            # Deleting 2 more out of 4 remaining (50% > 25%) must fail without prune=True
            files[2].unlink()
            files[3].unlink()
            with self.assertRaises(RuntimeError):
                engine.index_all(cfg=cfg, use_embeddings=False)

            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                cnt_before_prune = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(cnt_before_prune, 4)

            res_prune = engine.index_all(cfg=cfg, use_embeddings=False, prune=True)
            self.assertEqual(res_prune["removed"], 2)
            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                cnt_after_prune = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(cnt_after_prune, 2)

    def test_asymmetric_personal_guard_aborts_before_mutating_public_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            cfg, files = _setup_five_file_workspace(ws)
            priv_dir = ws / "memory" / "personal"
            (priv_dir / "p2.md").write_text("# P2\n- Secret 2.\n", encoding="utf-8")
            (priv_dir / "p3.md").write_text("# P3\n- Secret 3.\n", encoding="utf-8")
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)

            # Public deletion is valid (1/5 = 20%), but personal deletes 2/3 (> 25%)
            files[4].unlink()
            (priv_dir / "p2.md").unlink()
            (priv_dir / "p3.md").unlink()
            with self.assertRaises(RuntimeError):
                engine.index_all(cfg=cfg, use_embeddings=False)

            conn_pub = sqlite3.connect(str(cfg["db_path"]))
            try:
                pub_files = conn_pub.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            finally:
                conn_pub.close()
            self.assertEqual(pub_files, 5)

    def test_cli_index_help_and_prune_flag(self) -> None:
        import subprocess
        proc = subprocess.run(
            [sys.executable, str(SRC_DIR / "mnemosine" / "engine.py"), "index", "--help"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        self.assertIn("--prune", proc.stdout)


if __name__ == "__main__":
    unittest.main()
