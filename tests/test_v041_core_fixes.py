"""Focused regression tests for v0.4.1 final pre-push core fixes."""

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import consolidator, engine, security
from mnemosine.config import load_config


def _make_cfg(tmp: Path) -> dict:
    mem = tmp / "memory"
    for comp in ("style", "technical", "academic", "personal"):
        (mem / comp).mkdir(parents=True, exist_ok=True)
    cfg_path = tmp / "mnemosine.config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "workspace_root": str(tmp),
                "memory_dir": "memory",
                "db_path": "public.db",
                "personal_db_path": "personal.db",
                "allow_personal_read": False,
                "allow_personal_write": False,
                "use_embeddings": False,
            }
        ),
        encoding="utf-8",
    )
    return load_config(cfg_path)


class TestV041CoreFixes(unittest.TestCase):
    def test_append_chunk_uid_and_metadata_survive_force_reindex(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = _make_cfg(Path(td))
            engine.save_fact("technical", "p1", "fact", "First seed fact alpha_seed.", cfg=cfg)
            engine.save_fact("technical", "p2", "fact", "Target fact unique_uid_drift_tok.", cfg=cfg)

            hits = engine.search("unique_uid_drift_tok", cfg=cfg, record_usage=True)
            self.assertEqual(len(hits), 1)
            old_id = hits[0]["id"]
            old_uid = hits[0]["uid"]
            engine.record_l5_utility(old_id, 0.25, cfg=cfg)
            engine.save_fact(
                "technical",
                "p2",
                "fact",
                "Replacement fact newer_uid_tok.",
                supersedes=old_uid,
                cfg=cfg,
            )

            engine.save_episode("Ep1", "prob1", "disc1", "dec1", "ev1", cfg=cfg)
            engine.save_episode("Ep2", "prob2", "disc2", "dec2 ep_uid_drift_tok", "ev2", cfg=cfg)
            ep_hits = engine.search("ep_uid_drift_tok", cfg=cfg, record_usage=False)
            self.assertEqual(len(ep_hits), 1)
            old_ep_uid = ep_hits[0]["uid"]

            # Clean rebuild with force=True must preserve exact UIDs and metadata
            engine.index_all(cfg=cfg, force=True, use_embeddings=False)
            after_fact = engine.search(
                "unique_uid_drift_tok",
                cfg=cfg,
                include_history=True,
                record_usage=False,
            )
            self.assertEqual(len(after_fact), 1)
            self.assertEqual(after_fact[0]["uid"], old_uid)
            self.assertEqual(after_fact[0]["validity"], "superseded")
            self.assertGreaterEqual(after_fact[0]["access_count"], 1)
            self.assertAlmostEqual(after_fact[0]["utility"], 1.25, places=3)

            after_ep = engine.search("ep_uid_drift_tok", cfg=cfg, record_usage=False)
            self.assertEqual(len(after_ep), 1)
            self.assertEqual(after_ep[0]["uid"], old_ep_uid)

    def test_user_only_filter_blocks_blankline_assistant_and_tool_result(self) -> None:
        plain = (
            "user: Keep my explicit rule.\n"
            "assistant: First assistant line.\n"
            "\n"
            "Second assistant paragraph INJECT_ASST.\n"
            "tool: Tool output header.\n"
            "\n"
            "Tool paragraph INJECT_TOOL.\n"
            "human: Final real user request.\n"
        )
        filtered = consolidator._filter_plain_text_user_lines(plain)
        self.assertIn("Keep my explicit rule.", filtered)
        self.assertIn("Final real user request.", filtered)
        self.assertNotIn("INJECT_ASST", filtered)
        self.assertNotIn("INJECT_TOOL", filtered)

        with tempfile.TemporaryDirectory() as td:
            tp = Path(td) / "transcript.jsonl"
            lines = [
                json.dumps(
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "t1", "content": "SECRET_TOOL_API"},
                            {"type": "tool_use", "name": "bash", "input": "echo SECRET_TOOL_USE"},
                            {"type": "text", "text": "Genuine API user text."},
                        ],
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "message": {
                            "role": "user",
                            "content": [
                                {"type": "tool_result", "tool_use_id": "t2", "content": "SECRET_TOOL_CLAUDE"},
                                {"type": "text", "text": "Genuine Claude user text."},
                            ],
                        },
                    }
                ),
            ]
            tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            excerpt = consolidator.extract_transcript_excerpt(tp)
            self.assertIn("Genuine API user text.", excerpt)
            self.assertIn("Genuine Claude user text.", excerpt)
            self.assertNotIn("SECRET_TOOL_API", excerpt)
            self.assertNotIn("SECRET_TOOL_USE", excerpt)
            self.assertNotIn("SECRET_TOOL_CLAUDE", excerpt)

    def test_batch_queue_distinct_sessions_across_cids_and_days(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = _make_cfg(tmp)
            engine.index_all(cfg=cfg, use_embeddings=False)
            q_path = tmp / "consolidation_queue.jsonl"
            repeated = {
                "new_facts": [],
                "dpo_pairs": [],
                "antibodies": [
                    {"area": "style", "error": "repeated batch em-dash", "rule": "Avoid em-dash"}
                ],
            }
            q_path.write_text(
                json.dumps({"hash": "h1", "conversation_id": "cid-one", "text": "fix em-dash rule"}) + "\n",
                encoding="utf-8",
            )
            consolidator.process_consolidation_queue(
                cfg, analyzer_fn=lambda _x: repeated, queue_path=q_path
            )
            q_path.write_text(
                json.dumps({"hash": "h2", "conversation_id": "cid-two", "text": "fix em-dash again"}) + "\n",
                encoding="utf-8",
            )
            consolidator.process_consolidation_queue(
                cfg, analyzer_fn=lambda _x: repeated, queue_path=q_path
            )
            res = consolidator.run_decay_and_promotion(cfg, dry_run=True)
            self.assertTrue(res["promotion_candidates"])
            self.assertGreaterEqual(res["promotion_candidates"][0]["distinct_sessions"], 2)

    def test_scrub_secrets_linear_time_no_redos(self) -> None:
        payload = "a" * 100000
        t0 = time.perf_counter()
        cleaned, count = security.scrub_secrets(payload)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.5, msg=f"scrub_secrets took {elapsed:.3f}s")
        self.assertEqual(count, 0)
        self.assertEqual(cleaned, payload)


if __name__ == "__main__":
    unittest.main()
