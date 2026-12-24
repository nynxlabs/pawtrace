"""Tasks: what still needs doing on a paper, and who it waits on. One small file each.

``papers/<paper>/tasks/<id>.yaml``::

    id: ask-for-the-dataset-3f2a
    text: ask for the dataset
    owner: Ada Smith          # a person or team by name, `authors`, `job` (a running job), or null: nobody yet
    detail: the short one     # optional second line
    blocks: the freeze        # optional: what this holds up, in words or another task's id
    waits_on: <task id>       # optional: what has to happen first, a task's id or words
    status: open              # open | done
    by: Ada Smith             # who wrote it, and when
    at: 2026-01-01T10:00:00+00:00
    rev: 1                    # goes up with every change
    updated: ...              # the last change
    history: [{at, by, was: {owner: ...}}]   # what each change replaced

**One file per task**, so two people adding tasks to the same paper never touch the same file and git
merges them without asking. Only two edits of the *same* task on two branches meet in one file, and
then git stops and asks, which is right: they disagree.

**Every branch counts.** Agents work in worktrees and people on branches, so a task written there would
be invisible elsewhere until it merges. The overview and ``pawtrace task list`` read every branch and
worktree this clone has, and the copy with the highest ``rev`` wins. That is also why a finished task
stays as ``status: done``: deleting its file would let an older open copy on another branch come back.

**Changing one** reads the newest copy, changes a field and writes the file in this checkout, under a
lock shared by the clone's worktrees, so two changes at once both land, one after the other. ``take``
refuses a task someone else holds. A caller that shows a task before changing it (the web page) sends
the ``rev`` it showed, and is refused if the task moved on.

**Computed tasks** have no file: plots waiting for a person, gaps, unread candidates and out-of-date
verdicts come from the paper's records (:mod:`pawtrace.board`) and go away when the records say so.
Taking one writes only who has it (``tasks/auto-<kind>.yaml``).

**Not claims.** A claim (:mod:`pawtrace.claims`) says "I'm on this panel right now": it expires and stays
in this clone. A task says "this needs doing": it lasts until it's done and travels with the project's
files. They share the clone's lock folder and the default name (``PAWTRACE_CLAIMANT``).
"""
from __future__ import annotations

import contextlib
import fcntl
import os
import re
import secrets
from pathlib import Path
from typing import Any, Iterable, Iterator

import yaml

from . import yamlio
from .claims import _iso, claims_dir, default_holder, utcnow
from .project import Project

TASKS_DIR = "tasks"
AUTHORS, JOB = "authors", "job"
AUTO = "auto-"
AUTO_KINDS = ("plots", "compare", "candidates", "gaps", "recheck")
FIELDS = ("text", "detail", "owner", "blocks", "waits_on", "status")
_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")
_NOBODY = ("", "nobody", "none", "open", "unassigned")
KEEP_HISTORY = 20


class TaskError(ValueError):
    """Refused (exit 1): no such task, someone else has it, or it changed since it was read."""


def same(a: Any, b: Any) -> bool:
    """Two names for one person or team: case and spacing don't matter."""
    return bool(a and b) and " ".join(str(a).split()).casefold() == " ".join(str(b).split()).casefold()


def party(owner: Any, me: str | None) -> str:
    """Who a task waits on, for a viewer: ``you``, ``other``, ``open`` (nobody yet), ``job`` or ``authors``."""
    if not owner:
        return "open"
    for word in (AUTHORS, JOB):
        if same(owner, word):
            return word
    return "you" if same(owner, me) else "other"


def clean_owner(raw: Any) -> str | None:
    """An owner as it's stored: a name, ``authors``, ``job``, or None. "me" and "you" are refused, since
    the file is read by everyone."""
    s = " ".join(str(raw or "").split())
    if s.casefold() in _NOBODY:
        return None
    if s.casefold() in ("me", "you", "us"):
        raise TaskError(f"owner {s!r}: write the name; the page shows \"you\" to the right person")
    if s.casefold() in (AUTHORS, JOB):
        return s.casefold()
    if len(s) > 60:
        raise TaskError("an owner is a name (60 characters at most)")
    return s


def _line(raw: Any, what: str, limit: int = 200) -> str | None:
    s = " ".join(str(raw or "").split())
    if len(s) > limit:
        raise TaskError(f"{what}: {limit} characters at most; put the rest in the paper's notes")
    return s or None


