"""Replication stages: how far the paper alone gets, then similar work, the authors' code, the authors.

A replication goes through stages, each scored on the same gates::

    paper-only   built from the paper (+ its open supplement) by someone who has never seen the authors' code
    similar-work + what papers and code by others say about the same gaps (cited papers, the
                 authors' other papers, related groups); never the paper's own code, or a copy or port of it
    code         + the authors' published code (where its license and the project's rules allow)
    authors      + answers from the authors, only for what the earlier stages couldn't settle

Not to be confused with the workflow stages of ``pawtrace tui`` (intake … audit): those say how
far the work has got; these say what information the work had.

Files, all under ``papers/<paper>/stages/`` and written by the tool (never by hand)::

    current.yaml                  # the stage this branch is working in, and the snapshot it builds on
      stage, base: <stage>/<name> | null, opened_at, opened_by?, late?: true, blind?: true, skipped?: [...], deferred?: [...], reason?, history: [...]
    <stage>--<name>.yaml          # a frozen snapshot (`pawtrace stage freeze`): committed and tagged
      paper, stage, name, base, late?: true, blind?: true, frozen_at, actor?, commit, tag, note?,
      items: {id: hash}, entries: {id: hash}, questions: {id: hash},
      item_info: {id: {status, stage?}}, entry_info: {id: {item, type, source, status, stage?, revises?, contradicts_paper?, hint?}},
      open_items: [...], panels: {panel: {gates_hash, configs: {name: hash},
                                          inputs: {references: {name: hash}, seeds, headline, default_config, neutral_keys, gate_rules}, run?, data_hash?, seed?, n_passed, n_required, pass?,
                                          headline?: mean, seeds?, seed_set?, seeds_passing?, spread?, missing_seeds?,
                                          sensitivity?: [{label, n_passed, n_required, pass, skipped, ...}]}},
      score: {gates_passed, gates_required, panels_passed, panels_run, panels, side_panels?, held_panels?, held_gates?}, hash
    exposures.yaml                # who read the authors' code, what, when (append-only)
    similar-work-exposures.yaml   # who read similar work for this paper, what, when (append-only)

**Frozen means immutable.** A snapshot records hashes of every spec item, ledger entry, author
question and panel gate config, the commit it was taken at, and a git tag on the commit that adds
it. Once a later stage opens on top of it (``current.yaml: base``), lint refuses any change to what
it froze: later stages add new items and entries (``stage: code``) that point back with
``revises: [<entry id>]``, and record where the code disagrees with the paper with
``contradicts_paper: "<what each says>"``. Gates can't change across stages, nor the
references they read, the seeds or how those combine, so the scores line
up: ``paper-only 12/20 → similar-work 14/20 → code 16/20 → authors 19/20``. Snapshots of the stage still open may
follow each other (a first pass, then a best effort); only earlier stages are locked.

**Similar work.** Every entry added in the ``similar-work`` stage carries a ``hint`` (link, license,
relation: ``same-model``, ``related-group`` or ``our-inference``; see :mod:`pawtrace.spec`) and
``revises`` what it changes. A paper with nothing to look up skips the stage with a reason. A paper
already past it (its code stage is frozen, say) has two ways left, told apart everywhere:

- a **blind pass**, ``similar-work (blind, from paper-only)``: opened as usual from the paper-only
  snapshot's tag on its own branch, by a context that has seen nothing later. What counts is what
  this context has read (this branch, this worktree, ``PAWTRACE_ACTOR``), not what other branches
  hold. It needs ``PAWTRACE_ACTOR`` and refuses an actor who opened, froze or read for a later
  stage. On that branch ``stage report`` stays shut, since it prints what the later stages found,
  and ``stage status`` and the app leave their scores out.
- a **late step**, ``similar-work (late, on top of code)``: ``stage open --stage similar-work
  --late`` builds on the newest snapshot and changes nothing in it. Its score says what similar
  work added on top of the code, not on top of the paper.

**The clean-room lock.** Opening the authors' code (``pawtrace code open``) or saying it was read
(``pawtrace code declare``) records an *exposure* in three places: ``exposures.yaml`` (tracked, so
every branch that grows from it carries it, and git history keeps it after a delete), a marker in
this worktree's git dir, and, when ``PAWTRACE_ACTOR`` is set, a marker for that actor in
pawtrace's state dir. While a paper's branch is in the ``paper-only`` stage, any of those makes
pawtrace refuse to record runs, check runs, freeze, lint clean or (with the hook from
``pawtrace guard --install``) commit that paper's files. ``code open`` itself refuses while the
branch is still in ``paper-only``: freeze it and open the ``code`` stage first.

Reading similar work for a paper (``pawtrace similar-work open`` / ``declare``) is its own kind of
exposure, kept in its own files: it locks that paper's ``paper-only`` stage the same way, says
nothing about the authors' code, and touches no other paper. The ``similar-work`` stage is itself
sealed from the authors' code (unless it's a late step on a code snapshot), so a context that has
read the code can't write it either.

What it can't see: code or similar work read some other way (a browser, a web fetch, a clone made by hand, a
colleague's summary) until someone declares it, and an agent that moves to a fresh worktree with
no ``PAWTRACE_ACTOR``. Those need the harness (a hook that refuses clones of the authors' URLs) or
people.
"""
from __future__ import annotations

import contextlib
import copy
import functools
import hashlib
import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .data import PanelData
from .panel import Panel, ReferenceMissing, rules_note
from .project import Project, folder_lock, git_top
from . import headline as hl
from . import yamlio
from .provenance import run_blockers, waiting_figures
from .runs import RunStore, config_changed, config_hash, is_sensitivity, meaningful, now, wiring_names
from .spec import Paper, hints, is_authors_code

PAPER_ONLY = "paper-only"
CODE = "code"
SIMILAR = "similar-work"
STAGE_ORDER = (PAPER_ONLY, SIMILAR, CODE, "authors")
STAGES_DIR = "stages"
CURRENT = "current.yaml"
EXPOSURES = "exposures.yaml"
SIMILAR_EXPOSURES = "similar-work-exposures.yaml"
TAG_PREFIX = "pawtrace"
_NAME = re.compile(r"^[a-z0-9][a-z0-9.-]*$")
_SNAP_FILE = re.compile(r"^(?P<stage>[a-z-]+)--(?P<name>[a-z0-9][a-z0-9.-]*)\.yaml$")
_Q_CORE = ("id", "question", "why", "items", "panels")   # what a question asked; answers may come in later stages
HEADER = "# {what}: written by `pawtrace {cmd}`; do not edit.\n"


@dataclass(frozen=True)
class Reading:
    """One kind of exposure. Each keeps its own files, so one is never mistaken for the other,
    also by a pawtrace that only knows the first."""

    what: str      # "this context has read <what>"
    title: str
    tracked: str   # under papers/<paper>/stages/
    marker: str    # in the worktree's git dir
    actors: str    # in state_dir()
    cmd: str


READINGS = {
    CODE: Reading("the authors' code", "authors'-code exposures", EXPOSURES,
                  "pawtrace-exposures.jsonl", "exposures.jsonl", "code open / code declare"),
    SIMILAR: Reading("similar work for this paper", "similar-work exposures", SIMILAR_EXPOSURES,
                     "pawtrace-similar-work.jsonl", "similar-work.jsonl", "similar-work open / similar-work declare"),
}


class StageError(ValueError):
    pass


class LockError(StageError):
    """A write into a stage from a context that has read what the stage is built without."""


# -- small helpers -------------------------------------------------------------


