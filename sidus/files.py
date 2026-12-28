"""Browse, upload, and download files inside the configured workspaces."""
from __future__ import annotations

import mimetypes
import os
import re
import stat
import uuid
from pathlib import Path

from . import safe_open
from .config import settings
from .notify.telegram import token_path


class FileError(Exception):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


def inside_workspace(path: str) -> bool:
    real = os.path.realpath(path)
    for w in settings.workspaces:
        root = os.path.realpath(w)
        if real == root or real.startswith(root.rstrip("/") + "/"):
            return True
    return False


def _check(path: str) -> str:
    if not path or not os.path.isabs(path):
        raise FileError("Path must be absolute")
    if not inside_workspace(path):
        raise FileError("Outside the configured workspaces (SIDUS_WORKSPACES)", 403)
    real, keys = os.path.realpath(path), os.path.realpath(settings.data_dir / "connections")
    if real == os.path.realpath(token_path(settings.data_dir)) or real == keys or real.startswith(keys + os.sep):
        raise FileError("Sidus keeps this file private", 403)
    return real


def listing(path: str) -> dict:
    real = _check(path)
    if not os.path.isdir(real):
        raise FileError("Not a folder", 404)
    entries = []
    try:
        with os.scandir(real) as it:
            for e in it:
                if not safe_open.utf8(e.name):
                    continue
                try:
                    is_dir = e.is_dir()
                    st = e.stat()
                except OSError:
                    continue
                entries.append({"name": e.name, "dir": is_dir, "size": None if is_dir else st.st_size,
                                "mtime": st.st_mtime})
    except OSError as e:
        raise FileError(str(e))
    entries.sort(key=lambda x: (not x["dir"], x["name"].lower()))
    parent = os.path.dirname(real)
    return {"path": real, "parent": parent if parent != real and inside_workspace(parent) else None,
            "entries": entries[:2000], "truncated": len(entries) > 2000}


def download_path(path: str) -> str:
    real = _check(path)
    if not os.path.isfile(real):
        raise FileError("Not a file", 404)
    return real


def response(path: str, **kwargs):
    """A FileResponse for what download_path() returned. Agents write in the workspaces, so the file is opened once,
    checked again, and served from that handle: swapping in a link or a pipe afterwards does nothing."""
    from fastapi.responses import FileResponse

    class Pinned(FileResponse):
        async def __call__(self, scope, receive, send):
            try:
                await super().__call__(scope, receive, send)
            finally:
                os.close(fd)

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        raise FileError("Not a file", 404)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or _check(os.readlink(f"/proc/self/fd/{fd}")) != path:
            raise FileError("Not a file", 404)
        return Pinned(f"/proc/self/fd/{fd}", stat_result=st, filename=Path(path).name, **kwargs)
    except BaseException:
        os.close(fd)
        raise


_BAD = re.compile(r'[\x00-\x1f/\\]')


def clean_name(name: str) -> str:
    name = _BAD.sub("_", os.path.basename(name.replace("\\", "/"))).strip()
    if name in ("", ".", ".."):
        raise FileError("Bad file name")
    return name[:200]


def unique_target(folder: str, name: str) -> str:
    """folder/name, or folder/'name (2).ext' if that already exists."""
    target = os.path.join(folder, name)
    stem, ext = os.path.splitext(name)
    n = 2
    while os.path.lexists(target):
        target = os.path.join(folder, f"{stem} ({n}){ext}")
        n += 1
    return target


class Upload:
    """Writes to a hidden temp file, then renames into place so half-written files never show up."""

    def __init__(self, folder: str, name: str, overwrite: bool = False):
        self.folder = _check(folder)
        if not os.path.isdir(self.folder):
            raise FileError("Folder not found", 404)
        self.name = clean_name(name)
        self.overwrite = overwrite
        self.tmp = os.path.join(self.folder, f".sidus-upload-{uuid.uuid4().hex}.part")
        self.size = 0
        self.limit = settings.max_upload_mb * 1024 * 1024
        self.f = open(self.tmp, "wb")

    def write(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.size > self.limit:
            raise FileError(f"File is larger than {settings.max_upload_mb} MB (SIDUS_MAX_UPLOAD_MB)", 413)
        self.f.write(chunk)

    def finish(self) -> dict:
        self.f.close()
        target = os.path.join(self.folder, self.name) if self.overwrite else unique_target(self.folder, self.name)
        os.replace(self.tmp, target)
        return {"path": target, "name": Path(target).name, "size": self.size}

    def abort(self) -> None:
        try:
            self.f.close()
            os.unlink(self.tmp)
        except OSError:
            pass


# ---------- showing a file in the browser (the file viewer, agent links) ----------

_TEXT_TYPES = {"application/json", "application/xml", "application/x-yaml", "application/yaml", "application/toml",
               "application/x-sh", "application/javascript", "application/x-python-code", "application/sql"}
_HTML = {"text/html", "application/xhtml+xml", "image/svg+xml"}
_NATIVE = ("image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "image/bmp", "application/pdf")
# A page an agent wrote may run its scripts, but in an opaque origin: no Sidus cookies, no same-origin API calls.
SCRIPTS_CSP = "sandbox allow-scripts allow-popups allow-forms allow-modals allow-downloads"


def inline_response(path: str, scripts: bool = False, download: bool = False):
    """Text of any kind goes out as text/plain so the browser shows it. HTML and SVG stay sandboxed (scripts only
    when asked, and never with Sidus's origin); images and PDFs keep their type so the browser can render them."""
    kind, _ = mimetypes.guess_type(path)
    if kind is None or kind in _TEXT_TYPES or (kind.startswith("text/") and kind != "text/html"):
        kind = "text/plain; charset=utf-8"
    resp = response(path, media_type=kind,
                    content_disposition_type="attachment" if download else "inline")
    if kind in _HTML:
        resp.headers["Content-Security-Policy"] = SCRIPTS_CSP if scripts else "sandbox"
    elif not kind.startswith(_NATIVE):
        resp.headers["Content-Security-Policy"] = "sandbox"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "SAMEORIGIN"   # the file viewer frames HTML pages and PDFs
    resp.headers["Cache-Control"] = "no-store"   # agents rewrite files; always show the current one
    return resp
