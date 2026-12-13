"""Regression tests for secret redaction patterns, index_file scrubbing, and embedding egress."""

import gc
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
import warnings

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import consolidator, engine
from mnemosine.config import load_config


SECRET_SAMPLES = [
    ("pem_complete", "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtest\n-----END RSA PRIVATE KEY-----", "MIIEowIBAAKCAQEAtest"),
    ("pem_partial", "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAABG5vbmU\nabcdef123456", "b3BlbnNzaC1rZXktdjEAAAAABG5vbmU"),
    ("ssh_key", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMockKeyData1234567890abcdefghij user@host", "AAAAC3NzaC1lZDI1NTE5AAAAIMockKeyData1234567890abcdefghij"),
    ("jwt", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U", "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"),
    ("openai_sk", "sk-proj-1234567890abcdefghijklmnop", "1234567890abcdefghijklmnop"),
    ("stripe_live", "sk_live_1234567890abcdefghij", "sk_live_1234567890abcdefghij"),
    ("ghp", "ghp_1234567890abcdefghijklmnop", "ghp_1234567890abcdefghijklmnop"),
    ("gho", "gho_1234567890abcdefghijklmnop", "gho_1234567890abcdefghijklmnop"),
    ("ghs", "ghs_1234567890abcdefghijklmnop", "ghs_1234567890abcdefghijklmnop"),
    ("glpat", "glpat-1234567890abcdefghij", "glpat-1234567890abcdefghij"),
    ("npm", "npm_1234567890abcdefghijklmnop", "npm_1234567890abcdefghijklmnop"),
    ("hf", "hf_1234567890abcdefghijklmnop", "hf_1234567890abcdefghijklmnop"),
    ("sendgrid", "SG.abcdefghijklmnop.1234567890abcdef", "1234567890abcdef"),
    ("aws_akia", "AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
    ("aws_asia", "ASIAIOSFODNN7EXAMPLE", "ASIAIOSFODNN7EXAMPLE"),
    ("bearer", "Authorization: Bearer tok_live_9876543210abcdef", "tok_live_9876543210abcdef"),
    ("basic_auth", "Authorization: Basic YWRtaW46c2VjcmV0", "YWRtaW46c2VjcmV0"),
    ("postgres_dsn", "postgres://admin:supersecret99@db.internal:5432/prod", "supersecret99"),
    ("redis_dsn", "redis://:redispass123@cache.local:6379/0", "redispass123"),
    ("kv_password", "password=hunter2test", "hunter2test"),
    ("kv_snake_case", "password=hunter_two_secret", "hunter_two_secret"),
    ("kv_json_snake", '{"api_key": "my_secret_value"}', "my_secret_value"),
    ("kv_client_snake", "client_secret=cs_live_test_1234", "cs_live_test_1234"),
    ("kv_quoted_spaces", 'password="my secret pass"', "my secret pass"),
    ("aws_secret_var", "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"),
    ("nl_password", "my password is CorrectHorseBattery99", "CorrectHorseBattery99"),
    ("zero_width", "sk-\u200b1234567890abcdefghijklmnop", "1234567890abcdefghijklmnop"),
    ("zero_width_bom", "sk-\ufeff1234567890abcdefghijklmnop", "1234567890abcdefghijklmnop"),
]


class TestScrubAndIndex(unittest.TestCase):
    def test_expanded_secret_patterns_and_idempotency(self) -> None:
        for label, raw, canary in SECRET_SAMPLES:
            with self.subTest(pattern=label):
                cleaned, count = engine.scrub_secrets(raw)
                self.assertGreaterEqual(count, 1, msg=f"Pattern {label} failed to redact")
                self.assertNotIn(canary, cleaned, msg=f"Canary leaked in {label}: {cleaned}")
                # Strict idempotency
                cleaned_twice, count_twice = engine.scrub_secrets(cleaned)
                self.assertEqual(count_twice, 0, msg=f"Re-scrubbing matched again on {label}: {cleaned}")
                self.assertEqual(cleaned_twice, cleaned)

    def test_negative_controls_no_false_positives(self) -> None:
        benign = [
            "Verification token: SECRET_PERSONAL_TOKEN_991",
            "max_tokens=1200",
            '{"secret_redacted": true, "has_password": false}',
            "Basic configuration uses SQLite WAL.",
            "Bearer of good news for our documentation.",
        ]
        for text in benign:
            with self.subTest(text=text):
                cleaned, count = engine.scrub_secrets(text)
                self.assertEqual(count, 0, msg=f"False positive on {text!r} -> {cleaned!r}")
                self.assertEqual(cleaned, text)

    def test_index_file_and_jsonl_and_embeddings_scrub_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            ws = Path(tmpdir)
            tech = ws / "memory" / "technical"
            tech.mkdir(parents=True)

            md_file = tech / "leaked.md"
            md_file.write_text(
                "# Credentials Note\n"
                "- Token ghp_1234567890abcdefghijklmnop\n"
                "- DSN postgres://admin:hunter2secret@db.host/app\n"
                "- Auth: Authorization: Basic YWRtaW46c2VjcmV0\n"
                "- Config password=hunter2test\n",
                encoding="utf-8",
            )
            jsonl_file = tech / "dpo_dataset.jsonl"
            # JSON unicode-escaped sk- token bypasses raw text regex prior to json.loads
            escaped_sk = r"\u0073\u006b-1234567890abcdefghijklmnop"
            escaped_gen = r"\u0067\u0068\u0070_1234567890abcdefghijklmnop"
            jsonl_file.write_text(
                '{"id": "dpo-001", "category": "technical", "generation": "'
                + escaped_gen
                + '", "prompt": "Use '
                + escaped_sk
                + '", "rejected": "bad", "chosen": "use env var"}\n',
                encoding="utf-8",
            )

            cfg_path = ws / "mnemosine.test.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "workspace_root": str(ws),
                        "memory_dir": "memory",
                        "db_path": "pub.db",
                        "personal_db_path": "priv.db",
                        "use_embeddings": True,
                        "ollama_url": "http://127.0.0.1:11434",
                        "embed_model": "nomic-embed-text:latest",
                        "compartments": {"technical": ["technical/"]},
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)

            captured_payloads: list[dict] = []

            class _FakeResp:
                def __init__(self, n: int) -> None:
                    self._body = json.dumps({"embeddings": [[0.1, 0.2] for _ in range(n)]}).encode("utf-8")

                def read(self) -> bytes:
                    return self._body

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            def _fake_urlopen(req, timeout=45):
                body = json.loads(req.data.decode("utf-8"))
                captured_payloads.append(body)
                return _FakeResp(len(body.get("input", [])))

            with mock.patch("mnemosine.engine.urllib.request.urlopen", side_effect=_fake_urlopen):
                engine.index_all(cfg=cfg, force=True, use_embeddings=True)

            secrets = [
                "ghp_1234567890abcdefghijklmnop",
                "hunter2secret",
                "YWRtaW46c2VjcmV0",
                "hunter2test",
                "sk-1234567890abcdefghijklmnop",
            ]
            # 1. Outgoing embedding payloads must contain zero raw secrets
            serialized_egress = json.dumps(captured_payloads)
            for s in secrets:
                self.assertNotIn(s, serialized_egress)

            # 2. SQLite chunks, FTS, and search() must contain zero raw secrets
            conn = sqlite3.connect(str(cfg["db_path"]))
            try:
                rows = conn.execute("SELECT heading, text, text_norm FROM chunks").fetchall()
                fts_rows = conn.execute("SELECT heading, text_norm FROM chunks_fts").fetchall()
            finally:
                conn.close()
            blob = json.dumps({"chunks": rows, "fts": fts_rows})
            for s in secrets:
                self.assertNotIn(s, blob)
                hits = engine.search(s, cfg=cfg, use_embeddings=False, record_usage=False)
                for h in hits:
                    self.assertNotIn(s, h["text"])
            self.assertEqual(list(ws.rglob("*.lock")), [])

    def test_markdown_backticks_and_query_params_preserved(self) -> None:
        cases = [
            ("Use `password=hunter2test` in docs", "Use `password=[REDACTED_SECRET]` in docs"),
            ("Set password=`hunter2_backtick` here", "Set password=`[REDACTED_SECRET]` here"),
            ('password="it\'s a secret"', 'password="[REDACTED_SECRET]"'),
            (
                "https://api.test/v1?api_key=secret12345&page=2",
                "https://api.test/v1?api_key=[REDACTED_SECRET]&page=2",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                cleaned, count = engine.scrub_secrets(raw)
                self.assertEqual(count, 1)
                self.assertEqual(cleaned, expected)
                cleaned2, count2 = engine.scrub_secrets(cleaned)
                self.assertEqual(count2, 0)
                self.assertEqual(cleaned2, expected)

    def test_get_embeddings_404_fallback_scrubs_secrets(self) -> None:
        import io
        import urllib.error

        captured_fallback: list[dict] = []

        class _FakeResp:
            def __init__(self, body: bytes) -> None:
                self._body = body

            def read(self) -> bytes:
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=45):
            if req.full_url.endswith("/api/embed"):
                raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))
            body = json.loads(req.data.decode("utf-8"))
            captured_fallback.append(body)
            return _FakeResp(json.dumps({"embedding": [0.5, 0.5]}).encode("utf-8"))

        cfg = {"ollama_url": "http://127.0.0.1:11434", "embed_model": "nomic-embed-text:latest"}
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with mock.patch("mnemosine.engine.urllib.request.urlopen", side_effect=_fake_urlopen):
                res = engine.get_embeddings(["secret_key=my_fallback_secret_99"], cfg)
            gc.collect()
        self.assertEqual([w for w in caught if issubclass(w.category, ResourceWarning)], [])
        self.assertEqual(len(res), 1)
        self.assertNotIn("my_fallback_secret_99", json.dumps(captured_fallback))
        self.assertIn("[REDACTED_SECRET]", json.dumps(captured_fallback))

    def test_consolidator_http_egress_scrubs_raw_excerpt(self) -> None:
        captured_cloud: list[dict] = []
        captured_local: list[dict] = []

        class _FakeResp:
            def __init__(self, body: dict) -> None:
                self._body = json.dumps(body).encode("utf-8")

            def read(self) -> bytes:
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_cloud(req, timeout=120):
            captured_cloud.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp({"choices": [{"message": {"content": "{}"}}]})

        def _fake_local(req, timeout=120):
            captured_local.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp({"message": {"content": "{}"}})

        raw = "token ghp_1234567890abcdefghijklmnop"
        env_patch = {
            "MNEMOSINE_CONSOLIDATOR_API_URL": "https://api.example.invalid/v1/chat/completions",
            "MNEMOSINE_CONSOLIDATOR_MODEL": "mock-model",
        }
        with mock.patch.dict(os.environ, env_patch, clear=False):
            with mock.patch("mnemosine.consolidator.urllib.request.urlopen", side_effect=_fake_cloud):
                consolidator.analyze_with_cloud(raw)

        with mock.patch("mnemosine.consolidator.urllib.request.urlopen", side_effect=_fake_local):
            consolidator.analyze_excerpt(raw, {"ollama_url": "http://127.0.0.1:11434", "consolidator_model": "q"})

        for payloads in (captured_cloud, captured_local):
            dumped = json.dumps(payloads)
            self.assertNotIn("ghp_1234567890abcdefghijklmnop", dumped)
            self.assertIn("[REDACTED_SECRET]", dumped)


if __name__ == "__main__":
    unittest.main()
