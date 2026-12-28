"""Non-destructive maintenance, garbage collection, watch polling, and health diagnostics."""

from datetime import datetime, timedelta
import json
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

from mnemosine import engine, fsio, security

_TOKEN_RE = re.compile(r"[a-z0-9_]{3,}")
_EPHEMERAL_STATE_FILES = frozenset({"l5_state.json", "mcp_telemetry.jsonl", "mcp_telemetry.jsonl.1", "sessions.jsonl", "runtime_meta.json"})


def _db_footprint_bytes(db_path: Path) -> int:
    total = 0
    for cand in (db_path, db_path.with_name(db_path.name + "-wal")):
        try:
            if cand.exists():
                total += cand.stat().st_size
        except OSError:
            pass
    return total


def _compact_one_db(db_path: Path, *, dry_run: bool) -> dict:
    if not db_path.exists():
        return {"path": str(db_path), "exists": False, "bytes_before": 0, "bytes_after": 0, "bytes_saved": 0, "compacted": False}
    before = _db_footprint_bytes(db_path)
    if dry_run:
        return {"path": str(db_path), "exists": True, "bytes_before": before, "bytes_after": before, "bytes_saved": 0, "compacted": False}
    with fsio.file_lock(db_path, timeout=15.0):
        engine.invalidate_ro_pool(db_path)
        conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            has_fts = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_fts'").fetchone()
            if has_fts:
                conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('optimize')")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("VACUUM")
        finally:
            conn.close()
    after = _db_footprint_bytes(db_path)
    return {"path": str(db_path), "exists": True, "bytes_before": before, "bytes_after": after, "bytes_saved": max(0, before - after), "compacted": True}


def _find_near_duplicates(conn: sqlite3.Connection, threshold: float, max_pairs: int = 25) -> list[dict]:
    rows = conn.execute(
        """
        SELECT id, chunk_uid, path, compartment, heading, doc_date, text_norm, text
        FROM chunks
        WHERE compartment != 'personal' AND validity = 'active' AND LOWER(path) NOT LIKE '%inbox%'
        ORDER BY compartment, id ASC
        """
    ).fetchall()
    by_comp: dict[str, list[tuple]] = {}
    for r in rows:
        raw_norm = str(r["text_norm"] or "") or security.normalize_text(str(r["text"] or ""))
        toks = frozenset(t for t in _TOKEN_RE.findall(raw_norm) if t not in engine.STOPWORDS)
        if len(toks) < 20:
            continue
        by_comp.setdefault(str(r["compartment"]), []).append(
            (int(r["id"]), str(r["chunk_uid"] or ""), str(r["path"]), str(r["heading"] or ""), str(r["doc_date"] or ""), toks)
        )

    thr = max(0.05, min(1.0, float(threshold))) if float(threshold) > 0.0 else 0.0
    pairs: list[dict] = []
    for comp, items in by_comp.items():
        n_items = len(items)
        if n_items < 2:
            continue
        if thr == 0.0:
            for i in range(n_items):
                id_a, uid_a, path_a, head_a, date_a, tok_a = items[i]
                la = len(tok_a)
                for j in range(i + 1, n_items):
                    id_b, uid_b, path_b, head_b, date_b, tok_b = items[j]
                    if path_a == path_b and head_a == head_b:
                        continue
                    inter = len(tok_a & tok_b)
                    union = la + len(tok_b) - inter
                    sim = (inter / union) if union else 0.0
                    older_uid = uid_a if (date_a, id_a) <= (date_b, id_b) else uid_b
                    newer_uid = uid_b if older_uid == uid_a else uid_a
                    pairs.append({
                        "compartment": comp,
                        "similarity": round(sim, 3),
                        "older_uid": older_uid,
                        "newer_uid": newer_uid,
                        "paths": [path_a, path_b],
                        "suggestion": f"supersedes: {older_uid}" if older_uid else f"id:{id_a}",
                    })
                    if len(pairs) >= max_pairs:
                        return pairs
            continue

        # Exact Jaccard prefix-filtering over rare tokens (zero false negatives).
        df: dict[str, int] = {}
        for item in items:
            for tok in item[5]:
                df[tok] = df.get(tok, 0) + 1

        prefixes: list[list[str]] = []
        postings: dict[str, list[int]] = {}
        for idx, item in enumerate(items):
            toks = item[5]
            ordered = sorted(toks, key=lambda t: (df[t], t))
            p_len = max(1, len(toks) - math.ceil(thr * len(toks)) + 1)
            pref = ordered[:p_len]
            prefixes.append(pref)
            for tok in pref:
                postings.setdefault(tok, []).append(idx)

        for i in range(n_items):
            cands: set[int] = set()
            for tok in prefixes[i]:
                for j in postings[tok]:
                    if j > i:
                        cands.add(j)
            if not cands:
                continue
            id_a, uid_a, path_a, head_a, date_a, tok_a = items[i]
            la = len(tok_a)
            for j in sorted(cands):
                id_b, uid_b, path_b, head_b, date_b, tok_b = items[j]
                if path_a == path_b and head_a == head_b:
                    continue
                lb = len(tok_b)
                if min(la, lb) / max(la, lb) < thr:
                    continue
                inter = len(tok_a & tok_b)
                union = la + lb - inter
                sim = (inter / union) if union else 0.0
                if sim >= thr:
                    older_uid = uid_a if (date_a, id_a) <= (date_b, id_b) else uid_b
                    newer_uid = uid_b if older_uid == uid_a else uid_a
                    pairs.append({
                        "compartment": comp,
                        "similarity": round(sim, 3),
                        "older_uid": older_uid,
                        "newer_uid": newer_uid,
                        "paths": [path_a, path_b],
                        "suggestion": f"supersedes: {older_uid}" if older_uid else f"id:{id_a}",
                    })
                    if len(pairs) >= max_pairs:
                        return pairs
    return pairs


