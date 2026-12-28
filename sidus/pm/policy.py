"""The owner's automation policy: merge proposed tasks that pass the rules, deploy merges of Sidus itself, and the test
commands Sidus runs on finished code tasks.

Off by default. Only the owner's web sign-in reaches these settings (the guard in app.py), and no MCP tool does, so
the project manager and workers still can't merge or deploy. Settings are in pm.db meta ("policy")."""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from fnmatch import fnmatch
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..config import env, settings
from ..notify.telegram import token_path
from . import deploy, routing, worktrees

router = APIRouter(prefix="/api/pm")

# Business templates add workers and goals on one click, so a change to them is the owner's to merge, also with merge_sidus.
TEMPLATE_PATHS = ["sidus/templates/*", "sidus/pm/templates.py"]
# For the Sidus repository these always apply, whatever the owner saved: code that can change this policy must not be
# able to merge itself. The owner's patterns are added to them.
PROTECTED = ["sidus/**", "tests/**", "proxmox/**", "docs/security.md", "sidus/integrations.py",   # integrations.py: what integration tokens can reach
             "*.env*", "requirements*.txt",
             ".gitattributes",
             "*.py", "*.pyw", "*.pth",   # root modules can shadow libraries, wherever Sidus runs from the checkout
             *TEMPLATE_PATHS]
COMPILED = (".so", ".pyd", ".pyc")
# With merge_sidus on, these are held instead of PROTECTED. The guard tests install what the merge result asks for.
PACKAGING = ["*requirements*", "*constraints*.txt", "pyproject.toml", "setup.py", "setup.cfg", "MANIFEST.in", "Pipfile*",
             "*.lock", "uv.toml", "pip.conf", ".python-version", "*.whl", "*.pth", "*.egg-link", "*.egg-info", "*.dist-info",
             "package.json", "package-lock.json"]
UNREADABLE = [".gitattributes", ".gitmodules"]   # they change what a diff shows, or what is in the checkout
DEPLOY_AFTER = ("clicked", "any")   # which merges into the live branch are deployed
DEFAULTS = {"auto_merge": False, "auto_deploy": False, "deploy_busy": False, "protected": [],
            "deploy_repo": "", "deploy_branch": "", "deploy_after": "clicked", "test_cmd": "",
            "merge_sidus": False,       # Sidus's own code merges without a click, by rules of its own: see click_free
            "manager_sandbox": False,   # the project manager's chat runs in a sandbox (manager_box.py)
            "task_limits": False, "task_memory_mb": 2048, "task_cpu_percent": 200,
            "network_limits": False,    # sandboxes reach public addresses only, through netproxy.py
            "deploy_direct": False,     # its request_deploy starts the deploy without the owner's click
            "release_agent": False,     # the team gets a release agent, which plans and proposes (release.py)
            "pm_approves": False,       # briefs say the project manager may approve for the owner; wording only
            "pm_hires": False,          # the project manager decides hire requests, within the limits in hires.py
            "pm_same_authority": False, # a project manager that only proposes on its platform decides like on Claude (authority.py)
            "pm_team": False,           # the project manager changes its team, within the limits in teams.py
            "team_month_tokens": 3_000_000, "team_max_added": 3,   # for the workers it adds or hires: hires.check_budget
            "test_cmds": {}}   # repository -> command; test_cmd is for the repositories without their own
HELD = "Not merged automatically: "
STALE_DEPLOY = 10 * 60   # a deploy that hasn't reported by now is gone
TEST_TIMEOUT = 30 * 60
LOG_CAP = 64 * 1024   # bytes of a test run's output that are kept
GUARDS = "tests/guards"   # tests of Sidus's security rules, run from the live branch's copy


def get_settings(d) -> dict:
    return {**DEFAULTS, **(d.get_meta("policy") or {})}


def command_for(s: dict, repo: str) -> str:
    """The test command for a repository; "" if none is set."""
    return s["test_cmds"].get(os.path.realpath(repo)) or s["test_cmd"]


def _commands(given: dict, stored: dict) -> dict:
    """Only new or changed entries are checked: a repository that has moved since mustn't block saving."""
    out = {}
    for path, command in given.items():
        if not (command := command.strip()):
            continue
        path = os.path.expanduser(path.strip())
        if stored.get(path) == command:
            out[path] = command
            continue
        repo = os.path.isdir(path) and worktrees.repo_of(path)
        if not repo:
            raise ValueError(f"Test commands are per git repository, and {path} isn't one.")
        out[os.path.realpath(repo.top)] = command
    return out


