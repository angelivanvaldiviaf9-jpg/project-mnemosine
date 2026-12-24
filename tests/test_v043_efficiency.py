"""Efficiency tests: compact MCP tools, TSV index, lossless overlap dedup, cross-tool seen cache, and fast SQLite paths."""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import engine, mcp_server, security
from tests.test_v04_phase1_deep_sleep import _make_cfg


class TestV043Efficiency(unittest.TestCase):
    def setUp(self) -> None:
        engine.reset_dirty_check_cache()
        mcp_server.reset_session_cache()

    def tearDown(self) -> None:
        engine.reset_dirty_check_cache()
        mcp_server.reset_session_cache()

    def test_mcp_tools_schema_budget_and_cues(self) -> None:
        raw = json.dumps(mcp_server.MCP_TOOLS, ensure_ascii=False)
        self.assertLessEqual(len(raw) // 4, 1000)
        descs = {t["name"]: t["description"] for t in mcp_server.MCP_TOOLS}
        self.assertIn("Call FIRST", descs["search_index"])
        self.assertIn("Call BEFORE drafting", descs["get_task_guidance"])
        self.assertIn("Call AFTER user corrections", descs["save_fact"])
        self.assertIn("Call when closing", descs["save_episode"])
        save_tool = next(t for t in mcp_server.MCP_TOOLS if t["name"] == "save_fact")
        self.assertEqual(
            set(save_tool["inputSchema"]["properties"]["validity"]["enum"]),
            set(security.ALLOWED_VALIDITIES),
        )

    def test_tsv_index_format_and_hostile_delimiters(self) -> None:
        items = [
            {
                "id": 7,
                "uid": "pub:0123456789abcdef",
                "compartment": "technical",
                "score": 0.9123,
                "path": "memory/technical/doc\tname.md",
                "lines": "1-10",
                "scope": "global_rule",
                "heading": "Alpha\tBeta\nGamma",
                "preview": "line1\tcol2\r\nline2",
            }
        ]
        out = mcp_server._format_index(items)
        rows = out.splitlines()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0], "id\tuid\tcomp\tscore\tref\tscope\thead\tpreview")
        cols = rows[1].split("\t")
        self.assertEqual(len(cols), 8)
        self.assertEqual(cols[0], "7")
        self.assertEqual(cols[1], "pub:0123456789abcdef")
        self.assertEqual(cols[3], "0.91")
        self.assertNotIn("\n", cols[6])
        self.assertNotIn("\r", cols[7])

    def test_heading_dedup_and_lossless_overlap_trimming(self) -> None:
        # 1-level heading omitted when duplicated on line 1; parent kept for hierarchy
        single_items = [
            {
                "id": 1, "uid": "pub:1111111111111111", "compartment": "technical",
                "score": 0.9, "path": "technical/a.md", "lines": "1-3",
                "validity": "active", "scope": "global_rule",
                "heading": "Only Title",
                "text": "# Only Title\nbody line 1\nbody line 2",
            },
            {
                "id": 2, "uid": "pub:2222222222222222", "compartment": "technical",
                "score": 0.8, "path": "technical/b.md", "lines": "10-12",
                "validity": "active", "scope": "global_rule",
                "heading": "Parent > Child",
                "text": "## Child\nchild body 1\nchild body 2",
            },
        ]
        txt = mcp_server._format_results(single_items)
        self.assertNotIn("Section: Only Title", txt)
        self.assertIn("Section: Parent\n## Child", txt)
        self.assertNotIn("Section: Parent > Child", txt)

        # Exact 2-line overlap trimmed losslessly and line range adjusted
        ov_items = [
            {
                "id": 10, "uid": "pub:aaaaaaaaaaaaaaaa", "compartment": "technical",
                "score": 0.9, "path": "technical/ov.md", "lines": "1-4",
                "validity": "active", "scope": "global_rule",
                "heading": "Doc",
                "text": "L1\nL2\nL3\nL4",
            },
            {
                "id": 11, "uid": "pub:bbbbbbbbbbbbbbbb", "compartment": "technical",
                "score": 0.85, "path": "technical/ov.md", "lines": "3-6",
                "validity": "active", "scope": "global_rule",
                "heading": "Doc",
                "text": "L3\nL4\nL5\nL6",
            },
        ]
        ov_out = mcp_server._format_results(ov_items)
        self.assertIn("technical/ov.md:5-6", ov_out)
        self.assertEqual(ov_out.count("L3"), 1)
        self.assertEqual(ov_out.count("L4"), 1)
        self.assertIn("L5\nL6", ov_out)

        # Hostile mismatch: overlapping line numbers but differing content must NOT trim
        hostile_items = [
            ov_items[0],
            {
                **ov_items[1],
                "text": "X3\nX4\nL5\nL6",
            },
        ]
        h_out = mcp_server._format_results(hostile_items)
        self.assertIn("technical/ov.md:3-6", h_out)
        self.assertIn("X3\nX4\nL5\nL6", h_out)

    def test_cross_tool_seen_cache_and_personal_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), allow_priv_read=True)
            (cfg["memory_dir"] / "technical" / "pub.md").write_text(
                "# Shared Note\nCROSS_SEEN_PUB_900 full technical body.\n", encoding="utf-8"
            )
            (cfg["memory_dir"] / "technical" / "long.md").write_text(
                "# Long Note\nCROSS_TRUNC_PUB_901 " + ("word " * 400) + "\n", encoding="utf-8"
            )
            (cfg["memory_dir"] / "personal" / "priv.md").write_text(
                "# Private Note\nCROSS_SEEN_PRIV_902 secret profile line.\n", encoding="utf-8"
            )
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)

            priv_uid = engine.search(
                "CROSS_SEEN_PRIV_902", compartments=["personal"], include_personal=True,
                cfg=cfg, record_usage=False,
            )[0]["uid"]
            # Personal get_details must NEVER populate _SEEN_CHUNKS
            r_priv = mcp_server.handle_request(
                {
                    "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name": "get_details", "arguments": {"ids": [priv_uid], "include_personal": True}},
                },
                allow_personal_read=True, cfg=cfg,
            )
            self.assertIn("secret profile line", r_priv["result"]["content"][0]["text"])
            self.assertEqual(mcp_server._SEEN_CHUNKS, {})

            # Truncated public get_details must NOT populate _SEEN_CHUNKS
            long_uid = engine.search("CROSS_TRUNC_PUB_901", cfg=cfg, record_usage=False)[0]["uid"]
            r_trunc = mcp_server.handle_request(
                {
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "get_details", "arguments": {"ids": [long_uid], "max_tokens": 200}},
                },
                allow_personal_read=False, cfg=cfg,
            )
            self.assertIn("truncated to max_tokens", r_trunc["result"]["content"][0]["text"])
            self.assertEqual(mcp_server._SEEN_CHUNKS, {})

            # Full public get_details warms _SEEN_CHUNKS so search_memory returns compact stub
            r_idx = mcp_server.handle_request(
                {
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": "search_index", "arguments": {"query": "CROSS_SEEN_PUB_900", "top_k": 3}},
                },
                allow_personal_read=False, cfg=cfg,
            )
            idx_txt = r_idx["result"]["content"][0]["text"]
            self.assertIn("id\tuid\tcomp\tscore\tref\tscope\thead\tpreview", idx_txt)
            pub_uid = next(
                cols[1] for line in idx_txt.splitlines()
                if len(cols := line.split("\t")) >= 2 and cols[1].startswith("pub:")
            )
            r_det = mcp_server.handle_request(
                {
                    "jsonrpc": "2.0", "id": 4, "method": "tools/call",
                    "params": {"name": "get_details", "arguments": {"ids": [pub_uid]}},
                },
                allow_personal_read=False, cfg=cfg,
            )
            self.assertIn("full technical body", r_det["result"]["content"][0]["text"])
            r_sm = mcp_server.handle_request(
                {
                    "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {"name": "search_memory", "arguments": {"query": "CROSS_SEEN_PUB_900", "top_k": 3}},
                },
                allow_personal_read=False, cfg=cfg,
            )
            sm_txt = r_sm["result"]["content"][0]["text"]
            self.assertIn(f'already delivered; call get_details(["{pub_uid}"])', sm_txt)
            self.assertNotIn("full technical body", sm_txt)

    def test_search_index_preview_scoring_parity_and_empty_text_norm_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            long_body = ("filler " * 80) + "TAIL_NEEDLE_777"
            (cfg["memory_dir"] / "technical" / "deep.md").write_text(
                f"# Deep\n{long_body}\n", encoding="utf-8"
            )
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)

            full_hits = engine.search("TAIL_NEEDLE_777", cfg=cfg, record_usage=False, use_embeddings=False)
            idx_hits = engine.search_index("TAIL_NEEDLE_777", cfg=cfg, use_embeddings=False)
            self.assertEqual([h["id"] for h in full_hits], [h["id"] for h in idx_hits])
            self.assertEqual([h["score"] for h in full_hits], [h["score"] for h in idx_hits])

            # Hostile legacy row with blank text_norm still matches heading via FTS and body via Python fallback
            (cfg["memory_dir"] / "technical" / "legacy.md").write_text(
                "# Legacy Fallback HEAD_MATCH_888\nbody token LEGACY_BODY_ONLY_999 detail.\n", encoding="utf-8"
            )
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            conn = engine.connect_db(cfg["db_path"])
            try:
                conn.execute("UPDATE chunks SET text_norm = '' WHERE path LIKE '%legacy.md'")
                conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
            finally:
                conn.close()
            legacy_hits = engine.search(
                "HEAD_MATCH_888 LEGACY_BODY_ONLY_999", cfg=cfg, record_usage=False, use_embeddings=False
            )
            self.assertEqual(len(legacy_hits), 1)
            self.assertIn("legacy.md", legacy_hits[0]["path"])
            # Score must exceed single-token coverage (~0.35) proving body matched via fallback
            self.assertGreater(legacy_hits[0]["score"], 0.45)

    def test_fast_record_usage_and_readonly_fail_soft(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            (cfg["memory_dir"] / "technical" / "u.md").write_text(
                "# Usage\nFAST_USAGE_KEY_555 data.\n", encoding="utf-8"
            )
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            hits = engine.search("FAST_USAGE_KEY_555", cfg=cfg, record_usage=True, use_embeddings=False)
            self.assertEqual(len(hits), 1)
            conn = engine.connect_db_readonly(cfg["db_path"])
            try:
                acc = conn.execute("SELECT access_count FROM chunks WHERE id = ?", (hits[0]["id"],)).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(acc, 1)

            # Hostile locked/readonly error during _record_usage stays fail-soft
            with mock.patch.object(engine.sqlite3, "connect", side_effect=sqlite3.OperationalError("readonly database")):
                engine._record_usage(hits, cfg["db_path"], cfg["personal_db_path"])

            # Verify partial index on supersedes exists and schema version stays 3
            conn2 = engine.connect_db_readonly(cfg["db_path"])
            try:
                self.assertEqual(conn2.execute("PRAGMA user_version;").fetchone()[0], 3)
                idx = conn2.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_chunks_supersedes'"
                ).fetchone()
                self.assertIsNotNone(idx)
            finally:
                conn2.close()

    def test_indexed_apply_supersedes_exact_mixed_and_blast_radius(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            tech = cfg["memory_dir"] / "technical"
            (tech / "old_a.md").write_text(
                "# Old A\nDate: 2026-01-01\nOLD_UID_TARGET_1 alpha\n", encoding="utf-8"
            )
            (tech / "old_b.md").write_text(
                "# Old B\nDate: 2026-01-02\nFUZZY_TARGET_XYZ beta\n", encoding="utf-8"
            )
            for i in range(10):
                (tech / f"noise_{i}.md").write_text(
                    f"# Noise {i}\nDate: 2026-01-03\nMASS_NOISE_999 item {i}\n", encoding="utf-8"
                )
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            uid_a = engine.search("OLD_UID_TARGET_1", cfg=cfg, record_usage=False)[0]["uid"]

            # Exact UID only (no fuzzy scan) + mixed list (UID + fuzzy)
            engine.save_fact(
                "technical", "eff", "fact", "replacement note",
                supersedes=f"{uid_a}, FUZZY_TARGET_XYZ", cfg=cfg,
            )
            conn = engine.connect_db_readonly(cfg["db_path"])
            try:
                va = conn.execute("SELECT validity FROM chunks WHERE chunk_uid = ?", (uid_a,)).fetchone()[0]
                vb = conn.execute("SELECT validity FROM chunks WHERE path LIKE '%old_b.md'").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(va, "superseded")
            self.assertEqual(vb, "superseded")

            # Blast radius cap still blocks mass fuzzy supersede while keeping explicit UID
            engine.save_fact(
                "technical", "eff", "fact", "too broad",
                supersedes="MASS_NOISE_999", cfg=cfg,
            )
            conn2 = engine.connect_db_readonly(cfg["db_path"])
            try:
                sup_noise = conn2.execute(
                    "SELECT COUNT(*) FROM chunks WHERE path LIKE '%noise_%' AND validity = 'superseded'"
                ).fetchone()[0]
            finally:
                conn2.close()
            self.assertEqual(sup_noise, 0)

    def test_audit_regressions_m1_to_m5(self) -> None:
        # M3: Unicode line breaks and zero-width chars cannot split TSV rows
        dirty = mcp_server._clean_tsv_cell("a\u2028b\x0bc\x0cd\u200be\x00f", 40)
        self.assertEqual(len(dirty.splitlines()), 1)
        self.assertNotIn("\u200b", dirty)
        self.assertNotIn("\x00", dirty)

        # M4: boundary check, casefold expansion (ss/beta), and truncated 59-char heading safety
        self.assertEqual(
            mcp_server._strip_preview_heading("API", "# APIv2 Migration Guide", "API"),
            "# APIv2 Migration Guide",
        )
        self.assertEqual(
            mcp_server._strip_preview_heading("SSeta", "# ßeta body", "SSeta"),
            "body",
        )
        long_h = "A" * 40 + "_IMPORTANT_SUFFIX"
        self.assertEqual(
            mcp_server._strip_preview_heading(long_h, f"# {long_h} body text", long_h[:42]),
            f"# {long_h} body text",
        )

        # M1, M2, M5 on SQLite DB
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            long_body = ("filler " * 80) + "BEYOND_240_NEEDLE_999"
            (cfg["memory_dir"] / "technical" / "m5.md").write_text(
                f"# M5 Head M5_HEAD_111\n{long_body}\n", encoding="utf-8"
            )
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)

            # M1: Dropping idx_chunks_supersedes on a user_version=3 DB must trigger recreation
            conn = engine.connect_db(cfg["db_path"])
            try:
                conn.execute("DROP INDEX idx_chunks_supersedes")
                self.assertFalse(engine._schema_is_current(conn))
            finally:
                conn.close()
            reopened = engine.connect_db(cfg["db_path"], verify=False)
            try:
                self.assertTrue(engine._schema_is_current(reopened))
                self.assertIsNotNone(
                    reopened.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_chunks_supersedes'"
                    ).fetchone()
                )
                # M5: blank text_norm row with token past char 240 must match identically in search_index
                reopened.execute("UPDATE chunks SET text_norm = '' WHERE path LIKE '%m5.md'")
                reopened.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild')")
            finally:
                reopened.close()

            h_full = engine.search("M5_HEAD_111 BEYOND_240_NEEDLE_999", cfg=cfg, record_usage=False)
            h_idx = engine.search_index("M5_HEAD_111 BEYOND_240_NEEDLE_999", cfg=cfg)
            self.assertEqual([x["score"] for x in h_full], [x["score"] for x in h_idx])

            # M2: non-WAL DB stays at synchronous=FULL in _record_usage
            non_wal = Path(td) / "rollback.db"
            c_nw = sqlite3.connect(str(non_wal))
            c_nw.execute("CREATE TABLE chunks (id INTEGER PRIMARY KEY, access_count INTEGER, last_accessed TEXT)")
            c_nw.execute("INSERT INTO chunks VALUES (1, 0, '')")
            c_nw.commit()
            c_nw.close()
            engine._record_usage([{"id": 1, "compartment": "technical"}], non_wal, Path(td) / "missing.db")
            c_chk = sqlite3.connect(str(non_wal))
            try:
                self.assertEqual(c_chk.execute("SELECT access_count FROM chunks WHERE id=1").fetchone()[0], 1)
            finally:
                c_chk.close()

    def test_dirty_check_cooldown_config_propagation(self) -> None:
        from mnemosine import config

        with tempfile.TemporaryDirectory() as td:
            cfg_file = Path(td) / "mnemosine.config.json"
            cfg_file.write_text(json.dumps({"dirty_check_cooldown_sec": 1.25}), encoding="utf-8")
            self.assertEqual(config.load_config(cfg_file)["dirty_check_cooldown_sec"], 1.25)

            cfg_file.write_text(json.dumps({"dirty_check_cooldown_sec": "bad"}), encoding="utf-8")
            self.assertEqual(config.load_config(cfg_file)["dirty_check_cooldown_sec"], 5.0)

    def test_bilingual_spanish_antibodies_and_dpo_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            cfg["antibodies_path"].write_text(
                "# Anticuerpos\n\n| ID | Area | Error | Regla |\n|---|---|---|---|\n"
                "| ANT-ES-1 | estilo | ES_STYLE_TOK bad | Fix style |\n"
                "| ANT-ES-2 | escuela | ES_ACAD_TOK bad | Fix acad |\n"
                "| ANT-ES-3 | tecnico | ES_TECH_TOK bad | Fix tech |\n",
                encoding="utf-8",
            )
            cfg["dpo_dataset_path"].write_text(
                "\n".join(
                    [
                        json.dumps({"generacion": "gen4", "fecha": "2026-12-24", "categoria": "estilo", "prompt": "ES_DPO_STYLE", "rejected": "r1", "chosen": "c1"}),
                        json.dumps({"generacion": "gen4", "fecha": "2026-12-24", "categoria": "escuela", "prompt": "ES_DPO_ACAD", "rejected": "r2", "chosen": "c2"}),
                        json.dumps({"generacion": "gen4", "fecha": "2026-12-24", "categoria": "tecnico", "prompt": "ES_DPO_TECH", "rejected": "r3", "chosen": "c3"}),
                    ]
                ) + "\n",
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            conn = engine.connect_db_readonly(cfg["db_path"])
            try:
                rows = {r["heading"]: r["compartment"] for r in conn.execute("SELECT heading, compartment FROM chunks").fetchall()}
            finally:
                conn.close()
            self.assertEqual(rows.get("Antibody ANT-ES-1 [style]"), "style")
            self.assertEqual(rows.get("Antibody ANT-ES-2 [academic]"), "academic")
            self.assertEqual(rows.get("Antibody ANT-ES-3 [technical]"), "technical")
            self.assertEqual(rows.get("DPO [style] ES_DPO_STYLE"), "style")
            self.assertEqual(rows.get("DPO [academic] ES_DPO_ACAD"), "academic")
            self.assertEqual(rows.get("DPO [technical] ES_DPO_TECH"), "technical")

            g_acad = engine.get_task_guidance("ES_ACAD_TOK ES_DPO_ACAD", compartments=["academic"], cfg=cfg, record_state=False)
            self.assertEqual(len(g_acad["antibodies"]), 1)
            self.assertEqual(len(g_acad["dpo_pairs"]), 1)
            self.assertEqual(g_acad["antibodies"][0]["compartment"], "academic")
            self.assertEqual(g_acad["dpo_pairs"][0]["compartment"], "academic")


if __name__ == "__main__":
    unittest.main()
