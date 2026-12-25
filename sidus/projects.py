"""Projects: named groups of chats with their own instructions and working folder. Stored in store.py."""
from __future__ import annotations

import os
import re

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from . import files, store, tmux

router = APIRouter(prefix="/api")
MAX_NAME = 60
MAX_INSTRUCTIONS = 8000   # they go on the command line, and tmux refuses commands over about 16 KB


def suggest(projects: list[dict], cwd: str | None, title: str | None) -> int | None:
    """The project an ungrouped chat seems to belong to: the deepest folder that holds its cwd, else the longest
    name found in its title."""
    path = os.path.normpath(cwd) if cwd else ""
    inside = [p for p in projects if p["folder"] and path
              and (path == p["folder"] or path.startswith(p["folder"].rstrip("/") + "/"))]
    if inside:
        return max(inside, key=lambda p: len(p["folder"]))["id"]
    named = [p for p in projects if re.search(rf"(?<!\w){re.escape(p['name'])}(?!\w)", title or "", re.I)]
    return max(named, key=lambda p: len(p["name"]))["id"] if named else None


class ProjectIn(BaseModel):
    name: str | None = None
    instructions: str | None = None
    folder: str | None = None
    color: str | None = None


def _clean(body: ProjectIn) -> dict:
    f = {k: v.strip() for k, v in body.model_dump(exclude_none=True).items()}
    if "name" in f and not 0 < len(f["name"]) <= MAX_NAME:
        raise HTTPException(400, f"A project needs a name of up to {MAX_NAME} characters")
    if len(f.get("instructions", "")) > MAX_INSTRUCTIONS:
        raise HTTPException(400, f"Instructions are limited to {MAX_INSTRUCTIONS} characters")
    if f.get("color") and not re.fullmatch(r"#[0-9a-fA-F]{6}", f["color"]):
        raise HTTPException(400, "Bad color")
    if f.get("folder"):
        folder = os.path.realpath(os.path.expanduser(f["folder"]))
        if not files.inside_workspace(folder):
            raise HTTPException(403, "Outside the configured workspaces (SIDUS_WORKSPACES)")
        if not os.path.isdir(folder):
            raise HTTPException(400, f"Folder not found: {folder}")
        f["folder"] = folder
    return f


def _existing(project_id: int) -> dict:
    p = store.project(project_id)
    if not p:
        raise HTTPException(404, "Project not found")
    return p


@router.get("/projects")
def list_projects():
    counts: dict[int, int] = {}
    for pid in store.session_projects().values():
        counts[pid] = counts.get(pid, 0) + 1
    return {"projects": [{**p, "chats": counts.get(p["id"], 0)} for p in store.projects()]}


@router.post("/projects")
def create_project(body: ProjectIn):
    f = _clean(body)
    if "name" not in f:
        raise HTTPException(400, "A project needs a name")
    return store.add_project(**f)


@router.patch("/projects/{project_id}")
def update_project(project_id: int, body: ProjectIn):
    _existing(project_id)
    return store.update_project(project_id, **_clean(body))


@router.delete("/projects/{project_id}")
def delete_project(project_id: int):
    _existing(project_id)
    store.delete_project(project_id)
    return {"ok": True}


class MoveIn(BaseModel):
    project_id: int | None


@router.patch("/sessions/{sid}/project")
def move_chat(sid: str, body: MoveIn):
    if body.project_id is not None:
        _existing(body.project_id)
    store.set_session_project(sid, body.project_id)
    # A running tab passes its project on to new conversations (/clear), so it moves too.
    for t in tmux.list_sessions(with_live=False):
        if t["claude_id"] == sid:
            tmux.set_project(t["name"], body.project_id)
    return {"session_id": sid, "project_id": body.project_id}
