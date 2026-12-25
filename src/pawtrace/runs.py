"""Run records: one JSON per run under ``runs/<paper>/<panel>/`` (gitignored).

A record holds what came back from the panel contract plus everything needed to
say what produced it::

    {"id", "panel", "source": "run" | "import", "seed", "config_name", "config",
     "config_hash", "git": {"commit", "dirty", "diff_sha256"}, "created_at",
     "imported_from"?, "extraction"?, "wiring_only"?, "role"?, "label"?, "verdict"?, "checkpoints"?, "resumed"?,
     "stage"?, "stage_base"?, "data": PanelData JSON,
     "checks": [{"at", "gates_hash", "gate_rules", "references": {name: hash}, "report"}]}

``role: sensitivity`` (with a ``label``, e.g. "input at half strength") marks a record that is a
labelled sensitivity reading, not the panel's result: status, the app's verdicts and stage scores
(the headline) skip it, ``stage report`` lists it beside the headline, and its gates are only those
whose series it holds (it may cover part of the panel, one scenario say). Records without a role
are the headline's. An import's ``config_name`` is the run config it stands for (``pawtrace import
--config``); stage scores match on it, and imports without one (from before ``--config``) count as
the scored config only until the panel has a named import.

``wiring_only`` marks a run of a config listed in the panel's ``run.wiring_only``: it checks the
plumbing, and its gate verdict means nothing (status, seed-stats and final runs skip it).

``stage`` / ``stage_base`` say which replication stage the paper was in on this branch when the
run was recorded (paper-only, similar-work, code, authors; :mod:`pawtrace.replication`); absent for a paper
that isn't staged.

Run ids are ``<commit12>-<confighash8>-s<seed>`` (``w`` after the seed for a wiring check, so
it never shares a record with a real run of the same config; ``+d<diff8>`` when the tree was
dirty), so the same code + config + seed maps to the same record. Imported
artifacts are keyed by the artifact's content hash instead (``imp-<sha12>``).
Records are evidence, not backups: re-checking appends to ``checks`` rather than
copying the file. ``checks`` only ever holds checks of the ``data`` beside them: when a rerun gives other
data, the old ones move to ``past_checks`` (``[{"created_at", "data_hash", "checks"}]``), which nothing
reads as a verdict.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import threading
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .data import PanelData
from . import yamlio
from .gates import GATE_RULES, GateReport
from .headline import data_hash
from .project import folder_lock, git_top


WIRING_VERDICT = "not meaningful: a wiring check (run.wiring_only)"
ROLES = ("sensitivity",)  # record roles; no role = the panel's result (the headline)


def is_sensitivity(rec: dict[str, Any]) -> bool:
    return rec.get("role") == "sensitivity"


def headline_records(records: list[dict[str, Any]], wiring: Any = ()) -> list[dict[str, Any]]:
    """Records that may stand for the panel's result: not wiring checks, not sensitivity readings."""
    return [r for r in meaningful(records, wiring) if not is_sensitivity(r)]


def is_wiring(rec: dict[str, Any], wiring: Any = ()) -> bool:
    """A wiring check: flagged when it ran, or run with a config the panel now lists in run.wiring_only."""
    return bool(rec.get("wiring_only")) or (rec.get("source") == "run" and rec.get("config_name") in set(wiring or ()))


def meaningful(records: list[dict[str, Any]], wiring: Any = ()) -> list[dict[str, Any]]:
    """Records whose verdicts count: not wiring checks."""
    return [r for r in records if not is_wiring(r, wiring)]


def wiring_names(project: Any, panel_id: str) -> list[str]:
    """``run.wiring_only`` of a panel, read straight from its YAML ([] when it can't be read)."""
    try:
        cfg = yamlio.safe_load(project.panel_path(panel_id).read_text()) or {}
        raw = (cfg.get("run") or {}).get("wiring_only") or []
    except Exception:  # noqa: BLE001 - a broken panel shows elsewhere
        return []
    return [str(x) for x in (raw if isinstance(raw, list) else [raw])]


def config_hash(config: Any) -> str:
    blob = json.dumps(config, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:8]


# Config keys that say how a run is carried out, not what it computes: two configs that differ only
# here give the same result. A panel names more of its own under ``run.neutral_keys``.
NEUTRAL_KEYS = ("workers",)


def _plain(config: Any) -> dict[str, Any]:
    """A config as it reads back from a run record."""
    return json.loads(json.dumps(config or {}, default=str))


def result_hash(config: Any, neutral: Iterable[str] = NEUTRAL_KEYS) -> str:
    """:func:`config_hash` of the settings that can change a result (top-level ``neutral`` keys left out),
    the same for a config read from YAML and for its copy in a run record."""
    skip = set(neutral)
    return config_hash({k: v for k, v in _plain(config).items() if k not in skip})


