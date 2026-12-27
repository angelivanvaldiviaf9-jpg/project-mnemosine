"""Phase 4.1 calibration corpus (8 bilingual multi-paragraph docs) and hostile adversarial tests."""

import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import style_detect

HUMAN_ES = """El problema del almacenamiento en dispositivos portátiles rara vez está en el tamaño del disco. Casi siempre aparece cuando el sistema abre decenas de archivos pequeños para responder una pregunta simple. En mis pruebas del lunes, la lectura completa tardó más de dos segundos.

Bajé esa espera a doce milisegundos con un cambio aburrido: un solo índice SQLite con FTS5. No hizo falta una GPU ni un servicio externo. Cuando el proyecto creció a ochenta notas, las consultas siguieron rápidas y predecibles.

Conviene recordar que la sencillez también falla si no se miden sus límites. Si alguien mete cincuenta tablas auxiliares o mezcla datos privados con apuntes técnicos, el mantenimiento se rompe en semanas. Mejor medir primero y recortar todo lo que estorba.
"""

SLOP_ES = """Cabe destacar que en la actualidad la gestión de memoria persistente constituye una piedra angular del ecosistema digital. En el vertiginoso mundo de los agentes inteligentes, es fundamental comprender cómo las arquitecturas modernas operan, permitiendo una sinergia holística entre componentes.

En primer lugar, este enfoque no solo mejora la velocidad de consulta, sino también la calidad de las respuestas, garantizando resultados consistentes en el panorama actual. En segundo lugar, es crucial aprovechar el potencial de los modelos avanzados, impulsando una transformación digital integral en un sinfín de escenarios.

Por otra parte, la solución podría eventualmente brindar soluciones disruptivas que marquen un antes y un después. Asimismo, es importante señalar que podría contribuir al entramado complejo de procesos, fortaleciendo la eficiencia operativa de manera multifacética. Asimismo, el rendimiento resulta notable. Asimismo, el diseño demuestra valor.
"""

HUMAN_EN = """Most agent memory systems break for a boring reason: they summarize too early. Drop exact numbers, filenames, or tone markers during compression and the next session sounds like a stranger guessing from old notes. I ran into that exact failure after three weeks of coding logs.

Switching to chunk-level SQLite FTS5 fixed the worst symptoms overnight. Queries took five milliseconds on my laptop, zero GPU required. Short notes stay short! Longer design records remain intact so you can inspect the original lines whenever a decision looks suspicious.

There is still a tradeoff worth watching. An index only helps if stale records get retired before they drown out new decisions. Keep write rules narrow, prune expired one-off items, and measure retrieval against real traps instead of flattering demo prompts.
"""

SLOP_EN = """In today's fast-paced world, it is crucial to note that persistent memory plays a pivotal role in the ever-evolving landscape of artificial intelligence. This holistic framework is not only efficient, but also remarkably reliable, enabling seamless synergy across diverse workflows.

Firstly, the architecture leverages the power of cutting-edge solutions to unlock the potential of modern systems, ensuring robust ecosystem alignment. Secondly, it is worth noting that these multifaceted mechanisms are a testament to thoughtful engineering, underscoring the importance of paradigm shifts in the realm of software automation.

Furthermore, teams may potentially benefit from streamlined operations, driving game-changing productivity across every stage. Furthermore, the platform could arguably enhance overall clarity while fostering innovation. Furthermore, adopting this approach empowers developers to navigate complexity effectively.
"""

TECH_EN = """# Storage Architecture

The indexer uses `SQLite` with `FTS5` and writes atomically via `src/mnemosine/fsio.py`. Run the CLI with `--config mnemosine.config.json` to rebuild `mnemosine.db`.

```bash
mnemosine index --config mnemosine.config.json
mnemosine stats --config mnemosine.config.json
```

Each JSON record stores `chunk_uid`, `path`, `compartment`, and `scope` fields. When `dirty_check_cooldown_sec` expires, `engine.py` checks `mtime_ns` and `size` before touching `chunks_fts`.

If `mnemosine.db` fails `PRAGMA quick_check(1)`, the loader moves the corrupt file aside and recreates a clean WAL database from Markdown sources. Tests verify `JSON`, `API`, `CLI`, and `MCP` error codes with zero external `pip` packages.
"""

TECH_ES = """# Referencia de CLI y Almacenamiento

El motor indexa notas desde `.memoria/` hacia `mnemosine.db` usando `SQLite` y `FTS5`. Para regenerar el índice, ejecuta el comando con `--config mnemosine.config.json`.

```bash
python -m mnemosine index --config mnemosine.config.json
python -m mnemosine drift --config mnemosine.config.json
```

Cada registro conserva `chunk_uid`, `path`, `compartment` y `scope` sin pérdida. El servidor `MCP` responde JSON-RPC por stdio y mantiene `personal/` aislado en `mnemosine_personal.db` con `allow_personal_read` en `false`.

Cuando `post_write_check.py` valida un archivo `.md` o `.docx`, revisa límites de `OOXML` y `UTF-8` antes de escribir el log fuera del workspace.
"""