def _prune_orphan_runtime_dirs(cfg: dict, *, dry_run: bool) -> dict:
    tmp_root = Path(tempfile.gettempdir()).resolve()
    active_rt = engine.resolve_runtime_dir(cfg).resolve()
    roots = [tmp_root / "mnemosine_state"]
    if hasattr(os, "getuid"):
        roots.append(tmp_root / f"mnemosine_state_{os.getuid()}")
    found = 0
    pruned = 0
    skipped = 0
    for root in roots:
        if not root.exists() or not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if not child.is_dir() or security.is_link_or_junction(child):
                continue
            try:
                child_res = child.resolve()
                if not child_res.is_relative_to(root.resolve()) or child_res == active_rt:
                    skipped += 1
                    continue
            except OSError:
                skipped += 1
                continue
            meta_fp = child / "runtime_meta.json"
            queue_fp = child / "consolidation_queue.jsonl"
            has_active_queue = queue_fp.exists() and queue_fp.stat().st_size > 0
            is_orphan = False
            if meta_fp.exists() and not has_active_queue:
                try:
                    meta = json.loads(meta_fp.read_text(encoding="utf-8"))
                    db_str = str(meta.get("db_path") or "").strip()
                    if db_str and not Path(db_str).exists():
                        is_orphan = True
                except (OSError, json.JSONDecodeError):
                    is_orphan = False
            elif not meta_fp.exists() and not has_active_queue:
                entries = [p.name for p in child.iterdir() if not p.name.endswith(".lock")]
                if entries and all(name in _EPHEMERAL_STATE_FILES for name in entries):
                    is_orphan = True
                elif not entries:
                    is_orphan = True
            if not is_orphan:
                skipped += 1
                continue
            found += 1
            if not dry_run:
                shutil.rmtree(child, ignore_errors=True)
                if not child.exists():
                    pruned += 1
    return {"orphan_runtime_dirs_found": found, "orphan_runtime_dirs_pruned": pruned, "runtime_dirs_skipped": skipped}


