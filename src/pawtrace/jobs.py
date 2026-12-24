"""What's running for a project: what the runs here say themselves (:mod:`pawtrace.activity`), and what this
machine's job runner says, if it has one. pawtrace queues nothing and starts nothing by itself.

Any runner will do that can print this JSON, from a command or into a file; another one only needs a small
command that prints it::

    {"version": 1, "host": "<name>", "at": "<iso time>", "jobs": [{
      "id": "<unit>", "name": "<short name>", "state": "running|queued|paused|done|failed|stopped",
      "queued_at", "started_at", "ended_at": "<iso or null>", "active_s": <seconds really run>,
      "position": <queue place or null>, "reason": "<why it waits or is paused, or null>",
      "progress": {"done": 412, "total": 1000} or null, "exit_code": <int or null>,
      "gpu": <slots>, "research": true|false, "cwd": "<path>", "labels": {"<key>": "<value>"}}]}

Labels pawtrace reads: ``pawtrace.project`` (its ``name:``), ``pawtrace.paper``, ``pawtrace.task``
(``<paper>/<id>``), ``pawtrace.by`` (a person) and ``pawtrace.agent``.

**Only the user config says where it comes from** (``ui.yaml``, this machine's own)::

    jobs: [myrunner, status, --json]     # a command and its arguments, run without a shell (a service may need its full path)
    jobs: ~/.cache/myrunner/jobs.json    # or a file
    jobs_id: MYRUNNER_JOB                # the variable a job finds its own `id` in, so a run isn't shown twice
    jobs_progress: MYRUNNER_PROGRESS     # and the one naming the file it may write its progress to, if there is one

A project's ``pawtrace.yaml`` can't: opening someone's project must not run their command.

**Whose jobs show.** One labelled with this project's name; one without a project label started in the
project's folder or a worktree of it; one a recorded run of this project is inside. The rest of the machine is a
number, without names. Folders only serve to match and are never sent on, nor is a runner's ``reason``, which may
name other work: a paused job says it's paused for other work, no more.

**Gone without a word.** A job that was going and isn't listed any more (a power cut) reads "stopped, unknown
result". Labelled ones are remembered across a restart, in this machine's state folder.

**It never holds anything up.** :class:`Source` answers at once with what it last heard and asks again in the
background, with a time limit. A runner that's slow, gone or prints something else leaves the last answer
standing, with its time and what went wrong. Values that are missing or of the wrong kind are None.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import select
import signal
import socket
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import activity
from .activity import KEEP_H
from .project import Project

STATES = ("running", "paused", "queued", "failed", "done", "stopped")
TIMEOUT_S = 10
EVERY_S = 5           # how old an answer may get before the next one is asked for
MAX_BYTES = 4 * 1024 * 1024
MAX_JOBS = 2000
OLD_S = 300           # an answer whose own time is further back isn't what's going on now


class JobsError(ValueError):
    """The runner didn't give a usable answer; the message is short and safe to show."""


def _text(v: Any, limit: int = 200) -> str | None:
    s = " ".join(v.split()) if isinstance(v, str) else ""
    return (s if len(s) <= limit else s[:limit - 1] + "…") if s and s.isprintable() else None


def _time(v: Any) -> str | None:
    try:
        t = datetime.fromisoformat(v) if isinstance(v, str) else None
    except ValueError:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds") if t else None


def _number(v: Any) -> float | int | None:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0 else None


def _whole(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def parse(text: str) -> dict[str, Any]:
    """The answer with every value checked: ``{host, at, jobs}``. A job without an id or a known state is left out."""
    try:
        doc = json.loads(text)
    except ValueError:
        raise JobsError("the job runner's answer isn't JSON") from None
    if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("jobs"), list):
        raise JobsError("the job runner's answer isn't version 1 of the jobs format")
    jobs = []
    for raw in doc["jobs"][:MAX_JOBS]:
        if not isinstance(raw, dict) or raw.get("state") not in STATES or not _text(raw.get("id")):
            continue
        labels = raw.get("labels") if isinstance(raw.get("labels"), dict) else {}
        p = raw.get("progress") if isinstance(raw.get("progress"), dict) else {}
        done, total = _number(p.get("done")), _number(p.get("total"))
        jobs.append({
            "id": _text(raw["id"]), "name": _text(raw.get("name")) or _text(raw["id"]), "state": raw["state"],
            **{k: _time(raw.get(k)) for k in ("queued_at", "started_at", "ended_at")},
            "active_s": _number(raw.get("active_s")), "position": _whole(raw.get("position")), "reason": _text(raw.get("reason")),
            "progress": {"done": done, "total": total} if done is not None and total else None,
            "exit_code": _whole(raw.get("exit_code")), "gpu": _number(raw.get("gpu")),
            "research": raw["research"] if isinstance(raw.get("research"), bool) else None,
            "cwd": raw["cwd"] if isinstance(raw.get("cwd"), str) else None,
            "labels": {k: _text(labels.get(f"pawtrace.{k}")) for k in ("project", "paper", "task", "by", "agent")},
        })
    return {"host": _text(doc.get("host")), "at": _time(doc.get("at")), "jobs": jobs, "all": len(doc["jobs"]) <= MAX_JOBS}


