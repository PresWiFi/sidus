"""Git for tasks. Each task that changes code gets its own worktree and branch, outside the workspace. The worker only
edits files: the repository's .git is read-only for it, and Sidus commits what it left when it ends. Merging into the
real checkout happens only when the owner approves it.

A worker controls everything in its worktree, so git is never pointed at the .git file in there or at a repository
nested in it, and hooks and fsmonitor are off: each of those could run a command outside the sandbox.

A repository's own config can run commands too (filters, merge drivers), so git never runs on one that the project
manager's sandbox can write to: see trusted()."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .. import asks
from ..config import settings

JUNK = Path(__file__).with_name("junk.gitignore")
SAFE = ["-c", "core.hooksPath=/dev/null", "-c", f"core.excludesFile={JUNK}", "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false",
        "-c", "diff.ignoreSubmodules=all", "-c", "submodule.recurse=false", "-c", "core.quotePath=false"]
DIFF_MAX = 400_000
AS_SIDUS = {f"GIT_{x}_{k}": v for x in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "Sidus"), ("EMAIL", "sidus@localhost"))}
MARKERS = "^(<{7,}|>{7,}|[|]{7,})([[:space:]]|$)"   # what git writes around a conflict; more than 7 with conflict-marker-size
DIVIDER = "^={7}[[:space:]]*$"   # also a heading's underline, so it only counts while a merge is being resolved


class GitError(ValueError):
    pass


def manager_folders() -> list[str]:
    """Everything the project manager's sandbox can write to (manager_box.make), as real paths. Also with the sandbox
    off: what was left there while it was on is still there."""
    from .api import agents_dir
    data = settings.data_dir
    found = [settings.context_dir, os.path.join(settings.workspaces[0], "memory"), *agents_dir().glob("*/handoffs"),
             settings.claude_dir / "projects", data / "manager-home", asks.boxed_folder(), data / "pm" / asks.MANAGER_STATES]
    return [os.path.realpath(p) for p in found if p]


def trusted(cwd: str | Path, git_dir: str | None = None) -> str:
    """The real path of `cwd`, to run git in. Raises GitError if the project manager could have made or changed a
    repository git would use there. Looks without running git, at every .git from the folder up: git skips broken ones."""
    roots = manager_folders()

    def check(path: str | Path) -> str:
        real = os.path.realpath(path)
        for r in roots:
            if real == r or real.startswith(r.rstrip("/") + "/"):
                raise GitError(f"Sidus doesn't run git on {cwd}: the project manager can write to {r}, and a repository "
                               "there could run commands outside its sandbox.")
        return real

    def follow(g: Path) -> None:
        """Check a .git folder, or the one a .git file names, and the shared one a linked worktree names."""
        at = check(g)
        if os.path.isfile(at):
            text = os.fsdecode(Path(at).read_bytes()[:8192])
            at = check(g.parent / text.removeprefix("gitdir:").strip())
        both = [at]
        if os.path.isfile(shared := check(os.path.join(at, "commondir"))):
            both.append(check(os.path.join(at, os.fsdecode(Path(shared).read_bytes()[:8192]).strip())))
        for d in both:
            for name in ("config", "config.worktree"):
                check(os.path.join(d, name))

    real = check(cwd)
    try:
        if git_dir:
            follow(Path(git_dir))
            return real
        for at in (Path(real), *Path(real).parents):
            if os.path.lexists(at / ".git"):
                follow(at / ".git")
            if (at / "HEAD").is_file():   # a bare repository, or the inside of a .git
                follow(at)
    except OSError as e:
        raise GitError(f"{cwd}: {e}")
    return real


def git(*args: str, cwd: str | Path, env: dict | None = None, ok=(0,), timeout: float = 120) -> str:
    cwd = trusted(cwd, (env or {}).get("GIT_DIR"))
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        r = subprocess.run(["git", *SAFE, *args], cwd=cwd, env={**clean, "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0", **(env or {})},
                           capture_output=True, text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(f"git {args[0]}: {e}")
    if r.returncode not in ok:
        raise GitError((r.stderr.strip() or r.stdout.strip() or f"git {args[0]} failed")[:600])
    return r.stdout


def export(repo: str, ref: str, sub: str, out: Path) -> None:
    """Write the folder `sub` of a commit to `out`, byte for byte. Unlike `git archive` and checkout this ignores
    attributes, which can leave files out or rewrite them."""
    repo = trusted(repo)

    def run(*args: str, feed: bytes = b"") -> bytes:
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        try:
            r = subprocess.run(["git", *SAFE, *args], cwd=repo, env=clean, input=feed, capture_output=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise GitError(f"git {args[0]}: {e}")
        if r.returncode:
            raise GitError(r.stderr.decode(errors="replace").strip()[:600] or f"git {args[0]} failed")
        return r.stdout

    files = []
    for entry in run("ls-tree", "-r", "-z", "--full-tree", ref, "--", sub).split(b"\0")[:-1]:
        info, name = entry.split(b"\t", 1)
        mode, _, sha = info.split()
        path = os.fsdecode(name)
        if mode not in (b"100644", b"100755") or ".." in path.split("/"):
            raise GitError(f"{path} isn't a plain file, so it can't be deployed.")
        files.append((path, mode, sha))
    blobs = run("cat-file", "--batch", feed=b"".join(sha + b"\n" for _, _, sha in files))
    at = 0
    for path, mode, _ in files:
        end = blobs.index(b"\n", at)
        size = int(blobs[at:end].split()[2])
        f = out / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(blobs[end + 1:end + 1 + size])
        f.chmod(0o755 if mode == b"100755" else 0o644)
        at = end + size + 2


@dataclass
class Repo:
    top: str        # the checkout the folder is in
    common: str     # its .git folder, shared by all its worktrees
    sub: str        # the folder inside the checkout, "" for the top


def repo_of(cwd: str) -> Repo | None:
    """The repository that tracks a folder. A folder its repository ignores counts as having none, and
    so does one where git can't be trusted."""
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
    trusted(cwd)   # says why; repo_of only says there is none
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