def run_gc(
    cfg: dict,
    *,
    dry_run: bool = False,
    min_utility: float = 0.55,
    stale_days: int = 45,
    dedup_threshold: float = 0.82,
    prune_runtime_state: bool = False,
) -> dict:
    """Runs non-destructive GC: FTS5 optimize, VACUUM, low-utility L5 archival, dedup report, and temp pruning."""
    pub_db = Path(cfg["db_path"])
    priv_db = Path(cfg["personal_db_path"])
    anti_path = Path(cfg["antibodies_path"]).resolve()
    dpo_path = Path(cfg["dpo_dataset_path"]).resolve()
    anti_rel = engine._stored_rel_path(anti_path, cfg)
    dpo_rel = engine._stored_rel_path(dpo_path, cfg)

    archived: list[dict] = []
    near_dups: list[dict] = []
    if pub_db.exists():
        cutoff = (datetime.now().date() - timedelta(days=max(1, int(stale_days)))).isoformat()
        conn = engine.connect_db_readonly(pub_db) if dry_run else engine.connect_db(pub_db, timeout=15.0, verify=False)
        try:
            cand_rows = conn.execute(
                """
                SELECT id, chunk_uid, path, utility, access_count, last_accessed
                FROM chunks
                WHERE compartment != 'personal'
                  AND validity = 'active'
                  AND (path = ? OR path = ?)
                  AND COALESCE(utility, 1.0) <= ?
                  AND (COALESCE(access_count, 0) = 0 OR COALESCE(last_accessed, '') = '' OR last_accessed < ?)
                """,
                (anti_rel, dpo_rel, float(min_utility), cutoff),
            ).fetchall()
            archived = [
                {"id": int(r["id"]), "uid": str(r["chunk_uid"] or ""), "path": str(r["path"]), "utility": round(float(r["utility"] or 0.0), 3)}
                for r in cand_rows
            ]
            if archived and not dry_run:
                ids = [a["id"] for a in archived]
                ph = ",".join("?" for _ in ids)
                with engine.write_tx(conn):
                    conn.execute(
                        f"UPDATE chunks SET validity = 'historical', source = 'gc_archived' WHERE id IN ({ph})",
                        ids,
                    )
            near_dups = _find_near_duplicates(conn, float(dedup_threshold))
        finally:
            conn.close()

    pub_cmp = _compact_one_db(pub_db, dry_run=dry_run)
    priv_cmp = _compact_one_db(priv_db, dry_run=dry_run) if priv_db.exists() else {"path": str(priv_db), "exists": False, "bytes_before": 0, "bytes_after": 0, "bytes_saved": 0, "compacted": False}
    rt_info = _prune_orphan_runtime_dirs(cfg, dry_run=dry_run) if prune_runtime_state else {"orphan_runtime_dirs_found": 0, "orphan_runtime_dirs_pruned": 0, "runtime_dirs_skipped": 0}
    return {
        "dry_run": bool(dry_run),
        "public_db": pub_cmp,
        "personal_db": priv_cmp,
        "l5_archived_count": len(archived),
        "l5_archived": archived,
        "near_duplicates": near_dups,
        "runtime_state": rt_info,
    }


def watch_memory(
    cfg: dict,
    *,
    interval_sec: float = 2.0,
    max_cycles: int | None = None,
    include_personal: bool = False,
    on_sync=None,
) -> dict:
    """Zero-dependency polling watcher invoking incremental dirty-check on memory files."""
    if include_personal and not bool(cfg.get("allow_personal_read", False)):
        raise PermissionError("Personal compartment read is disabled; pass --allow-personal-read to watch personal DB.")
    pub_db = Path(cfg["db_path"])
    priv_db = Path(cfg["personal_db_path"])
    interval = max(0.05, float(interval_sec))
    t0 = time.perf_counter()
    cycles = pub_synced = pub_removed = priv_synced = priv_removed = 0
    try:
        while max_cycles is None or cycles < max_cycles:
            if Path(cfg["memory_dir"]).exists():
                if not pub_db.exists():
                    init_conn = engine.connect_db(pub_db)
                    init_conn.close()
                if include_personal and not priv_db.exists():
                    init_p = engine.connect_db(priv_db)
                    init_p.close()
            res_p = engine._sync_dirty_files_if_needed(pub_db, False, cfg, cooldown_sec=0.0)
            pub_synced += int(res_p.get("synced", 0))
            pub_removed += int(res_p.get("removed", 0))
            res_pr = {"synced": 0, "removed": 0}
            if include_personal and priv_db.exists():
                res_pr = engine._sync_dirty_files_if_needed(priv_db, True, cfg, cooldown_sec=0.0)
                priv_synced += int(res_pr.get("synced", 0))
                priv_removed += int(res_pr.get("removed", 0))
            cycles += 1
            if on_sync and (res_p.get("synced") or res_p.get("removed") or res_pr.get("synced") or res_pr.get("removed")):
                on_sync(cycles, {
                    "synced": int(res_p.get("synced", 0)),
                    "removed": int(res_p.get("removed", 0)),
                    "personal_synced": int(res_pr.get("synced", 0)),
                    "personal_removed": int(res_pr.get("removed", 0)),
                })
            if max_cycles is not None and cycles >= max_cycles:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        pass
    return {"cycles": cycles, "public_synced": pub_synced, "public_removed": pub_removed, "personal_synced": priv_synced, "personal_removed": priv_removed, "elapsed_sec": round(time.perf_counter() - t0, 3)}