def source_of(raw: Any) -> list[str] | Path | None:
    """``jobs:`` of the user config: a command as a list, or a file's path. Anything else is no source."""
    if isinstance(raw, list) and raw and all(isinstance(x, str) and x for x in raw):
        return [os.path.expanduser(raw[0]), *raw[1:]]
    if isinstance(raw, str) and raw.strip():
        return Path(raw.strip()).expanduser()
    return None


def ask(source: list[str] | Path, timeout: float = TIMEOUT_S) -> dict[str, Any]:
    """One answer, now. Raises :class:`JobsError`."""
    if isinstance(source, Path):
        try:
            if not source.is_file():  # nor a pipe, which could keep us waiting
                raise OSError
            with source.open("rb") as fh:
                data = fh.read(MAX_BYTES + 1)
        except OSError:
            raise JobsError("the jobs file can't be read") from None
    else:
        data = _run(source, timeout)
    if len(data) > MAX_BYTES:
        raise JobsError("the job runner's answer is too long")
    return parse(data.decode("utf-8", errors="replace"))


def _run(argv: list[str], timeout: float) -> bytes:
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                cwd=Path.home(), start_new_session=True)
    except FileNotFoundError:
        raise JobsError(f"there's no {Path(argv[0]).name} where this server looks for commands; give its full path in jobs:") from None
    except OSError:
        raise JobsError("the job runner can't be started") from None
    assert proc.stdout is not None
    until, out, late = time.monotonic() + timeout, b"", False
    ready = select.poll()
    ready.register(proc.stdout, select.POLLIN | select.POLLHUP)
    try:
        while len(out) <= MAX_BYTES:
            left = until - time.monotonic()
            if left <= 0 or not ready.poll(left * 1000):
                late = True
                break
            more = os.read(proc.stdout.fileno(), 65536)
            if not more:
                break
            out += more
        if not late and len(out) <= MAX_BYTES:
            try:
                proc.wait(max(0.0, until - time.monotonic()))
            except subprocess.TimeoutExpired:
                late = True
    finally:
        if proc.returncode is None:  # still ours: its pid can't be anyone else's
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)  # and whatever it started in its session
            proc.wait()
        proc.stdout.close()
    if late:
        raise JobsError(f"the job runner gave no answer in {timeout:g} s")
    if proc.returncode and len(out) <= MAX_BYTES:
        raise JobsError(f"the job runner stopped with exit code {proc.returncode}")
    return out


