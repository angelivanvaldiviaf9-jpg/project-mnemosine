"""
Project Mnemosine - Hybrid Compartmentalized Memory Engine (Layer 2)
--------------------------------------------------------------------
Lossless Markdown/JSONL indexer using SQLite WAL + FTS5 + optional local
embeddings (Ollama), enforcing strict isolation of the `personal` compartment.
"""

import argparse
import hashlib
import json
import math
import re
import sqlite3
import sys
import unicodedata
import urllib.error
import urllib.request
from array import array
from datetime import datetime
from pathlib import Path

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SRC_DIR = Path(__file__).resolve().parents[1]
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from mnemosine.config import load_config

COMPARTMENTS_PUBLIC = ("style", "technical", "academic")
COMPARTMENTS_ALL = ("style", "technical", "academic", "personal")

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "is",
    "it", "of", "on", "or", "that", "the", "this", "to", "with",
    "al", "con", "de", "del", "el", "en", "es", "la", "las", "lo", "los", "para",
    "por", "que", "se", "sin", "su", "un", "una", "y",
}


def normalize_text(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text or "")
    stripped = "".join(c for c in nfkd if not unicodedata.combining(c))
    return stripped.lower()


def classify_compartment(rel_to_memory: str, cfg: dict) -> str | None:
    p = rel_to_memory.replace("\\", "/").lower()
    if p.endswith((".db", ".db-wal", ".db-shm", ".docx", ".pdf", ".pyc", ".png", ".jpg", ".html", ".log")):
        return None
    if any(part in p for part in ("backups/", "trash/", "benchmarks_out/", "consolidator_state.json")):
        return None

    comp_map = cfg.get("compartments") or {}
    for comp_name in ("personal", "style", "academic", "technical"):
        patterns = comp_map.get(comp_name, [])
        if any(str(pat).lower() in p for pat in patterns):
            return comp_name
    return "technical"


