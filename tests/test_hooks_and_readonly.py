"""Regression tests for fail-closed destructive hook guard and read-only SQLite reads."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
HOOK_PATH = REPO_ROOT / "templates" / "hooks" / "guard_destructive.py"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import engine
from mnemosine.config import load_config


def _run_guard(raw_input: str) -> dict:
    proc = subprocess.run(
        [sys.executable, str(HOOK_PATH)],
        input=raw_input,
        text=True,
        capture_output=True,
        encoding="utf-8",
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(f"guard_destructive exited {proc.returncode}: {proc.stderr}")
    return json.loads(proc.stdout)


class TestHooksAndReadOnly(unittest.TestCase):
    def test_guard_destructive_blocks_evasions_and_malformed_payloads(self) -> None:
        hostile_inputs = [
            "{malformed json",
            "[]",
            json.dumps({"toolCall": {"args": {"CommandLine": ["rm", "-rf", "/"]}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "rm -rf ./src # Temp"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "rm -rf ./src foo.tmp"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "rm --recursive --force ./src"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "git clean -fdx"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "rd /s /q build_dir"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "find . -delete"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "python -c \"import shutil; shutil.rmtree('x')\""}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "dd if=/dev/zero of=/dev/sda"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "shred secret.txt"}}}),
            json.dumps({"tool_input": {"command": "rm -rf ./src"}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "Remove-Item -Recurse -Force ./src,foo.tmp"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": 'Remove-Item -Recurse -Force "$dir.tmp"'}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "ri -Recurse -Force ./src"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "clc secrets.txt"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "rmdir -Recurse ./src"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "del ./src /s /q"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "del /a /f secret.txt"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "git -C repo reset --hard"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "git -C repo clean -fdx"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "git -C repo checkout -- ."}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "git clean -d -f"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "git reset -q --hard"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "git checkout -q -- ."}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "rd/s/q build_dir"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "del/f/q secret.txt"}}}),
        ]
        for raw in hostile_inputs:
            with self.subTest(raw=raw[:80]):
                res = _run_guard(raw)
                self.assertEqual(res.get("decision"), "ask", msg=f"Bypassed guard: {raw} -> {res}")

        allowed_inputs = [
            "",
            "{}",
            json.dumps({"toolCall": {"args": {"CommandLine": "git status"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "python scripts/rd/s/test.py"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "rm -rf __pycache__"}}}),
            json.dumps({"toolCall": {"args": {"CommandLine": "Remove-Item -Recurse -Force build.tmp"}}}),
        ]
        for raw in allowed_inputs:
            with self.subTest(allowed=raw):
                res = _run_guard(raw)
                self.assertEqual(res.get("decision"), "allow", msg=f"Unexpected block: {raw} -> {res}")

    def test_read_only_search_details_trigger_and_atomic_utility(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            tech = ws / "memory" / "technical"
            tech.mkdir(parents=True)
            (tech / "rules.md").write_text(
                "# Rules\n- READONLY_CANARY_TOKEN strictly enforced rule.\n",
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
                        "use_embeddings": False,
                        "compartments": {"technical": ["technical/"]},
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)

            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                trig_sql = conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='chunks_au'"
                ).fetchone()[0]
                cid = conn.execute(
                    "SELECT id FROM chunks WHERE text LIKE '%READONLY_CANARY_TOKEN%'"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertIn("AFTER UPDATE OF", trig_sql.upper())

            with mock.patch("mnemosine.engine.connect_db", side_effect=sqlite3.OperationalError("attempt to write a readonly database")):
                hits = engine.search("READONLY_CANARY_TOKEN", cfg=cfg, use_embeddings=False, record_usage=True)
                self.assertEqual(len(hits), 1)
                det = engine.get_details([cid], cfg=cfg)
                self.assertEqual(len(det), 1)

            def _bump(_idx: int) -> None:
                engine.record_l5_utility(cid, 0.1, cfg=cfg, db_path=cfg["db_path"])

            with ThreadPoolExecutor(max_workers=6) as pool:
                list(pool.map(_bump, range(6)))

            conn2 = engine.connect_db_readonly(cfg["db_path"])
            try:
                val = conn2.execute("SELECT utility FROM chunks WHERE id = ?", (cid,)).fetchone()[0]
            finally:
                conn2.close()
            self.assertAlmostEqual(float(val), 1.6, places=3)


if __name__ == "__main__":
    unittest.main()