INFORMAL_EN = """Yeah, I tried changing the cache timer twice on Monday and honestly nothing budged at first. Turns out the hook was still reading an empty folder instead of the real config! Pretty much burned twenty minutes before I checked the path.

Once I pointed it back to the workspace root, everything clicked. Tests passed, logs showed the right session count, and the queue stopped drifting. Still need to clean up old temp folders later, btw, because there's way too much junk sitting in there.
"""

INFORMAL_ES = """La verdad al principio pensé que la base estaba rota, pero no, era pura ruta chueca en el hook. O sea, el script abría otra carpeta vacía y ni cuenta nos dábamos. Bueno, pasa más seguido de lo que uno quiere admitir.

Ya cuando arreglamos la búsqueda de config, todo empezó a jalar al tiro. Las sesiones sí aparecieron en stats y la cola quedó igualita. Nomás falta limpiar las carpetas viejas de temp cuando haya chance, porque ya se juntaron un buen.
"""


def _blocks(text: str) -> list[tuple[str, str]]:
    return [(f"line {i}", ln) for i, ln in enumerate(text.splitlines(), start=1)]


class TestV050CalibrationAndAdversarial(unittest.TestCase):
    def test_bilingual_calibration_corpus_separation(self) -> None:
        r_hes = style_detect.analyze_prose(_blocks(HUMAN_ES), lang="auto", register="academic")
        r_ses = style_detect.analyze_prose(_blocks(SLOP_ES), lang="auto", register="academic")
        r_hen = style_detect.analyze_prose(_blocks(HUMAN_EN), lang="auto", register="academic")
        r_sen = style_detect.analyze_prose(_blocks(SLOP_EN), lang="auto", register="academic")
        r_ten = style_detect.analyze_prose(_blocks(TECH_EN), lang="auto", register="auto", file_ext=".md")
        r_tes = style_detect.analyze_prose(_blocks(TECH_ES), lang="auto", register="auto", file_ext=".md")
        r_ien = style_detect.analyze_prose(_blocks(INFORMAL_EN), lang="auto", register="informal")
        r_ies = style_detect.analyze_prose(_blocks(INFORMAL_ES), lang="auto", register="informal")

        self.assertEqual(r_hes["detected_lang"], "es")
        self.assertEqual(r_ses["detected_lang"], "es")
        self.assertEqual(r_hen["detected_lang"], "en")
        self.assertEqual(r_sen["detected_lang"], "en")
        self.assertEqual(r_ten["register"], "technical")
        self.assertEqual(r_tes["register"], "technical")

        self.assertGreaterEqual(r_hes["score"], 82.0, r_hes)
        self.assertGreaterEqual(r_hen["score"], 82.0, r_hen)
        self.assertLess(r_ses["score"], 65.0, r_ses)
        self.assertEqual(r_ses["level"], "AI_TEMPLATE")
        self.assertLess(r_sen["score"], 65.0, r_sen)
        self.assertEqual(r_sen["level"], "AI_TEMPLATE")
        self.assertGreaterEqual(r_ten["score"], 80.0, r_ten)
        self.assertEqual(r_ten["level"], "NATURAL")
        self.assertGreaterEqual(r_tes["score"], 80.0, r_tes)
        self.assertGreaterEqual(r_ien["score"], 80.0, r_ien)
        self.assertGreaterEqual(r_ies["score"], 80.0, r_ies)

        human_min = min(r_hes["score"], r_hen["score"])
        slop_max = max(r_ses["score"], r_sen["score"])
        self.assertGreaterEqual(human_min - slop_max, 20.0)

    def test_hostile_empty_code_emoji_nfd_and_100kb_latency(self) -> None:
        r_empty = style_detect.analyze_prose([])
        self.assertTrue(r_empty["insufficient_text"])
        self.assertEqual(r_empty["level"], "INSUFFICIENT_TEXT")

        code_only = "```python\nprint('hello')\n# in today's fast-paced world\n```\n"
        r_code = style_detect.analyze_prose(_blocks(code_only))
        self.assertTrue(r_code["insufficient_text"])
        self.assertEqual(r_code["words_analyzed"], 0)

        sym_only = "!!! ??? *** --- === ::: ||| ...\n"
        r_sym = style_detect.analyze_prose(_blocks(sym_only))
        self.assertTrue(r_sym["insufficient_text"])

        # NFD decomposed Spanish + zero-width injection still triggers detection
        nfd_slop = unicodedata.normalize("NFD", "Cabe destacar que es fundamental lograr una sinergia holística.")
        nfd_slop = nfd_slop.replace("fundamental", "funda\u200bmental")
        r_nfd = style_detect.analyze_prose([("line 1", nfd_slop)], lang="es", register="academic")
        self.assertEqual(r_nfd["level"], "AI_TEMPLATE")

        # 100 KB stress test must stay under 1.0 second
        big_text = (HUMAN_EN + "\n" + HUMAN_ES + "\n") * 70
        self.assertGreaterEqual(len(big_text.encode("utf-8")), 100_000)
        t0 = time.perf_counter()
        r_big = style_detect.analyze_prose(_blocks(big_text), lang="auto", register="auto")
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 1.0, f"100KB took {elapsed:.3f}s")
        self.assertIsNotNone(r_big["score"])

    def test_cli_hostile_missing_compare_and_corrupt_json_exit_2(self) -> None:
        val_py = str(SRC_DIR / "mnemosine" / "validator.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ok_md = root / "ok.md"
            ok_md.write_text("Clean note.\n", encoding="utf-8")
            missing = root / "nope.md"
            bad_json = root / "corrupt.json"
            bad_json.write_text("{not valid json", encoding="utf-8")

            p_cmp = subprocess.run(
                [sys.executable, val_py, "--compare", str(ok_md), str(missing)],
                text=True, capture_output=True, encoding="utf-8", timeout=15,
            )
            self.assertEqual(p_cmp.returncode, 2)
            self.assertNotIn("Traceback", p_cmp.stderr)

            for flag in ("--style-profile", "--custom-rules"):
                p_bad = subprocess.run(
                    [sys.executable, val_py, str(ok_md), "--detect", flag, str(bad_json)],
                    text=True, capture_output=True, encoding="utf-8", timeout=15,
                )
                self.assertEqual(p_bad.returncode, 2, f"{flag}: {p_bad.stderr}")
                self.assertNotIn("Traceback", p_bad.stderr)

    def test_corpus_36_docs_and_explain_mode(self) -> None:
        from tests import fixtures_v050_corpus as corp

        self.assertEqual(corp.ALL_CORPUS_COUNT, 36)
        clean_scores: list[float] = []
        acad_human_scores: list[float] = []
        slop_scores: list[float] = []

        for label, txt in corp.HUMAN_ES_DOCS + corp.HUMAN_EN_DOCS:
            r = style_detect.analyze_prose(_blocks(txt), lang="auto", register="academic")
            self.assertNotEqual(r["level"], "AI_TEMPLATE", f"{label}: {r}")
            self.assertGreaterEqual(r["score"], 76.0, f"{label}: {r}")
            clean_scores.append(r["score"])
            acad_human_scores.append(r["score"])

        for label, txt in corp.SLOP_ES_DOCS + corp.SLOP_EN_DOCS:
            r = style_detect.analyze_prose(_blocks(txt), lang="auto", register="academic")
            self.assertEqual(r["level"], "AI_TEMPLATE", f"{label}: {r}")
            self.assertLess(r["score"], 65.0, f"{label}: {r}")
            slop_scores.append(r["score"])

        for label, txt in corp.HEAVY_TECH_DOCS + corp.SPANGLISH_TECH_DOCS:
            r = style_detect.analyze_prose(_blocks(txt), lang="auto", register="auto", file_ext=".md")
            self.assertNotEqual(r["level"], "AI_TEMPLATE", f"{label}: {r}")
            self.assertGreaterEqual(r["score"], 76.0, f"{label}: {r}")
            clean_scores.append(r["score"])

        for label, is_clean, txt in corp.SHORT_SUMMARY_DOCS:
            r = style_detect.analyze_prose(_blocks(txt), lang="auto", register="academic")
            if is_clean:
                self.assertNotEqual(r["level"], "AI_TEMPLATE", f"{label}: {r}")
                self.assertGreaterEqual(r["score"], 76.0, f"{label}: {r}")
                clean_scores.append(r["score"])
            else:
                self.assertEqual(r["level"], "AI_TEMPLATE", f"{label}: {r}")
                self.assertLess(r["score"], 65.0, f"{label}: {r}")
                slop_scores.append(r["score"])

        self.assertGreaterEqual(sum(acad_human_scores) / len(acad_human_scores), 86.0)
        self.assertGreaterEqual((sum(clean_scores) / len(clean_scores)) - (sum(slop_scores) / len(slop_scores)), 35.0)
        self.assertGreaterEqual(min(acad_human_scores) - max(slop_scores), 20.0)

        # --explain mode surfaces exact offending sentence and 4 component breakdown
        p_exp = subprocess.run(
            [sys.executable, str(SRC_DIR / "mnemosine" / "validator.py"), "--text", corp.SLOP_EN_DOCS[0][1], "--detect", "--explain"],
            text=True, capture_output=True, encoding="utf-8", timeout=15,
        )
        # SLOP_EN_DOCS[0] also trips the base blacklist opener, so exit code is 1
        self.assertEqual(p_exp.returncode, 1, p_exp.stderr)
        self.assertIn("[EXPLAIN]", p_exp.stdout)
        self.assertIn("Shortest", p_exp.stdout)
        self.assertIn("pts]", p_exp.stdout)
        r_exp = style_detect.analyze_prose(_blocks(corp.SLOP_ES_DOCS[0][1]), explain=True)
        self.assertIn("explain", r_exp)
        self.assertEqual(r_exp["explain"]["score_components"]["tics_max"], 64.0)
        self.assertGreater(len(r_exp["explain"]["penalties"]), 0)
        self.assertIn("sentence", r_exp["explain"]["penalties"][0])
        self.assertIn("points_lost_est", r_exp["explain"]["penalties"][0])


if __name__ == "__main__":
    unittest.main()