def connect_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY,
            compartment TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            mtime REAL NOT NULL,
            doc_date TEXT NOT NULL,
            validity TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT NOT NULL,
            compartment TEXT NOT NULL,
            heading TEXT NOT NULL,
            line_start INTEGER NOT NULL,
            line_end INTEGER NOT NULL,
            doc_date TEXT NOT NULL,
            validity TEXT NOT NULL,
            text TEXT NOT NULL,
            text_norm TEXT NOT NULL,
            embedding BLOB
        );
        CREATE INDEX IF NOT EXISTS idx_chunks_comp ON chunks(compartment);
        CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(path);
        CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
            text_norm,
            heading,
            content='chunks',
            content_rowid='id'
        );
        CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
            INSERT INTO chunks_fts(rowid, text_norm, heading)
            VALUES (new.id, new.text_norm, new.heading);
        END;
        CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
            INSERT INTO chunks_fts(chunks_fts, rowid, text_norm, heading)
            VALUES ('delete', old.id, old.text_norm, old.heading);
        END;
        CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE ON chunks BEGIN
            INSERT INTO chunks_fts(chunks_fts, rowid, text_norm, heading)
            VALUES ('delete', old.id, old.text_norm, old.heading);
            INSERT INTO chunks_fts(rowid, text_norm, heading)
            VALUES (new.id, new.text_norm, new.heading);
        END;
        """
    )
    conn.commit()
    return conn


def _l2_normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 1e-12:
        return vec
    return [x / norm for x in vec]


def _pack_vec(vec: list[float]) -> bytes:
    return array("f", _l2_normalize(vec)).tobytes()


def _unpack_vec(blob: bytes) -> array:
    arr = array("f")
    arr.frombytes(blob)
    return arr


def _cosine_dot(a: list[float], b_blob: bytes) -> float:
    b = _unpack_vec(b_blob)
    if len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


def get_embeddings(texts: list[str], cfg: dict) -> list[list[float] | None]:
    if not texts:
        return []
    ollama_url = cfg["ollama_url"]
    model = cfg["embed_model"]
    results: list[list[float] | None] = []
    batch_size = 16
    for i in range(0, len(texts), batch_size):
        batch = [t[:3500] for t in texts[i : i + batch_size]]
        payload = json.dumps({"model": model, "input": batch}).encode("utf-8")
        req = urllib.request.Request(
            f"{ollama_url}/api/embed",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                embs = data.get("embeddings", [])
                if len(embs) == len(batch):
                    results.extend(embs)
                else:
                    results.extend([None] * len(batch))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                for item in batch:
                    try:
                        p2 = json.dumps({"model": model, "prompt": item}).encode("utf-8")
                        r2 = urllib.request.Request(
                            f"{ollama_url}/api/embeddings",
                            data=p2,
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        with urllib.request.urlopen(r2, timeout=30) as resp2:
                            d2 = json.loads(resp2.read().decode("utf-8"))
                            results.append(d2.get("embedding"))
                    except Exception:
                        results.append(None)
            else:
                sys.stderr.write(f"[mnemosine] Embedding HTTP warning: {e}\n")
                results.extend([None] * len(batch))
        except Exception as e:
            sys.stderr.write(f"[mnemosine] Ollama offline/unavailable ({e}); falling back to FTS5.\n")
            results.extend([None] * len(batch))
    return results


def _extract_doc_date(rel_path: str, content: str) -> str:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", rel_path)
    if m:
        return m.group(1)
    m2 = re.search(r"(\d{4}-\d{2}-\d{2})", content[:600])
    return m2.group(1) if m2 else ""


def _split_long_section(text: str, max_chars: int = 900, overlap: int = 120) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paragraphs) <= 1:
        parts = []
        idx = 0
        step = max(200, max_chars - overlap)
        while idx < len(text):
            parts.append(text[idx : idx + max_chars].strip())
            if idx + max_chars >= len(text):
                break
            idx += step
        return parts

    parts = []
    cur = ""
    for p in paragraphs:
        if not cur:
            cur = p
        elif len(cur) + 2 + len(p) <= max_chars:
            cur = f"{cur}\n\n{p}"
        else:
            parts.append(cur)
            tail = cur[-overlap:].strip() if len(cur) > overlap else ""
            cur = f"{tail}\n\n{p}".strip() if tail else p
    if cur:
        parts.append(cur)
    return parts


def chunk_markdown(rel_path: str, content: str, doc_date: str) -> list[dict]:
    lines = content.splitlines()
    sections = []
    stack: dict[int, str] = {}
    cur_heading = Path(rel_path).stem
    cur_start = 1
    buf: list[str] = []

    def flush(end_line: int) -> None:
        body = "\n".join(buf).strip()
        if body:
            sections.append((cur_heading, cur_start, end_line, body))

    for num, line in enumerate(lines, start=1):
        m = re.match(r"^(#{1,3})\s+(.+?)\s*$", line)
        if m:
            flush(num - 1)
            level = len(m.group(1))
            stack[level] = m.group(2).strip()
            for k in list(stack.keys()):
                if k > level:
                    del stack[k]
            cur_heading = " > ".join(stack[k] for k in sorted(stack.keys()))
            cur_start = num
            buf = [line]
        else:
            buf.append(line)
    flush(len(lines))

    if not sections and content.strip():
        sections.append((Path(rel_path).stem, 1, len(lines), content.strip()))

    chunks = []
    for heading, l_start, l_end, body in sections:
        for part in _split_long_section(body):
            norm = normalize_text(part)
            validity = "historical" if "[historical" in norm or "[superseded" in norm else "active"
            chunks.append(
                {
                    "heading": heading,
                    "line_start": l_start,
                    "line_end": l_end,
                    "doc_date": doc_date,
                    "validity": validity,
                    "text": part,
                    "text_norm": norm,
                }
            )
    return chunks


def chunk_jsonl(content: str) -> list[dict]:
    chunks = []
    for num, raw in enumerate(content.splitlines(), start=1):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        cat = str(obj.get("category", "style")).lower()
        comp = cat if cat in COMPARTMENTS_PUBLIC else "style"
        prompt = obj.get("prompt", "")
        rejected = obj.get("rejected", "")
        chosen = obj.get("chosen", "")
        gen = obj.get("generation", "gen1")
        date = obj.get("date", "")
        text = f"[{gen} | {cat}] Prompt: {prompt}\nREJECTED: {rejected}\nAPPROVED: {chosen}"
        chunks.append(
            {
                "compartment_override": comp,
                "heading": f"DPO [{cat}] {prompt[:70]}",
                "line_start": num,
                "line_end": num,
                "doc_date": date,
                "validity": "active",
                "text": text,
                "text_norm": normalize_text(text),
            }
        )
    return chunks


def list_source_files(cfg: dict) -> list[tuple[Path, str, str]]:
    mem_dir: Path = cfg["memory_dir"]
    ws_root: Path = cfg["workspace_root"]
    candidates: list[tuple[Path, str, str]] = []
    if not mem_dir.exists():
        return candidates
    for fp in sorted(mem_dir.rglob("*")):
        if not fp.is_file() or fp.suffix.lower() not in (".md", ".jsonl", ".txt"):
            continue
        rel_mem = fp.relative_to(mem_dir).as_posix()
        comp = classify_compartment(rel_mem, cfg)
        if comp is None:
            continue
        rel_ws = fp.relative_to(ws_root).as_posix()
        candidates.append((fp, rel_ws, comp))
    return candidates


def index_file(conn: sqlite3.Connection, fp: Path, rel: str, default_comp: str, cfg: dict, force: bool = False) -> tuple[bool, int]:
    content = fp.read_text(encoding="utf-8", errors="replace")
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    mtime = fp.stat().st_mtime

    row = conn.execute("SELECT sha256 FROM files WHERE path = ?", (rel,)).fetchone()
    if row and row["sha256"] == sha and not force:
        return False, 0

    doc_date = _extract_doc_date(rel, content)
    new_chunks = chunk_jsonl(content) if fp.suffix.lower() == ".jsonl" else chunk_markdown(rel, content, doc_date)
    embs = get_embeddings([f"{c['heading']}\n{c['text']}" for c in new_chunks], cfg)

    conn.execute("DELETE FROM chunks WHERE path = ?", (rel,))
    conn.execute("DELETE FROM files WHERE path = ?", (rel,))
    conn.execute(
        "INSERT INTO files (path, compartment, sha256, mtime, doc_date, validity) VALUES (?, ?, ?, ?, ?, ?)",
        (rel, default_comp, sha, mtime, doc_date, "active"),
    )

    for c, emb in zip(new_chunks, embs):
        comp_final = c.get("compartment_override", default_comp)
        blob = _pack_vec(emb) if emb else None
        conn.execute(
            """
            INSERT INTO chunks (path, compartment, heading, line_start, line_end, doc_date, validity, text, text_norm, embedding)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rel,
                comp_final,
                c["heading"],
                c["line_start"],
                c["line_end"],
                c["doc_date"],
                c["validity"],
                c["text"],
                c["text_norm"],
                blob,
            ),
        )
    conn.commit()
    return True, len(new_chunks)