def tasks_dir(project: Project, paper: str) -> Path:
    return project.paper_dir(paper) / TASKS_DIR


def parse(text: str, stem: str) -> dict[str, Any]:
    """A task from its file. One that can't be read (a merge conflict left in it) comes back as
    ``broken``, so it shows instead of vanishing."""
    try:
        obj = yamlio.safe_load(text)
    except yaml.YAMLError:
        obj = None
    auto = stem.startswith(AUTO)
    if not isinstance(obj, dict) or not (auto or str(obj.get("text") or "").strip()):
        why = "has a merge conflict" if "<<<<<<<" in text else "can't be read"
        return {"id": stem, "text": f"{TASKS_DIR}/{stem}.yaml {why}", "owner": None, "status": "open", "broken": True,
                "rev": 0, "history": []}
    out = {k: obj.get(k) for k in (*FIELDS, "by", "at", "updated")}
    for k in ("at", "updated"):  # YAML reads an unquoted time as a datetime
        out[k] = v.isoformat() if hasattr(v := out[k], "isoformat") else (str(v) if v else None)
    for k in ("text", "detail", "blocks", "waits_on", "by", "owner"):
        out[k] = str(out[k]) if out[k] not in (None, "") else None
    rev = obj.get("rev")
    out.update({"id": stem, "status": "done" if obj.get("status") == "done" else "open",
                "rev": rev if isinstance(rev, int) and not isinstance(rev, bool) else 1,
                "history": [h for h in obj.get("history") or [] if isinstance(h, dict)] if isinstance(obj.get("history"), list) else []})
    if auto:
        out["auto"] = stem[len(AUTO):]
    return out


def read_dir(folder: Path) -> dict[str, dict[str, Any]]:
    out = {}
    try:
        files = sorted(folder.glob("*.yaml"))
    except OSError:
        return out
    for f in files:
        with contextlib.suppress(OSError, UnicodeDecodeError):
            if not f.name.startswith("."):
                out[f.stem] = parse(f.read_text(), f.stem)
    return out


def newest(copies: Iterable[tuple[str, dict[str, dict[str, Any]]]]) -> dict[str, dict[str, Any]]:
    """One task per id from every branch's copies ``[(branch, {id: task})]``: the highest ``rev``, then
    the latest change. Two different copies at one ``rev`` were changed apart; ``also`` names the others."""
    best: dict[str, dict[str, Any]] = {}
    for label, tasks in copies:
        for tid, t in tasks.items():
            cur = best.get(tid)
            t = {**t, "branch": label}
            if cur is None:
                best[tid] = t
                continue
            a, b = _order(t), _order(cur)
            win, lose = (t, cur) if a > b else (cur, t)
            also = [x for x in [*cur.get("also", []), *t.get("also", [])] if x["rev"] == win["rev"]]
            if a[0] == b[0] and any(t.get(k) != cur.get(k) for k in FIELDS):
                also.append({"branch": lose["branch"], "rev": lose["rev"], **{k: lose.get(k) for k in FIELDS}})
            win = {k: v for k, v in win.items() if k != "also"}
            best[tid] = {**win, "also": also} if also else win
    return best


def _order(t: dict[str, Any]) -> tuple[int, str]:
    return (t.get("rev") or 0, str(t.get("updated") or t.get("at") or ""))


