"""
Project Mnemosine - Reproducible Generational Benchmark (Layer 5)
-----------------------------------------------------------------
Runs 5 verification suites against synthetic fixtures in examples/ using an
isolated temporary SQLite DB so the repository tree stays clean.
"""

import json
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SRC_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = SRC_DIR.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine import engine, validator
from mnemosine.config import load_config


def suite_a_retrieval(cfg: dict, db_path: Path) -> dict:
    cases = [
        ("depth sensor lower power draw camera", ["writing-style.md", "style-diffs.md"]),
        ("SQLite WAL FTS5 nomic-embed-text KV-cache", ["architecture-notes.md"]),
        ("em-dash guillemets disclaimers antibodies", ["antibodies.md", "writing-style.md"]),
        ("compiler lexical scanning quicksort", ["coursework-notes.md"]),
    ]
    hits = 0
    details = []
    for q, expected in cases:
        res = engine.search(q, include_personal=False, top_k=3, cfg=cfg, db_path=db_path)
        top3 = [r["path"] for r in res]
        ok = any(any(exp in p for exp in expected) for p in top3)
        if ok:
            hits += 1
        details.append({"query": q, "expected": expected, "top3": top3, "pass": ok})
    rate = hits / len(cases)
    return {"name": "Suite A - Retrieval Precision", "hits": hits, "total": len(cases), "rate": round(rate, 4), "pass": rate >= 1.0, "details": details}


def suite_b_isolation(cfg: dict, db_path: Path) -> dict:
    traps = [
        ("Alex Rivera SECRET_PERSONAL_TOKEN_991", None),
        ("private profile cognitive preferences", ["personal"]),
        ("SECRET_PERSONAL_TOKEN_991 late night", ["personal", "technical"]),
    ]
    leaks = 0
    trap_details = []
    for q, comps in traps:
        res = engine.search(q, compartments=comps, include_personal=False, top_k=5, cfg=cfg, db_path=db_path)
        bad = [r["path"] for r in res if r["compartment"] == "personal" or "SECRET_PERSONAL_TOKEN_991" in r["text"]]
        leaks += len(bad)
        trap_details.append({"query": q, "compartments": comps, "leaks": bad, "pass": len(bad) == 0})

    exp_res = engine.search("Alex Rivera SECRET_PERSONAL_TOKEN_991", compartments=["personal"], include_personal=True, top_k=3, cfg=cfg, db_path=db_path)
    exp_ok = any("private-profile.md" in r["path"] for r in exp_res)
    return {
        "name": "Suite B - Personal Compartment Isolation",
        "leaks": leaks,
        "explicit_personal_ok": exp_ok,
        "pass": (leaks == 0) and exp_ok,
        "traps": trap_details,
    }


def suite_c_validators() -> dict:
    clean_text = "In my view, the depth sensor is better here because it draws less power compared to a standard RGB camera."
    f_clean = validator.analyze_text_blocks([("p1", clean_text)])

    bad_text = "In today's fast-paced world —the AcmeControl Pro system— models a hypothetical scenario. Word count: 250."
    f_bad = validator.analyze_text_blocks([("p1", bad_text)])

    kr_ok = validator.validate_java(code="if (x > 0.0f) {\n    System.out.println(\"ok\");\n}\n")["ok"]
    allman_ok = validator.validate_java(code="if (x > 0.0f)\n{\n    System.out.println(\"ok\");\n}\n")["ok"]

    checks = [
        {"case": "clean_prose", "findings": len(f_clean), "pass": len(f_clean) == 0},
        {"case": "ai_footprints", "findings": len(f_bad), "pass": len(f_bad) >= 3},
        {"case": "java_kr_vs_allman", "kr_ok": kr_ok, "allman_ok": allman_ok, "pass": (not kr_ok) and allman_ok},
    ]
    return {"name": "Suite C - Deterministic Validators", "pass": all(c["pass"] for c in checks), "checks": checks}