def set_settings(d, changes: dict) -> dict:
    old = get_settings(d)
    new = old | {k: v for k, v in changes.items() if k in DEFAULTS and v is not None}
    new["protected"] = [p.strip() for p in new["protected"] if p.strip()]
    new["deploy_branch"] = new["deploy_branch"].strip()
    new["test_cmd"] = new["test_cmd"].strip()
    for key, low, high in (("task_memory_mb", 256, 131072), ("task_cpu_percent", 10, 6400),
                           ("team_month_tokens", 1000, 100_000_000), ("team_max_added", 0, 20)):
        try:
            new[key] = int(new[key])
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a whole number.") from None
        if not low <= new[key] <= high:
            raise ValueError(f"{key} must be {low:,} to {high:,}.")
    if changes.get("test_cmds") is not None:
        new["test_cmds"] = _commands(new["test_cmds"], old["test_cmds"])
    if new["deploy_after"] not in DEPLOY_AFTER:
        raise ValueError("Deploy after a clicked merge, or after any merge.")
    if repo := new["deploy_repo"].strip():
        repo = os.path.realpath(os.path.expanduser(repo))
    new["deploy_repo"] = repo
    changed = any(new[k] != old[k] for k in ("auto_deploy", "deploy_repo", "deploy_branch"))
    if new["auto_deploy"]:
        if changed and (not repo or not os.path.isfile(os.path.join(repo, "sidus", "__init__.py")) or not new["deploy_branch"]):
            raise ValueError("Auto-deploy needs the Sidus checkout to deploy from and its live branch.")
        if changed and repo == os.path.realpath(install_dir()):
            raise ValueError("The checkout can't be the installed copy.")
    else:
        d.set_meta("deploy_pending", None)
    if new["manager_sandbox"] and not old["manager_sandbox"]:   # say now why it can't start
        from . import manager_box
        from .api import agents_dir
        manager_box.check(d, agents_dir())
    if new["network_limits"] and not old["network_limits"]:
        from . import sandbox
        why = sandbox.broken(net=True) if sandbox.enabled() else "The worker sandbox is off (SIDUS_SANDBOX)."
        if why:
            raise ValueError(f"The network limits can't be turned on. {why}")
    if new["release_agent"] != old["release_agent"]:
        from . import sandbox
        if new["release_agent"] and not sandbox.enabled():   # an unboxed worker could read pm-token
            raise ValueError("The release agent needs the worker sandbox, and it's off (SIDUS_SANDBOX).")
        d.set_release_agent(new["release_agent"])
    d.set_meta("policy", new)
    d.set_meta("merge_held", None)   # look at held tasks again
    from . import memory
    if lines := memory.changes(old, new, DEFAULTS, "policy"):
        memory.decide(d, "You changed policy settings.\n" + "\n".join(lines.values()), lines)
    return new


def turn_off_deploy(d) -> None:
    d.set_meta("policy", get_settings(d) | {"auto_deploy": False, "deploy_direct": False})
    d.set_meta("deploy_pending", None)


def _stem(name: str) -> str:
    """The name Python would import a file as: auth.cpython-313.so and auth.py are both "auth"."""
    return name.split(".", 1)[0] if not name.startswith(".") else name


def _matches(path: str, pattern: str) -> bool:
    """A pattern without a slash is tried on every component of the path; one with a slash on every leading part of it.
    A pattern for a .py file also matches what would be imported instead of it (a package, a compiled file)."""
    pattern = pattern.lower().removesuffix("/**").removesuffix("/*").rstrip("/")
    parts = path.lower().split("/")
    module = pattern.removesuffix(".py") if pattern.endswith(".py") and pattern != "*.py" else None
    if "/" not in pattern:
        return any(fnmatch(c, pattern) or bool(module) and fnmatch(_stem(c), module) for c in parts)
    for i in range(len(parts)):
        lead = "/".join(parts[:i + 1])
        if fnmatch(lead, pattern) or module and fnmatch("/".join([*parts[:i], _stem(parts[i])]), module):
            return True
    return False


def protected_in(paths: list[str], patterns: list[str]) -> list[str]:
    """The paths that match a pattern. "name/**" is the top folder (or module) `name`."""
    def hit(p: str, x: str) -> bool:
        if x.endswith("/**") and "/" not in x[:-3]:
            return _stem(p.lower().split("/", 1)[0]) == x[:-3].lower()
        return _matches(p, x)
    return [p for p in paths if any(hit(p, x) for x in patterns)]


def base_url() -> str:
    """Where links in messages lead: SIDUS_PUBLIC_URL, else this machine's address on the local network."""
    if settings.public_url:
        return settings.public_url
    host = settings.host
    if host in ("", "0.0.0.0", "::"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("192.0.2.1", 9))   # sends nothing: only picks the address the default route uses
                host = s.getsockname()[0]
        except OSError:
            host = "127.0.0.1"
    return f"http://{f'[{host}]' if ':' in host else host}:{settings.port}"


# ---------- merging ----------

def _brought(t: dict) -> list[tuple[str, str, str, str]]:
    """(path, old mode, new mode, status) of every file the merge would change, including those of work the branch
    was built on."""
    parts = worktrees.git("diff", "--no-renames", "--ignore-submodules=none", "--raw", "-z", f"HEAD...{t['branch']}", "--", cwd=t["repo"]).split("\0")
    out = []
    for info, path in zip(parts[::2], parts[1::2]):
        old, new, _, _, status = info.lstrip(":").split()
        out.append((path, old, new, status))
    return out


def is_sidus(repo: str, deploy_repo: str) -> bool:
    """Whether merging into this repository can change the Sidus that is running or gets deployed."""
    real = os.path.realpath(repo)
    if real in (os.path.realpath(install_dir()), deploy_repo):
        return True
    if deploy_repo and os.path.isdir(deploy_repo) \
            and worktrees.common_dir({"repo": repo}) == worktrees.common_dir({"repo": deploy_repo}):
        return True
    return bool(worktrees.git("ls-tree", "--name-only", "HEAD", "--", "sidus/__init__.py", "sidus/pm/policy.py",
                              cwd=repo).strip())


# ---------- what damage a change could do ----------
# Asked of reviewers and the project manager about Sidus changes. Merging depends on it only with merge_sidus on.

DAMAGE_QUESTION = ("Does this change who can sign in, approve, merge or deploy; what a box, token or the operator can "
                   "reach; how secrets are handled; or can it delete stored data?")
DAMAGE_ANSWERS = ("yes", "no", "unsure")
DAMAGE_PROPS = {"damage": {"type": "string", "enum": list(DAMAGE_ANSWERS), "description": DAMAGE_QUESTION},
                "damage_reason": {"type": "string", "description": "Why. Needed when damage is yes or unsure."}}


