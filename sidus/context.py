"""Context files: markdown in SIDUS_CONTEXT_DIR that the owner and agents both edit. general.md is for every chat,
and each project has one file. Git sync happens outside Sidus. See docs/projects.md."""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import safe_open, store
from .config import settings

router = APIRouter(prefix="/api/context")
GENERAL, TEMPLATE, INDEX = "general.md", "_template.md", "INDEX.md"
MAX_BYTES = 1_000_000
_lock = threading.Lock()


def path_of(name: str) -> str:
    """The real path of a context file. Only .md files directly in the context folder."""
    if not name.endswith(".md") or name.startswith(".") or any(c in name for c in "/\\\0\n\r"):
        raise HTTPException(400, "Context files are .md files in the context folder")
    root = os.path.realpath(settings.context_dir)
    real = os.path.realpath(os.path.join(root, name))
    if os.path.dirname(real) != root or not real.endswith(".md"):   # a symlink out
        raise HTTPException(403, "Outside the context folder")
    return real


def _exists(name: str) -> bool:
    try:
        return os.path.isfile(path_of(name))
    except HTTPException:
        return False


def files() -> list[str]:
    try:
        names = os.listdir(settings.context_dir)
    except OSError:
        return []
    return sorted((n for n in names if safe_open.utf8(n) and _exists(n)), key=str.lower)


def default_name(project: dict) -> str:
    slug = re.sub(r"[\W_]+", "-", project["name"].lower()).strip("-")[:60]
    if not slug or f"{slug}.md" in (GENERAL, INDEX.lower()):
        slug = f"project-{slug or project['id']}"
    return f"{slug}.md"


def project_file(project: dict) -> str:
    return project.get("context_file") or default_name(project)


def prompt_lines(project: dict | None) -> str:
    """What a new chat is told to read."""
    names = [GENERAL] + ([project_file(project)] if project else [])
    return "\n".join(f"Read these first: {path_of(n)}" for n in names if _exists(n))


def _read(path: str) -> bytes | None:
    try:
        data = safe_open.read_in(settings.context_dir, path, MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError as e:   # swapped for a link since path_of looked, or not a file
        raise HTTPException(403, e.strerror)
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "That file is too large to edit here")
    return data


def _hash(data: bytes | None) -> str:
    return "" if data is None else hashlib.sha256(data).hexdigest()


@router.get("")
def overview():
    projects = [{"id": p["id"], "name": p["name"], "color": p["color"], "file": project_file(p),
                 "exists": _exists(project_file(p))} for p in store.projects()]
    return {"dir": settings.context_dir, "files": files(), "projects": projects}


@router.get("/file")
def read_file(name: str):
    data = _read(path_of(name))
    if data is None and name != GENERAL:   # general.md can be written from nothing
        raise HTTPException(404, "File not found")
    try:
        text = (data or b"").decode()
    except UnicodeDecodeError:
        raise HTTPException(415, "That file isn't UTF-8 text")
    return {"name": name, "text": text, "hash": _hash(data)}


class FileIn(BaseModel):
    text: str
    base_hash: str   # "" for a file that doesn't exist yet


@router.put("/file")
def write_file(name: str, body: FileIn):
    path = path_of(name)
    data = body.text.encode()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "Too large")
    with _lock:
        old = _read(path)
        if _hash(old) != body.base_hash:
            raise HTTPException(409, "The file changed since you opened it")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                os.fchmod(fd, os.lstat(path).st_mode & 0o777 if old is not None else 0o644)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    return {"name": name, "hash": _hash(data)}


def _create(name: str, title: str) -> None:
    """A new file from _template.md, with its line in INDEX.md. An existing file is left alone."""
    path = path_of(name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    template = _read(path_of(TEMPLATE))
    try:
        with open(path, "xb") as f:
            f.write(template if template is not None else f"# {title}\n".encode())
    except FileExistsError:
        return
    index = path_of(INDEX)
    old = _read(index) or b""
    if not re.search(rf"(?<![\w-]){re.escape(name)}".encode(), old):
        with os.fdopen(safe_open.open_in(settings.context_dir, index, os.O_WRONLY | os.O_APPEND | os.O_CREAT), "ab") as f:
            gap = b"\n" if old and not old.endswith(b"\n") else b""
            f.write(gap + f"- [{' '.join(title.split())}]({name})\n".encode())


class LinkIn(BaseModel):
    file: str | None = None   # an existing file; none: the default one, created if missing


@router.post("/project/{project_id}")
def link_project(project_id: int, body: LinkIn):
    p = store.project(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    name = body.file or project_file(p)
    with _lock:
        if body.file:
            if not _exists(name):
                path_of(name)   # says why, if it's the name
                raise HTTPException(404, "File not found")
        else:
            _create(name, p["name"])
    store.update_project(project_id, context_file=name)
    return {"project_id": project_id, "file": name}