def config_changed(rec: dict[str, Any], config: Any, neutral: Iterable[str] = NEUTRAL_KEYS) -> str | None:
    """Why a record doesn't stand for ``config`` as it is now (None: it does).

    A record that only holds *more* keys than ``config`` doesn't stand for it either. Up to dec 2026 a panel
    function that filled defaults into its config changed the record too, so such keys can be harmless; but
    ``run --set gain=9``, or a setting deleted from the panel since, leaves the same trace, and nothing in a
    record tells them apart. The reason says how to settle it: write the keys into the panel's config."""
    if rec.get("config_hash") and rec["config_hash"] == config_hash(config):
        return None
    ran = rec.get("config")
    if not isinstance(ran, dict):
        return f"its config hash is {rec.get('config_hash') or 'not recorded'}, the config's is now {config_hash(config)}"
    if result_hash(ran, neutral) == result_hash(config, neutral):
        return None
    want = _plain(config)
    diff = [f"{k}: {_short(ran, k)} (now {_short(want, k)})" for k in sorted({*ran, *want} - set(neutral))
            if k not in ran or k not in want or config_hash(ran[k]) != config_hash(want[k])]
    extra = [k for k in sorted(set(ran) - set(want) - set(neutral))]
    way = "" if len(extra) != len(diff) else \
        f"; if the panel's own code filled {'it' if len(extra) == 1 else 'them'} in, add {'it' if len(extra) == 1 else 'them'} to the config and the run counts"
    return "it ran with " + ", ".join(diff) + way


def _short(config: dict[str, Any], key: str) -> str:
    text = json.dumps(config[key], default=str) if key in config else "not set"
    return text if len(text) <= 40 else text[:39] + "…"


def git_state(cwd: Path) -> dict[str, Any]:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout

    if git_top(cwd) is None:  # outside git, or in a repo that ignores the project: no commit covers it
        return {"commit": None, "dirty": None}
    try:
        commit = git("rev-parse", "HEAD").strip()
        diff = git("diff", "HEAD")
        dirty = bool(diff.strip()) or bool(git("status", "--porcelain", "--untracked-files=no").strip())
    except (subprocess.CalledProcessError, FileNotFoundError):
        return {"commit": None, "dirty": None}
    out: dict[str, Any] = {"commit": commit, "dirty": dirty}
    if dirty:
        out["diff_sha256"] = hashlib.sha256(diff.encode()).hexdigest()
    return out


def run_id(git: dict[str, Any], cfg_hash: str, seed: int, *, wiring: bool = False) -> str:
    commit = (git.get("commit") or "nogit")[:12]
    rid = f"{commit}-{cfg_hash}-s{seed}" + ("w" if wiring else "")
    if git.get("dirty"):
        rid += f"+d{(git.get('diff_sha256') or '')[:8]}"
    return rid


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# Run records without their ``data``, per panel folder and file, while the file is unchanged:
# folder -> {file: ((mtime_ns, size, inode), header)}. Records are big (the panel's data) and a panel can
# have hundreds, so reading every one to find the latest verdict made each overview take seconds; a record
# that changes on disk is read again, and a folder's entry holds only the files there at its last read.
_HEADERS: dict[Path, dict[Path, tuple[tuple[int, int, int], dict[str, Any]]]] = {}
_HEADERS_LOCK = threading.Lock()


# A folder with this many records to read at once keeps its headers on disk too (HEADERS_DIR), so the next
# process (a restarted server, a CLI call) doesn't parse gigabytes of data again to list verdicts.
HEADERS_ON_DISK = 50


def cache_dir() -> Path:
    """Where rebuildable caches go: ``$PAWTRACE_CACHE_DIR``, else ``$XDG_CACHE_HOME/pawtrace``. Safe to delete."""
    env = os.environ.get("PAWTRACE_CACHE_DIR")
    return Path(env) if env else Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "pawtrace"


def _headers_file(folder: Path) -> Path:
    return cache_dir() / "headers" / f"{hashlib.sha256(str(folder.resolve()).encode()).hexdigest()[:24]}.json"


def _read_headers(folder: Path) -> dict[Path, tuple[tuple[int, int, int], dict[str, Any]]]:
    try:
        raw = json.loads(_headers_file(folder).read_text())
        return {folder / name: (tuple(key), head) for name, (key, head) in raw.items()}
    except (OSError, ValueError, TypeError, AttributeError):  # none yet, or not ours: read the records
        return {}


def _write_headers(folder: Path, seen: dict[Path, tuple[tuple[int, int, int], dict[str, Any]]]) -> None:
    f = _headers_file(folder)
    try:
        f.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=f.parent, suffix=".tmp")  # mode 0600
        with os.fdopen(fd, "w") as fh:
            json.dump({p.name: v for p, v in seen.items()}, fh)
        os.replace(tmp, f)
    except OSError:  # a read-only home: the cache only saves time
        pass


