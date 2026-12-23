"""Regression tests for Project Mnemosine v0.4.0 Phase 3 (evolution, supersedes safety, batch-queue, L1 cap)."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import consolidator, engine
from mnemosine.config import load_config


def _make_workspace(tmp: Path) -> tuple[Path, dict]:
    mem = tmp / "memory"
    for comp in ("style", "technical", "academic", "personal"):
        (mem / comp).mkdir(parents=True, exist_ok=True)
    cfg_data = {
        "workspace_root": str(tmp),
        "memory_dir": "memory",
        "db_path": "public.db",
        "personal_db_path": "personal.db",
        "antibodies_path": "memory/technical/antibodies.md",
        "dpo_dataset_path": "memory/technical/dpo_dataset.jsonl",
        "episodes_path": "memory/technical/episodes.md",
        "tasks_path": "tasks.md",
        "allow_personal_read": True,
        "allow_personal_write": True,
        "use_embeddings": False,
        "consolidation_queue_threshold": 8,
    }
    cfg_path = tmp / "mnemosine.config.json"
    cfg_path.write_text(json.dumps(cfg_data, indent=2), encoding="utf-8")
    return cfg_path, load_config(cfg_path)


class TestV04Phase3Evolution(unittest.TestCase):
    def test_prelookup_and_supersedes_allowlist(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _, cfg = _make_workspace(tmp)
            old_tech = tmp / "memory" / "technical" / "python_runner.md"
            old_tech.write_text(
                "# Python runner\nDate: 2026-01-10\nAlways run python scripts with legacy_flag_alpha enabled.\n",
                encoding="utf-8",
            )
            priv_doc = tmp / "memory" / "personal" / "journal.md"
            priv_doc.write_text(
                "# Personal journal\nDate: 2026-01-10\nPRIV_SUPERSEDES_SECRET python legacy_flag_alpha\n",
                encoding="utf-8",
            )
            engine.index_all(cfg=cfg, use_embeddings=False)

            cand_block, allowed_uids = consolidator.build_supersedes_candidates(
                "user: python scripts legacy_flag_alpha switch to modern_flag_beta", cfg
            )
            self.assertIn("<ACTIVE_SUPERSEDES_CANDIDATES>", cand_block)
            self.assertNotIn("PRIV_SUPERSEDES_SECRET", cand_block)
            self.assertNotIn("priv:", cand_block)
            self.assertTrue(allowed_uids)
            target_uid = sorted(allowed_uids)[0]
            self.assertTrue(target_uid.startswith("pub:"))

            payload = {
                "new_facts": [
                    {"compartment": "technical", "project": "runner", "fact": "Use modern_flag_beta instead of legacy_flag_alpha.", "supersedes": target_uid},
                    {"compartment": "technical", "project": "runner", "fact": "Hallucinated uid fact.", "supersedes": "pub:0000000000000000"},
                    {"compartment": "technical", "project": "runner", "fact": "Substring attempt.", "supersedes": "python"},
                    {"compartment": "technical", "project": "runner", "fact": "Private uid attempt.", "supersedes": "priv:1111111111111111"},
                ],
                "dpo_pairs": [],
                "antibodies": [],
            }
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                val = consolidator.validate_consolidation_output(payload, allowed_supersedes_uids=allowed_uids)
                res = consolidator.append_to_inbox("sess-p3", payload, cfg, allowed_supersedes_uids=allowed_uids)
            self.assertEqual(val["invalid_supersedes"], 3)
            self.assertEqual(res["invalid_supersedes"], 3)
            self.assertEqual(val["new_facts"][0]["supersedes"], target_uid)
            self.assertEqual(val["new_facts"][1]["supersedes"], "")
            self.assertEqual(val["new_facts"][2]["supersedes"], "")
            self.assertEqual(val["new_facts"][3]["supersedes"], "")

            conn = engine.connect_db_readonly(cfg["db_path"])
            try:
                row = conn.execute("SELECT validity FROM chunks WHERE chunk_uid = ?", (target_uid,)).fetchone()
                self.assertEqual(row["validity"], "superseded")
            finally:
                conn.close()

    def test_supersedes_blast_radius_cap_aborts_fail_soft(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _, cfg = _make_workspace(tmp)
            for i in range(4):
                fp = tmp / "memory" / "technical" / f"old_{i}.md"
                fp.write_text(
                    f"# Old rule {i}\nDate: 2026-01-0{i + 1}\nLegacy timeout policy number {i}.\n",
                    encoding="utf-8",
                )
            engine.index_all(cfg=cfg, use_embeddings=False)
            conn = engine.connect_db(cfg["db_path"])
            try:
                old_ids = [
                    int(r["id"])
                    for r in conn.execute("SELECT id FROM chunks WHERE compartment = 'technical' ORDER BY id").fetchall()
                ]
                self.assertEqual(len(old_ids), 4)
                sup_refs = ",".join(f"id:{cid}" for cid in old_ids)
                new_doc = tmp / "memory" / "technical" / "new_override.md"
                new_doc.write_text(
                    f"# Override\nDate: 2026-02-01 | supersedes: {sup_refs}\nReplaces all four timeout notes.\n",
                    encoding="utf-8",
                )
                err_buf = io.StringIO()
                with redirect_stderr(err_buf):
                    engine.index_file(
                        conn,
                        new_doc,
                        "memory/technical/new_override.md",
                        "technical",
                        cfg,
                        force=True,
                        strict_supersedes=True,
                        max_supersedes_affected=3,
                    )
                self.assertIn("max_affected=3", err_buf.getvalue())
                active_cnt = conn.execute(
                    "SELECT COUNT(*) AS n FROM chunks WHERE path LIKE '%old_%' AND validity = 'active'"
                ).fetchone()["n"]
                self.assertEqual(active_cnt, 4)
            finally:
                conn.close()

    def test_prompt_and_validation_preserve_literals_and_isolate_personal(self):
        prompt = consolidator.CONSOLIDATOR_SYSTEM_PROMPT
        self.assertIn("atomic telegraphic", prompt.lower())
        self.assertIn("technical literals", prompt.lower())
        self.assertIn("style", prompt.lower())
        self.assertIn("personal", prompt.lower())
        self.assertIn("supersedes", prompt.lower())

        raw = {
            "new_facts": [
                {
                    "compartment": "style",
                    "project": "docs",
                    "fact": "Use --batch-queue with src/mnemosine/engine.py threshold 0.42; no prose filler.",
                    "scope": "global_rule",
                },
                {
                    "compartment": "personal",
                    "project": "diary",
                    "fact": "PRIVATE_SHOULD_DROP",
                    "scope": "one_off",
                },
            ],
            "dpo_pairs": [],
            "antibodies": [],
        }
        val = consolidator.validate_consolidation_output(raw, allow_personal=False)
        self.assertEqual(val["dropped"], 1)
        self.assertEqual(len(val["new_facts"]), 1)
        fact_txt = val["new_facts"][0]["fact"]
        for literal in ("--batch-queue", "src/mnemosine/engine.py", "0.42"):
            self.assertIn(literal, fact_txt)

    def test_batch_queue_error_keeps_queue_and_concurrent_append_survives(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _, cfg = _make_workspace(tmp)
            engine.index_all(cfg=cfg, use_embeddings=False)
            q_path = tmp / "runtime" / "consolidation_queue.jsonl"
            q_path.parent.mkdir(parents=True, exist_ok=True)
            entries = [
                json.dumps({"hash": "aaa1", "text": "Always keep timeout=15 in requests.", "consolidated": False}),
                json.dumps({"hash": "bbb2", "text": "Prefer score_gap_ratio=0.42 for rank 3.", "consolidated": False}),
            ]
            q_path.write_text("\n".join(entries) + "\n", encoding="utf-8")
            before_bytes = q_path.read_bytes()

            def _boom(_prompt: str):
                raise RuntimeError("Simulated API outage")

            with self.assertRaises(RuntimeError):
                consolidator.process_consolidation_queue(cfg, analyzer_fn=_boom, queue_path=q_path)
            self.assertEqual(q_path.read_bytes(), before_bytes)

            extra_lines = [
                "{not-valid-json",
                json.dumps({"hash": "priv1", "compartment": "personal", "text": "PRIVATE_QUEUE_ITEM", "consolidated": False}),
            ]
            q_path.write_text("\n".join(entries + extra_lines) + "\n", encoding="utf-8")

            def _ok_with_concurrent_append(_prompt: str):
                with q_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"hash": "ccc3", "text": "Concurrent entry arrived mid-run.", "consolidated": False}) + "\n")
                return {
                    "new_facts": [
                        {"compartment": "technical", "project": "http", "fact": "Keep timeout=15 and score_gap_ratio=0.42.", "scope": "global_rule"}
                    ],
                    "dpo_pairs": [],
                    "antibodies": [],
                }

            res = consolidator.process_consolidation_queue(cfg, analyzer_fn=_ok_with_concurrent_append, queue_path=q_path)
            self.assertEqual(res["status"], "drained")
            self.assertEqual(res["processed"], 2)
            self.assertEqual(res["skipped_corrupt"], 1)
            self.assertEqual(res["skipped_personal"], 1)
            self.assertEqual(res["remaining"], 3)
            remaining_txt = q_path.read_text(encoding="utf-8")
            self.assertNotIn("aaa1", remaining_txt)
            self.assertNotIn("bbb2", remaining_txt)
            self.assertIn("ccc3", remaining_txt)
            self.assertIn("priv1", remaining_txt)
            self.assertIn("{not-valid-json", remaining_txt)
            inbox_txt = Path(cfg["inbox_by_compartment"]["technical"]).read_text(encoding="utf-8")
            self.assertIn("score_gap_ratio=0.42", inbox_txt)

    def test_session_start_queue_alert_and_l1_char_budget(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg_path, _ = _make_workspace(tmp)
            state_dir = tmp / "state"
            state_dir.mkdir(parents=True, exist_ok=True)
            hook = REPO_ROOT / "templates" / "hooks" / "session_start.py"
            env = {**os.environ, "MNEMOSINE_CONFIG": str(cfg_path), "MNEMOSINE_STATE_DIR": str(state_dir)}

            def _run_hook() -> str:
                proc = subprocess.run(
                    [sys.executable, str(hook)],
                    input="{}",
                    text=True,
                    capture_output=True,
                    env=env,
                    timeout=10,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                payload = json.loads(proc.stdout)
                return payload["injectSteps"][0]["systemMessage"]["systemMessage"]

            # Missing queue file is fail-soft.
            self.assertNotIn("Consolidation queue:", _run_hook())

            q_path = state_dir / "consolidation_queue.jsonl"
            seven = [json.dumps({"hash": f"h{i}", "text": f"RAW_QUEUE_TEXT_ZZZ item {i}", "consolidated": False}) for i in range(7)]
            q_path.write_text("\n".join(seven) + "\n", encoding="utf-8")
            self.assertNotIn("Consolidation queue:", _run_hook())

            (tmp / "tasks.md").write_text("\n".join(f"- [ ] [HIGH] Task {i}" for i in range(1, 7)) + "\n", encoding="utf-8")
            (tmp / "memory" / "technical" / "inbox.md").write_text(
                "## [2026-12-01 10:00] Consolidation (s1 | status: pending)\n- item\n", encoding="utf-8"
            )
            eight_plus = seven + [
                json.dumps({"hash": "h7", "text": "RAW_QUEUE_TEXT_ZZZ item 7", "consolidated": False}),
                json.dumps({"hash": "priv", "compartment": "personal", "text": "PRIVATE_SENTINEL_XYZ", "consolidated": False}),
                "{corrupt-line",
            ]
            q_path.write_text("\n".join(eight_plus) + "\n", encoding="utf-8")
            msg = _run_hook()
            self.assertEqual(msg.count("Consolidation queue:"), 1)
            self.assertIn("Consolidation queue: 8 pending (run consolidator --batch-queue)", msg)
            self.assertNotIn("PRIVATE_SENTINEL_XYZ", msg)
            self.assertNotIn("RAW_QUEUE_TEXT_ZZZ", msg)
            self.assertLessEqual(len(msg), 340)


if __name__ == "__main__":
    unittest.main()