def index_all(cfg: dict | None = None, db_path: Path | None = None, force: bool = False) -> dict:
    cfg = cfg or load_config()
    target_db = db_path or cfg["db_path"]
    conn = connect_db(target_db)
    candidates = list_source_files(cfg)
    active_paths = {rel for _, rel, _ in candidates}

    existing = {r["path"] for r in conn.execute("SELECT path FROM files").fetchall()}
    removed = existing - active_paths
    for r_del in removed:
        conn.execute("DELETE FROM chunks WHERE path = ?", (r_del,))
        conn.execute("DELETE FROM files WHERE path = ?", (r_del,))
    if removed:
        conn.commit()

    updated = 0
    skipped = 0
    chunks_created = 0
    for fp, rel, comp in candidates:
        changed, n = index_file(conn, fp, rel, comp, cfg, force=force)
        if changed:
            updated += 1
            chunks_created += n
        else:
            skipped += 1

    res = get_stats(cfg=cfg, db_path=target_db, conn=conn)
    res["updated"] = updated
    res["unchanged"] = skipped
    res["chunks_new"] = chunks_created
    res["removed"] = len(removed)
    conn.close()
    return res


def _tokenize_query(query: str) -> list[str]:
    norm = normalize_text(query)
    raw = re.findall(r"[a-z0-9_]{2,}", norm)
    tokens = [t for t in raw if t not in STOPWORDS] or raw
    seen = set()
    out = []
    for t in tokens:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out[:14]