def asks_damage(d, t: dict | None) -> bool:
    """Whether this task's changes are to Sidus. If the repository can't be read, ask."""
    if not t or t["kind"] != "code" or not t["repo"]:
        return False
    try:
        return is_sidus(t["repo"], get_settings(d)["deploy_repo"])
    except (ValueError, OSError):
        return True


def damage_answer(answer: str | None, reason: str | None, commit: str) -> dict:
    """The answer to store, tied to the commit it is about."""
    reason = (reason or "").strip()[:1000]
    if answer not in DAMAGE_ANSWERS:
        raise ValueError(f"damage must be yes, no or unsure. {DAMAGE_QUESTION}")
    if answer != "no" and not reason:
        raise ValueError(f"Say why in damage_reason when damage is {answer}.")
    return {"answer": answer, "reason": reason, "commit": commit}


def branch_head(t: dict) -> str:
    """The commit the task's branch is at; "" if the branch is gone."""
    return worktrees.git("rev-parse", "--verify", "-q", f"refs/heads/{t['branch']}", cwd=t["repo"], ok=(0, 1)).strip()


def void_damage(d, t: dict) -> None:
    """Mark the answers about an older commit than the branch is at now. A merged or discarded task keeps what it had."""
    if not t["branch"] or t["merge"] in ("merged", "discarded"):
        return
    rows = [x for x in (t, *d.reviews(t["id"], every=True)) if x["damage"] and not x["damage"].get("void")]
    if not rows:
        return
    try:
        head = branch_head(t)
    except (ValueError, OSError):
        return
    for x in rows:
        if x["damage"]["commit"] != head:
            d.set_task(x["id"], damage=x["damage"] | {"void": True})


def protected_changes(t: dict, extra: list[str]) -> list[str]:
    """The paths in a merge into Sidus that only the owner may merge."""
    changed = _brought(t)
    paths = [c[0] for c in changed]
    hit = set(protected_in(paths, PROTECTED + extra))
    for path, old, new, status in changed:
        if {"120000", "160000"} & {old, new} or path.lower().endswith(COMPILED):
            hit.add(path)
        elif status == "A" and "/" in path and not worktrees.git(
                "ls-tree", "--name-only", "HEAD", "--", path.rsplit("/", 1)[0], cwd=t["repo"]).strip() \
                and path.rsplit("/", 1)[1].startswith("__init__."):
            hit.add(path)   # a new package
    return [p for p in paths if p in hit]


def _discarded_in(d, t: dict) -> list[int]:
    """Discarded tasks whose commits the branch holds and the checkout doesn't."""
    heads = [*t["built_from"], *(d.get_meta("discarded_heads") or [])]
    out = set()
    for task_id, sha in heads:
        x = d.task(task_id)
        if not x or x["merge"] != "discarded" or x["repo"] != t["repo"]:
            continue
        if not worktrees.git("rev-parse", "--verify", "-q", f"{sha}^{{commit}}", cwd=t["repo"], ok=(0, 1)):
            continue   # pruned, so no branch holds it
        count = lambda span: worktrees.git("rev-list", "--count", span, "--", cwd=t["repo"]).strip()  # noqa: E731
        if count(f"{t['branch']}..{sha}") == "0" and count(f"HEAD..{sha}") != "0":
            out.add(task_id)
    return sorted(out)


def _chain(d, t: dict) -> list[dict]:
    """The task and the earlier attempts it retries."""
    out = [t]
    while out[-1]["retry_of"] and (x := d.task(out[-1]["retry_of"])):
        out.append(x)
    return out


# ---------- Sidus's own code without a click (merge_sidus) ----------

def click_free(r, s: dict) -> bool:
    """Whether merge_sidus applies now: only while the project manager's chat runs in its sandbox. Without it the chat
    could change the checkout, the database or the answers these rules rely on."""
    if not s["merge_sidus"]:
        return False
    from . import manager_box
    from .. import tmux
    from .runner import PM_SESSION
    if not manager_box.wanted(r.d):
        return False
    try:
        tabs = r.list_sessions()
    except (tmux.TmuxError, ValueError, OSError):
        return False
    main = next((x for x in tabs if x["name"] == PM_SESSION), None)
    if not manager_box.boxed(main) or manager_box.ended(main):
        return False
    # An earlier chat of the project manager can be open in another tab.
    return all(manager_box.boxed(x) for x in tabs if x.get("claude_id") and r.d.chat(x["claude_id"]))


def _name(d, x: dict) -> str:
    """The reviewer who did review task `x`."""
    return f"{(d.agent(x['agent']) or {}).get('nick', x['agent'])} (reviewer, #{x['id']})"


def _uncounted(x: dict, authors: set[str], head: str) -> str | None:
    """Why an approval isn't enough to merge Sidus's code, or None."""
    ran = x["ran_as"] or {}
    if x["agent"] in authors:
        return "worked on the change too"
    if ran.get("tier") not in ("plan", "paid") or ran.get("adapter") == "local" or str(ran.get("model")).endswith(":free"):
        return "didn't run on a plan or paid model"
    if not head or x["base"] != head:
        return f"looked at commit {(x['base'] or 'unknown')[:8]}, and the branch is at {head[:8] or 'none'}"
    if x["damage"].get("commit") != head:
        return "didn't say what damage the change could do"
    return None


