"""Replication stages: how far the paper alone gets, then the authors' code, then the authors.

A replication goes through stages, each scored on the same gates::

    paper-only   built from the paper (+ its open supplement) by someone who has never seen the authors' code
    code         + the authors' published code (where its license and the project's rules allow)
    authors      + answers from the authors, only for what the earlier stages couldn't settle

Not to be confused with the workflow stages of ``pawtrace tui`` (intake … audit): those say how
far the work has got; these say what information the work had.

Files, all under ``papers/<paper>/stages/`` and written by the tool (never by hand)::

    current.yaml                  # the stage this branch is working in, and the snapshot it builds on
      stage, base: <stage>/<name> | null, opened_at, skipped?: [...], deferred?: [...], reason?, history: [...]
    <stage>--<name>.yaml          # a frozen snapshot (`pawtrace stage freeze`): committed and tagged
      paper, stage, name, base, frozen_at, actor?, commit, tag, note?,
      items: {id: hash}, entries: {id: hash}, questions: {id: hash},
      item_info: {id: {status, stage?}}, entry_info: {id: {item, type, source, status, stage?, revises?, contradicts_paper?}},
      open_items: [...], panels: {panel: {gates_hash, configs: {name: hash}, run?, seed?, n_passed, n_required, pass?,
                                          headline?: mean, seeds?, seed_set?, seeds_passing?, spread?, missing_seeds?,
                                          sensitivity?: [{label, n_passed, n_required, pass, skipped, ...}]}},
      score: {gates_passed, gates_required, panels_passed, panels_run, panels, side_panels?}, hash
    exposures.yaml                # who read the authors' code, what, when (append-only)

**Frozen means immutable.** A snapshot records hashes of every spec item, ledger entry, author
question and panel gate config, the commit it was taken at, and a git tag on the commit that adds
it. Once a later stage opens on top of it (``current.yaml: base``), lint refuses any change to what
it froze: later stages add new items and entries (``stage: code``) that point back with
``revises: [<entry id>]``, and record where the code disagrees with the paper with
``contradicts_paper: "<what each says>"``. Gates can't change across stages, so the scores line
up: ``paper-only 12/20 → code 16/20 → authors 19/20``. Snapshots of the stage still open may
follow each other (a first pass, then a best effort); only earlier stages are locked.

**The clean-room lock.** Opening the authors' code (``pawtrace code open``) or saying it was read
(``pawtrace code declare``) records an *exposure* in three places: ``exposures.yaml`` (tracked, so
every branch that grows from it carries it, and git history keeps it after a delete), a marker in
this worktree's git dir, and, when ``PAWTRACE_ACTOR`` is set, a marker for that actor in
pawtrace's state dir. While a paper's branch is in the ``paper-only`` stage, any of those makes
pawtrace refuse to record runs, check runs, freeze, lint clean or (with the hook from
``pawtrace guard --install``) commit that paper's files. ``code open`` itself refuses while the
branch is still in ``paper-only``: freeze it and open the ``code`` stage first.

What it can't see: code read some other way (a browser, a web fetch, a clone made by hand, a
colleague's summary) until someone declares it, and an agent that moves to a fresh worktree with
no ``PAWTRACE_ACTOR``. Those need the harness (a hook that refuses clones of the authors' URLs) or
people.
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml

from .data import PanelData
from .panel import Panel
from .project import Project, git_top
from . import headline as hl
from .runs import RunStore, config_hash, is_sensitivity, meaningful, now, wiring_names
from .spec import Paper

STAGE_ORDER = ("paper-only", "code", "authors")
STAGES_DIR = "stages"
CURRENT = "current.yaml"
EXPOSURES = "exposures.yaml"
TAG_PREFIX = "pawtrace"
_NAME = re.compile(r"^[a-z0-9][a-z0-9.-]*$")
_SNAP_FILE = re.compile(r"^(?P<stage>[a-z-]+)--(?P<name>[a-z0-9][a-z0-9.-]*)\.yaml$")
_Q_CORE = ("id", "question", "why", "items", "panels")   # what a question asked; answers may come in later stages
HEADER = "# {what}: written by `pawtrace {cmd}`; do not edit.\n"


class StageError(ValueError):
    pass


class LockError(StageError):
    """A paper-only write from a context that has read the authors' code."""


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
    obj = yaml.safe_load(path.read_text()) or {}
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