class Source:
    """The runner's last answer. One per server, whichever projects it serves. Asked only while someone looks."""

    def __init__(self, source: list[str] | Path | None, *, every: float = EVERY_S, timeout: float = TIMEOUT_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.source, self.every, self.timeout, self.clock = source, every, timeout, clock
        self.answer: dict[str, Any] | None = None
        self.problem: str | None = None
        self.going: dict[str, dict[str, Any]] | None = None  # what was active in the last answer; None: read it from disk
        self.lost: dict[str, dict[str, Any]] = {}            # and what's gone since
        self.projects: set[str] = set()  # who asked: only their jobs are written down
        self._asked: float | None = None
        self._busy = False
        self._lock = threading.Lock()

    def look(self) -> dict[str, Any]:
        """What stands now, at once: ``{set, answer, problem, pending}``. Asks again in the background if it's time."""
        if self.source is None:
            return {"set": False, "answer": None, "problem": None, "pending": False}
        with self._lock:
            if not self._busy and (self._asked is None or self.clock() - self._asked >= self.every):
                self._busy = True
                threading.Thread(target=self.refresh, daemon=True, name="pawtrace-jobs").start()
            problem, pending = self.problem, self._asked is None
            if not problem and self.answer and time.time() - datetime.fromisoformat(self.answer["at"]).timestamp() > OLD_S:
                if self._busy:
                    pending = True  # nobody looked for a while: the new answer is on its way
                else:
                    problem = "it hasn't said anything new for a while"
            return {"set": True, "answer": self.answer, "problem": problem, "pending": pending}

    def refresh(self) -> None:
        answer, problem = None, None
        try:
            answer = ask(self.source, self.timeout)  # type: ignore[arg-type]
            answer["at"] = answer["at"] or datetime.now(timezone.utc).isoformat(timespec="seconds")
            if answer.pop("all"):
                self._missing(answer)
        except JobsError as exc:
            problem = str(exc)
        except Exception as exc:  # noqa: BLE001 - whatever went wrong, the page goes on
            problem = f"the job runner's answer can't be used ({type(exc).__name__})"
        with self._lock:
            self.answer = answer or self.answer
            self.problem, self._asked, self._busy = problem, self.clock(), False


    def _missing(self, answer: dict[str, Any]) -> None:
        """Add the jobs that were going and aren't listed any more, and remember the ones going now."""
        if self.going is None:
            self.going, self.lost = _remembered(self.source, self.projects)
        listed = {j["id"] for j in answer["jobs"]}
        now = time.time()
        for id, j in self.going.items():
            self.lost.setdefault(id, {**j, "state": "stopped", "gone": now, "position": None, "gpu": None, "active_s": None})
        self.lost = {id: j for id, j in self.lost.items() if id not in listed and now - j["gone"] < KEEP_H * 3600}
        self.going = {j["id"]: j for j in answer["jobs"] if j["state"] in ACTIVE}
        answer["jobs"] = [*answer["jobs"], *self.lost.values()]
        _remember(self.source, self.projects, self.going, self.lost)


def _seen_file(source: Any, projects: set[str]) -> Path:
    from .replication import state_dir

    return state_dir() / f"jobs-seen-{hashlib.sha256(json.dumps([str(source), sorted(projects)]).encode()).hexdigest()[:12]}.json"


def _remembered(source: Any, projects: set[str]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    try:
        doc = json.loads(_seen_file(source, projects).read_text())
        blank = {**parse(json.dumps({"version": 1, "jobs": [{"id": "x", "state": "running"}]}))["jobs"][0], "gone": 0}
        going, lost = ({str(j["id"]): {**blank, **j} for j in doc[k]} for k in ("going", "lost"))
        return going, lost
    except (OSError, ValueError, KeyError, TypeError):
        return {}, {}


def _remember(source: Any, projects: set[str], going: dict[str, Any], lost: dict[str, Any]) -> None:
    """Only jobs labelled for the projects shown here, and not their folders: other work's names don't belong
    in our files."""
    doc = {k: [{**j, "cwd": None, "reason": None, "active_s": None, "progress": None} for j in jobs.values() if j["labels"]["project"] in projects]
           for k, jobs in (("going", going), ("lost", lost))}
    f = _seen_file(source, projects)
    try:
        text = json.dumps(doc)
        if f.exists() and f.read_text() == text:
            return
        f.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=f.parent, suffix=".tmp")  # mode 0600
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, f)
    except OSError:  # it's only a memory
        pass


ACTIVE = ("running", "paused", "queued")


def view(project: Project, roots: list[Path], runner: Source) -> dict[str, Any]:
    """What runs for this project: ``{sources: [{host, here, runner, known, pending, problem, at, others, jobs}]}``.
    One source today, this machine; the page takes as many as there are (docs/design.md § Running now)."""
    runner.projects.add(project.name)
    now = runner.look()
    answer = now["answer"] or {"host": None, "at": None, "jobs": []}
    jobs, others = merge(answer["jobs"], activity.records(), project.name, roots)
    return {"sources": [{"here": True, "host": answer["host"] or socket.gethostname(), "runner": now["set"], "pending": now["pending"],
                         "known": not now["set"] or (now["answer"] is not None and now["problem"] is None), "problem": now["problem"],
                         "at": answer["at"], "others": others if now["answer"] else None, "jobs": jobs}]}


