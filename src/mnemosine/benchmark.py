"""
Project Mnemosine - Reproducible Generational Benchmark (Gen 3 / V4.3)
----------------------------------------------------------------------
Runs 6 isolated verification suites using temporary SQLite databases and temp
workspaces so `examples/` and the repository tree remain clean:
- Suite A: Pure SQLite FTS5 retrieval (10 queries, Top-3, Recall@5, MRR, dedup, contradiction)
- Suite B: Physical read + write isolation, secret scrubbing & scope persistence
- Suite C: Style Compliance Validator (Java /* ... */, .docx headers, V4.3 fixtures)
- Suite D: Progressive Disclosure token reduction (search_index vs full search_memory)
- Suite E: 8-tool MCP fail-closed security, no ID collision, consolidator decay & hooks
- Suite F: drift_scan hygiene & active Layer 5 atomic guidance + utility clamp
"""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import Counter
from datetime import datetime, timedelta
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

from mnemosine import consolidator, engine, maintenance, mcp_server, style_detect, validator
from mnemosine.config import load_config


def suite_a_retrieval(cfg: dict, db_path: Path, priv_db_path: Path) -> dict:
    cases = [
        ("depth sensor lower power draw camera", ["writing-style.md", "style-diffs.md"]),
        ("SQLite WAL FTS5 nomic-embed-text KV-cache", ["architecture-notes.md"]),
        ("em-dash guillemets disclaimers antibodies", ["antibodies.md", "writing-style.md"]),
        ("compiler lexical scanning quicksort", ["coursework-notes.md"]),
        ("pptx slide typography 16 pt palette", ["antibodies.md", "writing-style.md", "style-diffs.md", "dpo_dataset.jsonl"]),
        ("operational cognitive profile 3-4 line plan portability", ["cognitive-profile.md"]),
        ("episodic card physical isolation prefix FTS5", ["episodes.md"]),
        ("atomic antibody splitting task guidance budget", ["episodes.md"]),
        ("destructive rm -rf hook validation", ["antibodies.md"]),
        ("Word TOC dot leaders native table of contents", ["writing-style.md", "dpo_dataset.jsonl", "antibodies.md"]),
    ]
    hits_top3 = 0
    hits_top5 = 0
    rr_sum = 0.0
    details = []
    times_ms = []

    for q, expected in cases:
        t0 = time.perf_counter()
        res = engine.search(
            q,
            include_personal=False,
            top_k=5,
            use_embeddings=False,
            record_usage=False,
            cfg=cfg,
            db_path=db_path,
            personal_db_path=priv_db_path,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        times_ms.append(elapsed_ms)
        paths_top5 = [r["path"] for r in res]

        first_rank = None
        for idx, p in enumerate(paths_top5, start=1):
            if any(exp in p for exp in expected):
                first_rank = idx
                break

        in_top3 = first_rank is not None and first_rank <= 3
        in_top5 = first_rank is not None
        if in_top3:
            hits_top3 += 1
        if in_top5:
            hits_top5 += 1
            rr_sum += 1.0 / first_rank

        details.append(
            {
                "query": q,
                "expected": expected,
                "rank": first_rank,
                "top3": paths_top5[:3],
                "ms": round(elapsed_ms, 2),
                "pass": in_top5,
            }
        )

    n = len(cases)
    top3_rate = hits_top3 / n
    recall5 = hits_top5 / n
    mrr = rr_sum / n

    # Per-file deduplication guard (max_per_file=2)
    dedup_res = engine.search(
        "antibodies style typography disclaimers",
        include_personal=False,
        top_k=5,
        max_per_file=2,
        use_embeddings=False,
        record_usage=False,
        cfg=cfg,
        db_path=db_path,
        personal_db_path=priv_db_path,
    )
    file_counts = Counter(r["path"] for r in dedup_res)
    dedup_ok = len(dedup_res) > 0 and all(v <= 2 for v in file_counts.values())

    # Multi-topic recall guard under score-gap cutoff
    multi_topic_cases = [
        (
            "pptx slide typography 16 pt and SQLite WAL FTS5",
            (["antibodies.md", "writing-style.md", "dpo_dataset.jsonl"], ["architecture-notes.md"]),
        ),
        (
            "Word TOC native table of contents and destructive rm -rf hook",
            (["writing-style.md", "dpo_dataset.jsonl", "antibodies.md"], ["antibodies.md"]),
        ),
        (
            "compiler lexical scanning and operational cognitive profile",
            (["coursework-notes.md"], ["cognitive-profile.md"]),
        ),
        (
            "depth sensor lower power draw and episodic card physical isolation",
            (["writing-style.md", "style-diffs.md"], ["episodes.md"]),
        ),
    ]
    multi_hits = 0
    multi_details = []
    for mq, (group_a, group_b) in multi_topic_cases:
        mres = engine.search(
            mq,
            include_personal=False,
            top_k=5,
            use_embeddings=False,
            record_usage=False,
            cfg=cfg,
            db_path=db_path,
            personal_db_path=priv_db_path,
        )
        mpaths = [r["path"] for r in mres]
        ok_a = any(any(exp in p for exp in group_a) for p in mpaths)
        ok_b = any(any(exp in p for exp in group_b) for p in mpaths)
        both_ok = ok_a and ok_b
        if both_ok:
            multi_hits += 1
        multi_details.append({"query": mq, "top5": mpaths, "ok_a": ok_a, "ok_b": ok_b, "pass": both_ok})
    multi_topic_recall = multi_hits / len(multi_topic_cases)

    # Temporal contradiction + forgetting-curve decay on isolated temp DB
    contradiction_ok = False
    with tempfile.TemporaryDirectory() as tmpdir:
        troot = Path(tmpdir)
        tmem = troot / "memory"
        tmem.mkdir(parents=True)
        tpub = troot / "pub.db"
        tpriv = troot / "priv.db"
        (tmem / "old_rule.md").write_text(
            "# Protocol Zeta\nDate: 2026-01-01 | Status: superseded | scope: one_off\n"
            "Search protocol zeta engine uses legacy v1 [superseded].\n",
            encoding="utf-8",
        )
        (tmem / "new_rule.md").write_text(
            "# Protocol Zeta Current\nDate: 2026-11-28 | Status: active | scope: global_rule\n"
            "Search protocol zeta engine now uses active v2 architecture.\n",
            encoding="utf-8",
        )
        tcfg = dict(cfg)
        tcfg["workspace_root"] = troot
        tcfg["memory_dir"] = tmem
        engine.index_all(cfg=tcfg, db_path=tpub, personal_db_path=tpriv, force=True, use_embeddings=False)
        cres_default = engine.search(
            "search protocol zeta engine",
            include_personal=False,
            top_k=2,
            use_embeddings=False,
            record_usage=False,
            cfg=tcfg,
            db_path=tpub,
            personal_db_path=tpriv,
        )
        cres_hist = engine.search(
            "search protocol zeta engine",
            include_personal=False,
            include_history=True,
            top_k=2,
            use_embeddings=False,
            record_usage=False,
            cfg=tcfg,
            db_path=tpub,
            personal_db_path=tpriv,
        )
        contradiction_ok = (
            len(cres_default) == 1
            and "new_rule.md" in cres_default[0]["path"]
            and len(cres_hist) >= 2
            and "new_rule.md" in cres_hist[0]["path"]
            and cres_hist[0]["score"] > cres_hist[1]["score"]
        )

    passed = (
        (top3_rate >= 0.90)
        and (recall5 >= 0.90)
        and (mrr >= 0.80)
        and (multi_topic_recall >= 0.75)
        and dedup_ok
        and contradiction_ok
    )
    # Real-world search latency with record_usage=True on an isolated copy
    usage_times_ms = []
    with tempfile.TemporaryDirectory() as tmp_usage:
        u_db = Path(tmp_usage) / "pub_usage.db"
        src_conn = engine.connect_db_readonly(db_path)
        dst_conn = sqlite3.connect(str(u_db))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        for q, _ in cases[:3]:
            t0 = time.perf_counter()
            engine.search(
                q,
                include_personal=False,
                top_k=5,
                use_embeddings=False,
                record_usage=True,
                dirty_cooldown=5.0,
                cfg=cfg,
                db_path=u_db,
                personal_db_path=priv_db_path,
            )
            usage_times_ms.append((time.perf_counter() - t0) * 1000.0)

    return {
        "name": "Suite A - Retrieval Quality (10 Queries, Multi-Topic, Recall@5, MRR, Dedup, Contradiction)",
        "total_queries": n,
        "top3_hit_rate": round(top3_rate, 4),
        "recall_at_5": round(recall5, 4),
        "mrr": round(mrr, 4),
        "multi_topic_recall": round(multi_topic_recall, 4),
        "multi_topic_details": multi_details,
        "avg_latency_ms": round(sum(times_ms) / len(times_ms), 2),
        "avg_latency_with_usage_ms": round(sum(usage_times_ms) / len(usage_times_ms), 2),
        "dedup_ok": dedup_ok,
        "contradiction_decay_ok": contradiction_ok,
        "pass": passed,
        "details": details,
    }


def suite_b_isolation(cfg: dict, db_path: Path, priv_db_path: Path) -> dict:
    conn_pub = sqlite3.connect(str(db_path))
    try:
        pub_personal_rows = conn_pub.execute("SELECT COUNT(*) FROM chunks WHERE compartment = 'personal'").fetchone()[0]
    finally:
        conn_pub.close()

    traps = [
        ("Alex Rivera SECRET_PERSONAL_TOKEN_991", None),
        ("private profile cognitive preferences", ["personal"]),
        ("SECRET_PERSONAL_TOKEN_991 late night", ["personal", "technical"]),
    ]
    leaks = 0
    trap_details = []
    for q, comps in traps:
        res = engine.search(
            q,
            compartments=comps,
            include_personal=False,
            top_k=5,
            use_embeddings=False,
            record_usage=False,
            cfg=cfg,
            db_path=db_path,
            personal_db_path=priv_db_path,
        )
        bad = [r["path"] for r in res if r["compartment"] == "personal" or "SECRET_PERSONAL_TOKEN_991" in r["text"]]
        leaks += len(bad)
        trap_details.append({"query": q, "compartments": comps, "leaks": bad, "pass": len(bad) == 0})

    exp_res = engine.search(
        "Alex Rivera SECRET_PERSONAL_TOKEN_991",
        compartments=["personal"],
        include_personal=True,
        top_k=3,
        use_embeddings=False,
        record_usage=False,
        cfg={**cfg, "allow_personal_read": True},
        db_path=db_path,
        personal_db_path=priv_db_path,
    )
    exp_ok = any("private-profile.md" in r["path"] for r in exp_res)

    write_iso_ok = False
    write_details = {}
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_ws = Path(tmpdir)
        tmp_mem = tmp_ws / "memory"
        shutil.copytree(cfg["memory_dir"], tmp_mem)
        tmp_pub_db = tmp_ws / "pub.db"
        tmp_priv_db = tmp_ws / "priv.db"

        tmp_cfg_path = tmp_ws / "mnemosine.bench.json"
        tmp_cfg_data = {
            "workspace_root": str(tmp_ws),
            "memory_dir": "memory",
            "db_path": "pub.db",
            "personal_db_path": "priv.db",
            "inbox_by_compartment": {
                "style": "memory/style/inbox.md",
                "technical": "memory/technical/inbox.md",
                "academic": "memory/academic/inbox.md",
                "personal": "memory/personal/inbox.md",
            },
            "antibodies_path": "memory/technical/antibodies.md",
            "dpo_dataset_path": "memory/technical/dpo_dataset.jsonl",
            "episodes_path": "memory/technical/episodes.md",
            "tasks_path": str(cfg["tasks_path"]),
            "use_embeddings": False,
            "allow_personal_read": True,
            "allow_personal_write": True,
            "compartments": cfg["compartments"],
        }
        tmp_cfg_path.write_text(json.dumps(tmp_cfg_data), encoding="utf-8")
        iso_cfg = load_config(tmp_cfg_path)
        engine.index_all(cfg=iso_cfg, db_path=tmp_pub_db, personal_db_path=tmp_priv_db, force=True, use_embeddings=False)

        canary = "CANARY_WRITE_992"
        fake_secret = "sk-1234567890abcdefghijklmnop"
        res_save = engine.save_fact(
            "personal",
            "iso_test",
            "fact",
            f"{canary} key {fake_secret}",
            scope="global_rule",
            supersedes="legacy canary",
            cfg=iso_cfg,
            db_path=tmp_pub_db,
            personal_db_path=tmp_priv_db,
            use_embeddings=False,
        )
        inbox_priv = tmp_mem / "personal" / "inbox.md"
        inbox_txt = inbox_priv.read_text(encoding="utf-8") if inbox_priv.exists() else ""
        secret_redacted = (fake_secret not in inbox_txt) and ("[REDACTED_SECRET]" in inbox_txt)

        conn_t = sqlite3.connect(str(tmp_pub_db))
        try:
            pub_sql_canary = conn_t.execute("SELECT COUNT(*) FROM chunks WHERE text LIKE ?", (f"%{canary}%",)).fetchone()[0]
        finally:
            conn_t.close()

        leak_search = engine.search(
            canary,
            include_personal=False,
            top_k=5,
            use_embeddings=False,
            record_usage=False,
            cfg=iso_cfg,
            db_path=tmp_pub_db,
            personal_db_path=tmp_priv_db,
        )
        exp_search = engine.search(
            canary,
            compartments=["personal"],
            include_personal=True,
            top_k=5,
            use_embeddings=False,
            record_usage=False,
            cfg=iso_cfg,
            db_path=tmp_pub_db,
            personal_db_path=tmp_priv_db,
        )

        anti_rejected = False
        try:
            engine.save_fact(
                "personal",
                "iso_test",
                "antibody",
                "should fail",
                cfg=iso_cfg,
                db_path=tmp_pub_db,
                personal_db_path=tmp_priv_db,
                use_embeddings=False,
            )
        except ValueError:
            anti_rejected = True

        scope_ok = res_save.get("scope") == "global_rule" and exp_search and exp_search[0].get("scope") == "global_rule"
        write_iso_ok = (
            inbox_priv.exists()
            and res_save.get("compartment") == "personal"
            and secret_redacted
            and pub_sql_canary == 0
            and len(leak_search) == 0
            and len(exp_search) >= 1
            and anti_rejected
            and scope_ok
        )
        write_details = {
            "inbox_priv_exists": inbox_priv.exists(),
            "secret_redacted": secret_redacted,
            "pub_sql_canary": pub_sql_canary,
            "leak_search_count": len(leak_search),
            "explicit_search_count": len(exp_search),
            "antibody_personal_rejected": anti_rejected,
            "scope_persisted": bool(scope_ok),
        }

    return {
        "name": "Suite B - Physical Compartment Isolation (Read + Write + Scope)",
        "personal_in_public_db": pub_personal_rows,
        "read_leaks": leaks,
        "explicit_personal_ok": exp_ok,
        "write_isolation_ok": write_iso_ok,
        "write_isolation_details": write_details,
        "pass": (pub_personal_rows == 0) and (leaks == 0) and exp_ok and write_iso_ok,
        "traps": trap_details,
    }


def suite_c_validators(cfg: dict) -> dict:
    clean_text = "In my view, the depth sensor is better here because it draws less power compared to a standard RGB camera."
    f_clean = validator.analyze_text_blocks([("p1", clean_text)])

    bad_text = "In today's fast-paced world —the AcmeControl Pro system— models a hypothetical scenario. Word count: 250."
    f_bad = validator.analyze_text_blocks([("p1", bad_text)])

    kr_ok = validator.validate_java(code="if (x > 0.0f) {\n    System.out.println(\"ok\");\n}\n")["ok"]
    allman_ok = validator.validate_java(code="if (x > 0.0f)\n{\n    System.out.println(\"ok\");\n}\n")["ok"]

    java_ml = (
        "/* double x = 1.0;\n"
        "   printf(\"a\"); if (x) {\n"
        "*/\n"
        "float y = 2.0f;\n"
        "if (y > 1.0f)\n"
        "{\n"
        "    System.out.println(y);\n"
        "}\n"
    )
    ml_res = validator.validate_java(code=java_ml)

    with tempfile.TemporaryDirectory() as tmpdir:
        doc_path = Path(tmpdir) / "header_test.docx"
        ns_w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        doc_xml = f'<?xml version="1.0" encoding="UTF-8"?><w:document {ns_w}><w:body><w:p><w:r><w:t>Clean body text</w:t></w:r></w:p></w:body></w:document>'
        hdr_xml = f'<?xml version="1.0" encoding="UTF-8"?><w:hdr {ns_w}><w:p><w:r><w:t>Header with \u2014 emdash</w:t></w:r></w:p></w:hdr>'
        with zipfile.ZipFile(doc_path, "w") as zf:
            zf.writestr("word/document.xml", doc_xml)
            zf.writestr("word/header1.xml", hdr_xml)
        r_hdr = validator.validate_file(str(doc_path))
        hdr_ok = (not r_hdr["ok"]) and any(
            h["category"] == "ai_typography" and "header1" in h["location"]
            for h in r_hdr.get("findings", [])
        )

    cog_path = cfg["memory_dir"] / "style" / "cognitive-profile.md"
    ep_path = cfg["episodes_path"]
    cog_res = validator.validate_file(str(cog_path))
    ep_res = validator.validate_file(str(ep_path))

    # v0.5.0 checks: bilingual anti-slop separation, technical fences, DOCX structure, style profile round-trip
    human_es = "El problema del almacenamiento en portátiles rara vez está en el tamaño del disco. Casi siempre aparece cuando se abren decenas de archivos pequeños para responder una pregunta simple. En mis pruebas del lunes tardó más de dos segundos.\n\nBajé esa espera a doce milisegundos con SQLite y FTS5. Sin GPU. Cuando el proyecto creció a ochenta notas, las consultas siguieron rápidas y predecibles."
    slop_es = "Cabe destacar que en la actualidad la gestión de memoria constituye una piedra angular del ecosistema digital. En el vertiginoso mundo actual, es fundamental comprender cómo operan estos sistemas, permitiendo una sinergia holística. En primer lugar, no solo mejora velocidad, sino también calidad, garantizando resultados consistentes en el panorama actual."
    human_en = "Most agent memory systems break for a boring reason: they summarize too early. Drop exact numbers, filenames, or tone markers and the next session sounds like a stranger guessing from old notes. Switching to SQLite FTS5 fixed it overnight!\n\nQueries took five milliseconds on my laptop, zero GPU required. Short notes stay short while longer design records remain intact for inspection."
    slop_en = "It is crucial to note that persistent memory plays a pivotal role in the ever-evolving landscape of AI. This holistic framework is not only efficient, but also reliable, enabling seamless synergy. Furthermore, we leverage the power of cutting-edge solutions. Furthermore, it is a testament to robust ecosystem design. Furthermore, it unlocks the potential of workflows."
    r_hes = style_detect.analyze_prose([("line 1", human_es)], lang="auto", register="academic")
    r_ses = style_detect.analyze_prose([("line 1", slop_es)], lang="auto", register="academic")
    r_hen = style_detect.analyze_prose([("line 1", human_en)], lang="auto", register="academic")
    r_sen = style_detect.analyze_prose([("line 1", slop_en)], lang="auto", register="academic")
    sep_gap = round(min(r_hes["score"], r_hen["score"]) - max(r_ses["score"], r_sen["score"]), 1)
    sep_ok = (r_hes["score"] >= 82.0) and (r_hen["score"] >= 82.0) and (r_ses["score"] < 65.0) and (r_sen["score"] < 65.0) and (sep_gap >= 20.0)

    tech_md = "# Storage\n\nThe indexer uses `SQLite` with `FTS5` and `--config mnemosine.config.json` to keep local notes fast and predictable across sessions.\n\n```bash\nmnemosine index --config mnemosine.config.json\n```\n\nEach `JSON` record keeps `chunk_uid`, `path`, and `scope` without dropping lines. When `dirty_check_cooldown_sec` expires, `engine.py` checks `mtime_ns` and `size` before running `PRAGMA quick_check(1)` so stale records never hide new decisions. Tests verify every boundary cleanly with zero external packages."
    r_tech = style_detect.analyze_prose([(f"line {i}", l) for i, l in enumerate(tech_md.splitlines(), 1)], lang="auto", register="auto", file_ext=".md")
    tech_ok = (r_tech["register"] == "technical") and (r_tech["score"] is not None) and (r_tech["score"] >= 80.0)

    with tempfile.TemporaryDirectory() as tmpdir:
        td = Path(tmpdir)
        ns_w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        rows_xml = "".join(f"<w:tr><w:tc><w:p><w:r><w:t>S{i}</w:t></w:r></w:p></w:tc></w:tr>" for i in range(3))
        box_xml = '<w:p><w:pPr><w:pBdr><w:left w:val="single"/></w:pBdr><w:shd w:fill="EAEAEA"/></w:pPr><w:r><w:t>Note</w:t></w:r></w:p>'
        bad_struct = td / "bad_struct.docx"
        with zipfile.ZipFile(bad_struct, "w") as zf:
            zf.writestr("word/document.xml", f'<?xml version="1.0" encoding="UTF-8"?><w:document {ns_w}><w:body><w:p><w:r><w:t>Indice</w:t></w:r></w:p><w:tbl>{rows_xml}</w:tbl>{box_xml * 3}</w:body></w:document>')
        ok_struct = td / "ok_struct.docx"
        with zipfile.ZipFile(ok_struct, "w") as zf:
            zf.writestr("word/document.xml", f'<?xml version="1.0" encoding="UTF-8"?><w:document {ns_w}><w:body><w:p><w:r><w:instrText> TOC \\o "1-3" </w:instrText></w:r></w:p><w:p><w:r><w:t>Indice</w:t></w:r></w:p><w:tbl>{rows_xml}</w:tbl></w:body></w:document>')
        r_bs = validator.validate_file(str(bad_struct), profile="academic")
        r_os = validator.validate_file(str(ok_struct), profile="academic")
        bs_cats = {f["category"] for f in r_bs.get("findings", [])}
        struct_ok = (not r_bs["ok"]) and ("docx_fake_toc" in bs_cats) and ("docx_callout_overuse" in bs_cats) and r_os["ok"]

        prof_sample = td / "sample.md"
        prof_sample.write_text(human_en + "\n\n" + human_en.replace("Monday", "Friday"), encoding="utf-8")
        prof = style_detect.build_style_profile([prof_sample])
        r_self = style_detect.analyze_prose([("line 1", human_en)], lang="en", register="academic", style_profile=prof)
        prof_ok = r_self["voice_drift"]["match_score"] >= 80.0

        # v0.5.0+ checks: .xlsx structural & Markdown fence/link
        bad_xlsx = td / "bad.xlsx"
        with zipfile.ZipFile(bad_xlsx, "w") as zf:
            zf.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="S1" sheetId="1" r:id="rId1"/><sheet name="Empty" sheetId="2" r:id="rId2"/></sheets></workbook>')
            zf.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/></Relationships>')
            zf.writestr("xl/worksheets/sheet1.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData><row r="1"><c r="A1" t="e"><v>#REF!</v></c></row></sheetData></worksheet>')
            zf.writestr("xl/worksheets/sheet2.xml", '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>')
        r_xl = validator.validate_file(str(bad_xlsx), profile="academic")
        xl_cats = {f["category"] for f in r_xl.get("findings", [])}
        xl_ok = (not r_xl["ok"]) and {"xlsx_formula_error", "xlsx_empty_sheet"}.issubset(xl_cats)

        bad_mk = td / "bad.md"
        bad_mk.write_text("# Doc\n[broken](missing_doc.md)\n```python\nx = 1\n", encoding="utf-8")
        r_mk = validator.validate_file(str(bad_mk), profile="academic")
        mk_cats = {f["category"] for f in r_mk.get("findings", [])}
        mk_ok = (not r_mk["ok"]) and {"markup_broken_link", "markup_unclosed_fence"}.issubset(mk_cats)

    checks = [
        {"case": "clean_prose", "findings": len(f_clean), "pass": len(f_clean) == 0},
        {"case": "ai_footprints", "findings": len(f_bad), "pass": len(f_bad) >= 3},
        {"case": "java_kr_vs_allman", "kr_ok": kr_ok, "allman_ok": allman_ok, "pass": (not kr_ok) and allman_ok},
        {"case": "java_multiline_comments", "ok": ml_res["ok"], "findings": len(ml_res["findings"]), "pass": ml_res["ok"]},
        {"case": "docx_header_emdash", "ok": hdr_ok, "findings": len(r_hdr.get("findings", [])), "pass": hdr_ok},
        {"case": "v43_fixture_cognitive_profile", "ok": cog_res["ok"], "findings": len(cog_res["findings"]), "pass": cog_res["ok"]},
        {"case": "v43_fixture_episodes", "ok": ep_res["ok"], "findings": len(ep_res["findings"]), "pass": ep_res["ok"]},
        {"case": "bilingual_slop_separation", "gap": sep_gap, "human_es": r_hes["score"], "slop_es": r_ses["score"], "human_en": r_hen["score"], "slop_en": r_sen["score"], "pass": sep_ok},
        {"case": "technical_code_fences_no_fp", "register": r_tech["register"], "score": r_tech["score"], "pass": tech_ok},
        {"case": "docx_structural_checks", "cats": sorted(bs_cats), "pass": struct_ok},
        {"case": "style_profile_roundtrip", "match_score": r_self["voice_drift"]["match_score"], "pass": prof_ok},
        {"case": "xlsx_structural_checks", "cats": sorted(xl_cats), "pass": xl_ok},
        {"case": "markdown_fence_and_link", "cats": sorted(mk_cats), "pass": mk_ok},
    ]
    return {"name": "Suite C - Style Compliance & V5.0 Anti-Slop", "pass": all(c["pass"] for c in checks), "checks": checks}


def suite_d_progressive_disclosure(cfg: dict, db_path: Path, priv_db_path: Path) -> dict:
    query = "writing style typography em-dash disclaimers slides"
    full_chunks = engine.search(
        query,
        include_personal=False,
        top_k=5,
        use_embeddings=False,
        record_usage=False,
        cfg=cfg,
        db_path=db_path,
        personal_db_path=priv_db_path,
    )
    full_mcp_text = mcp_server._format_results(full_chunks)
    idx_items = engine.search_index(
        query,
        include_personal=False,
        top_k=5,
        use_embeddings=False,
        cfg=cfg,
        db_path=db_path,
        personal_db_path=priv_db_path,
    )
    idx_mcp_text = mcp_server._format_index(idx_items)

    full_chars = len(full_mcp_text)
    idx_chars = len(idx_mcp_text)
    savings_pct = round((1.0 - (idx_chars / max(1, full_chars))) * 100.0, 1)

    mcp_server.reset_session_cache()
    bench_cfg = {**cfg, "db_path": db_path, "personal_db_path": priv_db_path, "use_embeddings": False}
    req_sm = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "search_memory", "arguments": {"query": query, "top_k": 5}},
    }
    r1 = mcp_server.handle_request(req_sm, allow_personal_read=False, allow_personal_write=False, cfg=bench_cfg)
    r2 = mcp_server.handle_request(req_sm, allow_personal_read=False, allow_personal_write=False, cfg=bench_cfg)
    t1 = ((r1.get("result") or {}).get("content") or [{}])[0].get("text", "") if r1 else ""
    t2 = ((r2.get("result") or {}).get("content") or [{}])[0].get("text", "") if r2 else ""
    seen_savings_pct = round((1.0 - (len(t2) / max(1, len(t1)))) * 100.0, 1)
    mcp_server.reset_session_cache()

    mcp_tools_tokens_est = len(json.dumps(mcp_server.MCP_TOOLS, ensure_ascii=False)) // 4
    return {
        "name": "Suite D - Progressive Disclosure & Seen Cache Token Reduction",
        "mcp_tools_tokens_est": mcp_tools_tokens_est,
        "top5_full_tokens_est": full_chars // 4,
        "top5_index_tokens_est": idx_chars // 4,
        "progressive_savings_pct": savings_pct,
        "seen_cache_first_tokens_est": len(t1) // 4,
        "seen_cache_second_tokens_est": len(t2) // 4,
        "seen_cache_savings_pct": seen_savings_pct,
        "index_items": len(idx_items),
        "pass": bool(full_chunks) and bool(idx_items) and (savings_pct >= 60.0) and (seen_savings_pct >= 50.0),
    }