def _review_holds(d, t: dict, chain: list[dict], authors: set[str]) -> list[str]:
    """What the reviewers and the project manager hold. Nobody's answer lifts another's."""
    out, head, reviews = [], branch_head(t), d.reviews(t["id"])
    approved = [x for x in reviews if x["status"] == "done" and x["verdict"] == "approve"]
    out += [f"{_name(d, x)} holds it: didn't approve it" for x in reviews if x not in approved]
    why = [(x, _uncounted(x, authors, head)) for x in approved]
    if not reviews:
        out.append("Sidus holds it: no review by another worker approved it (ask for one on the Tasks page)")
    # One approval that counts is enough, but a retry's must count itself to replace the review before it.
    none = all(w for _, w in why)
    out += [f"Sidus holds it: the approval of {_name(d, x)} doesn't count, because this reviewer {w}"
            for x, w in why if w and (none or x["retry_of"])]
    # Also answers about older commits, and about the attempts this one carries on: a new commit or a retry lifts nothing.
    for x in (x for y in chain for x in d.reviews(y["id"], every=True)):
        if x["damage"].get("answer") in ("yes", "unsure"):
            out.append(f"{_name(d, x)} holds it: could do damage: {x['damage']['answer']}. {x['damage']['reason']}")
    mine, pm = t["damage"], f"{d.pm()['nick']} (project manager) holds it"
    if not mine.get("answer"):
        out.append(f"{pm}: hasn't said what damage it could do")
    elif not head or mine["commit"] != head:
        out.append(f"{pm}: the damage answer is about commit {mine['commit'][:8]}, and the branch is at {head[:8] or 'none'}")
    elif mine["answer"] != "no":
        out.append(f"{pm}: could do damage: {mine['answer']}. {mine['reason']}")
    return out


def _binary(t: dict) -> set[str]:
    """The changed files that git shows no text for."""
    lines = worktrees.git("diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--numstat", "-z",
                          f"HEAD...{t['branch']}", "--", cwd=t["repo"]).split("\0")
    return {x.split("\t", 2)[2] for x in lines if x.startswith("-\t-\t")}


def _runs_from(repo: str) -> bool:
    """Whether the running or the installed Sidus is in this checkout, so that a merge changes it at once."""
    top = Path(repo).resolve()
    return any(p.resolve().is_relative_to(top) for p in (Path(__file__), Path(install_dir()), Path(install_dir()) / "sidus"))


def _file_holds(d, t: dict, s: dict) -> list[str]:
    """What is held because of the files or the checkout."""
    changed, binary = _brought(t), _binary(t)
    paths = [c[0] for c in changed]
    odd = set(protected_in(paths, UNREADABLE)) | binary
    odd |= {p for p, old, new, _ in changed if {"120000", "160000"} & {old, new} or p.lower().endswith(COMPILED)}
    out = []
    for hit, who in ((protected_in(paths, [GUARDS]), "Sidus holds it: it changes the guard tests"),
                     (protected_in(paths, TEMPLATE_PATHS), "Sidus holds it: it changes the business templates"),
                     (protected_in(paths, PACKAGING), "Sidus holds it: it changes requirements or packaging files"),
                     ([p for p in paths if p in odd], "Sidus holds it: a reviewer can't read these in the diff"),
                     (protected_in(paths, s["protected"]), "The owner holds it: it changes files protected in Settings > Automation")):
        if hit:
            out.append(f"{who}: {', '.join(hit[:8])}" + (f" and {len(hit) - 8} more" if len(hit) > 8 else ""))
    if _runs_from(t["repo"]):
        out.append("Sidus holds it: Sidus runs straight from this checkout, so a merge would change it at once")
    if not _guards_commit(d, t):
        out.append(f"Sidus holds it: the live branch has no guard tests ({GUARDS})")
    return out


def reasons(r, t: dict, free: bool = False) -> list[str]:
    """Why a proposed task can't be merged without the owner, apart from the test run. Empty if it can.
    What the worker says about its tests counts for nothing. `free`: it is Sidus's code and click_free() applies; each
    reason then names who holds it."""
    d, out = r.d, []
    s = get_settings(d)
    if t["kind"] != "code" or t["status"] != "done":
        out.append("the task didn't finish successfully")
    if t["proposed"]:
        out.append("the project manager only proposes on its platform, so its merges are yours")
    chain = _chain(d, t)
    if any(x["unreported"] for x in chain):
        out.append("a worker ended without reporting, so its work isn't verified")
    authors = {a for x in chain for a in (x["agent"], *(y["agent"] for y in x["attempts"]))}
    reviews = d.reviews(t["id"])
    if free:
        pass   # _review_holds
    elif any(x["verdict"] != "approve" or x["retry_of"] and (x["status"] != "done" or x["agent"] in authors) for x in reviews):
        # A retry by an author doesn't replace the review before it.
        out.append("the review didn't approve it")
    elif not any(x["status"] == "done" and x["agent"] not in authors for x in reviews):
        out.append("no review by another worker approved it (ask for one on the Tasks page)")
    earlier = {x["id"] for x in chain[1:]}
    others = [o["id"] for o in d.tasks(limit=100_000)
              if o["id"] != t["id"] and o["id"] not in earlier and o["branch"] and o["collected"]
              and o["merge"] not in ("merged", "discarded") and worktrees.built_on(t, o)]
    if others:
        out.append("it would also merge the unmerged work of " + ", ".join(f"#{i}" for i in sorted(others)))
    if gone := _discarded_in(d, t):
        out.append("it is built on the discarded work of " + ", ".join(f"#{i}" for i in gone))
    if not free and is_sidus(t["repo"], s["deploy_repo"]) and (hit := protected_changes(t, s["protected"])):
        out.append(f"it changes protected files: {', '.join(hit[:8])}")
    if not command_for(s, t["repo"]):
        out.append("no test command is set (Settings > Automation)")
    if free:
        return [*_review_holds(d, t, chain, authors), *_file_holds(d, t, s), *(f"Sidus holds it: {x}" for x in out)]
    return out


