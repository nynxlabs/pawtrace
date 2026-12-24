"""What's running here, as the runs say themselves: ``pawtrace run`` and ``pawtrace job`` each keep one small
record while they go, so the overview can show them without any job runner or setup.

A record is a file in this machine's state folder (``$PAWTRACE_STATE_DIR`` or
``$XDG_STATE_HOME/pawtrace``, under ``activity/``, mode 0600), kept :data:`KEEP_H` hours after the run ended::

    {id, kind: run | job, project, root, paper, panel, seeds, name, task, by, agent, host, boot, pid, pid_start,
     parent, runner_job, child?, child_start?, state: running | done | failed | stopped, exit_code, started_at, ended_at, count}

**It never touches the work.** Records aren't in git, aren't run records, and enter no hash, id or verdict.
Everything here that can fail is swallowed after one line on stderr: a full disk loses the record, not the run.
No command line is kept.

**A run that died can't stay running.** A process is known by its pid *and* its start time (a pid is reused)
in this boot of the machine. When it's gone without a word, by a crash, a kill or a power cut, the record reads
as ``stopped`` with an unknown result; nothing has to clean up.

**Progress**: the command or panel writes ``412/1000`` to the file named in ``$PAWTRACE_PROGRESS``, as often as it
likes. Without it a run over several seeds counts those.

**Seen twice.** A run started by ``pawtrace job`` finds that job's id in ``$PAWTRACE_JOB``; one inside a job runner's
job finds the runner's in the variable the user config names (``jobs_id:``; default ``$PAWTRACE_RUNNER_JOB``).
:func:`pawtrace.jobs.merge` puts them on one line.

**Passing progress on.** A runner may give its jobs a file for their progress too (the user config's
``jobs_progress:`` names the variable). The outermost run in a job then uses that file as its own, so both show the
same. Not when something is in it already: then the script around it is counting.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

PROGRESS, PARENT, RUNNER = "PAWTRACE_PROGRESS", "PAWTRACE_JOB", "PAWTRACE_RUNNER_JOB"
KEEP_H = 48
_ID = re.compile(r"^[0-9a-f]{16}$")
_PROGRESS = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)\s*$")


def folder() -> Path:
    from .replication import state_dir

    return state_dir() / "activity"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None


def process(pid: int) -> tuple[str, bool] | None:
    """``(when it started, whether it's suspended)`` in whatever terms the system has; None when there's no such process."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
        f = raw.rpartition(")")[2].split()  # the name before it may hold anything
        return None if f[0] in "ZX" else (f[19], f[0] in "Tt")
    except (OSError, IndexError):
        if Path("/proc/self/stat").exists():
            return None
    try:
        r = subprocess.run(["ps", "-o", "stat=,lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    stat, _, start = r.stdout.strip().partition(" ")
    return (start.strip(), stat.startswith("T")) if r.returncode == 0 and start and not stat.startswith("Z") else None


def _complain(exc: BaseException) -> None:
    with contextlib.suppress(Exception):
        print(f"pawtrace: not shown as running ({type(exc).__name__}: {exc}); the run goes on", file=sys.stderr)


class Recording:
    """One run's record. No method raises."""

    def __init__(self, facts: dict[str, Any]) -> None:
        self.id = secrets.token_hex(8)
        self.path: Path | None = None
        self.shared: Path | None = None
        self.rec: dict[str, Any] = {}
        try:
            d = folder()
            d.mkdir(parents=True, exist_ok=True, mode=0o700)
            started = process(os.getpid())
            self.rec = {"id": self.id, **facts, "host": socket.gethostname(), "boot": boot_id(), "pid": os.getpid(),
                        "pid_start": started[0] if started else None, "state": "running", "exit_code": None, "started_at": _now(), "ended_at": None}
            self.path = d / f"{self.id}.json"
            self._write()
            self.own = self.path.with_suffix(".progress")
            self.shared = _runners_file(self.rec)
            self._said: str | None = None
            if self.shared:
                self.update(progress_file=str(self.shared))
            self._say()
            _prune(d)
        except Exception as exc:  # noqa: BLE001 - see the module's promise
            self.path = None
            _complain(exc)

    @property
    def progress_file(self) -> Path | None:
        return (self.shared or self.own) if self.path else None

    def _write(self) -> None:
        assert self.path is not None
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(self.rec, fh)
        os.replace(tmp, self.path)

    def update(self, **facts: Any) -> None:
        if self.path is None:
            return
        try:
            self.rec.update(facts)
            self._write()
            if "count" in facts:
                self._say()
        except Exception as exc:  # noqa: BLE001
            self.path = None
            _complain(exc)

    def _say(self) -> None:
        """Our own count of seeds, for the runner, unless the panel writes something better."""
        c = self.rec.get("count")
        if self.shared and c and (_text(self.shared) or None) == self._said:
            self._said = f"{c['done']}/{c['total']}"
            self.shared.write_text(self._said)

    def end(self, state: str, exit_code: int | None = None) -> None:
        if self.path and self.shared:
            with contextlib.suppress(OSError):  # keep the last word here, and leave the file empty for the next run
                last = _text(self.shared)
                if last != self._said:
                    self.own.write_text(last)
                self.shared.write_text("")
            self.rec["progress_file"] = None
        self.update(state=state, exit_code=exit_code, ended_at=_now())


def _text(path: Path) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(max(0, fh.seek(0, os.SEEK_END) - 4096))  # a command may add line after line
            return fh.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def _runners_file(rec: dict[str, Any]) -> Path | None:
    """The file the job runner reads this job's progress from, when it's ours to write."""
    name = _user_config().get("jobs_progress")
    raw = os.environ.get(name) if isinstance(name, str) and name else None
    path = Path(raw) if raw and os.path.isabs(raw) else None
    return path if path and rec.get("runner_job") and not rec.get("parent") and path.parent.is_dir() and not _text(path) else None


def _user_config() -> dict[str, Any]:
    from .webui.command import load_user_config

    try:
        with contextlib.redirect_stderr(io.StringIO()):  # a broken one is said elsewhere
            return load_user_config()
    except Exception:  # noqa: BLE001
        return {}


def _prune(d: Path) -> None:
    old = time.time() - KEEP_H * 3600
    for f in d.iterdir():
        with contextlib.suppress(OSError, ValueError):
            if f.stat().st_mtime >= old or f.suffix == ".progress" and f.with_suffix(".json").exists():
                continue
            if f.suffix == ".json":
                rec = json.loads(f.read_text())
                if rec.get("host") != socket.gethostname() or rec.get("state") == "running":
                    continue  # another machine's, or one records() has yet to look at
            f.unlink()


def facts(project: Any, *, kind: str, by: str | None, agent: str | None, **more: Any) -> dict[str, Any]:
    parent, name = os.environ.get(PARENT), _user_config().get("jobs_id")
    runner = os.environ.get(name) if isinstance(name, str) and name else None
    return {"kind": kind, "project": project.name if project else None, "root": str(project.root) if project else None, "by": by, "agent": agent,
            "parent": parent if parent and _ID.match(parent) else None, "runner_job": runner or os.environ.get(RUNNER) or None,
            **{k: more.get(k) for k in ("paper", "panel", "seeds", "name", "task", "count")}}


@contextlib.contextmanager
def recorded(make: Any) -> Iterator[Recording]:
    """``pawtrace run``'s own recording: ``make()`` gives the facts. What the block raises goes through untouched."""
    try:
        rec = Recording(make())
    except Exception as exc:  # noqa: BLE001
        _complain(exc)
        rec = Recording.__new__(Recording)
        rec.id, rec.path, rec.rec, rec.shared = "", None, {}, None
    was = os.environ.get(PROGRESS)
    if rec.progress_file:
        os.environ[PROGRESS] = str(rec.progress_file)
    else:
        os.environ.pop(PROGRESS, None)  # an outer run's file isn't this one's to write
    try:
        yield rec
    except (KeyboardInterrupt, SystemExit):
        rec.end("stopped")
        raise
    except BaseException:
        rec.end("failed", 1)
        raise
    else:
        rec.end("done", 0)
    finally:
        os.environ.pop(PROGRESS, None)
        if was is not None:
            os.environ[PROGRESS] = was


# -- pawtrace job -- <command> ---------------------------------------------------------------------

_FORWARD = ("SIGTERM", "SIGHUP", "SIGINT", "SIGQUIT", "SIGUSR1", "SIGUSR2")


class _Canary:
    """Tells a signal sent to us alone from one sent to our whole group (Ctrl+C in a terminal, a job runner stopping
    everything it started): this small process beside us gets the second kind too, and dies of it. The command
    then has the signal already, and a second one could cut short the saving it's doing.

    Only its death by that very signal counts. In any doubt the signal is passed on: twice is better than never."""

    def __init__(self) -> None:
        self.pid = 0
        self.end = -1
        self.spawn()

    def spawn(self) -> None:
        self.pid = 0
        try:
            r, self.end = os.pipe()  # our end closes when we go, and then so does the canary
            self.pid = os.fork()
        except OSError:
            return
        if self.pid == 0:
            try:
                for name in _FORWARD:  # deaf to what we're deaf to (nohup)
                    sig = getattr(signal, name)
                    if signal.getsignal(sig) is not signal.SIG_IGN:
                        signal.signal(sig, signal.SIG_DFL)
                os.dup2(r, 0)
                null = os.open(os.devnull, os.O_WRONLY)
                os.dup2(null, 1)  # not to hold the command's pipes open
                os.dup2(null, 2)
                os.closerange(3, 256)
                os.execvp("cat", ["cat"])  # another command line than ours: `pkill -f` for us must not find it
            finally:
                os._exit(1)
        os.close(r)

    def got(self, sig: int) -> bool:
        """Whether it was just killed by ``sig``. Waits a moment: a group's members are told one after another."""
        until = time.monotonic() + 0.1
        while self.pid:
            try:
                gone, status = os.waitpid(self.pid, os.WNOHANG)
            except OSError:
                gone, status = self.pid, 0
            if gone:
                os.close(self.end)
                self.spawn()
                return os.WIFSIGNALED(status) and os.WTERMSIG(status) == sig
            if time.monotonic() > until:
                break
            time.sleep(0.005)
        return False

    def close(self) -> None:
        if self.pid:
            with contextlib.suppress(OSError):
                os.close(self.end)
                os.waitpid(self.pid, 0)


def wrap(argv: list[str], make: Any) -> int:
    """Run ``argv`` and be as little in its way as possible: its input and output are ours, signals sent to us
    reach it, and its exit code (or the signal that ended it) is ours."""
    child: subprocess.Popen[bytes] | None = None
    early: list[int] = []

    def forward(sig: int, _frame: Any) -> None:
        both = canary.got(sig)
        if child is None:
            early.append(sig)  # the command wasn't there yet, whoever it was sent to
        if child is None or both:
            return
        with contextlib.suppress(ProcessLookupError):
            child.send_signal(sig)

    with contextlib.suppress(Exception):
        sys.stdout.flush()
    canary = _Canary()
    for name in _FORWARD:
        sig = getattr(signal, name)
        if signal.getsignal(sig) is not signal.SIG_IGN:  # under nohup, stay deaf to it
            signal.signal(sig, forward)
    rec = None
    try:
        rec = Recording(make())
    except Exception as exc:  # noqa: BLE001
        _complain(exc)
    env = {k: v for k, v in os.environ.items() if k != PROGRESS}
    if rec is not None and rec.progress_file:
        env.update({PROGRESS: str(rec.progress_file), PARENT: rec.id})
    try:
        child = subprocess.Popen(argv, env=env, close_fds=False)  # what the shell opened for it (9>lock, <(…)) is its to use
    except OSError as exc:
        code = 127 if isinstance(exc, FileNotFoundError) else 126
        print(f"pawtrace job: {argv[0]}: {exc.strerror}", file=sys.stderr)
        if rec:
            rec.end("failed", code)
        canary.close()
        return code
    if rec:
        with contextlib.suppress(Exception):
            started = process(child.pid)
            rec.update(child=child.pid, child_start=started[0] if started else None)
    for sig in early:
        with contextlib.suppress(ProcessLookupError):
            child.send_signal(sig)
    code = child.wait()
    canary.close()
    if rec:
        rec.end("done" if code == 0 else "stopped" if -code in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP) else "failed", code if code >= 0 else 128 - code)
    if code >= 0:
        return code
    if -code in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):  # end the way it did, for whoever is waiting on us
        with contextlib.suppress(Exception):
            sys.stdout.flush()
        signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    return 128 - code


# -- reading them ------------------------------------------------------------------------------------


def _state(rec: dict[str, Any]) -> tuple[str, str | None]:
    """The record's state now, and a word on it."""
    if rec.get("state") != "running":
        return str(rec.get("state")), rec.get("why")
    alive = []
    for pid, start in (("child", "child_start"), ("pid", "pid_start")):  # the command may outlive a killed `pawtrace job`
        if isinstance(rec.get(pid), int) and rec.get("boot") == boot_id():
            here = process(rec[pid])
            if here and here[0] == rec.get(start):
                alive.append(here[1])
    if not alive:
        return "stopped", "unknown result"
    return ("paused" if alive[0] else "running"), None


def _progress(path: Path, rec: dict[str, Any]) -> dict[str, float] | None:
    theirs = rec.get("progress_file")  # only while this run has it: later runs of the job write there too
    text = _text(Path(theirs)) if theirs and _state(rec)[0] in ("running", "paused") else _text(path.with_suffix(".progress"))
    with contextlib.suppress(ValueError):
        lines = text.split("\n")
        m = next((m for m in map(_PROGRESS.match, reversed(lines)) if m), None)
        if m and float(m[2]) > 0:
            return {"done": float(m[1]), "total": float(m[2])}
    c = rec.get("count")
    return c if isinstance(c, dict) and c.get("total") else None


def _settle(f: Path, rec: dict[str, Any]) -> None:
    with contextlib.suppress(OSError):
        tmp = f.with_suffix(f".{secrets.token_hex(4)}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({**rec, "state": "stopped", "why": "unknown result", "progress_file": None}, fh)
        os.replace(tmp, f)


def records() -> list[dict[str, Any]]:
    """This machine's records, each with its state as it is now, in the shape of a runner's job
    (:mod:`pawtrace.jobs`) plus ``root``, ``parent`` and ``runner_job``."""
    out = []
    try:
        files = list(folder().glob("*.json"))
    except OSError:
        return out
    for f in files:
        try:
            r = json.loads(f.read_text())
            if not isinstance(r, dict) or r.get("host") != socket.gethostname() or not _ID.match(str(r.get("id"))):
                continue  # a home folder shared between machines: only the other one can tell
            state, why = _state(r)
            if r["state"] == "running" and state == "stopped":
                r = json.loads(f.read_text())  # it may have ended properly between our two looks
                state, why = _state(r)
            if r["state"] == "running" and state == "stopped":
                _settle(f, r)  # its time on the page starts now that it's known to be gone
            elif time.time() - f.stat().st_mtime > KEEP_H * 3600 and state not in ("running", "paused"):
                continue
            start, end = (datetime.fromisoformat(r[k]) if r.get(k) else None for k in ("started_at", "ended_at"))
            active = ((end or datetime.now(timezone.utc)) - start).total_seconds() if start and (end or state in ("running", "paused")) else None
            out.append({**{k: r.get(k) for k in ("id", "name", "project", "root", "paper", "panel", "seeds", "task", "by", "agent", "parent", "runner_job", "started_at", "ended_at", "exit_code")},
                        "state": state, "reason": why, "active_s": active, "progress": _progress(f, r), "queued_at": None, "position": None, "gpu": None, "research": None})
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(out, key=lambda r: str(r["started_at"]))
