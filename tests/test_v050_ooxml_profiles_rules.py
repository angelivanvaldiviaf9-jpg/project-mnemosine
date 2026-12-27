"""Phase 2 tests: style profiles, personal isolation, custom rules ReDoS guard, OOXML checks, and --compare CLI."""

import json
import os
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

from mnemosine import style_detect, validator


def _make_docx(path: Path, body_inner: str) -> None:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body_inner}</w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", xml)


def _make_pptx(path: Path, text: str, lang: str = "en-US") -> None:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/><a:lstStyle/>"
        f'<a:p><a:r><a:rPr lang="{lang}" sz="2000"/><a:t>{text}</a:t></a:r></a:p>'
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", xml)


class TestV050OoxmlProfilesRules(unittest.TestCase):
    def test_style_profile_roundtrip_and_personal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            style_dir = root / "memory" / "style"
            priv_dir = root / "memory" / "personal"
            style_dir.mkdir(parents=True)
            priv_dir.mkdir(parents=True)
            sample = style_dir / "voice.md"
            sample.write_text(
                "# Voice\n"
                "Short point first. Then I explain why the parser failed on Monday during a quick test run. "
                "No fluff here! When benchmarks run slow, I usually inspect disk sync before blaming the CPU. "
                "Keep numbers exact, write clean paths, and skip filler intros whenever possible.\n\n"
                "On Tuesday we dropped latency by half. Simple changes won. "
                "When a query returns noisy rows, I trim the index filter before adding extra caches.\n",
                encoding="utf-8",
            )
            secret = priv_dir / "diary.md"
            secret.write_text("Private personal journal entry with enough words for testing isolation " * 6, encoding="utf-8")
            cfg = {"memory_dir": root / "memory", "compartments": {"personal": ["personal/"], "style": ["style/"], "technical": ["technical/"], "academic": ["academic/"]}}

            prof = style_detect.build_style_profile([style_dir], cfg=cfg)
            self.assertEqual(prof["version"], 1)
            self.assertEqual(prof["sample_count"], 1)
            self.assertGreaterEqual(prof["total_words"], 60)
            out_path = root / "voice_profile.json"
            out_path.write_text(json.dumps(prof), encoding="utf-8")
            loaded = style_detect.load_style_profile(out_path)
            self.assertEqual(loaded["total_words"], prof["total_words"])

            # Direct personal path must raise PermissionError
            with self.assertRaises(PermissionError):
                style_detect.build_style_profile([secret], cfg=cfg)
            with self.assertRaises(PermissionError):
                style_detect.build_style_profile([priv_dir], cfg=cfg)

            # Symlink pointing to personal/ must raise PermissionError (skip if OS denies symlink)
            link = style_dir / "sneaky_link.md"
            try:
                os.symlink(secret, link)
            except OSError:
                pass
            else:
                with self.assertRaises(PermissionError):
                    style_detect.build_style_profile([style_dir], cfg=cfg)
                link.unlink()

            # Voice drift detects semicolon explosion vs baseline
            semi_txt = "First clause; second clause; third clause; fourth clause; fifth clause; sixth clause; seventh clause."
            det = style_detect.analyze_prose([("line 1", semi_txt)], lang="en", register="academic", style_profile=loaded)
            self.assertIn("voice_drift", det)
            self.assertLess(det["voice_drift"]["match_score"], 100.0)
            self.assertTrue(any(d["metric"] == "punct.semicolon" for d in det["voice_drift"]["deviations"]))

    def test_custom_rules_valid_and_hostile_redos(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good = root / "rules.json"
            good.write_text(
                json.dumps(
                    {
                        "hard_rules": [{"category": "banned_name", "rule": "Banned cheesy name", "pattern": r"\bAcmeControl\b"}],
                        "slop_tics": [{"type": "custom_tic", "weight": 4.0, "rule": "Custom filler", "pattern": r"\bbasically speaking\b", "hint": "Delete it.", "lang": "en"}],
                    }
                ),
                encoding="utf-8",
            )
            loaded = style_detect.load_custom_rules(good)
            target = root / "doc.md"
            target.write_text("Basically speaking, AcmeControl shipped a patch today.\n", encoding="utf-8")
            res = validator.validate_file(str(target), profile="academic", detect=True, lang="en", custom_rules=loaded)
            self.assertFalse(res["ok"])
            self.assertTrue(any(f["category"] == "banned_name" for f in res["findings"]))
            self.assertTrue(any(f["type"] == "custom_tic" for f in res["detect"]["slop_findings"]))

            for bad_pat in (r"(a+)+", r"((foo)*)+", r"(foo|foo)+", r"(.*)+", r"(a)\1+", "x" * 260):
                bad = root / "bad.json"
                bad.write_text(json.dumps({"hard_rules": [{"pattern": bad_pat}]}), encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Should reject {bad_pat!r}"):
                    style_detect.load_custom_rules(bad)

            too_many = root / "many.json"
            too_many.write_text(json.dumps({"hard_rules": [{"pattern": f"tok{i}"} for i in range(101)]}), encoding="utf-8")
            with self.assertRaises(ValueError):
                style_detect.load_custom_rules(too_many)

    def test_docx_structural_fake_toc_native_toc_and_callouts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_toc = root / "fake_toc.docx"
            rows = "".join(f"<w:tr><w:tc><w:p><w:r><w:t>Sec {i}</w:t></w:r></w:p></w:tc></w:tr>" for i in range(3))
            _make_docx(fake_toc, f"<w:p><w:r><w:t>Indice</w:t></w:r></w:p><w:tbl>{rows}</w:tbl>")
            r_fake = validator.validate_file(str(fake_toc), profile="academic")
            self.assertFalse(r_fake["ok"])
            self.assertTrue(any(f["category"] == "docx_fake_toc" for f in r_fake["findings"]))

            native_toc = root / "native_toc.docx"
            _make_docx(native_toc, f'<w:p><w:r><w:instrText> TOC \\o "1-3" </w:instrText></w:r></w:p><w:p><w:r><w:t>Indice</w:t></w:r></w:p><w:tbl>{rows}</w:tbl>')
            self.assertTrue(validator.validate_file(str(native_toc), profile="academic")["ok"])

            sdt_toc = root / "sdt_toc.docx"
            _make_docx(sdt_toc, f'<w:sdt><w:sdtPr><w:docPartObj><w:docPartGallery w:val="Table of Contents"/></w:docPartObj></w:sdtPr></w:sdt><w:p><w:r><w:t>Contents</w:t></w:r></w:p><w:tbl>{rows}</w:tbl>')
            self.assertTrue(validator.validate_file(str(sdt_toc), profile="academic")["ok"])

            callout_xml = (
                '<w:p><w:pPr><w:pBdr><w:left w:val="single"/></w:pBdr>'
                '<w:shd w:fill="EAEAEA"/></w:pPr><w:r><w:t>Box text</w:t></w:r></w:p>'
            )
            two_boxes = root / "two_boxes.docx"
            _make_docx(two_boxes, callout_xml * 2)
            self.assertTrue(validator.validate_file(str(two_boxes), profile="academic")["ok"])

            three_boxes = root / "three_boxes.docx"
            _make_docx(three_boxes, callout_xml * 3)
            r_boxes = validator.validate_file(str(three_boxes), profile="academic")
            self.assertFalse(r_boxes["ok"])
            self.assertTrue(any(f["category"] == "docx_callout_overuse" for f in r_boxes["findings"]))

    def test_pptx_language_mismatch_and_corrupt_detect_unverifiable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            es_as_en = root / "mismatch.pptx"
            _make_pptx(es_as_en, "La arquitectura de memoria separa los datos privados de forma segura.", lang="en-US")
            r_mis = validator.validate_file(str(es_as_en), profile="academic", detect=True)
            self.assertFalse(r_mis["ok"])
            self.assertTrue(any(f["category"] == "pptx_language_mismatch" for f in r_mis["findings"]))
            self.assertIn("detect", r_mis)

            en_ok = root / "en_ok.pptx"
            _make_pptx(en_ok, "The memory engine isolates private records into a separate file.", lang="en-US")
            self.assertTrue(validator.validate_file(str(en_ok), profile="academic")["ok"])

            corrupt = root / "corrupt.docx"
            corrupt.write_bytes(b"not a zip file")
            r_cor = validator.validate_file(str(corrupt), profile="academic", detect=True)
            self.assertFalse(r_cor["ok"])
            self.assertEqual(r_cor["status"], "UNVERIFIABLE")
            self.assertNotIn("detect", r_cor)

    def test_cli_compare_improved_and_regressed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            slop = root / "before.md"
            slop.write_text(
                "In today's fast-paced world, it is crucial to note that this holistic platform is not only fast, "
                "but also reliable, enabling seamless synergy across the ever-evolving landscape. "
                "Furthermore, we unlock the potential of robust ecosystem design. Furthermore, it is a testament to speed. "
                "Furthermore, it plays a pivotal role in every workflow.\n",
                encoding="utf-8",
            )
            clean = root / "after.md"
            clean.write_text(
                "The new index cut search latency in half on my laptop. We dropped the heavy startup scan first. "
                "Afterward, simple single-JOIN queries returned exact lines directly from SQLite without loading the whole file. "
                "That change mattered more than tuning weights.\n",
                encoding="utf-8",
            )
            p_imp = subprocess.run(
                [sys.executable, str(SRC_DIR / "mnemosine" / "validator.py"), "--compare", str(slop), str(clean), "--json"],
                text=True, capture_output=True, encoding="utf-8", timeout=15,
            )
            self.assertEqual(p_imp.returncode, 0, p_imp.stderr)
            self.assertEqual(json.loads(p_imp.stdout)["compare"]["verdict"], "IMPROVED")

            p_reg = subprocess.run(
                [sys.executable, str(SRC_DIR / "mnemosine" / "validator.py"), "--compare", str(clean), str(slop), "--json"],
                text=True, capture_output=True, encoding="utf-8", timeout=15,
            )
            self.assertEqual(p_reg.returncode, 1)
            self.assertEqual(json.loads(p_reg.stdout)["compare"]["verdict"], "REGRESSED")


if __name__ == "__main__":
    unittest.main()
