"""Process-lifetime file leases for commands that mutate shared job state."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import time
import uuid


class ExecutionLocked(RuntimeError):
    pass


@contextmanager
def execution_lock(path: Path, *, legacy: Path | None = None):
    """Never unlink the guard inode; OS ownership, rather than age, is decisive.

    An old unknown sentinel is fail-closed. A sentinel made under this lease can
    be recovered after a crash only once the kernel grants the same guard.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    owner = {"policy": "os-lease-v1", "pid": os.getpid(),
             "token": uuid.uuid4().hex, "startedAt": time.time()}
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, 'r+b') as handle:
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ExecutionLocked(f"已有独立进程执行，执行锁被占用：{path.name}") from error
        try:
            # Byte zero remains untouched so metadata is readable on Windows.
            handle.seek(1)
            previous = handle.read()
            try:
                prior = json.loads(previous) if previous else {}
            except ValueError:
                prior = {}
            if legacy is not None and legacy.exists():
                try:
                    sentinel = json.loads(legacy.read_text(encoding='utf-8'))
                except (ValueError, OSError):
                    sentinel = {}
                if (sentinel.get('policy') != 'os-lease-v1'
                        or sentinel.get('token') != prior.get('token')):
                    raise ExecutionLocked(f"已有独立进程执行或旧锁归属未知，不能重复提交：{legacy.name}")
                legacy.unlink()
            encoded = json.dumps(owner).encode('utf-8')
            handle.seek(1)
            handle.write(encoded)
            handle.truncate()
            handle.flush()
            os.fsync(handle.fileno())
            if legacy is not None:
                # This sentinel also blocks old callers that do not know leases.
                with legacy.open('x', encoding='utf-8') as stream:
                    json.dump(owner, stream)
            try:
                yield owner
            finally:
                if legacy is not None and legacy.exists():
                    try:
                        sentinel = json.loads(legacy.read_text(encoding='utf-8'))
                        if sentinel.get('token') == owner['token']:
                            legacy.unlink()
                    except (OSError, ValueError):
                        pass  # Never release somebody else's replacement.
        finally:
            handle.seek(0)
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
