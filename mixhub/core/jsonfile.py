"""JSON state files shared by several MixHub processes: whole-file writes, and read-change-write under a lock."""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
from typing import Callable

try:
    import fcntl
except ImportError:  # native Windows: no advisory locks
    fcntl = None


@contextlib.contextmanager
def file_lock(path: str):
    """Exclusive lock for `path`, held through a `.lock` file beside it (the file itself is replaced on write)."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(f"{path}.lock", "a+", encoding="utf-8") as f:
        if fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield  # closing the file releases the lock


def write_json(path: str, value, *, indent: int | None = None) -> None:
    """Replace `path` in one step; readable by the owner only. A reader never sees half a file."""
    folder = os.path.dirname(path) or "."
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".tmp.", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=indent)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def update_json(path: str, change: Callable, *, default: Callable = dict, indent: int | None = None):
    """Give `change` the current value to edit in place, then save it; other processes wait their turn.

    A missing file starts from `default()`. An unreadable one raises `ValueError` and is left as it is.
    """
    with file_lock(path):
        try:
            with open(path, encoding="utf-8") as f:
                value = json.load(f)
        except FileNotFoundError:
            value = default()
        change(value)
        write_json(path, value, indent=indent)
        return value