class Markers(GitError):
    """Conflict markers are left in the files."""

    def __init__(self, paths: list[str]):
        super().__init__(f"Conflict markers are left in {', '.join(paths[:10])}" + (f" and {len(paths) - 10} more" if len(paths) > 10 else "") + ".")


def _marked(ref: str, pattern: str, cwd: str, env: dict | None = None) -> Counter:
    """How many lines of each file match, in a commit or "--cached" (what is staged)."""
    out = git("grep", "-a", "-c", "-z", "--no-color", "-E", "-e", pattern, ref, "--", cwd=cwd, env=env, ok=(0, 1))   # 1: none
    skip = 0 if ref == "--cached" else len(ref) + 1   # "commit:path"
    return Counter({m[1][skip:]: int(m[2]) for m in re.finditer(r"([^\0]+)\0(\d+)\n", out)})


def _merge_base(a: str, b: str, cwd: str) -> str:
    return git("merge-base", a, b, cwd=cwd, ok=(0, 1)).strip()   # "": unrelated histories


def _check_staged(task: dict, env: dict) -> None:
    """Raise Markers if what is staged has conflict markers that weren't there before. A file may be about them."""
    top, live = task["repo"], _merging(env["GIT_DIR"])
    head = git("rev-parse", "HEAD", cwd=task["worktree"], env=env).strip()
    old = _merge_base(head, live, top) if live else ""
    left = set()
    for pattern in (MARKERS, DIVIDER) if live else (MARKERS,):
        now = _marked("--cached", pattern, task["worktree"], env)
        if not now:
            continue
        had = _marked(head, pattern, top)
        if live:   # each side may have added some
            theirs, both = _marked(live, pattern, top), _marked(old, pattern, top) if old else {}
            had = {p: max(had[p], theirs[p], had[p] + theirs[p] - both.get(p, 0)) for p in now}
        left |= {p for p, n in now.items() if n > had.get(p, 0)}
    if left:
        raise Markers(sorted(left))


def _check_branch(top: str, commit: str, into: str) -> None:
    """Raise Markers if merging `commit` would bring conflict markers that `into` didn't have when they split."""
    if now := _marked(commit := git("rev-parse", f"{commit}^{{commit}}", cwd=top).strip(), MARKERS, top):
        base = _merge_base(into, commit, top)
        had = _marked(base, MARKERS, top) if base else {}
        if left := sorted(p for p, n in now.items() if n > had.get(p, 0)):
            raise Markers(left)


class Unfinished(GitError):
    """A merge that start_merge() began is still open."""

    def __init__(self):
        super().__init__("The merge wasn't finished.")


def _merging(git_dir: str) -> str | None:
    """The commit being merged there, if a merge isn't finished."""
    f = Path(git_dir) / "MERGE_HEAD"
    return f.read_text().split()[0] if f.is_file() else None


def merging(task: dict) -> bool:
    """Whether the merge that start_merge() began is still open: commit() would finish it with whatever is there."""
    return bool(_merging(_admin(task)))


def _stage(tree: str, env: dict) -> None:
    nested = []
    for at, dirs, files in os.walk(tree):
        if at != tree and (".git" in dirs or ".git" in files):
            nested.append(os.path.relpath(at, tree))
            dirs.clear()
    git("add", "-A", "--", ".", *(f":(exclude,literal){p}" for p in nested), cwd=tree, env=env)


def check_markers(task: dict) -> None:
    """Raise Markers if commit() would, without staging anything."""
    git_dir = _admin(task)
    with tempfile.TemporaryDirectory() as tmp:
        index = os.path.join(tmp, "index")
        shutil.copyfile(os.path.join(git_dir, "index"), index)
        e = {"GIT_DIR": git_dir, "GIT_WORK_TREE": task["worktree"], "GIT_INDEX_FILE": index}
        _stage(task["worktree"], e)
        _check_staged(task, e)


