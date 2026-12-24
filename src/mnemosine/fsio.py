"""Cross-platform file locking and crash-atomic text persistence helpers."""

from contextlib import contextmanager
from datetime import datetime
import hashlib
import os
from pathlib import Path
import random
import sys
import tempfile
import time
from typing import Iterator
import uuid

if os.name == "nt":
    import msvcrt
else:
    import fcntl


_LOCK_DIR_NAME = f"mnemosine_locks_{os.getuid()}" if hasattr(os, "getuid") else "mnemosine_locks"


def _lock_file_for(target_path: Path) -> Path:
    resolved = os.path.normcase(os.path.abspath(str(Path(target_path).resolve(strict=False))))
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:32]
    lock_dir = Path(tempfile.gettempdir()) / _LOCK_DIR_NAME
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / f"{digest}.lock"


@contextmanager
def file_lock(target_path: Path, timeout: float = 15.0) -> Iterator[None]:
    """Acquires an exclusive cross-process sidecar lock for `target_path`.

    Never nest `file_lock` calls on the same `target_path` inside the same
    process, because `msvcrt.locking` on a separate descriptor self-deadlocks.
    """
    target = Path(target_path)
    lock_path = _lock_file_for(target)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + max(0.1, float(timeout))
    locked = False
    try:
        while True:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for file lock on {target} ({lock_path})") from exc
                time.sleep(0.005 + random.uniform(0.0, 0.02))
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _fsync_dir(directory: Path) -> None:
    """Flushes a directory entry so a rename survives power loss (POSIX only)."""
    if os.name == "nt":
        return
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def atomic_write_text(target_path: Path, content: str) -> None:
    """Atomically writes UTF-8 text via temp file + fsync + os.replace + dir fsync.

    The parent-directory fsync is what makes the rename durable across a crash or
    power loss on POSIX filesystems; without it the temp file can be flushed while
    the directory entry still points at the old inode.
    """
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(8):
            try:
                os.replace(tmp_str, target)
                _fsync_dir(target.parent)
                return
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(0.015 * (attempt + 1))
    except Exception:
        try:
            if os.path.exists(tmp_str):
                os.unlink(tmp_str)
        except OSError:
            pass
        raise


def _append_unlocked(target_path: Path, block: str, header: str = "") -> None:
    """Appends `block` assuming the caller already holds `file_lock(target_path)`."""
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists() or target.stat().st_size == 0:
        atomic_write_text(target, (header or "") + block)
        return
    needs_nl = False
    with target.open("rb") as rfh:
        rfh.seek(-1, os.SEEK_END)
        needs_nl = rfh.read(1) != b"\n"
    payload = ("\n" + block) if (needs_nl and not block.startswith("\n")) else block
    with target.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())


def locked_append_text(target_path: Path, block: str, header: str = "", timeout: float = 15.0) -> None:
    """Acquires `file_lock` and safely appends `block` (writing `header` if new/empty)."""
    with file_lock(target_path, timeout=timeout):
        _append_unlocked(target_path, block, header=header)


def cleanup_orphan_temps(directory: Path, max_age_seconds: float = 300.0) -> int:
    """Removes stale hidden `.tmp` files left behind by crashed atomic writes."""
    target_dir = Path(directory)
    if not target_dir.exists() or not target_dir.is_dir():
        return 0
    now = time.time()
    removed = 0
    for entry in target_dir.iterdir():
        if not entry.is_file():
            continue
        if not (entry.name.startswith(".") and entry.name.endswith(".tmp")):
            continue
        try:
            age = now - entry.stat().st_mtime
            if age >= max_age_seconds:
                entry.unlink()
                removed += 1
        except OSError:
            continue
    return removed


def read_text_clean(path: Path) -> tuple[str, int]:
    """Reads a text file with UTF-8 BOM stripping and logs lossy replacement counts."""
    target = Path(path)
    raw = target.read_bytes()
    try:
        return raw.decode("utf-8-sig"), 0
    except UnicodeDecodeError:
        text = raw.decode("utf-8-sig", errors="replace")
        replacements = text.count("\ufffd")
        sys.stderr.write(
            f"[mnemosine] Encoding warning in {target.name}: {replacements} invalid UTF-8 byte(s) replaced.\n"
        )
        return text, replacements


def _replace_with_retry(src: Path, dst: Path) -> None:
    for attempt in range(8):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.015 * (attempt + 1))


def quarantine_file(target_path: Path, suffix: str = "corrupt") -> Path | None:
    """Moves SQLite -wal/-shm sidecars first, then the file itself, without hard deletion."""
    target = Path(target_path)
    if not target.is_file():
        return None
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    tag = uuid.uuid4().hex[:4]
    safe_suffix = "".join(ch for ch in str(suffix) if ch.isalnum() or ch in ("_", "-")) or "corrupt"
    dest = target.with_name(f"{target.name}.{safe_suffix}.{stamp}.{tag}")
    for side_ext in ("-wal", "-shm"):
        side = target.with_name(f"{target.name}{side_ext}")
        if side.is_file():
            side_dest = dest.with_name(f"{dest.name}{side_ext}")
            try:
                _replace_with_retry(side, side_dest)
            except OSError:
                pass
    _replace_with_retry(target, dest)
    return dest
