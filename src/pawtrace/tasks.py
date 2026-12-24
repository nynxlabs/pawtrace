"""Tasks: what still needs doing on a paper, and who it waits on. One small file each.

``papers/<paper>/tasks/<id>.yaml``::

    id: ask-for-the-dataset-3f2a
    text: ask for the dataset
    owner: Ada Smith          # who took it, by name; null: open, nobody has it yet
    detail: the short one     # optional second line
    blocks: the freeze        # optional: what this holds up, in words or another task's id
    waits_on: <task id>       # optional: what has to happen first: a task's id, words, `authors` or `job` (a running one)
    link: https://...         # optional: an issue or a page about it
    status: open              # open | done
    by: Ada Smith             # who wrote it, and when
    agent: helper             # the agent that wrote it for them, if one did
    at: 2026-01-01T10:00:00+00:00
    rev: 1                    # goes up with every change
    updated: ...              # the last change
    history: [{at, by, agent?, was: {owner: ...}}]   # what each change replaced

**One file per task**, so two people adding tasks to the same paper never touch the same file and git
merges them without asking. Only two edits of the *same* task on two branches meet in one file, and
then git stops and asks, which is right: they disagree.

**Every branch counts.** Agents work in worktrees and people on branches, so a task written there would
be invisible elsewhere until it merges. The overview and ``pawtrace task list`` read every branch and
worktree this clone has, and the copy with the highest ``rev`` wins. That is also why a finished task
stays as ``status: done``: deleting its file would let an older open copy on another branch come back.

**Changing one** reads the newest copy, changes a field and writes the file in this checkout, under a
lock shared by the clone's worktrees, so two changes at once both land, one after the other. A caller that shows a task before changing it (the web page) sends
the ``rev`` it showed, and is refused if the task moved on.

**People take tasks; nobody hands one to someone else.** A task starts open. ``take`` puts your own name
on it, ``release`` puts it back, and only its owner changes it or marks it done. Anyone may reopen a
finished one: it starts open again, nobody's. An agent takes one for
the person it works for: their name as ``owner``, its own as ``agent``. A taken task nobody has touched
for :data:`QUIET_DAYS` days may be released by anyone, so a quiet owner doesn't block it; taking your own
again says you're still on it. Names are what people typed and the files are theirs to edit, so all this
is a convention that git history and review back up, not a lock.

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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import urlsplit

import yaml

from . import yamlio
from .claims import _iso, claims_dir, default_holder, utcnow
from .project import Project

TASKS_DIR = "tasks"
AUTHORS, JOB = "authors", "job"   # what a task may wait on that isn't a person here
QUIET_DAYS = 14                   # a taken task untouched this long may be released by anyone
AUTO = "auto-"
AUTO_KINDS = ("plots", "compare", "gaps", "candidates", "recheck")
FIELDS = ("text", "detail", "owner", "blocks", "waits_on", "link", "status")
_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,79}$")
KEEP_HISTORY = 20


class TaskError(ValueError):
    """Refused (exit 1): no such task, someone else has it, or it changed since it was read."""


def same(a: Any, b: Any) -> bool:
    """Two names for one person or team: case and spacing don't matter."""
    return bool(a and b) and " ".join(str(a).split()).casefold() == " ".join(str(b).split()).casefold()


def party(task: dict[str, Any], me: str | None) -> str:
    """Who a task waits on, for a viewer: ``you``, ``other``, ``open`` (nobody yet), ``job`` or ``authors``."""
    if task.get("owner"):
        return "you" if same(task["owner"], me) else "other"
    return next((w for w in (AUTHORS, JOB) if same(task.get("waits_on"), w)), "open")


def for_viewer(tasks: list[dict[str, Any]], me: str | None) -> list[dict[str, Any]]:
    """Tasks with ``who`` (:func:`party`) and ``quiet``. One nobody has that waits on another open task of
    its paper is ``later``, not ``open``: there's nothing to take up yet."""
    after = {(t["paper"], t["id"]): t.get("waits_on") for t in tasks if t["status"] == "open"}

    def waits(t: dict[str, Any]) -> bool:
        seen, at = {t["id"]}, t.get("waits_on")
        while (t["paper"], at) in after:
            if at in seen:
                return False  # they wait on each other: someone has to start
            seen.add(at)
            at = after[(t["paper"], at)]
        return len(seen) > 1

    return [{**t, "who": "later" if (who := party(t, me)) == "open" and waits(t) else who, "quiet": quiet(t)} for t in tasks]


def person(raw: Any) -> str:
    """A person's name as it's stored. Words that mean someone else to each reader are refused."""
    s = " ".join(str(raw or "").split())
    if not s or len(s) > 60 or not s.isprintable() or s.casefold() in ("me", "you", "us", "nobody", "none", "open", AUTHORS, JOB):
        raise TaskError(f"{s!r} isn't a name to take a task with: set `by` in the user config or $PAWTRACE_CLAIMANT, or pass --by")
    return s


def touched(task: dict[str, Any]) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(task.get("updated") or task.get("at")))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def quiet(task: dict[str, Any]) -> bool:
    """Taken, and nobody has touched it for :data:`QUIET_DAYS` days."""
    t = touched(task)
    return bool(task.get("owner")) and task.get("status") == "open" and t is not None and utcnow() - t >= timedelta(days=QUIET_DAYS)


