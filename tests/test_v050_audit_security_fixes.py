"""Adversarial audit regression tests: XML/DTD, ReDoS, DB/compartment isolation, junctions, zip budget."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import config, engine, maintenance, security, style_detect, validator


class TestV050AuditSecurityFixes(unittest.TestCase):
    def test_utf16be_dtd_entity_blocked_and_xlsx_minimal_shared_strings_xxe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            xml_str = '<!DOCTYPE root [<!ENTITY x "EXPANSION_BYPASSED">]><root>\u3c00&x;</root>'
            for enc in ("utf-8", "utf-16", "utf-16-be", "utf-16-le"):
                docx = root / f"xxe_{enc}.docx"
                with zipfile.ZipFile(docx, "w") as zf:
                    zf.writestr("word/document.xml", xml_str.encode(enc))
                r = validator.validate_file(str(docx), profile="academic")
                self.assertEqual(r["status"], "UNVERIFIABLE", f"{enc}: {r}")
                self.assertIn("DOCTYPE/ENTITY", r.get("error", ""))

            xlsx = root / "xxe_ss.xlsx"
            with zipfile.ZipFile(xlsx, "w") as zf:
                zf.writestr("xl/workbook.xml", "<workbook/>")
                zf.writestr("xl/worksheets/sheet1.xml", "<worksheet/>")
                zf.writestr("xl/sharedStrings.xml", '<!DOCTYPE sst [<!ENTITY e "BOOM">]><sst><si><t>&e;</t></si></sst>')
            self.assertEqual(validator.validate_file(str(xlsx), profile="minimal")["status"], "UNVERIFIABLE")
            self.assertEqual(validator.validate_file(str(xlsx), profile="academic")["status"], "UNVERIFIABLE")

    def test_redos_guard_blocks_bypasses_and_allows_benign(self) -> None:
        bad_patterns = [
            r"^(a?a?)+$",
            r"^(a{0,1}a{0,1})+$",
            r"^(?:a?){1,25}$",
            r"^(?i:a|aa)+$",
            r"^(?P<g>a|aa)+$",
            r"^(.|aa)+$",
            r"^(\w|aa)+$",
            r"^([a-z]|aa)+$",
            r"(?P<g>a+)(?P=g)",
            r"(a+)\\\1",
            r"(?=a)+",
        ]
        for pat in bad_patterns:
            with self.assertRaises(ValueError, msg=f"Should reject {pat!r}"):
                style_detect._check_safe_regex(pat)

        for ok_pat in (r"(foo|bar)+", r"a+?b", r"(\.|aa)+", r"\b(?:foo|bar)\b", r"\\1", r"[]a]+", r"[^]a]+"):
            self.assertIsNotNone(style_detect._check_safe_regex(ok_pat))

        # Verify inline (?i:...) ignores ignore_case=False properly
        with self.assertRaises(ValueError):
            style_detect._check_safe_regex(r"(?i:A|aa)+", ignore_case=False)

    def test_distinct_db_paths_rejected_in_config_and_engine(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mem = root / "mem"
            (mem / "technical").mkdir(parents=True)
            cfg_p = root / "mnemosine.config.json"
            cfg_p.write_text(
                json.dumps({"workspace_root": str(root), "memory_dir": "mem", "db_path": "shared.db", "personal_db_path": "shared.db"}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                config.load_config(cfg_p)

            valid_cfg = {
                "workspace_root": root,
                "memory_dir": mem,
                "db_path": root / "same.db",
                "personal_db_path": root / "same.db",
                "compartments": {"style": ["style/"], "technical": ["technical/"], "academic": ["academic/"], "personal": ["personal/"]},
            }
            with self.assertRaises(ValueError):
                engine.index_all(cfg=valid_cfg)
            with self.assertRaises(ValueError):
                engine.save_fact("technical", "p", "fact", "c", cfg=valid_cfg)

    def test_classify_compartment_nested_personal_inbox_and_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mem = root / "memory"
            cfg = {
                "workspace_root": root,
                "memory_dir": mem,
                "inbox_by_compartment": {"personal": str(mem / "buzon_privado.md")},
                "compartments": {
                    "estilo": ["style/"],
                    "tecnico": ["technical/"],
                    "escuela": ["academic/"],
                    "privado": ["style/diario.md", "technical/privado/"],
                },
            }
            self.assertEqual(security.classify_compartment("style/diario.md", cfg), "personal")
            self.assertEqual(security.classify_compartment("technical/privado/nota.md", cfg), "personal")
            self.assertEqual(security.classify_compartment("buzon_privado.md", cfg), "personal")
            self.assertEqual(security.classify_compartment("privado/secreto.md", cfg), "personal")
            self.assertEqual(security.classify_compartment("privado-notas.md", cfg), "personal")
            self.assertEqual(security.classify_compartment("style/public.md", cfg), "style")
            self.assertEqual(security.classify_compartment("technical/public.md", cfg), "technical")
            self.assertIsNone(security.classify_compartment("impersonal/notes.md", cfg))
            self.assertIsNone(security.classify_compartment("unknown_dir/dump.md", cfg))

    def test_junction_or_symlink_caught_by_doctor_and_style_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mem = root / "memory"
            (mem / "personal").mkdir(parents=True)
            (mem / "style").mkdir(parents=True)
            (mem / "personal" / "secret.md").write_text("private diary words " * 20, encoding="utf-8")
            link = mem / "style" / "junc_personal"
            created = False
            if os.name == "nt":
                proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(mem / "personal")], capture_output=True)
                created = proc.returncode == 0
            else:
                try:
                    os.symlink(mem / "personal", link)
                    created = True
                except OSError:
                    created = False
            if not created:
                self.skipTest("OS refused creating junction/symlink")
            cfg = {
                "memory_dir": mem,
                "compartments": {"style": ["style/"], "technical": ["technical/"], "academic": ["academic/"], "personal": ["personal/"]},
            }
            sym = maintenance.check_memory_symlinks(cfg)
            self.assertFalse(sym["ok"])
            self.assertTrue(any("personal" in v for v in sym["violations"]))
            with self.assertRaises(PermissionError):
                style_detect.build_style_profile([mem / "style"], cfg=cfg)

    def test_custom_rules_and_style_profile_personal_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mem = root / "memory"
            vault = mem / "vault"
            vault.mkdir(parents=True)
            rules_p = vault / "rules.json"
            prof_p = vault / "profile.json"
            rules_p.write_text('{"hard_rules": []}', encoding="utf-8")
            prof_p.write_text('{"version": 1, "avg_sentence_words": 10, "sentence_cv": 0.3, "punct_per_100w": {"comma": 1}}', encoding="utf-8")
            cfg_p = root / "mnemosine.config.json"
            cfg_p.write_text(
                json.dumps({
                    "workspace_root": str(root),
                    "memory_dir": "memory",
                    "compartments": {"personal": ["vault/"], "style": ["style/"]},
                    "custom_validator_rules_path": "memory/vault/rules.json",
                    "style_profile_path": "memory/vault/profile.json",
                }),
                encoding="utf-8",
            )
            loaded = config.load_config(cfg_p)
            self.assertEqual(loaded["custom_validator_rules_path"], "")
            self.assertEqual(loaded["style_profile_path"], "")
            with self.assertRaises(PermissionError):
                style_detect.load_custom_rules(rules_p, cfg=loaded)
            with self.assertRaises(PermissionError):
                style_detect.load_style_profile(prof_p, cfg=loaded)

    def test_ooxml_cumulative_zip_bomb_budget_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            docx = Path(td) / "bomb.docx"
            # Each member is small enough individually, but cumulative bytes exceed patched limit.
            with zipfile.ZipFile(docx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("word/document.xml", "<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'><w:body><w:p><w:r><w:t>" + ("a" * 3000) + "</w:t></w:r></w:p></w:body></w:document>")
                zf.writestr("word/header1.xml", "<w:hdr xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'><w:p><w:r><w:t>" + ("b" * 3000) + "</w:t></w:r></w:p></w:hdr>")
            with mock.patch.object(validator, "MAX_ZIP_UNCOMPRESSED_BYTES", 4000):
                res = validator.validate_file(str(docx), profile="academic")
            self.assertEqual(res["status"], "UNVERIFIABLE")
            self.assertIn("size limit", res.get("error", ""))


if __name__ == "__main__":
    unittest.main()
