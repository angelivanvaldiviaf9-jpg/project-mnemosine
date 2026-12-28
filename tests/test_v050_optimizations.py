"""Regression and adversarial tests for v0.5.0 performance optimizations."""

from __future__ import annotations

import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest import mock
import zipfile

from mnemosine import config, engine, maintenance, security, style_detect, validator


def _make_cfg(ws: Path, *, allow_personal_read: bool = False) -> dict:
    mem = ws / ".memoria"
    for sub in ("technical", "style", "academic", "personal"):
        (mem / sub).mkdir(parents=True, exist_ok=True)
    return {
        "workspace_root": ws,
        "memory_dir": mem,
        "db_path": mem / "mnemosine.db",
        "personal_db_path": mem / "mnemosine_personal.db",
        "antibodies_path": mem / "technical" / "antibodies.md",
        "dpo_dataset_path": mem / "technical" / "dpo_dataset.jsonl",
        "episodes_path": mem / "technical" / "episodes.md",
        "compartments": {
            "style": ["style/"],
            "academic": ["academic/"],
            "personal": ["personal/"],
            "technical": ["technical/"],
        },
        "inbox_by_compartment": {
            "technical": str(mem / "technical" / "inbox.md"),
            "personal": str(mem / "personal" / "inbox.md"),
        },
        "allow_personal_read": allow_personal_read,
        "allow_personal_write": False,
        "use_embeddings": False,
        "sqlite_synchronous": "FULL",
    }


def _build_docx(path: Path, body_xml: str, extra_xml: dict[str, str] | None = None) -> None:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body_xml}</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        zf.writestr("word/document.xml", doc_xml)
        for name, xml_str in (extra_xml or {}).items():
            zf.writestr(name, xml_str)


def _create_dir_link(target: Path, link: Path) -> bool:
    try:
        os.symlink(str(target), str(link), target_is_directory=True)
        return True
    except OSError:
        pass
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            text=True,
        )
        return proc.returncode == 0 and link.exists()
    return False


