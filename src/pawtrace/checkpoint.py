"""Checkpoints: save a long run's state as it goes, and resume it after a stop.

A run that takes hours (a simulation stepped thousands of times) loses everything when it's
stopped, killed or the machine restarts, unless it saves its state on the way. This module
gives such a run a place on disk for that state and the bookkeeping around it; what goes in a
checkpoint is the run's own business (pawtrace never reads it).

    from pawtrace import checkpoint

    store = checkpoint.for_run(default_root=out_dir / "checkpoints")   # the store `pawtrace run` set up, else ours
    lane = store.lane("s2-p40-s0", key={"settings": ..., "code": ...})  # one lane per independent run
    ck = lane.latest()                         # newest complete checkpoint with this key, or None
    if ck is not None:
        state = ck.read_json("state.json")     # ... restore from ck.path ...
        lane.resumed(ck)                       # recorded: the run's provenance says where it resumed
        start = ck.step + 1
    for step in range(start, n):
        ...                                    # one step of work
        if lane.due(step):
            with lane.save(step) as d:         # a staging folder; committed atomically on exit
                (d / "state.json").write_text(...)
    lane.finish()                              # done: the lane's checkpoints are deleted

Layout (``root`` is the store; one folder per lane)::

    <root>/journal.jsonl                       save / resume / finish / clear events, one JSON per line
    <root>/<lane>/<seq:04d>-k<step>/           a committed checkpoint: the run's files + manifest.json
    <root>/<lane>/.staging-*                   a save in progress (removed if its writer died)
    <root>/<lane>/.lock                        held while a process has the lane open

A checkpoint is committed by writing its files and ``manifest.json`` (each file's size and
sha256, the lane key, the step, timings) into a staging folder, syncing them to disk, and
renaming the folder into place, so a stop at any moment leaves either the whole checkpoint or
none of it. ``latest()`` skips any checkpoint whose files don't match its manifest. A lane keeps
its newest ``keep`` checkpoints (default 3).

A lane's ``key`` says what a checkpoint is only valid for (settings, code versions, seed). A
lane never resumes from a checkpoint with another key: ``latest()`` raises ``KeyMismatch``, and
the run either starts over (``fresh``) or is fixed.

``pawtrace run`` points ``for_run()`` at ``runs/<paper>/<panel>/checkpoints/<config>-s<seed>/``
through ``PAWTRACE_CHECKPOINTS`` (also seen by child processes), resumes by default, starts over
with ``--fresh``, and writes what was saved and resumed into the run record.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Protocol, runtime_checkable

FORMAT = "pawtrace-checkpoint/1"
ENV_DIR = "PAWTRACE_CHECKPOINTS"            # the store of the run in progress
ENV_FRESH = "PAWTRACE_CHECKPOINTS_FRESH"    # "1": start over, ignoring saved checkpoints
ENV_SESSION = "PAWTRACE_CHECKPOINTS_SESSION"  # who is running: journal events carry it
ENV_KEEP = "PAWTRACE_CHECKPOINTS_KEEP"      # "1": a finished lane keeps its checkpoints (debugging)
DEFAULT_KEEP = 3
DEFAULT_EVERY_S = 600.0                     # a checkpoint every 10 min of wall time
JOURNAL = "journal.jsonl"
MANIFEST = "manifest.json"
_CKPT_RE = re.compile(r"^(\d{4,})-k(-?\d+)$")
_LANE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+=-]*$")


class CheckpointError(RuntimeError):
    """A checkpoint store can't be used as asked."""


class KeyMismatch(CheckpointError):
    """The newest checkpoint was made for something else (other settings or code)."""


@runtime_checkable
class Checkpointable(Protocol):
    """What a stateful piece of a run (a plant, a controller, a scenario loop) implements so a
    run can checkpoint it: write its state into a folder, and read it back into a fresh object
    built with the same settings. Big arrays go to files in ``path`` (npz, raw simulator state);
    small state is returned as JSON-able data, which the caller stores next to them."""

    def save_checkpoint(self, path: Path) -> Any: ...

    def load_checkpoint(self, path: Path, state: Any) -> Any: ...


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def key_hash(key: Any) -> str:
    return hashlib.sha256(json.dumps(key, sort_keys=True, default=str).encode()).hexdigest()


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _fsync_file(path: Path) -> None:
    with path.open("rb+") as fh:
        os.fsync(fh.fileno())