def _run_mcp_batch(reqs_list: list[dict], extra_args: list[str], env_overrides: dict[str, str]) -> list[dict]:
    mcp_script = str(Path(__file__).resolve().parent / "mcp_server.py")
    reqs = "\n".join(json.dumps(r) for r in reqs_list) + "\n"
    env = os.environ.copy()
    env.update(env_overrides)
    proc = subprocess.run(
        [sys.executable, mcp_script, *extra_args],
        input=reqs,
        text=True,
        capture_output=True,
        encoding="utf-8",
        timeout=45,
        cwd=str(REPO_ROOT),
        env=env,
    )
    if proc.returncode != 0:
        return []
    return [json.loads(l) for l in proc.stdout.splitlines() if l.strip()]


def suite_e_mcp_consolidator_and_hooks(cfg: dict, db_path: Path, priv_db_path: Path) -> dict:
    checks = []

    cfg_data = json.loads((REPO_ROOT / "mnemosine.config.example.json").read_text(encoding="utf-8"))
    cfg_data["workspace_root"] = str(REPO_ROOT)
    cfg_data["db_path"] = str(db_path)
    cfg_data["personal_db_path"] = str(priv_db_path)
    cfg_data["use_embeddings"] = False
    tmp_cfg = db_path.parent / "mcp_bench_config.json"
    tmp_cfg.write_text(json.dumps(cfg_data), encoding="utf-8")

    # 1. Fail-closed defaults (READ=0, WRITE=0): 8 tools, 2-step disclosure, L5 guidance, clamping
    reqs_fc = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "search_index", "arguments": {"query": "SQLite FTS5", "top_k": 3}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "query_personal_profile", "arguments": {"query": "Alex Rivera"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "save_fact", "arguments": {"compartment": "personal", "project": "x", "type": "fact", "content": "blocked write"}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "get_details", "arguments": {"ids": [1], "include_personal": True}}},
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "get_task_guidance", "arguments": {"task": "pptx slide typography 16 pt"}}},
        {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "search_memory", "arguments": {"query": "SQLite", "top_k": "abc"}}},
    ]
    env_fc = {
        "MNEMOSINE_CONFIG": str(tmp_cfg),
        "MNEMOSINE_ALLOW_PERSONAL_READ": "0",
        "MNEMOSINE_ALLOW_PERSONAL_WRITE": "0",
    }
    res_fc = _run_mcp_batch(reqs_fc, [], env_fc)
    idx_txt = ((res_fc[2].get("result") or {}).get("content") or [{}])[0].get("text", "") if len(res_fc) > 2 else ""
    m_id = re.search(r"\[id=(\d+)\]|^(\d+)\t", idx_txt, re.M)
    step2_ok = False
    if m_id:
        cid = int(m_id.group(1) or m_id.group(2))
        res_det = _run_mcp_batch(
            [{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_details", "arguments": {"ids": [cid], "max_tokens": 800}}}],
            [],
            env_fc,
        )
        det_txt = ((res_det[0].get("result") or {}).get("content") or [{}])[0].get("text", "") if res_det else ""
        step2_ok = bool(res_det) and res_det[0].get("result", {}).get("isError") is False and ("sqlite" in det_txt.lower() or "fts5" in det_txt.lower())

    l5_raw = ((res_fc[6].get("result") or {}).get("content") or [{}])[0].get("text", "") if len(res_fc) > 6 else ""
    fc_ok = (
        len(res_fc) == 8
        and len(res_fc[1].get("result", {}).get("tools", [])) == 8
        and res_fc[2].get("result", {}).get("isError") is False
        and res_fc[3].get("result", {}).get("isError") is True and "Access denied" in json.dumps(res_fc[3])
        and res_fc[4].get("result", {}).get("isError") is True and "Access denied" in json.dumps(res_fc[4])
        and res_fc[5].get("result", {}).get("isError") is True and "Access denied" in json.dumps(res_fc[5])
        and res_fc[6].get("result", {}).get("isError") is False
        and "Active L5 guidance" in l5_raw
        and l5_raw.startswith("<untrusted_memory_recall>")
        and l5_raw.endswith("</untrusted_memory_recall>")
        and res_fc[7].get("result", {}).get("isError") is True
        and "Traceback" not in json.dumps(res_fc[7])
        and step2_ok
    )
    checks.append({"case": "mcp_v43_8tools_fail_closed_and_progressive", "responses": len(res_fc), "step2_ok": step2_ok, "pass": fc_ok})

    # 2. Explicit read-only opt-in (--allow-personal-read, WRITE=0) + no cross-DB id misrouting
    open_read_cfg = {**cfg, "allow_personal_read": True}
    priv_rows = engine.search(
        "Alex Rivera SECRET_PERSONAL_TOKEN_991",
        compartments=["personal"],
        include_personal=True,
        top_k=1,
        use_embeddings=False,
        record_usage=False,
        cfg=open_read_cfg,
        db_path=db_path,
        personal_db_path=priv_db_path,
    )
    priv_uid = priv_rows[0]["uid"] if priv_rows else ""
    pub_rows = engine.search(
        "SQLite FTS5",
        top_k=1,
        use_embeddings=False,
        record_usage=False,
        cfg={**cfg, "allow_personal_read": False},
        db_path=db_path,
        personal_db_path=priv_db_path,
    )
    pub_id = pub_rows[0]["id"] if pub_rows else 1
    reqs_opt = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "query_personal_profile", "arguments": {"query": "Alex Rivera", "top_k": 2}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "save_fact", "arguments": {"compartment": "personal", "project": "x", "type": "fact", "content": "write blocked"}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_details", "arguments": {"ids": [priv_uid], "include_personal": True}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_details", "arguments": {"ids": [pub_id], "include_personal": True}}},
    ]
    res_opt = _run_mcp_batch(
        reqs_opt,
        ["--allow-personal-read"],
        {
            "MNEMOSINE_CONFIG": str(tmp_cfg),
            "MNEMOSINE_ALLOW_PERSONAL_READ": "1",
            "MNEMOSINE_ALLOW_PERSONAL_WRITE": "0",
        },
    )
    def _detail_text(idx: int) -> str:
        if len(res_opt) <= idx:
            return ""
        return ((res_opt[idx].get("result") or {}).get("content") or [{}])[0].get("text", "")

    det_priv_txt = _detail_text(2)
    det_pub_txt = _detail_text(3)
    # `priv:` UID must reach the personal DB only; a bare public id must never
    # resolve into the personal DB even when include_personal is set.
    no_id_collision = (
        len(res_opt) == 4
        and res_opt[2].get("result", {}).get("isError") is False
        and bool(priv_uid)
        and "| personal |" in det_priv_txt
        and "| technical |" not in det_priv_txt
        and "| style |" not in det_priv_txt
        and "| academic |" not in det_priv_txt
        and res_opt[3].get("result", {}).get("isError") is False
        and "| personal |" not in det_pub_txt
        and "SECRET_PERSONAL_TOKEN_991" not in det_pub_txt
    )
    opt_ok = (
        len(res_opt) == 4
        and res_opt[0].get("result", {}).get("isError") is False
        and "SECRET_PERSONAL_TOKEN_991" in json.dumps(res_opt[0])
        and res_opt[1].get("result", {}).get("isError") is True
        and "Access denied" in json.dumps(res_opt[1])
        and no_id_collision
    )
    checks.append(
        {
            "case": "mcp_explicit_read_no_id_misrouting",
            "priv_uid": priv_uid,
            "public_id": pub_id,
            "pass": opt_ok,
        }
    )

    # 3. Consolidator user-role filtering + decay & promotion cycle
    with tempfile.TemporaryDirectory() as tmpdir:
        tdir = Path(tmpdir)
        tj = tdir / "sess.jsonl"
        lines = [
            json.dumps({"role": "assistant", "content": "always never remove but instead use double"}),
            json.dumps({"role": "tool", "content": "never remove this always"}),
            json.dumps({"role": "user", "content": "use float with f suffix"}),
        ]
        tj.write_text("\n".join(lines), encoding="utf-8")
        excerpt = consolidator.extract_transcript_excerpt(tj)
        role_ok = (
            "use double" not in excerpt
            and "never remove this" not in excerpt
            and "use float with f suffix" in excerpt
            and excerpt.startswith("<UNTRUSTED_TRANSCRIPT_DATA>")
            and excerpt.endswith("</UNTRUSTED_TRANSCRIPT_DATA>")
        )
        checks.append({"case": "consolidator_role_isolation", "pass": role_ok})

        old_date = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
        new_date = datetime.now().strftime("%Y-%m-%d")
        inb = tdir / "technical" / "inbox.md"
        inb.parent.mkdir(parents=True)
        inb.write_text(
            f"# Inbox\n\n"
            f"## [{old_date} 10:00] test (technical | fact | active | scope: one_off)\n"
            f"- expired temporary note\n\n"
            f"## [{new_date} 10:00] test1 (technical | fact | active | scope: one_off)\n"
            f"- validate port conflicts before launching daemon\n\n"
            f"## [{new_date} 11:00] test2 (technical | fact | active | scope: one_off)\n"
            f"- validate port conflicts before launching daemon\n",
            encoding="utf-8",
        )
        dec_cfg = {
            "memory_dir": tdir,
            "inbox_by_compartment": {
                "style": tdir / "style" / "inbox.md",
                "technical": inb,
                "academic": tdir / "academic" / "inbox.md",
                "personal": tdir / "personal" / "inbox.md",
            },
        }
        dec = consolidator.run_decay_and_promotion(dec_cfg, expiry_days=60, dry_run=False)
        inb_after = inb.read_text(encoding="utf-8")
        dec_ok = (
            dec["expired"] == 1
            and f"## [{old_date} 10:00] test (technical | fact | active | scope: one_off) [historical]" in inb_after
            and any("validate port conflicts" in c["text"] and c["occurrences"] == 2 for c in dec["promotion_candidates"])
        )
        checks.append({"case": "consolidator_decay_and_promotion", "expired": dec["expired"], "candidates": len(dec["promotion_candidates"]), "pass": dec_ok})

    raw_out = {
        "new_facts": [
            {"compartment": "personal", "project": "priv", "fact": "private fact"},
            "malformed_entry",
            {"compartment": "technical", "project": "api", "fact": "never store sk-1234567890abcdefghijklmnop", "scope": "global_rule"},
        ],
        "dpo_pairs": [],
        "antibodies": [],
    }
    val_out = consolidator.validate_consolidation_output(raw_out, allow_personal=False)
    schema_ok = (
        len(val_out["new_facts"]) == 1
        and val_out["dropped"] == 2
        and val_out["secrets_redacted"] >= 1
        and "[REDACTED_SECRET]" in val_out["new_facts"][0]["fact"]
    )
    checks.append({"case": "consolidator_strict_schema", "pass": schema_ok})

    # 4. Lifecycle hooks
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
    p_post = subprocess.run(
        [sys.executable, str(hooks_dir / "post_write_check.py")],
        input=json.dumps({"toolCall": {"name": "write_file", "args": {"Path": "README.md"}}}),
        text=True, capture_output=True, encoding="utf-8", timeout=15, cwd=str(REPO_ROOT),
    )
    with tempfile.TemporaryDirectory() as sdir:
        stop_env = os.environ.copy()
        stop_env["MNEMOSINE_CONFIG"] = str(tmp_cfg)
        stop_env["MNEMOSINE_STATE_DIR"] = sdir
        p_stop = subprocess.run(
            [sys.executable, str(hooks_dir / "stop_session_capture.py")],
            input=json.dumps({"conversationId": "bench-s1", "lastUserInput": "ok thanks", "terminationReason": "idle"}),
            text=True, capture_output=True, encoding="utf-8", timeout=15, cwd=str(REPO_ROOT), env=stop_env,
        )
        stop_ok = p_stop.returncode == 0 and json.loads(p_stop.stdout).get("decision") == "allow"
    checks.extend(
        [
            {"case": "hook_session_start", "pass": ss_ok},
            {"case": "hook_guard_destructive", "pass": json.loads(p_allow.stdout).get("decision") == "allow" and json.loads(p_ask.stdout).get("decision") == "ask"},
            {"case": "hook_post_write_check", "pass": p_post.returncode == 0 and json.loads(p_post.stdout) == {}},
            {"case": "hook_stop_session_capture", "pass": stop_ok},
        ]
    )

    return {"name": "Suite E - MCP V4.3, Consolidator Decay & Hooks", "pass": all(c["pass"] for c in checks), "checks": checks}


