"""Second-pass adversarial audit regression tests (21 verified fixes)."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import config, engine, maintenance, security, style_detect, validator
from tests.test_v04_phase1_deep_sleep import _make_cfg


class TestV050AuditPass2Fixes(unittest.TestCase):
    def test_redos_pass2_inline_flags_nonliteral_and_poly_quantifiers(self) -> None:
        for bad in (
            r"(?i)(ab|AB)+$",
            r"((?:a)|a)+$",
            r"((?P<n>a)|a)+$",
            r"(a|\x61)+$",
            r"((?#x)a|a)+$",
            r"(ab|a{1}b)+$",
            r"(ab|a\Bb)+$",
            r"(?x)(a\ b|a b)+$",
            r"a*a*a*a*a*b",
            r"a*a*b",
            r".*.*b",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                style_detect._check_safe_regex(bad, ignore_case=False)
        for ok in (r"(foo|bar)+", r"(\.|aa)+", r"foo.*bar.*baz", r"\w+\s+\w+", r"\d+\s*\.\s*\d+\s*\.\s*\d+"):
            self.assertIsNotNone(style_detect._check_safe_regex(ok, ignore_case=False))

    def test_pptx_slidelayout_dtd_and_utf16le_valueerror_caught(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_dtd = root / "layout_dtd.pptx"
            with zipfile.ZipFile(p_dtd, "w") as zf:
                zf.writestr("ppt/slides/slide1.xml", '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>Hello</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')
                zf.writestr("ppt/slides/_rels/slide1.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" Target="../slideLayouts/slideLayout1.xml"/></Relationships>')
                zf.writestr("ppt/slideLayouts/slideLayout1.xml", '<!DOCTYPE d [<!ENTITY e "boom">]><p:sldLayout/>')
            r_dtd = validator.validate_file(str(p_dtd), profile="academic")
            self.assertEqual(r_dtd["status"], "UNVERIFIABLE")
            self.assertIn("DOCTYPE/ENTITY", r_dtd.get("error", ""))

            p_enc = root / "utf16le_decl.pptx"
            with zipfile.ZipFile(p_enc, "w") as zf:
                xml_u16 = '<?xml version="1.0" encoding="UTF-16-LE"?><p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"/>'
                zf.writestr("ppt/slides/slide1.xml", xml_u16.encode("utf-16-le"))
            r_enc = validator.validate_file(str(p_enc), profile="academic")
            self.assertEqual(r_enc["status"], "UNVERIFIABLE")

    def test_xlsx_rel_type_inlinestr_error_and_safe_member_leading_slash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            xlsx = root / "edge.xlsx"
            with zipfile.ZipFile(xlsx, "w") as zf:
                zf.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="S1" sheetId="1" r:id="rId1"/><sheet name="BadRel" sheetId="2" r:id="rId2"/></sheets></workbook>')
                zf.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
                zf.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>#REF!</t></is></c></row></sheetData></worksheet>')
                zf.writestr("xl/styles.xml", "<styleSheet/>")
            res = validator.validate_file(str(xlsx), profile="academic")
            self.assertEqual(res["sheets"], 1)
            self.assertFalse(res["ok"])
            self.assertTrue(any(f["category"] == "xlsx_formula_error" and f["location"] == "S1!A1" for f in res["findings"]))

            with zipfile.ZipFile(xlsx, "r") as zf:
                with self.assertRaises(validator.UnverifiableFileError):
                    validator._safe_read_xml_member(zf, "/../../xl/worksheets/sheet1.xml")

    def test_config_inbox_guard_hardlink_db_and_nested_personal_walk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mem = root / "mem"
            (mem / "notes").mkdir(parents=True)
            (mem / "style" / "sub").mkdir(parents=True)
            priv_inb = mem / "notes" / "my_priv_inbox.json"
            priv_inb.write_text('{"hard_rules": []}', encoding="utf-8")
            (mem / "style" / "public.md").write_text("# Pub\npublic_nested_ok\n", encoding="utf-8")
            (mem / "style" / "sub" / "secret.md").write_text("# Sec\nSECRET_NESTED_01\n", encoding="utf-8")
            cfg_p = root / "mnemosine.config.json"
            cfg_p.write_text(
                json.dumps({
                    "workspace_root": str(root),
                    "memory_dir": "mem",
                    "db_path": "pub.db",
                    "personal_db_path": "priv.db",
                    "inbox_by_compartment": {"personal": "mem/notes/my_priv_inbox.json"},
                    "compartments": {"style": ["style/"], "personal": ["style/sub/"]},
                    "style_profile_path": "mem/notes/my_priv_inbox.json",
                    "custom_validator_rules_path": "mem/notes/my_priv_inbox.json",
                }),
                encoding="utf-8",
            )
            loaded = config.load_config(cfg_p)
            self.assertEqual(loaded["style_profile_path"], "")
            self.assertEqual(loaded["custom_validator_rules_path"], "")
            pub_files = [rel for _, rel, _ in engine.list_source_files(loaded, include_personal=False)]
            self.assertTrue(any("style/public.md" in r for r in pub_files))
            self.assertFalse(any("secret.md" in r for r in pub_files))

            db_a = root / "a.db"
            db_b = root / "b.db"
            db_a.write_bytes(b"")
            try:
                os.link(db_a, db_b)
            except OSError:
                pass
            else:
                with self.assertRaises(ValueError):
                    config.assert_distinct_db_paths(db_a, db_b)

    def test_shared_personal_queue_filter_and_zw_scrub(self) -> None:
        cfg = {
            "memory_dir": Path("/mem"),
            "compartments": {"privado": ["custom_secret/"]},
            "inbox_by_compartment": {"personal": "/mem/notes/my_priv_inbox.md"},
        }
        cases = [
            ({"text": "privado/journal.md"}, "privado/journal.md"),
            ({"text": "custom_secret/a.md"}, "custom_secret/a.md"),
            ({"text": "notes/my_priv_inbox.md"}, "notes/my_priv_inbox.md"),
            ({"text": "pe\u202ersonal/diary.md"}, "pe\u202ersonal/diary.md"),
            ({"compartment": "privado", "text": "note"}, "note"),
        ]
        for obj, txt in cases:
            self.assertTrue(security.is_personal_queue_entry(obj, txt, cfg=cfg), f"Missed {obj!r}")
        scrubbed, n_red = security.scrub_secrets("sk-\u2063proj-12345678901234567890")
        self.assertGreaterEqual(n_red, 1)
        self.assertIn("[REDACTED_SECRET]", scrubbed)
        self.assertEqual(security.classify_compartment("./custom_secret/a.md", cfg), "personal")
        self.assertEqual(security.classify_compartment("custom_secret//a.md", cfg), "personal")

    def test_gc_dry_run_readonly_and_orphan_queue_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as td_tmp:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            db = Path(cfg["db_path"])
            c = sqlite3.connect(str(db))
            c.execute("CREATE TABLE only_one (x TEXT)")
            c.commit()
            jm_before = c.execute("PRAGMA journal_mode").fetchone()[0]
            c.close()
            try:
                maintenance.run_gc(cfg, dry_run=True)
            except sqlite3.OperationalError:
                pass
            c2 = sqlite3.connect(str(db))
            jm_after = c2.execute("PRAGMA journal_mode").fetchone()[0]
            tables = {r[0] for r in c2.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            c2.close()
            self.assertEqual(jm_before, jm_after)
            self.assertEqual(tables, {"only_one"})

            st_dir = Path(td_tmp) / "mnemosine_state" / "with_meta_and_queue"
            st_dir.mkdir(parents=True)
            (st_dir / "runtime_meta.json").write_text(json.dumps({"db_path": str(tmp / "gone.db")}), encoding="utf-8")
            (st_dir / "consolidation_queue.jsonl").write_text('{"text":"keep me"}\n', encoding="utf-8")
            orig = maintenance.tempfile.gettempdir
            maintenance.tempfile.gettempdir = lambda: str(td_tmp)
            try:
                maintenance._prune_orphan_runtime_dirs(cfg, dry_run=False)
            finally:
                maintenance.tempfile.gettempdir = orig
            self.assertTrue(st_dir.exists())

    def test_markup_tex_verbatim_html_comment_escaped_dollars_and_min_score_nan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "real.md").write_text("# Ok\n", encoding="utf-8")
            md_ok = root / "ok.md"
            md_ok.write_text("<!--\n```\n-->\n````code```` inline\n\\\\$$x=1$$\n", encoding="utf-8")
            self.assertTrue(validator.validate_file(str(md_ok), profile="academic")["ok"], validator.validate_file(str(md_ok)))
            md_bad_link = root / "bad_link.md"
            md_bad_link.write_text("[x](real.md bogus_trailing_stuff)\n", encoding="utf-8")
            self.assertFalse(validator.validate_file(str(md_bad_link), profile="academic")["ok"])

            tex = root / "verb.tex"
            tex.write_text(
                "\\begin{document}\n"
                "\\begin{verbatim}\n"
                "100% \\end{verbatim} \\begin{verbatim} \\ref{x} \\end{verbatim} \\end{document}\n",
                encoding="utf-8",
            )
            self.assertTrue(validator.validate_file(str(tex), profile="academic")["ok"], validator.validate_file(str(tex)))

            self.assertEqual(style_detect._strip_inline_code(r"\`not code` real"), (r"\`not code` real", 0))
            with self.assertRaises(ValueError):
                validator._apply_detect_result(
                    {"ok": True, "status": "PASS"}, [("line 1", "hello world")],
                    file_ext=".md", lang="en", register="academic",
                    min_score=float("nan"), style_profile=None, custom_slop_tics=None,
                )

    def test_hooks_stop_jwt_full_scrub_and_guard_flagless_deletes(self) -> None:
        hooks = REPO_ROOT / "templates" / "hooks"
        jwt = "eyJhbGciOiJIUzI1NiJ9." + ("A" * 4100) + ".sig1234567890"
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            state_dir = tmp / "state"
            env = {**os.environ, "MNEMOSINE_CONFIG": str(tmp / "mnemosine.config.json"), "MNEMOSINE_STATE_DIR": str(state_dir)}
            subprocess.run(
                [sys.executable, str(hooks / "stop_session_capture.py")],
                input=json.dumps({"conversationId": "j1", "lastUserInput": f"remember {jwt}"}),
                text=True, capture_output=True, encoding="utf-8", env=env, timeout=15, check=True,
            )
            q_file = state_dir / "consolidation_queue.jsonl"
            if q_file.exists():
                self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", q_file.read_text(encoding="utf-8"))

        for bad_cmd in (
            "del APUNTES.md",
            "echo ok; del APUNTES.md",
            "cmd /c del secret.txt",
            "rm APUNTES.md",
            "rmdir important_dir",
            "git restore .",
            "git branch -D main",
            "git push --force",
        ):
            p = subprocess.run(
                [sys.executable, str(hooks / "guard_destructive.py")],
                input=json.dumps({"toolCall": {"args": {"CommandLine": bad_cmd}}}),
                text=True, capture_output=True, encoding="utf-8", timeout=15, check=True,
            )
            self.assertEqual(json.loads(p.stdout)["decision"], "ask", f"Guard allowed {bad_cmd!r}")
        for ok_cmd in (
            "git branch -d merged_branch",
            'python -m mnemosine search "aislamiento del perfil"',
            'git commit -m "fix del motor"',
            "docker run --rm alpine",
            "git restore --staged foo.py",
        ):
            p_ok = subprocess.run(
                [sys.executable, str(hooks / "guard_destructive.py")],
                input=json.dumps({"toolCall": {"args": {"CommandLine": ok_cmd}}}),
                text=True, capture_output=True, encoding="utf-8", timeout=15, check=True,
            )
            self.assertEqual(json.loads(p_ok.stdout)["decision"], "allow", f"Guard blocked {ok_cmd!r}")


if __name__ == "__main__":
    unittest.main()