def search(
    query: str,
    compartments: list[str] | None = None,
    include_personal: bool = False,
    top_k: int = 5,
    use_embeddings: bool = True,
    cfg: dict | None = None,
    db_path: Path | None = None,
) -> list[dict]:
    cfg = cfg or load_config()
    target_db = db_path or cfg["db_path"]
    if not target_db.exists():
        index_all(cfg=cfg, db_path=target_db)

    if compartments:
        allowed = [c for c in compartments if c in COMPARTMENTS_ALL]
    else:
        allowed = list(COMPARTMENTS_ALL if include_personal else COMPARTMENTS_PUBLIC)

    # Hard compartment isolation: never allow `personal` unless explicitly requested
    if not include_personal:
        allowed = [c for c in allowed if c != "personal"]
    if not allowed:
        return []

    conn = connect_db(target_db)
    placeholders = ",".join("?" for _ in allowed)
    tokens = _tokenize_query(query)

    bm25_scores: dict[int, float] = {}
    if tokens:
        fts_expr = " OR ".join(f'"{t}"' for t in tokens)
        try:
            sql_fts = f"""
                SELECT c.id, bm25(chunks_fts) AS bscore
                FROM chunks_fts
                JOIN chunks c ON chunks_fts.rowid = c.id
                WHERE chunks_fts MATCH ? AND c.compartment IN ({placeholders})
                ORDER BY bscore ASC
                LIMIT 60
            """
            for r in conn.execute(sql_fts, [fts_expr, *allowed]).fetchall():
                bm25_scores[r["id"]] = max(0.0, -float(r["bscore"]))
        except sqlite3.OperationalError as e:
            sys.stderr.write(f"[mnemosine] FTS warning: {e}\n")

    max_bm25 = max(bm25_scores.values()) if bm25_scores else 1.0
    if max_bm25 <= 1e-9:
        max_bm25 = 1.0

    q_vec = None
    if use_embeddings:
        q_embs = get_embeddings([query], cfg)
        if q_embs and q_embs[0]:
            q_vec = _l2_normalize(q_embs[0])

    rows = conn.execute(
        f"SELECT id, path, compartment, heading, line_start, line_end, doc_date, validity, text, embedding FROM chunks WHERE compartment IN ({placeholders})",
        allowed,
    ).fetchall()

    results = []
    tok_set = set(tokens)
    for r in rows:
        cid = r["id"]
        bm_norm = (bm25_scores.get(cid, 0.0) / max_bm25) if cid in bm25_scores else 0.0
        sem = 0.0
        if q_vec is not None and r["embedding"] is not None:
            sem = max(0.0, _cosine_dot(q_vec, r["embedding"]))

        head_norm = normalize_text(r["heading"] + " " + r["path"])
        header_hits = sum(1 for t in tok_set if t in head_norm)
        header_boost = min(0.15, 0.04 * header_hits)

        if q_vec is not None and r["embedding"] is not None:
            score = 0.55 * sem + 0.35 * bm_norm + header_boost
        else:
            score = 0.85 * bm_norm + header_boost

        if score <= 0.01 and cid not in bm25_scores:
            continue

        results.append(
            {
                "id": cid,
                "path": r["path"],
                "compartment": r["compartment"],
                "heading": r["heading"],
                "lines": f"{r['line_start']}-{r['line_end']}",
                "doc_date": r["doc_date"],
                "validity": r["validity"],
                "score": round(score, 4),
                "semantic": round(sem, 4),
                "bm25": round(bm_norm, 4),
                "text": r["text"],
            }
        )

    conn.close()
    results.sort(key=lambda x: x["score"], reverse=True)
    return results[:top_k]