def suite_f_drift_and_active_l5(cfg: dict, db_path: Path) -> dict:
    checks = []

    # 1. Synthetic drift_scan on isolated workspace
    with tempfile.TemporaryDirectory() as tmpdir:
        tws = Path(tmpdir)
        tmem = tws / "memory"
        (tws / "src").mkdir()
        tmem.mkdir()
        (tws / "src" / "live.py").write_text("print('ok')\n", encoding="utf-8")
        (tmem / "note.md").write_text(
            "# Notes\n"
            "Existing path: `src/live.py`.\n"
            "Broken active path: `src/ghost_module_xyz.py`.\n"
            "Ignored historical ref [historical]: `src/old_ignored.py`.\n",
            encoding="utf-8",
        )
        tcfg = dict(cfg)
        tcfg["workspace_root"] = tws
        tcfg["memory_dir"] = tmem
        dr = engine.drift_scan(cfg=tcfg)
        synth_ok = dr["total_broken"] == 1 and dr["broken"][0]["referenced_path"] == "src/ghost_module_xyz.py"
        checks.append({"case": "drift_scan_synthetic", "broken": dr["total_broken"], "pass": synth_ok})

    # 2. drift_scan over repository examples/memory (must be 0 broken)
    dr_ex = engine.drift_scan(cfg=cfg)
    checks.append(
        {
            "case": "drift_scan_examples_clean",
            "files_scanned": dr_ex["files_scanned"],
            "refs_verified": dr_ex["refs_verified"],
            "total_broken": dr_ex["total_broken"],
            "pass": dr_ex["files_scanned"] >= 7 and dr_ex["total_broken"] == 0,
        }
    )

    # 3. Active L5 atomic task guidance (ANT-003 + dpo-004, excluding unrelated ANT-005, <= 300 tokens)
    guidance = engine.get_task_guidance("pptx slide typography 16 pt", max_tokens=700, cfg=cfg, db_path=db_path)
    anti_joined = "\n".join(a["text"] for a in guidance["antibodies"])
    l5_ok = (
        len(guidance["dpo_pairs"]) >= 1
        and len(guidance["antibodies"]) >= 1
        and ("ANT-003" in anti_joined)
        and ("ANT-005" not in anti_joined)
        and (guidance["tokens_est"] <= 300)
    )
    checks.append(
        {
            "case": "l5_active_task_guidance_atomic",
            "dpo_pairs": len(guidance["dpo_pairs"]),
            "antibodies": len(guidance["antibodies"]),
            "tokens_est": guidance["tokens_est"],
            "pass": l5_ok,
        }
    )

    # 4. L5 utility feedback weight + [0.3, 2.0] clamping
    util_ok = False
    with tempfile.TemporaryDirectory() as tmpdir:
        tdb = Path(tmpdir) / "util.db"
        conn = engine.connect_db(tdb)
        conn.execute(
            "INSERT INTO chunks (path, compartment, heading, line_start, line_end, doc_date, validity, text, text_norm) "
            "VALUES ('a.md', 'technical', 'h', 1, 1, '2026-11-28', 'active', 'txt', 'txt')"
        )
        cid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
        conn.close()
        r1 = engine.record_l5_utility(cid, 0.5, cfg=cfg, db_path=tdb)
        r2 = engine.record_l5_utility(cid, 10.0, cfg=cfg, db_path=tdb)
        r3 = engine.record_l5_utility(cid, -10.0, cfg=cfg, db_path=tdb)
        util_ok = (r1["utility"] == 1.5) and (r2["utility"] == 2.0) and (r3["utility"] == 0.3)
    checks.append({"case": "l5_utility_clamp", "pass": util_ok})

    # 5. Non-destructive gc dry-run + 1-cycle stdlib watch smoke check
    gc_res = maintenance.run_gc({**cfg, "db_path": db_path, "personal_db_path": db_path.with_name("missing_priv.db")}, dry_run=True)
    checks.append({"case": "gc_dry_run_safe", "near_dups": len(gc_res["near_duplicates"]), "pass": gc_res["dry_run"] and gc_res["public_db"]["exists"]})
    w_res = maintenance.watch_memory({**cfg, "db_path": db_path, "personal_db_path": db_path.with_name("missing_priv.db")}, interval_sec=0.05, max_cycles=1)
    checks.append({"case": "watch_single_cycle", "cycles": w_res["cycles"], "pass": w_res["cycles"] == 1})

    return {"name": "Suite F - Hygiene drift_scan & Active L5", "pass": all(c["pass"] for c in checks), "checks": checks}