def _order(rec: dict[str, Any]) -> tuple[int, str]:
    st = rec.get("stage")
    return (STAGE_ORDER.index(st) if st in STAGE_ORDER else 99, str(rec.get("frozen_at") or ""))


def tagged_snapshots(project: Project, paper: str) -> list[dict[str, Any]]:
    """Snapshot records reachable from tags (``pawtrace/<paper>/<stage>/<name>``): every branch's."""
    top = git_top(project.root)
    rel_dir = _rel(project, stages_dir(project, paper))
    if top is None or rel_dir is None:
        return []
    tags = _git(top, "tag", "-l", f"{TAG_PREFIX}/{paper}/*", check=False).stdout.split()
    out = []
    for t in tags:
        parts = t.split("/")
        if len(parts) != 4:
            continue
        _, _, stage, name = parts
        r = _git(top, "show", f"{t}:{rel_dir}/{stage}--{name}.yaml", check=False)
        if r.returncode != 0:
            continue
        rec = yaml.safe_load(r.stdout) or {}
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
            row.update({"run": r["id"], "seed": r.get("seed")})
        row.update(_verdict(rep))
        row["skipped"] = sorted(rep.get("skipped") or {})
        row["metrics"] = _scalars(rep.get("metrics"))
        out.append(row)
    return out


def score(project: Project, paper: str, stage: str, *, legacy: bool, config: str | None = None,
          seed: int | None = None) -> dict[str, Any]:
    """Per-panel gate score of ``stage``: the panel's headline in that stage, judged by the
    panel's gates now (re-evaluated on the stored data, so every stage is judged by the same gates).

    Which records: meaningful ones (no wiring checks, no ``role: sensitivity``) recorded in that
    stage, of one config: ``config``, else the panel's default (``run.default_config`` else
    ``adopted``, so a deviation under test doesn't count); a panel without that config falls back to
    its default. A run counts when its config name matches; an import when it names that config
    (``pawtrace import --config``). Imports that name none (from before ``--config``) count too, as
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
    ``side_panels`` says how many there are."""
    store = RunStore(project.runs_dir)
    panels: dict[str, Any] = {}
    tot_pass = tot_req = n_pass = n_run = n_side = 0
    for pid in project.panel_ids(paper):
        row: dict[str, Any] = {}
        try:
            panel = Panel.load(project, pid)
        except Exception as exc:  # noqa: BLE001 - a broken panel shows in lint
            panels[pid] = {"error": str(exc), "n_passed": 0, "n_required": 0}
            continue
        row["gates_hash"] = panel.check_hash()
        row["configs"] = panel_configs(panel)
        counts = panel.scored()
        if not counts:
            row["scored"] = False
            n_side += 1
        default = config if config and config in panel.configs() else panel.default_config_name()
        mode = "first-seed" if seed is not None else panel.headline()
        want_seed = seed if seed is not None else panel.seeds()[0]
        row["config"] = default
        all_recs = [r for r in meaningful(store.list(pid), wiring_names(project, pid))
                    if _stage_of_record(r) == stage or (legacy and not _stage_of_record(r))]
        heads = [r for r in all_recs if not is_sensitivity(r)]
        # unnamed imports (from before `import --config`) count as before, until the panel has a
        # named import in this stage; from then on only named records do, panel-wide
        legacy_imports = not any(_named_import(r) for r in heads)
        cands = [
            r for r in heads
            if default is None or r.get("config_name") == default
            or (legacy_imports and r.get("source") == "import" and r.get("config_name") is None)
        ]
        n_required = sum(1 for g in (panel.gate_cfg().get("gates") or {}).values() if (g or {}).get("required", True))
        if mode == "mean":
            seeds = panel.seeds()
            row.update({"headline": "mean", "seeds": seeds, "n_required": n_required, "n_passed": 0})
            per = {s: _pick([r for r in cands if _on_seed(r, s)]) for s in seeds}
            missing = [s for s in seeds if per[s] is None]
            if missing and len(missing) < len(seeds):
                row["missing_seeds"] = missing
            elif not missing:
                chosen = [per[s] for s in seeds]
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
            recs = [r for r in cands if r.get("seed") is None or int(r["seed"]) == want_seed]
            row["n_required"] = n_required
            row["n_passed"] = 0
            rec = _pick(recs)
            if rec is not None:
                rep = panel.check(PanelData.from_json(rec["data"])).to_json()
                row.update({"run": rec["id"], "seed": rec.get("seed"), "config": rec.get("config_name"), **_verdict(rep)})
                if not counts:
                    row["reported"] = _reported(rep)
                n_run += counts
                n_pass += counts and bool(rep["pass"])
        sens = [r for r in all_recs if is_sensitivity(r)]
        if sens:
            row["sensitivity"] = _sensitivity_rows(panel, sens, mode, want_seed)
        tot_pass += row["n_passed"]
        tot_req += row["n_required"]
        panels[pid] = row
    totals = {"gates_passed": tot_pass, "gates_required": tot_req, "panels_passed": n_pass,
              "panels_run": n_run, "panels": len(panels) - n_side}
    if n_side:
        totals["side_panels"] = n_side
    return {"panels": panels, "score": totals}