def _ref_norm_basic(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", style_detect.strip_zero_width(text))
    no_acc = "".join(c for c in nfkd if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", no_acc).strip().lower()


def _ref_norm_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(c for c in nfkd if not unicodedata.combining(c))
    return stripped.lower()


class TestV050Optimizations(unittest.TestCase):
    def test_opt1_scandir_discovery_dirty_check_and_symlink_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            cfg = _make_cfg(ws)
            outside = root / "outside.md"
            outside.write_text("# Outside secret\nShould never be indexed.\n", encoding="utf-8")

            tech_nested = cfg["memory_dir"] / "technical" / "sub"
            tech_nested.mkdir(parents=True, exist_ok=True)
            doc = tech_nested / "guide.md"
            doc.write_text("# Guide\nInitial alpha token content.\n", encoding="utf-8")
            for k in range(3):
                (tech_nested / f"keep_{k}.md").write_text(f"# Keep {k}\nStable content {k}.\n", encoding="utf-8")
            priv = cfg["memory_dir"] / "personal" / "secret.md"
            priv.write_text("# Secret\nPrivate token beta.\n", encoding="utf-8")
            (cfg["memory_dir"] / "backups").mkdir(parents=True, exist_ok=True)
            (cfg["memory_dir"] / "backups" / "ignored.md").write_text("# Ignored\n", encoding="utf-8")

            # Hostile symlinks/junctions
            file_sym_out = cfg["memory_dir"] / "technical" / "escape.md"
            file_sym_priv = cfg["memory_dir"] / "technical" / "cross.md"
            dir_link_priv = cfg["memory_dir"] / "technical" / "priv_dir_link"
            created_any_file_sym = False
            try:
                os.symlink(str(outside), str(file_sym_out))
                os.symlink(str(priv), str(file_sym_priv))
                created_any_file_sym = True
            except OSError:
                pass
            created_dir_link = _create_dir_link(cfg["memory_dir"] / "personal", dir_link_priv)

            try:
                pub = [rel for _, rel, _ in engine.list_source_files(cfg, include_personal=False)]
                self.assertEqual(
                    pub,
                    [
                        ".memoria/technical/sub/guide.md",
                        ".memoria/technical/sub/keep_0.md",
                        ".memoria/technical/sub/keep_1.md",
                        ".memoria/technical/sub/keep_2.md",
                    ],
                )

                all_files = [rel for _, rel, _ in engine.list_source_files(cfg, include_personal=True)]
                self.assertIn(".memoria/technical/sub/guide.md", all_files)
                self.assertIn(".memoria/personal/secret.md", all_files)
                if created_any_file_sym:
                    self.assertNotIn(".memoria/technical/escape.md", all_files)
                    self.assertNotIn(".memoria/technical/cross.md", all_files)
                if created_dir_link:
                    self.assertFalse(any("priv_dir_link" in r for r in all_files))

                engine.index_all(cfg=cfg)
                engine._DIRTY_CHECK_CACHE.clear()
                r0 = engine._sync_dirty_files_if_needed(cfg["db_path"], False, cfg, cooldown_sec=0.0)
                self.assertEqual(r0["synced"], 0)
                self.assertEqual(r0["removed"], 0)

                time.sleep(0.02)
                doc.write_text("# Guide\nUpdated gamma token content with more length.\n", encoding="utf-8")
                engine._DIRTY_CHECK_CACHE.clear()
                r1 = engine._sync_dirty_files_if_needed(cfg["db_path"], False, cfg, cooldown_sec=0.0)
                self.assertEqual(r1["synced"], 1)
                hits = engine.search("gamma", cfg=cfg, record_usage=False, dirty_cooldown=60.0)
                self.assertEqual(len(hits), 1)

                doc.unlink()
                engine._DIRTY_CHECK_CACHE.clear()
                r2 = engine._sync_dirty_files_if_needed(cfg["db_path"], False, cfg, cooldown_sec=0.0)
                self.assertEqual(r2["removed"], 1)
            finally:
                if created_dir_link:
                    try:
                        if dir_link_priv.is_symlink():
                            dir_link_priv.unlink()
                        else:
                            os.rmdir(dir_link_priv)
                    except OSError:
                        pass

    def test_opt2_lazy_security_imports_and_normalize_parity(self) -> None:
        code = (
            "import sys, mnemosine.security as s; "
            "assert 'urllib.request' not in sys.modules, 'urllib.request loaded eagerly'; "
            "assert 'urllib.error' not in sys.modules, 'urllib.error loaded eagerly'; "
            "assert s._SECRET_PATTERNS_CACHE is None, 'secret patterns compiled eagerly'; "
            "assert s._SAFE_REDIRECT_HANDLER_CLS is None, 'redirect handler built eagerly'"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

        # Compatibility checks
        pats = security._SECRET_PATTERNS
        self.assertEqual(len(pats), 12)
        scrubbed, count = security.scrub_secrets("token=sk-proj-1234567890abcdefghijklmnop")
        self.assertGreaterEqual(count, 1)
        self.assertIn("[REDACTED_SECRET]", scrubbed)
        self.assertNotIn("1234567890", scrubbed)

        handler = security._SafeRedirectHandler()
        self.assertIsNotNone(handler)
        self.assertEqual(security.validate_endpoint_url("https://example.com/v1"), "https://example.com/v1")
        with self.assertRaises(ValueError):
            security.validate_endpoint_url("http://example.com/v1")

        samples = ["", "Hello World", "espanol", "España, año, pingüino, ÁRBOL", "foo\u200bbar"]
        for s in samples:
            self.assertEqual(security.normalize_text(s), _ref_norm_text(s))

    def test_opt3_single_pass_docx_zip_open_and_xxe_block(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dx = Path(td) / "report.docx"
            callout_ppr = (
                "<w:pPr>"
                '<w:pBdr><w:left w:val="single" w:sz="12" w:color="888888"/></w:pBdr>'
                '<w:shd w:val="clear" w:fill="F2F2F2"/>'
                "</w:pPr>"
            )
            body = (
                '<w:p><w:r><w:t>Indice</w:t></w:r></w:p>'
                "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>A</w:t></w:r></w:p></w:tc></w:tr>"
                "<w:tr><w:tc><w:p><w:r><w:t>B</w:t></w:r></w:p></w:tc></w:tr>"
                "<w:tr><w:tc><w:p><w:r><w:t>C</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
                f"<w:p>{callout_ppr}<w:r><w:t>Texto con guion largo \u2014 prohibido.</w:t></w:r></w:p>"
                f"<w:p>{callout_ppr}<w:r><w:t>Segundo recuadro lateral.</w:t></w:r></w:p>"
                f"<w:p>{callout_ppr}<w:r><w:t>Tercer recuadro lateral.</w:t></w:r></w:p>"
            )
            _build_docx(dx, body, extra_xml={"word/header1.xml": '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:p><w:r><w:t>Header</w:t></w:r></w:p></w:hdr>'})

            real_zf = zipfile.ZipFile
            open_count = 0

            def counting_zf(*args, **kwargs):
                nonlocal open_count
                open_count += 1
                return real_zf(*args, **kwargs)

            with mock.patch("mnemosine.validator.zipfile.ZipFile", side_effect=counting_zf):
                res = validator.validate_file(str(dx), profile="academic", detect=True)

            self.assertEqual(open_count, 1)
            cats = {f["category"] for f in res["findings"]}
            self.assertIn("ai_typography", cats)
            self.assertIn("docx_fake_toc", cats)
            self.assertIn("docx_callout_overuse", cats)

            # Hostile DTD/XXE DOCX must still return UNVERIFIABLE.
            xxe = Path(td) / "xxe.docx"
            with zipfile.ZipFile(xxe, "w") as zf:
                zf.writestr(
                    "word/document.xml",
                    '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "boom">]><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>&e;</w:t></w:r></w:p></w:body></w:document>',
                )
            res_xxe = validator.validate_file(str(xxe), profile="academic")
            self.assertEqual(res_xxe["status"], "UNVERIFIABLE")

    def test_opt4_prefix_filter_near_duplicates_past_400(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "dup.db"
            conn = engine.connect_db(db)
            try:
                rows_to_insert = []
                shared_tail = " ".join(f"comunword{k}" for k in range(25))
                for i in range(455):
                    if i in (420, 445):
                        txt = f"{shared_tail} especialdupalpha especialdupbeta"
                    else:
                        uniq = " ".join(f"uniq{i}tok{k}" for k in range(26))
                        txt = uniq
                    norm = security.normalize_text(txt)
                    rows_to_insert.append(
                        (
                            f"pub:{i:016x}",
                            f".memoria/technical/doc_{i}.md",
                            "technical",
                            f"Heading {i}",
                            1,
                            3,
                            "2026-12-01",
                            "active",
                            txt,
                            norm,
                        )
                    )
                with engine.write_tx(conn):
                    conn.executemany(
                        """
                        INSERT INTO chunks (chunk_uid, path, compartment, heading, line_start, line_end, doc_date, validity, text, text_norm)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows_to_insert,
                    )

                found = maintenance._find_near_duplicates(conn, threshold=0.82, max_pairs=25)
                # Brute-force reference over all 455 rows
                all_rows = conn.execute(
                    "SELECT id, chunk_uid, path, heading, doc_date, text_norm FROM chunks ORDER BY compartment, id ASC"
                ).fetchall()
                items = []
                for r in all_rows:
                    toks = frozenset(t for t in maintenance._TOKEN_RE.findall(str(r["text_norm"])) if t not in engine.STOPWORDS)
                    items.append((int(r["id"]), str(r["chunk_uid"]), str(r["path"]), str(r["heading"]), str(r["doc_date"]), toks))
                expected = []
                for i in range(len(items)):
                    for j in range(i + 1, len(items)):
                        a, b = items[i], items[j]
                        if a[2] == b[2] and a[3] == b[3]:
                            continue
                        inter = len(a[5] & b[5])
                        union = len(a[5]) + len(b[5]) - inter
                        sim = inter / union if union else 0.0
                        if sim >= 0.82:
                            expected.append((a[1], b[1], round(sim, 3)))

                self.assertEqual(len(expected), 1)
                self.assertEqual(
                    [(p["older_uid"], p["newer_uid"], p["similarity"]) for p in found],
                    expected,
                )
            finally:
                conn.close()

    def test_opt5_norm_basic_fast_path_and_cache_equivalence(self) -> None:
        samples = [
            "",
            "Alpha",
            "   Mixed\tCASE\n  text   ",
            "Configuración técnica en español: ñ, á, é, í, ó, ú, ü",
            "zero\u200bwidth\ufeffchars\u00adhere",
            "A" * 100 + "   " + "B" * 20,
            "Texto largo con múltiples acentos y espacios\t\t" * 4,
        ]
        style_detect._norm_short_cached.cache_clear()
        for s in samples:
            self.assertEqual(style_detect._norm_basic(s), _ref_norm_basic(s))
        # Repeat short lookup to confirm cache hit works cleanly.
        self.assertEqual(style_detect._norm_basic("Alpha"), "alpha")
        self.assertGreaterEqual(style_detect._norm_short_cached.cache_info().hits, 1)

    def test_opt6_regex_cache_and_ro_pool_reuse_invalidation_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            cfg = _make_cfg(ws, allow_personal_read=True)
            pub_file = cfg["memory_dir"] / "technical" / "notes.md"
            pub_file.write_text("# Notes\nOriginal needleword alpha.\n", encoding="utf-8")
            priv_file = cfg["memory_dir"] / "personal" / "diary.md"
            priv_file.write_text("# Diary\nPrivate diaryword secret.\n", encoding="utf-8")
            (cfg["memory_dir"] / "technical" / "antibodies.md").write_text(
                "# Antibodies\n### [ANT-001] Avoid bad pattern\n- Symptom: needleword style\n- Rule: keep clean\n",
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg)

            engine._compile_token_pattern.cache_clear()
            with engine.readonly_conn_pool() as pool:
                r1 = engine.search("needleword", cfg=cfg, record_usage=False, dirty_cooldown=60.0)
                self.assertTrue(r1)
                pub_key = pool._key(cfg["db_path"])
                conn1 = pool._conns[pub_key][0]

                _ = engine.search_index("needleword", cfg=cfg)
                _ = engine.get_details([r1[0]["uid"]], cfg=cfg, dirty_cooldown=60.0)
                _ = engine.get_task_guidance("needleword", cfg=cfg, record_state=False, dirty_cooldown=60.0)
                conn2 = pool._conns[pub_key][0]
                self.assertIs(conn1, conn2)
                self.assertGreaterEqual(engine._compile_token_pattern.cache_info().hits, 1)

                # Personal DB uses a distinct connection entry.
                pr = engine.search("diaryword", compartments=["personal"], include_personal=True, cfg=cfg, record_usage=False, dirty_cooldown=60.0)
                self.assertEqual(len(pr), 1)
                priv_key = pool._key(cfg["personal_db_path"])
                self.assertNotEqual(pub_key, priv_key)
                self.assertIsNot(pool._conns[pub_key][0], pool._conns[priv_key][0])

                # save_fact invalidates the public pooled connection and new text is immediately visible.
                engine.save_fact("technical", "proj", "fact", "FreshPoolToken verified.", cfg=cfg)
                r_new = engine.search("freshpooltoken", cfg=cfg, record_usage=False, dirty_cooldown=60.0)
                self.assertEqual(len(r_new), 1)

                # Editing a file + dirty-check also invalidates and surfaces fresh text.
                time.sleep(0.02)
                pub_file.write_text("# Notes\nOriginal needleword alpha and DirtyPoolRefresh.\n", encoding="utf-8")
                engine._DIRTY_CHECK_CACHE.clear()
                r_dirty = engine.search("dirtypoolrefresh", cfg=cfg, record_usage=False, dirty_cooldown=0.0)
                self.assertEqual(len(r_dirty), 1)

            # Pool must be empty and all handles closed on context exit.
            self.assertEqual(len(pool._conns), 0)
            self.assertIsNone(engine._ACTIVE_RO_POOL.get())

    def test_opt7_compiled_compartment_cache_mutation_safety_and_speed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / "ws"
            cfg = _make_cfg(ws)
            security._compile_compartment_rules.cache_clear()

            self.assertEqual(security.classify_compartment("technical/note.md", cfg), "technical")
            self.assertEqual(security.classify_compartment("technical/note.md", cfg), "technical")
            self.assertEqual(security._compile_compartment_rules.cache_info().hits, 1)

            # Dot-files (matching Path.stem parity) and path traversal edge cases.
            self.assertTrue(security.is_personal_rel_path("personal.md", cfg))
            self.assertTrue(security.is_personal_rel_path("personal-notes.md", cfg))
            self.assertFalse(security.is_personal_rel_path(".personal.md", cfg))
            self.assertEqual(security.classify_compartment(".personal.md", cfg), "technical")
            self.assertFalse(security.is_personal_rel_path(".gitignore", cfg))
            self.assertIsNone(security.classify_compartment("../personal/x.md", cfg))
            self.assertFalse(security.is_personal_rel_path("../personal/x.md", cfg))

            # In-place mutation of cfg["compartments"] (including Spanish aliases) must take effect immediately.
            cfg["compartments"]["privado"] = ["boveda/"]
            cfg["compartments"]["estilo"] = ["voz/"]
            cfg["compartments"]["tecnico"] = ["lab/"]
            cfg["compartments"]["escuela"] = ["clases/"]
            self.assertEqual(security.classify_compartment("boveda/secreto.md", cfg), "personal")
            self.assertTrue(security.is_personal_rel_path("boveda/secreto.md", cfg))
            self.assertEqual(security.classify_compartment("voz/tono.md", cfg), "style")
            self.assertEqual(security.classify_compartment("lab/notas.md", cfg), "technical")
            self.assertEqual(security.classify_compartment("clases/java.md", cfg), "academic")

            # In-place mutation of inbox_by_compartment.personal must take effect immediately.
            custom_priv_inbox = cfg["memory_dir"] / "technical" / "custom_priv_in.md"
            cfg["inbox_by_compartment"]["personal"] = str(custom_priv_inbox)
            self.assertEqual(security.classify_compartment("technical/custom_priv_in.md", cfg), "personal")
            self.assertTrue(security.is_personal_rel_path("technical/custom_priv_in.md", cfg))


if __name__ == "__main__":
    unittest.main()