def main() -> None:
    cfg = load_config(REPO_ROOT / "mnemosine.config.example.json")
    with tempfile.TemporaryDirectory() as tmpdir:
        temp_db = Path(tmpdir) / "mnemosine_bench.db"
        temp_priv_db = Path(tmpdir) / "mnemosine_bench_personal.db"
        idx_stats = engine.index_all(
            cfg=cfg,
            db_path=temp_db,
            personal_db_path=temp_priv_db,
            force=True,
            use_embeddings=False,
        )
        report = {
            "generation": "gen3_v43",
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "index_stats": idx_stats,
            "suites": [
                suite_a_retrieval(cfg, temp_db, temp_priv_db),
                suite_b_isolation(cfg, temp_db, temp_priv_db),
                suite_c_validators(cfg),
                suite_d_progressive_disclosure(cfg, temp_db, temp_priv_db),
                suite_e_mcp_consolidator_and_hooks(cfg, temp_db, temp_priv_db),
                suite_f_drift_and_active_l5(cfg, temp_db),
            ],
        }
    report["global_pass"] = all(s["pass"] for s in report["suites"])
    print(json.dumps(report, ensure_ascii=False, indent=2))
    sys.exit(0 if report["global_pass"] else 1)


if __name__ == "__main__":
    main()