# -- exposure: who has read the authors' code ------------------------------------------


def exposures(project: Project, paper: str) -> list[dict[str, Any]]:
    obj = _load(stages_dir(project, paper) / EXPOSURES) or {}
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
                    note: str | None = None) -> dict[str, Any]:
    """Record that this context has read ``source`` (the authors' code) — in all three places."""
    top = git_top(project.root)
    branch = None
    if top is not None:
        r = _git(project.root, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        branch = r.stdout.strip() or None
    entry: dict[str, Any] = {"at": now(), "source": source, "commit": commit, "how": how,
                             "actor": actor(), "branch": branch, "worktree": str(top or project.root)}
    if note:
        entry["note"] = note
    path = stages_dir(project, paper) / EXPOSURES
    obj = _load(path) or {}
    obj.setdefault("paper", paper)
    obj["exposures"] = list(obj.get("exposures") or []) + [entry]
    _write(path, HEADER.format(what=f"authors'-code exposures for {paper}", cmd="code open / code declare")
           + "# Append-only: anything in a paper-only stage is refused from a context listed here.\n", obj)
    marker = {"key": _marker_key(project, paper), "paper": paper, **entry}
    gd = _git_dir(project)
    if gd is not None:
        _append_jsonl(gd / "pawtrace-exposures.jsonl", marker)
    if actor():
        _append_jsonl(state_dir() / "exposures.jsonl", marker)
    return entry


def exposure_reasons(project: Project, paper: str) -> list[str]:
    """Why this context counts as having read ``paper``'s authors' code ([] = clean as far as we can see)."""
    out: list[str] = []
    ex = exposures(project, paper)
    if ex:
        last = ex[-1]
        out.append(f"{STAGES_DIR}/{EXPOSURES} lists {len(ex)} exposure(s), latest {last.get('source')} ({last.get('how')}, {last.get('at')})")
    rel = _rel(project, stages_dir(project, paper) / EXPOSURES)
    if rel is not None and not ex:
        top = git_top(project.root)
        r = _git(top, "log", "-1", "--format=%h %cs", "HEAD", "--", rel, check=False) if top else None
        if r is not None and r.returncode == 0 and r.stdout.strip():
            out.append(f"this branch's history has an exposure record ({r.stdout.strip()}), since removed")
    key = _marker_key(project, paper)
    gd = _git_dir(project)
    if gd is not None:
        hits = [m for m in _read_jsonl(gd / "pawtrace-exposures.jsonl") if m.get("key") == key]
        if hits:
            out.append(f"this worktree opened {hits[-1].get('source')} ({hits[-1].get('at')})")
    who = actor()
    if who:
        hits = [m for m in _read_jsonl(state_dir() / "exposures.jsonl")
                if m.get("actor") == who and m.get("paper") == paper]
        if hits:
            out.append(f"actor {who} opened {hits[-1].get('source')} ({hits[-1].get('at')})")
    return out


def _ever_committed(project: Project, path: Path) -> bool:
    """``path`` was in some commit of this branch's history (it may be gone now)."""
    top, rel = git_top(project.root), _rel(project, path)
    if top is None or rel is None:
        return False
    r = _git(top, "log", "-1", "--format=%h", "HEAD", "--", rel, check=False)
    return r.returncode == 0 and bool(r.stdout.strip())


def paper_only_open(project: Project, paper: str) -> bool:
    """This branch is in ``paper``'s paper-only stage. A ``current.yaml`` deleted after it was
    committed counts as paper-only too, so deleting it doesn't lift the lock."""
    cur = current(project, paper)
    if cur is None:
        return _ever_committed(project, stages_dir(project, paper) / CURRENT)
    return cur.get("stage") == "paper-only"


def lock_reasons(project: Project, paper: str) -> list[str]:
    """Non-empty when a write into ``paper``'s paper-only stage must be refused from here."""
    if not paper_only_open(project, paper):
        return []
    return exposure_reasons(project, paper)


def assert_paper_only_clean(project: Project, paper: str, what: str) -> None:
    reasons = lock_reasons(project, paper)
    if reasons:
        raise LockError(
            f"{paper} is in its paper-only stage and this context has read the authors' code, so it can't {what}:\n  "
            + "\n  ".join(reasons)
            + "\nThe paper-only stage is for someone who has never seen the code. Work on the code stage instead "
            "(`pawtrace stage freeze` from a clean context, then `pawtrace stage open <paper> code` on a new branch)."
        )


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
    if not project.paper_dir(paper).is_dir():
        raise StageError(f"no paper {paper!r}")
    if idx and not reason:
        raise StageError(f"starting {paper} at {stage} defers {', '.join(STAGE_ORDER[:idx])}: say why with --reason")
    if stage == "paper-only":
        assert_paper_only_clean_fresh(project, paper)
        used = [str(e.get("id")) for e in Paper(paper, project.paper_dir(paper)).entries if e.get("source") == "authors-code"]
        if used:
            raise StageError(f"{paper}'s ledger already uses the authors' code ({', '.join(used[:5])}): it can't start in "
                             f"paper-only; start it at code with --reason (its paper-only stage is deferred)")
    cur: dict[str, Any] = {"paper": paper, "stage": stage, "base": None, "opened_at": now()}
    if idx:
        cur["deferred"] = list(STAGE_ORDER[:idx])
        cur["reason"] = reason
    cur["history"] = [{k: old.get(k) for k in ("stage", "opened_at") if old.get(k)}] if old else []
    _write(path, HEADER.format(what=f"replication stage of {paper} on this branch", cmd="stage start / stage open"), cur)
    return path, cur


def assert_paper_only_clean_fresh(project: Project, paper: str) -> None:
    reasons = exposure_reasons(project, paper)
    if reasons:
        raise LockError(f"{paper}: this context has read the authors' code, so it can't start a paper-only stage:\n  " + "\n  ".join(reasons))


def open_stage(project: Project, paper: str, stage: str, *, base: str | None = None,
               reason: str | None = None) -> tuple[Path, dict[str, Any]]:
    """Move this branch to a later stage, building on a frozen snapshot of the current one."""
    cur = current(project, paper)
    if not cur:
        raise StageError(f"{paper} isn't staged: `pawtrace stage start {paper}` (or freeze with --stage paper-only)")
    new_idx, cur_idx = stage_index(stage), stage_index(cur["stage"])
    if new_idx <= cur_idx:
        raise StageError(f"{paper} is in {cur['stage']}; stages only move on ({' → '.join(STAGE_ORDER)})")
    snaps = [s for s in snapshots(project, paper) if s.get("stage") == cur["stage"]]
    if base is None:
        if not snaps:
            raise StageError(f"{paper}: freeze the {cur['stage']} stage first (`pawtrace stage freeze {paper} --name <name>`)")
        base = snap_id(sorted(snaps, key=lambda s: str(s.get("frozen_at") or ""))[-1])
    chain = base_chain(project, paper, base)
    head = chain[-1]
    if head.get("stage") != cur["stage"]:
        raise StageError(f"{paper}: base {base} is a {head.get('stage')} snapshot, but this branch is in {cur['stage']}")
    if record_hash(head) != head.get("hash"):
        raise StageError(f"{paper}: snapshot {base} was edited after it was frozen")
    top = git_top(project.root)
    if top is not None and head.get("commit"):
        if _git(top, "merge-base", "--is-ancestor", str(head["commit"]), "HEAD", check=False).returncode != 0:
            raise StageError(f"{paper}: snapshot {base} was taken at {str(head['commit'])[:12]}, which isn't in this branch's history")
    skipped = list(STAGE_ORDER[cur_idx + 1:new_idx])
    if skipped and not reason:
        raise StageError(f"opening {stage} skips {', '.join(skipped)}: say why with --reason (e.g. no code was published)")
    history = list(cur.get("history") or []) + [{k: cur.get(k) for k in ("stage", "base", "opened_at") if cur.get(k) is not None}]
    new: dict[str, Any] = {"paper": paper, "stage": stage, "base": base, "opened_at": now()}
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
        assert_paper_only_clean_fresh(project, paper)
        cur = {"paper": paper, "stage": "paper-only", "base": None, "opened_at": when or now(), "history": []}
        started = True
    if stage and stage != cur["stage"]:
        raise StageError(f"{paper} is in {cur['stage']} on this branch, not {stage}")
    st = cur["stage"]
    if st == "paper-only":
        assert_paper_only_clean(project, paper, "freeze its paper-only stage")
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
    sc = score(project, paper, st, legacy=legacy, config=config, seed=seed)
    partial = {pid: row["missing_seeds"] for pid, row in sc["panels"].items()
               if row.get("missing_seeds") and row.get("scored") is not False}
    if partial:
        raise StageError(f"{paper}: a mean headline needs a record on every listed seed; missing:\n  "
                         + "\n  ".join(f"{pid}: seeds {', '.join(map(str, ms))}" for pid, ms in partial.items())
                         + "\n(record them, list fewer seeds in run.seeds, or freeze one seed with --seed)")
    rec: dict[str, Any] = {
        "paper": paper, "stage": st, "name": name, "base": cur.get("base"),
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
    ex = exposures(cp, paper)
    if cur is None:
        if snaps or _ever_committed(project, stages_dir(project, paper) / CURRENT):
            add("error", f"{STAGES_DIR}/{CURRENT} was deleted; restore it (stages only move on, with `pawtrace stage open`)")
            reasons = lock_reasons(project, paper)
            if reasons:
                add("error", "in the paper-only stage, but this context has read the authors' code: " + "; ".join(reasons))
        if ex:
            add("warn", "the authors' code was opened for this paper, but the paper isn't staged: nothing locks its paper-only work")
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

    stage = cur["stage"]
    try:
        chain = base_chain(cp, paper, cur.get("base"))
    except StageError as exc:
        add("error", str(exc))
        chain = []
    if chain and stage_index(chain[-1].get("stage", "paper-only")) >= stage_index(stage):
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
        now_cfg = panel_configs(panel)
        for cname, h in (fp.get("configs") or {}).items():
            if now_cfg.get(cname) != h:
                add("error", f"panel {pid}: config {cname} is frozen in {sid}; add a new config for {stage} instead")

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
        cp = e.get("contradicts_paper")
        if cp is not None and not (isinstance(cp, str) and cp.strip()):
            add("warn", f"ledger {e.get('id')}: contradicts_paper should say what the paper says and what the source does")

    if stage == "paper-only":
        for e in p.entries:
            if e.get("source") == "authors-code":
                add("error", f"ledger {e.get('id')}: source authors-code in the paper-only stage "
                             "(start the paper at code with --reason, or move the entry to a code-stage branch)")
    reasons = lock_reasons(project, paper)
    if reasons:
        add("error", "in the paper-only stage, but this context has read the authors' code: " + "; ".join(reasons))
    return out


def _seed_set_problems(project: Project, snaps: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """A snapshot's mean headline names its seed set (record ids + a hash over their data): the
    records must still be there and unchanged, or the frozen score no longer reproduces."""
    store = RunStore(project.runs_dir)
    out: list[tuple[str, str]] = []
    cache: dict[str, dict[str, dict[str, Any]]] = {}
    for s in snaps:
        sid = snap_id(s)
        for pid, row in (s.get("panels") or {}).items():
            sets = [("headline", row.get("seed_set"))]
            sets += [(f"sensitivity {x.get('label')!r}", x.get("seed_set")) for x in row.get("sensitivity") or []]
            for what, ss in sets:
                if not ss:
                    continue
                if pid not in cache:
                    cache[pid] = {r["id"]: r for r in store.list(pid)}
                have = [cache[pid].get(rid) for rid in ss.get("runs") or []]
                gone = [rid for rid, r in zip(ss.get("runs") or [], have) if r is None]
                if gone:
                    out.append(("warn", f"snapshot {sid}: {pid} {what} rests on records not here: {', '.join(gone)}"))
                elif hl.seed_set(have)["hash"] != ss.get("hash"):
                    out.append(("error", f"snapshot {sid}: the records behind {pid}'s {what} mean changed since it was frozen"))
    return out


def guard_staged(project: Project) -> list[str]:
    """For a pre-commit hook: what in the staged change must not be committed from here."""
    top = git_top(project.root)
    if top is None:
        return []
    staged = [ln for ln in _git(top, "diff", "--cached", "--name-only", "-z", check=False).stdout.split("\0") if ln]
    if not staged:
        return []
    out: list[str] = []
    for paper in project.papers():
        prefixes = [r for r in (_rel(project, project.paper_dir(paper)), _rel(project, project.runs_dir / paper)) if r]
        touched = [f for f in staged if any(f == pre or f.startswith(pre + "/") for pre in prefixes)]
        if not touched:
            continue
        reasons = lock_reasons(project, paper)
        if reasons:
            out.append(f"{paper}: paper-only stage, and this context has read the authors' code ({'; '.join(reasons)}); "
                       f"refusing {len(touched)} file(s): {', '.join(touched[:4])}{'…' if len(touched) > 4 else ''}")
        sdir = _rel(project, stages_dir(project, paper))
        for f in touched:
            name = Path(f).name
            if sdir and f.startswith(sdir + "/") and _SNAP_FILE.match(name):
                if _git(top, "cat-file", "-e", f"HEAD:{f}", check=False).returncode == 0:
                    out.append(f"{f}: a frozen snapshot can't change once committed")
            if sdir and f == f"{sdir}/{EXPOSURES}":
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
        yield view


HOOK = """#!/bin/sh
# installed by `pawtrace guard --install`: refuses commits that write into a paper-only stage from a
# context that has read the authors' code, or that change a frozen stage snapshot.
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
                        f"`pawtrace stage open {paper} code` on a new branch")
    if cur["stage"] == "paper-only":
        raise LockError(f"{paper} is in its paper-only stage on this branch: freeze it (`pawtrace stage freeze {paper} --name <name>`), "
                        f"then open the code stage on a new branch (`pawtrace stage open {paper} code`) and open the code from there")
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
    obj = _load(path) or {}
    rows = list(obj.get("exposures") or [])
    if rows and rows[-1].get("at") == entry["at"]:
        rows[-1]["commit"] = commit
        obj["exposures"] = rows
        _write(path, HEADER.format(what=f"authors'-code exposures for {paper}", cmd="code open / code declare")
               + "# Append-only: anything in a paper-only stage is refused from a context listed here.\n", obj)
    return {"paper": paper, "url": url, "commit": commit, "path": str(target), "exposure": {**entry, "commit": commit}}


# -- the report --------------------------------------------------------------------------


def _reported(rep: dict[str, Any]) -> dict[str, bool]:
    """A side analysis's outcome: its reported gates and whether each passed (none is required)."""
    return {name: bool(g.get("pass")) for name, g in (rep.get("gates") or {}).items()}


def _seeds(seeds: list[Any]) -> str:
    from .prereg import format_seeds

    try:
        return format_seeds([int(x) for x in seeds])
    except (TypeError, ValueError):
        return ", ".join(map(str, seeds))


def _fmt_score(sc: dict[str, Any] | None) -> str:
    if not sc:
        return "—"
    return f"{sc['gates_passed']}/{sc['gates_required']}"


def report(project: Project, paper: str) -> dict[str, Any]:
    """Every frozen snapshot of ``paper`` (this tree's and every tagged one), plus this branch's
    live state, side by side; and what each changed against the one it builds on."""
    snaps = [{k: v for k, v in s.items() if not k.startswith("_")} for s in all_snapshots(project, paper)]
    cur = current(project, paper)
    cols = list(snaps)
    if cur is not None:
        p = Paper(paper, project.paper_dir(paper))
        sc = score(project, paper, cur["stage"], legacy=cur.get("base") is None)
        cols.append({"paper": paper, "stage": cur["stage"], "name": "now", "base": cur.get("base"), "live": True,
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
            ("stage", "name", "base", "frozen_at", "commit", "tag", "note", "score", "live") if c.get(k) is not None}
            for c in cols], "panels": {pid: [_panel_cell(c, pid) for c in cols] for pid in panels},
            "changes": changes}


def _panel_cell(c: dict[str, Any], pid: str) -> dict[str, Any] | None:
    row = (c.get("panels") or {}).get(pid)
    if not row:
        return None
    cell = {k: row.get(k) for k in ("run", "n_passed", "n_required", "pass", "failing", "headline", "seeds",
                                     "seeds_passing", "missing_seeds", "sensitivity", "scored", "reported") if k in row}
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
        bits = [f"this branch is in **{cur['stage']}**"]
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
    heads = [f"{c['stage']}/{c['name']}" + (" (live)" if c.get("live") else "") for c in cols]
    lines += ["## Scores (required gates passed, the same gates in every stage)", ""]
    lines.append(" → ".join(f"{h} {_fmt_score(c.get('score'))}" for h, c in zip(heads, cols)))
    lines += ["", "| panel | " + " | ".join(heads) + " |", "|---|" + "---|" * len(cols)]
    for pid, cells in rep["panels"].items():
        row = []
        for cell in cells:
            if not cell:
                row.append("—")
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
                row.append(txt)
        lines.append(f"| {pid} | " + " | ".join(row) + " |")
    lines += ["| **total** | " + " | ".join(_fmt_score(c.get("score")) for c in cols) + " |", ""]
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
    lines += ["## What each stage changed", ""]
    for ch in rep["changes"]:
        lines.append(f"### {ch['of']}" + (f" (against {ch['against']})" if ch["against"] else " (first snapshot)"))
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
        for label, xs in rows:
            if xs:
                lines.append(f"- {label}: {', '.join(xs)}")
        if ch["added_by_source"] and ch["against"]:
            lines.append("- new entries by source: " + ", ".join(f"{k} {v}" for k, v in sorted(ch["added_by_source"].items())))
        for pid, (a, b) in (ch.get("panels_moved") or {}).items():
            lines.append(f"- {pid}: {a} → {b} gates")
        if ch["contradicts_paper"]:
            lines.append("- **where the source disagrees with the paper:**")
            lines += [f"  - {k}: {v}" for k, v in ch["contradicts_paper"].items()]
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def status(project: Project, paper: str) -> dict[str, Any]:
    cur = current(project, paper)
    snaps = all_snapshots(project, paper)
    return {
        "paper": paper, "staged": cur is not None, "current": cur,
        "snapshots": [{"id": snap_id(s), "frozen_at": s.get("frozen_at"), "commit": s.get("commit"), "tag": s.get("tag"),
                       "score": s.get("score"), "here": "_file" in s} for s in snaps],
        "exposures": exposures(project, paper),
        "exposed_here": exposure_reasons(project, paper),
        "paper_only_locked": bool(lock_reasons(project, paper)),
    }