def _no_sandbox() -> str | None:
    from . import sandbox
    if not sandbox.enabled():
        return "the test command only runs in the worker sandbox, and it is off (SIDUS_SANDBOX)"
    return sandbox.problem()


def _guards_commit(d, t: dict) -> str | None:
    """The commit whose guard tests check this task: the live branch's, or what the checkout has if no live branch is
    set for it. None if it isn't a Sidus repository or that commit has no guards."""
    s = get_settings(d)
    repo, live = t["repo"], s["deploy_repo"]
    if not is_sidus(repo, live):
        return None
    ref = "HEAD"
    if s["deploy_branch"] and live and os.path.isdir(live) and worktrees.common_dir(t) == worktrees.common_dir({"repo": live}):
        ref = f"refs/heads/{s['deploy_branch']}"
    commit = worktrees.git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=repo).strip()
    return commit if worktrees.git("ls-tree", "--name-only", commit, "--", GUARDS, cwd=repo).strip() else None


def _guard_setup(tree: Path, live: Path) -> str:
    """Makes ./venv with what the merge result needs, and pytest as the live branch pins it."""
    python, needs = shlex.quote(sys.executable), f"-r {shlex.quote(str(tree / 'requirements.txt'))} " \
                                                 f"-r {shlex.quote(str(live / 'requirements-dev.txt'))}"
    return (f"if command -v uv >/dev/null; then uv venv -q --no-config --python {python} venv && "
            f"uv pip install -q --no-config -p venv/bin/python {needs}; "
            f"else {python} -m venv venv && venv/bin/python -m pip install -q {needs}; fi")


def _guard_command(tree: Path, live: Path) -> str:
    run = " ".join(shlex.quote(str(x)) for x in (Path(__file__).with_name("guard_run.py"), tree, live / GUARDS))
    return (f'cd "$HOME" && {{ {_guard_setup(tree, live)}; }} && venv/bin/python -I {run} && '
            '{ test -e guards-passed || { echo "they ended early"; exit 1; }; }')


def _run_all(r, t: dict, command: str, base: Path, merge_into) -> tuple[str, str]:
    """For Sidus itself the live guard tests, then the owner's command. Each gets a copy of its own of the merge result,
    made by merge_into(path), so neither sees what the other left."""
    if commit := _guards_commit(r.d, t):
        live = base / "live"

        def prepare(tree: Path) -> None:
            for sub in (GUARDS, "requirements-dev.txt"):
                worktrees.export(t["repo"], commit, sub, live)
            merge_into(tree)
        state, detail = _sandboxed(r, t, _guard_command(base / "tree", live), base, prepare, "guard tests", [live])
        if state != "passed":
            return state, detail
    return _sandboxed(r, t, command, base, merge_into)


def _sandboxed(r, t: dict, command: str, base: Path, checkout, what: str = "test command", read=()) -> tuple[str, str]:
    """Run a command in the sandbox, in a throwaway worktree that checkout(path) makes; it can also read the folders
    in `read`. A worker's code runs here, so never without the sandbox. `what` names it in messages.
    Returns ("passed" | "failed" | "timeout" | "stopped", the end of the output or why). "Stop everything" (r.halt) ends the run."""
    from . import sandbox
    shutil.rmtree(base, ignore_errors=True)
    tree, home = base / "tree", base / "home"
    home.mkdir(mode=0o700, parents=True)
    try:
        checkout(tree)
        box = sandbox.Box(home=home, cwd=str(tree), state=base)
        limits = get_settings(r.d)
        if limits["task_limits"]:
            if not sandbox.enabled():
                sandbox.warn_limits_unavailable("SIDUS_SANDBOX=off; limits cannot be applied without the worker sandbox", r.d)
            else:
                sandbox.configure_limits(box, limits["task_memory_mb"], limits["task_cpu_percent"], r.d)
        if limits["network_limits"]:   # no exceptions: tests need neither Sidus nor a model
            sandbox.limit_network(box, log=Path(r.data_dir).resolve() / "pm" / "tasks" / f"task-{t['id']}" / "net.log")
        for p in (Path(r.data_dir).resolve(), settings.claude_dir, settings.codex_home, settings.gemini_home, Path.home() / ".ssh",
                  Path.home() / ".config", settings.homelab_ssh, settings.homelab_full_ssh):
            box.hide(p)
        box.ro(worktrees.common_dir(t))
        box.rw(tree)
        box.ro(tree / ".git")
        for p in read:
            box.ro(p)
        stopped = "stopped", "you stopped everything"
        if r.halt.is_set():
            return stopped
        # Through tail, so a test that loops on output can't fill the disk.
        prefix = box.limited_prefix() if box.scope else box.prefix()
        run = f"set -o pipefail; {{ {box.with_proxy(f'{prefix} /bin/bash -c {shlex.quote(command)}')}; }} 2>&1 | tail -c {LOG_CAP}"
        with open(base / "log", "w+b") as log:
            proc = subprocess.Popen(["bash", "-c", run], stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                                    start_new_session=True)
            deadline = time.monotonic() + TEST_TIMEOUT
            while (code := proc.poll()) is None:
                late = time.monotonic() >= deadline
                if late or r.halt.wait(0.2):
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                    return ("timeout", f"the {what} ran longer than {TEST_TIMEOUT / 60:g} minutes") if late \
                        else stopped
            log.seek(max(0, log.seek(0, os.SEEK_END) - 600))
            tail = log.read().decode(errors="replace").strip()
        if code:
            likely_memory = code == 137 and bool(box.scope)
            note = ", likely the memory limit" if likely_memory else ""
            return "failed", f"the {what} failed with code {code}{note}: {tail}"
        return "passed", tail
    finally:
        shutil.rmtree(base, ignore_errors=True)
        worktrees.git("worktree", "prune", cwd=t["repo"])


