"""
Project Mnemosine - Hybrid Compartmentalized Memory Engine (Layer 2, V4.3)
--------------------------------------------------------------------------
Lossless Markdown/JSONL indexer using SQLite WAL + FTS5 BM25 by default
(zero GPU required; optional local/cloud embeddings), physically isolating
the `personal` compartment into a separate SQLite database, scrubbing secrets
on every write path, and supporting 4 memory scopes with forgetting-curve decay,
2-step progressive disclosure, atomic L5 guidance, episodic cards, and drift scan.
"""

import argparse
import contextvars
import functools
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from array import array
from contextlib import contextmanager
from datetime import date, datetime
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

from mnemosine import fsio, security
from mnemosine.config import assert_distinct_db_paths, load_config, resolve_runtime_dir
from mnemosine.security import (
    ALLOWED_EPISODE_STATES,
    ALLOWED_FACT_TYPES,
    ALLOWED_VALIDITIES,
    COMPARTMENTS_ALL,
    COMPARTMENTS_PUBLIC,
    VALID_SCOPES,
    _COLON_TOKEN_RE,
    _CONTROL_CHARS_RE,
    _DEFAULT_COMPARTMENTS,
    _EXCLUDED_DIR_PARTS,
    _META_KEY_NAMES,
    _PERSONAL_STEM_PREFIXES,
    _RESERVED_PROJECT_RE,
    _UNICODE_BREAKS_RE,
    _ZERO_WIDTH_RE,
    _neutralize_meta_colons,
    classify_compartment,
    normalize_text,
    sanitize_free_text,
    scrub_secrets,
    strip_zero_width,
    urlopen_safe,
    validate_endpoint_url,
)

STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "is",
    "it", "of", "on", "or", "that", "the", "this", "to", "with",
    "al", "con", "de", "del", "el", "en", "es", "la", "las", "lo", "los", "para",
    "por", "que", "se", "sin", "su", "un", "una", "y",
}

_SCOPE_RE = re.compile(r"scope\s*:\s*(one_off|recurring|global_rule|contextual_exception)", re.I)
_SUPERSEDES_RE = re.compile(r"supersedes\s*:\s*([^\n|)\]]+)", re.I)
_DRIFT_BACKTICK_RE = re.compile(r"`((?:src|templates|examples|docs|scripts|tests|\.agents)/[^`\n]+)`")
_DRIFT_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:/\\])((?:src|templates|examples|docs|scripts|tests|\.agents)/[A-Za-z0-9_.\-/]+)")

_SCRUB_VERSION = b"scrub-v5-s1\0"
_SCHEMA_VERSION = 3
_CHUNKER_VERSION = "chunker-v2"
_UID_REF_RE = re.compile(r"^(pub|priv):([a-f0-9]{16})(?::(\d+))?$")
_PUBLIC_UID_RE = re.compile(r"^pub:[a-f0-9]{16}(?::\d+)?$")
_STRICT_ID_RE = re.compile(r"^id:([1-9]\d*)$", re.I)
_LEGACY_ID_RE = re.compile(r"^(?:id:|chunk:|#)(\d+)$", re.I)
DIRTY_CHECK_COOLDOWN_SEC = 5.0
_DIRTY_CHECK_CACHE: dict[tuple[str, bool], float] = {}

# Blast-radius caps for `supersedes` resolution. Any single memory line can retire
# at most this many older chunks; without a cap a fuzzy free-text match can hide
# dozens of valid chunks from default search with no audit trail.
_SUPERSEDES_MAX_CONSOLIDATOR = 3
_SUPERSEDES_MAX_DEFAULT = 8
# Explicit `pub:`/`priv:`/`id:` tokens are precise, so the fuzzy cap does not apply;
# only an absurdly long hand-written list is rejected outright.
_SUPERSEDES_MAX_EXPLICIT = 64
# Storage budget for a single `supersedes:` list (whole tokens only).
_SUPERSEDES_MAX_CHARS = 1024


def _is_supersedes_ref(tok: str) -> bool:
    """True for tokens that address a chunk directly (UID or numeric id)."""
    return bool(_UID_REF_RE.match(tok) or _PUBLIC_UID_RE.match(tok) or _LEGACY_ID_RE.match(tok))


def clip_supersedes(value: str, limit: int = _SUPERSEDES_MAX_CHARS) -> str:
    """Clips a `supersedes` value without ever leaving a half-written UID/id token.

    A byte slice through a reference list produces a token that matches nothing,
    which makes the whole list fall back to fuzzy text matching (i.e. silently do
    nothing). Lists of references are therefore clipped on token boundaries.
    """
    value = (value or "").strip()
    if len(value) <= limit:
        return value
    parts = [p.strip() for p in value.split(",") if p.strip()]
    # Any reference in the list means a byte slice could land inside a UID/id, so
    # clip on token boundaries (a trailing free-text token is then simply dropped).
    if len(parts) > 1 and any(_is_supersedes_ref(p) for p in parts):
        kept: list[str] = []
        used = 0
        for tok in parts:
            extra = len(tok) + (1 if kept else 0)
            if used + extra > limit:
                break
            kept.append(tok)
            used += extra
        if kept:
            return ",".join(kept)
    return value[:limit]


def reset_dirty_check_cache() -> None:
    """Clears in-memory dirty-check cooldown entries (used by tests)."""
    _DIRTY_CHECK_CACHE.clear()


