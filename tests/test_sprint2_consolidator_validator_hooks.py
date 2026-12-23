"""Sprint 2 tests: consolidator robustness, endpoint URL policy, OOXML/ZIP validator limits, and hooks."""

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
HOOKS_DIR = REPO_ROOT / "templates" / "hooks"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import consolidator, security, validator


def _build_pptx_with_inheritance(path: Path, body_sz: str, run_sz: str | None = None) -> None:
    run_rpr = f'<a:rPr sz="{run_sz}"/>' if run_sz is not None else "<a:rPr/>"
    slide_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree>"
        '<p:sp><p:nvSpPr><p:cNvPr id="1" name="Body"/><p:cNvSpPr/><p:nvPr><p:ph type="body"/></p:nvPr></p:nvSpPr>'
        "<p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/>"
        f"<a:p><a:r>{run_rpr}<a:t>This is a slide body sentence long enough to verify readability.</a:t></a:r></a:p>"
        "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
    )
    slide_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slideLayout" '
        'Target="../slideLayouts/slideLayout1.xml"/>'
        "</Relationships>"
    )
    layout_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<p:sldLayout xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
        "<p:cSld><p:spTree><p:sp><p:nvSpPr><p:cNvPr id=\"2\" name=\"B\"/><p:cNvSpPr/><p:nvPr><p:ph type=\"body\"/></p:nvPr></p:nvSpPr>"
        f'<p:txBody><a:lstStyle><a:lvl1pPr><a:defRPr sz="{body_sz}"/></a:lvl1pPr></a:lstStyle><a:p/></p:txBody>'
        "</p:sp></p:spTree></p:cSld></p:sldLayout>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("ppt/slides/slide1.xml", slide_xml)
        zf.writestr("ppt/slides/_rels/slide1.xml.rels", slide_rels)
        zf.writestr("ppt/slideLayouts/slideLayout1.xml", layout_xml)


