"""Adoption tests for Project Mnemosine v0.4.1 (packaging, CLI init/doctor, profiles, Claude hooks, UID CLI)."""

import io
import json
import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import mnemosine
from mnemosine import cli, config, engine, mcp_server, validator


def _make_docx_bytes(doc_xml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


class TestV041Adoption(unittest.TestCase):
    def test_unified_version_and_mcp_ping(self) -> None:
        pyproject_txt = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject_txt, flags=re.M)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), "0.4.4")
        self.assertEqual(mnemosine.__version__, "0.4.4")

        init_resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        self.assertEqual(init_resp["result"]["serverInfo"]["version"], "0.4.4")
        ping_resp = mcp_server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(ping_resp, {"jsonrpc": "2.0", "id": 2, "result": {}})

    def test_embedded_defaults_derived_paths_and_strict_bool(self) -> None:
        self.assertFalse(config._parse_bool("false", default=True))
        self.assertFalse(config._parse_bool("0", default=True))
        self.assertTrue(config._parse_bool("true", default=False))
        self.assertTrue(config._parse_bool("1", default=False))

        with tempfile.TemporaryDirectory() as td_repo, tempfile.TemporaryDirectory() as td_cwd:
            empty_repo = Path(td_repo)
            empty_cwd = Path(td_cwd)
            env = {k: v for k, v in os.environ.items() if k not in ("MNEMOSINE_CONFIG", "MNEMOSINE_VALIDATOR_PROFILE")}
            with patch.dict(os.environ, env, clear=True), patch.object(
                config, "REPO_ROOT", empty_repo
            ), patch.object(Path, "cwd", return_value=empty_cwd):
                cfg = config.load_config()
            self.assertIsNone(cfg["config_file"])
            self.assertEqual(cfg["memory_dir"], (empty_cwd / ".mnemosine" / "memory").resolve())
            self.assertEqual(cfg["antibodies_path"], (cfg["memory_dir"] / "technical" / "antibodies.md").resolve())
            self.assertEqual(cfg["validator_profile"], "academic")
            self.assertFalse(cfg["allow_personal_read"])
            self.assertFalse(cfg["allow_personal_write"])

            min_cfg = empty_cwd / "min.json"
            min_cfg.write_text(
                json.dumps({"memory_dir": "notes_root", "allow_personal_read": "false", "validator_profile": "minimal"}),
                encoding="utf-8",
            )
            loaded = config.load_config(min_cfg)
            expected_mem = (empty_cwd / "notes_root").resolve()
            self.assertEqual(loaded["memory_dir"], expected_mem)
            self.assertEqual(loaded["inbox_by_compartment"]["style"], (expected_mem / "style" / "inbox.md").resolve())
            self.assertEqual(loaded["dpo_dataset_path"], (expected_mem / "technical" / "dpo_dataset.jsonl").resolve())
            self.assertEqual(loaded["episodes_path"], (expected_mem / "technical" / "episodes.md").resolve())
            self.assertFalse(loaded["allow_personal_read"])
            self.assertEqual(loaded["validator_profile"], "minimal")

    def test_agent_hook_dir_discovery_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as td_repo, tempfile.TemporaryDirectory() as td_ws:
            empty_repo = Path(td_repo)
            ws = Path(td_ws).resolve()
            root_cfg = ws / "mnemosine.config.json"
            root_cfg.write_text(json.dumps({"memory_dir": ".memoria", "db_path": ".memoria/mnemosine.db"}), encoding="utf-8")
            agents_dir = ws / ".agents"
            hooks_dir = agents_dir / "hooks"
            arbitrary_dir = ws / "subproject"
            hooks_dir.mkdir(parents=True)
            arbitrary_dir.mkdir(parents=True)

            env = {k: v for k, v in os.environ.items() if k not in ("MNEMOSINE_CONFIG", "MNEMOSINE_VALIDATOR_PROFILE")}
            with patch.dict(os.environ, env, clear=True), patch.object(config, "REPO_ROOT", empty_repo):
                with patch.object(Path, "cwd", return_value=agents_dir):
                    cfg_agents = config.load_config()
                with patch.object(Path, "cwd", return_value=hooks_dir):
                    cfg_hooks = config.load_config()
                with patch.object(Path, "cwd", return_value=arbitrary_dir):
                    cfg_other = config.load_config()

            self.assertEqual(cfg_agents["config_file"], root_cfg.resolve())
            self.assertEqual(cfg_hooks["config_file"], root_cfg.resolve())
            self.assertEqual(cfg_agents["db_path"], (ws / ".memoria" / "mnemosine.db").resolve())
            # Hostile/boundary check: arbitrary subdirectories must NOT inherit parent config.
            self.assertIsNone(cfg_other["config_file"])
            self.assertEqual(cfg_other["db_path"], (arbitrary_dir / ".mnemosine" / "mnemosine.db").resolve())

    def test_cli_init_gitignore_and_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            (ws / ".git").mkdir()
            orig_cwd = Path.cwd()
            os.chdir(ws)
            try:
                buf1 = io.StringIO()
                with redirect_stdout(buf1):
                    with self.assertRaises(SystemExit) as cm1:
                        cli.main(["init", "--dir", ".mnemosine", "--update-gitignore"])
                self.assertEqual(cm1.exception.code, 0)
                out1 = buf1.getvalue()
                self.assertIn("mnemosine-mcp", out1)
                cfg_file = ws / ".mnemosine" / "mnemosine.config.json"
                self.assertTrue(cfg_file.exists())
                for comp in ("style", "technical", "academic", "personal"):
                    self.assertTrue((ws / ".mnemosine" / "memory" / comp).is_dir())
                cfg_obj = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertEqual(cfg_obj["validator_profile"], "minimal")
                self.assertFalse(cfg_obj["allow_personal_read"])
                self.assertFalse(cfg_obj["allow_personal_write"])

                # Running again without --force must not overwrite custom value
                cfg_obj["validator_profile"] = "none"
                cfg_file.write_text(json.dumps(cfg_obj), encoding="utf-8")
                with redirect_stdout(io.StringIO()):
                    with self.assertRaises(SystemExit):
                        cli.main(["init", "--dir", ".mnemosine", "--update-gitignore"])
                self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8"))["validator_profile"], "none")

                gi_lines = [ln.strip() for ln in (ws / ".gitignore").read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(gi_lines), len(set(gi_lines)))
                self.assertIn(".mnemosine/memory/personal/", gi_lines)

                buf_doc = io.StringIO()
                with redirect_stdout(buf_doc):
                    with self.assertRaises(SystemExit) as cm_doc:
                        cli.main(["doctor", "--config", str(cfg_file), "--json"])
                self.assertEqual(cm_doc.exception.code, 0, buf_doc.getvalue())
                doc_res = json.loads(buf_doc.getvalue())
                self.assertTrue(doc_res["ok"])
            finally:
                os.chdir(orig_cwd)

    def test_validator_profiles_none_minimal_and_academic(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            kr_java = tmp / "Bad.java"
            kr_java.write_text("public class Bad {\n  public static void main(String[] a) {}\n}\n", encoding="utf-8")
            em_md = tmp / "note.md"
            em_md.write_text("Sentence with em-dash \u2014 here.\n", encoding="utf-8")

            self.assertEqual(validator.validate_file(str(em_md), profile="none")["status"], "SKIPPED")
            self.assertTrue(validator.validate_file(str(kr_java), profile="minimal")["ok"])
            self.assertTrue(validator.validate_file(str(em_md), profile="minimal")["ok"])
            self.assertFalse(validator.validate_file(str(kr_java), profile="academic")["ok"])
            self.assertFalse(validator.validate_file(str(em_md), profile="academic")["ok"])

            # Corrupt deflate stream inside DOCX -> UNVERIFIABLE in minimal profile
            valid_docx = bytearray(_make_docx_bytes('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>ok</w:t></w:r></w:p></w:body></w:document>'))
            # Flip a byte inside the compressed payload right after the local file header
            fname_len, extra_len = struct.unpack_from("<HH", valid_docx, 26)
            data_off = 30 + fname_len + extra_len
            valid_docx[data_off] ^= 0xFF
            corrupt_docx = tmp / "corrupt_stream.docx"
            corrupt_docx.write_bytes(bytes(valid_docx))
            res_corrupt = validator.validate_file(str(corrupt_docx), profile="minimal")
            self.assertFalse(res_corrupt["ok"])
            self.assertEqual(res_corrupt["status"], "UNVERIFIABLE")

            # Encrypted ZIP flag bit set (local + central directory header) -> RuntimeError handled as UNVERIFIABLE
            enc_docx = bytearray(_make_docx_bytes('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body/></w:document>'))
            enc_docx[6] |= 0x01
            cd_off = enc_docx.index(b"PK\x01\x02")
            enc_docx[cd_off + 8] |= 0x01
            enc_path = tmp / "encrypted.docx"
            enc_path.write_bytes(bytes(enc_docx))
            res_enc = validator.validate_file(str(enc_path), profile="minimal")
            self.assertFalse(res_enc["ok"])
            self.assertEqual(res_enc["status"], "UNVERIFIABLE")

    def test_post_write_check_claude_payload_and_validator_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            hook = REPO_ROOT / "templates" / "hooks" / "post_write_check.py"
            bad_md = tmp / "bad.md"
            bad_md.write_text("Text with \u2014 em-dash.\n", encoding="utf-8")
            log_file = tmp / "hook.log"

            cfg_none = tmp / "cfg_none.json"
            cfg_none.write_text(json.dumps({"validator_profile": "none", "memory_dir": str(tmp / "mem")}), encoding="utf-8")
            p_none = subprocess.run(
                [sys.executable, str(hook)],
                input=json.dumps({"tool_input": {"file_path": str(bad_md)}}),
                text=True, capture_output=True, encoding="utf-8", timeout=15,
                env={**os.environ, "MNEMOSINE_CONFIG": str(cfg_none), "MNEMOSINE_HOOK_LOG": str(log_file)},
            )
            self.assertEqual(p_none.returncode, 0, p_none.stderr)
            self.assertEqual(json.loads(p_none.stdout), {})

            cfg_acad = tmp / "cfg_acad.json"
            cfg_acad.write_text(json.dumps({"validator_profile": "academic", "memory_dir": str(tmp / "mem")}), encoding="utf-8")
            p_acad = subprocess.run(
                [sys.executable, str(hook)],
                input=json.dumps({"tool_input": {"file_path": str(bad_md)}}),
                text=True, capture_output=True, encoding="utf-8", timeout=15,
                env={**os.environ, "MNEMOSINE_CONFIG": str(cfg_acad), "MNEMOSINE_HOOK_LOG": str(log_file)},
            )
            self.assertEqual(p_acad.returncode, 0, p_acad.stderr)
            self.assertIn("FAIL", p_acad.stdout)

    def test_engine_cli_details_accepts_uid_string(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td)
            mem = ws / "memory"
            for comp in ("style", "technical", "academic", "personal"):
                (mem / comp).mkdir(parents=True, exist_ok=True)
            (mem / "technical" / "doc.md").write_text("# Doc\nUnique uid_cli_token_v041.\n", encoding="utf-8")
            cfg_path = ws / "mnemosine.config.json"
            cfg_path.write_text(
                json.dumps({"workspace_root": str(ws), "memory_dir": "memory", "db_path": "pub.db", "personal_db_path": "priv.db"}),
                encoding="utf-8",
            )
            cfg = config.load_config(cfg_path)
            engine.index_all(cfg=cfg, use_embeddings=False)
            hits = engine.search("uid_cli_token_v041", cfg=cfg)
            self.assertEqual(len(hits), 1)
            uid = hits[0]["uid"]
            proc = subprocess.run(
                [sys.executable, str(SRC_DIR / "mnemosine" / "engine.py"), "--config", str(cfg_path), "details", uid],
                text=True, capture_output=True, encoding="utf-8", timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(len(data), 1)
            self.assertEqual(data[0]["uid"], uid)


if __name__ == "__main__":
    unittest.main()
