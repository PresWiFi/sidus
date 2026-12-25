"""The project manager asks for a deploy of Sidus; the owner decides, with a click on each one or once for all of them
(the setting "Deploy without a click").

request() takes a note and nothing else: the repository and the live branch are the owner's settings. It pins the commit
and records what deploying it would change. approve() is reached only through the owner's web sign-in (the guard in
app.py) or, with that setting on, by start(). It exports the pinned commit and hands it to policy.start_job, which backs up, checks and rolls back as always."""
from __future__ import annotations

import hashlib
import os
import subprocess
import time
from pathlib import Path

from . import deploy, memory, policy, worktrees

KEY = "deploy_request"   # one at a time: a new request replaces the one that waits
NOTE_MAX = 1000
SHOWN = 100              # commits and files on the card
LOOK_BACK = 300          # commits compared with the installed code to find the live one


def _requirements(text: str) -> set[str]:
    return {line for x in text.splitlines() if (line := x.split("#", 1)[0].strip())}


def _tree(repo: str, commit: str) -> dict[str, str]:
    """path -> blob of the package in a commit: what a deploy copies."""
    out = {}
    for entry in worktrees.git("ls-tree", "-r", "-z", "--full-tree", commit, "--", "sidus", cwd=repo).split("\0")[:-1]:
        info, path = entry.split("\t", 1)
        out[path] = info.split()[2]
    return out


def _installed(target: Path) -> dict[str, str]:
    """The same for the installed package."""
    out = {}
    for at, dirs, files in os.walk(target / "sidus"):
        dirs[:] = [x for x in dirs if x != "__pycache__"]
        for name in files:
            p = Path(at) / name
            data = p.read_bytes()
            out[p.relative_to(target).as_posix()] = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()  # noqa: S324
    return out


def _live_commit(repo: str, commit: str, installed: dict) -> str | None:
    """The commit that brought exactly the installed package. No record is kept of it: a rollback or a deploy by hand
    would make it wrong. Later commits that didn't touch the package count as new, which errs on the side of showing
    more, and of refusing if one of them changed requirements.txt."""
    for c in worktrees.git("rev-list", "--first-parent", "-n", str(LOOK_BACK), commit, "--", "sidus", cwd=repo).split():
        if _tree(repo, c) == installed:
            return c
    return None


def _refuse_now(d, now: float) -> None:
    if d.limits()["paused"]:
        raise ValueError("Stop all is on. The owner has to resume first.")
    if policy.deploying(d, now):
        raise ValueError("A deploy is running. Try again when it's done.")


def _source(d) -> tuple[str, str]:
    s = policy.get_settings(d)
    repo, branch = s["deploy_repo"], s["deploy_branch"]
    if not repo or not branch:
        raise ValueError("The owner has to set the Sidus checkout and its live branch first (Settings > Automation).")
    if not os.path.isfile(os.path.join(repo, "sidus", "__init__.py")) or repo == os.path.realpath(policy.install_dir()):
        raise ValueError("The checkout in Settings > Automation isn't a Sidus repository to deploy from.")
    return repo, branch


def _check_requirements(repo: str, commit: str, live: str | None) -> None:
    """A deploy doesn't install packages, so it can't bring other requirements."""
    def show(c: str) -> str:
        there = worktrees.git("ls-tree", "--name-only", c, "--", "requirements.txt", cwd=repo).strip()
        return worktrees.git("show", f"{c}:requirements.txt", cwd=repo) if there else ""

    have = Path(policy.install_dir()) / "requirements.txt"
    if have.is_file():
        old = have.read_text(encoding="utf-8", errors="replace")
    elif live:
        old = show(live)
    else:
        raise ValueError(f"Can't tell whether requirements.txt changed: {have} is missing and the installed code matches "
                         "no recent commit. The owner has to put the installed version's file there.")
    if _requirements(old) != _requirements(show(commit)):
        raise ValueError("requirements.txt changed, and a deploy doesn't install packages. The owner has to install them "
                         f"on the server and copy the new file to {have} first.")


