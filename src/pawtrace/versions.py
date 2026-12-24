"""Where this copy stands: its branch against the project's shared main, and pawtrace against its pin.

git and GitHub are how work is shared; this only says where you are. ``pawtrace.yaml``::

    main: main                       # the shared branch (default: what the remote calls its main one)
    repos:                           # default: just the repo this project is in
      - {name: data, path: ., shared: https://github.com/lab/project-data}
      - {name: code, path: [../repo, ..], shared: https://github.com/lab/project}    # a list: the first that's there

**Compared with what.** ``shared`` is matched by address against the copy's remotes, whatever they're
called, so a fork is compared with the shared repo and not with its own main. Without ``shared``: the
remote called ``upstream`` (the usual name for it in a fork), else the one this branch follows, else
``origin``, else the only one. When ``shared`` is set and no remote points there, nothing is compared, and the
answer says which remote to add.

**Nothing moves by itself.** All of it is read from what was last fetched, and says when that was.
:func:`fetch` runs only when someone asks, and only fetches: no pull, merge or switch. When a copy is
behind, the command to run is shown, not run.

**What's worth saying loudly** (``clear``): the shared main moved while you're on it, a branch
:data:`FAR` or more commits behind, a copy with no history in common, or nothing to compare with though
the project names a shared repo. A feature branch, commits of your own and uncommitted changes are normal.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tomllib
from datetime import datetime, timezone
from importlib import metadata
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .project import Project, git_top
from .spec import _bare_url

FAR = 20   # commits behind that make a branch worth updating


def _git(top: Path, *args: str, timeout: float = 30, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(top), *args], capture_output=True, text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL)


def _out(top: Path, *args: str) -> str:
    r = _git(top, *args)
    return r.stdout.strip() if r.returncode == 0 else ""


def repos(project: Project) -> list[dict[str, Any]]:
    """The repos to look at: ``{name, top (None: not on this machine), shared}``."""
    raw = project.cfg.get("repos")
    out = []
    for row in raw if isinstance(raw, list) else [{"name": project.name, "path": "."}]:
        if not isinstance(row, dict):
            continue
        paths = row.get("path") or "."
        found = [p for p in (project.path(str(x)) for x in (paths if isinstance(paths, list) else [paths])) if p.is_dir()]
        top = next((t for t in map(git_top, found) if t), None)
        out.append({"name": str(row.get("name") or project.name), "top": top, "shared": str(row["shared"]) if row.get("shared") else None})
    return out


def remotes(top: Path) -> dict[str, str]:
    rows = (re.match(r"([^\t]+)\t(.*) \(fetch\)(?: \[[^\]]*\])?$", ln) for ln in _out(top, "remote", "-v").splitlines())  # […]: a partial clone's filter
    return {m[1]: m[2] for m in rows if m}


def shared_remote(top: Path, shared: str | None) -> str | None:
    """The name of the remote that is the shared repo, or None when none is."""
    have = remotes(top)
    if shared:
        return next((n for n, url in have.items() if _bare_url(url) == _bare_url(shared)), None)
    follows = _out(top, "config", f"branch.{_out(top, 'branch', '--show-current')}.remote")
    return next((n for n in ("upstream", follows, "origin") if n in have), next(iter(have)) if len(have) == 1 else None)


def shared_here(project: Project, top: Path) -> str | None:
    """:func:`shared_remote` for the project's own repo, without looking at the others."""
    raw = project.cfg.get("repos")
    for row in raw if isinstance(raw, list) else ():
        paths = row.get("path") or "." if isinstance(row, dict) else []
        found = (p for p in (project.path(str(x)) for x in (paths if isinstance(paths, list) else [paths])) if p.is_dir())
        if next((t for t in (top if p.resolve() == project.root else git_top(p) for p in found) if t), None) == top:
            return shared_remote(top, str(row["shared"]) if row.get("shared") else None)
    return shared_remote(top, None)


def _main_of(top: Path, remote: str, want: str | None) -> str | None:
    if want:
        names = [want]
    else:
        names = [_out(top, "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD").removeprefix(f"{remote}/"), "main", "master"]
    return next((n for n in names if n and _out(top, "rev-parse", "-q", "--verify", f"refs/remotes/{remote}/{n}")), None)


