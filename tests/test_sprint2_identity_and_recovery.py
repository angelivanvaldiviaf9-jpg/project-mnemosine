"""Sprint 2 tests: stable chunk_uid namespaces, user_version=2, DB recovery, BOM/JSONL, and lazy MCP config."""

import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import config, engine, fsio, mcp_server
from mnemosine.config import load_config


def _make_cfg(ws: Path, *, allow_read: bool = False, allow_write: bool = False) -> tuple[Path, dict]:
    mem = ws / "memory"
    for comp in ("style", "technical", "academic", "personal"):
        (mem / comp).mkdir(parents=True, exist_ok=True)
    cfg_path = ws / "mnemosine.test.json"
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
        "allow_personal_read": allow_read,
        "allow_personal_write": allow_write,
        "compartments": {c: [f"{c}/"] for c in ("style", "technical", "academic", "personal")},
    }
    cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
    return cfg_path, load_config(cfg_path)


class TestSprint2IdentityAndRecovery(unittest.TestCase):
    def test_schema_user_version_2_and_concurrent_migrations(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = Path(tmpdir) / "mig.db"
            errors: list[Exception] = []

            def _open() -> None:
                try:
                    c = engine.connect_db(db)
                    ver = c.execute("PRAGMA user_version;").fetchone()[0]
                    cols = {r["name"] for r in c.execute("PRAGMA table_info(chunks);").fetchall()}
                    fcols = {r["name"] for r in c.execute("PRAGMA table_info(files);").fetchall()}
                    assert ver == engine._SCHEMA_VERSION
                    assert {"chunk_uid", "created_at", "source"}.issubset(cols)
                    assert {"mtime_ns", "size"}.issubset(fcols)
                    c.close()
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=_open) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])

    def test_chunk_uid_preserves_usage_when_lines_shift_and_resets_on_content_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            _, cfg = _make_cfg(ws)
            note = ws / "memory" / "technical" / "stable.md"
            note.write_text("# Alpha\nUnique persistent token STABLE_UID_XYZ.\n", encoding="utf-8")
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)

            hits = engine.search("STABLE_UID_XYZ", cfg=cfg, record_usage=True, use_embeddings=False)
            self.assertEqual(len(hits), 1)
            uid_before = hits[0]["uid"]
            self.assertTrue(uid_before.startswith("pub:"))
            engine.record_l5_utility(hits[0]["id"], 0.6, cfg=cfg)

            # Shift lines down by adding another section above
            note.write_text(
                "# Preamble\n\n\n\n\n\n\n\n\n\n# Alpha\nUnique persistent token STABLE_UID_XYZ.\n",
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg, force=False, use_embeddings=False)
            hits_after = engine.search("STABLE_UID_XYZ", cfg=cfg, record_usage=False, use_embeddings=False)
            self.assertEqual(len(hits_after), 1)
            self.assertEqual(hits_after[0]["uid"], uid_before)
            self.assertGreaterEqual(hits_after[0]["access_count"], 1)
            self.assertAlmostEqual(hits_after[0]["utility"], 1.6, places=3)

            # Modify content at the exact same heading -> must NOT inherit old utility
            note.write_text("# Alpha\nBrand new text REPLACED_UID_ABC.\n", encoding="utf-8")
            engine.index_all(cfg=cfg, force=False, use_embeddings=False)
            hits_new = engine.search("REPLACED_UID_ABC", cfg=cfg, record_usage=False, use_embeddings=False)
            self.assertEqual(len(hits_new), 1)
            self.assertNotEqual(hits_new[0]["uid"], uid_before)
            self.assertEqual(hits_new[0]["access_count"], 0)
            self.assertAlmostEqual(hits_new[0]["utility"], 1.0, places=3)

    def test_namespaced_uids_in_get_details_and_fail_closed_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            _, cfg_open = _make_cfg(ws, allow_read=True, allow_write=True)
            _, cfg_closed = _make_cfg(ws, allow_read=False, allow_write=False)
            (ws / "memory" / "technical" / "pub.md").write_text("# Pub\nPUB_NS_MARKER.\n", encoding="utf-8")
            (ws / "memory" / "personal" / "priv.md").write_text("# Priv\nPRIV_NS_MARKER.\n", encoding="utf-8")
            engine.index_all(cfg=cfg_open, force=True, use_embeddings=False)

            pub_uid = engine.search("PUB_NS_MARKER", cfg=cfg_open, record_usage=False)[0]["uid"]
            priv_uid = engine.search(
                "PRIV_NS_MARKER", compartments=["personal"], include_personal=True, cfg=cfg_open, record_usage=False
            )[0]["uid"]
            self.assertTrue(pub_uid.startswith("pub:"))
            self.assertTrue(priv_uid.startswith("priv:"))

            with self.assertRaises(PermissionError):
                engine.get_details([priv_uid], include_personal=False, cfg=cfg_closed)

            both = engine.get_details([pub_uid, priv_uid], include_personal=True, cfg=cfg_open)
            self.assertEqual({r["uid"] for r in both}, {pub_uid, priv_uid})
            self.assertEqual({r["compartment"] for r in both}, {"technical", "personal"})

            # MCP also blocks priv: UID when read_priv=False
            resp_deny = mcp_server.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_details", "arguments": {"ids": [priv_uid]}}},
                allow_personal_read=False,
                cfg=cfg_closed,
            )
            self.assertTrue(resp_deny["result"]["isError"])
            self.assertIn("Access denied", resp_deny["result"]["content"][0]["text"])

    def test_empty_and_corrupt_db_quarantined_and_rebuilt(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            _, cfg = _make_cfg(ws)
            (ws / "memory" / "technical" / "doc.md").write_text("# Doc\nRECOVERY_MAGIC_TOKEN.\n", encoding="utf-8")
            db = cfg["db_path"]

            # Empty (0-byte) DB
            db.write_bytes(b"")
            hits_empty = engine.search("RECOVERY_MAGIC_TOKEN", cfg=cfg, record_usage=False)
            self.assertEqual(len(hits_empty), 1)
            self.assertTrue(any(".empty." in p.name for p in ws.iterdir()))

            # Corrupt DB bytes
            db.write_bytes(b"definitely not a sqlite database header!!")
            hits_corrupt = engine.search("RECOVERY_MAGIC_TOKEN", cfg=cfg, record_usage=False)
            self.assertEqual(len(hits_corrupt), 1)
            self.assertTrue(any(".corrupt." in p.name for p in ws.iterdir()))

            # Directory as DB must NOT be quarantined and still raises OperationalError
            bad_dir = ws / "dir_as_db"
            bad_dir.mkdir()
            with self.assertRaises(sqlite3.OperationalError):
                engine.connect_db(bad_dir)
            self.assertTrue(bad_dir.is_dir())

    def test_bom_latin1_and_corrupt_jsonl_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            _, cfg = _make_cfg(ws)
            bom_md = ws / "memory" / "technical" / "bom.md"
            bom_md.write_bytes("\ufeff# BOM Heading\nBOM_VALID_TOKEN.\n".encode("utf-8"))

            latin_md = ws / "memory" / "technical" / "latin.md"
            latin_md.write_bytes("# Latin\nma\xf1ana caf\xe9\n".encode("latin-1"))

            bad_jsonl = ws / "memory" / "technical" / "dpo_dataset.jsonl"
            bad_jsonl.write_bytes(
                "\ufeff".encode("utf-8")
                + b'[]\nnull\n{broken json\n'
                + json.dumps({"category": "style", "prompt": "GOOD_JSONL_TOK", "rejected": "bad", "chosen": "ok"}).encode("utf-8")
                + b"\n"
            )

            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            err_txt = stderr_buf.getvalue()
            self.assertIn("Encoding warning", err_txt)
            self.assertIn("Skipping corrupt JSONL", err_txt)
            self.assertIn("non-object JSONL", err_txt)

            self.assertEqual(len(engine.search("BOM_VALID_TOKEN", cfg=cfg, record_usage=False)), 1)
            self.assertEqual(len(engine.search("GOOD_JSONL_TOK", cfg=cfg, record_usage=False)), 1)

            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                sha_row = conn.execute(
                    "SELECT sha256 FROM files WHERE path = 'memory/technical/dpo_dataset.jsonl'"
                ).fetchone()
            finally:
                conn.close()
            self.assertTrue(sha_row[0].startswith("partial:"))

    def test_mcp_lazy_config_corrupt_file_and_env_bool(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            bad_cfg = Path(tmpdir) / "bad.json"
            bad_cfg.write_text("{corrupt json", encoding="utf-8")
            env = {**os.environ, "MNEMOSINE_CONFIG": str(bad_cfg)}
            req = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "search_memory", "arguments": {"query": "x"}}})
            proc = subprocess.run(
                [sys.executable, str(SRC_DIR / "mnemosine" / "mcp_server.py")],
                input=req + "\n",
                text=True,
                capture_output=True,
                encoding="utf-8",
                env=env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            resp = json.loads(proc.stdout.strip())
            self.assertEqual(resp["error"]["code"], -32603)
            self.assertNotIn("Traceback", json.dumps(resp))

            old = os.environ.get("MNEMOSINE_TEST_BOOL")
            try:
                for truthy in ("1", "true", "YES", "On"):
                    os.environ["MNEMOSINE_TEST_BOOL"] = truthy
                    self.assertTrue(config._env_bool("MNEMOSINE_TEST_BOOL", False))
                for falsy in ("0", "false", "NO", "off", ""):
                    os.environ["MNEMOSINE_TEST_BOOL"] = falsy
                    self.assertFalse(config._env_bool("MNEMOSINE_TEST_BOOL", True))
            finally:
                if old is None:
                    os.environ.pop("MNEMOSINE_TEST_BOOL", None)
                else:
                    os.environ["MNEMOSINE_TEST_BOOL"] = old


if __name__ == "__main__":
    unittest.main()