def commit(task: dict, author: str, summary: str) -> bool:
    """Commit what the worker left, and finish a merge that start_merge() began. True if there was anything. Raises
    Markers, with nothing committed, if conflict markers are left."""
    tree = task["worktree"]
    e = {"GIT_DIR": _admin(task), "GIT_WORK_TREE": tree, **AS_SIDUS,
         "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": "sidus@localhost"}
    _stage(tree, e)
    if not _merging(e["GIT_DIR"]) and not git("diff", "--cached", "--name-only", cwd=tree, env=e).strip():
        return False
    _check_staged(task, e)
    git("commit", "-q", "--no-verify", "-m", f"{task['title']}\n\n{summary.strip()[:4000]}\n\nSidus task #{task['id']}", cwd=tree, env=e)
    return True


def changes(task: dict, since: str | None = None) -> dict:
    """What the branch changes, from `since` or else its base: {"files": [{"path", "status", "added", "removed"}]}"""
    span = f"{since or task['base']}..{task['branch']}"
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


def built_on(task: dict, other: dict) -> bool:
    """True if `task`'s branch holds all of `other`'s. False too if either branch can't be read."""
    return task["repo"] == other["repo"] and holds(task["repo"], task["branch"], other["branch"])


def holds(repo: str, ref: str, commit: str) -> bool:
    """True if `ref` has `commit` in its history. False too if either can't be read."""
    try:
        return git("rev-list", "--count", f"{ref}..{commit}", "--", cwd=repo).strip() == "0"
    except GitError:
        return False


def contained(task: dict) -> str | None:
    """Why there is nothing left to merge: "empty" if the branch has no commits of its own, "included" if the branch it
    goes into has them all. None if it has unmerged commits or its worktree has uncommitted changes. Raises GitError
    if either branch is missing."""
    if not task["base_branch"]:
        return None
    commit, base = heads(task)
    if not holds(task["repo"], base, commit):
        return None
    if task["worktree"] and os.path.isdir(task["worktree"]):
        git_dir = _admin(task)
        env = {"GIT_DIR": git_dir, "GIT_WORK_TREE": task["worktree"]}
        if _merging(git_dir) or git("--no-optional-locks", "status", "--porcelain", "--untracked-files=normal",
                                    cwd=task["worktree"], env=env):
            return None
    return "empty" if holds(task["repo"], task["base"], commit) else "included"


class Conflict(GitError):
    """The branch doesn't merge."""


def heads(task: dict) -> tuple[str, str]:
    """The commits a merge would join: the task's branch, and the branch it goes into."""
    into = f"refs/heads/{task['base_branch']}" if task["base_branch"] else "HEAD"
    branch, base = git("rev-parse", f"refs/heads/{task['branch']}^{{commit}}", f"{into}^{{commit}}", "--", cwd=task["repo"]).split()[:2]
    return branch, base


def conflicts(task: dict) -> list[str]:
    """The files in which the branch conflicts with the one it goes into. Touches no checkout."""
    commit, base = heads(task)
    out = git("merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", base, commit, cwd=task["repo"], ok=(0, 1))
    return [p for p in out.split("\0")[1:] if p]   # the first is the tree


def start_merge(task: dict) -> str:
    """Begin merging the branch the task goes into, in its new worktree, and leave the conflicts for the worker.
    commit() finishes it. Returns the commit being merged."""
    _, live = heads(task)
    try:
        git("-c", "rerere.enabled=false", "-c", "merge.conflictStyle=diff3", "merge", "--no-ff", "--no-commit", "--no-verify", live,
            cwd=task["worktree"], env=AS_SIDUS)
    except GitError:
        if not _merging(_admin(task)):   # it didn't begin
            raise
    return live


def trial_merge(task: dict, path: Path, commit: str, base: str) -> None:
    """A throwaway worktree at `path` holding what merging `commit` into `base` gives. Raises Conflict if it doesn't merge, and
    Markers if the branch has conflict markers in it."""
    top = task["repo"]
    _check_branch(top, commit, base)
    git("worktree", "prune", cwd=top)
    git("worktree", "add", "-q", "--detach", str(path), base, cwd=top)
    try:
        git("merge", "--no-ff", "--no-edit", "--no-verify", commit, cwd=path, env=AS_SIDUS)
    except GitError as e:
        clash = git("diff", "--name-only", "--diff-filter=U", cwd=path).split("\n")[:-1]
        raise Conflict(f"Conflicts in {', '.join(clash[:10])}." if clash else str(e))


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
    _check_branch(top, task["branch"], "HEAD")
    who = {}
    if not git("config", "user.email", cwd=top, ok=(0, 1)).strip():   # git refuses to merge for nobody
        who = AS_SIDUS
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
