"""Regression tests for the v0.4.2 hardening pass (routing, scrubbing, MCP, CLI, schema)."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import engine, mcp_server, security


def _make_cfg(tmp: Path, *, allow_read: bool = False, allow_write: bool = False) -> dict:
    mem = tmp / "memory"
    for comp in ("style", "technical", "academic", "personal"):
        (mem / comp).mkdir(parents=True, exist_ok=True)
        (mem / comp / "inbox.md").write_text(f"# Staging Inbox ({comp})\n", encoding="utf-8")
    cfg_path = tmp / "mnemosine.config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "workspace_root": ".",
                "memory_dir": "memory",
                "db_path": "mnemosine.db",
                "personal_db_path": "mnemosine_personal.db",
                "tasks_path": "tasks.md",
                "validator_profile": "none",
                "use_embeddings": False,
                "allow_personal_read": allow_read,
                "allow_personal_write": allow_write,
            }
        ),
        encoding="utf-8",
    )
    from mnemosine.config import load_config

    return load_config(cfg_path)


class TestChunkIdRouting(unittest.TestCase):
    def test_bare_int_never_switches_compartment(self) -> None:
        """A public id must resolve to public content even when personal ids collide."""
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), allow_read=True, allow_write=True)
            mem = Path(cfg["memory_dir"])
            (mem / "technical" / "pub.md").write_text("# Pub\nPUBLIC_ROUTE_MARKER.\n", encoding="utf-8")
            (mem / "personal" / "priv.md").write_text("# Priv\nPRIVATE_ROUTE_MARKER.\n", encoding="utf-8")
            # Collide the numeric ids on purpose: personal is indexed first.
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            pub_hits = engine.search("PUBLIC_ROUTE_MARKER", cfg=cfg, record_usage=False)
            priv_hits = engine.search(
                "PRIVATE_ROUTE_MARKER", compartments=["personal"], include_personal=True,
                cfg=cfg, record_usage=False,
            )
            self.assertTrue(pub_hits and priv_hits)
            pub_id = pub_hits[0]["id"]
            priv_id = priv_hits[0]["id"]

            with_personal = engine.get_details([pub_id], include_personal=True, cfg=cfg)
            self.assertEqual([r["compartment"] for r in with_personal], ["technical"])
            self.assertEqual(with_personal[0]["id"], pub_id)

            # UIDs stay the unambiguous handle for the personal compartment.
            priv_by_uid = engine.get_details([priv_hits[0]["uid"]], include_personal=True, cfg=cfg)
            self.assertEqual([r["compartment"] for r in priv_by_uid], ["personal"])
            self.assertEqual(priv_by_uid[0]["id"], priv_id)

            # A bare id only reaches personal when no public chunk holds it.
            personal_only = engine.get_details([priv_id + 500], include_personal=True, cfg=cfg)
            self.assertEqual(personal_only, [])

    def test_personal_gate_still_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), allow_read=False, allow_write=False)
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            with self.assertRaises(PermissionError):
                engine.get_details([1], include_personal=True, cfg=cfg)


class TestZeroWidthScrub(unittest.TestCase):
    def test_zero_width_removed_without_secret_match(self) -> None:
        cleaned, count = security.scrub_secrets("sql\u200bite and\u200b fts5")
        self.assertEqual(count, 0)
        self.assertNotIn("\u200b", cleaned)
        self.assertEqual(cleaned, "sqlite and fts5")

    def test_zero_width_does_not_break_fts_match(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            note = Path(cfg["memory_dir"]) / "technical" / "zw.md"
            note.write_text("# ZW\nsql\u200bite\u200b token ZW_MARKER.\n", encoding="utf-8")
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            conn = engine.connect_db_readonly(cfg["db_path"])
            try:
                norm = conn.execute("SELECT text_norm FROM chunks WHERE path LIKE '%zw.md'").fetchone()[0]
            finally:
                conn.close()
            self.assertNotIn("\u200b", norm)


class TestMcpAlwaysAnswers(unittest.TestCase):
    def test_handle_request_rejects_non_object_and_bad_params(self) -> None:
        resp = mcp_server.handle_request([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
        self.assertEqual(resp["error"]["code"], -32600)
        resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": [1, 2]})
        self.assertEqual(resp["error"]["code"], -32602)
        resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 3, "method": 42})
        self.assertEqual(resp["error"]["code"], -32600)

    def test_stdio_batch_and_parse_error_get_responses(self) -> None:
        script = SRC_DIR / "mnemosine" / "mcp_server.py"
        payload = "\n".join(
            [
                '[{"jsonrpc": "2.0", "id": 1, "method": "ping"}, {"jsonrpc": "2.0", "id": 2, "method": "ping"}]',
                "{not json",
                '{"jsonrpc": "2.0", "id": 3, "method": "ping"}',
            ]
        ) + "\n"
        proc = subprocess.run(
            [sys.executable, str(script)],
            input=payload,
            text=True,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        lines = [json.loads(l) for l in proc.stdout.splitlines() if l.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual([r["id"] for r in lines[0]], [1, 2])
        self.assertEqual(lines[1]["error"]["code"], -32700)
        self.assertEqual(lines[2]["result"], {})


class TestCliErrorHandling(unittest.TestCase):
    def _run(self, args: list[str], cwd: Path) -> subprocess.CompletedProcess:
        env = {**os.environ, "PYTHONPATH": str(SRC_DIR)}
        env.pop("MNEMOSINE_CONFIG", None)
        return subprocess.run(
            [sys.executable, "-m", "mnemosine", *args],
            cwd=str(cwd),
            text=True,
            capture_output=True,
            encoding="utf-8",
            env=env,
            timeout=60,
        )

    def test_expected_failures_exit_2_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            _make_cfg(ws)
            proc = self._run(["search", "hello", "--personal"], ws)
            self.assertEqual(proc.returncode, 2, msg=proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
            self.assertIn("--allow-personal-read", proc.stderr)

            bad = ws / "bad.json"
            bad.write_text("{oops", encoding="utf-8")
            proc = self._run(["stats", "--config", "bad.json"], ws)
            self.assertEqual(proc.returncode, 2, msg=proc.stderr)
            self.assertNotIn("Traceback", proc.stderr)
            self.assertIn("configuration file", proc.stderr)

    def test_unknown_compartment_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            _make_cfg(ws)
            proc = self._run(["search", "hello", "--compartments", "bogus"], ws)
            self.assertEqual(proc.returncode, 2)
            self.assertIn("unknown compartment", proc.stderr)


class TestSchemaAndCaps(unittest.TestCase):
    def test_embedding_column_added_by_migration(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "legacy.db"
            conn = sqlite3.connect(db)
            conn.executescript(
                """
                CREATE TABLE chunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL, compartment TEXT NOT NULL, heading TEXT NOT NULL,
                    line_start INTEGER NOT NULL, line_end INTEGER NOT NULL,
                    doc_date TEXT NOT NULL, validity TEXT NOT NULL, text TEXT NOT NULL
                );
                CREATE TABLE files (
                    path TEXT PRIMARY KEY, compartment TEXT NOT NULL, sha256 TEXT NOT NULL,
                    mtime REAL NOT NULL, doc_date TEXT NOT NULL, validity TEXT NOT NULL
                );
                """
            )
            conn.commit()
            conn.close()
            opened = engine.connect_db(db)
            try:
                cols = {r["name"] for r in opened.execute("PRAGMA table_info(chunks)")}
                self.assertIn("embedding", cols)
            finally:
                opened.close()
            stats = engine._stats_single_db(db)
            self.assertEqual(stats["chunks"], 0)

    def test_schema_fast_path_detects_stale_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "current.db"
            engine.connect_db(db).close()
            conn = engine.connect_db(db, verify=False)
            try:
                self.assertTrue(engine._schema_is_current(conn))
                conn.execute("UPDATE meta SET value = 'chunker-v1' WHERE key = 'chunker_version'")
            finally:
                conn.close()

            # Stale metadata must force the full migration script again.
            conn = engine.connect_db(db, verify=False)
            try:
                self.assertTrue(engine._schema_is_current(conn))
                self.assertEqual(
                    conn.execute("SELECT value FROM meta WHERE key='chunker_version'").fetchone()[0],
                    engine._CHUNKER_VERSION,
                )
                conn.execute("PRAGMA user_version = 1;")
                self.assertFalse(engine._schema_is_current(conn))
            finally:
                conn.close()

    def test_supersedes_blast_radius_capped_for_manual_writes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            mem = Path(cfg["memory_dir"])
            body = "\n".join(f"## Topic {i}\nshared_blob_token value {i}\n" for i in range(20))
            (mem / "technical" / "many.md").write_text(f"# Many\n\n{body}\n", encoding="utf-8")
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            conn = engine.connect_db(cfg["db_path"])
            try:
                before = conn.execute(
                    "SELECT COUNT(*) FROM chunks WHERE compartment='technical' AND validity='active'"
                ).fetchone()[0]
            finally:
                conn.close()
            engine.save_fact(
                "technical", "p", "fact", "retire everything", supersedes="shared_blob_token", cfg=cfg
            )
            conn = engine.connect_db_readonly(cfg["db_path"])
            try:
                superseded = conn.execute(
                    "SELECT COUNT(*) FROM chunks WHERE compartment='technical' AND validity='superseded'"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertGreater(before, engine._SUPERSEDES_MAX_DEFAULT)
            self.assertLessEqual(superseded, engine._SUPERSEDES_MAX_DEFAULT)


class TestSupersedesExplicitLists(unittest.TestCase):
    """Explicit UID/id lists must never be lost to defaults or storage slicing."""

    @staticmethod
    def _seed_and_override(td: str, count: int, mode: str) -> tuple[list[str], int]:
        cfg = _make_cfg(Path(td))
        mem = Path(cfg["memory_dir"])
        for i in range(count):
            (mem / "technical" / f"old{i}.md").write_text(
                f"# Rule {i}\nDate: 2026-01-0{(i % 9) + 1} | legacy policy number {i}\n",
                encoding="utf-8",
            )
        engine.index_all(cfg=cfg, force=True, use_embeddings=False)
        conn = engine.connect_db(cfg["db_path"])
        try:
            rows = conn.execute(
                "SELECT id, chunk_uid FROM chunks WHERE path LIKE '%/old%.md' ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        if mode == "uid":
            refs = [r["chunk_uid"] for r in rows]
        else:
            refs = [f"id:{r['id']}" for r in rows]
        # 2026-02-01 is newer than every seeded doc_date, so all targets are "older".
        (mem / "technical" / "override.md").write_text(
            f"# Override\nDate: 2026-02-01 | supersedes: {','.join(refs)}\nReplaces the rules above.\n",
            encoding="utf-8",
        )
        # Plain (non-forced) index: a forced reindex would renumber ids, which would
        # make the `id:` tokens below point at the wrong chunks.
        engine.index_all(cfg=cfg, use_embeddings=False)
        conn = engine.connect_db_readonly(cfg["db_path"])
        try:
            marked = conn.execute(
                "SELECT COUNT(*) FROM chunks WHERE path LIKE '%/old%.md' AND validity='superseded'"
            ).fetchone()[0]
            stored = conn.execute(
                "SELECT supersedes FROM chunks WHERE path LIKE '%/override.md' AND supersedes != ''"
            ).fetchone()
        finally:
            conn.close()
        return (stored["supersedes"] if stored else "").split(","), marked

    def test_long_uid_list_survives_legacy_120_char_clip(self) -> None:
        """11 UIDs are 241 chars: the old fixed-width slice halved the last UID."""
        with tempfile.TemporaryDirectory() as td:
            tokens, marked = self._seed_and_override(td, 11, "uid")
            self.assertEqual(len(tokens), 11)
            self.assertTrue(all(len(t) == 20 and t.startswith("pub:") for t in tokens), tokens)
            self.assertEqual(marked, 11)

    def test_explicit_tokens_are_not_bound_by_default_fuzzy_cap(self) -> None:
        """The default blast-radius cap only applies to fuzzy text matches."""
        with tempfile.TemporaryDirectory() as td:
            tokens, marked = self._seed_and_override(td, 12, "id")
            self.assertGreater(len(tokens), engine._SUPERSEDES_MAX_DEFAULT)
            self.assertEqual(marked, 12)


    def test_save_fact_keeps_long_explicit_list_intact(self) -> None:
        """The CLI/MCP write path used to byte-slice the list at 120 chars."""
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            mem = Path(cfg["memory_dir"])
            for i in range(11):
                (mem / "technical" / f"old{i}.md").write_text(
                    f"# Rule {i}\nDate: 2026-01-0{(i % 9) + 1} | legacy policy {i}\n",
                    encoding="utf-8",
                )
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            conn = engine.connect_db(cfg["db_path"])
            try:
                refs = [r["chunk_uid"] for r in conn.execute(
                    "SELECT chunk_uid FROM chunks WHERE path LIKE '%/old%.md' AND validity='active'"
                ).fetchall()]
            finally:
                conn.close()
            joined = ",".join(refs)
            self.assertGreater(len(joined), 120)
            res = engine.save_fact(
                "technical", "proj", "fact", "retire these", supersedes=joined, cfg=cfg
            )
            self.assertEqual(res["supersedes"], joined)
            conn = engine.connect_db_readonly(cfg["db_path"])
            try:
                marked = conn.execute(
                    "SELECT COUNT(*) FROM chunks WHERE path LIKE '%/old%.md' AND validity='superseded'"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(marked, len(refs))

    def test_mixed_list_applies_explicit_and_fuzzy_targets(self) -> None:
        """`pub:<uid>, old wording` used to match nothing at all."""
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            mem = Path(cfg["memory_dir"])
            (mem / "technical" / "alpha.md").write_text(
                "# Alpha\nDate: 2026-01-01 | alpha topic note\n", encoding="utf-8"
            )
            (mem / "technical" / "beta.md").write_text(
                "# Beta\nDate: 2026-01-02 | beta legacy wording\n", encoding="utf-8"
            )
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            conn = engine.connect_db(cfg["db_path"])
            try:
                uid = conn.execute(
                    "SELECT chunk_uid FROM chunks WHERE path LIKE '%/alpha.md%'"
                ).fetchone()[0]
            finally:
                conn.close()
            (mem / "technical" / "mix.md").write_text(
                f"# Mix\nDate: 2026-02-01 | supersedes: {uid}, beta legacy wording\nNewest.\n",
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg, use_embeddings=False)
            conn = engine.connect_db_readonly(cfg["db_path"])
            try:
                rows = dict(
                    (Path(r["path"]).name, r["validity"])
                    for r in conn.execute(
                        "SELECT path, validity FROM chunks WHERE path LIKE '%/alpha.md%' "
                        "OR path LIKE '%/beta.md%'"
                    ).fetchall()
                )
            finally:
                conn.close()
            self.assertEqual(rows.get("alpha.md"), "superseded")
            self.assertEqual(rows.get("beta.md"), "superseded")

    def test_clip_supersedes_never_halves_a_token(self) -> None:
        refs = ",".join(f"pub:{i:016x}" for i in range(30))
        clipped = engine.clip_supersedes(refs)
        self.assertLessEqual(len(clipped), engine._SUPERSEDES_MAX_CHARS)
        self.assertTrue(all(len(t) == 20 for t in clipped.split(",")), clipped)
        # Free text keeps the legacy byte clip (it is not a reference list).
        self.assertEqual(len(engine.clip_supersedes("x" * 2000)), engine._SUPERSEDES_MAX_CHARS)


class TestIncrementalEmbeddingsSignature(unittest.TestCase):
    def test_dirty_sync_inherits_use_embeddings_from_cfg(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg = {**cfg, "use_embeddings": True}
            note = Path(cfg["memory_dir"]) / "technical" / "emb.md"
            note.write_text("# Emb\noriginal_emb_token\n", encoding="utf-8")
            fake = [[0.5] * 8]
            with mock.patch.object(engine, "get_embeddings", return_value=fake) as mocked:
                engine.index_all(cfg=cfg, force=True, use_embeddings=True)
                self.assertGreaterEqual(mocked.call_count, 1)
                note.write_text("# Emb\noriginal_emb_token plus edit\n", encoding="utf-8")
                engine.reset_dirty_check_cache()
                engine._sync_dirty_files_if_needed(cfg["db_path"], False, cfg, cooldown_sec=0.0)
                self.assertGreaterEqual(mocked.call_count, 2)
            conn = engine.connect_db_readonly(cfg["db_path"])
            try:
                row = conn.execute(
                    "SELECT embedding FROM chunks WHERE path LIKE '%emb.md'"
                ).fetchone()
            finally:
                conn.close()
            self.assertIsNotNone(row[0])


if __name__ == "__main__":
    unittest.main()
