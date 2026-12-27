"""Phase A regression tests: temp runtime isolation, doctor telemetry silence, dirty-check skip, and drift_scan."""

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

from mnemosine import cli, engine, mcp_server
from tests.test_v04_phase1_deep_sleep import _make_cfg


class TestV050BugfixesAndOptimizations(unittest.TestCase):
    def setUp(self) -> None:
        engine.reset_dirty_check_cache()
        mcp_server.reset_session_cache()

    def tearDown(self) -> None:
        engine.reset_dirty_check_cache()
        mcp_server.reset_session_cache()

    def test_temp_db_runtime_state_does_not_leak_global_temp_state(self) -> None:
        global_state_root = Path(tempfile.gettempdir()) / (
            f"mnemosine_state_{os.getuid()}" if hasattr(os, "getuid") else "mnemosine_state"
        )
        before = set(p.name for p in global_state_root.iterdir()) if global_state_root.exists() else set()

        prev_state = os.environ.pop("MNEMOSINE_STATE_DIR", None)
        try:
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                cfg = _make_cfg(tmp)
                (cfg["memory_dir"] / "technical" / "doc.md").write_text(
                    "# Doc\nruntime_leak_guard_token ok.\n", encoding="utf-8"
                )
                engine.index_all(cfg=cfg, use_embeddings=False)
                mcp_server.handle_request(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "search_memory", "arguments": {"query": "runtime_leak_guard_token"}},
                    },
                    cfg=cfg,
                )
                rt_dir = engine.resolve_runtime_dir(cfg)
                self.assertTrue(rt_dir.resolve().is_relative_to(tmp.resolve()))
                self.assertTrue((rt_dir / "runtime_meta.json").exists())
                meta = json.loads((rt_dir / "runtime_meta.json").read_text(encoding="utf-8"))
                self.assertEqual(Path(meta["db_path"]).resolve(), Path(cfg["db_path"]).resolve())
        finally:
            if prev_state is not None:
                os.environ["MNEMOSINE_STATE_DIR"] = prev_state

        after = set(p.name for p in global_state_root.iterdir()) if global_state_root.exists() else set()
        self.assertEqual(after - before, set())

    def test_doctor_does_not_pollute_mcp_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            cfg_path = tmp / "mnemosine.config.json"
            state_dir = tmp / "state"
            state_dir.mkdir(parents=True)
            with mock.patch.dict(os.environ, {"MNEMOSINE_STATE_DIR": str(state_dir)}):
                os.environ.pop("MNEMOSINE_NO_TELEMETRY", None)
                buf = io.StringIO()
                with redirect_stdout(buf):
                    with self.assertRaises(SystemExit) as cm:
                        cli.main(["doctor", "--config", str(cfg_path), "--json"])
                self.assertEqual(cm.exception.code, 0, buf.getvalue())
            tel_file = state_dir / "mcp_telemetry.jsonl"
            self.assertFalse(tel_file.exists())

    def test_dirty_check_touch_only_skips_apply_supersedes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            doc = cfg["memory_dir"] / "technical" / "note.md"
            doc.write_text("# Note\nStable content token_touch_99.\n", encoding="utf-8")
            engine.index_all(cfg=cfg, use_embeddings=False)
            st = doc.stat()
            os.utime(doc, (st.st_atime, st.st_mtime + 10.0))
            with mock.patch.object(engine, "_apply_supersedes", wraps=engine._apply_supersedes) as spy:
                res = engine._sync_dirty_files_if_needed(cfg["db_path"], False, cfg, cooldown_sec=0.0)
            self.assertEqual(res["synced"], 0)
            self.assertEqual(res["removed"], 0)
            self.assertEqual(spy.call_count, 0)

    def test_drift_scan_resolves_subproject_and_extra_roots_keeps_real_broken(self) -> None:
        with tempfile.TemporaryDirectory() as td_ws, tempfile.TemporaryDirectory() as td_ext:
            ws = Path(td_ws)
            ext = Path(td_ext)
            mem = ws / "memory"
            for comp in ("style", "technical", "academic", "personal"):
                (mem / comp).mkdir(parents=True, exist_ok=True)
            subproj = ws / "mytool"
            (subproj / "tests").mkdir(parents=True)
            (subproj / "tests" / "test_sub.py").write_text("# ok\n", encoding="utf-8")
            (ext / "src" / "mnemosine").mkdir(parents=True)
            (ext / "src" / "mnemosine" / "engine.py").write_text("# ok\n", encoding="utf-8")
            (mem / "papelera").mkdir(parents=True)
            (mem / "papelera" / "old.md").write_text("See `nonexistent/trash_ref.py`.\n", encoding="utf-8")

            (mem / "technical" / "notes.md").write_text(
                "# Mytool notes\n"
                "Subproject ref: `tests/test_sub.py` inside mytool.\n"
                "External repo ref: `src/mnemosine/engine.py`.\n"
                "Genuinely missing: `src/does_not_exist_99.py`.\n",
                encoding="utf-8",
            )
            cfg_path = ws / "mnemosine.config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "workspace_root": str(ws),
                        "memory_dir": "memory",
                        "db_path": "pub.db",
                        "personal_db_path": "priv.db",
                        "drift_extra_roots": [str(ext)],
                    }
                ),
                encoding="utf-8",
            )
            from mnemosine.config import load_config

            cfg = load_config(cfg_path)
            res = engine.drift_scan(cfg=cfg)
            self.assertEqual(res["resolved_subproject_or_extra"], 2)
            self.assertEqual(res["total_broken"], 1)
            self.assertEqual(res["broken"][0]["referenced_path"], "src/does_not_exist_99.py")


if __name__ == "__main__":
    unittest.main()