@contextmanager
def write_tx(conn: sqlite3.Connection):
    """Explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK transaction manager for autocommit connections."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        if conn.in_transaction:
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise


def _compute_chunk_uid(is_personal: bool, rel: str, heading: str, text_norm: str, occ: int = 0) -> str:
    prefix = "priv" if is_personal else "pub"
    digest = hashlib.sha256(f"{rel}\0{heading}\0{text_norm}".encode("utf-8")).hexdigest()[:16]
    return f"{prefix}:{digest}" if occ == 0 else f"{prefix}:{digest}:{occ}"


def _compute_index_signature(cfg: dict, use_embeddings: bool) -> bytes:
    emb_tag = f"emb:{cfg.get('embed_model', '')}" if use_embeddings else "emb:none"
    return _SCRUB_VERSION + f"{_CHUNKER_VERSION}\0{emb_tag}\0".encode("utf-8")


def _normalize_sync_mode(value: str | None) -> str:
    mode = str(value or "FULL").strip().upper()
    return mode if mode in ("OFF", "NORMAL", "FULL", "EXTRA") else "FULL"


def _init_db_schema(conn: sqlite3.Connection, sync_mode: str) -> None:
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(f"PRAGMA synchronous={_normalize_sync_mode(sync_mode)};")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY,
            compartment TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            mtime REAL NOT NULL,
            mtime_ns INTEGER NOT NULL DEFAULT 0,
            size INTEGER NOT NULL DEFAULT 0,
            doc_date TEXT NOT NULL,
            validity TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chunk_uid TEXT NOT NULL DEFAULT '',
            path TEXT NOT NULL,
            compartment TEXT NOT NULL,
            heading TEXT NOT NULL,
            line_start INTEGER NOT NULL,
            line_end INTEGER NOT NULL,
            doc_date TEXT NOT NULL,
            validity TEXT NOT NULL,
            scope TEXT NOT NULL DEFAULT 'global_rule',
            access_count INTEGER NOT NULL DEFAULT 0,
            last_accessed TEXT NOT NULL DEFAULT '',
            utility REAL NOT NULL DEFAULT 1.0,
            supersedes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'file',
            text TEXT NOT NULL,
            text_norm TEXT NOT NULL,
            embedding BLOB
        );
        """
    )

    cols = {r["name"] for r in conn.execute("PRAGMA table_info(chunks)").fetchall()}
    migrations = (
        ("chunk_uid", "TEXT NOT NULL DEFAULT ''"),
        ("scope", "TEXT NOT NULL DEFAULT 'global_rule'"),
        ("access_count", "INTEGER NOT NULL DEFAULT 0"),
        ("last_accessed", "TEXT NOT NULL DEFAULT ''"),
        ("utility", "REAL NOT NULL DEFAULT 1.0"),
        ("supersedes", "TEXT NOT NULL DEFAULT ''"),
        ("created_at", "TEXT NOT NULL DEFAULT ''"),
        ("source", "TEXT NOT NULL DEFAULT 'file'"),
        ("text_norm", "TEXT NOT NULL DEFAULT ''"),
        ("embedding", "BLOB"),
    )
    for col_name, col_def in migrations:
        if col_name not in cols:
            try:
                conn.execute(f"ALTER TABLE chunks ADD COLUMN {col_name} {col_def}")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise

    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_chunks_comp ON chunks(compartment);
        CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(path);
        CREATE INDEX IF NOT EXISTS idx_chunks_uid ON chunks(chunk_uid);
        CREATE INDEX IF NOT EXISTS idx_chunks_supersedes ON chunks(supersedes) WHERE supersedes != '';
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
        """
    )
    trig = conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='chunks_au'").fetchone()
    if trig and "UPDATE OF" not in (trig["sql"] or "").upper():
        conn.execute("DROP TRIGGER IF EXISTS chunks_au")
    conn.executescript(
        """
        CREATE TRIGGER IF NOT EXISTS chunks_au AFTER UPDATE OF text_norm, heading ON chunks BEGIN
            INSERT INTO chunks_fts(chunks_fts, rowid, text_norm, heading)
            VALUES ('delete', old.id, old.text_norm, old.heading);
            INSERT INTO chunks_fts(rowid, text_norm, heading)
            VALUES (new.id, new.text_norm, new.heading);
        END;
        """
    )

    file_cols = {r["name"] for r in conn.execute("PRAGMA table_info(files)").fetchall()}
    file_migrations = (
        ("mtime_ns", "INTEGER NOT NULL DEFAULT 0"),
        ("size", "INTEGER NOT NULL DEFAULT 0"),
    )
    for col_name, col_def in file_migrations:
        if col_name not in file_cols:
            try:
                conn.execute(f"ALTER TABLE files ADD COLUMN {col_name} {col_def}")
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise

    with write_tx(conn):
        missing_uids = conn.execute(
            "SELECT id, path, compartment, heading, text_norm FROM chunks WHERE chunk_uid = '' OR chunk_uid IS NULL ORDER BY id ASC"
        ).fetchall()
        if missing_uids:
            seen_occ: dict[str, int] = {}
            for row in conn.execute("SELECT chunk_uid FROM chunks WHERE chunk_uid != ''").fetchall():
                base_u = str(row["chunk_uid"]).split(":")
                if len(base_u) >= 2:
                    bk = f"{base_u[0]}:{base_u[1]}"
                    occ_v = int(base_u[2]) + 1 if len(base_u) >= 3 and base_u[2].isdigit() else 1
                    seen_occ[bk] = max(seen_occ.get(bk, 0), occ_v)
            for row in missing_uids:
                is_priv = row["compartment"] == "personal"
                base_uid = _compute_chunk_uid(is_priv, str(row["path"]), str(row["heading"]), str(row["text_norm"]), 0)
                occ = seen_occ.get(base_uid, 0)
                seen_occ[base_uid] = occ + 1
                final_uid = base_uid if occ == 0 else f"{base_uid}:{occ}"
                conn.execute("UPDATE chunks SET chunk_uid = ? WHERE id = ?", (final_uid, row["id"]))

        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('chunker_version', ?)",
            (_CHUNKER_VERSION,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('scrub_version', ?)",
            (_SCRUB_VERSION.decode("utf-8", errors="ignore").rstrip("\0"),),
        )
        conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION};")


_CHUNKS_REQUIRED_COLS = frozenset(
    {
        "id", "chunk_uid", "path", "compartment", "heading", "line_start", "line_end",
        "doc_date", "validity", "scope", "access_count", "last_accessed", "utility",
        "supersedes", "created_at", "source", "text", "text_norm", "embedding",
    }
)
_FILES_REQUIRED_COLS = frozenset({"path", "compartment", "sha256", "mtime", "mtime_ns", "size", "doc_date", "validity"})


def _schema_is_current(conn: sqlite3.Connection) -> bool:
    """Cheap check that lets hot paths skip the full DDL/migration script on every open."""
    try:
        if int(conn.execute("PRAGMA user_version;").fetchone()[0]) != _SCHEMA_VERSION:
            return False
        chunk_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(chunks);").fetchall()}
        file_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(files);").fetchall()}
        trig = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='chunks_au';"
        ).fetchone()
        if not trig or "chunks_fts" not in {
            str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
        }:
            return False
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_chunks_supersedes';"
        ).fetchone():
            return False
        if not _CHUNKS_REQUIRED_COLS.issubset(chunk_cols) or not _FILES_REQUIRED_COLS.issubset(file_cols):
            return False
        meta = {str(r["key"]): str(r["value"]) for r in conn.execute("SELECT key, value FROM meta;").fetchall()}
        return (
            meta.get("chunker_version") == _CHUNKER_VERSION
            and meta.get("scrub_version") == _SCRUB_VERSION.decode("utf-8", errors="ignore").rstrip("\0")
        )
    except sqlite3.Error:
        return False


_CORRUPTION_MARKERS = (
    "not a database",
    "malformed",
    "corrupt",
    "quick_check failed",
    "empty sqlite database",
)


def _is_corruption_error(exc: Exception) -> bool:
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _CORRUPTION_MARKERS)


def connect_db(
    db_path: Path,
    *,
    synchronous: str = "FULL",
    timeout: float = 15.0,
    verify: bool = True,
) -> sqlite3.Connection:
    """Opens (and migrates) a DB connection.

    `verify=True` runs `PRAGMA quick_check(1)`, which scales with database size
    (~48 ms on a 36 MB / 30k-chunk store). Hot paths that open a connection on
    every call (usage counters, L5 utility bumps) pass `verify=False`: corruption
    is still detected lazily by the schema statements below, which raise
    `sqlite3.DatabaseError` and trigger the same quarantine+rebuild path.
    """
    db_path = Path(db_path)
    if db_path.is_dir():
        return sqlite3.connect(str(db_path), timeout=timeout, isolation_level=None)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with fsio.file_lock(db_path, timeout=timeout):
        if db_path.is_file() and db_path.stat().st_size == 0:
            q_dest = fsio.quarantine_file(db_path, suffix="empty")
            sys.stderr.write(f"[mnemosine] Quarantined empty DB {db_path.name} -> {q_dest.name if q_dest else 'none'}.\n")

        conn = None
        try:
            conn = sqlite3.connect(str(db_path), timeout=timeout, isolation_level=None)
            conn.row_factory = sqlite3.Row
            if verify:
                check = conn.execute("PRAGMA quick_check(1);").fetchone()
                if check is None or str(check[0]).lower() != "ok":
                    raise sqlite3.DatabaseError(f"quick_check failed: {check[0] if check else 'none'}")
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(f"PRAGMA synchronous={_normalize_sync_mode(synchronous)};")
            if not _schema_is_current(conn):
                _init_db_schema(conn, synchronous)
            return conn
        except sqlite3.DatabaseError as exc:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
            if not _is_corruption_error(exc):
                raise
            q_dest = fsio.quarantine_file(db_path, suffix="corrupt")
            sys.stderr.write(
                f"[mnemosine] Quarantined corrupt DB {db_path.name} -> {q_dest.name if q_dest else 'none'} ({exc}); recreating.\n"
            )
            conn2 = None
            try:
                conn2 = sqlite3.connect(str(db_path), timeout=timeout, isolation_level=None)
                conn2.row_factory = sqlite3.Row
                _init_db_schema(conn2, synchronous)
                return conn2
            except BaseException:
                if conn2 is not None:
                    try:
                        conn2.close()
                    except Exception:
                        pass
                raise
        except BaseException:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            raise


def connect_db_readonly(db_path: Path) -> sqlite3.Connection:
    """Opens an existing SQLite DB in strict read-only mode without running DDL or migrations."""
    db_path = Path(db_path)
    if not db_path.exists() or not db_path.is_file():
        raise FileNotFoundError(f"SQLite database file not found: {db_path}")
    if db_path.stat().st_size == 0:
        raise sqlite3.DatabaseError(f"Empty SQLite database file: {db_path.name}")
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=15)
    except sqlite3.OperationalError:
        if not db_path.exists() or not db_path.is_file():
            raise FileNotFoundError(f"SQLite database file not found: {db_path}") from None
        conn = sqlite3.connect(str(db_path), timeout=15)
        try:
            conn.execute("PRAGMA query_only=ON;")
        except BaseException:
            conn.close()
            raise
    conn.row_factory = sqlite3.Row
    return conn


class ReadOnlyConnPool:
    """Per-context read-only SQLite connection pool keyed by resolved DB path."""

    def __init__(self) -> None:
        self._conns: dict[str, tuple[sqlite3.Connection, tuple[int, int, int]]] = {}

    @staticmethod
    def _key(db_path: Path) -> str:
        return str(Path(db_path).resolve(strict=False))

    def get(self, db_path: Path) -> sqlite3.Connection:
        p = Path(db_path)
        if not p.exists() or not p.is_file():
            self.evict(p)
            raise FileNotFoundError(f"SQLite database file not found: {p}")
        try:
            st = p.stat()
        except OSError:
            self.evict(p)
            raise FileNotFoundError(f"SQLite database file not found: {p}") from None
        if st.st_size == 0:
            self.evict(p)
            raise sqlite3.DatabaseError(f"Empty SQLite database file: {p.name}")
        key = self._key(p)
        sig = (int(st.st_ino), int(st.st_ctime_ns), int(st.st_size))
        entry = self._conns.get(key)
        if entry is not None:
            conn, old_sig = entry
            if sig[0] != 0 and old_sig[0] == sig[0] and old_sig[1] == sig[1]:
                return conn
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._conns.pop(key, None)
        conn = connect_db_readonly(p)
        self._conns[key] = (conn, sig)
        return conn

    def evict(self, db_path: Path) -> None:
        key = self._key(db_path)
        entry = self._conns.pop(key, None)
        if entry is not None:
            try:
                entry[0].close()
            except sqlite3.Error:
                pass

    def close_all(self) -> None:
        items = list(self._conns.values())
        self._conns.clear()
        for conn, _sig in items:
            try:
                conn.close()
            except sqlite3.Error:
                pass


_ACTIVE_RO_POOL: contextvars.ContextVar[ReadOnlyConnPool | None] = contextvars.ContextVar(
    "_ACTIVE_RO_POOL", default=None
)


@contextmanager
def readonly_conn_pool():
    """Reuses read-only SQLite connections within the context and closes all on exit."""
    pool = ReadOnlyConnPool()
    token = _ACTIVE_RO_POOL.set(pool)
    try:
        yield pool
    finally:
        _ACTIVE_RO_POOL.reset(token)
        pool.close_all()


def invalidate_ro_pool(db_path: Path | None = None) -> None:
    """Closes and evicts cached read-only connections before writes, VACUUM, or rebuilds."""
    pool = _ACTIVE_RO_POOL.get()
    if pool is None:
        return
    if db_path is None:
        pool.close_all()
    else:
        pool.evict(db_path)


@contextmanager
def _acquire_readonly_db(db_path: Path):
    pool = _ACTIVE_RO_POOL.get()
    if pool is None:
        conn = connect_db_readonly(db_path)
        try:
            yield conn
        finally:
            conn.close()
        return
    conn = pool.get(db_path)
    try:
        yield conn
    except (sqlite3.DatabaseError, FileNotFoundError):
        pool.evict(db_path)
        raise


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
    safe_texts = [scrub_secrets(t)[0] for t in texts]
    try:
        ollama_url = validate_endpoint_url(cfg["ollama_url"]).rstrip("/")
    except ValueError as e:
        sys.stderr.write(f"[mnemosine] Embedding endpoint rejected: {e}\n")
        return [None] * len(safe_texts)
    model = cfg["embed_model"]
    results: list[list[float] | None] = []
    batch_size = 16
    for i in range(0, len(safe_texts), batch_size):
        batch = [t[:3500] for t in safe_texts[i : i + batch_size]]
        payload = json.dumps({"model": model, "input": batch}).encode("utf-8")
        req = urllib.request.Request(
            f"{ollama_url}/api/embed",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen_safe(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                embs = data.get("embeddings", [])
                if len(embs) == len(batch):
                    results.extend(embs)
                else:
                    results.extend([None] * len(batch))
        except urllib.error.HTTPError as e:
            try:
                code = e.code
                err_msg = str(e)
            finally:
                e.close()
            if code == 404:
                for item in batch:
                    try:
                        p2 = json.dumps({"model": model, "prompt": item}).encode("utf-8")
                        r2 = urllib.request.Request(
                            f"{ollama_url}/api/embeddings",
                            data=p2,
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        with urlopen_safe(r2, timeout=30) as resp2:
                            d2 = json.loads(resp2.read().decode("utf-8"))
                            results.append(d2.get("embedding"))
                    except urllib.error.HTTPError as e2:
                        e2.close()
                        results.append(None)
                    except Exception:
                        results.append(None)
            else:
                sys.stderr.write(f"[mnemosine] Embedding HTTP warning: {err_msg}\n")
                results.extend([None] * len(batch))
        except Exception as e:
            sys.stderr.write(f"[mnemosine] Embeddings offline/unavailable ({e}); falling back to FTS5.\n")
            results.extend([None] * len(batch))
    return results


def _extract_doc_date(rel_path: str, content: str) -> str:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", rel_path)
    if m:
        return m.group(1)
    m2 = re.search(r"(\d{4}-\d{2}-\d{2})", content[:600])
    return m2.group(1) if m2 else ""


def _split_lines_with_ranges(
    sec_lines: list[str],
    base_line: int,
    max_chars: int = 900,
    overlap_lines: int = 2,
) -> list[tuple[str, int, int]]:
    """Splits a section into chunks while preserving exact 1-based line ranges."""
    if not sec_lines:
        return []

    first = 0
    last = len(sec_lines) - 1
    while first <= last and not sec_lines[first].strip():
        first += 1
    while last >= first and not sec_lines[last].strip():
        last -= 1
    if first > last:
        return []

    trimmed = sec_lines[first : last + 1]
    base = base_line + first
    full_text = "\n".join(trimmed).strip()
    if len(full_text) <= max_chars:
        return [(full_text, base, base + len(trimmed) - 1)]

    parts: list[tuple[str, int, int]] = []
    i = 0
    n = len(trimmed)
    while i < n:
        cur_line = trimmed[i]
        if len(cur_line) > max_chars:
            step = max(200, max_chars - 120)
            pos = 0
            while pos < len(cur_line):
                piece = cur_line[pos : pos + max_chars].strip()
                if piece:
                    parts.append((piece, base + i, base + i))
                if pos + max_chars >= len(cur_line):
                    break
                pos += step
            i += 1
            continue

        cur_len = 0
        j = i
        while j < n:
            add_len = len(trimmed[j]) + (1 if j > i else 0)
            if j > i and cur_len + add_len > max_chars:
                break
            cur_len += add_len
            j += 1

        sub_slice = trimmed[i:j]
        s_start = 0
        s_end = len(sub_slice) - 1
        while s_start <= s_end and not sub_slice[s_start].strip():
            s_start += 1
        while s_end >= s_start and not sub_slice[s_end].strip():
            s_end -= 1
        if s_start <= s_end:
            sub_txt = "\n".join(sub_slice[s_start : s_end + 1]).strip()
            if sub_txt:
                parts.append((sub_txt, base + i + s_start, base + i + s_end))

        if j >= n:
            break
        i = max(i + 1, j - overlap_lines)

    return parts


def _extract_heading_meta_only(stripped_heading: str) -> str:
    """Extracts only generated date/parenthesized/tag metadata from a heading, omitting free-text labels."""
    m_ep = re.match(r"^###\s+(\[(?:EPISODE|EPISODIO)\s+\d{4}-\d{2}-\d{2}\])", stripped_heading, re.I)
    if m_ep:
        tags = " ".join(re.findall(r"\[(?:historical|historico|superseded|pending|pendiente)\]", stripped_heading, re.I))
        return f"{m_ep.group(1)} {tags}".strip()
    m_gen = re.match(
        r"^#{1,3}\s+(\[\d{4}-\d{2}-\d{2}[^\]]*\])\s+.*?(\([^()]*\)(?:\s*\[[^\]]+\])*)\s*$",
        stripped_heading,
    )
    if m_gen:
        return f"{m_gen.group(1)} {m_gen.group(2)}"
    return stripped_heading


def _extract_structured_metadata(part: str, heading: str) -> tuple[str, str]:
    """Collects metadata strictly from generated/header lines rather than free-text prose."""
    meta_lines: list[str] = []
    head_norm = normalize_text(heading)
    in_consol = bool(re.search(r"(?:^|>\s*)\[\d{4}-\d{2}-\d{2}[^\]]*\]\s+consolidati?on\s*\(", head_norm))
    for idx, line in enumerate(part.splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        if re.match(r"^#{1,3}\s+", stripped):
            meta_lines.append(_extract_heading_meta_only(stripped))
            continue
        if idx <= 2 and re.match(r"^(?:date|fecha)\s*:", stripped, re.I) and "|" in stripped:
            meta_lines.append(stripped)
            continue
        if re.match(r"^-\s+\*\*(?:status|estado|principle|principio):\*\*", stripped, re.I):
            meta_lines.append(stripped)
            continue
        if in_consol:
            m_tag = re.match(r"^-\s+\[((?:fact|hecho|dpo|antibody|anticuerpo)\s*\|[^\]]+)\]", stripped, re.I)
            if m_tag:
                meta_lines.append(m_tag.group(1))
    meta_text = "\n".join(meta_lines)
    return meta_text, normalize_text(meta_text)


def _extract_heading_stack_before_line(content: str, start_line: int) -> dict[int, str]:
    """Rebuilds active Markdown heading stack (#..###) immediately preceding 1-based start_line."""
    stack: dict[int, str] = {}
    if start_line <= 1:
        return stack
    for line in content.splitlines()[: max(0, start_line - 1)]:
        m = re.match(r"^(#{1,3})\s+(.+?)\s*$", line)
        if m:
            level = len(m.group(1))
            stack[level] = m.group(2).strip()
            for k in list(stack.keys()):
                if k > level:
                    del stack[k]
    return stack


def chunk_markdown(
    rel_path: str,
    content: str,
    doc_date: str,
    base_line: int = 1,
    initial_stack: dict[int, str] | None = None,
) -> list[dict]:
    lines = content.splitlines()
    sections: list[tuple[str, int, list[str]]] = []
    stack: dict[int, str] = dict(initial_stack) if initial_stack else {}
    cur_heading = " > ".join(stack[k] for k in sorted(stack.keys())) if stack else Path(rel_path).stem
    cur_start = base_line
    buf: list[str] = []

    def flush() -> None:
        if any(l.strip() for l in buf):
            sections.append((cur_heading, cur_start, list(buf)))

    for num, line in enumerate(lines, start=base_line):
        m = re.match(r"^(#{1,3})\s+(.+?)\s*$", line)
        if m:
            flush()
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
    flush()

    if not sections and content.strip():
        sections.append((Path(rel_path).stem, base_line, lines))

    is_inbox = "inbox" in Path(rel_path).name.lower()
    chunks = []
    for heading, l_start, sec_lines in sections:
        sec_hdr = sec_lines[0].strip() if (sec_lines and re.match(r"^#{1,3}\s+", sec_lines[0].strip())) else ""
        for part, real_start, real_end in _split_lines_with_ranges(sec_lines, l_start):
            norm = normalize_text(part)
            meta_input = f"{sec_hdr}\n{part}" if (sec_hdr and not part.lstrip().startswith(sec_hdr)) else part
            meta_text, meta_norm = _extract_structured_metadata(meta_input, heading)
            if "[superseded" in meta_norm or re.search(r"(?:\bstatus\s*:\s*|\bvalidity\s*:\s*|\|\s*)superseded\b", meta_norm):
                validity = "superseded"
            elif "[historical" in meta_norm or re.search(r"(?:\bstatus\s*:\s*|\bvalidity\s*:\s*|\|\s*)historical\b", meta_norm):
                validity = "historical"
            elif (
                "[pending" in meta_norm
                or re.search(r"(?:\bstatus\s*:\s*|\bvalidity\s*:\s*|\|\s*)pending\b", meta_norm)
                or "confidence: observed_1x" in meta_norm
            ):
                validity = "pending"
            else:
                validity = "active"

            m_scope = _SCOPE_RE.search(meta_norm)
            scope = m_scope.group(1).lower() if m_scope else ("one_off" if is_inbox else "global_rule")
            sup_matches = [m.strip() for m in _SUPERSEDES_RE.findall(meta_text) if m.strip()]
            # One `supersedes:` line holds a comma-separated list, so split it before
            # deciding whether this is a UID list or free text: slicing the joined
            # string at a fixed width used to cut the last UID in half, which made the
            # whole list invalid and silently non-operative.
            sup_tokens: list[str] = []
            for raw_sup in sup_matches:
                sup_tokens.extend(p.strip() for p in raw_sup.split(",") if p.strip())
            if len(sup_tokens) > 1 and all(
                _PUBLIC_UID_RE.match(x) or _STRICT_ID_RE.match(x) for x in sup_tokens
            ):
                dedup_sups = list(dict.fromkeys(sup_tokens))
                joined = ",".join(dedup_sups)
                supersedes = clip_supersedes(joined)
                if len(supersedes) < len(joined):
                    sys.stderr.write(
                        f"[mnemosine] supersedes list truncated to "
                        f"{supersedes.count(',') + 1}/{len(dedup_sups)} tokens "
                        f"({_SUPERSEDES_MAX_CHARS} char limit) in {rel_path}.\n"
                    )
            else:
                supersedes = clip_supersedes(sup_matches[0], 120) if sup_matches else ""

            m_date = re.search(r"(\d{4}-\d{2}-\d{2})", meta_text[:200] or part[:200])
            chunk_date = m_date.group(1) if m_date else doc_date
            in_consol = bool(
                re.search(
                    r"(?:^|>\s*)\[\d{4}-\d{2}-\d{2}[^\]]*\]\s+consolidati?on\s*\(",
                    normalize_text(heading),
                )
            )

            chunks.append(
                {
                    "heading": heading,
                    "line_start": real_start,
                    "line_end": real_end,
                    "doc_date": chunk_date,
                    "validity": validity,
                    "scope": scope,
                    "supersedes": supersedes,
                    "source": "consolidator" if in_consol else "",
                    "text": part,
                    "text_norm": norm,
                }
            )
    return chunks


_COMPARTMENT_ALIASES = {"estilo": "style", "tecnico": "technical", "escuela": "academic"}


def chunk_antibodies(rel_path: str, content: str, doc_date: str, base_line: int = 1) -> list[dict]:
    """Splits antibodies.md atomically per ANT-* row to eliminate cross-row noise in L5 guidance."""
    chunks = []
    row_re = re.compile(r"^\|\s*(ANT-[A-Za-z0-9\-]+)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|")
    for num, raw in enumerate(content.splitlines(), start=base_line):
        m = row_re.match(raw.strip())
        if not m:
            continue
        ant_id = m.group(1).strip()
        raw_area = normalize_text(m.group(2).strip())
        area = _COMPARTMENT_ALIASES.get(raw_area, raw_area)
        comp = area if area in COMPARTMENTS_PUBLIC else "technical"
        symptom = m.group(3).strip()
        rule = m.group(4).strip()
        text = f"[{ant_id} | {comp}] Symptom: {symptom}\nRule: {rule}"
        norm = normalize_text(text)
        rule_norm = normalize_text(rule)
        validity = "superseded" if "[superseded" in rule_norm else ("historical" if "[historical" in rule_norm else "active")
        m_scope = _SCOPE_RE.search(rule_norm)
        scope = m_scope.group(1).lower() if m_scope else "global_rule"
        m_iu = re.search(r"\(init_utility:\s*([0-9]+(?:\.[0-9]+)?)\)", rule, re.I)
        row_chunk: dict = {
            "compartment_override": comp,
            "heading": f"Antibody {ant_id} [{comp}]",
            "line_start": num,
            "line_end": num,
            "doc_date": doc_date,
            "validity": validity,
            "scope": scope,
            "supersedes": "",
            "text": text,
            "text_norm": norm,
        }
        if m_iu:
            row_chunk["initial_utility"] = round(max(0.3, min(2.0, float(m_iu.group(1)))), 4)
        chunks.append(row_chunk)
    if not chunks:
        return chunk_markdown(rel_path, content, doc_date, base_line=base_line)
    return chunks


_JSONL_MAX_CHUNK_CHARS = 1600


def _chunk_jsonl_checked(content: str, base_line: int = 1) -> tuple[list[dict], int]:
    chunks = []
    bad_lines = 0
    for num, raw in enumerate(content.splitlines(), start=base_line):
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            bad_lines += 1
            sys.stderr.write(f"[mnemosine] Skipping corrupt JSONL line {num}.\n")
            continue
        if not isinstance(obj, dict):
            bad_lines += 1
            sys.stderr.write(f"[mnemosine] Skipping non-object JSONL line {num} ({type(obj).__name__}).\n")
            continue
        raw_cat = normalize_text(str(obj.get("category") or obj.get("categoria") or "style")).strip()
        cat = _COMPARTMENT_ALIASES.get(raw_cat, raw_cat)
        comp = cat if cat in COMPARTMENTS_PUBLIC else "style"
        prompt, _ = scrub_secrets(str(obj.get("prompt", "")))
        rejected, _ = scrub_secrets(str(obj.get("rejected", "")))
        chosen, _ = scrub_secrets(str(obj.get("chosen", "")))
        gen, _ = scrub_secrets(str(obj.get("generation") or obj.get("generacion") or "gen1"))
        date_str, _ = scrub_secrets(str(obj.get("date") or obj.get("fecha") or ""))
        full_text = f"[{gen} | {cat}] Prompt: {prompt}\nREJECTED: {rejected}\nAPPROVED: {chosen}"
        heading = f"DPO [{cat}] {prompt[:70]}"
        if len(full_text) <= _JSONL_MAX_CHUNK_CHARS:
            parts = [full_text]
        else:
            step = _JSONL_MAX_CHUNK_CHARS - 120
            parts = []
            pos = 0
            while pos < len(full_text):
                piece = full_text[pos : pos + _JSONL_MAX_CHUNK_CHARS].strip()
                if piece:
                    parts.append(piece)
                if pos + _JSONL_MAX_CHUNK_CHARS >= len(full_text):
                    break
                pos += step
        raw_iu = obj.get("initial_utility")
        init_u_val = (
            round(max(0.3, min(2.0, float(raw_iu))), 4)
            if isinstance(raw_iu, (int, float)) and not isinstance(raw_iu, bool)
            else None
        )
        for part in parts:
            dpo_chunk: dict = {
                "compartment_override": comp,
                "heading": heading,
                "line_start": num,
                "line_end": num,
                "doc_date": date_str,
                "validity": "active",
                "scope": "global_rule",
                "supersedes": "",
                "text": part,
                "text_norm": normalize_text(part),
            }
            if init_u_val is not None:
                dpo_chunk["initial_utility"] = init_u_val
            chunks.append(dpo_chunk)
    return chunks, bad_lines


def chunk_jsonl(content: str, base_line: int = 1) -> list[dict]:
    chunks, _ = _chunk_jsonl_checked(content, base_line=base_line)
    return chunks


def _entry_is_link_or_junction(entry: os.DirEntry, st_l: os.stat_result | None) -> bool:
    """Returns True for symlinks and NTFS junctions without misclassifying OneDrive cloud files."""
    try:
        if entry.is_symlink():
            return True
    except OSError:
        return True
    fn = getattr(entry, "is_junction", None)
    if callable(fn):
        try:
            if fn():
                return True
        except OSError:
            return True
    if os.name == "nt" and st_l is not None:
        attrs = getattr(st_l, "st_file_attributes", 0)
        tag = getattr(st_l, "st_reparse_tag", 0)
        if (attrs & 0x0400) and tag in (0, 0xA0000003, 0xA000000C):
            return True
    return False


def _list_source_files_with_stat(
    cfg: dict, include_personal: bool = True
) -> list[tuple[Path, str, str, int, int, float]]:
    mem_dir: Path = cfg["memory_dir"]
    ws_root: Path = cfg["workspace_root"]
    candidates: list[tuple[Path, str, str, int, int, float]] = []
    if not mem_dir.exists():
        return candidates
    mem_resolved = mem_dir.resolve()
    ws_resolved = ws_root.resolve()
    ws_has_mem = mem_resolved.is_relative_to(ws_resolved)
    mem_rel_to_ws = mem_resolved.relative_to(ws_resolved).as_posix() if ws_has_mem else ""
    valid_exts = (".md", ".jsonl", ".txt")

    def _walk(cur_raw: Path, cur_res: Path, rel_prefix: str) -> None:
        try:
            with os.scandir(cur_raw) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            try:
                st_l = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            is_link = _entry_is_link_or_junction(entry, st_l)
            if stat.S_ISDIR(st_l.st_mode):
                if is_link:
                    continue
                if entry.name.lower() in _EXCLUDED_DIR_PARTS:
                    continue
                rel_d = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                if not include_personal and security.is_personal_rel_path(f"{rel_d}/_probe.md", cfg):
                    continue
                _walk(cur_raw / entry.name, cur_res / entry.name, rel_d)
                continue

            if os.path.splitext(entry.name)[1].lower() not in valid_exts:
                continue
            rel_mem_raw = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
            comp_raw = classify_compartment(rel_mem_raw, cfg)
            if comp_raw is None:
                continue
            if not include_personal and comp_raw == "personal":
                continue

            if is_link:
                fp = cur_raw / entry.name
                if not fp.is_file():
                    continue
                try:
                    fp_resolved = fp.resolve()
                    st_f = fp_resolved.stat()
                except OSError:
                    continue
                if not fp_resolved.is_relative_to(mem_resolved):
                    continue
                rel_mem_res = fp_resolved.relative_to(mem_resolved).as_posix()
                comp = classify_compartment(rel_mem_res, cfg)
                if comp is None or comp_raw != comp:
                    continue
                if not include_personal and comp == "personal":
                    continue
                rel_ws = (
                    fp_resolved.relative_to(ws_resolved).as_posix()
                    if fp_resolved.is_relative_to(ws_resolved)
                    else rel_mem_res
                )
                candidates.append((fp_resolved, rel_ws, comp, st_f.st_size, st_f.st_mtime_ns, st_f.st_mtime))
            else:
                if not stat.S_ISREG(st_l.st_mode):
                    continue
                fp_resolved = cur_res / entry.name
                rel_ws = (
                    (f"{mem_rel_to_ws}/{rel_mem_raw}" if mem_rel_to_ws and mem_rel_to_ws != "." else rel_mem_raw)
                    if ws_has_mem
                    else rel_mem_raw
                )
                candidates.append((fp_resolved, rel_ws, comp_raw, st_l.st_size, st_l.st_mtime_ns, st_l.st_mtime))

    _walk(mem_resolved, mem_resolved, "")
    candidates.sort(key=lambda item: item[1])
    return candidates


def list_source_files(cfg: dict, include_personal: bool = True) -> list[tuple[Path, str, str]]:
    return [
        (fp, rel, comp)
        for fp, rel, comp, _sz, _mns, _mt in _list_source_files_with_stat(cfg, include_personal=include_personal)
    ]


def _validate_write_dest(
    dest: Path,
    expected_comp: str,
    cfg: dict,
    *,
    public_only: bool = False,
) -> tuple[str, str, str]:
    """Ensures `dest` resolves inside `memory_dir`, does not escape via symlinks, and matches compartment."""
    mem_root = Path(cfg["memory_dir"]).resolve()
    ws_root = Path(cfg.get("workspace_root", cfg["memory_dir"])).resolve()
    raw_dest = Path(dest)
    if raw_dest.is_symlink():
        dest_res = raw_dest.resolve()
        raw_rel = os.path.relpath(str(raw_dest), str(mem_root)).replace("\\", "/")
        if raw_rel.startswith("..") or not dest_res.is_relative_to(mem_root):
            raise ValueError(f"Symlink write destination escapes memory_dir: {raw_dest}")
    else:
        dest_res = raw_dest.resolve(strict=False)

    if not dest_res.is_relative_to(mem_root):
        raise ValueError(f"Write destination escapes memory_dir: {dest_res}")
    rel_mem = dest_res.relative_to(mem_root).as_posix()
    comp_real = classify_compartment(rel_mem, cfg)
    if public_only:
        if comp_real not in COMPARTMENTS_PUBLIC:
            raise ValueError(f"Public write destination classified invalid/personal: {rel_mem!r} -> {comp_real!r}")
    elif comp_real != expected_comp:
        raise ValueError(
            f"Write isolation failure: compartment={expected_comp!r}, destination={rel_mem!r} resolved to {comp_real!r}."
        )
    if raw_dest.is_symlink():
        raw_comp = classify_compartment(os.path.relpath(str(raw_dest), str(mem_root)).replace("\\", "/"), cfg)
        if raw_comp != comp_real:
            raise ValueError(f"Cross-compartment symlink destination rejected: {raw_dest}")
    rel_ws = dest_res.relative_to(ws_root).as_posix() if dest_res.is_relative_to(ws_root) else rel_mem
    return comp_real, rel_mem, rel_ws


def _is_strictly_older(cand: sqlite3.Row, src: sqlite3.Row) -> bool:
    if cand["id"] == src["id"]:
        return False
    c_date = str(cand["doc_date"] or "")
    s_date = str(src["doc_date"] or "")
    if c_date and s_date and c_date != s_date:
        return c_date < s_date
    if cand["path"] == src["path"]:
        return int(cand["line_start"]) < int(src["line_start"])
    return int(cand["id"]) < int(src["id"])


def _is_valid_uid_target(cand: sqlite3.Row, src: sqlite3.Row) -> bool:
    if cand["id"] == src["id"]:
        return False
    src_uid = str(src["chunk_uid"] or "")
    cand_uid = str(cand["chunk_uid"] or "")
    if src_uid and cand_uid == src_uid:
        return False
    if src_uid:
        cand_sups = [p.strip() for p in str(cand["supersedes"] or "").split(",") if p.strip()]
        if src_uid in cand_sups:
            return False
    c_date = str(cand["doc_date"] or "")
    s_date = str(src["doc_date"] or "")
    if c_date and s_date and c_date > s_date:
        return False
    if cand["path"] == src["path"]:
        return int(cand["line_start"]) < int(src["line_start"])
    return True


def _apply_supersedes(
    conn: sqlite3.Connection,
    *,
    strict_uid_only: bool = False,
    max_affected: int | None = None,
) -> int:
    """Marks older chunks referenced by `supersedes` as `superseded` in SQLite."""
    srcs = conn.execute(
        "SELECT id, chunk_uid, path, compartment, line_start, doc_date, supersedes, source "
        "FROM chunks WHERE supersedes != ''"
    ).fetchall()
    if not srcs:
        return 0

    parsed_srcs: list[tuple[sqlite3.Row, str, bool, int, list[str]]] = []
    wanted_uids: set[str] = set()
    wanted_ids: set[int] = set()
    fuzzy_comps: set[str] = set()

    for src in srcs:
        sup_raw = str(src["supersedes"] or "").strip()
        if not sup_raw:
            continue
        src_comp = str(src["compartment"])
        is_auto_consol = str(src["source"] or "") == "consolidator"
        eff_strict = bool(strict_uid_only or is_auto_consol)
        if max_affected is not None:
            eff_max = max_affected
        elif is_auto_consol:
            eff_max = _SUPERSEDES_MAX_CONSOLIDATOR
        else:
            eff_max = _SUPERSEDES_MAX_DEFAULT
        if eff_strict and src_comp not in COMPARTMENTS_PUBLIC:
            continue
        tokens = [p.strip() for p in sup_raw.split(",") if p.strip()] or [sup_raw]
        for tok in tokens:
            if eff_strict:
                if _PUBLIC_UID_RE.match(tok):
                    wanted_uids.add(tok)
                elif m_sid := _STRICT_ID_RE.match(tok):
                    wanted_ids.add(int(m_sid.group(1)))
                continue
            if _UID_REF_RE.match(tok):
                wanted_uids.add(tok)
            elif m_id := _LEGACY_ID_RE.match(tok):
                wanted_ids.add(int(m_id.group(1)))
            elif len(normalize_text(tok).strip()) >= 4:
                fuzzy_comps.add(src_comp)
        parsed_srcs.append((src, src_comp, eff_strict, eff_max, tokens))

    if not parsed_srcs:
        return 0

    cand_cols = (
        "id, chunk_uid, path, compartment, heading, line_start, doc_date, validity, text_norm, supersedes"
    )
    by_uid: dict[str, list[sqlite3.Row]] = {}
    by_id: dict[int, sqlite3.Row] = {}
    by_comp_fuzzy: dict[str, list[sqlite3.Row]] = {}

    if wanted_uids:
        u_sorted = sorted(wanted_uids)
        for i in range(0, len(u_sorted), 400):
            batch = u_sorted[i : i + 400]
            u_ph = ",".join("?" for _ in batch)
            for cand in conn.execute(
                f"SELECT {cand_cols} FROM chunks WHERE chunk_uid IN ({u_ph})", batch
            ).fetchall():
                by_uid.setdefault(str(cand["chunk_uid"] or ""), []).append(cand)
                by_id[int(cand["id"])] = cand

    if wanted_ids:
        missing_ids = [i for i in sorted(wanted_ids) if i not in by_id]
        for i in range(0, len(missing_ids), 400):
            batch = missing_ids[i : i + 400]
            i_ph = ",".join("?" for _ in batch)
            for cand in conn.execute(
                f"SELECT {cand_cols} FROM chunks WHERE id IN ({i_ph})", batch
            ).fetchall():
                by_id[int(cand["id"])] = cand

    if fuzzy_comps:
        f_list = sorted(fuzzy_comps)
        f_ph = ",".join("?" for _ in f_list)
        for cand in conn.execute(
            f"SELECT {cand_cols} FROM chunks WHERE compartment IN ({f_ph})", f_list
        ).fetchall():
            by_comp_fuzzy.setdefault(str(cand["compartment"]), []).append(cand)

    to_mark: set[int] = set()
    for src, src_comp, eff_strict, eff_max, tokens in parsed_srcs:
        explicit_matches: set[int] = set()
        fuzzy_matches: set[int] = set()
        for tok in tokens:
            if eff_strict:
                if _PUBLIC_UID_RE.match(tok):
                    for cand in by_uid.get(tok, []):
                        if (
                            str(cand["compartment"]) in COMPARTMENTS_PUBLIC
                            and str(cand["validity"] or "") != "superseded"
                            and _is_valid_uid_target(cand, src)
                        ):
                            explicit_matches.add(int(cand["id"]))
                elif m_sid := _STRICT_ID_RE.match(tok):
                    target_id = int(m_sid.group(1))
                    cand = by_id.get(target_id)
                    if (
                        cand is not None
                        and str(cand["compartment"]) == src_comp
                        and str(cand["validity"] or "") != "superseded"
                        and _is_strictly_older(cand, src)
                    ):
                        explicit_matches.add(target_id)
                else:
                    sys.stderr.write(
                        f"[mnemosine] Rejected non-strict supersedes token {tok!r} on chunk id={src['id']}.\n"
                    )
                continue

            if _UID_REF_RE.match(tok):
                for cand in by_uid.get(tok, []):
                    if (
                        str(cand["compartment"]) == src_comp
                        and str(cand["validity"] or "") != "superseded"
                        and _is_valid_uid_target(cand, src)
                    ):
                        explicit_matches.add(int(cand["id"]))
                continue
            m_id = _LEGACY_ID_RE.match(tok)
            if m_id:
                target_id = int(m_id.group(1))
                cand = by_id.get(target_id)
                if (
                    cand is not None
                    and str(cand["compartment"]) == src_comp
                    and str(cand["validity"] or "") != "superseded"
                    and _is_strictly_older(cand, src)
                ):
                    explicit_matches.add(target_id)
                continue
            sup_norm = normalize_text(tok).strip()
            if len(sup_norm) < 4:
                continue
            for cand in by_comp_fuzzy.get(src_comp, []):
                if str(cand["validity"] or "") == "superseded" or not _is_strictly_older(cand, src):
                    continue
                head_norm = normalize_text(str(cand["heading"] or ""))
                if sup_norm in head_norm or sup_norm in str(cand["text_norm"] or ""):
                    fuzzy_matches.add(int(cand["id"]))

        if max_affected is not None:
            # Caller-supplied blast radius (e.g. consolidator output) covers every
            # token type: abort the whole source instead of applying part of it.
            combined = explicit_matches | fuzzy_matches
            if len(combined) > max_affected:
                sys.stderr.write(
                    f"[mnemosine] Aborted supersedes on chunk id={src['id']}: "
                    f"{len(combined)} candidates exceed max_affected={max_affected}.\n"
                )
                continue
            to_mark.update(combined)
            continue

        # Default policy: exact tokens are always honored (bounded separately),
        # fuzzy text matches are capped and dropped (never silently applied).
        if len(explicit_matches) > _SUPERSEDES_MAX_EXPLICIT:
            sys.stderr.write(
                f"[mnemosine] Aborted supersedes on chunk id={src['id']}: "
                f"{len(explicit_matches)} explicit tokens exceed "
                f"{_SUPERSEDES_MAX_EXPLICIT}.\n"
            )
            continue
        if len(fuzzy_matches) > eff_max:
            sys.stderr.write(
                f"[mnemosine] Ignored fuzzy supersedes on chunk id={src['id']}: "
                f"{len(fuzzy_matches)} text matches exceed max_affected={eff_max} "
                "(kept explicit UID/id targets; use UIDs to be precise).\n"
            )
        else:
            to_mark.update(fuzzy_matches)
        to_mark.update(explicit_matches)

    if not to_mark:
        return 0
    sorted_ids = sorted(to_mark)
    updated = 0
    for i in range(0, len(sorted_ids), 400):
        batch = sorted_ids[i : i + 400]
        id_ph = ",".join("?" for _ in batch)
        cur = conn.execute(
            f"UPDATE chunks SET validity = 'superseded' WHERE id IN ({id_ph}) AND validity != 'superseded'",
            batch,
        )
        updated += int(cur.rowcount or 0)
    return updated


def _insert_chunks_rows(
    conn: sqlite3.Connection,
    rel: str,
    default_comp: str,
    new_chunks: list[dict],
    embs: list[list[float] | None],
    *,
    seen_occ: dict[str, int] | None = None,
    prev_meta_by_uid: dict[str, tuple] | None = None,
    prev_meta_legacy: dict[tuple[str, int], tuple[int, str, float]] | None = None,
    default_source: str = "file",
) -> None:
    occ_map = seen_occ if seen_occ is not None else {}
    now_iso = datetime.now().isoformat(timespec="seconds")
    for c, emb in zip(new_chunks, embs):
        comp_final = c.get("compartment_override", default_comp)
        if default_comp == "personal":
            comp_final = "personal"
        elif comp_final == "personal":
            comp_final = default_comp
        is_priv = comp_final == "personal"
        base_uid = _compute_chunk_uid(is_priv, rel, c["heading"], c["text_norm"], 0)
        occ = occ_map.get(base_uid, 0)
        occ_map[base_uid] = occ + 1
        chunk_uid = base_uid if occ == 0 else f"{base_uid}:{occ}"

        blob = _pack_vec(emb) if emb else None
        base_util = float(c["initial_utility"]) if "initial_utility" in c else 1.0
        chunk_src = str(c.get("source") or "")
        acc_cnt, last_acc, util, created_at, src_val = 0, "", base_util, now_iso, chunk_src or default_source
        validity_val = c["validity"]
        if prev_meta_by_uid and chunk_uid in prev_meta_by_uid:
            pm = prev_meta_by_uid[chunk_uid]
            acc_cnt, last_acc, util, prev_created, prev_src = pm[:5]
            prev_validity = pm[5] if len(pm) >= 6 else ""
            created_at = prev_created or now_iso
            src_val = chunk_src or prev_src or default_source
            if prev_src == "gc_archived" and prev_validity == "historical" and validity_val == "active":
                validity_val = "historical"
                src_val = "gc_archived"
        elif prev_meta_legacy and (c["heading"], c["line_start"]) in prev_meta_legacy:
            acc_cnt, last_acc, util = prev_meta_legacy[(c["heading"], c["line_start"])]

        conn.execute(
            """
            INSERT INTO chunks (
                chunk_uid, path, compartment, heading, line_start, line_end, doc_date,
                validity, scope, access_count, last_accessed, utility, supersedes,
                created_at, source, text, text_norm, embedding
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chunk_uid,
                rel,
                comp_final,
                c["heading"],
                c["line_start"],
                c["line_end"],
                c["doc_date"],
                validity_val,
                c.get("scope", "global_rule"),
                acc_cnt,
                last_acc,
                util,
                c.get("supersedes", ""),
                created_at,
                src_val,
                c["text"],
                c["text_norm"],
                blob,
            ),
        )


def index_file(
    conn: sqlite3.Connection,
    fp: Path,
    rel: str,
    default_comp: str,
    cfg: dict,
    force: bool = False,
    use_embeddings: bool = False,
    strict_supersedes: bool = False,
    max_supersedes_affected: int | None = None,
) -> tuple[bool, int]:
    raw_content, _replacements = fsio.read_text_clean(fp)
    sig = _compute_index_signature(cfg, use_embeddings)
    sha = hashlib.sha256(sig + raw_content.encode("utf-8")).hexdigest()
    st = fp.stat()
    mtime = st.st_mtime
    mtime_ns = st.st_mtime_ns
    size = st.st_size

    row = conn.execute("SELECT sha256, mtime_ns, size FROM files WHERE path = ?", (rel,)).fetchone()
    if row and row["sha256"] == sha and not force:
        if int(row["mtime_ns"] or 0) == 0 or int(row["size"] or 0) != size or int(row["mtime_ns"] or 0) != mtime_ns:
            with write_tx(conn):
                conn.execute(
                    "UPDATE files SET mtime = ?, mtime_ns = ?, size = ? WHERE path = ?",
                    (mtime, mtime_ns, size, rel),
                )
        return False, 0

    content, _ = scrub_secrets(raw_content)

    prev_meta_by_uid: dict[str, tuple[int, str, float, str, str, str]] = {}
    prev_meta_legacy: dict[tuple[str, int], tuple[int, str, float]] = {}
    for pr in conn.execute(
        "SELECT chunk_uid, heading, line_start, access_count, last_accessed, utility, created_at, source, validity FROM chunks WHERE path = ?",
        (rel,),
    ).fetchall():
        acc_v = int(pr["access_count"] or 0)
        last_v = str(pr["last_accessed"] or "")
        util_v = float(pr["utility"] if pr["utility"] is not None else 1.0)
        uid_v = str(pr["chunk_uid"] or "")
        if uid_v:
            prev_meta_by_uid[uid_v] = (
                acc_v, last_v, util_v, str(pr["created_at"] or ""), str(pr["source"] or "file"), str(pr["validity"] or "")
            )
        else:
            prev_meta_legacy[(pr["heading"], pr["line_start"])] = (acc_v, last_v, util_v)

    doc_date = _extract_doc_date(rel, content)
    anti_name = Path(cfg["antibodies_path"]).name.lower() if "antibodies_path" in cfg else "antibodies.md"
    bad_lines = 0
    if fp.suffix.lower() == ".jsonl":
        new_chunks, bad_lines = _chunk_jsonl_checked(content)
    elif fp.name.lower() == anti_name:
        new_chunks = chunk_antibodies(rel, content, doc_date)
    else:
        new_chunks = chunk_markdown(rel, content, doc_date)

    if use_embeddings and new_chunks:
        embs = get_embeddings([f"{c['heading']}\n{c['text']}" for c in new_chunks], cfg)
    else:
        embs = [None] * len(new_chunks)

    if bad_lines > 0:
        stored_sha = f"partial:{sha[:16]}"
    else:
        stored_sha = sha
    with write_tx(conn):
        conn.execute("DELETE FROM chunks WHERE path = ?", (rel,))
        conn.execute("DELETE FROM files WHERE path = ?", (rel,))
        conn.execute(
            "INSERT INTO files (path, compartment, sha256, mtime, mtime_ns, size, doc_date, validity) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (rel, default_comp, stored_sha, mtime, mtime_ns, size, doc_date, "active"),
        )

        _insert_chunks_rows(
            conn,
            rel,
            default_comp,
            new_chunks,
            embs,
            prev_meta_by_uid=prev_meta_by_uid,
            prev_meta_legacy=prev_meta_legacy,
        )
        _apply_supersedes(
            conn,
            strict_uid_only=strict_supersedes,
            max_affected=max_supersedes_affected,
        )
    return True, len(new_chunks)


def _snapshot_file_for_append(
    fp: Path,
    cfg: dict,
    use_embeddings: bool,
) -> tuple[str, int]:
    """Captures current file SHA-256 signature and next 1-based line number under caller lock."""
    target = Path(fp)
    if not target.exists() or target.stat().st_size == 0:
        return "", 1
    raw_content, _ = fsio.read_text_clean(target)
    sig = _compute_index_signature(cfg, use_embeddings)
    prev_sha = hashlib.sha256(sig + raw_content.encode("utf-8")).hexdigest()
    ends_nl = raw_content.endswith("\n")
    next_line = raw_content.count("\n") + (1 if ends_nl else 2)
    return prev_sha, next_line


def index_appended_block(
    conn: sqlite3.Connection,
    fp: Path,
    rel: str,
    default_comp: str,
    cfg: dict,
    *,
    prev_sha: str,
    start_line: int,
    appended_text: str,
    use_embeddings: bool = False,
    source: str = "append",
    strict_supersedes: bool = False,
    max_supersedes_affected: int | None = None,
) -> int:
    """Incrementally indexes only an appended block when prior file hash matches SQLite."""
    row = conn.execute("SELECT sha256 FROM files WHERE path = ?", (rel,)).fetchone()
    if not prev_sha or not row or row["sha256"] != prev_sha:
        _, n = index_file(
            conn,
            fp,
            rel,
            default_comp,
            cfg,
            force=True,
            use_embeddings=use_embeddings,
            strict_supersedes=strict_supersedes,
            max_supersedes_affected=max_supersedes_affected,
        )
        return n

    raw_full, _ = fsio.read_text_clean(fp)
    sig = _compute_index_signature(cfg, use_embeddings)
    new_sha = hashlib.sha256(sig + raw_full.encode("utf-8")).hexdigest()
    st = fp.stat()
    mtime = st.st_mtime
    mtime_ns = st.st_mtime_ns
    size = st.st_size
    scrubbed_block, _ = scrub_secrets(appended_text)
    doc_date = _extract_doc_date(rel, raw_full)
    anti_name = Path(cfg["antibodies_path"]).name.lower() if "antibodies_path" in cfg else "antibodies.md"

    bad_lines = 0
    if fp.suffix.lower() == ".jsonl":
        new_chunks, bad_lines = _chunk_jsonl_checked(scrubbed_block, base_line=start_line)
    elif fp.name.lower() == anti_name:
        new_chunks = chunk_antibodies(rel, scrubbed_block, doc_date, base_line=start_line)
    else:
        if start_line > 1:
            prefix_lines = raw_full.splitlines()[: max(0, start_line - 1)]
            prefix_scrubbed, _ = scrub_secrets("\n".join(prefix_lines))
            init_stack = _extract_heading_stack_before_line(prefix_scrubbed, start_line)
        else:
            init_stack = {}
        new_chunks = chunk_markdown(
            rel, scrubbed_block, doc_date, base_line=start_line, initial_stack=init_stack
        )

    if bad_lines > 0:
        _, n = index_file(
            conn,
            fp,
            rel,
            default_comp,
            cfg,
            force=True,
            use_embeddings=use_embeddings,
            strict_supersedes=strict_supersedes,
            max_supersedes_affected=max_supersedes_affected,
        )
        return n

    if use_embeddings and new_chunks:
        embs = get_embeddings([f"{c['heading']}\n{c['text']}" for c in new_chunks], cfg)
    else:
        embs = [None] * len(new_chunks)

    seen_occ: dict[str, int] = {}
    for ex in conn.execute("SELECT chunk_uid FROM chunks WHERE path = ?", (rel,)).fetchall():
        parts = str(ex["chunk_uid"] or "").split(":")
        if len(parts) >= 2:
            bk = f"{parts[0]}:{parts[1]}"
            occ_v = int(parts[2]) + 1 if len(parts) >= 3 and parts[2].isdigit() else 1
            seen_occ[bk] = max(seen_occ.get(bk, 0), occ_v)

    with write_tx(conn):
        _insert_chunks_rows(
            conn,
            rel,
            default_comp,
            new_chunks,
            embs,
            seen_occ=seen_occ,
            default_source=source,
        )
        conn.execute(
            "UPDATE files SET sha256 = ?, mtime = ?, mtime_ns = ?, size = ? WHERE path = ?",
            (new_sha, mtime, mtime_ns, size, rel),
        )
        if any(c.get("supersedes") for c in new_chunks):
            _apply_supersedes(
                conn,
                strict_uid_only=strict_supersedes,
                max_affected=max_supersedes_affected,
            )
    return len(new_chunks)


def _check_purge_guard(
    conn: sqlite3.Connection,
    candidates: list[tuple[Path, str, str]],
    is_personal: bool,
    prune: bool,
) -> set[str]:
    active_paths = {rel for _, rel, _ in candidates}
    where_clause = "compartment = 'personal'" if is_personal else "compartment != 'personal'"
    existing = {
        r["path"]
        for r in conn.execute(f"SELECT path FROM files WHERE {where_clause}").fetchall()
    }
    removed = existing - active_paths
    if existing and not candidates and not prune:
        raise RuntimeError(
            "Refusing to purge 100% of indexed files (0 source files found); pass --prune / prune=True to confirm."
        )
    if len(existing) >= 2 and len(removed) > max(1, int(0.25 * len(existing))) and not prune:
        raise RuntimeError(
            f"Refusing mass index purge ({len(removed)}/{len(existing)} files removed > 25%); pass --prune / prune=True to confirm."
        )
    return removed


def _sync_partition_db(
    db_path: Path,
    candidates: list[tuple[Path, str, str]],
    is_personal: bool,
    cfg: dict,
    force: bool,
    use_embeddings: bool,
    prune: bool = False,
) -> dict:
    invalidate_ro_pool(db_path)
    conn = connect_db(db_path)
    try:
        removed = _check_purge_guard(conn, candidates, is_personal, prune)

        with write_tx(conn):
            if is_personal:
                conn.execute("DELETE FROM chunks WHERE compartment != 'personal'")
                conn.execute("DELETE FROM files WHERE compartment != 'personal'")
            else:
                conn.execute("DELETE FROM chunks WHERE compartment = 'personal'")
                conn.execute("DELETE FROM files WHERE compartment = 'personal'")

            for r_del in removed:
                conn.execute("DELETE FROM chunks WHERE path = ?", (r_del,))
                conn.execute("DELETE FROM files WHERE path = ?", (r_del,))

        updated = 0
        skipped = 0
        chunks_created = 0
        for fp, rel, comp in candidates:
            with fsio.file_lock(fp):
                changed, n = index_file(conn, fp, rel, comp, cfg, force=force, use_embeddings=use_embeddings)
            if changed:
                updated += 1
                chunks_created += n
            else:
                skipped += 1
        with write_tx(conn):
            _apply_supersedes(conn)
    finally:
        conn.close()
    return {
        "updated": updated,
        "unchanged": skipped,
        "chunks_new": chunks_created,
        "removed": len(removed),
    }


def index_all(
    cfg: dict | None = None,
    db_path: Path | None = None,
    personal_db_path: Path | None = None,
    force: bool = False,
    use_embeddings: bool | None = None,
    prune: bool = False,
) -> dict:
    cfg = cfg or load_config()
    target_db = db_path or cfg["db_path"]
    target_priv_db = personal_db_path or cfg["personal_db_path"]
    assert_distinct_db_paths(target_db, target_priv_db)
    use_emb = cfg.get("use_embeddings", False) if use_embeddings is None else use_embeddings

    if not cfg["memory_dir"].exists() and not prune:
        raise RuntimeError(
            f"Memory directory is missing or inaccessible: {cfg['memory_dir']}. Pass --prune / prune=True to purge index."
        )

    candidates = list_source_files(cfg)
    public_files = [(fp, rel, comp) for fp, rel, comp in candidates if comp != "personal"]
    personal_files = [(fp, rel, comp) for fp, rel, comp in candidates if comp == "personal"]

    sync_mode = str(cfg.get("sqlite_synchronous", "FULL"))
    # Preflight both partitions before mutating either DB
    for part_db, part_files, is_priv in (
        (target_db, public_files, False),
        (target_priv_db, personal_files, True),
    ):
        if part_db.exists():
            invalidate_ro_pool(part_db)
            pre_conn = connect_db(part_db, synchronous=sync_mode)
            try:
                _check_purge_guard(pre_conn, part_files, is_priv, prune)
            finally:
                pre_conn.close()

    st_pub = _sync_partition_db(target_db, public_files, False, cfg, force, use_emb, prune=prune)
    st_priv = _sync_partition_db(target_priv_db, personal_files, True, cfg, force, use_emb, prune=prune)

    res = get_stats(cfg=cfg, db_path=target_db, personal_db_path=target_priv_db)
    res["use_embeddings"] = use_emb
    res["updated"] = st_pub["updated"] + st_priv["updated"]
    res["unchanged"] = st_pub["unchanged"] + st_priv["unchanged"]
    res["chunks_new"] = st_pub["chunks_new"] + st_priv["chunks_new"]
    res["removed"] = st_pub["removed"] + st_priv["removed"]
    return res


def _tokenize_query(query: str) -> list[str]:
    norm = normalize_text(query)
    raw = re.findall(r"\w{2,}", norm, flags=re.UNICODE)
    tokens = [t for t in raw if t not in STOPWORDS] or raw
    seen = set()
    out = []
    for t in tokens:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out[:14]


def _log_retrieval_event(
    cfg: dict,
    tool: str,
    query: str,
    compartments: list[str],
    results: list[dict],
    elapsed_ms: float,
) -> None:
    log_raw = str(cfg.get("retrieval_log_path") or "").strip()
    if not log_raw:
        return
    try:
        ev = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "tool": tool,
            "query_len": len(query or ""),
            "compartments": list(compartments),
            "result_ids": [r.get("id") for r in results],
            "result_uids": [r.get("uid", "") for r in results],
            "latency_ms": round(elapsed_ms, 2),
        }
        fsio.locked_append_text(Path(log_raw), json.dumps(ev, ensure_ascii=False) + "\n")
    except Exception as exc:
        sys.stderr.write(f"[mnemosine] Retrieval log warning: {exc}\n")


def _parse_iso_date(val: str) -> date | None:
    if not val:
        return None
    try:
        return datetime.strptime(val[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


@functools.lru_cache(maxsize=2048)
def _compile_token_pattern(tok: str) -> re.Pattern:
    pat = rf"(?<!\w){re.escape(tok)}" if len(tok) >= 4 else rf"(?<!\w){re.escape(tok)}(?!\w)"
    return re.compile(pat, re.UNICODE)


def _fts_expr(tokens: list[str]) -> str:
    """Builds an FTS5 OR query adding prefix wildcard (*) on tokens >= 4 chars for morphology matching."""
    return " OR ".join(f'"{t}"*' if len(t) >= 4 else f'"{t}"' for t in tokens)


def _search_conn(
    conn: sqlite3.Connection,
    allowed_db: list[str],
    tokens: list[str],
    q_vec: list[float] | None,
    preview_only: bool = False,
) -> list[dict]:
    if not allowed_db:
        return []
    placeholders = ",".join("?" for _ in allowed_db)
    text_col = "CASE WHEN text_norm = '' THEN text ELSE substr(text, 1, 240) END AS text" if preview_only else "text"
    text_col_c = "CASE WHEN c.text_norm = '' THEN c.text ELSE substr(c.text, 1, 240) END AS text" if preview_only else "c.text"
    emb_col = ", embedding" if q_vec is not None else ""
    sel_cols = (
        "id, chunk_uid, path, compartment, heading, line_start, line_end, doc_date, "
        f"validity, scope, access_count, last_accessed, utility, supersedes, {text_col}, text_norm{emb_col}"
    )
    sel_cols_c = (
        "c.id, c.chunk_uid, c.path, c.compartment, c.heading, c.line_start, c.line_end, c.doc_date, "
        f"c.validity, c.scope, c.access_count, c.last_accessed, c.utility, c.supersedes, {text_col_c}, c.text_norm"
    )
    bm25_scores: dict[int, float] = {}
    used_like_fallback = False
    rows: list[sqlite3.Row] = []

    if q_vec is not None:
        if tokens:
            fts_expr = _fts_expr(tokens)
            try:
                sql_fts = f"""
                    SELECT c.id, bm25(chunks_fts) AS bscore
                    FROM chunks_fts
                    JOIN chunks c ON chunks_fts.rowid = c.id
                    WHERE chunks_fts MATCH ? AND c.compartment IN ({placeholders})
                    ORDER BY bscore ASC
                    LIMIT 60
                """
                for r in conn.execute(sql_fts, [fts_expr, *allowed_db]).fetchall():
                    bm25_scores[r["id"]] = max(0.0, -float(r["bscore"]))
            except sqlite3.OperationalError as e:
                sys.stderr.write(f"[mnemosine] FTS warning: {e}\n")
        rows = conn.execute(
            f"SELECT {sel_cols} FROM chunks WHERE compartment IN ({placeholders})",
            allowed_db,
        ).fetchall()
    elif tokens:
        fts_expr = _fts_expr(tokens)
        try:
            sql_fts = f"""
                SELECT {sel_cols_c}, bm25(chunks_fts) AS bscore
                FROM chunks_fts
                JOIN chunks c ON chunks_fts.rowid = c.id
                WHERE chunks_fts MATCH ? AND c.compartment IN ({placeholders})
                ORDER BY bscore ASC
                LIMIT 60
            """
            rows = conn.execute(sql_fts, [fts_expr, *allowed_db]).fetchall()
            for r in rows:
                bm25_scores[r["id"]] = max(0.0, -float(r["bscore"]))
        except sqlite3.OperationalError as e:
            sys.stderr.write(f"[mnemosine] FTS warning: {e}\n")
        if not rows:
            used_like_fallback = True
            like_tokens = tokens[:6]
            like_clauses = " OR ".join(
                "(LOWER(heading) LIKE ? OR LOWER(path) LIKE ? OR text_norm LIKE ?)" for _ in like_tokens
            )
            like_args = []
            for t in like_tokens:
                pat = f"%{t}%"
                like_args.extend([pat, pat, pat])
            rows = conn.execute(
                f"SELECT {sel_cols} FROM chunks WHERE compartment IN ({placeholders}) AND ({like_clauses}) LIMIT 30",
                [*allowed_db, *like_args],
            ).fetchall()

    max_bm25 = max(bm25_scores.values()) if bm25_scores else 1.0
    if max_bm25 <= 1e-9:
        max_bm25 = 1.0

    results = []
    tok_set = set(tokens)
    tok_pairs = [(t, _compile_token_pattern(t)) for t in tokens]
    today = datetime.now().date()
    for r in rows:
        cid = r["id"]
        raw_bm = bm25_scores.get(cid, 0.0)
        bm_rel = (raw_bm / max_bm25) if raw_bm > 0.0 else 0.0
        bm_sat = (raw_bm / (raw_bm + 1.5)) if raw_bm > 0.0 else 0.0
        bm_norm = (0.55 * bm_rel + 0.45 * bm_sat) if raw_bm > 0.0 else 0.0
        emb_blob = r["embedding"] if q_vec is not None else None
        sem = 0.0
        if q_vec is not None and emb_blob is not None:
            sem = max(0.0, _cosine_dot(q_vec, emb_blob))

        head_norm = normalize_text(r["heading"] + " " + r["path"])
        body_norm = str(r["text_norm"] or "") or normalize_text(r["text"])
        haystack = f"{head_norm} {body_norm}"
        header_hits = sum(1 for t in tok_set if t in head_norm)
        matched_tokens = sum(1 for t, pat in tok_pairs if t in haystack and pat.search(haystack)) if tok_pairs else 0
        if used_like_fallback and matched_tokens == 0 and tokens:
            matched_tokens = sum(1 for t in tokens[:6] if t in haystack)

        if tok_pairs and q_vec is None and matched_tokens == 0:
            continue

        cov = (matched_tokens / len(tok_pairs)) if tok_pairs else 1.0
        cov_factor = 0.40 + 0.60 * cov
        header_boost = min(0.15, 0.04 * header_hits)

        if q_vec is not None and emb_blob is not None:
            score = 0.55 * sem + 0.35 * bm_norm + header_boost
        else:
            score = (0.85 * bm_norm + header_boost) * cov_factor
            if used_like_fallback and matched_tokens > 0 and score < 0.12 * cov:
                score = 0.12 * cov

        if score <= 0.01 and cid not in bm25_scores and header_hits == 0 and not (used_like_fallback and matched_tokens > 0):
            continue

        validity = r["validity"] or "active"
        scope = r["scope"] or "global_rule"
        acc_cnt = int(r["access_count"] or 0)
        util_val = max(0.3, min(2.0, float(r["utility"] if r["utility"] is not None else 1.0)))

        # Forgetting curve for `one_off`, reinforcement for active reuse, and penalty for historical/superseded
        if validity == "superseded":
            score *= 0.30
        elif validity == "historical":
            score *= 0.45
        elif scope == "one_off":
            fdate = _parse_iso_date(r["doc_date"] or "")
            if fdate is not None:
                age_days = max(0, (today - fdate).days)
                half_life = 30.0 * (1.0 + 0.5 * math.log1p(max(0, acc_cnt)))
                decay = max(0.35, math.exp(-0.693 * age_days / half_life))
                score *= decay

        if validity == "active" and acc_cnt > 0:
            score += min(0.08, 0.02 * math.log1p(acc_cnt))

        if util_val != 1.0 and (validity == "active" or util_val < 1.0):
            score *= util_val

        results.append(
            {
                "id": cid,
                "uid": r["chunk_uid"] or "",
                "path": r["path"],
                "compartment": r["compartment"],
                "heading": r["heading"],
                "lines": f"{r['line_start']}-{r['line_end']}",
                "doc_date": r["doc_date"],
                "validity": validity,
                "scope": scope,
                "access_count": acc_cnt,
                "utility": round(util_val, 3),
                "supersedes": r["supersedes"] or "",
                "score": round(score, 4),
                "semantic": round(sem, 4),
                "bm25": round(bm_norm, 4),
                "text": r["text"],
            }
        )
    return results


def _sync_dirty_files_if_needed(
    db_path: Path,
    is_personal: bool,
    cfg: dict,
    *,
    use_embeddings: bool | None = None,
    cooldown_sec: float | None = None,
    db_timeout: float = 15.0,
) -> dict:
    """Lightweight mtime_ns+size dirty-check with cooldown and fail-soft read safety.

    `use_embeddings=None` inherits `cfg["use_embeddings"]` so incremental reindex
    uses the same index signature as a full reindex (otherwise changed files lose
    their vectors until the next `index --force`).
    """
    use_embeddings = bool(cfg.get("use_embeddings", False)) if use_embeddings is None else use_embeddings
    if is_personal and not bool(cfg.get("allow_personal_read", False)):
        return {"synced": 0, "removed": 0}
    mem_dir = Path(cfg["memory_dir"])
    if not db_path.exists() or not mem_dir.exists():
        return {"synced": 0, "removed": 0}

    if cooldown_sec is None:
        raw_cd = cfg.get("dirty_check_cooldown_sec", DIRTY_CHECK_COOLDOWN_SEC)
        try:
            eff_cd = max(0.0, float(raw_cd))
        except (TypeError, ValueError):
            eff_cd = DIRTY_CHECK_COOLDOWN_SEC
    else:
        eff_cd = max(0.0, float(cooldown_sec))
    cache_key = (str(db_path.resolve()), bool(is_personal))
    now_mono = time.monotonic()
    last_check = _DIRTY_CHECK_CACHE.get(cache_key)
    if eff_cd > 0 and last_check is not None and (now_mono - last_check) < eff_cd:
        return {"synced": 0, "removed": 0, "cooldown_hit": True}

    all_cands = _list_source_files_with_stat(cfg, include_personal=is_personal)
    candidates_stat = (
        [item for item in all_cands if item[2] == "personal"]
        if is_personal
        else [item for item in all_cands if item[2] != "personal"]
    )
    candidates = [(fp, rel, comp) for fp, rel, comp, _sz, _mns, _mt in candidates_stat]
    where_clause = "compartment = 'personal'" if is_personal else "compartment != 'personal'"

    try:
        with _acquire_readonly_db(db_path) as conn_ro:
            uv_row = conn_ro.execute("PRAGMA user_version;").fetchone()
            user_ver = int(uv_row[0]) if uv_row else 0
            if user_ver >= 3:
                has_v3 = True
            else:
                fcols = {r["name"] for r in conn_ro.execute("PRAGMA table_info(files)").fetchall()}
                has_v3 = {"mtime_ns", "size"}.issubset(fcols)
            if has_v3:
                rows = conn_ro.execute(
                    f"SELECT path, mtime, mtime_ns, size FROM files WHERE {where_clause}"
                ).fetchall()
                db_meta = {
                    str(r["path"]): (float(r["mtime"] or 0.0), int(r["mtime_ns"] or 0), int(r["size"] or 0))
                    for r in rows
                }
            else:
                rows = conn_ro.execute(
                    f"SELECT path, mtime FROM files WHERE {where_clause}"
                ).fetchall()
                db_meta = {str(r["path"]): (float(r["mtime"] or 0.0), 0, -1) for r in rows}
    except FileNotFoundError:
        return {"synced": 0, "removed": 0}
    except sqlite3.DatabaseError as exc:
        if _is_corruption_error(exc):
            return {"synced": 0, "removed": 0}
        sys.stderr.write(f"[mnemosine] Dirty-check skipped ({db_path.name}): {exc}\n")
        _DIRTY_CHECK_CACHE[cache_key] = now_mono
        return {"synced": 0, "removed": 0}

    modified_or_new: list[tuple[Path, str, str]] = []
    active_paths: set[str] = set()
    for fp, rel, comp, st_size, st_mtime_ns, st_mtime in candidates_stat:
        active_paths.add(rel)
        meta = db_meta.get(rel)
        if meta is None:
            modified_or_new.append((fp, rel, comp))
            continue
        db_mtime, db_mtime_ns, db_size = meta
        if db_size != st_size:
            modified_or_new.append((fp, rel, comp))
        elif db_mtime_ns > 0 and st_mtime_ns != db_mtime_ns:
            modified_or_new.append((fp, rel, comp))
        elif db_mtime_ns == 0 and abs(st_mtime - db_mtime) > 1e-3:
            modified_or_new.append((fp, rel, comp))

    deleted = set(db_meta.keys()) - active_paths
    if not modified_or_new and not deleted:
        _DIRTY_CHECK_CACHE[cache_key] = now_mono
        return {"synced": 0, "removed": 0}

    synced_count = 0
    removed_count = 0
    try:
        invalidate_ro_pool(db_path)
        conn_w = connect_db(db_path, timeout=db_timeout)
        try:
            if deleted:
                try:
                    safe_removed = _check_purge_guard(conn_w, candidates, is_personal, prune=False)
                except RuntimeError as pg_exc:
                    sys.stderr.write(f"[mnemosine] Dirty-check purge skipped: {pg_exc}\n")
                    safe_removed = set()
                if safe_removed:
                    with write_tx(conn_w):
                        for r_del in safe_removed:
                            conn_w.execute("DELETE FROM chunks WHERE path = ?", (r_del,))
                            conn_w.execute("DELETE FROM files WHERE path = ?", (r_del,))
                    removed_count = len(safe_removed)
            for fp, rel, comp in modified_or_new:
                with fsio.file_lock(fp, timeout=db_timeout):
                    changed, _ = index_file(conn_w, fp, rel, comp, cfg, force=False, use_embeddings=use_embeddings)
                if changed:
                    synced_count += 1
            if synced_count or removed_count:
                with write_tx(conn_w):
                    _apply_supersedes(conn_w)
        finally:
            conn_w.close()
    except (sqlite3.OperationalError, sqlite3.DatabaseError, OSError, PermissionError) as exc:
        sys.stderr.write(f"[mnemosine] Dirty-check fail-soft ({db_path.name}): {exc}\n")
        _DIRTY_CHECK_CACHE[cache_key] = now_mono
        return {"synced": synced_count, "removed": removed_count, "fail_soft": True}

    _DIRTY_CHECK_CACHE[cache_key] = time.monotonic()
    return {"synced": synced_count, "removed": removed_count}


def _record_usage(items: list[dict], db_path: Path, personal_db_path: Path) -> None:
    if not items:
        return
    pub_ids = sorted({int(r["id"]) for r in items if r.get("compartment") != "personal" and int(r["id"]) > 0})
    priv_ids = sorted({int(r["id"]) for r in items if r.get("compartment") == "personal" and int(r["id"]) > 0})
    today_str = datetime.now().strftime("%Y-%m-%d")

    for target_db, id_list in ((db_path, pub_ids), (personal_db_path, priv_ids)):
        if not id_list or not target_db.exists():
            continue
        try:
            if target_db.is_file() and target_db.stat().st_size == 0:
                continue
            conn = sqlite3.connect(str(target_db), timeout=5.0, isolation_level=None)
            try:
                conn.execute("PRAGMA busy_timeout=5000;")
                jm_row = conn.execute("PRAGMA journal_mode;").fetchone()
                jm = str(jm_row[0]).lower() if jm_row else ""
                conn.execute("PRAGMA synchronous=NORMAL;" if jm == "wal" else "PRAGMA synchronous=FULL;")
                ph = ",".join("?" for _ in id_list)
                with write_tx(conn):
                    conn.execute(
                        f"UPDATE chunks SET access_count = access_count + 1, last_accessed = ? WHERE id IN ({ph})",
                        [today_str, *id_list],
                    )
            finally:
                conn.close()
        except (sqlite3.OperationalError, sqlite3.DatabaseError) as e:
            sys.stderr.write(f"[mnemosine] Usage tracking skipped (read-only/locked): {e}\n")


_VALIDITY_RANK = {"active": 3, "pending": 2, "historical": 1, "superseded": 0}


def search(
    query: str,
    compartments: list[str] | None = None,
    include_personal: bool = False,
    top_k: int = 5,
    use_embeddings: bool | None = None,
    max_tokens: int | None = None,
    max_per_file: int | None = 2,
    record_usage: bool = True,
    include_superseded: bool = False,
    include_history: bool = False,
    score_gap_ratio: float | None = 0.42,
    score_floor: float = 0.28,
    min_keep_before_gap: int = 2,
    dirty_cooldown: float | None = None,
    cfg: dict | None = None,
    db_path: Path | None = None,
    personal_db_path: Path | None = None,
    _preview_only: bool = False,
) -> list[dict]:
    cfg = cfg or load_config()
    if include_personal and not bool(cfg.get("allow_personal_read", False)):
        raise PermissionError("Personal compartment read is disabled in configuration.")
    target_db = db_path or cfg["db_path"]
    target_priv_db = personal_db_path or cfg["personal_db_path"]
    use_emb = cfg.get("use_embeddings", False) if use_embeddings is None else use_embeddings

    if compartments:
        allowed = [c for c in compartments if c in COMPARTMENTS_ALL]
    else:
        allowed = list(COMPARTMENTS_ALL if include_personal else COMPARTMENTS_PUBLIC)

    if not include_personal:
        allowed = [c for c in allowed if c != "personal"]
    if not allowed:
        return []

    pub_allowed = [c for c in allowed if c != "personal"]
    priv_requested = include_personal and ("personal" in allowed)

    if (pub_allowed and not target_db.exists()) or (priv_requested and not target_priv_db.exists()):
        index_all(cfg=cfg, db_path=target_db, personal_db_path=target_priv_db, use_embeddings=use_emb)
    else:
        if pub_allowed and target_db.exists():
            _sync_dirty_files_if_needed(
                target_db, False, cfg, use_embeddings=use_emb, cooldown_sec=dirty_cooldown
            )
        if priv_requested and target_priv_db.exists():
            _sync_dirty_files_if_needed(
                target_priv_db, True, cfg, use_embeddings=use_emb, cooldown_sec=dirty_cooldown
            )

    tokens = _tokenize_query(query)
    q_vec = None
    if use_emb:
        q_embs = get_embeddings([query], cfg)
        if q_embs and q_embs[0]:
            q_vec = _l2_normalize(q_embs[0])

    t0 = time.perf_counter()
    results: list[dict] = []
    if pub_allowed and target_db.exists():
        for attempt in range(2):
            try:
                with _acquire_readonly_db(target_db) as conn_pub:
                    results.extend(_search_conn(conn_pub, pub_allowed, tokens, q_vec, preview_only=_preview_only))
                break
            except FileNotFoundError:
                break
            except sqlite3.DatabaseError as exc:
                if attempt == 0 and _recover_corrupt_db_if_needed(target_db, exc, cfg, target_db, target_priv_db):
                    continue
                raise

    if priv_requested and target_priv_db.exists():
        for attempt in range(2):
            try:
                with _acquire_readonly_db(target_priv_db) as conn_priv:
                    results.extend(_search_conn(conn_priv, ["personal"], tokens, q_vec, preview_only=_preview_only))
                break
            except FileNotFoundError:
                break
            except sqlite3.DatabaseError as exc:
                if attempt == 0 and _recover_corrupt_db_if_needed(target_priv_db, exc, cfg, target_db, target_priv_db):
                    continue
                raise

    allow_superseded = bool(include_history or include_superseded)
    if not allow_superseded:
        results = [r for r in results if r.get("validity") != "superseded"]
    if not include_history:
        has_strong_active = any(r.get("validity") == "active" and r.get("score", 0.0) >= 0.30 for r in results)
        if has_strong_active:
            results = [
                r
                for r in results
                if r.get("validity") not in ("historical", "pending")
                or (r.get("validity") == "pending" and bool(r.get("supersedes")))
            ]

    results.sort(
        key=lambda x: (
            x["score"],
            _VALIDITY_RANK.get(x.get("validity", "active"), 1),
            x.get("doc_date") or "",
            x["id"],
        ),
        reverse=True,
    )

    chosen: list[dict] = []
    per_file: dict[str, int] = {}
    char_budget = (max_tokens * 4) if max_tokens is not None else None
    used_chars = 0
    top_score = results[0]["score"] if results else 0.0
    eff_gap_ratio = None if allow_superseded else score_gap_ratio

    for r in results:
        if chosen and (not allow_superseded) and r["score"] < 0.08:
            break
        if (
            eff_gap_ratio is not None
            and len(per_file) >= min_keep_before_gap
            and top_score >= 0.55
            and r["score"] < max(score_floor, top_score * eff_gap_ratio)
        ):
            break
        p = r["path"]
        if max_per_file is not None and per_file.get(p, 0) >= max_per_file:
            continue
        t_len = len(r["text"])
        if char_budget is not None and chosen and (used_chars + t_len > char_budget):
            continue
        chosen.append(r)
        per_file[p] = per_file.get(p, 0) + 1
        used_chars += t_len
        if len(chosen) >= top_k:
            break

    if record_usage and chosen:
        _record_usage(chosen, target_db, target_priv_db)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    _log_retrieval_event(cfg, "search", query, allowed, chosen, elapsed_ms)
    return chosen


def search_index(
    query: str,
    compartments: list[str] | None = None,
    include_personal: bool = False,
    top_k: int = 8,
    max_per_file: int | None = 2,
    use_embeddings: bool | None = None,
    include_history: bool = False,
    cfg: dict | None = None,
    db_path: Path | None = None,
    personal_db_path: Path | None = None,
) -> list[dict]:
    """Step 1 (Progressive Disclosure): returns compact index entries (~40-60 tokens/item)."""
    cfg = cfg or load_config()
    if include_personal and not bool(cfg.get("allow_personal_read", False)):
        raise PermissionError("Personal compartment read is disabled in configuration.")
    raw = search(
        query,
        compartments=compartments,
        include_personal=include_personal,
        top_k=top_k,
        use_embeddings=use_embeddings,
        max_tokens=None,
        max_per_file=max_per_file,
        record_usage=False,
        include_superseded=include_history,
        include_history=include_history,
        cfg=cfg,
        db_path=db_path,
        personal_db_path=personal_db_path,
        _preview_only=True,
    )
    index_items = []
    for r in raw:
        preview = " ".join(r["text"].splitlines()).strip()[:70]
        index_items.append(
            {
                "id": r["id"],
                "uid": r.get("uid", ""),
                "compartment": r["compartment"],
                "score": r["score"],
                "path": r["path"],
                "lines": r["lines"],
                "heading": r["heading"][:70],
                "validity": r["validity"],
                "scope": r["scope"],
                "doc_date": r["doc_date"],
                "preview": preview,
            }
        )
    return index_items


def _fetch_details_from_db(
    conn: sqlite3.Connection,
    int_ids: list[int],
    uids: list[str],
    allowed: list[str],
) -> list[dict]:
    if (not int_ids and not uids) or not allowed:
        return []
    c_ph = ",".join("?" for _ in allowed)
    clauses: list[str] = []
    params: list[object] = []
    if int_ids:
        clauses.append(f"id IN ({','.join('?' for _ in int_ids)})")
        params.extend(int_ids)
    if uids:
        clauses.append(f"chunk_uid IN ({','.join('?' for _ in uids)})")
        params.extend(uids)
    params.extend(allowed)
    rows = conn.execute(
        f"""
        SELECT id, chunk_uid, path, compartment, heading, line_start, line_end, doc_date,
               validity, scope, access_count, utility, supersedes, text
        FROM chunks
        WHERE ({' OR '.join(clauses)}) AND compartment IN ({c_ph})
        """,
        params,
    ).fetchall()
    out = []
    for r in rows:
        out.append(
            {
                "id": r["id"],
                "uid": r["chunk_uid"] or "",
                "path": r["path"],
                "compartment": r["compartment"],
                "heading": r["heading"],
                "lines": f"{r['line_start']}-{r['line_end']}",
                "doc_date": r["doc_date"],
                "validity": r["validity"],
                "scope": r["scope"] or "global_rule",
                "access_count": int(r["access_count"] or 0),
                "utility": round(float(r["utility"] if r["utility"] is not None else 1.0), 3),
                "supersedes": r["supersedes"] or "",
                "score": 1.0,
                "text": r["text"],
            }
        )
    return out


def _recover_corrupt_db_if_needed(
    db_file: Path,
    exc: Exception,
    cfg: dict,
    target_db: Path,
    target_priv_db: Path,
) -> bool:
    if not _is_corruption_error(exc):
        return False
    if not Path(cfg["memory_dir"]).exists():
        return False
    need_rebuild = False
    invalidate_ro_pool(db_file)
    with fsio.file_lock(db_file):
        if not db_file.exists():
            need_rebuild = True
        elif db_file.is_file() and db_file.stat().st_size == 0:
            q_dest = fsio.quarantine_file(db_file, suffix="empty")
            sys.stderr.write(
                f"[mnemosine] Recovered empty DB {db_file.name} -> {q_dest.name if q_dest else 'none'} ({exc}).\n"
            )
            need_rebuild = True
        else:
            # Re-verify under lock so a concurrent process cannot quarantine an already-rebuilt DB.
            still_corrupt = False
            try:
                chk_conn = sqlite3.connect(str(db_file), timeout=15)
                try:
                    chk = chk_conn.execute("PRAGMA quick_check(1);").fetchone()
                    if chk is None or str(chk[0]).lower() != "ok":
                        still_corrupt = True
                finally:
                    chk_conn.close()
            except sqlite3.DatabaseError as chk_exc:
                still_corrupt = _is_corruption_error(chk_exc)
            if still_corrupt:
                q_dest = fsio.quarantine_file(db_file, suffix="corrupt")
                sys.stderr.write(
                    f"[mnemosine] Recovered corrupt DB {db_file.name} -> {q_dest.name if q_dest else 'none'} ({exc}).\n"
                )
                need_rebuild = True
    if need_rebuild:
        index_all(cfg=cfg, db_path=target_db, personal_db_path=target_priv_db, force=False)
    return True


def get_details(
    ids: list[int | str],
    include_personal: bool = False,
    max_tokens: int = 2000,
    dirty_cooldown: float | None = None,
    use_embeddings: bool | None = None,
    cfg: dict | None = None,
    db_path: Path | None = None,
    personal_db_path: Path | None = None,
) -> list[dict]:
    """Step 2 (Progressive Disclosure): fetches lossless full text for int or namespaced chunk IDs.

    Bare positive integers always resolve against the **public** DB, because both
    partitions use independent AUTOINCREMENT ids and a bare integer must never
    silently switch compartments. `personal` chunks are addressed with `priv:`
    UIDs (fail-closed); a bare integer only falls back to the personal DB when no
    public chunk holds that id and personal reads are explicitly enabled.
    """
    cfg = cfg or load_config()
    allow_priv = bool(cfg.get("allow_personal_read", False))
    if include_personal and not allow_priv:
        raise PermissionError("Personal compartment read is disabled in configuration.")
    target_db = db_path or cfg["db_path"]
    target_priv_db = personal_db_path or cfg["personal_db_path"]
    use_emb = bool(cfg.get("use_embeddings", False)) if use_embeddings is None else use_embeddings

    parsed_reqs: list[tuple[str, int | str]] = []
    seen_keys: set[tuple[str, int | str]] = set()
    for raw_id in ids:
        if isinstance(raw_id, bool):
            continue
        if isinstance(raw_id, int) and raw_id > 0:
            # Ambiguous across partitions: public DB wins, personal only via `priv:` UIDs
            # (or as an unambiguous fallback below).
            key = ("int_pub", raw_id)
        elif isinstance(raw_id, str):
            m_u = _UID_REF_RE.match(raw_id.strip())
            if not m_u:
                continue
            prefix = m_u.group(1)
            if prefix == "priv" and not (include_personal and allow_priv):
                raise PermissionError("Personal compartment read requires include_personal=True and allow_personal_read.")
            key = ("uid_priv" if prefix == "priv" else "uid_pub", raw_id.strip())
        else:
            continue
        if key not in seen_keys:
            seen_keys.add(key)
            parsed_reqs.append(key)
        if len(parsed_reqs) >= 10:
            break
    if not parsed_reqs:
        return []

    pub_ints = [int(v) for k, v in parsed_reqs if k == "int_pub"]
    pub_uids = [str(v) for k, v in parsed_reqs if k == "uid_pub"]
    priv_uids = [str(v) for k, v in parsed_reqs if k == "uid_priv"]

    found_pub_int: dict[int, dict] = {}
    found_pub_uid: dict[str, dict] = {}
    found_priv_int: dict[int, dict] = {}
    found_priv_uid: dict[str, dict] = {}

    if (pub_ints or pub_uids) and target_db.exists():
        _sync_dirty_files_if_needed(
            target_db, False, cfg, use_embeddings=use_emb, cooldown_sec=dirty_cooldown
        )
        for attempt in range(2):
            try:
                with _acquire_readonly_db(target_db) as conn_pub:
                    for item in _fetch_details_from_db(conn_pub, pub_ints, pub_uids, list(COMPARTMENTS_PUBLIC)):
                        found_pub_int[item["id"]] = item
                        if item.get("uid"):
                            found_pub_uid[item["uid"]] = item
                break
            except FileNotFoundError:
                break
            except sqlite3.DatabaseError as exc:
                if attempt == 0 and _recover_corrupt_db_if_needed(target_db, exc, cfg, target_db, target_priv_db):
                    continue
                raise

    # Unambiguous personal fallback: a bare integer that matches no public chunk.
    priv_fallback_ints = [i for i in pub_ints if i not in found_pub_int]
    priv_ints = list(priv_fallback_ints) if (include_personal and allow_priv) else []

    if (priv_ints or priv_uids) and target_priv_db.exists():
        _sync_dirty_files_if_needed(
            target_priv_db, True, cfg, use_embeddings=use_emb, cooldown_sec=dirty_cooldown
        )
        for attempt in range(2):
            try:
                with _acquire_readonly_db(target_priv_db) as conn_priv:
                    for item in _fetch_details_from_db(conn_priv, priv_ints, priv_uids, ["personal"]):
                        found_priv_int[item["id"]] = item
                        if item.get("uid"):
                            found_priv_uid[item["uid"]] = item
                break
            except FileNotFoundError:
                break
            except sqlite3.DatabaseError as exc:
                if attempt == 0 and _recover_corrupt_db_if_needed(target_priv_db, exc, cfg, target_db, target_priv_db):
                    continue
                raise

    ordered: list[dict] = []
    char_budget = max(200, max_tokens) * 4
    used_chars = 0
    for kind, val in parsed_reqs:
        item = None
        if kind == "int_pub":
            item = found_pub_int.get(int(val))
            if item is None and int(val) in found_priv_int:
                item = found_priv_int[int(val)]
                sys.stderr.write(
                    f"[mnemosine] Bare chunk id {val} resolved from the personal DB because the "
                    "public DB has no such id; prefer `priv:` UIDs to avoid ambiguity.\n"
                )
        elif kind == "uid_pub":
            item = found_pub_uid.get(str(val))
        else:
            item = found_priv_uid.get(str(val))
        if not item:
            continue
        t_len = len(item["text"])
        if ordered and (used_chars + t_len > char_budget):
            continue
        ordered.append(item)
        used_chars += t_len

    if ordered:
        _record_usage(ordered, target_db, target_priv_db)

    return ordered


_GUIDANCE_REGISTERS = ("academic", "technical", "informal")
_REGISTER_QUERY_TERMS = {
    "academic": "essay report writing prose style academic",
    "technical": "technical documentation architecture code cli",
    "informal": "informal casual voice natural tone",
}


def _stored_rel_path(path: Path, cfg: dict) -> str:
    """Matches chunks.path format even when memory_dir lives outside workspace_root."""
    p_res = Path(path).resolve()
    ws_root = Path(cfg["workspace_root"]).resolve()
    if p_res.is_relative_to(ws_root):
        return p_res.relative_to(ws_root).as_posix()
    mem_dir = Path(cfg["memory_dir"]).resolve()
    if p_res.is_relative_to(mem_dir):
        return p_res.relative_to(mem_dir).as_posix()
    return p_res.name


def get_task_guidance(
    task: str,
    compartments: list[str] | None = None,
    max_pairs: int = 3,
    max_antibodies: int = 3,
    max_tokens: int = 700,
    dirty_cooldown: float | None = None,
    record_state: bool = True,
    conversation_id: str = "",
    register: str | None = None,
    max_style_rules: int | None = None,
    cfg: dict | None = None,
    db_path: Path | None = None,
) -> dict:
    """Active Layer 5 feedback: retrieves relevant DPO pairs, antibodies, and optional register style rules."""
    norm_reg: str | None = None
    if register is not None and str(register).strip():
        cand_reg = str(register).strip().lower()
        if cand_reg not in _GUIDANCE_REGISTERS:
            raise ValueError(f"Invalid register {register!r}; expected one of {_GUIDANCE_REGISTERS}")
        norm_reg = cand_reg
    style_limit = int(max_style_rules) if max_style_rules is not None else (2 if norm_reg else 0)
    cfg = cfg or load_config()
    target_db = db_path or cfg["db_path"]
    if not target_db.exists():
        if db_path is None:
            index_all(cfg=cfg, db_path=target_db, personal_db_path=cfg["personal_db_path"])
        else:
            return {"task": task, "register": norm_reg, "dpo_pairs": [], "antibodies": [], "style_rules": [], "tokens_est": 0}
    else:
        _sync_dirty_files_if_needed(target_db, False, cfg, cooldown_sec=dirty_cooldown)

    allowed = [c for c in (compartments or COMPARTMENTS_PUBLIC) if c in COMPARTMENTS_PUBLIC]
    if not allowed:
        return {"task": task, "register": norm_reg, "dpo_pairs": [], "antibodies": [], "style_rules": [], "tokens_est": 0}

    dpo_path = Path(cfg["dpo_dataset_path"]).resolve() if "dpo_dataset_path" in cfg else (Path(cfg["memory_dir"]) / "technical" / "dpo_dataset.jsonl").resolve()
    anti_path = Path(cfg["antibodies_path"]).resolve() if "antibodies_path" in cfg else (Path(cfg["memory_dir"]) / "technical" / "antibodies.md").resolve()
    dpo_rel = _stored_rel_path(dpo_path, cfg)
    anti_rel = _stored_rel_path(anti_path, cfg)

    query_text = f"{task} {_REGISTER_QUERY_TERMS[norm_reg]}" if norm_reg else task
    tokens = _tokenize_query(query_text)
    style_rows: list = []
    style_bm25: dict[int, float] = {}
    try:
        with _acquire_readonly_db(target_db) as conn:
            c_ph = ",".join("?" for _ in allowed)
            bm25_scores: dict[int, float] = {}
            if tokens:
                fts_expr = _fts_expr(tokens)
                try:
                    sql_fts = f"""
                        SELECT c.id, bm25(chunks_fts) AS bscore
                        FROM chunks_fts
                        JOIN chunks c ON chunks_fts.rowid = c.id
                        WHERE chunks_fts MATCH ?
                          AND c.compartment IN ({c_ph})
                          AND c.validity = 'active'
                          AND LOWER(c.path) NOT LIKE '%inbox%'
                          AND (c.path = ? OR c.path = ?)
                        ORDER BY bscore ASC
                        LIMIT 40
                    """
                    for r in conn.execute(sql_fts, [fts_expr, *allowed, dpo_rel, anti_rel]).fetchall():
                        bm25_scores[r["id"]] = max(0.0, -float(r["bscore"]))
                except sqlite3.OperationalError as e:
                    sys.stderr.write(f"[mnemosine] L5 FTS warning: {e}\n")

            sel_cols = "id, path, compartment, heading, line_start, line_end, validity, utility, text"
            if bm25_scores:
                id_list = list(bm25_scores.keys())
                id_ph = ",".join("?" for _ in id_list)
                rows = conn.execute(
                    f"SELECT {sel_cols} FROM chunks WHERE id IN ({id_ph}) AND compartment IN ({c_ph}) AND validity = 'active' AND LOWER(path) NOT LIKE '%inbox%'",
                    [*id_list, *allowed],
                ).fetchall()
            elif not tokens:
                rows = conn.execute(
                    f"""
                    SELECT {sel_cols} FROM chunks
                    WHERE compartment IN ({c_ph})
                      AND validity = 'active'
                      AND LOWER(path) NOT LIKE '%inbox%'
                      AND (path = ? OR path = ?)
                    LIMIT 20
                    """,
                    [*allowed, dpo_rel, anti_rel],
                ).fetchall()
            else:
                rows = []

            if style_limit > 0 and "style" in allowed:
                if tokens:
                    try:
                        for r in conn.execute(
                            """
                            SELECT c.id, bm25(chunks_fts) AS bscore
                            FROM chunks_fts
                            JOIN chunks c ON chunks_fts.rowid = c.id
                            WHERE chunks_fts MATCH ?
                              AND c.compartment = 'style'
                              AND c.validity = 'active'
                              AND LOWER(c.path) NOT LIKE '%inbox%'
                            ORDER BY bscore ASC
                            LIMIT 20
                            """,
                            [_fts_expr(tokens)],
                        ).fetchall():
                            style_bm25[r["id"]] = max(0.0, -float(r["bscore"]))
                    except sqlite3.OperationalError as e:
                        sys.stderr.write(f"[mnemosine] L5 style FTS warning: {e}\n")
                if style_bm25:
                    s_ids = list(style_bm25.keys())
                    s_ph = ",".join("?" for _ in s_ids)
                    style_rows = conn.execute(
                        f"SELECT {sel_cols} FROM chunks WHERE id IN ({s_ph}) AND compartment = 'style' AND validity = 'active' AND LOWER(path) NOT LIKE '%inbox%'",
                        s_ids,
                    ).fetchall()
                else:
                    style_rows = conn.execute(
                        f"SELECT {sel_cols} FROM chunks WHERE compartment = 'style' AND validity = 'active' AND LOWER(path) NOT LIKE '%inbox%' ORDER BY COALESCE(utility, 1.0) DESC, id ASC LIMIT 12"
                    ).fetchall()
    except FileNotFoundError:
        return {"task": task, "register": norm_reg, "dpo_pairs": [], "antibodies": [], "style_rules": [], "tokens_est": 0}

    max_bm = max(bm25_scores.values()) if bm25_scores else 1.0
    if max_bm <= 1e-9:
        max_bm = 1.0

    tok_set = set(tokens)
    scored_dpo = []
    scored_anti = []
    for r in rows:
        cid = r["id"]
        bm_norm = (bm25_scores.get(cid, 0.0) / max_bm) if cid in bm25_scores else 0.1
        head_norm = normalize_text(r["heading"] + " " + r["text"][:200])
        hits = sum(1 for t in tok_set if t in head_norm)
        if tok_set and cid not in bm25_scores and hits == 0:
            continue
        util = max(0.3, min(2.0, float(r["utility"] if r["utility"] is not None else 1.0)))
        sc = (0.85 * bm_norm + min(0.15, 0.04 * hits)) * util
        entry = {
            "id": cid,
            "path": r["path"],
            "compartment": r["compartment"],
            "lines": f"{r['line_start']}-{r['line_end']}",
            "heading": r["heading"],
            "utility": round(util, 3),
            "score": round(sc, 4),
            "text": r["text"],
        }
        if r["path"] == dpo_rel or r["path"].lower().endswith(f"/{dpo_path.name.lower()}"):
            scored_dpo.append(entry)
        else:
            scored_anti.append(entry)

    scored_dpo.sort(key=lambda x: x["score"], reverse=True)
    scored_anti.sort(key=lambda x: x["score"], reverse=True)

    char_budget = max(200, max_tokens) * 4
    used_chars = 0
    dpo_out: list[dict] = []
    anti_out: list[dict] = []

    for item in scored_anti[:max_antibodies]:
        t_len = len(item["text"])
        if (dpo_out or anti_out) and used_chars + t_len > char_budget:
            continue
        anti_out.append(item)
        used_chars += t_len

    for item in scored_dpo[:max_pairs]:
        t_len = len(item["text"])
        if (dpo_out or anti_out) and used_chars + t_len > char_budget:
            continue
        dpo_out.append(item)
        used_chars += t_len

    style_out: list[dict] = []
    if style_rows and style_limit > 0:
        max_sbm = max(style_bm25.values()) if style_bm25 else 1.0
        max_sbm = 1.0 if max_sbm <= 1e-9 else max_sbm
        scored_style = []
        for r in style_rows:
            cid = r["id"]
            bm_norm = (style_bm25.get(cid, 0.0) / max_sbm) if cid in style_bm25 else 0.1
            util = max(0.3, min(2.0, float(r["utility"] if r["utility"] is not None else 1.0)))
            scored_style.append({
                "id": cid, "path": r["path"], "compartment": "style",
                "lines": f"{r['line_start']}-{r['line_end']}", "heading": r["heading"],
                "utility": round(util, 3), "score": round(bm_norm * util, 4), "text": r["text"],
            })
        scored_style.sort(key=lambda x: x["score"], reverse=True)
        for item in scored_style[:style_limit]:
            t_len = len(item["text"])
            if (dpo_out or anti_out or style_out) and used_chars + t_len > char_budget:
                continue
            style_out.append(item)
            used_chars += t_len

    if record_state and (anti_out or dpo_out or style_out):
        try:
            save_l5_guidance_state(
                [{"id": x["id"], "compartment": x["compartment"]} for x in [*anti_out, *dpo_out, *style_out]],
                cfg=cfg,
                db_path=target_db,
                conversation_id=conversation_id,
            )
        except Exception as exc:
            sys.stderr.write(f"[mnemosine] L5 state save skipped: {exc}\n")

    return {
        "task": task,
        "register": norm_reg,
        "dpo_pairs": dpo_out,
        "antibodies": anti_out,
        "style_rules": style_out,
        "tokens_est": used_chars // 4,
    }


def _write_runtime_meta(rt_dir: Path, cfg: dict | None = None, db_path: Path | None = None) -> None:
    meta_path = rt_dir / "runtime_meta.json"
    if meta_path.exists():
        return
    try:
        if db_path is not None:
            target_db = Path(db_path).resolve()
        elif cfg is not None and cfg.get("db_path"):
            target_db = Path(cfg["db_path"]).resolve()
        else:
            return
        rt_dir.mkdir(parents=True, exist_ok=True)
        fsio.atomic_write_text(meta_path, json.dumps({"db_path": str(target_db)}, ensure_ascii=False))
    except OSError:
        pass


def save_l5_guidance_state(
    chunk_entries: list[int] | list[dict],
    state_path: Path | None = None,
    cfg: dict | None = None,
    db_path: Path | None = None,
    conversation_id: str = "",
) -> Path | None:
    """Persists chunk IDs + compartments served by get_task_guidance for scoped L5 utility feedback."""
    if os.environ.get("MNEMOSINE_NO_HOOK_STATE") == "1" and state_path is None:
        return None
    sp = Path(state_path) if state_path is not None else (resolve_runtime_dir(cfg, db_path) / "l5_state.json")
    items: list[dict] = []
    for entry in chunk_entries:
        if isinstance(entry, dict):
            cid = entry.get("id")
            comp = str(entry.get("compartment") or "").strip().lower()
            if isinstance(cid, int) and cid > 0:
                items.append({"id": cid, "compartment": comp})
        elif isinstance(entry, int) and entry > 0:
            items.append({"id": entry, "compartment": ""})
        if len(items) >= 10:
            break
    with fsio.file_lock(sp):
        data: dict = {}
        if sp.exists():
            try:
                loaded = json.loads(sp.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, json.JSONDecodeError):
                data = {}
        data["last_l5_guidance"] = {
            "items": items,
            "chunk_ids": [it["id"] for it in items],
            "conversation_id": str(conversation_id or ""),
            "epoch": int(time.time()),
            "applied": False,
        }
        fsio.atomic_write_text(sp, json.dumps(data, ensure_ascii=False, indent=2))
    _write_runtime_meta(sp.parent, cfg=cfg, db_path=db_path)
    return sp


def apply_recent_l5_feedback(
    ok: bool,
    *,
    state_path: Path | None = None,
    db_path: Path | None = None,
    cfg: dict | None = None,
    compartments: list[str] | None = None,
    conversation_id: str = "",
    db_timeout: float = 15.0,
    window_sec: int = 1800,
) -> list[dict]:
    """Adjusts utility (+0.05 PASS / -0.05 FAIL) for matching unapplied L5 guidance within window_sec."""
    if os.environ.get("MNEMOSINE_NO_HOOK_STATE") == "1" and state_path is None:
        return []
    eff_cfg = cfg or load_config()
    target_db = Path(db_path) if db_path is not None else Path(eff_cfg["db_path"])
    sp = Path(state_path) if state_path is not None else (resolve_runtime_dir(eff_cfg, target_db) / "l5_state.json")
    if not sp.exists():
        return []
    adjustments: list[dict] = []
    allowed_comps = {c.strip().lower() for c in compartments if c} if compartments is not None else None
    with fsio.file_lock(sp, timeout=db_timeout):
        try:
            data = json.loads(sp.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(data, dict):
            return []
        guia = data.get("last_l5_guidance")
        if not isinstance(guia, dict) or guia.get("applied"):
            return []
        if (int(time.time()) - int(guia.get("epoch") or 0)) > window_sec:
            return []
        saved_cid = str(guia.get("conversation_id") or "")
        if conversation_id and saved_cid and saved_cid != conversation_id:
            return []
        raw_items = guia.get("items")
        if isinstance(raw_items, list):
            items = [
                {"id": int(it["id"]), "compartment": str(it.get("compartment") or "").strip().lower()}
                for it in raw_items
                if isinstance(it, dict) and isinstance(it.get("id"), int) and it["id"] > 0
            ]
        else:
            items = [
                {"id": int(cid), "compartment": ""}
                for cid in (guia.get("chunk_ids") or [])
                if isinstance(cid, int) and cid > 0
            ]
        applied_ids = {int(x) for x in (guia.get("applied_ids") or []) if isinstance(x, int)}
        pending_items = [it for it in items if it["id"] not in applied_ids]
        if allowed_comps is not None:
            matched = [it for it in pending_items if not it["compartment"] or it["compartment"] in allowed_comps]
            if not matched:
                return []
        else:
            matched = pending_items
        if not matched:
            return []
        delta = 0.05 if ok else -0.05
        for it in matched:
            try:
                adjustments.append(
                    record_l5_utility(it["id"], delta, cfg=eff_cfg, db_path=target_db, db_timeout=db_timeout)
                )
                applied_ids.add(it["id"])
            except (ValueError, FileNotFoundError):
                continue
        guia["applied_ids"] = sorted(applied_ids)
        guia["applied"] = all(it["id"] in applied_ids for it in items)
        guia["outcome_ok"] = bool(ok)
        guia["delta_applied"] = delta
        data["last_l5_guidance"] = guia
        fsio.atomic_write_text(sp, json.dumps(data, ensure_ascii=False, indent=2))
    return adjustments


def record_l5_utility(
    chunk_id: int,
    delta: float,
    cfg: dict | None = None,
    db_path: Path | None = None,
    db_timeout: float = 15.0,
) -> dict:
    """Adjusts chunk utility weight in public DB within clamped [0.3, 2.0]."""
    cfg = cfg or load_config()
    target_db = db_path or cfg["db_path"]
    if not target_db.exists():
        raise FileNotFoundError(f"Public DB not found: {target_db}")
    # Hook-driven feedback calls this in a loop; skip the O(db) quick_check.
    conn = connect_db(target_db, timeout=db_timeout, verify=False)
    try:
        with write_tx(conn):
            cur = conn.execute(
                "UPDATE chunks SET utility = ROUND(MAX(0.3, MIN(2.0, COALESCE(utility, 1.0) + ?)), 4) WHERE id = ?",
                (float(delta), chunk_id),
            )
            if cur.rowcount == 0:
                raise ValueError(f"Chunk not found: {chunk_id}")
        row = conn.execute("SELECT utility FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
        new_val = float(row["utility"])
    finally:
        conn.close()
    return {"id": chunk_id, "utility": new_val}


def _extract_existing_antibody_symptoms(existing_txt: str) -> set[str]:
    """Extracts normalized Symptom-column strings from ANT-* markdown table rows."""
    row_re = re.compile(r"^\|\s*ANT-[A-Za-z0-9\-]+\s*\|\s*[^|]+?\s*\|\s*([^|]+?)\s*\|")
    syms: set[str] = set()
    for raw in existing_txt.splitlines():
        m = row_re.match(raw.strip())
        if not m:
            continue
        sym_raw = m.group(1).strip()
        sym_norm = normalize_text(sym_raw)
        if sym_norm:
            syms.add(sym_norm)
        if ": " in sym_raw:
            sub_norm = normalize_text(sym_raw.split(": ", 1)[1].strip())
            if sub_norm:
                syms.add(sub_norm)
    return syms


def _resolve_inbox_dest(compartment: str, cfg: dict) -> Path:
    inbox_map = cfg.get("inbox_by_compartment") or {}
    if compartment in inbox_map:
        return Path(inbox_map[compartment])
    return (cfg["memory_dir"] / compartment / "inbox.md").resolve()


def save_fact(
    compartment: str,
    project: str,
    fact_type: str,
    content: str,
    validity: str = "active",
    scope: str = "one_off",
    supersedes: str = "",
    rule: str = "",
    initial_utility: float | None = None,
    cfg: dict | None = None,
    db_path: Path | None = None,
    personal_db_path: Path | None = None,
    use_embeddings: bool | None = None,
) -> dict:
    cfg = cfg or load_config()
    if compartment not in COMPARTMENTS_ALL:
        raise ValueError(f"Invalid compartment: {compartment}")
    if scope not in VALID_SCOPES:
        raise ValueError(f"Invalid scope: {scope}")
    if validity not in ("active", "historical", "superseded", "pending"):
        raise ValueError(f"Invalid validity: {validity}")
    if fact_type == "antibody" and compartment == "personal":
        raise ValueError("Antibodies cannot be stored in the isolated `personal` compartment.")
    if compartment == "personal" and not bool(cfg.get("allow_personal_write", False)):
        raise PermissionError("Personal compartment write is disabled in configuration.")

    target_db = db_path or cfg["db_path"]
    target_priv_db = personal_db_path or cfg["personal_db_path"]
    assert_distinct_db_paths(target_db, target_priv_db)
    use_emb = cfg.get("use_embeddings", False) if use_embeddings is None else use_embeddings

    proj_sane = sanitize_free_text(
        project, single_line=True, escape_pipes=True, escape_brackets=True, neutralize_meta=True
    )
    if _RESERVED_PROJECT_RE.match(proj_sane):
        proj_sane = f"user-{proj_sane.lstrip()}"
    cont_sane = sanitize_free_text(
        content,
        single_line=True,
        escape_pipes=(fact_type == "antibody"),
        escape_brackets=True,
        neutralize_meta=True,
    )
    sup_sane = clip_supersedes(
        sanitize_free_text(
            supersedes, single_line=True, escape_pipes=True, escape_brackets=True, neutralize_meta=True
        )
    )
    rule_sane = sanitize_free_text(
        rule, single_line=True, escape_pipes=True, escape_brackets=True, neutralize_meta=True
    )[:400]
    proj_clean, s_p = scrub_secrets(proj_sane)
    cont_clean, s_c = scrub_secrets(cont_sane)
    sup_clean, s_s = scrub_secrets(sup_sane)
    rule_clean, s_r = scrub_secrets(rule_sane)
    total_secrets = s_p + s_c + s_s + s_r
    ts = datetime.now().strftime("%Y-%m-%d %H:%M")

    ant_id = ""
    symptom_norm = ""
    if fact_type == "antibody":
        dest: Path = Path(cfg["antibodies_path"])
        comp_real, rel_mem, rel_ws = _validate_write_dest(dest, "technical", cfg, public_only=True)
        header = "# Antibodies Registry\n\n| ID | Area | Failure / Symptom | Verifiable Rule |\n|---|---|---|---|\n"
        ant_id = f"ANT-{datetime.now().strftime('%m%d%H%M')}-{uuid.uuid4().hex[:4]}"
        symptom_txt = cont_clean if proj_clean in ("consolidation", "general") else f"{proj_clean}: {cont_clean}"
        rule_txt = rule_clean or f"Registered automatically (scope: {scope})"
        if initial_utility is not None:
            init_u = round(max(0.3, min(2.0, float(initial_utility))), 4)
            if "(init_utility:" not in rule_txt.lower():
                rule_txt = f"{rule_txt} (init_utility: {init_u})"
        block = f"| {ant_id} | {compartment} | {symptom_txt} | {rule_txt} |\n"
        symptom_norm = normalize_text(cont_clean)
        dest_db = target_db
    else:
        dest = _resolve_inbox_dest(compartment, cfg)
        comp_real, rel_mem, rel_ws = _validate_write_dest(dest, compartment, cfg, public_only=False)
        header = f"# Staging Inbox ({compartment})\n> Observations awaiting review before promotion.\n\n"
        sup_part = f" | supersedes: {sup_clean}" if sup_clean else ""
        val_tag = f" [{validity}]" if validity in ("historical", "superseded", "pending") else ""
        block = f"## [{ts}] {proj_clean} ({compartment} | {fact_type} | {validity} | scope: {scope}{sup_part}){val_tag}\n- {cont_clean}\n\n"
        dest_db = target_priv_db if compartment == "personal" else target_db

    with fsio.file_lock(dest):
        if fact_type == "antibody" and dest.exists() and symptom_norm:
            existing_txt, _ = fsio.read_text_clean(dest)
            if symptom_norm in _extract_existing_antibody_symptoms(existing_txt):
                return {
                    "saved_to": rel_ws,
                    "chunks_reindexed": 0,
                    "compartment": comp_real,
                    "scope": scope,
                    "supersedes": sup_clean,
                    "target_db": dest_db.name,
                    "secrets_redacted": total_secrets,
                    "duplicate": True,
                }
        invalidate_ro_pool(dest_db)
        conn = connect_db(dest_db)
        try:
            prev_sha, start_line = _snapshot_file_for_append(dest, cfg, use_emb)
            fsio._append_unlocked(dest, block, header=header)
            n = index_appended_block(
                conn,
                dest,
                rel_ws,
                comp_real or compartment,
                cfg,
                prev_sha=prev_sha,
                start_line=start_line,
                appended_text=block,
                use_embeddings=use_emb,
                source="save_fact",
            )
            if fact_type == "antibody" and initial_utility is not None and n > 0:
                init_u = round(max(0.3, min(2.0, float(initial_utility))), 4)
                with write_tx(conn):
                    conn.execute(
                        "UPDATE chunks SET utility = ? WHERE path = ? AND (heading LIKE ? OR text LIKE ?)",
                        (init_u, rel_ws, f"%{ant_id}%", f"%{ant_id}%"),
                    )
        finally:
            conn.close()

    return {
        "saved_to": rel_ws,
        "chunks_reindexed": n,
        "compartment": comp_real,
        "scope": scope,
        "supersedes": sup_clean,
        "target_db": dest_db.name,
        "secrets_redacted": total_secrets,
    }


def save_episode(
    title: str,
    problem: str,
    discarded: str,
    decision: str,
    evidence: str,
    status: str = "active",
    cfg: dict | None = None,
    db_path: Path | None = None,
    use_embeddings: bool | None = None,
) -> dict:
    """Appends a 5-field technical Episodic Card to episodes_path and reindexes public DB."""
    if status not in ("active", "historical", "superseded"):
        raise ValueError(f"Invalid episode status: {status}")

    cfg = cfg or load_config()
    target_db = db_path or cfg["db_path"]
    use_emb = cfg.get("use_embeddings", False) if use_embeddings is None else use_embeddings

    t_clean, s1 = scrub_secrets(
        sanitize_free_text(title, single_line=True, escape_pipes=True, escape_brackets=True, neutralize_meta=True)
    )
    p_clean, s2 = scrub_secrets(sanitize_free_text(problem, single_line=True, neutralize_meta=True))
    d_clean, s3 = scrub_secrets(sanitize_free_text(discarded, single_line=True, neutralize_meta=True))
    dec_clean, s4 = scrub_secrets(sanitize_free_text(decision, single_line=True, neutralize_meta=True))
    e_clean, s5 = scrub_secrets(sanitize_free_text(evidence, single_line=True, neutralize_meta=True))
    today = datetime.now().strftime("%Y-%m-%d")

    dest = Path(cfg["episodes_path"]) if "episodes_path" in cfg else (cfg["memory_dir"] / "technical" / "episodes.md")
    comp_real, _rel_mem, rel_ws = _validate_write_dest(dest, "technical", cfg, public_only=True)

    block = (
        f"\n### [EPISODE {today}] {t_clean}\n"
        f"- **Problem:** {p_clean}\n"
        f"- **Discarded and why:** {d_clean}\n"
        f"- **Decision:** {dec_clean}\n"
        f"- **Evidence:** {e_clean}\n"
        f"- **Status:** {status} | scope: global_rule\n"
    )
    with fsio.file_lock(dest):
        invalidate_ro_pool(target_db)
        conn = connect_db(target_db)
        try:
            prev_sha, start_line = _snapshot_file_for_append(dest, cfg, use_emb)
            fsio._append_unlocked(dest, block, header="# Episodic Cards\n\n")
            n = index_appended_block(
                conn,
                dest,
                rel_ws,
                comp_real,
                cfg,
                prev_sha=prev_sha,
                start_line=start_line,
                appended_text=block,
                use_embeddings=use_emb,
                source="save_episode",
            )
        finally:
            conn.close()

    return {
        "saved_to": rel_ws,
        "chunks_reindexed": n,
        "status": status,
        "secrets_redacted": s1 + s2 + s3 + s4 + s5,
    }


def log_dpo_pair(
    prompt: str,
    rejected: str,
    chosen: str,
    category: str = "style",
    generation: str = "gen1",
    initial_utility: float | None = None,
    cfg: dict | None = None,
    db_path: Path | None = None,
    use_embeddings: bool | None = None,
) -> dict:
    if category not in COMPARTMENTS_PUBLIC:
        raise ValueError(f"Invalid DPO category: {category}")
    cfg = cfg or load_config()
    target_db = db_path or cfg["db_path"]
    use_emb = cfg.get("use_embeddings", False) if use_embeddings is None else use_embeddings

    p_clean, s1 = scrub_secrets(prompt.strip())
    r_clean, s2 = scrub_secrets(rejected.strip())
    c_clean, s3 = scrub_secrets(chosen.strip())
    p_norm = normalize_text(p_clean)
    c_norm = normalize_text(c_clean)

    dest: Path = Path(cfg["dpo_dataset_path"])
    comp_real, _rel_mem, rel_ws = _validate_write_dest(dest, "technical", cfg, public_only=True)
    with fsio.file_lock(dest):
        idx = 1
        if dest.exists():
            raw_dpo, _ = fsio.read_text_clean(dest)
            lines_nonempty = [l.strip() for l in raw_dpo.splitlines() if l.strip()]
            max_id = 0
            for raw_l in lines_nonempty:
                try:
                    prev_obj = json.loads(raw_l)
                    if isinstance(prev_obj, dict):
                        m_id = re.match(r"^dpo-(\d+)$", str(prev_obj.get("id", "")))
                        if m_id:
                            max_id = max(max_id, int(m_id.group(1)))
                        if (
                            normalize_text(str(prev_obj.get("prompt", ""))) == p_norm
                            and normalize_text(str(prev_obj.get("chosen", ""))) == c_norm
                        ):
                            return {
                                "id": str(prev_obj.get("id", "")),
                                "saved_to": rel_ws,
                                "chunks_reindexed": 0,
                                "secrets_redacted": s1 + s2 + s3,
                                "duplicate": True,
                            }
                except json.JSONDecodeError:
                    continue
            idx = max(max_id + 1, len(lines_nonempty) + 1)
        invalidate_ro_pool(target_db)
        conn = connect_db(target_db)
        try:
            obj = {
                "id": f"dpo-{idx:03d}",
                "uid": uuid.uuid4().hex[:8],
                "generation": generation,
                "date": datetime.now().strftime("%Y-%m-%d"),
                "category": category,
                "prompt": p_clean,
                "rejected": r_clean,
                "chosen": c_clean,
            }
            if initial_utility is not None:
                obj["initial_utility"] = round(max(0.3, min(2.0, float(initial_utility))), 4)
            line_out = json.dumps(obj, ensure_ascii=False) + "\n"
            prev_sha, start_line = _snapshot_file_for_append(dest, cfg, use_emb)
            fsio._append_unlocked(dest, line_out)
            n = index_appended_block(
                conn,
                dest,
                rel_ws,
                comp_real,
                cfg,
                prev_sha=prev_sha,
                start_line=start_line,
                appended_text=line_out,
                use_embeddings=use_emb,
                source="log_dpo_pair",
            )
            if initial_utility is not None and n > 0:
                init_u = round(max(0.3, min(2.0, float(initial_utility))), 4)
                with write_tx(conn):
                    conn.execute(
                        "UPDATE chunks SET utility = ? WHERE path = ? AND line_start >= ?",
                        (init_u, rel_ws, start_line),
                    )
        finally:
            conn.close()
    return {"id": obj["id"], "saved_to": rel_ws, "chunks_reindexed": n, "secrets_redacted": s1 + s2 + s3}


def drift_scan(cfg: dict | None = None) -> dict:
    """Detects broken workspace paths referenced in active public markdown notes."""
    cfg = cfg or load_config()
    mem_dir: Path = cfg["memory_dir"]
    ws_root: Path = cfg["workspace_root"]
    skip_dirs = ("backups/", "trash/", "papelera/", "personal/", "benchmarks_out/", "__pycache__/")
    files_scanned = 0
    refs_verified = 0
    resolved_extra = 0
    broken: list[dict] = []

    if not mem_dir.exists():
        return {"files_scanned": 0, "refs_verified": 0, "resolved_subproject_or_extra": 0, "broken": [], "total_broken": 0}

    mem_resolved = mem_dir.resolve()
    ws_resolved = ws_root.resolve()
    extra_roots = [Path(r).resolve() for r in (cfg.get("drift_extra_roots") or []) if r]
    ws_subdirs = [
        d for d in ws_resolved.iterdir()
        if d.is_dir() and not d.name.startswith(".") and d.name.lower() not in ("__pycache__", "node_modules")
    ] if ws_resolved.exists() else []

    for fp in sorted(mem_dir.rglob("*.md")):
        try:
            fp_resolved = fp.resolve()
        except OSError:
            continue
        if not fp_resolved.is_relative_to(mem_resolved):
            continue
        rel_mem = fp_resolved.relative_to(mem_resolved).as_posix()
        if any(s in rel_mem.lower() for s in skip_dirs):
            continue
        comp = classify_compartment(rel_mem, cfg)
        if comp is None or comp == "personal":
            continue
        rel_ws = fp_resolved.relative_to(ws_resolved).as_posix() if fp_resolved.is_relative_to(ws_resolved) else rel_mem

        files_scanned += 1
        in_fence = False
        fence_char = ""
        fence_len = 0
        section_historical = False
        seen_in_file: set[str] = set()
        raw_doc = fp.read_text(encoding="utf-8", errors="replace")
        norm_doc = normalize_text(raw_doc)
        mentioned_subdirs = [
            d for d in ws_subdirs
            if len(d.name) >= 3 and re.search(rf"(?<!\w){re.escape(normalize_text(d.name))}(?!\w)", norm_doc)
        ]

        for lineno, raw_line in enumerate(raw_doc.splitlines(), start=1):
            s = raw_line.strip()
            m_fence = re.match(r"^(`{3,}|~{3,})(.*)$", s)
            if m_fence:
                f_tok, f_rest = m_fence.group(1), m_fence.group(2)
                if not in_fence:
                    in_fence, fence_char, fence_len = True, f_tok[0], len(f_tok)
                elif f_tok[0] == fence_char and len(f_tok) >= fence_len and not f_rest.strip():
                    in_fence = False
                continue
            if re.match(r"^#{1,3}\s+", s):
                norm_h = normalize_text(s)
                section_historical = any(
                    tag in norm_h for tag in ("[historical", "[superseded", "status: historical", "status: superseded")
                )
            if in_fence or section_historical:
                continue
            norm_line = normalize_text(raw_line)
            if any(tag in norm_line for tag in ("[historical", "[superseded", "missing", "deleted", "moved")):
                continue

            matches = [m.group(1) for m in _DRIFT_BACKTICK_RE.finditer(raw_line)]
            if not matches:
                matches = [m.group(1) for m in _DRIFT_PATH_RE.finditer(raw_line)]
            for raw_cand in matches:
                cand = raw_cand.strip("`'\"),;:")
                if cand.endswith(".") and not re.search(r"\.[a-z0-9]{1,6}$", cand, re.I):
                    cand = cand.rstrip(".")
                if not cand or len(cand) < 4:
                    continue
                if any(bad in cand for bad in ("*", "<", ">", "{", "}", "...", "http", "[")):
                    continue
                if Path(cand).is_absolute() or ".." in cand.replace("\\", "/").split("/"):
                    continue
                if cand.rstrip("/") in ("src", "templates", "examples", "docs", "scripts", "tests", ".agents"):
                    continue
                if cand in seen_in_file:
                    continue
                cand_resolved = (ws_root / cand).resolve(strict=False)
                if not cand_resolved.is_relative_to(ws_resolved):
                    continue
                seen_in_file.add(cand)
                refs_verified += 1
                if cand_resolved.exists():
                    continue
                found_alt = False
                for er in extra_roots:
                    alt = (er / cand).resolve(strict=False)
                    if alt.is_relative_to(er) and alt.exists():
                        found_alt = True
                        break
                if not found_alt:
                    for sd in mentioned_subdirs:
                        alt = (sd / cand).resolve(strict=False)
                        if alt.is_relative_to(sd) and alt.exists():
                            found_alt = True
                            break
                if found_alt:
                    resolved_extra += 1
                else:
                    broken.append({"file": rel_ws, "line": lineno, "referenced_path": cand})

    return {
        "files_scanned": files_scanned,
        "refs_verified": refs_verified,
        "resolved_subproject_or_extra": resolved_extra,
        "broken": broken,
        "total_broken": len(broken),
    }


def _stats_single_db(db_path: Path) -> dict:
    if not db_path.exists():
        return {"files": 0, "chunks": 0, "compartments": {}, "personal_chunks": 0}
    try:
        conn = connect_db_readonly(db_path)
    except FileNotFoundError:
        return {"files": 0, "chunks": 0, "compartments": {}, "personal_chunks": 0}
    try:
        by_comp: dict[str, dict] = {}
        # Read-only connections never migrate, so tolerate pre-`embedding` schemas.
        chunk_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(chunks)").fetchall()}
        emb_expr = "embedding IS NOT NULL" if "embedding" in chunk_cols else "0"
        for row in conn.execute(
            "SELECT compartment, COUNT(*) AS n_chunks, "
            f"SUM(CASE WHEN {emb_expr} THEN 1 ELSE 0 END) AS with_emb "
            "FROM chunks GROUP BY compartment"
        ).fetchall():
            by_comp[row["compartment"]] = {"chunks": row["n_chunks"], "with_embedding": row["with_emb"]}
        total_files = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        total_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        personal_chunks = conn.execute("SELECT COUNT(*) FROM chunks WHERE compartment = 'personal'").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        sys.stderr.write(
            f"[mnemosine] Stats unavailable for {db_path.name} ({exc}); run `mnemosine index` to migrate.\n"
        )
        return {"files": 0, "chunks": 0, "compartments": {}, "personal_chunks": 0, "error": str(exc)}
    finally:
        conn.close()
    return {
        "files": total_files,
        "chunks": total_chunks,
        "compartments": by_comp,
        "personal_chunks": personal_chunks,
    }


MCP_TELEMETRY_MAX_BYTES = 2 * 1024 * 1024
_TELEMETRY_READ_TOOLS = frozenset(
    {"search_memory", "search_index", "get_details", "get_task_guidance", "query_personal_profile"}
)
_TELEMETRY_WRITE_TOOLS = frozenset({"save_fact", "log_dpo_pair", "save_episode"})


def record_mcp_telemetry(
    cfg: dict | None,
    *,
    tool: str,
    latency_ms: float,
    is_error: bool = False,
    hits: int | None = None,
    tokens_est: int = 0,
    seen_cache_hits: int = 0,
    writes: int = 0,
    is_personal: bool = False,
    session_id: str = "",
    max_bytes: int = MCP_TELEMETRY_MAX_BYTES,
    telemetry_path: Path | None = None,
) -> None:
    """Appends structured, query-free telemetry outside the workspace with size rotation."""
    if os.environ.get("MNEMOSINE_NO_TELEMETRY") == "1" and telemetry_path is None:
        return
    try:
        tel_path = (
            Path(telemetry_path)
            if telemetry_path is not None
            else (resolve_runtime_dir(cfg) / "mcp_telemetry.jsonl")
        )
        rec = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "session_id": str(session_id or "")[:32],
            "tool": str(tool or "")[:64],
            "hits": hits,
            "zero_hit": (hits == 0) if hits is not None else False,
            "tokens_est": int(max(0, tokens_est)),
            "seen_cache_hits": int(max(0, seen_cache_hits)),
            "writes": int(max(0, writes)),
            "latency_ms": round(float(latency_ms), 2),
            "is_error": bool(is_error),
            "redacted_personal": bool(is_personal),
        }
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        tel_path.parent.mkdir(parents=True, exist_ok=True)
        rotate_at = max(1024, int(max_bytes))
        with fsio.file_lock(tel_path, timeout=2.0):
            if tel_path.exists() and tel_path.stat().st_size >= rotate_at:
                rot_path = tel_path.with_name(tel_path.name + ".1")
                fsio._replace_with_retry(tel_path, rot_path)
            fsio._append_unlocked(tel_path, line)
        _write_runtime_meta(tel_path.parent, cfg=cfg)
    except Exception as exc:
        sys.stderr.write(f"[mnemosine] Telemetry skipped (fail-soft): {type(exc).__name__}: {exc}\n")


def _iter_bounded_jsonl(path: Path, max_bytes: int = MCP_TELEMETRY_MAX_BYTES):
    if not path.exists():
        return
    read_bytes = 0
    with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
        while read_bytes < max_bytes:
            raw = fh.readline(min(65536, max_bytes - read_bytes))
            if not raw:
                break
            read_bytes += len(raw.encode("utf-8", errors="ignore"))
            s = raw.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                yield obj


def get_telemetry_summary(
    cfg: dict | None = None,
    *,
    telemetry_path: Path | None = None,
    sessions_path: Path | None = None,
) -> dict:
    """Summarizes rotated MCP telemetry and session coverage for `engine.py stats`."""
    rt_dir = resolve_runtime_dir(cfg)
    tel_path = Path(telemetry_path) if telemetry_path is not None else (rt_dir / "mcp_telemetry.jsonl")
    ses_path = Path(sessions_path) if sessions_path is not None else (rt_dir / "sessions.jsonl")

    total_calls = 0
    error_calls = 0
    read_calls = 0
    write_calls = 0
    zero_hit_calls = 0
    hit_measured = 0
    seen_cache_hits = 0
    total_tokens_est = 0
    latency_sum = 0.0
    by_tool: dict[str, int] = {}
    mcp_ses_rw: dict[str, list[int]] = {}
    hook_cids: set[str] = set()
    hook_signal_cids: set[str] = set()

    for rec in _iter_bounded_jsonl(tel_path):
        total_calls += 1
        tool = str(rec.get("tool") or "unknown")
        by_tool[tool] = by_tool.get(tool, 0) + 1
        if rec.get("is_error"):
            error_calls += 1
        is_read = tool in _TELEMETRY_READ_TOOLS
        is_write = tool in _TELEMETRY_WRITE_TOOLS
        if is_read:
            read_calls += 1
        if is_write:
            write_calls += int(rec.get("writes") or 0)
        if rec.get("hits") is not None:
            hit_measured += 1
            if rec.get("zero_hit"):
                zero_hit_calls += 1
        seen_cache_hits += int(rec.get("seen_cache_hits") or 0)
        total_tokens_est += int(rec.get("tokens_est") or 0)
        latency_sum += float(rec.get("latency_ms") or 0.0)
        sid = str(rec.get("session_id") or "").strip()
        if sid:
            entry = mcp_ses_rw.setdefault(sid, [0, 0])
            if is_read:
                entry[0] += 1
            if is_write:
                entry[1] += int(rec.get("writes") or 0)

    for srec in _iter_bounded_jsonl(ses_path):
        cid = str(srec.get("conversation_id") or "").strip()
        if cid and cid.lower() != "unknown":
            hook_cids.add(cid)
            if srec.get("signal_queued"):
                hook_signal_cids.add(cid)

    mcp_zero_reads = sum(1 for r_cnt, _ in mcp_ses_rw.values() if r_cnt == 0)
    mcp_zero_writes = sum(1 for _, w_cnt in mcp_ses_rw.values() if w_cnt == 0)

    return {
        "telemetry_path": str(tel_path),
        "total_calls": total_calls,
        "error_calls": error_calls,
        "read_calls": read_calls,
        "write_calls": write_calls,
        "zero_hit_calls": zero_hit_calls,
        "zero_hit_rate": round(zero_hit_calls / hit_measured, 4) if hit_measured else 0.0,
        "seen_cache_hits": seen_cache_hits,
        "total_tokens_est": total_tokens_est,
        "avg_latency_ms": round(latency_sum / total_calls, 2) if total_calls else 0.0,
        "by_tool": by_tool,
        "mcp_sessions": len(mcp_ses_rw),
        "mcp_sessions_zero_reads": mcp_zero_reads,
        "mcp_sessions_zero_writes": mcp_zero_writes,
        "hook_sessions_logged": len(hook_cids),
        "hook_sessions_with_signal": len(hook_signal_cids),
        "sessions_logged": len(mcp_ses_rw),
        "sessions_zero_reads": mcp_zero_reads,
        "sessions_zero_writes": mcp_zero_writes,
    }


def get_stats(
    cfg: dict | None = None,
    db_path: Path | None = None,
    personal_db_path: Path | None = None,
    include_telemetry: bool = False,
) -> dict:
    cfg = cfg or load_config()
    target_db = db_path or cfg["db_path"]
    target_priv_db = personal_db_path or cfg["personal_db_path"]

    pub = _stats_single_db(target_db)
    priv = _stats_single_db(target_priv_db)
    combined = dict(pub["compartments"])
    for k, v in priv["compartments"].items():
        combined[k] = v

    out = {
        "db_public": str(target_db),
        "db_personal": str(target_priv_db),
        "personal_in_public_db": pub["personal_chunks"],
        "total_files": pub["files"] + priv["files"],
        "total_chunks": pub["chunks"] + priv["chunks"],
        "compartments": combined,
    }
    if include_telemetry:
        out["telemetry"] = get_telemetry_summary(cfg)
    return out


def _parse_cli_detail_id(raw: str) -> int | str:
    val = str(raw).strip()
    if val.isdigit() and int(val) > 0:
        return int(val)
    if _UID_REF_RE.match(val):
        return val
    raise argparse.ArgumentTypeError(f"Invalid chunk ID or UID: {raw!r}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Project Mnemosine - Hybrid Compartmentalized Memory CLI (V4.3)")
    parser.add_argument("--config", help="Path to mnemosine config JSON")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_idx = sub.add_parser("index", help="Index memory directory into physically isolated public and personal SQLite FTS5 DBs")
    p_idx.add_argument("--force", action="store_true")
    p_idx.add_argument("--embeddings", action="store_true", help="Compute optional embeddings (requires configured provider)")
    p_idx.add_argument("--prune", action="store_true", help="Allow purging more than 25 percent or all indexed files when sources disappear")

    p_sea = sub.add_parser("search", help="Search memory across allowed compartments")
    p_sea.add_argument("query", type=str)
    p_sea.add_argument("--compartments", nargs="*", default=None)
    p_sea.add_argument("--personal", action="store_true", help="Explicitly allow querying isolated personal DB")
    p_sea.add_argument("--top-k", type=int, default=5)
    p_sea.add_argument("--max-tokens", type=int, default=None)
    p_sea.add_argument("--embeddings", action="store_true")
    p_sea.add_argument("--allow-personal-read", action="store_true", help="Explicitly allow reading personal DB in CLI")
    p_sea.add_argument("--json", action="store_true")

    p_ind = sub.add_parser("search-index", help="Step 1: progressive disclosure compact index lookup")
    p_ind.add_argument("query", type=str)
    p_ind.add_argument("--compartments", nargs="*", default=None)
    p_ind.add_argument("--personal", action="store_true")
    p_ind.add_argument("--allow-personal-read", action="store_true")
    p_ind.add_argument("--top-k", type=int, default=8)
    p_ind.add_argument("--json", action="store_true")

    p_det = sub.add_parser("details", help="Step 2: fetch full text by chunk IDs or UIDs")
    p_det.add_argument("ids", nargs="+", type=_parse_cli_detail_id)
    p_det.add_argument("--personal", action="store_true")
    p_det.add_argument("--allow-personal-read", action="store_true")
    p_det.add_argument("--max-tokens", type=int, default=2000)

    p_gui = sub.add_parser("guidance", help="Active L5 guidance: DPO pairs + atomic antibodies for a task")
    p_gui.add_argument("task", type=str)
    p_gui.add_argument("--compartments", nargs="*", default=None)
    p_gui.add_argument("--max-tokens", type=int, default=700)
    p_gui.add_argument("--register", choices=list(_GUIDANCE_REGISTERS), default=None)

    p_ep = sub.add_parser("episode", help="Record a 5-field technical Episodic Card")
    p_ep.add_argument("--title", required=True)
    p_ep.add_argument("--problem", required=True)
    p_ep.add_argument("--discarded", required=True)
    p_ep.add_argument("--decision", required=True)
    p_ep.add_argument("--evidence", required=True)
    p_ep.add_argument("--status", default="active")

    sub.add_parser("drift", help="Scan active public notes for broken workspace path references")
    sub.add_parser("stats", help="Show index statistics across public and personal DBs")

    p_sav = sub.add_parser("save", help="Save a fact or antibody into its isolated compartment inbox and reindex")
    p_sav.add_argument("--compartment", default="technical")
    p_sav.add_argument("--project", required=True)
    p_sav.add_argument("--type", default="fact")
    p_sav.add_argument("--content", required=True)
    p_sav.add_argument("--validity", default="active")
    p_sav.add_argument("--scope", default="one_off")
    p_sav.add_argument("--supersedes", default="")
    p_sav.add_argument("--allow-personal-write", action="store_true", help="Explicitly allow writing to personal inbox in CLI")

    args = parser.parse_args()
    cfg = load_config(args.config)
    if getattr(args, "allow_personal_read", False):
        cfg["allow_personal_read"] = True
    if getattr(args, "allow_personal_write", False):
        cfg["allow_personal_write"] = True

    # Reject unknown compartment names instead of silently filtering them out
    # (a typo used to produce an empty result set with exit code 0).
    if getattr(args, "compartments", None):
        invalid = [c for c in args.compartments if c not in COMPARTMENTS_ALL]
        if invalid:
            parser.error(f"unknown compartment(s) {invalid}; expected one of {list(COMPARTMENTS_ALL)}")
    if args.cmd == "save" and args.compartment not in COMPARTMENTS_ALL:
        parser.error(f"unknown compartment {args.compartment!r}; expected one of {list(COMPARTMENTS_ALL)}")

    if args.cmd == "index":
        print(
            json.dumps(
                index_all(cfg=cfg, force=args.force, use_embeddings=args.embeddings or None, prune=args.prune),
                ensure_ascii=False,
                indent=2,
            )
        )
    elif args.cmd == "stats":
        print(json.dumps(get_stats(cfg=cfg, include_telemetry=True), ensure_ascii=False, indent=2))
    elif args.cmd == "search":
        res = search(
            args.query,
            compartments=args.compartments,
            include_personal=args.personal,
            top_k=args.top_k,
            max_tokens=args.max_tokens,
            use_embeddings=args.embeddings or None,
            cfg=cfg,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif not res:
            print("[mnemosine] No matches. Run `mnemosine index` if the memory directory changed.")
        else:
            for i, r in enumerate(res, 1):
                print(f"[{i}] (id={r['id']} | uid={r['uid']} | {r['compartment']} | score={r['score']} | {r['path']}:{r['lines']} | {r['scope']}) {r['heading']}")
                print(r["text"][:400] + ("..." if len(r["text"]) > 400 else ""))
                print("-" * 60)
    elif args.cmd == "search-index":
        res = search_index(
            args.query,
            compartments=args.compartments,
            include_personal=args.personal,
            top_k=args.top_k,
            cfg=cfg,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "details":
        res = get_details(args.ids, include_personal=args.personal, max_tokens=args.max_tokens, cfg=cfg)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "guidance":
        res = get_task_guidance(args.task, compartments=args.compartments, max_tokens=args.max_tokens, register=args.register, cfg=cfg)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "episode":
        res = save_episode(
            args.title,
            args.problem,
            args.discarded,
            args.decision,
            args.evidence,
            status=args.status,
            cfg=cfg,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "drift":
        print(json.dumps(drift_scan(cfg=cfg), ensure_ascii=False, indent=2))
    elif args.cmd == "save":
        res = save_fact(
            args.compartment,
            args.project,
            args.type,
            args.content,
            validity=args.validity,
            scope=args.scope,
            supersedes=args.supersedes,
            cfg=cfg,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