def merge(listed: list[dict[str, Any]], recorded: list[dict[str, Any]], name: str, roots: list[Path]) -> tuple[list[dict[str, Any]], int]:
    """This project's jobs, each once, and how many others the runner has going. A runner's job and the runs
    recorded inside it are one line, as is a ``pawtrace job`` and the runs it started: the outer one's state
    and times, with what the runs know filled in and their number in ``runs``."""
    folders = [Path(os.path.realpath(r)) for r in roots]

    def inside(path: Any) -> bool:
        p = Path(os.path.realpath(path)) if isinstance(path, str) and os.path.isabs(path) else None
        return p is not None and any(p == r or r in p.parents for r in folders)

    mine = [r for r in recorded if (r["project"] == name if r["project"] else inside(r["root"]))]
    # what belongs together: a record with the one around it, and with the runner's job it's in
    link: dict[str, str] = {}

    def group(x: str) -> str:
        while link.setdefault(x, x) != x:
            x = link[x]
        return x

    ids = {r["id"] for r in mine}
    for r in mine:
        for other in (r["parent"] if r["parent"] in ids else None, r["runner_job"] and f"job:{r['runner_job']}"):
            if other:
                link[group(r["id"])] = group(other)
    held: dict[str, list[dict[str, Any]]] = {}
    for r in mine:
        held.setdefault(group(r["id"]), []).append(r)
    told: dict[str, list[dict[str, Any]]] = {}
    rest = []
    for j in listed:
        g = group(f"job:{j['id']}")
        if g in held or (j["labels"]["project"] == name if j["labels"]["project"] else inside(j["cwd"])):
            told.setdefault(g, []).append(j)
        else:
            rest.append(j)

    lines = []
    for g in [*told, *(g for g in held if g not in told)]:
        runs, jobs = held.get(g, []), told.get(g, [])
        # `pawtrace job` with others in it says what the whole is, and isn't one of the runs
        top = [r for r in runs if r["parent"] not in ids]
        over = top[0] if len(top) == 1 and len(runs) > 1 else None
        inner = [r for r in runs if r is not over]
        if len(jobs) == 1 or jobs and not over:
            for n, j in enumerate(jobs):  # more than one only when nothing recorded holds them together
                line = _line(j, name, inside(j["cwd"]))
                lines.append(_with(_with(line, [over] if over else []), inner) if n == 0 else line)
        elif over or len(runs) == 1:
            lines.append(_with(_own(over or runs[0]), inner if over else []))
        else:
            lines.append(_with(_own(runs[0]), runs, several=True))
    for x in lines:
        x.setdefault("runs", None)
        if x["task"] and "/" not in x["task"]:
            x["task"] = f"{x['paper']}/{x['task']}" if x["paper"] else None
        x["paper"] = x["paper"] or (x["task"].split("/", 1)[0] if x["task"] else None)
        x["name"] = x["name"] or "a run"
    return lines, sum(j["state"] in ACTIVE for j in rest)


def _line(j: dict[str, Any], name: str, inside: bool) -> dict[str, Any]:
    """A runner's job as the page gets it: no folder, and none of the runner's own words on why it waits."""
    ours = j["labels"]["project"] == name or inside
    said = ours or not j["labels"]["project"]  # another project's labels say nothing about our run in it
    line = {**{k: v for k, v in j.items() if k not in ("cwd", "labels", "gone")}, "panel": None, "seeds": None,
            **{k: j["labels"][k] if said else None for k in ("paper", "task", "by", "agent")},
            "reason": "unknown result" if "gone" in j else "paused for other work" if j["state"] == "paused" and j["reason"] else None}
    if not ours:  # it's here for the run in it; the runner's names for it weren't meant for this page
        line.update(name=None, id="job-" + hashlib.sha256(j["id"].encode()).hexdigest()[:12])
    return line


def _own(r: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in r.items() if k not in ("project", "root", "parent", "runner_job")}


def _with(line: dict[str, Any], runs: list[dict[str, Any]], several: bool = False) -> dict[str, Any]:
    """``line`` with what the runs inside it know. ``several``: there's no outer job here, only runs that
    share one we can't see, so the line's state is theirs together."""
    if not runs:
        return line
    line = dict(line)
    for k in ("paper", "panel", "task", "by", "agent"):
        found = {r[k] for r in runs if r[k]}
        if several or not line[k]:
            line[k] = found.pop() if len(found) == 1 else None
    if len(runs) == 1 and not several:
        line.update(name=line["name"] or runs[0]["name"], seeds=runs[0]["seeds"], progress=line["progress"] or runs[0]["progress"])
        return line
    line["runs"] = {"total": len(runs), **{s: n for s in STATES if (n := sum(r["state"] == s for r in runs))}}
    if several:
        states = {r["state"] for r in runs}
        going = next((s for s in ("running", "paused") if s in states), None)
        line.update(name=None, seeds=None, progress=None, state=going or next(s for s in ("failed", "stopped", "done") if s in states),
                    started_at=min((r["started_at"] for r in runs if r["started_at"]), default=None),
                    ended_at=None if going else max((r["ended_at"] for r in runs if r["ended_at"]), default=None), active_s=None, reason=None)
    return line


def render(v: dict[str, Any]) -> str:
    lines = []
    for src in v["sources"]:
        lines.append(f"{src['host'] or 'this machine'}" + (f", as of {src['at']}" if src["at"] else ""))
        for j in src["jobs"]:
            p = j["progress"]
            who = f"{j['agent']} for {j['by']}" if j["agent"] and j["by"] else j["by"] or j["agent"]
            lines.append("  " + "  ".join(str(x) for x in (j["state"], j["paper"], j["name"], f"{j['runs']['total']} runs" if j["runs"] else None, who,
                                                           f"{p['done']:g}/{p['total']:g}" if p else None, j["reason"]) if x))
        if src["problem"]:
            lines.append(f"  ! job runner: not known, {src['problem']}")
        elif not src["jobs"]:
            lines.append("  nothing for this project")
        if src["others"]:
            lines.append(f"  {src['others']} other job{'' if src['others'] == 1 else 's'} on this machine")
    return "\n".join(lines)
