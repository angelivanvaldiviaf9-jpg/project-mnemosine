"""Phase C tests: structural .xlsx, Markdown, and LaTeX validators."""

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import validator


def _make_xlsx(path: Path, sheet_defs: list[tuple[str, str]], shared: list[str] | None = None) -> None:
    wb_sheets = "".join(
        f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"/>'
        for i, (name, _) in enumerate(sheet_defs, start=1)
    )
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{wb_sheets}</sheets></workbook>"
    )
    rels = "".join(
        f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(sheet_defs) + 1)
    )
    rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{rels}</Relationships>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", rels_xml)
        for i, (_, body) in enumerate(sheet_defs, start=1):
            zf.writestr(
                f"xl/worksheets/sheet{i}.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"<sheetData>{body}</sheetData></worksheet>",
            )
        if shared is not None:
            si_xml = "".join(f"<si><t>{s}</t></si>" for s in shared)
            zf.writestr(
                "xl/sharedStrings.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f"{si_xml}</sst>",
            )


class TestV050XlsxAndMarkup(unittest.TestCase):
    def test_xlsx_clean_empty_errors_and_unverifiable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ok_xlsx = root / "ok.xlsx"
            _make_xlsx(
                ok_xlsx,
                [("Data", '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><f>1+2</f><v>3</v></c></row>')],
                shared=["Revenue"],
            )
            self.assertTrue(validator.validate_file(str(ok_xlsx), profile="academic")["ok"])
            self.assertTrue(validator.validate_file(str(ok_xlsx), profile="minimal")["ok"])

            bad_xlsx = root / "bad.xlsx"
            _make_xlsx(
                bad_xlsx,
                [
                    ("Summary", '<row r="1"><c r="A1" t="e"><v>#REF!</v></c><c r="B2"><v>#DIV/0!</v></c></row>'),
                    ("BlankTab", ""),
                ],
            )
            r_bad = validator.validate_file(str(bad_xlsx), profile="academic")
            self.assertFalse(r_bad["ok"])
            locs = {(f["category"], f["location"]) for f in r_bad["findings"]}
            self.assertIn(("xlsx_formula_error", "Summary!A1"), locs)
            self.assertIn(("xlsx_formula_error", "Summary!B2"), locs)
            self.assertIn(("xlsx_empty_sheet", "BlankTab"), locs)

            # XXE inside XLSX -> UNVERIFIABLE in both minimal and academic
            xxe = root / "xxe.xlsx"
            with zipfile.ZipFile(xxe, "w") as zf:
                zf.writestr("xl/workbook.xml", '<!DOCTYPE x [<!ENTITY e "1">]><workbook/>')
                zf.writestr("xl/worksheets/sheet1.xml", "<worksheet/>")
            self.assertEqual(validator.validate_file(str(xxe), profile="minimal")["status"], "UNVERIFIABLE")
            self.assertEqual(validator.validate_file(str(xxe), profile="academic")["status"], "UNVERIFIABLE")

            # Corrupt XLSX -> UNVERIFIABLE
            corrupt = root / "corrupt.xlsx"
            corrupt.write_bytes(b"not a zip")
            self.assertEqual(validator.validate_file(str(corrupt), profile="minimal")["status"], "UNVERIFIABLE")

    def test_markdown_unclosed_fence_math_and_broken_links(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "real.md").write_text("# Real\nOK.\n", encoding="utf-8")
            good_md = root / "good.md"
            good_md.write_text(
                "# Doc\n[ok](real.md) [sec](#top) [web](https://example.com)\n"
                "$$E = mc^2$$\n```python\n# [fake](nope.md) $$\n```\n",
                encoding="utf-8",
            )
            self.assertTrue(validator.validate_file(str(good_md), profile="academic")["ok"])

            bad_md = root / "bad.md"
            bad_md.write_text(
                "# Bad\n[broken](missing_file.md)\n$$\nx = 1\n```python\nprint(1)\n",
                encoding="utf-8",
            )
            r_bad = validator.validate_file(str(bad_md), profile="academic")
            cats = {f["category"] for f in r_bad["findings"]}
            self.assertIn("markup_broken_link", cats)
            self.assertIn("markup_unclosed_fence", cats)
            self.assertIn("markup_unclosed_math", cats)

    def test_latex_valid_orphan_ref_unclosed_env_and_broken_input(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "chap.tex").write_text("% comment\n", encoding="utf-8")
            ok_tex = root / "ok.tex"
            ok_tex.write_text(
                "\\begin{document}\n\\input{chap}\n\\label{eq:one}\nSee \\eqref{eq:one}.\n\\end{document}\n",
                encoding="utf-8",
            )
            self.assertTrue(validator.validate_file(str(ok_tex), profile="academic")["ok"])

            bad_tex = root / "bad.tex"
            bad_tex.write_text(
                "\\begin{document}\n\\begin{itemize}\n\\item See \\ref{fig:nope}.\n"
                "\\includegraphics{missing_fig}\n\\end{document}\n",
                encoding="utf-8",
            )
            r_bad = validator.validate_file(str(bad_tex), profile="academic")
            cats = {f["category"] for f in r_bad["findings"]}
            self.assertIn("latex_orphan_ref", cats)
            self.assertIn("latex_unclosed_env", cats)
            self.assertIn("markup_broken_link", cats)

    def test_repo_markdown_docs_pass_with_zero_findings(self) -> None:
        main_docs = [
            REPO_ROOT / "README.md",
            REPO_ROOT / "README.es.md",
            REPO_ROOT / "CHANGELOG.md",
            REPO_ROOT / "docs" / "configuration.md",
            REPO_ROOT / "docs" / "architecture.md",
            REPO_ROOT / "docs" / "mcp-and-cli-reference.md",
            REPO_ROOT / "docs" / "security-and-isolation.md",
        ]
        for fp in main_docs:
            res = validator.validate_file(str(fp), profile="academic")
            self.assertTrue(res["ok"], f"{fp}: {res.get('findings')}")
        for fp in sorted((REPO_ROOT / "examples" / "memory").rglob("*.md")):
            res = validator.validate_file(str(fp), profile="academic")
            markup = [f for f in res.get("findings", []) if f["category"].startswith(("markup_", "latex_"))]
            self.assertEqual(markup, [], f"{fp}: {markup}")


if __name__ == "__main__":
    unittest.main()
