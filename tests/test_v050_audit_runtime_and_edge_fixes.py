"""Adversarial audit regression tests: readonly TOCTOU, NFC/emoji, external memory_dir, GC, markup, XLSX, watch, hooks."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import config, engine, maintenance, style_detect, validator
from tests.test_v04_phase1_deep_sleep import _make_cfg


class TestV050AuditRuntimeAndEdgeFixes(unittest.TestCase):
    def setUp(self) -> None:
        engine.reset_dirty_check_cache()

    def tearDown(self) -> None:
        engine.reset_dirty_check_cache()

    def test_connect_db_readonly_missing_never_creates_ghost_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ghost = Path(td) / "ghost.db"
            with self.assertRaises(FileNotFoundError):
                engine.connect_db_readonly(ghost)
            self.assertFalse(ghost.exists())

    def test_nfd_spanish_soft_hyphen_modern_emojis_and_spanish_tech_register(self) -> None:
        nfd_bl = unicodedata.normalize("NFD", "En conclusión, es fundamental lograr una transformación digital integral.")
        self.assertGreaterEqual(len(validator.analyze_text_blocks([("line 1", nfd_bl)])), 1)
        nfd_tic = unicodedata.normalize("NFD", "Podría eventualmente impulsar una transformación digital integral.")
        r_nfd = style_detect.analyze_prose([("line 1", nfd_tic)], lang="es", register="academic")
        self.assertGreaterEqual(len(r_nfd["slop_findings"]), 2)

        sh_en = "In today's fast\u00ad-paced world, it is cru\u00adcial to note this holis\u00adtic synergy."
        self.assertGreaterEqual(len(validator.analyze_text_blocks([("line 1", sh_en)])), 1)
        r_sh = style_detect.analyze_prose([("line 1", sh_en)], lang="en", register="academic")
        self.assertGreaterEqual(len(r_sh["slop_findings"]), 2)

        for emo in ("🟢", "⭐", "⏳", "🇲🇽", "🆕"):
            hits = validator.analyze_text_blocks([("line 1", f"Estado {emo} listo")])
            self.assertTrue(any(f["category"] == "emoji" for f in hits), f"Missed {emo}")

        es_tech = (
            "El compilador de archivo.java usa JDK y JVM sobre CPU con poca RAM.\n"
            "El reporte final.docx valida SQL, TCP, TLS y XML antes de subir el paquete CSV.\n"
        )
        info = style_detect.extract_prose_blocks([(f"line {i}", l) for i, l in enumerate(es_tech.splitlines(), 1)])
        self.assertEqual(style_detect.detect_register(info, file_ext=".md"), "technical")

    def test_external_memory_dir_guidance_gc_and_archived_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as td_ws, tempfile.TemporaryDirectory() as td_mem:
            ws, mem = Path(td_ws), Path(td_mem)
            for comp in ("style", "technical", "academic", "personal"):
                (mem / comp).mkdir(parents=True)
            cfg_p = ws / "mnemosine.config.json"
            cfg_p.write_text(
                json.dumps({
                    "workspace_root": str(ws),
                    "memory_dir": str(mem),
                    "db_path": str(mem / "pub.db"),
                    "personal_db_path": str(mem / "priv.db"),
                }),
                encoding="utf-8",
            )
            cfg = config.load_config(cfg_p)
            engine.save_fact(
                "technical", "ext_test", "antibody", "EXT_MEM_SYMPTOM slide 16 pt",
                rule="Use >=16pt", initial_utility=0.40, cfg=cfg,
            )
            g = engine.get_task_guidance("EXT_MEM_SYMPTOM slide 16 pt", cfg=cfg)
            self.assertGreaterEqual(len(g["antibodies"]), 1)

            gc_dry = maintenance.run_gc(cfg, dry_run=True, min_utility=0.55)
            self.assertEqual(gc_dry["l5_archived_count"], 1)
            gc_real = maintenance.run_gc(cfg, dry_run=False, min_utility=0.55)
            self.assertEqual(gc_real["l5_archived_count"], 1)

            # Force reindex must preserve gc_archived historical state
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            hits = engine.search("EXT_MEM_SYMPTOM", include_history=True, cfg=cfg, record_usage=False)
            self.assertTrue(any(h["validity"] == "historical" for h in hits))

    def test_commonmark_angle_spaces_multi_backtick_fences_and_tex_verbatim(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Reporte Final.md").write_text("# Ok\n", encoding="utf-8")
            md = root / "index.md"
            md.write_text(
                "# Indice\n"
                "Ver [reporte](<Reporte Final.md>) y ``$$`` en linea.\n"
                "````markdown\n"
                "```python\n"
                "x = 1\n"
                "````\n",
                encoding="utf-8",
            )
            self.assertTrue(validator.validate_file(str(md), profile="academic")["ok"], validator.validate_file(str(md)))

            tex = root / "doc.tex"
            tex.write_text(
                "\\begin{document}\n"
                "\\begin{verbatim}\n"
                "$$ \\ref{fake_inside_verbatim}\n"
                "\\begin{itemize}\n"
                "\\end{verbatim}\n"
                "\\end{document}\n",
                encoding="utf-8",
            )
            self.assertTrue(validator.validate_file(str(tex), profile="academic")["ok"], validator.validate_file(str(tex)))

    def test_xlsx_backslash_rels_and_shared_strings_formula_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            xlsx = Path(td) / "bs.xlsx"
            with zipfile.ZipFile(xlsx, "w") as zf:
                zf.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Datos" sheetId="1" r:id="rId1"/></sheets></workbook>')
                zf.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets\\custom_sheet.xml"/></Relationships>')
                zf.writestr("xl/worksheets/custom_sheet.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData></worksheet>')
                zf.writestr("xl/sharedStrings.xml", '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>#REF!</t></si></sst>')
            self.assertTrue(validator.validate_file(str(xlsx), profile="minimal")["ok"])
            res = validator.validate_file(str(xlsx), profile="academic")
            self.assertFalse(res["ok"])
            self.assertTrue(any(f["category"] == "xlsx_formula_error" and f["location"] == "Datos!A1" for f in res["findings"]))

    def test_watch_initializes_missing_db_and_tracks_personal_removed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td), allow_priv_read=True)
            pub_doc = cfg["memory_dir"] / "technical" / "fresh.md"
            priv_doc = cfg["memory_dir"] / "personal" / "priv_fresh.md"
            pub_doc.write_text("# Fresh\nfresh_watch_pub_01\n", encoding="utf-8")
            priv_doc.write_text("# Priv\nfresh_watch_priv_01\n", encoding="utf-8")
            events = []
            w1 = maintenance.watch_memory(
                cfg, interval_sec=0.05, max_cycles=1, include_personal=True,
                on_sync=lambda cyc, info: events.append(info),
            )
            self.assertEqual(w1["public_synced"], 1)
            self.assertEqual(w1["personal_synced"], 1)
            self.assertTrue(cfg["db_path"].exists())
            self.assertTrue(cfg["personal_db_path"].exists())
            self.assertGreaterEqual(len(events), 1)
            self.assertIn("personal_removed", w1)

    def test_stop_hook_writes_runtime_meta_and_session_start_is_fast(self) -> None:
        hooks = REPO_ROOT / "templates" / "hooks"
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            cfg_p = tmp / "mnemosine.config.json"
            state_dir = tmp / "state"
            env = {**os.environ, "MNEMOSINE_CONFIG": str(cfg_p), "MNEMOSINE_STATE_DIR": str(state_dir)}
            p_stop = subprocess.run(
                [sys.executable, str(hooks / "stop_session_capture.py")],
                input=json.dumps({"conversationId": "c1", "lastUserInput": "ok", "terminationReason": "idle"}),
                text=True, capture_output=True, encoding="utf-8", env=env, timeout=15,
            )
            self.assertEqual(p_stop.returncode, 0, p_stop.stderr)
            self.assertTrue((state_dir / "runtime_meta.json").exists())
            meta = json.loads((state_dir / "runtime_meta.json").read_text(encoding="utf-8"))
            self.assertEqual(Path(meta["db_path"]).resolve(), Path(cfg["db_path"]).resolve())

            t0 = time.perf_counter()
            p_ss = subprocess.run(
                [sys.executable, str(hooks / "session_start.py")],
                input="{}", text=True, capture_output=True, encoding="utf-8", env=env, timeout=15,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(p_ss.returncode, 0, p_ss.stderr)
            self.assertIn("injectSteps", p_ss.stdout)
            self.assertLess(elapsed_ms, 500.0, f"session_start took {elapsed_ms:.1f}ms")


if __name__ == "__main__":
    unittest.main()