def inspect_db_health(db_path: Path) -> dict:
    """Read-only integrity, size, compartment count, and FTS5 parity summary."""
    if not db_path.exists():
        return {"exists": False, "size_kb": 0.0, "ok": True, "quick_check": "missing", "fts_parity": True, "chunks": 0, "compartments": {}, "personal_chunks": 0}
    size_kb = round(db_path.stat().st_size / 1024.0, 1)
    try:
        conn = engine.connect_db_readonly(db_path)
    except FileNotFoundError:
        return {"exists": False, "size_kb": 0.0, "ok": True, "quick_check": "missing", "fts_parity": True, "chunks": 0, "compartments": {}, "personal_chunks": 0}
    try:
        qc_row = conn.execute("PRAGMA quick_check(1);").fetchone()
        qc = str(qc_row[0]) if qc_row else "unknown"
        chunk_cnt = int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
        has_ds = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_fts_docsize'").fetchone()
        fts_cnt = int(conn.execute("SELECT COUNT(*) FROM chunks_fts_docsize").fetchone()[0]) if has_ds else chunk_cnt
        by_comp = {str(r[0]): int(r[1]) for r in conn.execute("SELECT compartment, COUNT(*) FROM chunks GROUP BY compartment").fetchall()}
        pers_cnt = by_comp.get("personal", 0)
        ok = (qc.lower() == "ok") and (fts_cnt == chunk_cnt)
        return {"exists": True, "size_kb": size_kb, "ok": ok, "quick_check": qc, "fts_parity": (fts_cnt == chunk_cnt), "chunks": chunk_cnt, "fts_rows": fts_cnt, "compartments": by_comp, "personal_chunks": pers_cnt}
    except sqlite3.DatabaseError as exc:
        return {"exists": True, "size_kb": size_kb, "ok": False, "quick_check": str(exc), "fts_parity": False, "chunks": 0, "compartments": {}, "personal_chunks": 0}
    finally:
        conn.close()


def check_memory_symlinks(cfg: dict) -> dict:
    """Detects symlinks or NTFS junctions in public memory paths escaping memory_dir or targeting personal/."""
    mem_dir = Path(cfg["memory_dir"]).resolve()
    violations: list[str] = []

    def _inspect(item: Path, is_dir_entry: bool) -> None:
        try:
            target = item.resolve(strict=True)
        except OSError:
            violations.append(f"{item.name} broken symlink/junction")
            return
        if not target.is_relative_to(mem_dir):
            violations.append(f"{item.name} escapes memory_dir")
            return
        rel_t = target.relative_to(mem_dir).as_posix()
        if not rel_t or rel_t == ".":
            violations.append(f"{item.name} loops to memory_dir root")
            return
        probe = f"{rel_t}/_probe.md" if is_dir_entry else rel_t
        if security.is_personal_rel_path(probe, cfg):
            violations.append(f"{item.name} targets personal/")

    if mem_dir.exists():
        for root_str, dirnames, filenames in os.walk(mem_dir, topdown=True, followlinks=False):
            root_p = Path(root_str)
            kept: list[str] = []
            for d in sorted(dirnames):
                d_path = root_p / d
                if d.lower() in security._EXCLUDED_DIR_PARTS:
                    continue
                try:
                    rel_d = d_path.relative_to(mem_dir).as_posix()
                except ValueError:
                    continue
                if security.is_link_or_junction(d_path):
                    _inspect(d_path, True)
                    continue
                if security.is_personal_rel_path(f"{rel_d}/_probe.md", cfg):
                    continue
                kept.append(d)
            dirnames[:] = kept
            for fn in sorted(filenames):
                fp = root_p / fn
                if not security.is_link_or_junction(fp):
                    continue
                _inspect(fp, False)
    return {"ok": len(violations) == 0, "violations": violations}


def measure_hook_latency_and_state(cfg: dict) -> dict:
    """Measures cold-start latency of guard_destructive.py and counts runtime queue/state dirs."""
    hook = Path(__file__).resolve().parents[2] / "templates" / "hooks" / "guard_destructive.py"
    latency_ms: float | None = None
    hook_ok = True
    if hook.exists():
        t0 = time.perf_counter()
        proc = subprocess.run([sys.executable, str(hook)], input="{}", text=True, capture_output=True, encoding="utf-8", timeout=10)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        hook_ok = (proc.returncode == 0)
    rt_dir = engine.resolve_runtime_dir(cfg)
    q_file = rt_dir / "consolidation_queue.jsonl"
    q_pending = sum(1 for ln in q_file.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()) if q_file.exists() else 0
    tmp_state = Path(tempfile.gettempdir()) / (f"mnemosine_state_{os.getuid()}" if hasattr(os, "getuid") else "mnemosine_state")
    state_dirs = sum(1 for p in tmp_state.iterdir() if p.is_dir()) if tmp_state.exists() else 0
    return {"ok": hook_ok, "guard_latency_ms": latency_ms, "queue_pending": q_pending, "temp_state_dirs": state_dirs}