def run_tests(r, t: dict, command: str, commit: str, base: str) -> tuple[str, str]:
    """The test command on what merging `commit` into `base` gives: (state, output or why), see _sandboxed. "failed" if
    it doesn't merge, "not_checked" if nothing can run."""
    if problem := _no_sandbox():
        return "not_checked", problem
    folder = Path(r.data_dir).resolve() / "checks" / str(t["id"])
    try:
        return _run_all(r, t, command, folder, lambda tree: worktrees.trial_merge(t, tree, commit, base))
    except (worktrees.Conflict, worktrees.Markers) as e:
        return "failed", f"it doesn't merge: {e}"


class Untested(ValueError):
    """The merge result has to be tested first."""


def untested(d, t: dict) -> str:
    """Why Sidus's test result doesn't cover merging this task now; "" if it does, or if Sidus can't test at all
    (no command, no sandbox)."""
    command, check = command_for(get_settings(d), t["repo"]), t["sidus_check"]
    if not command or _no_sandbox():
        return ""
    if check.get("state") == "pending":
        return "Sidus is still testing the merge result." + (" That waits while Sidus is paused." if d.limits()["paused"] else "")
    if not check.get("base"):
        return "Sidus hasn't tested the merge result yet."
    commit, base = worktrees.heads(t)
    if check["commit"] != commit:
        return "The task's branch has changed since Sidus tested it."
    if check["base"] != base or check.get("void"):
        return f"{t['base_branch'] or 'The checkout'} has moved since Sidus tested the merge result."
    return "The test command has changed since Sidus tested it." if check["command"] != command else ""


def _approvals(d, t: dict) -> set[str]:
    """The commits of a task that another worker approved; none while a review wants changes."""
    reviews = d.reviews(t["id"])
    if any(x["verdict"] == "changes" for x in reviews):
        return set()
    by = routing.wrote(d, t)
    return {x["base"] for x in reviews if x["status"] == "done" and x["verdict"] == "approve" and x["base"] and x["agent"] not in by}


def unreviewed(d, t: dict) -> str:
    """Why a task can't be proposed or merged yet, by anyone: its branch holds a conflict resolution, its own or one it
    was built on, that no other worker approved. "" if it can."""
    held = routing.resolutions(d, t)
    if not t["conflict_of"] and not held:
        return ""
    head = branch_head(t)
    if head and head in _approvals(d, t):
        return ""   # its reviewer saw all of it
    if t["conflict_of"]:
        return f"#{t['id']} resolves conflicts, so another worker has to approve it as it is now first."
    # An approval of any task counts for the resolutions in the commit it was for, if this branch holds that commit.
    built = {i for i, _ in t["built_from"]}
    near = [x for x in d.tasks(limit=100_000) if x["id"] != t["id"] and x["repo"] == t["repo"] and x["kind"] == "code"
            and (x["id"] in built or x["id"] in held or x["branch"] and x["merge"] not in ("merged", "discarded"))]
    good = [c for x in near for c in _approvals(d, x) if worktrees.holds(t["repo"], head, c)]
    if left := [i for i, sha in sorted(held.items()) if not any(worktrees.holds(t["repo"], c, sha) for c in good)]:
        return (f"#{t['id']} holds the conflict resolution of {', '.join(f'#{i}' for i in left)}, which isn't approved, so another "
                f"worker has to approve that or #{t['id']} as it is now first.")
    return ""


def unresolved(d, t: dict) -> str:
    """Like unreviewed(), and it has to have passed Sidus's tests. For a merge, after untested()."""
    if why := unreviewed(d, t):
        return why
    if (t["conflict_of"] or routing.resolutions(d, t)) \
            and (not command_for(get_settings(d), t["repo"]) or _no_sandbox() or t["sidus_check"].get("state") != "passed"):
        return f"#{t['id']} {'resolves conflicts' if t['conflict_of'] else 'holds a conflict resolution'}, so it has to pass Sidus's tests first."
    return ""


def void_check(d, t: dict) -> None:
    """Mark a test result once the branch, or the one it goes into, isn't at the tested commit any more."""
    check = t["sidus_check"]
    if not t["branch"] or t["merge"] in ("merged", "discarded") or not check.get("commit") or check.get("void"):
        return
    try:
        now = worktrees.heads(t)
    except (ValueError, OSError):
        return
    if now != (check["commit"], check.get("base")):
        d.set_task(t["id"], sidus_check=check | {"void": True})


def _heads(t: dict) -> list[str]:
    return worktrees.git("rev-parse", t["branch"], "HEAD", "--abbrev-ref", "HEAD", cwd=t["repo"]).split()


def _key(d, t: dict, s: dict, free: bool = False) -> str:
    """Changes when a held task is worth another look."""
    reviews = [[x["id"], x["status"], x["verdict"]] for x in d.reviews(t["id"])]
    more = [[t["damage"], *(x["damage"] for y in _chain(d, t) for x in d.reviews(y["id"], every=True))]] if free else []
    return json.dumps([_heads(t), s["protected"], command_for(s, t["repo"]), reviews, t["merge_note"], *more])


def _tested(r, t: dict) -> str | None:
    """Why the merge result as it is now didn't pass its tests, "" if it did; None while there is no result."""
    if problem := _no_sandbox():
        return problem
    if untested(r.d, t):
        r.check()   # starts it, if nothing else is being tested
        t = r.d.task(t["id"])
        if untested(r.d, t):
            return None
    check = t["sidus_check"]
    return "" if check["state"] == "passed" else check["details"]