def request(d, note: str, now: float | None = None, requester: str | None = None) -> dict:
    now = now or time.time()
    note = (note or "").strip()
    if not note:
        raise ValueError("Say in the note what this deploy brings and how it was checked.")
    _refuse_now(d, now)
    repo, branch = _source(d)
    target = Path(policy.install_dir())
    commit = worktrees.git("rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}", cwd=repo).strip()
    old, new = _installed(target), _tree(repo, commit)
    live = _live_commit(repo, commit, old)
    _check_requirements(repo, commit, live)
    span = f"{live}..{commit}" if live else commit
    log = worktrees.git("log", f"-n{SHOWN if live else 20}", "--format=%h%x00%s", span, "--", cwd=repo).splitlines()
    files = [{"path": p, "status": "added" if p not in old else "deleted" if p not in new else "changed"}
             for p in sorted(old.keys() | new.keys()) if old.get(p) != new.get(p)]
    requester = (requester or d.pm()["nick"]).strip()
    r = {"id": int(now * 1000), "requester": requester, "note": note[:NOTE_MAX], "created": now, "repo": repo, "branch": branch, "commit": commit,
         "version": _version(repo, commit), "live_version": deploy.version_of(target), "live_commit": live,
         "commits": [dict(zip(("id", "subject"), x.split("\0", 1))) for x in log],
         "commits_total": int(worktrees.git("rev-list", "--count", span, "--", cwd=repo)) if live else None,
         "files": files[:SHOWN], "files_total": len(files)}
    d.set_meta(KEY, r)
    d.log("deploy", f"Deploy of Sidus {r['version']} ({commit[:7]}) requested by {requester}: {note[:300]}")
    return r


def _version(repo: str, commit: str) -> str:
    return deploy.version_in(worktrees.git("show", f"{commit}:sidus/__init__.py", cwd=repo))


def _pending(d, request_id: int) -> dict:
    r = d.get_meta(KEY)
    if not r or r["id"] != request_id:
        raise ValueError("This deploy request is gone or was replaced by a newer one.")
    return r


def start(r, note: str) -> dict:
    """The project manager asked and the owner allowed deploys without a click: the same request, approved at once."""
    with r.lock:
        if not policy.get_settings(r.d)["deploy_direct"]:
            raise ValueError("The owner has to click Deploy.")
        req = request(r.d, note)
        approve(r, req["id"], clicked=False)
        return req


def approve(r, request_id: int, now: float | None = None, clicked: bool = True) -> dict:
    """The owner clicked Deploy, or start() did. Things may have changed since the request, so everything is checked again."""
    now = now or time.time()
    with r.lock:
        d = r.d
        req = _pending(d, request_id)
        _refuse_now(d, now)
        repo, branch = _source(d)
        if (repo, branch) != (req["repo"], req["branch"]):
            raise ValueError("The checkout or live branch in Settings changed since this request. Ask for a new one.")
        commit, head = req["commit"], worktrees.git("rev-parse", "--verify", f"refs/heads/{branch}", cwd=repo).strip()
        if worktrees.git("rev-list", "--count", f"{head}..{commit}", "--", cwd=repo).strip() != "0":
            raise ValueError(f"The requested commit is no longer on {branch}. Ask for a new request.")
        _check_requirements(repo, commit, _live_commit(repo, commit, _installed(Path(policy.install_dir()))))

        def export(work: Path) -> Path:
            worktrees.export(repo, commit, "sidus", work / "code")
            return work / "code"

        try:
            policy.start_job(r, "deploy", None, export, now)
        except (ValueError, OSError, subprocess.SubprocessError) as e:
            d.set_meta("deploy_state", {"state": "failed", "detail": str(e)[:500]})
            with d.lock:
                memory.cover(d, d.log("deploy", f"Couldn't start the deploy{' you approved' if clicked else ''}: {e}"))
            raise ValueError(f"Couldn't start the deploy: {e}")
        d.set_meta(KEY, None)
        if head == commit:
            d.set_meta("deploy_pending", None)   # an automatic deploy that waits would bring the same commit
        what = f"Sidus {req['version']} ({commit[:7]})"
        if clicked:
            with d.lock:
                event = d.log("deploy", f"You approved the deploy of {what}")
                memory.decide(d, f"You approved the deploy of {what}.", [f"deploy:{commit}"], events=[event])
        else:
            text = f"{req.get('requester') or d.pm()['nick']} started the deploy of {what} without a click"
            with d.lock:
                event = d.log("deploy", f"{text}: {req['note'][:300]}")
                memory.decide(d, f"{text}.\nNote: {memory.secretless(req['note'])}", [f"deploy:{commit}"], by="pm",
                              events=[event])
            r.notify(f"Deploying Sidus {req['version']}", f"{text}.\n{req['note']}\nRoll back: {policy.base_url()}/#/rollback")
        return d.get_meta("deploy_state")


def dismiss(d, request_id: int) -> None:
    req = _pending(d, request_id)
    d.set_meta(KEY, None)
    what = f"the deploy request for Sidus {req['version']} ({req['commit'][:7]})"
    with d.lock:
        event = d.log("deploy", f"You dismissed {what}")
        memory.decide(d, f"You dismissed {what}.", [f"deploy:{req['commit']}"], events=[event])