class TestSprint2ConsolidatorValidatorHooks(unittest.TestCase):
    def test_consolidator_raw_decode_caps_scopes_and_transcript(self) -> None:
        noisy = 'Model note {not json}\n<think>ignored</think>\n{"new_facts": [], "dpo_pairs": [], "antibodies": []} trailing {extra}'
        parsed = consolidator._parse_json_output(noisy)
        self.assertEqual(parsed, {"new_facts": [], "dpo_pairs": [], "antibodies": []})

        # Errors must not echo raw secret-bearing output
        with self.assertRaises(ValueError) as ctx:
            consolidator._parse_json_output("no json sk-1234567890abcdefghijklmnop")
        self.assertNotIn("sk-1234567890", str(ctx.exception))

        # Item caps, invalid scopes, and truncated fields
        many = {
            "new_facts": [
                {"compartment": "technical", "project": "p", "fact": "x" * 500, "scope": "bogus_scope"}
                for _ in range(50)
            ],
            "dpo_pairs": [],
            "antibodies": [],
        }
        val = consolidator.validate_consolidation_output(many)
        self.assertEqual(len(val["new_facts"]), 10)
        self.assertEqual(val["capped"], 40)
        self.assertEqual(val["invalid_scopes"], 10)
        self.assertEqual(val["truncated_fields"], 10)

        # Transcript preserves long user turns, detects accented hints, keeps chronological order
        with tempfile.TemporaryDirectory() as tmpdir:
            tj = Path(tmpdir) / "t.jsonl"
            rows = [
                {"role": "assistant", "content": "assistant leaked"},
                {"role": "user", "content": "first message " + ("A" * 2400)},
                {"role": "user", "content": "así no, quítale los guiones largos"},
            ]
            tj.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
            excerpt = consolidator.extract_transcript_excerpt(tj, max_chars=2500)
            self.assertNotIn("assistant leaked", excerpt)
            self.assertIn("así no, quítale", excerpt)
            self.assertIn("first message", excerpt)
            self.assertLess(excerpt.find("first message"), excerpt.find("así no, quítale"))

        # Dangling '<' escaped safely
        wrapped = consolidator.wrap_untrusted_data("hello <unclosed", max_chars=12)
        self.assertIn("&lt;unclo", wrapped)

    def test_endpoint_url_validation_and_retry_on_503(self) -> None:
        self.assertEqual(security.validate_endpoint_url("https://api.example.com/v1/chat"), "https://api.example.com/v1/chat")
        self.assertEqual(security.validate_endpoint_url("http://127.0.0.1:11434"), "http://127.0.0.1:11434")
        with self.assertRaises(ValueError):
            security.validate_endpoint_url("http://evil.example/v1/chat")
        with self.assertRaises(ValueError):
            security.validate_endpoint_url("file:///etc/passwd")

        # Retry 503 -> 200 and reject content=null
        calls = {"n": 0}

        class _FakeResp:
            def __init__(self, payload: bytes) -> None:
                self._payload = payload

            def read(self) -> bytes:
                return self._payload

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_open(req, timeout=120):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 503, "Service Unavailable", {}, io.BytesIO(b""))
            return _FakeResp(
                json.dumps({"choices": [{"message": {"content": '{"new_facts":[],"dpo_pairs":[],"antibodies":[]}'}}]}).encode("utf-8")
            )

        with mock.patch.dict(
            os.environ,
            {
                "MNEMOSINE_CONSOLIDATOR_API_URL": "https://api.example.com/v1/chat",
                "MNEMOSINE_CONSOLIDATOR_MODEL": "test-model",
            },
        ), mock.patch("mnemosine.engine.urlopen_safe", side_effect=_fake_open):
            res = consolidator.analyze_with_cloud("<UNTRUSTED_TRANSCRIPT_DATA>hi</UNTRUSTED_TRANSCRIPT_DATA>", retries=3, backoff_base=0.01)
            self.assertEqual(calls["n"], 2)
            self.assertEqual(res["new_facts"], [])

        def _fake_null(req, timeout=120):
            return _FakeResp(json.dumps({"choices": [{"message": {"content": None}}]}).encode("utf-8"))

        with mock.patch.dict(
            os.environ,
            {
                "MNEMOSINE_CONSOLIDATOR_API_URL": "https://api.example.com/v1/chat",
                "MNEMOSINE_CONSOLIDATOR_MODEL": "test-model",
            },
        ), mock.patch("mnemosine.engine.urlopen_safe", side_effect=_fake_null):
            with self.assertRaises(ValueError):
                consolidator.analyze_with_cloud("hi", retries=1)

    def test_validator_unverifiable_ooxml_xxe_zip_limits_and_pptx_inheritance(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)

            # 1. DOCX missing word/document.xml -> UNVERIFIABLE (never ok=True)
            bad_docx = td / "missing_doc.docx"
            with zipfile.ZipFile(bad_docx, "w") as zf:
                zf.writestr("[Content_Types].xml", "<Types/>")
            r_docx = validator.validate_file(str(bad_docx))
            self.assertFalse(r_docx["ok"])
            self.assertEqual(r_docx.get("status"), "UNVERIFIABLE")

            # 2. XXE / DOCTYPE rejected
            xxe_docx = td / "xxe.docx"
            with zipfile.ZipFile(xxe_docx, "w") as zf:
                zf.writestr("word/document.xml", '<!DOCTYPE foo [<!ENTITY xxe "boom">]><w:document/>')
            r_xxe = validator.validate_file(str(xxe_docx))
            self.assertFalse(r_xxe["ok"])
            self.assertEqual(r_xxe.get("status"), "UNVERIFIABLE")

            # 3. ZIP entry count limit exceeded
            many_zip = td / "many.docx"
            with zipfile.ZipFile(many_zip, "w") as zf:
                zf.writestr("word/document.xml", "<w:document/>")
                for i in range(validator.MAX_ZIP_ENTRIES + 5):
                    zf.writestr(f"word/extra_{i}.txt", "a")
            r_many = validator.validate_file(str(many_zip))
            self.assertFalse(r_many["ok"])
            self.assertEqual(r_many.get("status"), "UNVERIFIABLE")

            # 4. PPTX layout inheritance (12 pt -> FAIL, 18 pt -> PASS)
            p_small = td / "small_inh.pptx"
            _build_pptx_with_inheritance(p_small, "1200")
            r_small = validator.validate_file(str(p_small))
            self.assertFalse(r_small["ok"])
            self.assertGreaterEqual(r_small["resolved_inherited_runs_count"], 1)

            p_big = td / "big_inh.pptx"
            _build_pptx_with_inheritance(p_big, "1800")
            r_big = validator.validate_file(str(p_big))
            self.assertTrue(r_big["ok"])
            self.assertGreaterEqual(r_big["resolved_inherited_runs_count"], 1)

    def test_hooks_actionable_feedback_append_log_and_no_examples_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            td = Path(tmpdir)
            log_file = td / "hook.log"
            bad_md = td / "bad.md"
            bad_md.write_text("Bad em-dash \u2014 here.\n", encoding="utf-8")
            good_md = td / "good.md"
            good_md.write_text("Clean prose without violations.\n", encoding="utf-8")
            env = {**os.environ, "MNEMOSINE_HOOK_LOG": str(log_file)}

            p1 = subprocess.run(
                [sys.executable, str(HOOKS_DIR / "post_write_check.py")],
                input=json.dumps({"toolCall": {"args": {"Path": str(bad_md)}}}),
                text=True,
                capture_output=True,
                encoding="utf-8",
                env=env,
                timeout=15,
            )
            self.assertEqual(p1.returncode, 0)
            out1 = json.loads(p1.stdout)
            self.assertIn("injectSteps", out1)
            self.assertIn("FAIL", json.dumps(out1))

            p2 = subprocess.run(
                [sys.executable, str(HOOKS_DIR / "post_write_check.py")],
                input=json.dumps({"toolCall": {"args": {"Path": str(good_md)}}}),
                text=True,
                capture_output=True,
                encoding="utf-8",
                env=env,
                timeout=15,
            )
            self.assertEqual(p2.returncode, 0)
            self.assertEqual(json.loads(p2.stdout), {})
            log_lines = [l for l in log_file.read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertEqual(len(log_lines), 2)

            # session_start does not fall back to examples/ when config is corrupt
            bad_cfg = td / "bad.json"
            bad_cfg.write_text("{broken", encoding="utf-8")
            p_ss = subprocess.run(
                [sys.executable, str(HOOKS_DIR / "session_start.py")],
                input="{}",
                text=True,
                capture_output=True,
                encoding="utf-8",
                env={**os.environ, "MNEMOSINE_CONFIG": str(bad_cfg)},
                timeout=15,
            )
            self.assertEqual(p_ss.returncode, 0)
            self.assertIn("configuration could not be loaded", p_ss.stdout)
            self.assertNotIn("tasks.md", p_ss.stdout)


if __name__ == "__main__":
    unittest.main()