def rank(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tasks in the order a row shows them: what holds the paper up first. A task that waits on another
    open one comes after those that don't, one that says what it blocks before the rest, running jobs last;
    then people's own before computed ones."""
    open_ids = {t["id"] for t in tasks if t["status"] == "open"}
    return sorted(tasks, key=lambda t: (t["status"] == "done", t.get("waits_on") in open_ids, not t.get("blocks"),
                                        party(t.get("owner"), None) == JOB,
                                        AUTO_KINDS.index(t["auto"]) if t.get("auto") in AUTO_KINDS else -1, str(t.get("at") or ""), t["id"]))


# -- changing one -------------------------------------------------------------------------


@contextlib.contextmanager
def _locked(project: Project) -> Iterator[None]:
    """One change at a time across the clone's worktrees (the claims folder is theirs together)."""
    d = claims_dir(project)
    d.mkdir(parents=True, exist_ok=True)
    with open(d / "tasks.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield  # closing the file releases it


def _write(project: Project, paper: str, task: dict[str, Any]) -> Path:
    path = tasks_dir(project, paper) / f"{task['id']}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    keep = ("id", *FIELDS, "by", "at", "rev", "updated", "history")
    if task.get("auto"):  # its text is worked out from the records each time
        keep = tuple(k for k in keep if k != "text")
    body = {k: task[k] for k in keep if k in ("id", "owner", "status") or task.get(k) not in (None, [], "")}
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(yaml.safe_dump(body, sort_keys=False, allow_unicode=True, width=1000))
    os.replace(tmp, path)
    return path


def new_id(text: str) -> str:
    words = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-").split("-")
    return "-".join([*[w for w in words if w][:4], secrets.token_hex(2)])[:80]


def add(project: Project, paper: str, text: str, *, by: str | None = None, owner: Any = None, detail: str | None = None,
        blocks: str | None = None, waits_on: str | None = None, known: Iterable[str] = ()) -> dict[str, Any]:
    """Write a new task in this checkout. ``known``: papers that exist on other branches."""
    if paper not in project.papers() and paper not in set(known):
        raise TaskError(f"no paper {paper!r}")
    body = _line(text, "text")
    if not body:
        raise TaskError("a task needs text")
    at = _iso(utcnow())
    task = {"text": body, "detail": _line(detail, "detail"), "owner": clean_owner(owner), "blocks": _line(blocks, "blocks"),
            "waits_on": _line(waits_on, "waits_on"), "status": "open", "by": by or default_holder(), "at": at,
            "updated": at, "rev": 1, "history": []}
    with _locked(project):
        task["id"] = new_id(body)
        while (tasks_dir(project, paper) / f"{task['id']}.yaml").exists():
            task["id"] = new_id(body)
        _write(project, paper, task)
    return {"paper": paper, **task}


def change(project: Project, paper: str, tid: str, read: Any, *, by: str | None = None, take: bool = False,
           force: bool = False, rev: int | None = None, **fields: Any) -> dict[str, Any]:
    """Change a task's fields. ``read()`` gives the paper's tasks now ({id: task}, every branch's), and is
    called under the lock. ``take``: hand it to ``by``, unless someone else has it. ``rev``: refuse when
    the task isn't at this ``rev`` any more."""
    if not _ID.match(tid):
        raise TaskError(f"no task {tid!r}")
    who = by or default_holder()
    with _locked(project):
        cur = read().get(tid)
        if cur is None or cur.get("broken"):
            raise TaskError(f"{paper}: " + (f"{TASKS_DIR}/{tid}.yaml can't be read; fix the file first" if cur else f"no task {tid!r}"))
        if cur.get("auto") and {"status", "text"} & fields.keys():
            raise TaskError(f"{paper}/{tid} is worked out from the paper's records, and goes away when they say it's done")
        if rev is not None and rev != cur["rev"]:
            raise TaskError(f"{paper}/{tid} changed since you read it ({_last(cur)})")
        want = {k: clean_owner(v) if k == "owner" else v if k == "status" else _line(v, k) for k, v in fields.items()}
        if take:
            have = cur.get("owner")
            if have and not same(have, who) and not force:
                raise TaskError(f"{paper}/{tid} is {have}'s; `--force` takes it over")
            want["owner"] = clean_owner(who)
        if "text" in want and not want["text"]:
            raise TaskError("a task needs text")
        was = {k: cur.get(k) for k, v in want.items() if cur.get(k) != v}
        if not was:
            return {"paper": paper, **cur, "was": {}}
        at = _iso(utcnow())
        task = {**cur, **want, "rev": cur["rev"] + 1, "updated": at,
                "history": [*cur.get("history", []), {"at": at, "by": who, "was": was}][-KEEP_HISTORY:]}
        if not task.get("at"):  # the first word on a computed task
            task.update({"by": who, "at": at})
        for k in ("also", "branch"):
            task.pop(k, None)
        _write(project, paper, task)
    return {"paper": paper, **task, "was": was}


def _last(t: dict[str, Any]) -> str:
    h = (t.get("history") or [{}])[-1]
    return f"by {h['by']}, {h['at']}" if h.get("by") else f"now rev {t['rev']}"