def _hash(obj: Any) -> str:
    blob = json.dumps(obj, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=60)
    if check and r.returncode != 0:
        raise StageError(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
    return r


def _load(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        obj = yamlio.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:   # conflict markers, say
        raise StageError(f"{path}: not readable as YAML: {str(exc).splitlines()[0]}") from exc
    if not isinstance(obj, dict):
        raise StageError(f"{path}: expected a mapping")
    return obj


def _write(path: Path, header: str, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(header + yaml.safe_dump(obj, sort_keys=False, allow_unicode=True))
    tmp.replace(path)


def stage_index(stage: str) -> int:
    if stage not in STAGE_ORDER:
        raise StageError(f"unknown stage {stage!r} (stages: {', '.join(STAGE_ORDER)})")
    return STAGE_ORDER.index(stage)


def stage_rank(rec: dict[str, Any]) -> float:
    """Where a snapshot or ``current.yaml`` sits in the order: its stage's place, or for a late step
    just after the stage it builds on."""
    if rec.get("late"):
        return stage_index(_base_stage(rec)) + 0.5
    return stage_index(str(rec.get("stage")))


def _base_stage(rec: dict[str, Any]) -> str:
    return str(rec.get("base") or "").partition("/")[0]


def _how(rec: dict[str, Any]) -> str:
    if rec.get("late"):
        return f" (late, on top of {_base_stage(rec)})"
    return f" (blind, from {_base_stage(rec)})" if rec.get("blind") else ""


def stage_label(rec: dict[str, Any]) -> str:
    """The stage as people see it: a late step or a blind pass says so."""
    return f"{rec.get('stage')}{_how(rec)}"


def snap_label(rec: dict[str, Any]) -> str:
    return snap_id(rec) + _how(rec)


def actor() -> str | None:
    """Who is working: ``$PAWTRACE_ACTOR`` (a harness sets it to its agent or thread id)."""
    return os.environ.get("PAWTRACE_ACTOR") or None


def state_dir() -> Path:
    """Machine-local state (actor exposure markers): ``$PAWTRACE_STATE_DIR``, else XDG state."""
    if os.environ.get("PAWTRACE_STATE_DIR"):
        return Path(os.environ["PAWTRACE_STATE_DIR"])
    base = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return Path(base) / "pawtrace"


def code_dir() -> Path:
    """Where ``pawtrace code open`` puts the authors' code: ``$PAWTRACE_CODE_DIR``, else XDG cache."""
    if os.environ.get("PAWTRACE_CODE_DIR"):
        return Path(os.environ["PAWTRACE_CODE_DIR"])
    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return Path(base) / "pawtrace" / "code"


def stages_dir(project: Project, paper: str) -> Path:
    return project.paper_dir(paper) / STAGES_DIR


def snap_id(rec: dict[str, Any]) -> str:
    return f"{rec.get('stage')}/{rec.get('name')}"


def snap_path(project: Project, paper: str, stage: str, name: str) -> Path:
    return stages_dir(project, paper) / f"{stage}--{name}.yaml"


def tag_name(paper: str, stage: str, name: str) -> str:
    return f"{TAG_PREFIX}/{paper}/{stage}/{name}"


def _rel(project: Project, path: Path) -> str | None:
    """``path`` relative to the top of the project's git work tree (None outside git)."""
    top = git_top(project.root)
    if top is None:
        return None
    try:
        return str(path.resolve().relative_to(top))
    except ValueError:
        return None


# -- reading stage files ---------------------------------------------------------


def current(project: Project, paper: str) -> dict[str, Any] | None:
    cur = _load(stages_dir(project, paper) / CURRENT)
    if cur is not None and cur.get("stage") not in STAGE_ORDER:
        raise StageError(f"{paper}: {STAGES_DIR}/{CURRENT} has stage {cur.get('stage')!r} (stages: {', '.join(STAGE_ORDER)})")
    return cur


def is_staged(project: Project, paper: str) -> bool:
    return (stages_dir(project, paper) / CURRENT).exists()


def snapshots(project: Project, paper: str) -> list[dict[str, Any]]:
    """Snapshot records in this working tree, oldest stage first, then by freeze time."""
    d = stages_dir(project, paper)
    out = []
    if d.is_dir():
        for f in d.iterdir():
            if _SNAP_FILE.match(f.name):
                rec = _load(f) or {}
                rec["_file"] = str(f)
                out.append(rec)
    return sorted(out, key=_order)


def _order(rec: dict[str, Any]) -> tuple[float, str]:
    try:
        rank = stage_rank(rec)
    except StageError:
        rank = 99
    return (rank, str(rec.get("frozen_at") or ""))


@functools.lru_cache(maxsize=256)
def _show(top: Path, sha: str, rel: str) -> str | None:
    """A file at an object id (so what's cached can't go stale)."""
    r = _git(top, "show", f"{sha}:{rel}", check=False)
    return r.stdout if r.returncode == 0 else None


def tagged_papers(project: Project) -> set[str]:
    """Papers with a frozen snapshot on any branch, in one git call."""
    top = git_top(project.root)
    if top is None:
        return set()
    r = _git(top, "for-each-ref", "--format=%(refname:strip=3)", f"refs/tags/{TAG_PREFIX}/", check=False)
    return {ln.partition("/")[0] for ln in r.stdout.splitlines()}


def tagged_snapshots(project: Project, paper: str) -> list[dict[str, Any]]:
    """Snapshot records reachable from tags (``pawtrace/<paper>/<stage>/<name>``): every branch's."""
    top = git_top(project.root)
    rel_dir = _rel(project, stages_dir(project, paper))
    if top is None or rel_dir is None:
        return []
    tags = _git(top, "for-each-ref", "--format=%(refname:strip=2) %(objectname)", f"refs/tags/{TAG_PREFIX}/{paper}/", check=False).stdout
    out = []
    for t, sha in (ln.split() for ln in tags.splitlines()):
        parts = t.split("/")
        if len(parts) != 4:
            continue
        _, _, stage, name = parts
        text = _show(top, sha, f"{rel_dir}/{stage}--{name}.yaml")
        if text is None:
            continue
        rec = yamlio.safe_load(text) or {}
        if isinstance(rec, dict):
            rec["_tag"] = t
            out.append(rec)
    return sorted(out, key=_order)


def all_snapshots(project: Project, paper: str) -> list[dict[str, Any]]:
    """This tree's snapshots plus every tagged one from other branches (deduplicated by id)."""
    seen: dict[str, dict[str, Any]] = {}
    for rec in snapshots(project, paper) + tagged_snapshots(project, paper):
        seen.setdefault(snap_id(rec), rec)
    return sorted(seen.values(), key=_order)


def record_hash(rec: dict[str, Any]) -> str:
    return _hash({k: v for k, v in rec.items() if k != "hash" and not k.startswith("_")})


def base_chain(project: Project, paper: str, base: str | None) -> list[dict[str, Any]]:
    """The snapshot ``base`` names and every snapshot it builds on, earliest first."""
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    while base:
        if base in seen:
            raise StageError(f"{paper}: snapshot {base} builds on itself")
        seen.add(base)
        stage, _, name = base.partition("/")
        rec = _load(snap_path(project, paper, stage, name)) if stage and name else None
        if rec is None:
            raise StageError(
                f"{paper}: base snapshot {base} isn't in this tree "
                f"(branch from its tag: git switch -c <branch> {tag_name(paper, stage, name)})"
            )
        chain.append(rec)
        base = rec.get("base")
    return list(reversed(chain))


# -- what a paper's files hold now -------------------------------------------------


def item_hashes(paper: Paper) -> dict[str, str]:
    return {str(i["id"]): _hash(i) for i in paper.items if i.get("id")}


def entry_hashes(paper: Paper) -> dict[str, str]:
    return {str(e["id"]): _hash(e) for e in paper.entries if e.get("id")}


def question_hashes(paper: Paper) -> dict[str, str]:
    return {str(q["id"]): _hash({k: q.get(k) for k in _Q_CORE}) for q in paper.questions if q.get("id")}


def _revises(e: dict[str, Any]) -> list[str]:
    r = e.get("revises") or []
    return [str(x) for x in (r if isinstance(r, list) else [r])]


def entry_info(paper: Paper) -> dict[str, dict[str, Any]]:
    out = {}
    for e in paper.entries:
        if not e.get("id"):
            continue
        row = {k: e.get(k) for k in ("item", "type", "source", "status")}
        for k in ("stage", "contradicts_paper"):
            if e.get(k):
                row[k] = e[k]
        if _revises(e):
            row["revises"] = _revises(e)
        if hints(e):
            row["hint"] = [{k: h.get(k) for k in ("link", "license", "relation")} for h in hints(e)]
        out[str(e["id"])] = row
    return out


def item_info(paper: Paper) -> dict[str, dict[str, Any]]:
    out = {}
    for i in paper.items:
        if i.get("id"):
            row = {"status": i.get("status")}
            if i.get("stage"):
                row["stage"] = i["stage"]
            out[str(i["id"])] = row
    return out


def panel_configs(panel: Panel) -> dict[str, str]:
    return {str(k): config_hash(v) for k, v in panel.configs().items()}


def _stage_of_record(rec: dict[str, Any]) -> str | None:
    return rec.get("stage")


def _on_seed(r: dict[str, Any], seed: int) -> bool:
    return r.get("seed") is not None and int(r["seed"]) == seed


def _pick(recs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The newest candidate record on one seed (the candidates are already matched on config)."""
    return recs[-1] if recs else None


def _current_only(panel: Panel, config: str | None,
                  recs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``recs`` (already matched on the config's name) split into those that count and the runs left
    out because they ran with other settings than the config holds now. Imports always stay: their
    settings come from a file, or nowhere (:func:`_import_warnings`)."""
    want = panel.configs().get(config) if config is not None else None
    keep, skipped = [], []
    for r in recs:
        why = None if r.get("source") == "import" else config_changed(r, want or {}, panel.neutral_keys())
        if why is None:
            keep.append(r)
        else:
            skipped.append({"run": r["id"], "seed": r.get("seed"), "config": r.get("config_name"), "why": why})
    return keep, skipped


def _import_warnings(panel: Panel, config: str | None, used: list[dict[str, Any]]) -> list[str]:
    """What can't be confirmed about the imports a score rests on."""
    want = panel.configs().get(config) if config is not None else None
    out = []
    for r in used:
        if r.get("source") != "import":
            continue
        if not isinstance(r.get("config"), dict):
            out.append(f"import {r['id']}: its file doesn't hold the settings it ran with, so nothing checks them against config {config}")
        elif why := config_changed(r, want or {}, panel.neutral_keys()):
            out.append(f"import {r['id']}: not config {config} as it is now: {why}")
    return out


def _named_import(r: dict[str, Any]) -> bool:
    return r.get("source") == "import" and r.get("config_name") is not None


def _verdict(rep: dict[str, Any]) -> dict[str, Any]:
    return {"n_passed": rep["n_passed"], "n_required": rep["n_required"], "pass": bool(rep["pass"]),
            "failing": [g for g, r in rep["gates"].items() if r.get("required", True) and not r["pass"]]}


def _scalars(metrics: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in (metrics or {}).items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def _sensitivity_rows(panel: Panel, recs: list[dict[str, Any]], mode: str, want_seed: int) -> list[dict[str, Any]]:
    """Each sensitivity label's reading, checked on the gates of the series it holds: the mean
    over its seeds when the panel's headline is a mean, else its record on the scored seed (or its
    lowest seed)."""
    groups: dict[str, dict[Any, dict[str, Any]]] = {}
    for r in recs:  # oldest first, so the newest record of a seed wins
        groups.setdefault(str(r.get("label")), {})[r.get("seed")] = r
    out = []
    for label, by_seed in groups.items():
        seeds = sorted((k for k in by_seed if k is not None), key=int)
        row: dict[str, Any] = {"label": label}
        if mode == "mean" and len(seeds) > 1:
            chosen = [by_seed[k] for k in seeds]
            combined, _, left_out = hl.combine([PanelData.from_json(r["data"]) for r in chosen])
            if left_out:  # not in every seed (or not on one x): its gates show as skipped, and why
                row["left_out"] = left_out
            rep = panel.check(combined, partial=True).to_json()
            per = [panel.check_record(r).to_json() for r in chosen]
            row.update({"combine": "mean", "seed_set": hl.seed_set(chosen),
                        "seeds_passing": sum(bool(x["pass"]) for x in per)})
            row["spread"] = {"metrics": hl.metric_spread(per)}
        else:
            key = want_seed if want_seed in by_seed or str(want_seed) in by_seed else (seeds[0] if seeds else None)
            r = by_seed.get(key, by_seed.get(str(key))) or list(by_seed.values())[-1]
            rep = panel.check_record(r).to_json()
            row.update({"run": r["id"], "data_hash": hl.data_hash(r), "seed": r.get("seed")})
        row.update(_verdict(rep))
        row["skipped"] = sorted(rep.get("skipped") or {})
        row["metrics"] = _scalars(rep.get("metrics"))
        out.append(row)
    return out


def _frozen_under(project: Project, paper: str) -> dict[str, Any] | None:
    """The snapshot this branch's stage builds on (None when it isn't here; lint says so)."""
    try:
        chain = base_chain(project, paper, (current(project, paper) or {}).get("base"))
    except StageError:
        return None
    return chain[-1] if chain else None


def _scored_as(under: dict[str, Any] | None, config: str | None, seed: int | None) -> tuple[str | None, int | None]:
    """Similar work is scored the way the snapshot under it was (``freeze --config`` / ``--seed``),
    unless told otherwise, so the two compare."""
    was = (under or {}).get("scoring") or {}
    return config or was.get("config"), seed if seed is not None else was.get("seed")


@dataclass
class HeadlineRuns:
    """The runs a panel's headline is read from, among one stage's records (:func:`headline_runs`)."""

    config: str | None               # the config it's scored on
    mode: str                        # first-seed | mean
    seeds: list[int]                 # the seed scored (first-seed), or every seed combined (mean)
    used: list[dict[str, Any]]       # the records it stands on: [] when one is missing
    candidates: list[dict[str, Any]]  # every run of that config, with its settings as they are now
    skipped: list[dict[str, Any]]    # runs under its name that ran with other settings, and why
    missing: list[int]               # seeds without a run
    side: str | None = None          # that config is a side config of the preregistration, so nothing counts


def headline_runs(panel: Panel, heads: list[dict[str, Any]], *, config: str | None = None, seed: int | None = None) -> HeadlineRuns:
    """Which of ``heads`` (a stage's records, oldest first, without wiring checks and sensitivity readings) the
    panel's score stands on. The one place that decides it: :func:`score` explains the rules, and
    :mod:`pawtrace.shown` reads it for every other view."""
    name = config if config and config in panel.configs() else panel.default_config_name()
    mode = "first-seed" if seed is not None else panel.headline()
    from .prereg import side_configs

    seeds = panel.seeds() if mode == "mean" else [seed if seed is not None else panel.seeds()[0]]
    # unnamed imports (from before `import --config`) count as before, until the panel has a
    # named import in this stage; from then on only named records do, panel-wide
    legacy_imports = not any(_named_import(r) for r in heads)
    cands, skipped = _current_only(panel, name, [
        r for r in heads
        if name is None or r.get("config_name") == name
        or (legacy_imports and r.get("source") == "import" and r.get("config_name") is None)
    ])
    # a preregistration's side configs are comparisons, never the result: not by name, and not by their settings
    # under another name (an import that names no config, say)
    sides = side_configs(panel.project, panel.id)
    side = sides.config(name, panel.configs().get(name)) if name is not None else None
    for r in cands:
        if of := side or sides.record(r):
            skipped.append({"run": r["id"], "seed": r.get("seed"), "config": r.get("config_name"), "why": _side_why(of)})
    cands = [] if side else [r for r in cands if not sides.record(r)]
    per = {s: _pick([r for r in cands if _on_seed(r, s) or (mode != "mean" and r.get("seed") is None)]) for s in seeds}
    missing = [s for s in seeds if per[s] is None]
    return HeadlineRuns(name, mode, seeds, [] if missing else [per[s] for s in seeds], cands, skipped, missing, side)


def _side_why(name: str) -> str:
    return f"{name} is a side config of the preregistration, which never counts"


def _carry(panel: Panel, row: dict[str, Any], under: dict[str, Any], pid: str, config: str | None, mode: str, seed: int | None) -> bool:
    """Fill ``row`` with ``under``'s result for the panel when it still stands: a scored result, under
    the same gates and references, of the same config (by name and hash), combined the same way."""
    was = (under.get("panels") or {}).get(pid) or {}
    same = ("pass" in was and was.get("gates_hash") == row["gates_hash"] and was.get("config") == config
            and (was.get("configs") or {}).get(str(config)) == row["configs"].get(str(config))
            and was.get("headline", "first-seed") == mode and (seed is None or was.get("seed") == seed)
            and not any(what == "references" for what, _ in panel.input_changes({"references": (was.get("inputs") or {}).get("references")})))
    if same:
        row.update({k: v for k, v in was.items() if k not in ("gates_hash", "configs", "sensitivity", "scored", "skipped_runs", "unreadable")})
        row.pop("missing_seeds", None)
        row["carried"] = was.get("carried") or snap_id(under)
        if missing := panel.moved_references((was.get("inputs") or {}).get("references") or {})[1]:
            row["unreadable"] = sorted(missing)
    return same


def _ever_ran(project: Project, paper: str, pid: str, store: RunStore) -> bool:
    """The panel has, or had, a run record: of any stage, config, seed or role, a wiring check too, one
    deleted since (this branch's git history; a record never committed leaves no trace), or a result in a snapshot here."""
    where = store.dir_for(pid)
    return (where.is_dir() and any(where.glob("*.json"))) or _ever_committed(project, where) \
        or any("pass" in ((s.get("panels") or {}).get(pid) or {}) for s in snapshots(project, paper))


def _held(project: Project, panel: Panel, config: str | None, store: RunStore) -> list[str]:
    """The unchecked figure values a panel is held for ([]: it isn't). Held: ``pawtrace run`` refuses it
    until a person checks them, and it never ran, so there is no result to leave out."""
    waiting = waiting_figures(panel, panel.configs().get(config) or {} if config else {})
    return waiting if waiting and not _ever_ran(project, panel.paper, panel.id, store) else []


def score(project: Project, paper: str, stage: str, *, legacy: bool, config: str | None = None,
          seed: int | None = None) -> dict[str, Any]:
    """Per-panel gate score of ``stage``: the panel's headline in that stage, judged by the
    panel's gates now (re-evaluated on the stored data, so every stage is judged by the same gates).

    Which records: meaningful ones (no wiring checks, no ``role: sensitivity``) recorded in that
    stage, of one config: ``config``, else the panel's default (``run.default_config`` else
    ``adopted``, so a deviation under test doesn't count); a panel without that config falls back to
    its default. A run counts when its config name matches and it ran with the settings that config
    holds now, keys that can't change a result aside (``workers``, and ``run.neutral_keys``); those
    left out are listed with why under ``skipped_runs``. An import counts when it names that config
    (``pawtrace import --config``), with a line under ``import_warnings`` when its settings differ
    or aren't recorded. Imports that name none (from before ``--config``) count too, as
    they always did, until the panel has a named import in the stage; then they stop counting.

    Which seeds (:mod:`pawtrace.headline`): ``run.headline: first-seed`` (the default) scores the
    record on ``seed``, else the first listed seed (``run.seeds[0]``), so the score doesn't depend
    on which seed ran last; ``run.headline: mean`` scores the mean over every listed seed (one
    record per seed, all needed; ``missing_seeds`` otherwise) and records the seed set (seeds,
    record ids, a hash over their data), how many seeds pass alone, and the spread. A ``seed``
    given here scores that one seed whatever the panel says.

    ``legacy``: runs recorded before stages existed (no ``stage`` stamp) count too — the first stage
    of a branch, or a backfill. Panels with no such run still count their required gates in the
    denominator. Sensitivity records of the stage are listed per label under ``sensitivity``
    (never in the totals). A panel marked ``scored: false`` (a side analysis, no required gates) is
    judged and listed like the others, with ``scored: False`` in its row, but not in the totals;
    ``side_panels`` says how many there are. A panel whose file can't be read keeps its place in the
    totals and is named under ``unreadable``, and so does one with runs but without a reference to judge them against: such a score is incomplete, and can't be frozen.

    A panel that waits for a person to check its figure values and never ran (:func:`_held`) is held:
    ``pawtrace run`` refuses it, so its gates say nothing about the replication yet. It's outside the
    totals, with the values it waits for under ``held`` in its row, and ``held_panels`` / ``held_gates``
    say how many there are. Any run record, or the check, puts it back.

    In the similar-work stage, usually a search that touches a panel or two, a panel with no run of
    its own keeps the result of the snapshot the stage builds on, as long as its gates and the scored
    config are the ones frozen there: ``carried: <snapshot>`` in its row, counted in
    ``panels_carried``; a config or seed that snapshot was frozen with is used here too. Any other stage's panel without a run counts as not passed."""
    from .prereg import side_configs

    store = RunStore(project.runs_dir)
    panels: dict[str, Any] = {}
    tot_pass = tot_req = n_pass = n_run = n_side = n_carried = n_held = held_gates = 0
    unreadable: list[str] = []
    under = _frozen_under(project, paper) if stage == SIMILAR else None
    config, seed = _scored_as(under, config, seed)
    for pid in project.panel_ids(paper):
        row: dict[str, Any] = {}
        try:
            panel = Panel.load(project, pid)
            side_configs(project, pid)   # nothing can be scored without knowing what mustn't count
        except Exception as exc:  # noqa: BLE001 - a broken panel shows in lint
            # its gates can't be counted now, so they count as the last freeze had them, and the total says it's incomplete
            n_required = next((s["panels"][pid].get("n_required") or 0 for s in reversed(snapshots(project, paper))
                               if pid in (s.get("panels") or {})), 0)
            panels[pid] = {"error": str(exc), "n_passed": 0, "n_required": n_required}
            unreadable.append(pid)
            tot_req += n_required
            continue
        row["gates_hash"] = panel.check_hash()
        row["configs"] = panel_configs(panel)
        counts = panel.scored()
        if not counts:
            row["scored"] = False
            n_side += 1
        all_recs = [r for r in meaningful(store.lazy(pid), wiring_names(project, pid))
                    if _stage_of_record(r) == stage or (legacy and not _stage_of_record(r))]
        heads = [r for r in all_recs if not is_sensitivity(r)]
        head = headline_runs(panel, heads, config=config, seed=seed)
        default, mode, cands, used = head.config, head.mode, head.candidates, head.used
        want_seed = seed if seed is not None else panel.seeds()[0]
        row["config"] = default
        if head.skipped:
            row["skipped_runs"] = head.skipped
        if head.side:
            row["side_config"] = head.side
        n_required = len(panel.required_gates())
        sens = [r for r in all_recs if is_sensitivity(r)]
        if used or sens:
            try:
                panel.references()
            except Exception as exc:  # noqa: BLE001 - it ran, and nothing here can judge it
                panels[pid] = {**row, "error": str(exc), "n_passed": 0, "n_required": n_required}
                unreadable.append(pid)
                tot_req += n_required
                continue
        if mode == "mean":
            row.update({"headline": "mean", "seeds": head.seeds, "n_required": n_required, "n_passed": 0})
            if head.missing and len(head.missing) < len(head.seeds):
                row["missing_seeds"] = head.missing
            elif not head.missing:
                chosen = used
                combined, spread, left_out = hl.combine([PanelData.from_json(r["data"]) for r in chosen])
                rep = panel.check(combined).to_json()
                per_seed = [panel.check(PanelData.from_json(r["data"])).to_json() for r in chosen]
                names = {r.get("config_name") for r in chosen}
                row.update({"config": names.pop() if len(names) == 1 else None, "seed_set": hl.seed_set(chosen),
                            **_verdict(rep), "seeds_passing": sum(bool(x["pass"]) for x in per_seed),
                            "metrics": _scalars(rep.get("metrics")),
                            "spread": {"metrics": hl.metric_spread(per_seed), "series": spread}})
                if not counts:
                    row["reported"] = _reported(rep)
                if left_out:
                    row["left_out"] = left_out  # series not on the same x in every seed: not combined
                n_run += counts
                n_pass += counts and bool(rep["pass"])
        else:
            row["seed"] = want_seed
            row["n_required"] = n_required
            row["n_passed"] = 0
            if used:
                (rec,) = used
                rep = panel.check(PanelData.from_json(rec["data"])).to_json()
                row.update({"run": rec["id"], "data_hash": hl.data_hash(rec), "seed": rec.get("seed"), "config": rec.get("config_name"), **_verdict(rep)})
                if not counts:
                    row["reported"] = _reported(rep)
                n_run += counts
                n_pass += counts and bool(rep["pass"])
        if warned := _import_warnings(panel, default, used):
            row["import_warnings"] = warned
        if under and not cands and not head.side and _carry(panel, row, under, pid, default, mode, seed):
            n_carried += 1
            n_run += counts
            n_pass += counts and bool(row["pass"])
        if sens:
            row["sensitivity"] = _sensitivity_rows(panel, sens, mode, want_seed)
        if counts and "pass" not in row and (waiting := _held(project, panel, default, store)):
            panels[pid] = {**row, "held": waiting}
            n_held += 1
            held_gates += n_required
            continue
        tot_pass += row["n_passed"]
        tot_req += row["n_required"]
        panels[pid] = row
    totals = {"gates_passed": tot_pass, "gates_required": tot_req, "panels_passed": n_pass,
              "panels_run": n_run, "panels": len(panels) - n_side - n_held}
    if n_side:
        totals["side_panels"] = n_side
    if n_held:
        totals.update({"held_panels": n_held, "held_gates": held_gates})
    if n_carried:
        totals["panels_carried"] = n_carried
    if unreadable:
        totals["unreadable"] = unreadable
    return {"panels": panels, "score": totals}


# -- exposure: who has read the authors' code, or similar work ----------------------------


def exposures(project: Project, paper: str, kind: str = CODE) -> list[dict[str, Any]]:
    obj = _load(stages_dir(project, paper) / READINGS[kind].tracked) or {}
    return list(obj.get("exposures") or [])


def _git_dir(project: Project) -> Path | None:
    if git_top(project.root) is None:
        return None
    r = _git(project.root, "rev-parse", "--absolute-git-dir", check=False)
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


def _marker_key(project: Project, paper: str) -> str:
    top = git_top(project.root)
    rel = str(project.root.relative_to(top)) if top and project.root.is_relative_to(top) else str(project.root)
    return f"{rel}::{paper}"


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def _append_jsonl(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(json.dumps(obj, sort_keys=True) + "\n")


def record_exposure(project: Project, paper: str, *, source: str, commit: str | None, how: str,
                    note: str | None = None, kind: str = CODE) -> dict[str, Any]:
    """Record that this context has read ``source`` (the authors' code, or with ``kind`` similar
    work) — in all three places."""
    top = git_top(project.root)
    branch = None
    if top is not None:
        r = _git(project.root, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        branch = r.stdout.strip() or None
    entry: dict[str, Any] = {"at": now(), "source": source, "commit": commit, "how": how,
                             "actor": actor(), "branch": branch, "worktree": str(top or project.root)}
    if note:
        entry["note"] = note
    path = stages_dir(project, paper) / READINGS[kind].tracked
    with folder_lock(path.parent):
        obj = _load(path) or {}
        obj.setdefault("paper", paper)
        obj["exposures"] = list(obj.get("exposures") or []) + [entry]
        _write_exposures(path, paper, kind, obj)
    marker = {"key": _marker_key(project, paper), "paper": paper, **entry}
    gd = _git_dir(project)
    if gd is not None:
        _append_jsonl(gd / READINGS[kind].marker, marker)
    if actor():
        _append_jsonl(state_dir() / READINGS[kind].actors, marker)
    return entry


def _write_exposures(path: Path, paper: str, kind: str, obj: dict[str, Any]) -> None:
    rd = READINGS[kind]
    _write(path, HEADER.format(what=f"{rd.title} for {paper}", cmd=rd.cmd)
           + "# Append-only: anything in a paper-only stage is refused from a context listed here.\n", obj)


def exposure_reasons(project: Project, paper: str, kind: str = CODE) -> list[str]:
    """Why this context counts as having read ``paper``'s authors' code, or with ``kind`` similar
    work for it ([] = clean as far as we can see)."""
    rd = READINGS[kind]
    out: list[str] = []
    ex = exposures(project, paper, kind)
    if ex:
        last = ex[-1]
        out.append(f"{STAGES_DIR}/{rd.tracked} lists {len(ex)} exposure(s), latest {last.get('source')} ({last.get('how')}, {last.get('at')})")
    rel = _rel(project, stages_dir(project, paper) / rd.tracked)
    if rel is not None and not ex:
        top = git_top(project.root)
        r = _git(top, "log", "-1", "--format=%h %cs", "HEAD", "--", rel, check=False) if top else None
        if r is not None and r.returncode == 0 and r.stdout.strip():
            out.append(f"this branch's history has an exposure record ({r.stdout.strip()}), since removed")
    key = _marker_key(project, paper)
    gd = _git_dir(project)
    if gd is not None:
        hits = [m for m in _read_jsonl(gd / rd.marker) if m.get("key") == key]
        if hits:
            out.append(f"this worktree opened {hits[-1].get('source')} ({hits[-1].get('at')})")
    who = actor()
    if who:
        hits = [m for m in _read_jsonl(state_dir() / rd.actors)
                if m.get("actor") == who and m.get("paper") == paper]
        if hits:
            out.append(f"actor {who} opened {hits[-1].get('source')} ({hits[-1].get('at')})")
    return out


def _ever_committed(project: Project, path: Path) -> bool:
    return project.ever_committed(path)


def paper_only_open(project: Project, paper: str) -> bool:
    """This branch is in ``paper``'s paper-only stage. A ``current.yaml`` deleted after it was
    committed counts as paper-only too, so deleting it doesn't lift the lock."""
    cur = current(project, paper)
    if cur is None:
        return _ever_committed(project, stages_dir(project, paper) / CURRENT)
    return cur.get("stage") == "paper-only"


def sealed_from(project: Project, paper: str) -> tuple[str, ...]:
    """The kinds of reading the stage this branch is in is built without."""
    if paper_only_open(project, paper):
        return (CODE, SIMILAR)
    cur = current(project, paper)
    if cur and cur.get("stage") == SIMILAR and not _builds_on_code(project, paper, cur.get("base")):
        return (CODE,)
    return ()


def _builds_on_code(project: Project, paper: str, base: str | None) -> bool:
    try:
        return any(s.get("stage") == CODE for s in base_chain(project, paper, base))
    except StageError:   # a base that isn't here shows in lint; until it's back, stay sealed
        return False


def lock(project: Project, paper: str) -> dict[str, Any] | None:
    """Set when a write into the stage ``paper`` is in must be refused from here: the stage, the
    kinds of reading that broke its seal, and how we know."""
    found = {k: exposure_reasons(project, paper, k) for k in sealed_from(project, paper)}
    read = [k for k, why in found.items() if why]
    if not read:
        return None
    return {"stage": (current(project, paper) or {}).get("stage") or PAPER_ONLY, "read": read,
            "reasons": [r for k in read for r in found[k]]}


def lock_text(lk: dict[str, Any]) -> str:
    return "this context has read " + " and ".join(READINGS[k].what for k in lk["read"])


def lock_reasons(project: Project, paper: str) -> list[str]:
    """Why a write into ``paper``'s current stage must be refused from here ([] = it needn't be)."""
    lk = lock(project, paper)
    return lk["reasons"] if lk else []


def assert_stage_clean(project: Project, paper: str, what: str) -> None:
    lk = lock(project, paper)
    if not lk:
        return
    if lk["stage"] == PAPER_ONLY:
        nxt = "code" if CODE in lk["read"] else SIMILAR
        way = (f"The paper-only stage is for someone who has never seen {READINGS[CODE].what} or similar work. Work on the "
               f"{nxt} stage instead (`pawtrace stage freeze` from a clean context, then `pawtrace stage open {paper} "
               f"--stage {nxt}` on a new branch).")
    else:
        way = ("The similar-work stage comes before the code. Work on the code stage instead; similar work found "
               "after it goes in as a late step (`pawtrace stage open --stage similar-work --late`).")
    raise LockError(f"{paper} is in its {lk['stage']} stage and {lock_text(lk)}, so it can't {what}:\n  "
                    + "\n  ".join(lk["reasons"]) + "\n" + way)


def run_stage(project: Project, paper: str) -> dict[str, Any] | None:
    """What a new run record is stamped with (None for a paper that isn't staged)."""
    cur = current(project, paper)
    if not cur:
        return None
    return {"stage": cur["stage"], "stage_base": cur.get("base")}


# -- changing stages -------------------------------------------------------------------


def start(project: Project, paper: str, stage: str = "paper-only", *, reason: str | None = None) -> tuple[Path, dict[str, Any]]:
    """Mark a paper as staged. Starting later than paper-only (the code is the paper's model by
    design, say) defers the earlier stages and needs a reason."""
    idx = stage_index(stage)
    path = stages_dir(project, paper) / CURRENT
    old = current(project, paper) if path.exists() else None
    if old is not None:
        # a paper-only start with nothing frozen yet may still be deferred (the model is the code)
        if not (idx and old.get("stage") == "paper-only" and not old.get("base") and not snapshots(project, paper)):
            raise StageError(f"{paper} is already staged ({old.get('stage')}); `pawtrace stage open` moves it on")
    elif snapshots(project, paper) or _ever_committed(project, path):
        raise StageError(f"{paper} was staged before and its {STAGES_DIR}/{CURRENT} was deleted: restore it "
                         f"(git log -- {_rel(project, path) or path}); starting again would reset the stage and its lock")
    if not project.paper_dir(paper).is_dir():
        raise StageError(f"no paper {paper!r}")
    if idx and not reason:
        raise StageError(f"starting {paper} at {stage} defers {', '.join(STAGE_ORDER[:idx])}: say why with --reason")
    if stage in (PAPER_ONLY, SIMILAR):
        assert_can_start(project, paper, stage)
        entries = Paper(paper, project.paper_dir(paper)).entries
        used = [str(e.get("id")) for e in entries if e.get("source") == "authors-code"]
        if used:
            raise StageError(f"{paper}'s ledger already uses the authors' code ({', '.join(used[:5])}): it can't start in "
                             f"{stage}; start it at code with --reason (its {stage} stage is deferred)")
        used = [str(e.get("id")) for e in entries if _from_similar_work(e)]
        if used and stage == PAPER_ONLY:
            raise StageError(f"{paper}'s ledger already uses similar work ({', '.join(used[:5])}): it can't start in "
                             f"paper-only; start it at similar-work with --reason (its paper-only stage is deferred)")
    cur: dict[str, Any] = {"paper": paper, "stage": stage, "base": None, "opened_at": now()}
    if idx:
        cur["deferred"] = list(STAGE_ORDER[:idx])
        cur["reason"] = reason
    cur["history"] = [{k: old.get(k) for k in ("stage", "opened_at") if old.get(k)}] if old else []
    _write(path, HEADER.format(what=f"replication stage of {paper} on this branch", cmd="stage start / stage open"), cur)
    return path, cur


def assert_can_start(project: Project, paper: str, stage: str) -> None:
    """For a paper that isn't in ``stage`` yet: this context hasn't read what the stage is built without."""
    for kind in (CODE, SIMILAR) if stage == PAPER_ONLY else (CODE,):
        reasons = exposure_reasons(project, paper, kind)
        if reasons:
            raise LockError(f"{paper}: this context has read {READINGS[kind].what}, so it can't start a {stage} stage:\n  "
                            + "\n  ".join(reasons))


def _from_similar_work(e: dict[str, Any]) -> bool:
    return e.get("source") == SIMILAR or bool(e.get("hint"))


def _added_nothing(project: Project, paper: str, base: dict[str, Any]) -> bool:
    """The paper's items, entries, gates and configs are what ``base`` froze (new questions are fine)."""
    p = Paper(paper, project.paper_dir(paper))
    panels: dict[str, Any] = {}
    for pid in project.panel_ids(paper):
        try:
            panel = Panel.load(project, pid)
        except Exception:  # noqa: BLE001 - a broken panel shows in lint
            return False
        panels[pid] = (panel.check_hash(), panel_configs(panel))
    frozen = {pid: (r.get("gates_hash"), r.get("configs") or {}) for pid, r in (base.get("panels") or {}).items()}
    return item_hashes(p) == (base.get("items") or {}) and entry_hashes(p) == (base.get("entries") or {}) and panels == frozen


def open_stage(project: Project, paper: str, stage: str, *, base: str | None = None,
               reason: str | None = None, late: bool = False) -> tuple[Path, dict[str, Any]]:
    """Move this branch to a later stage, building on a frozen snapshot of the current one.

    ``late``: record similar work for a paper already past that stage, on top of its newest snapshot.
    Opened the usual way from an earlier snapshot while a later stage is open or frozen on another
    branch, it's a blind pass and marked so.
    A similar-work stage that added nothing needs no snapshot: the next stage then builds on what it
    built on, and records it as skipped."""
    cur = current(project, paper)
    if not cur:
        raise StageError(f"{paper} isn't staged: `pawtrace stage start {paper}` (or freeze with --stage paper-only)")
    new_idx, rank = stage_index(stage), stage_rank(cur)
    if late:
        if stage != SIMILAR:
            raise StageError(f"only the {SIMILAR} stage can be recorded late")
        if rank < new_idx:
            raise StageError(f"{paper} is in {stage_label(cur)}, before {SIMILAR}: open it without --late")
        if rank == new_idx or cur.get("late"):
            raise StageError(f"{paper} is in {stage_label(cur)} already")
        if not reason:
            raise StageError("a late step needs --reason: why the similar work wasn't looked up before (e.g. the code "
                             "stage was frozen before this stage existed)")
    elif new_idx <= rank:
        raise StageError(f"{paper} is in {stage_label(cur)}; stages only move on ({' → '.join(STAGE_ORDER)})"
                         + (f". Similar work can still be recorded two ways: a blind pass, by a context that has seen "
                            f"nothing later, on a new branch from the {PAPER_ONLY} snapshot's tag; or a late step on the "
                            f"newest snapshot, with --late --reason <why>" if stage == SIMILAR and cur["stage"] != SIMILAR else ""))
    from_stage = cur["stage"]
    snaps = [s for s in snapshots(project, paper) if s.get("stage") == from_stage]
    passed: list[str] = []   # an opened similar-work stage left with nothing to freeze
    if from_stage == SIMILAR and not snaps and base is None and cur.get("base"):
        under = base_chain(project, paper, cur["base"])[-1]
        if _added_nothing(project, paper, under):
            if not reason:
                raise StageError(f"{paper}: the {SIMILAR} stage added nothing, so there's nothing to freeze: say what was "
                                 f"looked up with --reason, and {stage} builds on {cur['base']}")
            base, from_stage, rank, passed = cur["base"], str(under.get("stage")), stage_rank(under), [SIMILAR]
    if base is None:
        if not snaps:
            raise StageError(f"{paper}: freeze the {from_stage} stage first (`pawtrace stage freeze {paper} --name <name>`)")
        base = snap_id(sorted(snaps, key=lambda s: str(s.get("frozen_at") or ""))[-1])
        if late:
            _assert_newest(project, paper, base)
    chain = base_chain(project, paper, base)
    head = chain[-1]
    if head.get("stage") != from_stage:
        raise StageError(f"{paper}: base {base} is a {head.get('stage')} snapshot, but this branch is in {from_stage}")
    if late and any(s.get("stage") == SIMILAR for s in chain):
        raise StageError(f"{paper} already has a similar-work stage under {base}: it's one search per paper")
    if record_hash(head) != head.get("hash"):
        raise StageError(f"{paper}: snapshot {base} was edited after it was frozen")
    top = git_top(project.root)
    if top is not None and head.get("commit"):
        if _git(top, "merge-base", "--is-ancestor", str(head["commit"]), "HEAD", check=False).returncode != 0:
            raise StageError(f"{paper}: snapshot {base} was taken at {str(head['commit'])[:12]}, which isn't in this branch's history")
    if stage == SIMILAR and not any(s.get("stage") == CODE for s in chain):
        assert_can_start(project, paper, stage)
    later = later_work(project, paper) if stage == SIMILAR and not late else []
    if later:
        assert_blind(project, paper, later)
        if not reason:
            raise StageError(f"{paper} already has later stages, so this is a blind pass: say what this context has seen of the paper's later work with --reason "
                             "(checklist: `pawtrace playbook replication`)")
    skipped = [s for i, s in enumerate(STAGE_ORDER) if rank < i < new_idx or s in passed]
    if skipped and not reason:
        raise StageError(f"opening {stage} skips {', '.join(skipped)}: say why with --reason (e.g. no code was published, "
                         f"nothing to look up)")
    history = list(cur.get("history") or []) + [{k: cur.get(k) for k in ("stage", "late", "blind", "base", "opened_at") if cur.get(k) is not None}]
    new: dict[str, Any] = {"paper": paper, "stage": stage, "base": base, "opened_at": now()}
    if late:
        new["late"] = True
    if later:
        new["blind"] = True
    if actor():
        new["opened_by"] = actor()
    if skipped:
        new["skipped"] = skipped
    if reason:
        new["reason"] = reason
    if cur.get("deferred"):
        new["deferred"] = cur["deferred"]
    new["history"] = history
    path = stages_dir(project, paper) / CURRENT
    _write(path, HEADER.format(what=f"replication stage of {paper} on this branch", cmd="stage start / stage open"), new)
    return path, new


def _is_later(rec: dict[str, Any]) -> bool:
    return rec.get("stage") in STAGE_ORDER and _order(rec)[0] > stage_index(SIMILAR)


def later_work(project: Project, paper: str) -> list[dict[str, Any]]:
    """What exists past the similar-work stage, on any branch: frozen snapshots and stages still
    open (late steps included). Each row: ``what``, the git ``ref`` that holds it, ``by``."""
    out = [{"what": f"froze {snap_id(s)}", "ref": s.get("tag"), "by": s.get("actor")}
           for s in all_snapshots(project, paper) if _is_later(s)]
    top, rel = git_top(project.root), _rel(project, stages_dir(project, paper) / CURRENT)
    if top is None or rel is None:
        return out
    refs = _git(top, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes", check=False).stdout.split()
    for ref in refs:
        cur = _yaml_at(top, ref, rel)
        if _is_later(cur):
            out.append({"what": f"opened {stage_label(cur)} on {ref.partition('/')[2]}", "ref": ref, "by": cur.get("opened_by")})
    return out


def _yaml_at(top: Path, ref: str, rel: str) -> dict[str, Any]:
    r = _git(top, "show", f"{ref}:{rel}", check=False)
    try:
        obj = yamlio.safe_load(r.stdout) if r.returncode == 0 else None
    except yaml.YAMLError:
        obj = None
    return obj if isinstance(obj, dict) else {}


def assert_blind(project: Project, paper: str, later: list[dict[str, Any]]) -> None:
    """A blind pass rests on who is doing it, so it needs a name, and one that isn't on the ``later``
    stages: it opened and froze none of them, and no reading recorded there lists it. (The code lock
    itself covers this branch, this worktree and the actor's own markers on this machine.) Readings
    this branch records itself don't count: a later stage built on it carries them along."""
    who = actor()
    if not who:
        raise LockError(f"{paper} already has later stages, so similar work from an earlier snapshot is a blind pass, and that "
                        "rests on who does it: set PAWTRACE_ACTOR to an id of its own (or record a late step with --late)")
    seen = [x["what"] for x in later if x["by"] == who]
    top = git_top(project.root)
    for kind, rd in READINGS.items():
        own = exposures(project, paper, kind)
        rel = _rel(project, stages_dir(project, paper) / rd.tracked)
        for x in later if top is not None and rel else []:
            seen += [f"read {row.get('source')} (recorded in {x['ref']})"
                     for row in (_yaml_at(top, x["ref"], rel).get("exposures") or [] if x["ref"] else []) if row.get("actor") == who and row not in own]
    if seen:
        raise LockError(f"{paper}: actor {who} worked on its later stages, so it can't do a blind pass:\n  "
                        + "\n  ".join(dict.fromkeys(seen)) + "\nRecord a late step instead (--late), or have a fresh context do it.")


def _assert_newest(project: Project, paper: str, base: str) -> None:
    """A late step goes on the newest snapshot, wherever it was frozen (every branch's tags)."""
    newest = all_snapshots(project, paper)[-1]
    if newest.get("late") and snap_id(newest) != base:
        raise StageError(f"{paper} already has a late similar-work step, {snap_label(newest)}: it's one search per paper")
    if snap_id(newest) != base:
        stage, _, name = snap_id(newest).partition("/")
        raise StageError(f"{paper}: {base} isn't the newest snapshot, {snap_label(newest)} is: start a branch from its tag "
                         f"(git switch -c <branch> {tag_name(paper, stage, name)}), or name the one you mean with --base")


def _blocked_panels(project: Project, paper: str, config: str | None, rows: dict[str, Any]) -> list[str]:
    """What ``pawtrace run`` would refuse each panel for, with the config a freeze scores. A planned panel (no
    result in ``rows``, the score) with a reference that isn't here is left alone: no score rests on it yet. A
    held one may wait for its check, but anything else wrong with its values still counts."""
    out = []
    for pid in project.panel_ids(paper):
        try:
            panel = Panel.load(project, pid)
        except Exception:  # noqa: BLE001 - reported on its own
            continue
        if "pass" not in rows.get(pid, {}) and any(_is_missing(panel, n) for n in panel.cfg.get("references") or {}):
            continue
        cfgs = panel.configs()
        name = config if config in cfgs else panel.default_config_name()
        out += [f"{pid}: {b}" for b in run_blockers(panel, cfgs.get(name) or {} if name else {}, unchecked=not rows.get(pid, {}).get("held"))]
    return out


def _is_missing(panel: Panel, ref: str) -> bool:
    try:
        panel.reference_hash(ref)
    except ReferenceMissing:
        return True
    except Exception:  # noqa: BLE001 - it's here, whatever is wrong with it
        pass
    return False


def freeze(project: Project, paper: str, name: str, *, stage: str | None = None, note: str | None = None,
           commit: bool = True, when: str | None = None, config: str | None = None, seed: int | None = None,
           unstamped: bool = False) -> tuple[Path, dict[str, Any]]:
    """Freeze the current stage's state as ``<stage>/<name>``: write the record, commit it (only the
    stage files) and tag that commit ``pawtrace/<paper>/<stage>/<name>``."""
    if not _NAME.match(name or ""):
        raise StageError(f"snapshot name {name!r}: lowercase letters, digits, '.' and '-' (e.g. first-pass)")
    top = git_top(project.root)
    if top is None:
        raise StageError("freezing a stage needs the project in git (the snapshot records a commit and a tag)")
    cur = current(project, paper)
    started = False
    if cur is None:
        if stage != "paper-only":
            raise StageError(f"{paper} isn't staged: `pawtrace stage start {paper}`, or freeze with --stage paper-only")
        assert_can_start(project, paper, PAPER_ONLY)
        cur = {"paper": paper, "stage": "paper-only", "base": None, "opened_at": when or now(), "history": []}
        started = True
    if stage and stage != cur["stage"]:
        raise StageError(f"{paper} is in {cur['stage']} on this branch, not {stage}")
    st = cur["stage"]
    assert_stage_clean(project, paper, f"freeze its {st} stage")
    # asked again, not read from current.yaml: a later stage may have opened meanwhile
    later = later_work(project, paper) if st == SIMILAR and not cur.get("late") else []
    if later:
        assert_blind(project, paper, later)
    if st == SIMILAR and not exposures(project, paper, SIMILAR):
        raise StageError(f"{paper}: nothing says what similar work was read (`pawtrace similar-work declare {paper} --source <link>`)")
    tag = tag_name(paper, st, name)
    path = snap_path(project, paper, st, name)
    if path.exists() or _git(top, "rev-parse", "-q", "--verify", f"refs/tags/{tag}", check=False).returncode == 0:
        raise StageError(f"{paper}: snapshot {st}/{name} already exists (pick another name)")
    errs = [p["message"] for p in frozen_problems(project, paper) if p["level"] == "error"]
    if errs:
        raise StageError(f"{paper}: fix these first:\n  " + "\n  ".join(errs))
    dirty = _git(project.root, "status", "--porcelain", "--", str(project.paper_dir(paper)),
                 str(project.runs_dir / paper), check=False).stdout.strip()
    if dirty:
        raise StageError(f"{paper}: commit the paper's files first; a snapshot records a commit:\n{dirty}")
    content_commit = _git(top, "rev-parse", "HEAD").stdout.strip()

    p = Paper(paper, project.paper_dir(paper))
    legacy = cur.get("base") is None or unstamped
    if st == SIMILAR:
        config, seed = _scored_as(_frozen_under(project, paper), config, seed)
    sc = score(project, paper, st, legacy=legacy, config=config, seed=seed)
    sides = {pid: row["side_config"] for pid, row in sc["panels"].items() if row.get("side_config")}
    if sides:
        raise StageError(f"{paper}: a side config of a preregistration never counts towards a score:\n  "
                         + "\n  ".join(f"{pid}: config {sc['panels'][pid]['config']}" for pid in sides)
                         + "\n(score the preregistered config; making a side config the main one takes a new `pawtrace prereg freeze --config … --reason …`)")
    blocked = _blocked_panels(project, paper, config, sc["panels"])
    if blocked:
        raise StageError(f"{paper}: a frozen score can't rest on figure values no person has checked, or values with no source "
                         f"(`pawtrace review {paper}`):\n  " + "\n  ".join(blocked))
    if sc["score"].get("unreadable"):
        raise StageError(f"{paper}: panels that can't be read would drop out of the score:\n  "
                         + "\n  ".join(f"{pid}: {sc['panels'][pid]['error']}" for pid in sc["score"]["unreadable"]))
    if sc["score"].get("held_panels") and not sc["score"]["panels"]:
        raise StageError(f"{paper}: every scored panel is held for a person's check of its figure values, so there is no score to freeze "
                         f"(`pawtrace review {paper}`)")
    unsure = {pid: row["unreadable"] for pid, row in sc["panels"].items() if row.get("unreadable")}
    if unsure:
        raise StageError(f"{paper}: carried results whose references can't be read here, so nothing says they still stand:\n  "
                         + "\n  ".join(f"{pid}: {', '.join(names)}" for pid, names in unsure.items()))
    partial = {pid: row["missing_seeds"] for pid, row in sc["panels"].items()
               if row.get("missing_seeds") and row.get("scored") is not False}
    if partial:
        raise StageError(f"{paper}: a mean headline needs a record on every listed seed; missing:\n  "
                         + "\n  ".join(f"{pid}: seeds {', '.join(map(str, ms))}" + "".join(f"\n    {x}" for x in score_notes(sc["panels"][pid]))
                                       for pid, ms in partial.items())
                         + "\n(record them, list fewer seeds in run.seeds, or freeze one seed with --seed)")
    for pid, row in sc["panels"].items():
        if row.get("carried"):  # judged back then: it keeps what that snapshot recorded, or nothing
            continue
        try:
            row["inputs"] = Panel.load(project, pid).score_inputs()
        except Exception as exc:  # noqa: BLE001 - a missing or broken reference file, bad seeds
            raise StageError(f"{pid}: can't record what its score rests on: {exc}") from exc
    rec: dict[str, Any] = {
        "paper": paper, "stage": st, "name": name, "base": cur.get("base"), **({"late": True} if cur.get("late") else {}), **({"blind": True} if later else {}),
        "frozen_at": when or now(), "actor": actor(), "commit": content_commit, "tag": tag,
    }
    if note:
        rec["note"] = note
    scoring: dict[str, Any] = {}
    if config:
        scoring["config"] = config
    if seed is not None:
        scoring["seed"] = seed
    if unstamped:
        scoring["unstamped_runs"] = True   # runs from before the stage was opened counted (a backfill)
    if scoring:
        rec["scoring"] = scoring
    rec.update({
        "items": item_hashes(p), "entries": entry_hashes(p), "questions": question_hashes(p),
        "item_info": item_info(p), "entry_info": entry_info(p),
        "open_items": p.summary()["open_items"], "panels": sc["panels"], "score": sc["score"],
    })
    rec["hash"] = record_hash(rec)
    _write(path, HEADER.format(what=f"frozen {st} snapshot {name} of {paper}", cmd="stage freeze")
           + f"# Immutable: its tag is {tag}. Later stages add entries that point back (revises:), never edit what it froze.\n", rec)
    files = [path]
    if started:
        _write(stages_dir(project, paper) / CURRENT,
               HEADER.format(what=f"replication stage of {paper} on this branch", cmd="stage start / stage open"), cur)
        files.append(stages_dir(project, paper) / CURRENT)
    if commit:
        rels = [str(f.resolve().relative_to(top)) for f in files]
        _git(top, "add", "--", *rels)
        r = _git(top, "commit", "-q", "-m", f"pawtrace: freeze {paper} {st}/{name}", "--", *rels, check=False)
        if r.returncode != 0:
            raise StageError(f"wrote {path} but the commit failed (fix it, commit, then `git tag -a {tag} -m ...`):\n{(r.stderr or r.stdout).strip()}")
        _git(top, "tag", "-a", tag, "-m", f"pawtrace: {paper} {st} snapshot {name} (content at {content_commit[:12]})")
    return path, rec


# -- checks ----------------------------------------------------------------------------


def frozen_problems(project: Project, paper: str, view: Project | None = None) -> list[dict[str, str]]:
    """Lint for a staged paper: snapshot integrity, frozen content unchanged, stage fields, and the lock.
    ``view``: read the paper's files from there instead (the guard passes the staged index); git
    history, tags and the lock still come from ``project``."""
    cp = view or project
    out: list[dict[str, str]] = []

    def add(level: str, msg: str) -> None:
        out.append({"level": level, "paper": paper, "message": msg})

    try:
        cur = current(cp, paper)
    except StageError as exc:
        add("error", str(exc))
        return out
    snaps = snapshots(cp, paper)
    if cur is None:
        if snaps or _ever_committed(project, stages_dir(project, paper) / CURRENT):
            add("error", f"{STAGES_DIR}/{CURRENT} was deleted; restore it (stages only move on, with `pawtrace stage open`)")
            _add_lock(project, paper, add)
        for kind, what in ((CODE, "the authors' code was opened"), (SIMILAR, "similar work was read")):
            if exposures(cp, paper, kind):
                add("warn", f"{what} for this paper, but the paper isn't staged: nothing locks its paper-only work")
        return out

    top = git_top(project.root)
    for s in snaps:
        sid = snap_id(s)
        if record_hash(s) != s.get("hash"):
            add("error", f"snapshot {sid} was edited after it was frozen (its hash doesn't match)")
        if top is not None and s.get("tag"):
            rel = _rel(project, stages_dir(project, paper) / Path(s["_file"]).name)
            r = _git(top, "show", f"{s['tag']}:{rel}", check=False)
            if r.returncode != 0:
                add("warn", f"snapshot {sid}: tag {s['tag']} not found here (`git fetch --tags`)")
            elif (yaml.safe_load(r.stdout) or {}).get("hash") != s.get("hash"):
                add("error", f"snapshot {sid} differs from the one its tag {s['tag']} recorded")

    for msg in _seed_set_problems(cp, snaps):
        add(*msg)

    for s in snaps:
        if note := _rules_differ(s):
            add("warn", f"snapshot {snap_id(s)}: its scores were {note}, so another score on the same data can come "
                        "from that alone (docs/design.md § Gate rules)")

    stage = cur["stage"]
    try:
        chain = base_chain(cp, paper, cur.get("base"))
    except StageError as exc:
        add("error", str(exc))
        chain = []
    if cur.get("late") and (stage != SIMILAR or not chain or stage_rank(chain[-1]) < stage_index(SIMILAR)):
        add("error", f"{CURRENT} says {stage} is late, but it builds on {cur.get('base')}: only {SIMILAR} on a later stage's snapshot is")
    elif cur.get("blind") and stage != SIMILAR:
        add("error", f"{CURRENT} says {stage} is blind: only {SIMILAR} can be")
    elif chain and stage_rank(chain[-1]) >= stage_rank(cur):
        add("error", f"{CURRENT} says {stage}, but it builds on {snap_id(chain[-1])}: stages only move on")
    if cur.get("base") is None and stage != "paper-only" and not cur.get("deferred"):
        add("error", f"{CURRENT} is in {stage} with no base snapshot and no deferred stages")

    p = Paper(paper, cp.paper_dir(paper))
    items, entries, qs = item_hashes(p), entry_hashes(p), question_hashes(p)
    frozen_items: dict[str, tuple[str, str]] = {}
    frozen_entries: dict[str, tuple[str, str]] = {}
    frozen_qs: dict[str, tuple[str, str]] = {}
    frozen_panels: dict[str, tuple[dict[str, Any], str]] = {}
    for s in chain:
        sid = snap_id(s)
        frozen_items.update({k: (v, sid) for k, v in (s.get("items") or {}).items()})
        frozen_entries.update({k: (v, sid) for k, v in (s.get("entries") or {}).items()})
        frozen_qs.update({k: (v, sid) for k, v in (s.get("questions") or {}).items()})
        frozen_panels.update({k: (v, sid) for k, v in (s.get("panels") or {}).items()})
    for kind, frozen, now_ in (("item", frozen_items, items), ("ledger entry", frozen_entries, entries),
                               ("question", frozen_qs, qs)):
        for k, (h, sid) in frozen.items():
            if k not in now_:
                add("error", f"{kind} {k} is frozen in {sid} and was removed; add a new one that revises it instead")
            elif now_[k] != h:
                how = "add a new entry with `revises: [" + k + "]`" if kind == "ledger entry" else \
                      "answer it, but keep the question" if kind == "question" else "record the change as a ledger entry"
                add("error", f"{kind} {k} is frozen in {sid} and was changed; {how}")
    panel_ids = set(cp.panel_ids(paper))
    for pid, (fp, sid) in frozen_panels.items():
        if pid not in panel_ids:
            add("error", f"panel {pid} is frozen in {sid} and was removed")
            continue
        try:
            panel = Panel.load(cp, pid)
        except Exception:  # noqa: BLE001 - shows in panel lint
            continue
        if fp.get("gates_hash") and panel.check_hash() != fp["gates_hash"]:
            add("error", f"panel {pid}: gates changed since {sid}; every stage is judged by the same gates (fix the gate in a new panel, or ask)")
        for what, msg in panel.input_changes(fp.get("inputs") or {}):
            add("warn" if what in _MAY_CHANGE else "error", f"panel {pid}: {msg} since {sid}"
                + ("" if what in _MAY_CHANGE else "; every stage is judged by the same references and seeds (put them back, or ask)"))
        now_cfg = panel_configs(panel)
        for cname, h in (fp.get("configs") or {}).items():
            if now_cfg.get(cname) != h:
                add("error", f"panel {pid}: config {cname} is frozen in {sid}; add a new config for {stage} instead")

    _open_stage_changes(cp, snaps, stage, chain, add)

    entry_ids = {str(e.get("id")) for e in p.entries}
    for kind, rows in (("item", p.items), ("ledger entry", p.entries)):
        for r in rows:
            rid = str(r.get("id"))
            st = r.get("stage")
            frozen = frozen_items if kind == "item" else frozen_entries
            if st is not None and st not in STAGE_ORDER:
                add("error", f"{kind} {rid}: stage {st!r} (stages: {', '.join(STAGE_ORDER)})")
            elif rid not in frozen and st is not None and st != stage:
                add("error", f"{kind} {rid} says stage: {st}, but this branch is in {stage} ({st} is frozen or not open)")
    for e in p.entries:
        for ref in _revises(e):
            if ref not in entry_ids:
                add("error", f"ledger {e.get('id')}: revises {ref!r}, which isn't in the ledger")
            elif ref == str(e.get("id")):
                add("error", f"ledger {e.get('id')} revises itself")
        said = e.get("contradicts_paper")
        if said is not None and not (isinstance(said, str) and said.strip()):
            add("warn", f"ledger {e.get('id')}: contradicts_paper should say what the paper says and what the source does")

    if stage == PAPER_ONLY:
        for e in p.entries:
            if e.get("source") == "authors-code":
                add("error", f"ledger {e.get('id')}: source authors-code in the paper-only stage "
                             "(start the paper at code with --reason, or move the entry to a code-stage branch)")
            if _from_similar_work(e):
                add("error", f"ledger {e.get('id')}: a similar-work hint in the paper-only stage "
                             "(freeze it, then add the entry in the similar-work stage)")
    else:
        _lint_similar_work(cp, paper, cur, p, frozen_entries, add)
    _add_lock(project, paper, add)
    return out


# A later stage may score another config than the one frozen; references only drawn, and keys called
# neutral, move no frozen score, and a reference that isn't here says nothing either way. The rest is what every stage is judged by.
_MAY_CHANGE = ("overlay", "unreadable", "default_config", "neutral_keys")


def _open_stage_changes(cp: Project, snaps: list[dict[str, Any]], stage: str, chain: list[dict[str, Any]], add: Any) -> None:
    """The open stage isn't locked, but its newest snapshot's score is out of date once its references,
    seeds or headline change: say so."""
    earlier = {snap_id(s) for s in chain}
    mine = [s for s in snaps if s.get("stage") == stage and snap_id(s) not in earlier]
    for pid, row in ((mine[-1].get("panels") or {}) if mine else {}).items():
        try:
            panel = Panel.load(cp, pid)
        except Exception:  # noqa: BLE001 - shows in panel lint
            continue
        for what, msg in panel.input_changes(row.get("inputs") or {}):
            if what not in _MAY_CHANGE:
                add("warn", f"panel {pid}: {msg} since {snap_id(mine[-1])}, so that score no longer stands for the panel as it is "
                            "(freeze again under a new name)")


def _recorded(snap: dict[str, Any]) -> str:
    """Whether a snapshot says what its scores rest on (references, seeds, headline, default config).
    One from before pawtrace kept that is as good as it was; it just can't be checked."""
    return "recorded" if all("inputs" in r for r in (snap.get("panels") or {}).values()) else "not recorded"


def _rules_differ(snap: dict[str, Any]) -> str | None:
    """:func:`pawtrace.panel.rules_note` for a snapshot: its oldest scored panel speaks for it."""
    rules = [(r.get("inputs") or {}).get("gate_rules") for r in (snap.get("panels") or {}).values() if "pass" in r]
    return next((n for n in map(rules_note, sorted(rules, key=lambda v: v or 0)) if n), None)


def _add_lock(project: Project, paper: str, add: Any) -> None:
    lk = lock(project, paper)
    if lk:
        add("error", f"in the {lk['stage']} stage, but {lock_text(lk)}: " + "; ".join(lk["reasons"]))


def _lint_similar_work(cp: Project, paper: str, cur: dict[str, Any], p: Paper, frozen: dict[str, Any], add: Any) -> None:
    """In the similar-work stage, every new entry names its hint and what it revises, and the reading
    is on record; in a later stage, similar work doesn't slip in unlabelled."""
    new = [e for e in p.entries if str(e.get("id")) not in frozen]
    if cur["stage"] != SIMILAR:
        for e in new:
            if _from_similar_work(e):
                add("error", f"ledger {e.get('id')}: a similar-work hint in the {cur['stage']} stage would count as what "
                             f"{cur['stage']} added; freeze this stage without it, then record it as a late step (`pawtrace stage open --stage {SIMILAR} --late`)")
        return
    if not cur.get("base"):   # started here: the entries from before the stage aren't its own
        new = [e for e in new if e.get("stage") == SIMILAR or _from_similar_work(e)]
    earlier: dict[Any, list[str]] = {}
    for e in p.entries:
        if str(e.get("id")) in frozen and e.get("status") not in ("rejected", "superseded"):
            earlier.setdefault(e.get("item"), []).append(str(e.get("id")))
    for e in new:
        eid = e.get("id")
        if e.get("source") == "authors-code":
            add("error", f"ledger {eid}: source authors-code in the similar-work stage (the paper's own code, or a copy or "
                         "port of it, belongs to the code stage)")
        elif e.get("source") == "author":
            add("error", f"ledger {eid}: source author in the similar-work stage (the authors' answers belong to the authors stage)")
        if not e.get("hint"):
            add("error", f"ledger {eid}: no hint; an entry in the similar-work stage says where it came from "
                         "(hint: {link, license, relation})")
        if "revises" not in e and earlier.get(e.get("item")):
            add("error", f"ledger {eid}: say what it revises ({', '.join(earlier[e.get('item')])} is on the same item; "
                         "`revises: []` if nothing)")
    if new and not exposures(cp, paper, SIMILAR):
        add("error", f"entries from similar work, but nothing says it was read (`pawtrace similar-work declare {paper} --source <link>`)")


def _seed_set_problems(project: Project, snaps: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """A snapshot names the records its scores rest on, with a hash of their data (a mean: its seed set and
    one hash over it; one seed: the run and its own): they must still be there and unchanged, or the
    frozen score no longer reproduces. Snapshots from before one-seed runs were hashed aren't checked for those."""
    store = RunStore(project.runs_dir)
    out: list[tuple[str, str]] = []
    for s in snaps:
        sid = snap_id(s)
        for pid, row in (s.get("panels") or {}).items():
            for what, x in [("headline", row), *((f"sensitivity {x.get('label')!r}", x) for x in row.get("sensitivity") or [])]:
                ss = x.get("seed_set")
                if not ss and not x.get("data_hash"):
                    continue
                runs = (ss.get("runs") if ss else [x.get("run")]) or []
                files = [store.path(pid, rid) for rid in runs]
                have = [json.loads(f.read_text()) if f.exists() else None for f in files]
                gone = [rid for rid, r in zip(runs, have) if r is None]
                if gone:
                    out.append(("warn", f"snapshot {sid}: {pid} {what} rests on records not here: {', '.join(gone)}"))
                elif not ss:
                    if hl.data_hash(have[0]) != x["data_hash"]:
                        out.append(("error", f"snapshot {sid}: the record behind {pid}'s {what} ({runs[0]}) changed since it was frozen"))
                elif hl.seed_set(have)["hash"] != ss.get("hash"):
                    out.append(("error", f"snapshot {sid}: the records behind {pid}'s {what} mean changed since it was frozen"))
    return out


def guard_staged(project: Project) -> list[str]:
    """For a pre-commit hook: what in the staged change must not be committed from here."""
    top = git_top(project.root)
    if top is None:
        return []
    staged = [ln for ln in _git(top, "diff", "--cached", "--name-only", "--no-renames", "-z", check=False).stdout.split("\0") if ln]
    if not staged:
        return []
    out: list[str] = []
    for paper in project.papers():
        prefixes = [r for r in (_rel(project, project.paper_dir(paper)), _rel(project, project.runs_dir / paper)) if r]
        touched = [f for f in staged if any(f == pre or f.startswith(pre + "/") for pre in prefixes)]
        if not touched:
            continue
        lk = lock(project, paper)
        if lk:
            out.append(f"{paper}: {lk['stage']} stage, and {lock_text(lk)} ({'; '.join(lk['reasons'])}); "
                       f"refusing {len(touched)} file(s): {', '.join(touched[:4])}{'…' if len(touched) > 4 else ''}")
        sdir = _rel(project, stages_dir(project, paper))
        for f in touched:
            name = Path(f).name
            if sdir and f.startswith(sdir + "/") and _SNAP_FILE.match(name):
                if _git(top, "cat-file", "-e", f"HEAD:{f}", check=False).returncode == 0:
                    out.append(f"{f}: a frozen snapshot can't change once committed")
            if sdir and f in (f"{sdir}/{EXPOSURES}", f"{sdir}/{SIMILAR_EXPOSURES}"):
                old = _git(top, "show", f"HEAD:{f}", check=False)
                new = _git(top, "show", f":{f}", check=False)
                if old.returncode == 0:
                    before = (yaml.safe_load(old.stdout) or {}).get("exposures") or []
                    after = (yaml.safe_load(new.stdout) or {}).get("exposures") or [] if new.returncode == 0 else []
                    if after[: len(before)] != before:
                        out.append(f"{f}: exposures are append-only")
        with _index_view(project, paper) as view:
            out += [f"{paper}: {p['message']}" for p in frozen_problems(project, paper, view=view)
                    if p["level"] == "error" and "this context has read" not in p["message"]]
    return out


@contextlib.contextmanager
def _index_view(project: Project, paper: str):
    """A copy of ``project`` whose papers folder holds the staged (index) version of ``paper``."""
    top = git_top(project.root)
    rel_papers = _rel(project, project.papers_dir)
    rel_paper = _rel(project, project.paper_dir(paper))
    with tempfile.TemporaryDirectory(prefix="pawtrace-guard-") as tmp:
        if top is None or rel_papers is None or rel_paper is None:
            yield None
            return
        files = [f for f in _git(top, "ls-files", "-z", "--", rel_paper).stdout.split("\0") if f]
        if files:
            subprocess.run(["git", "checkout-index", f"--prefix={tmp}/", "-f", "-z", "--stdin"], cwd=top,
                           input="\0".join(files), capture_output=True, text=True, timeout=60, check=True)
        view = copy.copy(project)
        view.papers_dir = Path(tmp) / rel_papers
        staged = {(top / f).resolve(): Path(tmp) / f for f in files}

        def path(p: str | Path) -> Path:  # a reference, say: its staged version when git has one
            real = project.path(p)
            return staged.get(real.resolve(), real)

        view.path = path  # type: ignore[method-assign]
        yield view


HOOK = """#!/bin/sh
# installed by `pawtrace guard --install`: refuses commits that write into a paper-only or similar-work
# stage from a context that has read what it's built without, or that change a frozen stage snapshot.
# The hooks folder is shared by every worktree, so it finds pawtrace without depending on one of them.
project="$(git rev-parse --show-toplevel)/{rel}"
for py in "$PAWTRACE_PYTHON" "{python}"; do
  if [ -n "$py" ] && [ -x "$py" ] && "$py" -c "import pawtrace" 2>/dev/null; then
    exec "$py" -c "import sys; from pawtrace.cli import main; sys.exit(main(sys.argv[1:]))" guard --staged --project "$project"
  fi
done
if command -v pawtrace >/dev/null 2>&1; then
  exec pawtrace guard --staged --project "$project"
fi
echo "pawtrace guard: can't find pawtrace (set PAWTRACE_PYTHON, or rerun \\`pawtrace guard --install\\`); refusing the commit" >&2
exit 1
"""


def hook_path(project: Project) -> Path | None:
    if git_top(project.root) is None:
        return None
    hooks = Path(_git(project.root, "rev-parse", "--git-path", "hooks").stdout.strip())
    return (hooks if hooks.is_absolute() else (project.root / hooks).resolve()) / "pre-commit"


def hook_installed(project: Project) -> bool:
    p = hook_path(project)
    return bool(p and p.exists() and "pawtrace guard" in p.read_text())


def install_hook(project: Project, python: str) -> Path:
    top = git_top(project.root)
    if top is None:
        raise StageError("the hook needs the project in git")
    path = hook_path(project)
    assert path is not None
    rel = str(project.root.relative_to(top)) if project.root != top else "."
    text = HOOK.format(python=python, rel=rel)
    if path.exists() and "pawtrace guard --install" not in path.read_text():
        raise StageError(f"{path} exists and isn't ours; add this line to it:\n{text.splitlines()[-1]}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


# -- the authors' code -----------------------------------------------------------------


def code_open(project: Project, paper: str, *, url: str | None = None, ref: str | None = None,
              dest: str | None = None) -> dict[str, Any]:
    """Fetch the authors' code into pawtrace's code dir and record the exposure. Refused while this
    branch is in the paper-only stage, and when the paper's policy puts the code off limits."""
    p = Paper(paper, project.paper_dir(paper))
    if not p.spec:
        raise StageError(f"no spec for {paper}")
    policy = p.spec.get("policy") or {}
    ac = policy.get("authors_code") or {}
    url = url or ac.get("url")
    if not url:
        raise StageError(f"{paper}: no URL (set policy.authors_code.url in its spec, or pass --url)")
    if ac.get("use") == "off-limits":
        raise LockError(f"{paper}: policy.authors_code.use is off-limits; changing that is a decision for the spec, not this command")
    for o in policy.get("off_limits") or []:
        if o and str(o).lower() in str(url).lower():
            raise LockError(f"{paper}: {url} matches off-limits source {o!r} in its policy")
    cur = current(project, paper)
    if cur is None:
        raise LockError(f"{paper} isn't staged: freeze its paper-only stage first "
                        f"(`pawtrace stage freeze {paper} --stage paper-only --name first-pass`), then "
                        f"`pawtrace stage open {paper} --stage code` on a new branch")
    if CODE in sealed_from(project, paper):
        raise LockError(f"{paper} is in its {cur['stage']} stage on this branch: freeze it (`pawtrace stage freeze {paper} --name <name>`), "
                        f"then open the code stage on a new branch (`pawtrace stage open {paper} --stage code`) and open the code from there")
    target = Path(dest).expanduser() if dest else code_dir() / paper / re.sub(r"\.git$", "", url.rstrip("/").rsplit("/", 1)[-1])
    top = git_top(project.root)
    if top is not None and target.resolve().is_relative_to(top):
        raise StageError(f"{target} is inside the project's repo; keep the authors' code outside it")
    entry = record_exposure(project, paper, source=url, commit=ref, how="pawtrace code open")
    target.parent.mkdir(parents=True, exist_ok=True)
    if (target / ".git").exists():
        have = _git(target, "remote", "get-url", "origin", check=False).stdout.strip()
        if have != url:
            raise StageError(f"{target} is a clone of {have or 'nothing'}, not {url} (pass --dest; the exposure is recorded anyway)")
        if ref:
            _git(target, "fetch", "-q", "origin", check=False)
    else:
        r = subprocess.run(["git", "clone", "-q", "--", url, str(target)], capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            raise StageError(f"git clone {url} failed (the exposure is recorded anyway):\n{r.stderr.strip()}")
    if ref:
        _git(target, "checkout", "-q", ref)
    commit = _git(target, "rev-parse", "HEAD").stdout.strip()
    path = stages_dir(project, paper) / EXPOSURES
    with folder_lock(path.parent):
        obj = _load(path) or {}
        rows = list(obj.get("exposures") or [])
        mine = next((r for r in reversed(rows) if r == entry), None)  # others may have added theirs meanwhile
        if mine is not None:
            mine["commit"] = commit
            obj["exposures"] = rows
            _write_exposures(path, paper, CODE, obj)
    return {"paper": paper, "url": url, "commit": commit, "path": str(target), "exposure": {**entry, "commit": commit}}


# -- similar work ----------------------------------------------------------------------


def similar_open(project: Project, paper: str, *, source: str | None = None, note: str | None = None) -> dict[str, Any]:
    """Start the search for similar work: record the exposure before anything is read. Refused
    outside the similar-work stage (a late step included)."""
    cur = current(project, paper)
    if cur is None or cur["stage"] != SIMILAR:
        st = stage_label(cur) if cur else "no stage yet"
        how = ("add --late --reason <why>: it builds on the newest snapshot" if cur and stage_rank(cur) > stage_index(SIMILAR)
               else f"freeze paper-only first: `pawtrace stage freeze {paper} --stage paper-only --name <name>`")
        raise LockError(f"{paper} is in {st} on this branch; similar work is looked up in its own stage "
                        f"(`pawtrace stage open {paper} --stage {SIMILAR}` on a new branch; {how})")
    assert_stage_clean(project, paper, "look up similar work for it")
    return similar_declare(project, paper, source=source or "a search for similar work", note=note, how="pawtrace similar-work open")


def assert_not_own_code(project: Project, paper: str, source: str) -> None:
    if is_authors_code(Paper(paper, project.paper_dir(paper)).spec, source):
        raise StageError(f"{source} is {paper}'s own code (policy.authors_code.url): `pawtrace code declare {paper} --source {source}`")


def similar_declare(project: Project, paper: str, *, source: str, note: str | None = None, how: str = "declared") -> dict[str, Any]:
    """Record similar work that was read, from any stage: saying so is never refused."""
    assert_not_own_code(project, paper, source)
    return record_exposure(project, paper, source=source, commit=None, how=how, note=note, kind=SIMILAR)


# -- the report --------------------------------------------------------------------------


def _reported(rep: dict[str, Any]) -> dict[str, bool]:
    """A side analysis's outcome: its reported gates and whether each passed (none is required)."""
    return {name: bool(g.get("pass")) for name, g in (rep.get("gates") or {}).items()}


def score_notes(row: dict[str, Any]) -> list[str]:
    """A panel row's runs left out of the score, and its import warnings, one line each."""
    return [f"left out run {s['run']} (seed {s['seed']}): {s['why']}" for s in row.get("skipped_runs") or []] \
        + list(row.get("import_warnings") or [])


def _seeds(seeds: list[Any]) -> str:
    from .prereg import format_seeds

    try:
        return format_seeds([int(x) for x in seeds])
    except (TypeError, ValueError):
        return ", ".join(map(str, seeds))


def held_note(sc: dict[str, Any] | None) -> str:
    """`` (3 panels held, 14 gates)`` beside a score, or nothing."""
    n, gates = (sc or {}).get("held_panels") or 0, (sc or {}).get("held_gates") or 0
    return f" ({n} panel{'s' * (n != 1)} held, {gates} gate{'s' * (gates != 1)})" if n else ""


def _fmt_score(sc: dict[str, Any] | None) -> str:
    if not sc:
        return "—"
    bad = sc.get("unreadable") or []
    return f"{sc['gates_passed']}/{sc['gates_required']}{held_note(sc)}" + (f" (incomplete: can't read {', '.join(bad)})" if bad else "")


def _in_blind_pass(project: Project, paper: str, cur: dict[str, Any]) -> bool:
    """Marked blind, or similar work not frozen yet while a later stage already is."""
    if cur.get("stage") != SIMILAR or cur.get("late"):
        return False
    return bool(cur.get("blind")) or (not any(s.get("stage") == SIMILAR for s in snapshots(project, paper))
                                      and any(_is_later(s) for s in all_snapshots(project, paper)))


def _shown_snapshots(project: Project, paper: str, cur: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Every branch's snapshots, without the later stages' on a branch doing a blind pass."""
    snaps = all_snapshots(project, paper)
    if cur and _in_blind_pass(project, paper, cur):
        return [s for s in snaps if not _is_later(s)]
    return snaps


def report(project: Project, paper: str) -> dict[str, Any]:
    """Every frozen snapshot of ``paper`` (this tree's and every tagged one), plus this branch's
    live state, side by side; and what each changed against the one it builds on. Refused on a
    branch doing a blind pass: it would show what the later stages found."""
    cur = current(project, paper)
    if cur and _in_blind_pass(project, paper, cur):
        raise LockError(f"{paper}: this branch is doing a blind pass, and the report shows what the later stages found. "
                        "Freeze, then read it from another checkout.")
    snaps = [{**{k: v for k, v in s.items() if not k.startswith("_")}, "inputs": _recorded(s), "gate_rules": _rules_differ(s)} for s in all_snapshots(project, paper)]
    cols = list(snaps)
    if cur is not None:
        p = Paper(paper, project.paper_dir(paper))
        sc = score(project, paper, cur["stage"], legacy=cur.get("base") is None)
        cols.append({"paper": paper, "stage": cur["stage"], "name": "now", "base": cur.get("base"), "live": True,
                     "late": cur.get("late"), "blind": cur.get("blind"),
                     "items": item_hashes(p), "entries": entry_hashes(p), "item_info": item_info(p),
                     "entry_info": entry_info(p), "open_items": p.summary()["open_items"], **sc})
    by_id = {snap_id(c): c for c in cols if not c.get("live")}
    changes = []
    for i, c in enumerate(cols):
        prev = by_id.get(c.get("base") or "")
        if prev is None:  # same stage, the snapshot before it
            same = [d for d in cols[:i] if d.get("stage") == c.get("stage") and not d.get("live")]
            prev = same[-1] if same else None
        changes.append(_diff(prev, c))
    panels = sorted({pid for c in cols for pid in (c.get("panels") or {})})
    return {"paper": paper, "current": cur, "columns": [{k: c.get(k) for k in
            ("stage", "name", "base", "late", "blind", "frozen_at", "commit", "tag", "note", "score", "live", "inputs", "gate_rules") if c.get(k) is not None}
            for c in cols], "panels": {pid: [_panel_cell(c, pid) for c in cols] for pid in panels},
            "changes": changes}


def _panel_cell(c: dict[str, Any], pid: str) -> dict[str, Any] | None:
    row = (c.get("panels") or {}).get(pid)
    if not row:
        return None
    cell = {k: row.get(k) for k in ("run", "n_passed", "n_required", "pass", "failing", "headline", "seeds",
                                     "seeds_passing", "missing_seeds", "sensitivity", "scored", "reported", "carried",
                                     "held", "skipped_runs", "import_warnings", "error") if k in row}
    if row.get("seed_set"):
        cell["runs"] = row["seed_set"].get("runs")
    return cell


def _diff(prev: dict[str, Any] | None, cur: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"of": snap_id(cur), "against": snap_id(prev) if prev else None}
    pi, ci = prev.get("items") or {} if prev else {}, cur.get("items") or {}
    pe, ce = prev.get("entries") or {} if prev else {}, cur.get("entries") or {}
    info = cur.get("entry_info") or {}
    out["items_added"] = sorted(set(ci) - set(pi))
    out["items_changed"] = sorted(k for k in set(ci) & set(pi) if ci[k] != pi[k])
    out["items_removed"] = sorted(set(pi) - set(ci))
    added = sorted(set(ce) - set(pe))
    out["entries_added"] = added
    out["entries_changed"] = sorted(k for k in set(ce) & set(pe) if ce[k] != pe[k])
    by_source: dict[str, int] = {}
    for k in added:
        s = str((info.get(k) or {}).get("source"))
        by_source[s] = by_source.get(s, 0) + 1
    out["added_by_source"] = by_source
    out["revised"] = {k: info[k]["revises"] for k in added if (info.get(k) or {}).get("revises")}
    out["hints"] = {k: info[k]["hint"] for k in added if (info.get(k) or {}).get("hint")}
    popen = set(prev.get("open_items") or []) if prev else set()
    copen = set(cur.get("open_items") or [])
    out["gaps_closed"] = sorted(popen - copen)
    out["gaps_opened"] = sorted(copen - popen) if prev else []
    out["contradicts_paper"] = {k: info[k]["contradicts_paper"] for k in added if (info.get(k) or {}).get("contradicts_paper")}
    items = cur.get("item_info") or {}
    out["on_stated_items"] = sorted(
        k for k in added
        if (items.get(str((info.get(k) or {}).get("item"))) or {}).get("status") == "stated"
        and k not in out["contradicts_paper"]
    ) if prev else []
    if prev:
        pp, cp = prev.get("panels") or {}, cur.get("panels") or {}
        out["panels_moved"] = {pid: [pp.get(pid, {}).get("n_passed"), cp[pid].get("n_passed")]
                               for pid in cp if pp.get(pid, {}).get("n_passed") != cp[pid].get("n_passed")}
    return out


def render_report(rep: dict[str, Any]) -> str:
    paper = rep["paper"]
    cols = rep["columns"]
    lines = [f"<!-- generated by `pawtrace stage report {paper}`; do not edit -->", f"# {paper}: replication stages", ""]
    cur = rep.get("current")
    if cur:
        bits = [f"this branch is in **{stage_label(cur)}**" + (f" ({cur.get('reason')})" if cur.get("late") else "")]
        if cur.get("base"):
            bits.append(f"building on {cur['base']}")
        if cur.get("skipped"):
            bits.append(f"skipped {', '.join(cur['skipped'])} ({cur.get('reason')})")
        if cur.get("deferred"):
            bits.append(f"deferred {', '.join(cur['deferred'])} ({cur.get('reason')})")
        lines += ["; ".join(bits), ""]
    else:
        lines += ["not staged (`pawtrace stage start`)", ""]
    if not cols:
        return "\n".join(lines) + "\n"
    labels = [snap_label(c) for c in cols]
    heads = [x + (" (live)" if c.get("live") else "") for x, c in zip(labels, cols)]
    lines += ["## Scores (required gates passed, the same gates in every stage)", ""]
    lines.append(" → ".join(f"{h} {_fmt_score(c.get('score'))}" for h, c in zip(heads, cols)))
    lines += ["", "| panel | " + " | ".join(heads) + " |", "|---|" + "---|" * len(cols)]
    for pid, cells in rep["panels"].items():
        row = []
        for cell in cells:
            if not cell:
                row.append("—")
            elif cell.get("error"):
                row.append("can't be read")
            elif cell.get("held"):
                row.append(f"held for a person's check of its figure values, not in the total ({cell.get('n_required')} gates)")
            elif cell.get("missing_seeds"):
                row.append(f"missing seeds {_seeds(cell['missing_seeds'])} (0/{cell.get('n_required')})")
            elif cell.get("run") is None and not cell.get("runs"):
                row.append(f"no run (0/{cell.get('n_required')})")
            else:
                txt = f"{cell['n_passed']}/{cell['n_required']}" + (" PASS" if cell.get("pass") else "")
                if cell.get("scored") is False:
                    got = ", ".join(f"{g} {'yes' if ok else 'no'}" for g, ok in (cell.get("reported") or {}).items())
                    txt = f"side analysis, not in the total: {got or 'no gates'}"
                if cell.get("runs"):
                    txt += f" (mean of {len(cell['runs'])} seeds; {cell.get('seeds_passing')} pass alone)"
                if cell.get("carried"):
                    txt += f" (carried from {cell['carried']}, not rerun)"
                row.append(txt)
        lines.append(f"| {pid} | " + " | ".join(row) + " |")
    lines += ["| **total** | " + " | ".join(_fmt_score(c.get("score")) for c in cols) + " |", ""]
    old = [x for x, c in zip(labels, cols) if c.get("inputs") == "not recorded"]
    if old:
        lines += [f"References, seeds and headline at the freeze: not recorded for {', '.join(old)} (frozen before pawtrace "
                  "kept them), so nothing can say whether they changed since.", ""]
    other = [f"{x} ({c['gate_rules']})" for x, c in zip(labels, cols) if c.get("gate_rules")]
    if other:
        lines += [f"Scored by other gate rules: {'; '.join(other)}. A score that differs on the same data can come from that "
                  "alone (docs/design.md § Gate rules).", ""]
    sens = [(h, pid, x) for pid, cells in rep["panels"].items() for h, cell in zip(heads, cells)
            for x in ((cell or {}).get("sensitivity") or [])]
    if sens:
        lines += ["## Sensitivity readings (beside the headline, not in the score)", "",
                  "Each checked on the gates of the series it holds.", "",
                  "| snapshot | panel | reading | seeds | gates it holds |", "|---|---|---|---|---|"]
        for h, pid, x in sens:
            seeds = (x.get("seed_set") or {}).get("seeds") or ([x["seed"]] if x.get("seed") is not None else [])
            how = f"mean of {_seeds(seeds)}" if x.get("combine") == "mean" else _seeds(seeds) or "—"
            lines.append(f"| {h} | {pid} | {x.get('label')} | {how} | {x.get('n_passed')}/{x.get('n_required')}"
                         + (" PASS" if x.get("pass") else "") + " |")
        lines.append("")
    notes = [f"- {h}, {pid}: {x}" for pid, cells in rep["panels"].items() for h, cell in zip(heads, cells) if cell
             for x in score_notes(cell)]
    if notes:
        lines += ["## Runs left out, and imports nothing could check", "", *notes, ""]
    lines += ["## What each stage changed", ""]
    for label, ch in zip(labels, rep["changes"]):
        lines.append(f"### {label}" + (f" (against {ch['against']})" if ch["against"] else " (first snapshot)"))
        lines.append("")
        rows = [
            ("gaps closed", ch["gaps_closed"]), ("gaps opened", ch["gaps_opened"]),
            ("items added", ch["items_added"]), ("items changed", ch["items_changed"]),
            ("items removed", ch["items_removed"]),
            ("ledger entries added", [f"{k} (revises {', '.join(v)})" if (v := ch["revised"].get(k)) else k for k in ch["entries_added"]]),
            ("ledger entries changed", ch["entries_changed"]),
            ("entries on items the paper states (check: do they disagree?)", ch["on_stated_items"]),
        ]
        if ch["against"] is None:
            rows = [r for r in rows if r[0] in ("items added", "ledger entries added")]
            rows = [(k, [f"{len(v)}"] if v else []) for k, v in rows]
        for what, xs in rows:
            if xs:
                lines.append(f"- {what}: {', '.join(xs)}")
        if ch["added_by_source"] and ch["against"]:
            lines.append("- new entries by source: " + ", ".join(f"{k} {v}" for k, v in sorted(ch["added_by_source"].items())))
        if ch["hints"] and ch["against"]:
            lines.append("- where the hints came from:")
            lines += [f"  - {k}: {h.get('relation')}, {h.get('link')} ({h.get('license')})" for k, hs in ch["hints"].items() for h in hs]
        for pid, (a, b) in (ch.get("panels_moved") or {}).items():
            lines.append(f"- {pid}: {a} → {b} gates")
        if ch["contradicts_paper"]:
            lines.append("- **where the source disagrees with the paper:**")
            lines += [f"  - {k}: {v}" for k, v in ch["contradicts_paper"].items()]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def stage_scores(project: Project, paper: str) -> list[dict[str, Any]]:
    """One score per stage for an overview: each stage's newest snapshot, on any branch, in order."""
    last: dict[str, dict[str, Any]] = {}
    for s in _shown_snapshots(project, paper, current(project, paper)):
        last[stage_label(s)] = s
    return [{"stage": s.get("stage"), "label": label, "how": "late" if s.get("late") else "blind" if s.get("blind") else None, "name": s.get("name"),
             "score": s.get("score")} for label, s in last.items()]


def unpushed_tags(project: Project, paper: str) -> set[str] | None:
    """The paper's snapshot tags whose commit is on no remote branch this clone knows of; None without
    git. Reads the clone only, never the network: a push made from another clone shows after a fetch,
    and whether the tag itself went along with its commit can't be seen."""
    top = git_top(project.root)
    if top is None:
        return None
    r = _git(top, "for-each-ref", "--format=%(refname:short) %(objectname) %(*objectname)", f"refs/tags/{tag_name(paper, '', '').rstrip('/')}/", check=False)
    at = {row[0]: row[-1] for row in map(str.split, r.stdout.splitlines())}
    if r.returncode != 0:
        return None
    if not at:
        return set()
    r = _git(top, "rev-list", *sorted(set(at.values())), "--not", "--remotes", check=False)
    if r.returncode != 0:
        return None
    local = set(r.stdout.split())
    return {tag for tag, commit in at.items() if commit in local}


def push_hint(project: Project, tag: str) -> dict[str, Any]:
    """How to share the snapshot just frozen: ``{remote, url, remotes, command}``. pawtrace never pushes.
    ``remote`` is the only one there is, or the one git is told to push to (``branch.<name>.pushRemote``,
    ``remote.pushDefault``). With several and none chosen it's None and the command says ``<remote>``:
    one may be public, so we don't guess. ``command`` is None without a remote."""
    top = git_top(project.root)
    assert top is not None

    def ask(*args: str) -> str:
        return _git(top, *args, check=False).stdout.strip()

    names = ask("remote").split()
    if not names:
        return {"remote": None, "url": None, "remotes": [], "command": None}
    branch = ask("branch", "--show-current")
    chosen = (ask("config", f"branch.{branch}.pushRemote") if branch else "") or ask("config", "remote.pushDefault")
    remote = chosen if chosen in names else names[0] if len(names) == 1 else None
    refs = f"{branch} {tag}" if branch else tag   # a detached HEAD has no branch to push
    return {"remote": remote, "url": ask("remote", "get-url", "--push", remote) if remote else None, "remotes": names,
            "command": f"git push {remote or '<remote>'} {refs}"}


def push_text(hint: dict[str, Any]) -> str:
    if hint["command"] is None:
        return "this snapshot is only on this machine: the repo has no remote to push it to"
    if hint["remote"]:
        return f"not pushed yet: `{hint['command']}` shares it ({hint['url']})"
    return f"not pushed yet: `{hint['command']}` shares it (remotes: {', '.join(hint['remotes'])})"


def status(project: Project, paper: str) -> dict[str, Any]:
    cur = current(project, paper)
    snaps = _shown_snapshots(project, paper, cur)
    local = unpushed_tags(project, paper)
    lk = lock(project, paper)
    return {
        "paper": paper, "staged": cur is not None, "current": cur,
        "snapshots": [{"id": snap_id(s), **{k: True for k in ("late", "blind") if s.get(k)}, "label": snap_label(s),
                       "frozen_at": s.get("frozen_at"), "commit": s.get("commit"), "tag": s.get("tag"),
                       "score": s.get("score"), "inputs": _recorded(s), "gate_rules": _rules_differ(s), "here": "_file" in s,
                       "unpushed": None if local is None else s.get("tag") in local} for s in snaps],
        "exposures": exposures(project, paper),
        "exposed_here": exposure_reasons(project, paper),
        "similar_work": exposures(project, paper, SIMILAR),
        "similar_work_here": exposure_reasons(project, paper, SIMILAR),
        "blind": bool(cur and _in_blind_pass(project, paper, cur)),   # later stages' scores are left out
        "lock": lk,
        "paper_only_locked": bool(lk and lk["stage"] == PAPER_ONLY),
    }
