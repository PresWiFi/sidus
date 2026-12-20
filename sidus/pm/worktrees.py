"""Git for tasks. Each task that changes code gets its own worktree and branch, outside the workspace. The worker only
edits files: the repository's .git is read-only for it, and Sidus commits what it left when it ends. Merging into the
real checkout happens only when the owner approves it.

A worker controls everything in its worktree, so git is never pointed at the .git file in there or at a repository
nested in it, and hooks and fsmonitor are off: each of those could run a command outside the sandbox."""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

JUNK = Path(__file__).with_name("junk.gitignore")
SAFE = ["-c", "core.hooksPath=/dev/null", "-c", f"core.excludesFile={JUNK}", "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false",
        "-c", "diff.ignoreSubmodules=all", "-c", "submodule.recurse=false", "-c", "core.quotePath=false"]
DIFF_MAX = 400_000


class GitError(ValueError):
    pass


def git(*args: str, cwd: str | Path, env: dict | None = None, ok=(0,), timeout: float = 120) -> str:
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        r = subprocess.run(["git", *SAFE, *args], cwd=cwd, env={**clean, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", **(env or {})},
                           capture_output=True, text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(f"git {args[0]}: {e}")
    if r.returncode not in ok:
        raise GitError((r.stderr.strip() or r.stdout.strip() or f"git {args[0]} failed")[:600])
    return r.stdout


@dataclass
class Repo:
    top: str        # the checkout the folder is in
    common: str     # its .git folder, shared by all its worktrees
    sub: str        # the folder inside the checkout, "" for the top


def repo_of(cwd: str) -> Repo | None:
    """The repository that tracks a folder. A folder its repository ignores counts as having none."""
    try:
        top, common = git("rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir", cwd=cwd).splitlines()
    except (GitError, ValueError):
        return None
    sub = os.path.relpath(os.path.realpath(cwd), os.path.realpath(top))
    if sub != ".":
        try:
            git("check-ignore", "-q", "--", sub, cwd=top, ok=(1,))   # 1: not ignored
        except GitError:
            return None
    return Repo(top, common, "" if sub == "." else sub)


def need_repo(cwd: str) -> Repo:
    r = repo_of(cwd)
    if not r:
        raise GitError(f"{cwd} isn't in a git repository, so a worker can't change code there. Ask the owner whether "
                       "to run git init in it first.")
    try:
        git("rev-parse", "--verify", "-q", "HEAD^{commit}", cwd=r.top)
    except GitError:
        raise GitError(f"The repository at {r.top} has no commits yet. It needs a first commit before a worker can start.")
    return r


def branch_name(task: dict) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", task["title"].lower()).strip("-")[:40].strip("-")
    return f"sidus/task-{task['id']}" + (f"-{slug}" if slug else "")


def create(task: dict, root: Path, base: str | None = None) -> dict:
    """Make the task's worktree. `base` is a branch to build on (an earlier task's); the default is what the checkout
    has committed now. Returns the task fields to save."""
    r = need_repo(task["cwd"])
    path = root / f"task-{task['id']}"
    start = git("rev-parse", "--verify", f"{base or 'HEAD'}^{{commit}}", cwd=r.top).strip()
    into = git("symbolic-ref", "--short", "-q", "HEAD", cwd=r.top, ok=(0, 1)).strip()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    git("worktree", "prune", cwd=r.top)
    if task["kind"] == "code":
        branch = branch_name(task)
        git("worktree", "add", "-q", "--no-track", "-b", branch, str(path), start, cwd=r.top)
    else:
        branch = None
        git("worktree", "add", "-q", "--detach", str(path), start, cwd=r.top)
    return {"repo": r.top, "base": start, "base_branch": into or None, "branch": branch, "worktree": str(path)}


def folder(task: dict) -> str:
    """Where the worker works: the task's folder, inside its worktree if it has one."""
    if not task.get("worktree"):
        return task["cwd"]
    sub = os.path.relpath(os.path.realpath(task["cwd"]), os.path.realpath(task["repo"]))
    path = os.path.normpath(os.path.join(task["worktree"], sub))
    os.makedirs(path, exist_ok=True)   # git doesn't keep empty folders
    return path


def common_dir(task: dict) -> str:
    return git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=task["repo"]).strip()


def _admin(task: dict) -> str:
    """The worktree's own git folder, found from the repository and not from the worktree."""
    for d in (Path(common_dir(task)) / "worktrees").glob("*/gitdir"):
        if os.path.dirname(d.read_text().strip()) == task["worktree"]:
            return str(d.parent)
    raise GitError("The task's worktree is gone.")


def commit(task: dict, author: str, summary: str) -> bool:
    """Commit what the worker left. True if there was anything."""
    tree = task["worktree"]
    e = {"GIT_DIR": _admin(task), "GIT_WORK_TREE": tree,
         "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": "sidus@localhost",
         "GIT_COMMITTER_NAME": "Sidus", "GIT_COMMITTER_EMAIL": "sidus@localhost"}
    nested = []
    for at, dirs, files in os.walk(tree):
        if at != tree and (".git" in dirs or ".git" in files):
            nested.append(os.path.relpath(at, tree))
            dirs.clear()
    git("add", "-A", "--", ".", *(f":(exclude,literal){p}" for p in nested), cwd=tree, env=e)
    if not git("diff", "--cached", "--name-only", cwd=tree, env=e).strip():
        return False
    git("commit", "-q", "--no-verify", "-m", f"{task['title']}\n\n{summary.strip()[:4000]}\n\nSidus task #{task['id']}", cwd=tree, env=e)
    return True


def changes(task: dict) -> dict:
    """What the branch changes: {"files": [{"path", "status", "added", "removed"}]}"""
    span = f"{task['base']}..{task['branch']}"
    status = {}
    parts = git("diff", "--no-renames", "--name-status", "-z", span, cwd=task["repo"]).split("\0")
    for s, p in zip(parts[::2], parts[1::2]):
        status[p] = {"A": "added", "D": "deleted"}.get(s[:1], "changed")
    files = []
    for line in git("diff", "--no-renames", "--numstat", "-z", span, cwd=task["repo"]).split("\0"):
        if line.count("\t") >= 2:
            a, r, p = line.split("\t", 2)
            files.append({"path": p, "status": status.get(p, "changed"), "added": int(a) if a.isdigit() else None,
                          "removed": int(r) if r.isdigit() else None})
    return {"files": files}


def diff(task: dict, limit: int = DIFF_MAX) -> str:
    text = git("diff", "--no-ext-diff", "--no-textconv", f"{task['base']}..{task['branch']}", cwd=task["repo"])
    return text if len(text) <= limit else text[:limit] + f"\n[cut: {len(text):,} characters in all]\n"


def merge(task: dict) -> str:
    """Merge the branch into the checkout it came from. Raises GitError, with the checkout as it was, if it can't."""
    top, into = task["repo"], task["base_branch"]
    now = git("symbolic-ref", "--short", "-q", "HEAD", cwd=top, ok=(0, 1)).strip()
    if not into or now != into:
        raise GitError(f"{top} is on {now or 'no branch'}, but this work started from {into or 'no branch'}. "
                       "Switch it back, or merge the branch by hand.")
    if any(os.path.exists(os.path.join(git("rev-parse", "--absolute-git-dir", cwd=top).strip(), f))
           for f in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD")):
        raise GitError(f"{top} is in the middle of another merge or rebase.")
    who = {}
    if not git("config", "user.email", cwd=top, ok=(0, 1)).strip():   # git refuses to merge for nobody
        who = {f"GIT_{x}_{k}": v for x in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "Sidus"), ("EMAIL", "sidus@localhost"))}
    try:
        git("merge", "--no-ff", "--no-edit", "-m", f"Merge Sidus task #{task['id']}: {task['title']}", task["branch"], cwd=top, env=who)
    except GitError as e:
        clash = git("diff", "--name-only", "--diff-filter=U", cwd=top).split("\n")
        if os.path.exists(os.path.join(git("rev-parse", "--absolute-git-dir", cwd=top).strip(), "MERGE_HEAD")):
            git("merge", "--abort", cwd=top)
        clash = [c for c in clash if c]
        raise GitError(f"Conflicts in {', '.join(clash[:10])}. Nothing was merged." if clash else f"Nothing was merged. {e}")
    return git("rev-parse", "--short", "HEAD", cwd=top).strip()


def remove(task: dict, drop_branch: bool) -> None:
    """Delete the worktree, and with drop_branch its branch."""
    if not task.get("repo") or not os.path.isdir(task["repo"]):
        return
    if task.get("worktree") and os.path.isdir(task["worktree"]):
        git("worktree", "remove", "--force", task["worktree"], cwd=task["repo"])
    if drop_branch and task.get("branch"):
        git("branch", "-D", task["branch"], cwd=task["repo"])
