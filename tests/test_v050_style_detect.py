"""Phase 1 tests for Project Mnemosine v0.5.0 bilingual anti-slop and stylometry engine."""

import sys
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import style_detect


def _to_line_blocks(text: str) -> list[tuple[str, str]]:
    return [(f"line {i}", ln) for i, ln in enumerate(text.splitlines(), start=1)]


class TestV050StyleDetect(unittest.TestCase):
    def test_extract_prose_skips_frontmatter_code_comments_tables_headers(self) -> None:
        md = (
            "---\n"
            "title: In today's fast-paced world\n"
            "---\n"
            "# Heading with synergy and holistic wording\n"
            "<!-- delve into the intricacies\n"
            "multifaceted tapestry -->\n"
            "```python\n"
            "# not only X but also Y, enabling seamless synergy\n"
            "x = 1\n"
            "```\n"
            "| col1 | col2 |\n"
            "| --- | --- |\n"
            "See `run_server.py --flag` and [the docs](https://example.com/holistic).\n"
            "https://example.com/synergy\n"
            "Summary line ... 12\n"
        )
        blocks = _to_line_blocks(md)
        blocks.append(("header1 p 1", "In today's fast-paced world"))
        blocks.append(("footer1 p 1", "Cabe destacar que es fundamental"))
        info = style_detect.extract_prose_blocks(blocks)
        joined = " ".join(t for _, t in info["prose_blocks"])
        self.assertNotIn("fast-paced", joined)
        self.assertNotIn("multifaceted", joined)
        self.assertNotIn("enabling seamless", joined)
        self.assertNotIn("run_server.py", joined)
        self.assertNotIn("https://", joined)
        self.assertNotIn("Summary line", joined)
        self.assertNotIn("Cabe destacar", joined)
        self.assertIn("the docs", joined)
        self.assertEqual(info["fenced_blocks"], 1)
        self.assertEqual(info["inline_code_hits"], 1)
        self.assertEqual(info["heading_count"], 1)

    def test_split_sentences_protects_abbreviations_and_versions(self) -> None:
        text = "Dr. Smith tested v0.5.0 with e.g. SQLite 3.45.2 vs. legacy files! Did it pass? Yes."
        sents = style_detect.split_sentences(text)
        self.assertEqual(len(sents), 3)
        self.assertIn("v0.5.0", sents[0])
        self.assertIn("3.45.2", sents[0])
        self.assertEqual(sents[1], "Did it pass")
        self.assertEqual(sents[2], "Yes")

    def test_detect_language_en_es_mixed(self) -> None:
        en_txt = "The engine reads the database and returns all matching chunks for this query with low latency."
        es_txt = "El motor lee la base de datos y devuelve los fragmentos que coinciden con esta consulta."
        mix_txt = (
            "The system reads the files from this folder and checks that the rules are clear. "
            "El sistema lee los archivos de esta carpeta y revisa que las reglas sean claras para todos."
        )
        self.assertEqual(style_detect.detect_language(en_txt), "en")
        self.assertEqual(style_detect.detect_language(es_txt), "es")
        self.assertEqual(style_detect.detect_language(mix_txt), "mixed")

    def test_compute_mattr_linear_and_bounds(self) -> None:
        self.assertIsNone(style_detect.compute_mattr(["word"] * 59, window=50))
        unique_tokens = [f"tok{i}" for i in range(80)]
        repeated_tokens = ["same"] * 80
        self.assertAlmostEqual(style_detect.compute_mattr(unique_tokens, window=50), 1.0, places=4)
        self.assertAlmostEqual(style_detect.compute_mattr(repeated_tokens, window=50), 0.02, places=4)

    def test_zero_width_evasion_is_stripped_before_detection(self) -> None:
        zw = "\u200b\u200c\ufeff"
        text = (
            f"In to{zw}day's fast-paced world, it is cru{zw}cial to note that this hol{zw}istic "
            f"platform is not only fast, but also scalable, ena{zw}bling seamless syn{zw}ergy."
        )
        res = style_detect.analyze_prose([("line 1", text)], lang="en", register="academic")
        types = {f["type"] for f in res["slop_findings"]}
        self.assertIn("institutional_filler", types)
        self.assertIn("llm_buzzword", types)
        self.assertIn("negative_parallelism", types)
        self.assertIn("trailing_participle", types)
        self.assertEqual(res["level"], "AI_TEMPLATE")

    def test_insufficient_text_vs_short_obvious_slop(self) -> None:
        short_clean = style_detect.analyze_prose([("line 1", "Short note about the build passing today.")])
        self.assertTrue(short_clean["insufficient_text"])
        self.assertIsNone(short_clean["score"])
        self.assertEqual(short_clean["level"], "INSUFFICIENT_TEXT")

        short_slop = style_detect.analyze_prose(
            [("line 1", "Cabe destacar que es fundamental lograr una sinergia holística, impulsando el panorama actual.")]
        )
        self.assertFalse(short_slop["insufficient_text"])
        self.assertIsNotNone(short_slop["score"])
        self.assertEqual(short_slop["level"], "AI_TEMPLATE")

    def test_forced_triads_threshold_and_proper_nouns_ignored(self) -> None:
        two_triads = (
            "We measured speed, memory, and latency on Tuesday. "
            "Then we audited storage, indexing, and locking before release. "
            "Álvarez, Gómez y Pérez signed the final check without issues. "
            "Every bench stayed green across two separate runs."
        )
        r_two = style_detect.analyze_prose([("p1", two_triads)], lang="en", register="academic")
        self.assertFalse(any(f["type"] == "forced_triad" for f in r_two["slop_findings"]))

        three_triads = two_triads + " Also the team improved clarity, density, and structure across drafts."
        r_three = style_detect.analyze_prose([("p1", three_triads)], lang="en", register="academic")
        self.assertTrue(any(f["type"] == "forced_triad" for f in r_three["slop_findings"]))

    def test_paragraph_monotony_and_repeated_openers(self) -> None:
        uniform_para = "This module parses input lines carefully and verifies every boundary before writing records cleanly to disk."
        blocks = [
            ("p1", uniform_para),
            ("p2", uniform_para.replace("parses", "checks")),
            ("p3", uniform_para.replace("parses", "audits")),
            ("p4", uniform_para.replace("parses", "stores")),
        ]
        res = style_detect.analyze_prose(blocks, lang="en", register="academic")
        types = {f["type"] for f in res["slop_findings"]}
        self.assertIn("paragraph_monotony", types)
        self.assertIn("repeated_opener", types)

        # Consecutive sentences opening with same word
        rep_sent = "The parser reads input. The parser checks limits. The parser writes output. Final checks pass."
        r_sent = style_detect.analyze_prose([("p1", rep_sent)], lang="en", register="academic")
        self.assertTrue(any(f["type"] == "repeated_opener" for f in r_sent["slop_findings"]))

    def test_redos_hostile_input_completes_fast(self) -> None:
        hostile = "not only " + ("alpha " * 300) + ", " + ("enabling " * 100) + "end."
        t0 = time.perf_counter()
        res = style_detect.analyze_prose([("p1", hostile)], lang="en", register="academic")
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.5)
        self.assertFalse(res["insufficient_text"])

    def test_invalid_lang_or_register_raises(self) -> None:
        with self.assertRaises(ValueError):
            style_detect.analyze_prose([("p1", "hello")], lang="fr")
        with self.assertRaises(ValueError):
            style_detect.analyze_prose([("p1", "hello")], register="poetic")


if __name__ == "__main__":
    unittest.main()