def auto_merge(r, now: float) -> None:
    d = r.d
    s = get_settings(d)
    if not s["auto_merge"] or d.limits()["paused"]:
        return
    boxed = click_free(r, s)
    for t in sorted(d.tasks(limit=100_000), key=lambda t: t["id"]):
        t = d.task(t["id"])
        if t["merge"] != "proposed" or not t["branch"] or not t["collected"] or not routing.settled(t):
            continue
        held = d.get_meta("merge_held") or {}
        was = held.get(str(t["id"])) or {}
        free = False
        try:
            free = boxed and is_sidus(t["repo"], s["deploy_repo"])
            if was.get("key") == _key(d, t, s, free):
                continue
            named = why = "; ".join(reasons(r, t, free))
            if not why:
                why = _tested(r, t)
                if why is None:
                    continue   # still running
            if not why:
                r.merge(t["id"], auto=True)
                continue
        except Untested:
            continue   # something moved just now
        except (ValueError, OSError) as e:
            named, why = "", str(e)
        if free and not named:   # the tests or git
            why = f"Sidus holds it: {why}"
        why_before = (t["merge_note"] or "").split("\n", 1)
        proposal = why_before[-1] if not why_before[0].startswith(HELD) else "".join(why_before[1:])
        first = " ".join(why.split())
        t = d.set_task(t["id"], merge_note=f"{HELD}{first}" + (f"\n{proposal}" if proposal and proposal != why else ""))
        try:
            key = _key(d, t, s, free)
        except ValueError:
            key = ""
        held = d.get_meta("merge_held") or {}
        held[str(t["id"])] = {"why": why, "key": key}
        d.set_meta("merge_held", held)
        if was.get("why") != why:
            d.log("approval", f"#{t['id']} {t['title']} not merged automatically: {first}", task=t["id"], agent=t["agent"])


def merged(r, t: dict, commit: str, auto: bool, deploys: bool = True, logged: list | None = None) -> None:
    """After any merge: record an automatic one, and queue a deploy if it went into Sidus's live branch."""
    d = r.d
    logged = [] if logged is None else logged
    s = get_settings(d)
    d.set_meta("merge_held", None)
    if auto:
        version = deploy.version_of(Path(t["repo"]))
        version = commit if version == "unknown" else f"{version} ({commit})"
        logged.append(d.log("approval", f"Sidus merged #{t['id']} {t['title']} into {t['base_branch']}, version {version}. "
                          f"Roll back: {base_url()}/#/rollback", task=t["id"], agent=t["agent"]))
        r.notify(f"Sidus merged #{t['id']}", f"{t['title']}\nInto {t['base_branch']}, version {version}.\n"
                 f"Tasks: {base_url()}/#/tasks\nRoll back (restores the last deploy backup): {base_url()}/#/rollback")
    if s["auto_deploy"] and os.path.realpath(t["repo"]) == s["deploy_repo"] and t["base_branch"] == s["deploy_branch"]:
        if not deploys:
            logged.append(d.log("deploy", f"#{t['id']} was merged from Telegram, so it isn't deployed by itself", task=t["id"]))
        elif auto and s["deploy_after"] != "any":
            logged.append(d.log("deploy", f"#{t['id']} was merged automatically, so it isn't deployed by itself", task=t["id"]))
        else:
            d.set_meta("deploy_pending", {"task": t["id"]})


# ---------- deploying ----------

def install_dir() -> str:
    return env("DEPLOY_TARGET") or str(Path(__file__).resolve().parents[2])


def deploying(d, now: float) -> bool:
    s = d.get_meta("deploy_state") or {}
    return s.get("state") == "running" and now - s["started"] < STALE_DEPLOY


def launch(job_file: Path, script: Path) -> None:
    """Run the deployer outside Sidus's service, so the restart leaves it running."""
    cmd = [sys.executable, "-I", str(script), str(job_file)]
    if shutil.which("systemd-run"):
        subprocess.run(["systemd-run", "--collect", "--quiet", "--description=Sidus deploy", f"--unit=sidus-deploy-{job_file.parent.name}", *cmd],
                       check=True, capture_output=True, timeout=30)
    else:
        with open(job_file.parent / "log", "ab") as log:
            subprocess.Popen(cmd, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True, cwd="/")


def start_job(r, action: str, task: int | None, source, now: float) -> None:
    """`source`: a folder holding the code, or a function that puts it in the job's folder and returns that."""
    from .runner import sidus_url
    d = r.d
    data = Path(r.data_dir).resolve()
    ident = f"{int(now * 1000)}"
    work = data / "deploy" / ident
    work.mkdir(mode=0o700, parents=True)
    job = {"id": ident, "action": action, "task": task, "started": now, "work": str(work), "data_dir": str(Path(d.path).resolve().parent),
           "target": install_dir(), "source": str(source(work) if callable(source) else source),
           "service": env("DEPLOY_SERVICE") or "sidus", "version_file": str(Path.home() / ".sidus"),
           "url": sidus_url(), "link": base_url(), "telegram_token": str(token_path(Path(d.path).resolve().parent))}
    script = work / "deploy.py"
    shutil.copyfile(deploy.__file__, script)   # the copy that is running now, whatever gets installed
    (work / "job.json").write_text(json.dumps(job))
    d.set_meta("deploy_state", {"id": ident, "action": action, "task": task, "started": now, "state": "running"})
    r.launch(work / "job.json", script)