def _fetched_at(top: Path, remote: str) -> str | None:
    """When this clone last fetched from ``remote``, in any worktree (each keeps its own FETCH_HEAD)."""
    common = Path(_out(top, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    where = re.sub(r"^[^/]*/", "", _bare_url(remotes(top).get(remote, "")))
    best = 0.0
    for f in (common / "FETCH_HEAD", *common.glob("worktrees/*/FETCH_HEAD")):
        try:
            if where and where in f.read_text(errors="replace").lower():
                best = max(best, f.stat().st_mtime)
        except OSError:
            continue
    return datetime.fromtimestamp(best, timezone.utc).isoformat(timespec="seconds") if best else None


def compare(top: Path, shared: str | None = None, main: str | None = None) -> dict[str, Any]:
    """One repo's standing. ``state``: ``current``, ``ahead``, ``behind``, ``diverged``, ``unrelated``,
    ``no-remote`` (nothing named or found to compare with) or ``no-shared`` (named, but no remote points there)."""
    branch = _out(top, "branch", "--show-current") or None
    dirty = len([ln for ln in _git(top, "--no-optional-locks", "status", "--porcelain").stdout.splitlines() if ln.strip()])
    out: dict[str, Any] = {"path": str(top), "branch": branch, "head": _out(top, "rev-parse", "--short", "HEAD") or None, "changes": dirty,
                           "shared": shared, "remote": None, "base": None, "ahead": None, "behind": None, "fetched_at": None,
                           "command": None, "clear": False}
    at = f"git -C {shlex.quote(str(top))}"
    remote = shared_remote(top, shared)
    if remote is None:
        if shared:
            return {**out, "state": "no-shared", "clear": True, "command": f"{at} remote add upstream {shlex.quote(shared)}"}
        return {**out, "state": "no-remote"}
    out.update(remote=remote, fetched_at=_fetched_at(top, remote))
    name = _main_of(top, remote, main)
    if name is None:
        return {**out, "state": "not-fetched", "clear": True, "command": f"{at} fetch {shlex.quote(remote)}"}
    base = f"{remote}/{name}"
    out["base"] = base
    counts = _out(top, "rev-list", "--left-right", "--count", f"HEAD...refs/remotes/{base}").split()
    if not _out(top, "merge-base", "HEAD", f"refs/remotes/{base}"):
        return {**out, "state": "unrelated", "clear": True, "command": f"{at} switch -c my-work {shlex.quote(base)}"}
    ahead, behind = (int(n) for n in counts)
    state = "current" if not ahead and not behind else "ahead" if not behind else "behind" if not ahead else "diverged"
    cmd = None
    if behind:
        cmd = f"{at} merge {'' if ahead else '--ff-only '}{shlex.quote(base)}"
    return {**out, "state": state, "ahead": ahead, "behind": behind, "command": cmd, "clear": behind > 0 and (branch == name or behind >= FAR)}


# -- pawtrace itself ----------------------------------------------------------------------------


def installed() -> dict[str, Any]:
    """The pawtrace that's running: its version, and its commit when it came from git."""
    out: dict[str, Any] = {"version": __version__, "commit": None, "source": None}
    repo = Path(__file__).resolve().parents[2]
    if (repo / "pyproject.toml").is_file() and (repo / ".git").exists():
        return {**out, "commit": _out(repo, "rev-parse", "HEAD") or None, "source": repo}
    try:
        info = json.loads(metadata.distribution("pawtrace").read_text("direct_url.json") or "{}")
        out["commit"] = (info.get("vcs_info") or {}).get("commit_id")
    except (metadata.PackageNotFoundError, ValueError):
        pass
    return out


def pin_in(folder: Path) -> dict[str, str] | None:
    """What a ``pyproject.toml`` asks for: ``{rev}`` (a git commit, tag or branch) or ``{spec}`` (a version)."""
    try:
        doc = tomllib.loads((folder / "pyproject.toml").read_text())
    except (OSError, ValueError):
        return None
    src = ((doc.get("tool") or {}).get("uv") or {}).get("sources") or {}
    row = src.get("pawtrace")
    for r in row if isinstance(row, list) else [row]:
        if isinstance(r, dict) and (rev := r.get("rev") or r.get("tag") or r.get("branch")):
            return {"rev": str(rev)}
    proj = doc.get("project") or {}
    deps = [*(proj.get("dependencies") or []), *(d for v in (proj.get("optional-dependencies") or {}).values() for d in v),
            *(d for v in (doc.get("dependency-groups") or {}).values() for d in v)]
    for d in deps:
        m = re.match(r"^\s*pawtrace\s*(?:\[[^\]]*\])?\s*(.*)$", str(d))
        if not m or (m[1] and m[1][0] not in "@=<>!~;"):
            continue
        rest = m[1].split(";")[0].strip()
        if rest.startswith("@"):
            path = urlsplit(rest[1:].strip()).path  # …/pawtrace@<rev>, whoever's name the address has before its host
            return {"rev": path.rpartition("@")[2]} if "@" in path else None
        return {"spec": rest.replace(" ", "")} if rest else None
    return None


def pawtrace_pin(tops: list[Path]) -> dict[str, Any] | None:
    """The running pawtrace against the version a repo of the project pins; None when none does.
    ``state``: ``same``, ``newer``, ``older``, ``different`` or ``unknown`` (this copy can't tell)."""
    pin = next((p for p in map(pin_in, tops) if p), None)
    if pin is None:
        return None
    have = installed()
    state = "unknown"
    if "spec" in pin:
        exact = re.fullmatch(r"==([\w.]+)", pin["spec"])
        state = ("same" if exact[1] == have["version"] else "different") if exact else "unknown"
    elif have["commit"]:
        rev, src = pin["rev"], have["source"]
        full = _out(src, "rev-parse", "-q", "--verify", f"{rev}^{{commit}}") if src and not rev.startswith("-") else ""
        if have["commit"].startswith(rev) or full == have["commit"]:
            state = "same"
        elif full:
            state = "newer" if _git(src, "merge-base", "--is-ancestor", full, "HEAD").returncode == 0 else \
                "older" if _git(src, "merge-base", "--is-ancestor", "HEAD", full).returncode == 0 else "different"
        elif re.fullmatch(r"[0-9a-f]{7,40}", rev):
            state = "different"
    return {"pinned": pin.get("rev", pin.get("spec")), "installed": have["commit"][:10] if have["commit"] else have["version"], "state": state,
            "clear": state in ("older", "different")}


# -- together ----------------------------------------------------------------------------------------


def look(project: Project) -> dict[str, Any]:
    """Every repo's standing and the pin, from what's on this machine."""
    main = str(project.cfg["main"]) if project.cfg.get("main") else None
    rows, seen = [], set()
    listed = repos(project)
    for r in listed:
        if r["top"] is None:
            rows.append({"name": r["name"], "state": "missing", "clear": False, "shared": r["shared"]})
        elif r["top"] not in seen:
            seen.add(r["top"])
            rows.append({"name": r["name"], **compare(r["top"], r["shared"], main)})
    return {"repos": rows, "pawtrace": pawtrace_pin([project.root, *(r["top"] for r in listed if r["top"])])}


def fetch(project: Project) -> dict[str, Any]:
    """Fetch each repo's shared remote (its branches, into this clone's copy of them), then :func:`look`.
    No branch of yours, file or setting changes. ``errors`` says what couldn't be reached."""
    errors, done = [], set()
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_SSH_COMMAND": os.environ.get("GIT_SSH_COMMAND") or "ssh -o BatchMode=yes -o ConnectTimeout=15"}
    for r in repos(project):
        remote = shared_remote(r["top"], r["shared"]) if r["top"] else None
        if remote is None or (r["top"], remote) in done:
            continue
        done.add((r["top"], remote))
        try:
            got = _git(r["top"], "fetch", "--no-recurse-submodules", remote, f"+refs/heads/*:refs/remotes/{remote}/*", timeout=90, env=env)
            why = got.stderr.strip().splitlines()[-1:] if got.returncode else []
        except subprocess.TimeoutExpired:
            why = ["no answer in 90 s"]
        errors += [f"{r['name']}: couldn't fetch {remote}: {w}" for w in why]
    return {**look(project), "errors": errors}


def _ago(iso: str | None) -> str:
    if not iso:
        return "never fetched here"
    m = int((datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() // 60)
    return "fetched just now" if m < 1 else f"fetched {m} min ago" if m < 60 else f"fetched {m // 60} h ago" if m < 2880 else f"fetched {m // 1440} days ago"


def line(r: dict[str, Any]) -> str:
    """One repo in words."""
    if r["state"] == "missing":
        return f"{r['name']}: not on this machine"
    on = r["branch"] or f"no branch, at {r['head']}"
    n = {"current": f"up to date with {r['base']}", "ahead": f"{r['ahead']} ahead of {r['base']}", "behind": f"{r['behind']} behind {r['base']}",
         "diverged": f"{r['behind']} behind {r['base']}, {r['ahead']} ahead", "unrelated": f"not based on {r['base']} at all",
         "no-remote": "nothing to compare with (no remote)", "no-shared": f"no remote points at {r['shared']}",
         "not-fetched": f"{r['remote']} has never been fetched"}[r["state"]]
    extra = [f"{r['changes']} uncommitted change{'' if r['changes'] == 1 else 's'}"] if r["changes"] else []
    if r["base"]:
        extra.append(_ago(r["fetched_at"]))
    return f"{r['name']}: on {on}, " + ", ".join([n, *extra])


def pin_line(p: dict[str, Any]) -> str:
    return {"same": f"pawtrace: {p['installed']}, as the project pins", "newer": f"pawtrace: {p['installed']}, newer than the pinned {p['pinned']}",
            "older": f"pawtrace: {p['installed']}, older than the pinned {p['pinned']}",
            "different": f"pawtrace: {p['installed']}, not the pinned {p['pinned']}"}.get(p["state"], f"pawtrace: {p['installed']}; the project asks for {p['pinned']}")


def render(v: dict[str, Any]) -> str:
    out = []
    for r in v["repos"]:
        out.append(("! " if r["clear"] else "  ") + line(r))
        if r.get("command"):
            out.append(f"      {r['command']}")
    if v["pawtrace"]:
        out.append(("! " if v["pawtrace"]["clear"] else "  ") + pin_line(v["pawtrace"]))
    return "\n".join([*out, *(f"! {e}" for e in v.get("errors") or [])])