def write_json(path: Path, obj: Any) -> None:
    """Write JSON through a temp file and a rename (no half-written file at ``path``)."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, sort_keys=True, default=str) + "\n")
    tmp.replace(path)


@dataclass(frozen=True)
class Checkpoint:
    """One committed checkpoint (read-only)."""

    lane: str
    id: str
    seq: int
    step: int
    path: Path
    manifest: dict[str, Any] = field(repr=False)

    @property
    def key(self) -> Any:
        return self.manifest.get("key")

    @property
    def meta(self) -> dict[str, Any]:
        return self.manifest.get("meta") or {}

    @property
    def created_at(self) -> str:
        return self.manifest.get("created_at", "")

    def file(self, name: str) -> Path:
        p = self.path / name
        if not p.exists():
            raise FileNotFoundError(f"checkpoint {self.lane}/{self.id} has no {name}")
        return p

    def read_json(self, name: str) -> Any:
        return json.loads(self.file(name).read_text())

    def summary(self) -> dict[str, Any]:
        """What a run record keeps about this checkpoint."""
        m = self.manifest
        return {"lane": self.lane, "id": self.id, "step": self.step, "created_at": m.get("created_at"),
                "bytes": m.get("bytes"), "save_s": m.get("save_s"), "commit_s": m.get("commit_s"), "key_sha256": m.get("key_sha256"),
                "session": m.get("session")}


class Pending:
    """A checkpoint being written: files go into ``path``; ``commit()`` makes it the newest."""

    def __init__(self, lane: Lane, step: int):
        self.lane = lane
        self.step = int(step)
        self.t0 = time.monotonic()
        self.path = lane.path / f".staging-k{self.step}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.path.mkdir(parents=True)
        self.done = False

    def commit(self, meta: dict[str, Any] | None = None) -> Checkpoint:
        """Hash, fsync and rename the folder into place; a failure drops the staged files."""
        if self.done:
            raise CheckpointError("this checkpoint was already committed or aborted")
        try:
            return self._commit(meta)
        except BaseException:
            self.abort()
            raise

    def _commit(self, meta: dict[str, Any] | None) -> Checkpoint:
        lane = self.lane
        t_commit = time.monotonic()
        files: dict[str, dict[str, Any]] = {}
        total = 0
        for p in sorted(x for x in self.path.rglob("*") if x.is_file()):
            rel = p.relative_to(self.path).as_posix()
            if rel == MANIFEST:
                raise CheckpointError(f"{MANIFEST} is pawtrace's: name the file something else")
            _fsync_file(p)
            n = p.stat().st_size
            files[rel] = {"bytes": n, "sha256": _sha256(p)}
            total += n
        for d in sorted({x.parent for x in self.path.rglob("*")} | {self.path}, key=lambda x: -len(x.parts)):
            _fsync_dir(d)
        seq = lane._next_seq()
        cid = f"{seq:04d}-k{self.step}"
        manifest = {
            "format": FORMAT, "lane": lane.name, "id": cid, "seq": seq, "step": self.step,
            "created_at": _now(), "key": lane.key, "key_sha256": key_hash(lane.key),
            "meta": dict(meta or {}), "files": files, "bytes": total,
            # save_s: opened to committed, whatever the caller did in between (a stepped model
            # that saves at the end of its next step simulates that step here); commit_s: hashing and
            # fsyncing the panel's files, nearly all of our part (the manifest write and the rename
            # after it can't be timed in the manifest itself)
            "save_s": round(time.monotonic() - self.t0, 3), "commit_s": round(time.monotonic() - t_commit, 3),
            "session": lane.store.session, "pid": os.getpid(),
        }
        mpath = self.path / MANIFEST
        mpath.write_text(json.dumps(manifest, indent=1, sort_keys=True, default=str) + "\n")
        _fsync_file(mpath)
        _fsync_dir(self.path)
        final = lane.path / cid
        os.rename(self.path, final)
        _fsync_dir(lane.path)
        self.done = True
        ck = Checkpoint(lane.name, cid, seq, self.step, final, manifest)
        lane._saved(ck)
        return ck

    def abort(self) -> None:
        if not self.done:
            self.done = True
            shutil.rmtree(self.path, ignore_errors=True)

    def __enter__(self) -> Pending:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None and not self.done:
            self.commit()
        else:
            self.abort()


class Lane:
    """The checkpoints of one independent run (one process at a time holds it).

    ``every_s`` / ``every_steps`` / ``keep`` left as ``None`` take the store's policy; ``0`` turns
    that trigger off for this lane.
    """

    def __init__(self, store: Checkpoints, name: str, key: Any = None, *, every_s: float | None = None,
                 every_steps: int | None = None, keep: int | None = None):
        if not _LANE_RE.match(name):
            raise CheckpointError(f"lane name {name!r}: use letters, digits and . _ + = - (no slashes)")
        self.store = store
        self.name = name
        self.key = key
        self.every_s = store.every_s if every_s is None else (float(every_s) if every_s else None)
        self.every_steps = store.every_steps if every_steps is None else (int(every_steps) if every_steps else None)
        self.keep = store.keep if keep is None else int(keep)
        if self.keep < 1:
            raise CheckpointError("keep must be at least 1")
        self.path = store.root / name
        self.path.mkdir(parents=True, exist_ok=True)
        self._lockf = (self.path / ".lock").open("w")
        try:
            fcntl.flock(self._lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lockf.close()
            raise CheckpointError(f"lane {self.path} is open in another process (a run still going?)") from None
        for stale in self.path.glob(".staging-*"):   # a save whose writer died: never committed
            shutil.rmtree(stale, ignore_errors=True)
        self._last_t = time.monotonic()
        self._last_step: int | None = None
        self.saved: list[Checkpoint] = []
        self.resumed_from: Checkpoint | None = None
        if store.fresh:   # start over: drop what earlier sessions saved (this session's own stay)
            old = [ck for ck in self.checkpoints() if ck.manifest.get("session") != store.session]
            for ck in old:
                shutil.rmtree(ck.path, ignore_errors=True)
            if old:
                store._event("clear", self.name, dropped=[ck.id for ck in old], why="fresh")

    # -- reading
    def checkpoints(self) -> list[Checkpoint]:
        """Committed checkpoints, oldest first (manifest read, files not checked)."""
        out = []
        for d in self.path.iterdir():
            m = _CKPT_RE.match(d.name)
            if not m or not d.is_dir():
                continue
            try:
                man = json.loads((d / MANIFEST).read_text())
            except (OSError, ValueError):
                continue
            if man.get("format") != FORMAT or man.get("id") != d.name:
                continue
            out.append(Checkpoint(self.name, d.name, int(m.group(1)), int(man["step"]), d, man))
        return sorted(out, key=lambda c: c.seq)

    def verify(self, ck: Checkpoint) -> list[str]:
        """What's wrong with a checkpoint's files ([] when every file matches the manifest)."""
        bad = []
        for rel, info in (ck.manifest.get("files") or {}).items():
            p = ck.path / rel
            if not p.is_file():
                bad.append(f"{rel}: missing")
            elif p.stat().st_size != info.get("bytes"):
                bad.append(f"{rel}: {p.stat().st_size} bytes, manifest says {info.get('bytes')}")
            elif self.store.verify and _sha256(p) != info.get("sha256"):
                bad.append(f"{rel}: sha256 differs from the manifest")
        return bad

    def latest(self) -> Checkpoint | None:
        """The newest intact checkpoint, or None. Raises ``KeyMismatch`` if it was made for another key."""
        for ck in reversed(self.checkpoints()):
            if self.store.fresh and ck.manifest.get("session") != self.store.session:
                continue
            problems = self.verify(ck)
            if problems:
                self.store._event("skip", self.name, id=ck.id, step=ck.step, problems=problems[:5])
                continue
            if ck.manifest.get("key_sha256") != key_hash(self.key):
                raise KeyMismatch(
                    f"lane {self.name}: the newest checkpoint ({ck.id}, step {ck.step}, {ck.created_at}) was made "
                    f"for another key, so it can't be resumed:\n  then: {json.dumps(ck.key, sort_keys=True, default=str)[:400]}"
                    f"\n  now:  {json.dumps(self.key, sort_keys=True, default=str)[:400]}\n"
                    "Start over (fresh: `pawtrace run --fresh`, or the run's own option), or restore what changed.")
            return ck
        return None

    # -- writing
    def due(self, step: int) -> bool:
        """Is a checkpoint due after ``step``? (``every_steps`` since the last one, or ``every_s`` of wall time.)"""
        last = -1 if self._last_step is None else self._last_step
        if self.every_steps and step - last >= self.every_steps:
            return True
        return bool(self.every_s) and time.monotonic() - self._last_t >= self.every_s

    def begin(self, step: int) -> Pending:
        """Start a checkpoint after ``step``: write files into ``.path``, then ``commit()`` (or ``abort()``)."""
        return Pending(self, step)

    @contextlib.contextmanager
    def save(self, step: int, meta: dict[str, Any] | None = None) -> Iterator[Path]:
        """``with lane.save(step) as folder:`` write the files; committed on a clean exit, dropped on an error."""
        p = self.begin(step)
        try:
            yield p.path
        except BaseException:
            p.abort()
            raise
        p.commit(meta)

    def resumed(self, ck: Checkpoint) -> None:
        """Record that this run continues from ``ck`` (call it once the state is loaded)."""
        self.resumed_from = ck
        self._last_step = ck.step
        self._last_t = time.monotonic()
        self.store._event("resume", self.name, id=ck.id, step=ck.step, made_at=ck.created_at,
                          made_by=ck.manifest.get("session"), key_sha256=ck.manifest.get("key_sha256"))

    def finish(self, keep_files: bool | None = None) -> None:
        """The run is complete: delete its checkpoints (unless ``keep_files``, by default the
        store's ``keep_finished``) and release the lane."""
        if keep_files is None:
            keep_files = self.store.keep_finished
        if not keep_files:
            for ck in self.checkpoints():
                shutil.rmtree(ck.path, ignore_errors=True)
        self.store._event("finish", self.name, saved=len(self.saved), kept=keep_files)
        if not keep_files:   # unlink the lock while still holding it, so no one locks a file on its way out
            with contextlib.suppress(OSError):
                (self.path / ".lock").unlink()
        self.close()
        if not keep_files:
            with contextlib.suppress(OSError):
                self.path.rmdir()

    def clear(self) -> None:
        """Delete every checkpoint of this lane (a fresh start)."""
        gone = [ck.id for ck in self.checkpoints()]
        for ck in self.checkpoints():
            shutil.rmtree(ck.path, ignore_errors=True)
        if gone:
            self.store._event("clear", self.name, removed=gone)

    def close(self) -> None:
        if not self._lockf.closed:
            fcntl.flock(self._lockf, fcntl.LOCK_UN)
            self._lockf.close()

    def __enter__(self) -> Lane:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- internals
    def _next_seq(self) -> int:
        cks = self.checkpoints()
        return (cks[-1].seq + 1) if cks else 1

    def _saved(self, ck: Checkpoint) -> None:
        self.saved.append(ck)
        self._last_step = ck.step
        self._last_t = time.monotonic()
        self.store._event("save", self.name, id=ck.id, step=ck.step, bytes=ck.manifest["bytes"],
                          save_s=ck.manifest["save_s"], commit_s=ck.manifest.get("commit_s"))
        for old in self.checkpoints()[:-self.keep]:
            shutil.rmtree(old.path, ignore_errors=True)


class Checkpoints:
    """A folder of lanes. ``fresh`` ignores and deletes saved checkpoints as lanes open.

    Policy defaults for its lanes: a checkpoint every ``every_s`` seconds of wall time (default
    600) and/or every ``every_steps`` steps; keep the newest ``keep`` (default 3). ``verify``
    checks every file's sha256 before resuming (sizes are always checked).
    """

    def __init__(self, root: str | Path, *, keep: int = DEFAULT_KEEP, every_s: float | None = DEFAULT_EVERY_S,
                 every_steps: int | None = None, fresh: bool = False, verify: bool = True,
                 session: str | None = None, keep_finished: bool | None = None):
        self.root = Path(root)
        self.keep_finished = (os.environ.get(ENV_KEEP) == "1") if keep_finished is None else bool(keep_finished)
        self.keep = int(keep)
        self.every_s = float(every_s) if every_s else None
        self.every_steps = int(every_steps) if every_steps else None
        self.fresh = bool(fresh)
        self.verify = bool(verify)
        self.session = session or os.environ.get(ENV_SESSION) or uuid.uuid4().hex[:12]
        self.root.mkdir(parents=True, exist_ok=True)

    def lane(self, name: str, key: Any = None, **policy: Any) -> Lane:
        return Lane(self, name, key, **policy)

    def lanes(self) -> list[str]:
        return sorted(d.name for d in self.root.iterdir() if d.is_dir() and _LANE_RE.match(d.name))

    def events(self, session: str | None = None) -> list[dict[str, Any]]:
        """Journal events, oldest first (only ``session``'s when given)."""
        p = self.root / JOURNAL
        if not p.exists():
            return []
        out = []
        for line in p.read_text().splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue   # a line cut short by a kill
            if session is None or ev.get("session") == session:
                out.append(ev)
        return out

    def has_checkpoints(self) -> bool:
        return any(_CKPT_RE.match(c.name) for lane in self.lanes() for c in (self.root / lane).iterdir())

    def clear(self) -> None:
        """Delete every lane's checkpoints (the journal stays)."""
        for name in self.lanes():
            for d in (self.root / name).iterdir():
                if _CKPT_RE.match(d.name) or d.name.startswith(".staging-"):
                    shutil.rmtree(d, ignore_errors=True)
        self._event("clear", None)

    def _event(self, event: str, lane: str | None, **fields: Any) -> None:
        rec = {"at": _now(), "event": event, "lane": lane, "session": self.session, "pid": os.getpid(), **fields}
        line = json.dumps(rec, sort_keys=True, default=str) + "\n"
        # O_APPEND: lines from processes writing side by side don't interleave
        fd = os.open(self.root / JOURNAL, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)


def for_run(default_root: str | Path | None = None, **policy: Any) -> Checkpoints | None:
    """The store of the run in progress: ``PAWTRACE_CHECKPOINTS`` when set (``pawtrace run``,
    ``pawtrace resume-check``), else one at ``default_root``, else None (no checkpoints).
    ``PAWTRACE_CHECKPOINTS_FRESH=1`` starts over either way."""
    root = os.environ.get(ENV_DIR) or default_root
    if not root:
        return None
    fresh = policy.pop("fresh", False) or os.environ.get(ENV_FRESH) == "1"
    return Checkpoints(root, fresh=fresh, **policy)


def provenance(store: Checkpoints, session: str) -> dict[str, Any]:
    """What a run record keeps: the checkpoints this session saved and resumed from, by lane."""
    resumed, saved, finished = [], {}, []
    for ev in store.events(session):
        if ev["event"] == "resume":
            resumed.append({k: ev.get(k) for k in ("lane", "id", "step", "made_at", "made_by", "key_sha256")})
        elif ev["event"] == "save":
            s = saved.setdefault(ev["lane"], {"count": 0, "bytes_last": None, "save_s_max": 0.0, "commit_s_max": 0.0,
                                                 "last": None})
            s["count"] += 1
            s["bytes_last"] = ev.get("bytes")
            s["save_s_max"] = max(s["save_s_max"], float(ev.get("save_s") or 0.0))
            s["commit_s_max"] = max(s["commit_s_max"], float(ev.get("commit_s") or 0.0))
            s["last"] = {"id": ev.get("id"), "step": ev.get("step")}
        elif ev["event"] == "finish":
            finished.append(ev["lane"])
    return {"session": session, "resumed": resumed, "saved": saved, "finished": finished}


class StaleCheckpoints(CheckpointError):
    """Saved checkpoints were made by other code than the one running now, or by code nobody recorded."""


@dataclass
class RunScope:
    """One ``pawtrace run`` seed's checkpoint store, while its panel runs."""

    root: Path
    session: str
    fresh: bool
    stale: dict[str, Any] | None

    def provenance(self) -> dict[str, Any] | None:
        """The run record's ``checkpoints`` block, or None when the panel never checkpointed."""
        store = Checkpoints(self.root, session=self.session)
        prov = provenance(store, self.session)
        if not (prov["resumed"] or prov["saved"] or prov["finished"]):
            return None
        out: dict[str, Any] = {"dir": str(self.root), **prov}
        if self.fresh:
            out["fresh"] = True
        if self.stale and prov["resumed"]:
            out["stale_resume"] = self.stale
        return out


# What counts as source: files a panel's result can come from. Data, configs and compiled files don't
# (a lane's key can name those), so a big data folder is only listed, never read.
SOURCE_SUFFIXES = frozenset((
    ".py .pyx .pxd .pxi .c .cc .cpp .cxx .h .hh .hpp .hxx .cu .cl .f .for .f90 .f95 .f03 .inc .m .jl .r .rs "
    ".lua .sh .mod .hoc .ode .nml .g .stan").split())
_ENV_DIRS = frozenset({"__pycache__", "node_modules", "site-packages"})
_BUILT_DIRS = frozenset({"x86_64", "arm64", "aarch64"})  # compiled mechanisms; left out unless it's a Python package


def source_files(dirs: Iterable[str | Path], base: str | Path, skip: Iterable[str | Path] = ()) -> dict[str, str]:
    """``{file: sha256}`` of the source files under ``dirs``, whatever git knows about them: files it doesn't
    track or ignores change a result too. Named relative to ``base`` where they're under it. Hidden folders,
    environments, compiled-mechanism folders and ``skip`` are left out; linked folders are followed, each once."""
    base = Path(base).resolve()
    skipped = {Path(p).resolve() for p in skip}
    seen: set[Path] = set()
    out: dict[str, str] = {}
    for top in dirs:
        for d, subs, files in os.walk(Path(top).resolve(), followlinks=True):
            real = Path(d).resolve()
            if real in seen or real in skipped or "pyvenv.cfg" in files:
                subs[:] = []
                continue
            seen.add(real)
            subs[:] = sorted(x for x in subs if not x.startswith(".") and x not in _ENV_DIRS
                             and (x not in _BUILT_DIRS or (real / x / "__init__.py").is_file()))
            for f in files:
                p = real / f
                if f.startswith(".") or p.suffix.lower() not in SOURCE_SUFFIXES:
                    continue
                name = p.relative_to(base).as_posix() if p.is_relative_to(base) else str(p)
                try:
                    out[name] = _sha256(p)
                except OSError:  # a dangling link, or gone while we looked
                    continue
    return dict(sorted(out.items()))


def _code_key(code: dict[str, Any]) -> dict[str, Any]:
    return {top: (g.get("commit"), g.get("diff_sha256")) for top, g in (code.get("repos") or {}).items()}


def _same_code(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return not b.get("changed_since_start") and _code_key(a) == _code_key(b) and a.get("sources") == b.get("sources")


def _changed_sources(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    x, y = a.get("sources") or {}, b.get("sources") or {}
    return [f"{f} " + ("added" if f not in x else "removed" if f not in y else "changed")
            for f in sorted({*x, *y}) if x.get(f) != y.get(f)]


def _code_diff(a: dict[str, Any], b: dict[str, Any]) -> str:
    ka, kb = _code_key(a), _code_key(b)
    out = []
    for top in sorted(set(ka) | set(kb)):
        x, y = ka.get(top), kb.get(top)
        if x == y:
            continue
        def fmt(v):
            if v is None:
                return "absent"
            return f"{(v[0] or 'no commit')[:12]}{' + uncommitted ' + v[1][:8] if v[1] else ''}"
        out.append(f"{top}: {fmt(x)} then, {fmt(y)} now")
    files = _changed_sources(a, b)
    out += files[:5] + ([f"{len(files) - 5} more files"] if len(files) > 5 else [])
    return "; ".join(out) or "unknown"


def _code_summary(code: dict[str, Any]) -> dict[str, Any]:
    """``code`` for a run record: one hash over the source files instead of the list."""
    if code.get("sources") is None:
        return code
    return {**code, "sources": {"files": len(code["sources"]), "sha256": key_hash(code["sources"])}}


def since_start(start: dict[str, Any], now: dict[str, Any]) -> dict[str, Any]:
    """``now``, marked with what changed since ``start`` when a command runs several seeds: modules already
    imported stay the old ones, entry files and child processes are the new ones."""
    if _same_code(start, now):
        return now
    return {**now, "changed_since_start": _changed_sources(start, now) or ["the repo's commit or uncommitted changes"]}


@contextlib.contextmanager
def run_scope(root: str | Path, *, code: dict[str, Any], fresh: bool = False, allow_stale: bool = False,
              keep: bool = False, info: dict[str, Any] | None = None) -> Iterator[RunScope]:
    """Point ``for_run()`` (and child processes, through the environment) at ``root`` while a
    panel runs, holding ``root/run.lock`` so one run at a time uses it.

    ``code`` is the state of the repos the panel's code comes from (``{"repos": {top: git
    state}, "sources": {file: sha256}}``, the second from :func:`source_files`). Saved checkpoints
    made with other code, or with no record of their source files, raise ``StaleCheckpoints`` unless
    ``fresh`` (deleted) or ``allow_stale`` (resumed, and the record says so). ``run.json`` keeps
    the code the checkpoints were first made with until the store is emptied, so a stale
    resume stays stale on later runs."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    lockf = (root / "run.lock").open("a+")
    try:
        fcntl.flock(lockf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lockf.close()
        raise CheckpointError(f"another run is using the checkpoints in {root} (same panel, config and seed)") from None
    try:
        yield from _run_scope(root, code, fresh, allow_stale, keep, info)
    finally:
        lockf.close()


def _run_scope(root: Path, code: dict[str, Any], fresh: bool, allow_stale: bool, keep: bool,
               info: dict[str, Any] | None) -> Iterator[RunScope]:
    session = uuid.uuid4().hex[:12]
    store = Checkpoints(root, session=session)
    run_file = root / "run.json"
    stale = None
    origin = code
    if fresh:
        store.clear()
    elif store.has_checkpoints():
        try:
            origin = json.loads(run_file.read_text()).get("code") or {}
        except (OSError, ValueError, AttributeError):   # no word on what code saved them
            origin = {}
        ways = "Pass --fresh to start over, or --resume-stale to resume anyway (the run record notes it)."
        if code.get("changed_since_start"):
            stale = {"checkpoints_from": _code_summary(origin), "now": _code_summary(code), "unknown": "which version runs"}
            why = (f"the code changed while this command was running ({', '.join(code['changed_since_start'][:5])}), so this seed "
                   f"could mix two versions if it resumed the checkpoints in {root}. Run the command again to compare them with "
                   f"the code as it is now. {ways}")
        elif origin.get("changed_since_start"):
            stale = {"checkpoints_from": _code_summary(origin), "now": _code_summary(code), "unknown": "which version saved them"}
            why = (f"the code changed while the command that saved the checkpoints in {root} was running "
                   f"({', '.join(origin['changed_since_start'][:5])}), so which version they're from is unknown. {ways}")
        elif origin.get("sources") is None:
            stale = {"checkpoints_from": origin, "now": _code_summary(code), "unknown": "source files"}
            why = (f"checkpoints in {root} don't say which source files saved them (made before pawtrace recorded "
                   "that, or their run.json is gone), so whether the code changed since is unknown")
            if known := _code_key(origin):
                why += "; git " + (f"says it did ({_code_diff({**origin, 'sources': None}, {**code, 'sources': None})})"
                                   if known != _code_key(code) else "shows no other commit or tracked change")
            why += f". {ways}"
        elif not _same_code(origin, code):
            stale = {"checkpoints_from": _code_summary(origin), "now": _code_summary(code)}
            if files := _changed_sources(origin, code):
                stale["changed_files"] = files[:50]
            why = f"checkpoints in {root} were saved with other code ({_code_diff(origin, code)}). {ways}"
        if stale and not allow_stale:
            raise StaleCheckpoints(why)
    write_json(run_file, {**(info or {}), "code": origin, "code_now": code, "session": session, "started_at": _now()})
    names = (ENV_DIR, ENV_FRESH, ENV_SESSION, ENV_KEEP)
    saved_env = {k: os.environ.get(k) for k in names}
    os.environ[ENV_DIR] = str(root)
    os.environ[ENV_SESSION] = session
    if fresh:   # the store is empty now; the panel still sees fresh (its own leftovers go too)
        os.environ[ENV_FRESH] = "1"
    else:
        os.environ.pop(ENV_FRESH, None)
    if keep:    # finished lanes keep their files too, not just the run folder
        os.environ[ENV_KEEP] = "1"
    else:
        os.environ.pop(ENV_KEEP, None)
    try:
        yield RunScope(root, session, fresh, stale)
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