def auto_deploy(r, now: float) -> None:
    d = r.d
    s, pending = get_settings(d), d.get_meta("deploy_pending")
    if not pending or not s["auto_deploy"] or d.limits()["paused"] or deploying(d, now):
        return
    if not s["deploy_busy"] and d.tasks("running"):
        if not pending.get("waiting"):
            d.set_meta("deploy_pending", pending | {"waiting": True})
            d.log("deploy", f"Deploy after #{pending['task']} waits until no worker is running", task=pending["task"])
        return
    d.set_meta("deploy_pending", None)

    def export(work: Path) -> Path:
        """The committed live branch, without whatever is uncommitted in the checkout."""
        out = work / "code"
        worktrees.export(s["deploy_repo"], f"refs/heads/{s['deploy_branch']}", "sidus", out)
        return out

    try:
        start_job(r, "deploy", pending["task"], export, now)
        d.log("deploy", f"Deploying Sidus after #{pending['task']}", task=pending["task"])
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        d.set_meta("deploy_state", {"state": "failed", "detail": str(e)[:500]})
        d.log("deploy", f"Couldn't start the deploy after #{pending['task']}: {e}", task=pending["task"])
        r.notify("Warning: Sidus deploy didn't start", f"Task #{pending['task']}: {e}\n{base_url()}/#/tasks")


def rollback(r, now: float | None = None) -> dict:
    """The owner asked: put the last deploy's backup back."""
    now = now or time.time()
    with r.lock:
        d, last = r.d, r.d.get_meta("last_backup")
        if not last or not os.path.isdir(last["backup"]):
            raise ValueError("There is no backup to roll back to.")
        if deploying(d, now):
            raise ValueError("A deploy is running. Try again when it's done.")
        turn_off_deploy(d)
        from . import memory
        with d.lock:   # so the indexer can't read the line first
            event = d.log("deploy", f"You asked to roll back to {last['old_version']}. Auto-deploy and deploys without a click are off now.", task=last["task"])
            memory.cover(d, event)
        try:
            start_job(r, "rollback", last["task"], last["backup"], now)
        except (OSError, subprocess.SubprocessError) as e:
            d.set_meta("deploy_state", {"state": "failed", "detail": str(e)[:500]})
            raise ValueError(f"Couldn't start the rollback: {e}")
        memory.decide(d, f"You rolled Sidus back to {last['old_version']}. Auto-deploy and deploys without a click were "
                         "turned off.", ["rollback"])
        return view(d)


def repair_startup(r) -> None:
    """At startup: a deploy recorded as running with no deployer at work was cut off, by a kill or a reboot."""
    with r.lock:
        d = r.d
        state = d.get_meta("deploy_state") or {}
        if state.get("state") != "running" or deploy.busy(Path(d.path).resolve().parent):
            return
        target = Path(install_dir())
        deploy.repair(target)
        try:   # written before the code is swapped, so it is the backup of this deploy if it got that far
            record = json.loads(deploy.record_path(target).read_text())
        except (OSError, ValueError):
            record = None
        if record and state.get("action") == "deploy" and record["task"] == state.get("task") \
                and os.path.isdir(record["backup"]):
            d.set_meta("last_backup", {k: record[k] for k in ("backup", "old_version", "task")})
        turn_off_deploy(d)
        detail = (f"The {state.get('action') or 'deploy'} was cut off before it finished. Version "
                  f"{deploy.version_of(target)} is installed and wasn't checked. Auto-deploy and deploys without a click are off now.")
        d.set_meta("deploy_state", state | {"state": "failed", "detail": detail})
        d.log("deploy", detail, task=state.get("task"))
        r.notify("Warning: Sidus deploy was cut off", f"{detail}\nRoll back: {base_url()}/#/rollback")


# ---------- API (owner only) ----------

class PolicyIn(BaseModel):
    auto_merge: bool | None = None
    auto_deploy: bool | None = None
    deploy_busy: bool | None = None
    protected: list[str] | None = None
    deploy_repo: str | None = None
    deploy_branch: str | None = None
    deploy_after: str | None = None
    merge_sidus: bool | None = None
    manager_sandbox: bool | None = None
    task_limits: bool | None = None
    task_memory_mb: int | None = None
    task_cpu_percent: int | None = None
    network_limits: bool | None = None
    deploy_direct: bool | None = None
    release_agent: bool | None = None
    pm_approves: bool | None = None
    pm_hires: bool | None = None
    pm_team: bool | None = None
    pm_same_authority: bool | None = None
    team_month_tokens: int | None = None
    team_max_added: int | None = None
    test_cmd: str | None = None
    test_cmds: dict[str, str] | None = None


def view(d) -> dict:
    from . import manager_box
    keys = ("state", "action", "version", "old_version", "task", "detail")
    state, last = d.get_meta("deploy_state") or {}, d.get_meta("last_backup")
    return {**get_settings(d), "default_protected": PROTECTED,
            "manager_sandbox_off": get_settings(d)["manager_sandbox"] and not manager_box.wanted(d),
            "pending": d.get_meta("deploy_pending"),
            "last_deploy": {k: state.get(k) for k in keys} if state else None,
            "backup": {"version": last["old_version"], "task": last["task"]} if last else None}


async def _run(fn, *args):
    try:
        return await asyncio.to_thread(fn, *args)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/policy")
async def get_policy():
    from .api import db
    return await _run(view, db())


@router.put("/policy")
async def put_policy(body: PolicyIn):
    from .api import db

    def save() -> dict:
        set_settings(db(), body.model_dump(exclude_none=True))
        return view(db())
    return await _run(save)


@router.post("/rollback")
async def post_rollback():
    from .api import runner
    return await _run(rollback, runner())