def save_fact(
    compartment: str,
    project: str,
    fact_type: str,
    content: str,
    validity: str = "active",
    cfg: dict | None = None,
    db_path: Path | None = None,
) -> dict:
    cfg = cfg or load_config()
    target_db = db_path or cfg["db_path"]
    comp = compartment if compartment in COMPARTMENTS_ALL else "technical"
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")

    if fact_type == "antibody":
        dest: Path = cfg["antibodies_path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            dest.write_text("# Antibodies Registry\n\n| ID | Area | Failure / Symptom | Verifiable Rule |\n|---|---|---|---|\n", encoding="utf-8")
        line = f"| ANT-{datetime.now().strftime('%m%d%H%M')} | {comp} | {project}: {content.strip()} | Registered automatically |\n"
        with dest.open("a", encoding="utf-8") as f:
            f.write(line)
    else:
        dest = cfg["inbox_path"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            dest.write_text("# Staging Inbox\n> Observations awaiting review before promotion.\n\n", encoding="utf-8")
        block = f"## [{ts}] {project} ({comp} | {fact_type} | {validity})\n- {content.strip()}\n\n"
        with dest.open("a", encoding="utf-8") as f:
            f.write(block)

    conn = connect_db(target_db)
    rel_ws = dest.relative_to(cfg["workspace_root"]).as_posix()
    rel_mem = dest.relative_to(cfg["memory_dir"]).as_posix() if dest.is_relative_to(cfg["memory_dir"]) else rel_ws
    comp_real = classify_compartment(rel_mem, cfg) or "technical"
    _, n = index_file(conn, dest, rel_ws, comp_real, cfg, force=True)
    conn.close()
    return {"saved_to": rel_ws, "chunks_reindexed": n, "compartment": comp_real}


def log_dpo_pair(
    prompt: str,
    rejected: str,
    chosen: str,
    category: str = "style",
    generation: str = "gen1",
    cfg: dict | None = None,
    db_path: Path | None = None,
) -> dict:
    cfg = cfg or load_config()
    target_db = db_path or cfg["db_path"]
    dest: Path = cfg["dpo_dataset_path"]
    dest.parent.mkdir(parents=True, exist_ok=True)
    idx = 1
    if dest.exists():
        idx = sum(1 for l in dest.read_text(encoding="utf-8").splitlines() if l.strip()) + 1
    obj = {
        "id": f"dpo-{idx:03d}",
        "generation": generation,
        "date": datetime.now().strftime("%Y-%m-%d"),
        "category": category,
        "prompt": prompt.strip(),
        "rejected": rejected.strip(),
        "chosen": chosen.strip(),
    }
    with dest.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False) + "\n")

    conn = connect_db(target_db)
    rel_ws = dest.relative_to(cfg["workspace_root"]).as_posix()
    _, n = index_file(conn, dest, rel_ws, "technical", cfg, force=True)
    conn.close()
    return {"id": obj["id"], "saved_to": rel_ws, "chunks_reindexed": n}


def get_stats(cfg: dict | None = None, db_path: Path | None = None, conn: sqlite3.Connection | None = None) -> dict:
    cfg = cfg or load_config()
    target_db = db_path or cfg["db_path"]
    owned = conn is None
    if owned:
        conn = connect_db(target_db)
    by_comp = {}
    for row in conn.execute(
        "SELECT compartment, COUNT(*) AS n_chunks, SUM(CASE WHEN embedding IS NOT NULL THEN 1 ELSE 0 END) AS with_emb FROM chunks GROUP BY compartment"
    ).fetchall():
        by_comp[row["compartment"]] = {"chunks": row["n_chunks"], "with_embedding": row["with_emb"]}
    total_files = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    total_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    if owned:
        conn.close()
    return {
        "db_path": str(target_db),
        "total_files": total_files,
        "total_chunks": total_chunks,
        "compartments": by_comp,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Project Mnemosine - Hybrid Compartmentalized Memory CLI")
    parser.add_argument("--config", help="Path to mnemosine config JSON")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_idx = sub.add_parser("index", help="Index memory directory into SQLite FTS5 + embeddings")
    p_idx.add_argument("--force", action="store_true")

    p_sea = sub.add_parser("search", help="Search memory across allowed compartments")
    p_sea.add_argument("query", type=str)
    p_sea.add_argument("--compartments", nargs="*", default=None)
    p_sea.add_argument("--personal", action="store_true", help="Explicitly allow querying isolated personal compartment")
    p_sea.add_argument("--top-k", type=int, default=5)
    p_sea.add_argument("--json", action="store_true")

    sub.add_parser("stats", help="Show index statistics")

    p_sav = sub.add_parser("save", help="Save a fact or antibody and reindex")
    p_sav.add_argument("--compartment", default="technical")
    p_sav.add_argument("--project", required=True)
    p_sav.add_argument("--type", default="fact")
    p_sav.add_argument("--content", required=True)
    p_sav.add_argument("--validity", default="active")

    args = parser.parse_args()
    cfg = load_config(args.config)

    if args.cmd == "index":
        print(json.dumps(index_all(cfg=cfg, force=args.force), ensure_ascii=False, indent=2))
    elif args.cmd == "stats":
        print(json.dumps(get_stats(cfg=cfg), ensure_ascii=False, indent=2))
    elif args.cmd == "search":
        res = search(args.query, compartments=args.compartments, include_personal=args.personal, top_k=args.top_k, cfg=cfg)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            for i, r in enumerate(res, 1):
                print(f"[{i}] ({r['compartment']} | score={r['score']} | {r['path']}:{r['lines']}) {r['heading']}")
                print(r["text"][:400] + ("..." if len(r["text"]) > 400 else ""))
                print("-" * 60)
    elif args.cmd == "save":
        res = save_fact(args.compartment, args.project, args.type, args.content, validity=args.validity, cfg=cfg)
        print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