def forget_headers(root: Path) -> None:
    """Drop what's kept about record folders under ``root``: for a throwaway copy that's going away."""
    root = Path(root).resolve()
    with _HEADERS_LOCK:
        gone = [d for d in _HEADERS if d.resolve().is_relative_to(root)]
        for d in gone:
            del _HEADERS[d]
    for d in gone:
        _headers_file(d).unlink(missing_ok=True)


class _Record(dict):
    """A record whose ``data`` is read from its file the first time it's asked for (``rec["data"]``)."""

    path: Path

    def __missing__(self, key: str) -> Any:
        if key != "data":
            raise KeyError(key)
        self["data"] = json.loads(self.path.read_text())["data"]
        return self["data"]


class RunStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def dir_for(self, panel_id: str) -> Path:
        return self.root / panel_id

    def path(self, panel_id: str, rid: str) -> Path:
        return self.dir_for(panel_id) / f"{rid}.json"

    def save(self, rec: dict[str, Any]) -> Path:
        p = self.path(rec["panel"], rec["id"])
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(rec, indent=1) + "\n")
        tmp.replace(p)
        return p

    def load(self, panel_id: str, rid: str) -> dict[str, Any]:
        p = self.path(panel_id, rid)
        if not p.exists():
            hits = [q for q in self.dir_for(panel_id).glob(f"{rid}*.json")]
            if len(hits) != 1:
                raise FileNotFoundError(f"no single run {rid!r} for {panel_id} ({len(hits)} matches)")
            p = hits[0]
        return json.loads(p.read_text())

    def list(self, panel_id: str) -> list[dict[str, Any]]:
        d = self.dir_for(panel_id)
        if not d.is_dir():
            return []
        recs = [json.loads(p.read_text()) for p in d.glob("*.json")]
        return sorted(recs, key=lambda r: (r.get("created_at") or "", r["id"]))

    def headers(self, panel_id: str) -> list[dict[str, Any]]:
        """:meth:`list` without each record's ``data``: what verdicts and counts need. Each file is
        parsed once and reused while its mtime, size and inode stay the same. Treat them as read-only."""
        d = self.dir_for(panel_id)
        if not d.is_dir():
            return []
        with _HEADERS_LOCK:
            old = _HEADERS.get(d)
        files = list(d.glob("*.json"))
        if old is None:
            old = _read_headers(d) if len(files) >= HEADERS_ON_DISK else {}
        fresh = 0
        seen: dict[Path, tuple[tuple[int, int, int], dict[str, Any]]] = {}
        for p in files:
            try:
                st = p.stat()
            except OSError:  # removed while we looked
                continue
            key = (st.st_mtime_ns, st.st_size, st.st_ino)
            hit = old.get(p)
            if hit is None or hit[0] != key:
                hit = (key, {k: v for k, v in json.loads(p.read_text()).items() if k != "data"})
                fresh += 1
            seen[p] = hit
        with _HEADERS_LOCK:
            _HEADERS[d] = seen
        if fresh >= HEADERS_ON_DISK:
            _write_headers(d, seen)
        return sorted((h for _, h in seen.values()), key=lambda r: (r.get("created_at") or "", r["id"]))

    def lazy(self, panel_id: str) -> list[dict[str, Any]]:
        """:meth:`list`, with each record's ``data`` read only when ``rec["data"]`` is asked for: for
        picking a few records out of hundreds. Copies, so they're safe to change."""
        out = []
        for h in self.headers(panel_id):
            r = _Record(h)
            r.path = self.path(panel_id, h["id"])
            out.append(r)
        return out

    def latest(self, panel_id: str) -> dict[str, Any] | None:
        recs = self.list(panel_id)
        return recs[-1] if recs else None

    # -- record builders ---------------------------------------------------
    def record_run(
        self,
        panel_id: str,
        data: PanelData,
        *,
        seed: int,
        config_name: str | None,
        config: dict[str, Any],
        git: dict[str, Any],
        elapsed_s: float | None = None,
        extraction: str | None = None,
        wiring_only: bool = False,
        checkpoints: dict[str, Any] | None = None,
        stage: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ch = config_hash(config)
        rec = {
            "id": run_id(git, ch, seed, wiring=wiring_only),
            "panel": panel_id,
            "source": "run",
            "seed": seed,
            "config_name": config_name,
            "config": config,
            "config_hash": ch,
            "git": git,
            "created_at": now(),
            "elapsed_s": elapsed_s,
            "data": json.loads(json.dumps(data.to_json())),  # as it reads back, so its hash is the saved one's
            "checks": [],
        }
        if extraction:   # the paper extraction (source/manifest.json) in place when this ran
            rec["extraction"] = extraction
        if checkpoints:  # pawtrace.checkpoint: what the panel saved, and where it resumed from
            rec["checkpoints"] = checkpoints
            rec["resumed"] = bool(checkpoints.get("resumed"))
        if wiring_only:  # run.wiring_only: a wiring check; its gate verdict means nothing
            rec["wiring_only"] = True
            rec["verdict"] = WIRING_VERDICT
        if stage:  # the replication stage the paper was in on this branch (replication.py)
            rec.update(stage)
        with folder_lock(self.dir_for(panel_id)):
            self._save_rerun(rec)
        return rec

    def _save_rerun(self, rec: dict[str, Any]) -> None:
        prev = self.path(rec["panel"], rec["id"])
        if prev.exists():  # same commit + config + seed: count the rerun; old checks stay with the data they judged
            old = json.loads(prev.read_text())
            past = list(old.get("past_checks") or [])
            if data_hash(old) == data_hash(rec):
                rec["checks"] = old.get("checks") or []
            elif old.get("checks"):
                past.append({"created_at": old.get("created_at"), "data_hash": data_hash(old), "checks": old["checks"]})
            if past:
                rec["past_checks"] = past
            rec["reruns"] = int(old.get("reruns", 0)) + 1
            rec["first_created_at"] = old.get("first_created_at") or old.get("created_at")
        self.save(rec)

    def record_import(self, panel_id: str, data: PanelData, *, source: Path, info: dict[str, Any],
                      stage: dict[str, Any] | None = None, config_name: str | None = None,
                      role: str | None = None, label: str | None = None) -> dict[str, Any]:
        """Record an imported artifact. ``config_name``: the run config it stands for; ``role``
        / ``label``: a labelled sensitivity reading (not the headline). The same file twice gives
        the same record; importing it again as something else (another role, label or config) is
        refused rather than silently ignored."""
        if role is not None and role not in ROLES:
            raise ValueError(f"role {role!r}: one of {', '.join(ROLES)} (no role = the panel's result)")
        if role and not (label and str(label).strip()):
            raise ValueError(f"a {role} record needs a label (what it varies, e.g. 'input at half strength')")
        if label and not role:
            raise ValueError("--label goes with --role sensitivity")
        sha = hashlib.sha256(Path(source).read_bytes()).hexdigest()
        rid = f"imp-{sha[:12]}"
        with folder_lock(self.dir_for(panel_id)):   # two imports of one file at once: the second sees the first
            existing = self.path(panel_id, rid)
            if existing.exists():
                old = json.loads(existing.read_text())
                want = {"config_name": config_name, "role": role, "label": label}
                if info.get("seed") is not None:
                    want["seed"] = info["seed"]
                have = {k: old.get(k) for k in want}
                if want != have:
                    raise ValueError(f"{source} is already imported as {rid} with "
                                     + ", ".join(f"{k}={v!r}" for k, v in have.items())
                                     + "; one file is one record (remove the record first to re-import it differently)")
                return old
            config = info.get("config")
            rec = {
                "id": rid,
                "panel": panel_id,
                "source": "import",
                "imported_from": str(source),
                "imported_sha256": sha,
                "seed": info.get("seed"),
                "config_name": config_name,
                "config": config,
                "config_hash": config_hash(config) if config is not None else None,
                "git": {"commit": info.get("commit"), "dirty": None},
                "created_at": now(),
                "data": data.to_json(),
                "checks": [],
            }
            if role:
                rec["role"] = role
                rec["label"] = str(label).strip()
            if stage:
                rec.update(stage)
            self.save(rec)
            return rec

    def add_check(self, rec: dict[str, Any], report: GateReport) -> dict[str, Any]:
        """Add a check of ``rec``'s data to its record, beside any that others added since it was read. Refused
        when the record holds other data by now (rerun meanwhile): the check wasn't of that."""
        entry = {"at": now(), "gates_hash": report.gates_hash, "gate_rules": GATE_RULES,
                 "references": report.references, "report": report.to_json()}
        path = self.path(rec["panel"], rec["id"])
        with folder_lock(path.parent):
            saved = json.loads(path.read_text()) if path.exists() else rec
            if saved is not rec and data_hash(saved) != data_hash(rec):
                raise ValueError(f"{rec['panel']}: run {rec['id']} was rerun while it was being checked; check it again")
            saved["checks"] = [*(saved.get("checks") or []), entry]
            self.save(saved)
        rec["checks"] = saved["checks"]
        return rec


def last_report(rec: dict[str, Any]) -> dict[str, Any] | None:
    checks = rec.get("checks") or []
    return checks[-1]["report"] if checks else None