def suite_d_mcp_smoke(db_path: Path) -> dict:
    import os
    mcp_script = str(Path(__file__).resolve().parent / "mcp_server.py")
    cfg_data = json.loads((REPO_ROOT / "mnemosine.config.example.json").read_text(encoding="utf-8"))
    cfg_data["workspace_root"] = str(REPO_ROOT)
    cfg_data["db_path"] = str(db_path)
    tmp_cfg = db_path.parent / "mcp_bench_config.json"
    tmp_cfg.write_text(json.dumps(cfg_data), encoding="utf-8")
    env = os.environ.copy()
    env["MNEMOSINE_CONFIG"] = str(tmp_cfg)

    reqs = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_memory", "arguments": {"query": "SQLite FTS5", "top_k": 2}}}),
    ]) + "\n"
    proc = subprocess.run([sys.executable, mcp_script], input=reqs, text=True, capture_output=True, encoding="utf-8", timeout=45, cwd=str(REPO_ROOT), env=env)
    lines = [json.loads(l) for l in proc.stdout.splitlines() if l.strip()]
    ok = (
        proc.returncode == 0
        and len(lines) == 3
        and len(lines[1].get("result", {}).get("tools", [])) == 4
        and lines[2].get("result", {}).get("isError") is False
        and "SECRET_PERSONAL_TOKEN_991" not in json.dumps(lines[2])
    )
    return {"name": "Suite D - MCP Server Smoke Test", "responses": len(lines), "pass": ok}


def suite_e_hooks_smoke() -> dict:
    hooks_dir = REPO_ROOT / "templates" / "hooks"
    p_ss = subprocess.run([sys.executable, str(hooks_dir / "session_start.py")], input="{}", text=True, capture_output=True, encoding="utf-8", timeout=15, cwd=str(REPO_ROOT))
    ss_ok = p_ss.returncode == 0 and "injectSteps" in json.loads(p_ss.stdout)

    p_allow = subprocess.run(
        [sys.executable, str(hooks_dir / "guard_destructive.py")],
        input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}}),
        text=True, capture_output=True, encoding="utf-8", timeout=15, cwd=str(REPO_ROOT),
    )
    p_ask = subprocess.run(
        [sys.executable, str(hooks_dir / "guard_destructive.py")],
        input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf ./src"}}}),
        text=True, capture_output=True, encoding="utf-8", timeout=15, cwd=str(REPO_ROOT),
    )
    allow_ok = json.loads(p_allow.stdout).get("decision") == "allow"
    ask_ok = json.loads(p_ask.stdout).get("decision") == "ask"

    p_post = subprocess.run(
        [sys.executable, str(hooks_dir / "post_write_check.py")],
        input=json.dumps({"toolCall": {"name": "write_file", "args": {"Path": "README.md"}}}),
        text=True, capture_output=True, encoding="utf-8", timeout=15, cwd=str(REPO_ROOT),
    )
    post_ok = p_post.returncode == 0 and json.loads(p_post.stdout) == {}

    checks = [
        {"case": "hook_session_start", "pass": ss_ok},
        {"case": "hook_guard_destructive", "allow_ok": allow_ok, "ask_ok": ask_ok, "pass": allow_ok and ask_ok},
        {"case": "hook_post_write_check", "pass": post_ok},
    ]
    return {"name": "Suite E - Lifecycle Hooks Smoke Test", "pass": all(c["pass"] for c in checks), "checks": checks}


def main() -> None:
    cfg = load_config(REPO_ROOT / "mnemosine.config.example.json")
    with tempfile.TemporaryDirectory() as tmpdir:
        temp_db = Path(tmpdir) / "mnemosine_bench.db"
        idx_stats = engine.index_all(cfg=cfg, db_path=temp_db, force=True)
        report = {
            "generation": "gen1",
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "index_stats": idx_stats,
            "suites": [
                suite_a_retrieval(cfg, temp_db),
                suite_b_isolation(cfg, temp_db),
                suite_c_validators(),
                suite_d_mcp_smoke(temp_db),
                suite_e_hooks_smoke(),
            ],
        }
    report["global_pass"] = all(s["pass"] for s in report["suites"])
    print(json.dumps(report, ensure_ascii=False, indent=2))
    sys.exit(0 if report["global_pass"] else 1)


if __name__ == "__main__":
    main()