def https(raw: Any) -> str | None:
    """``raw`` when it's a plain https link, else None: the only kind the page opens."""
    s = str(raw or "").strip()
    try:
        u = urlsplit(s)
        ok = u.scheme == "https" and bool(u.hostname) and "@" not in u.netloc and len(s) <= 500
        u.port  # noqa: B018 - a bad port raises
    except ValueError:
        return None
    return s if ok and s.isprintable() and not re.search(r"[\s\\<>\"]", s) else None


def _words(k: str, v: Any) -> str | None:
    if k == "link" and str(v or "").strip():
        if not https(v):
            raise TaskError("link: an https:// address")
        return https(v)
    s = _line(v, k)
    return s.casefold() if k == "waits_on" and any(same(s, w) for w in (AUTHORS, JOB)) else s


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
    out["link"], out["agent"] = https(out.get("link")), obj.get("agent")
    for k in ("text", "detail", "blocks", "waits_on", "by", "owner", "agent"):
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
                                        party(t, None) == JOB,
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
    keep = ("id", *FIELDS, "by", "agent", "at", "rev", "updated", "history")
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


def add(project: Project, paper: str, text: str, *, by: str | None = None, agent: str | None = None, detail: str | None = None,
        blocks: str | None = None, waits_on: str | None = None, link: str | None = None, known: Callable[[], Iterable[str]] = tuple) -> dict[str, Any]:
    """Write a new, open task in this checkout. ``known``: the papers on every branch, asked only when
    this checkout doesn't have it."""
    if paper not in project.papers() and paper not in set(known()):
        raise TaskError(f"no paper {paper!r}")
    body = _line(text, "text")
    if not body:
        raise TaskError("a task needs text")
    at = _iso(utcnow())
    task = {"text": body, "detail": _words("detail", detail), "owner": None, "blocks": _words("blocks", blocks),
            "waits_on": _words("waits_on", waits_on), "link": _words("link", link), "status": "open", "by": by or default_holder(),
            "agent": agent, "at": at, "updated": at, "rev": 1, "history": []}
    with _locked(project):
        task["id"] = new_id(body)
        while (tasks_dir(project, paper) / f"{task['id']}.yaml").exists():
            task["id"] = new_id(body)
        _write(project, paper, task)
    return {"paper": paper, **task}


ACTIONS = ("take", "release", "done", "reopen", "edit")


def change(project: Project, paper: str, tid: str, read: Any, action: str, *, by: str | None = None, agent: str | None = None,
           rev: int | None = None, **words: Any) -> dict[str, Any]:
    """``take``, ``release``, ``done``, ``reopen`` or ``edit`` (``words``: text, detail, blocks, waits_on, link) a
    task, as ``by``. ``read()`` gives the paper's tasks now ({id: task}, every branch's), and is called
    under the lock. ``rev``: refuse when the task isn't at this ``rev`` any more."""
    if action not in ACTIONS or set(words) - {"text", "detail", "blocks", "waits_on", "link"}:
        raise TaskError(f"unknown action {action!r}")
    if not _ID.match(tid):
        raise TaskError(f"no task {tid!r}")
    who = by or default_holder()
    ref = f"{paper}/{tid}"
    with _locked(project):
        cur = read().get(tid)
        if cur is None or cur.get("broken"):
            raise TaskError(f"{paper}: " + (f"{TASKS_DIR}/{tid}.yaml can't be read; fix the file first" if cur else f"no task {tid!r}"))
        if cur.get("auto") and (action in ("done", "reopen") or "text" in words):
            raise TaskError(f"{ref} is worked out from the paper's records, and goes away when they say it's done")
        if rev is not None and rev != cur["rev"]:
            raise TaskError(f"{ref} changed since you read it ({_last(cur)})")
        owner = cur.get("owner")
        if action == "reopen" and cur["status"] != "done":
            raise TaskError(f"{ref} isn't done")
        if owner and not same(owner, who) and action != "reopen" and not (action == "release" and quiet(cur)):
            left = f"; anyone may release it once it's gone {QUIET_DAYS} days untouched" if action in ("take", "release") else ""
            raise TaskError(f"{ref} is {owner}'s; ask them to release it{left}")
        want: dict[str, Any] = {}
        if action == "take":
            if cur["status"] == "done":
                raise TaskError(f"{ref} is done; reopen it first")
            if not owner and party(cur, None) != "open":
                raise TaskError(f"{ref} waits on {'the authors' if party(cur, None) == AUTHORS else 'a running job'}, so there's nothing to take")
            want["owner"] = owner or person(who)
        elif action == "release":
            want["owner"] = None
        elif action == "done":
            want["status"] = "done"
        elif action == "reopen":
            want.update(status="open", owner=None)
        else:
            want = {k: _words(k, v) for k, v in words.items()}
            if "text" in want and not want["text"]:
                raise TaskError("a task needs text")
        was = {k: cur.get(k) for k, v in want.items() if cur.get(k) != v}
        if not was and action != "take":  # taking your own again says you're still on it
            return {"paper": paper, **cur, "was": {}}
        at = _iso(utcnow())
        row = {"at": at, "by": who, **({"agent": agent} if agent else {}), "was": was}
        task = {**cur, **want, "rev": cur["rev"] + 1, "updated": at, "history": [*cur.get("history", []), row][-KEEP_HISTORY:]}
        if not task.get("at"):  # the first word on a computed task
            task.update({"by": who, "agent": agent, "at": at})
        for k in ("also", "branch"):
            task.pop(k, None)
        _write(project, paper, task)
    return {"paper": paper, **task, "was": was}


def _last(t: dict[str, Any]) -> str:
    h = (t.get("history") or [{}])[-1]
    return f"by {h['by']}, {h['at']}" if h.get("by") else f"now rev {t['rev']}"
