"""Opens files in folders that a sandboxed agent can write. Sidus runs as root, so a link planted there must not make it
read or change something else, and a pipe must not make it wait."""
from __future__ import annotations

import errno
import os
import stat


def open_in(folder: str | os.PathLike, path: str | os.PathLike, flags: int = os.O_RDONLY, mode: int = 0o644) -> int:
    """A file descriptor for a plain file directly in `folder`. A link to another file in there is followed; one that
    leads out raises PermissionError. The name is resolved first and then opened without following links, so swapping
    the file in between doesn't help."""
    root, real = os.path.realpath(folder), os.path.realpath(path)
    if os.path.dirname(real) != root:
        raise PermissionError(errno.EACCES, "Leads outside its folder", str(path))
    fd = os.open(real, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, mode)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise PermissionError(errno.EACCES, "Not a plain file", str(path))
    return fd


def open_under(root: str | os.PathLike, path: str | os.PathLike):
    """A plain file anywhere below `root`, open for reading. Links are followed, then the file that was really opened
    is checked, so none of them leads out."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    real = os.path.realpath(f"/proc/self/fd/{fd}" if os.path.isdir("/proc/self/fd") else path)
    if not stat.S_ISREG(os.fstat(fd).st_mode) or not real.startswith(os.path.join(os.path.realpath(root), "")):
        os.close(fd)
        raise PermissionError(errno.EACCES, "Not a plain file in its folder", str(path))
    return os.fdopen(fd, "rb")


def utf8(name: str) -> bool:
    """False for a file name that isn't UTF-8: it can't be sent to a page or put in a prompt."""
    try:
        name.encode()
    except UnicodeEncodeError:
        return False
    return True


def read_in(folder: str | os.PathLike, path: str | os.PathLike, limit: int) -> bytes:
    """At most `limit` bytes of it."""
    with os.fdopen(open_in(folder, path), "rb") as f:
        return f.read(limit)
