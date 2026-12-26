"""preregistration module: freeze a panel's gates before its final runs.

``pawtrace prereg freeze <panel> --seeds 100-119`` writes
``papers/<paper>/prereg/<panel>.yaml`` — commit it before the final runs::

    panel, frozen_at, git: {commit, dirty}
    gates_hash, gate_config: {metrics, gates}      # what the final runs are judged by
    config_name, config_hash, config               # the run config the final runs use
    seeds: {reserved: "100-119"}                   # fresh seeds kept for the final runs
    inputs: {references: {name: hash}, seeds, headline, default_config, neutral_keys, gate_rules}, inputs_hash
                                                   # what the gates read, and how a stage score combines seeds
    deviations_hash, deviations: [{id, item, value, source}]   # adopted deviations at freeze time
    side_configs?: [{config_name, seeds, config_hash, config, runs_before?}], side_configs_hash
                                                   # comparison runs the plan names, never scored
    reason?, history: [{frozen_at, gates_hash, config_hash, seeds, deviations_hash, side_configs, reason}]

**Side configs** are the comparison runs a written plan names beside the final ones: other configs of the
panel, each with its own seeds, which may be the reserved ones (``freeze --side alt_x=100-102``). Their runs
are accepted and listed apart. They are never final runs, and no stage score reads them
(:func:`pawtrace.replication.headline_runs`). ``prereg add-side`` names one after the freeze: it goes in its own file,
``prereg/side/<panel>.yaml``, with the time, the reason and the runs that were already there, so the
freeze stays as it was and the addition never reads as planned. A freeze from before side configs has none.

The file is written by the tool, never by hand (``check`` recomputes the hash of the stored
gate config). Freezing again supersedes it only with ``--reason``; the old freeze moves to
``history``, so a later gate change is always visible with its reason.

Reserved seeds must be fresh: ``freeze`` refuses seeds that already appear in the panel's run
records or in a ledger entry's ``tested_on.seeds`` (``--force`` overrides, and says so in
the file). ``freeze`` also refuses while any gate rests on a figure value no person has
checked, or on a reference that doesn't say where its numbers came from
(:mod:`pawtrace.provenance`; ``--force`` doesn't override it). ``check`` (also part of ``pawtrace lint`` when the module is on) flags:

* errors — gates, a reference they read, the headline, the frozen config, or the adopted-deviation
  list changed since the freeze (a file from before ``inputs`` was kept says "not recorded" instead);
  a reserved seed used before the freeze; a final run checked with other gates or run with
  another config that isn't a side config on its own seeds; a side config changed since it was named, or
  made the panel's scored config; the file edited by hand
* warnings — runs after the freeze on seeds outside the reserved set (not final runs);
  a reserved seed run more than once, on one record or several (pick one and say which); imported records on reserved
  seeds (an import can't show when it ran); final runs from a dirty tree or never checked; a side config
  named after its runs existed (added late), or after final runs were in
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from . import yamlio
from .gates import GATE_RULES, gates_hash, validate
from .panel import Panel
from .project import Project, folder_lock
from .provenance import freeze_blockers, wiring_configs
from .runs import NEUTRAL_KEYS, RunStore, config_changed, config_hash, git_state, is_wiring, now, result_hash
from .spec import Paper

HEADER = (
    "# preregistration for {panel}: written by `pawtrace prereg freeze`; do not edit.\n"
    "# Commit it before the final runs. To supersede it, freeze again with --reason (the old one moves to history).\n"
)
SIDE_HEADER = (
    "# side configs named after {panel} was preregistered: written by `pawtrace prereg add-side`; do not edit.\n"
    "# They weren't in the plan as it was frozen. The freeze itself is ../{file}.\n"
)


class PreregError(ValueError):
    pass


# -- seeds -------------------------------------------------------------------


def parse_seeds(spec: str | int | list[Any]) -> list[int]:
    """``"100-119,130"`` / ``[1, 2]`` / ``7`` → sorted unique non-negative ints."""
    if isinstance(spec, int):
        parts: list[Any] = [spec]
    elif isinstance(spec, list):
        parts = spec
    else:
        parts = [p for p in re.split(r"[,\s]+", str(spec).strip()) if p]
    out: set[int] = set()
    for p in parts:
        if isinstance(p, int):
            if p < 0:
                raise PreregError(f"seed {p} is negative")
            out.add(p)
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", str(p))
        if not m:
            raise PreregError(f"bad seed spec {p!r} (use e.g. 100-119 or 100,101,105)")
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        if b < a:
            raise PreregError(f"bad seed range {p!r} (end before start)")
        out.update(range(a, b + 1))
    if not out:
        raise PreregError("no seeds reserved")
    return sorted(out)


def format_seeds(seeds: str | list[int]) -> str:
    """Compact ranges: ``[1, 2, 3, 7]`` → ``"1-3,7"``."""
    xs = parse_seeds(seeds) if not isinstance(seeds, list) else sorted(set(seeds))
    runs: list[str] = []
    i = 0
    while i < len(xs):
        j = i
        while j + 1 < len(xs) and xs[j + 1] == xs[j] + 1:
            j += 1
        runs.append(str(xs[i]) if i == j else f"{xs[i]}-{xs[j]}")
        i = j + 1
    return ",".join(runs)


# -- files -------------------------------------------------------------------


def path_for(project: Project, panel_id: str) -> Path:
    paper, panel = panel_id.split("/", 1)
    return project.paper_dir(paper) / "prereg" / f"{panel}.yaml"


def load(project: Project, panel_id: str) -> dict[str, Any] | None:
    p = path_for(project, panel_id)
    if not p.exists():
        return None
    obj = yamlio.safe_load(p.read_text()) or {}
    if not isinstance(obj, dict):
        raise PreregError(f"{p}: expected a mapping")
    return obj


def _deviations(paper: Paper) -> list[dict[str, Any]]:
    return [
        {"id": e.get("id"), "item": e.get("item"), "value": e.get("value"), "source": e.get("source")}
        for e in paper.entries
        if e.get("type") == "deviation" and e.get("status") == "adopted"
    ]


def _hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


def used_seeds(project: Project, panel_id: str) -> dict[int, list[str]]:
    """Seeds already spent on this panel: ``{seed: [where]}`` (run records + ledger tested_on)."""
    used: dict[int, list[str]] = {}
    for r in RunStore(project.runs_dir).list(panel_id):
        if r.get("seed") is not None:
            used.setdefault(int(r["seed"]), []).append(f"run {r['id']}")
    paper = Paper(panel_id.split("/", 1)[0], project.paper_dir(panel_id.split("/", 1)[0]))
    for e in paper.entries:
        for s in ((e.get("tested_on") or {}).get("seeds") or []):
            try:
                used.setdefault(int(s), []).append(f"ledger {e.get('id')} tested_on")
            except (TypeError, ValueError):
                continue
    return used


# -- side configs ------------------------------------------------------------


def parse_sides(specs: list[str], reserved: list[int]) -> dict[str, list[int]]:
    """``["alt_x=0-2", "alt_y"]`` → ``{name: seeds}``; a name alone gets the reserved seeds."""
    out: dict[str, list[int]] = {}
    for spec in specs:
        name, eq, seeds = str(spec).partition("=")
        name = name.strip()
        if not name or (eq and not seeds.strip()):
            raise PreregError(f"bad side config {spec!r} (use NAME=SEEDS, e.g. alt_x=0-2, or NAME for the reserved seeds)")
        if name in out:
            raise PreregError(f"side config {name!r} is given twice — list all its seeds at once ({name}=0-2,7)")
        out[name] = parse_seeds(seeds) if eq else list(reserved)
    return out


def side_path(project: Project, panel_id: str) -> Path:
    p = path_for(project, panel_id)
    return p.parent / "side" / p.name


def _mappings(raw: Any, where: Path) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not all(isinstance(e, dict) and e.get("config_name") for e in raw):
        raise PreregError(f"{where}: its side configs aren't a list of named configs")
    return raw


def _added(project: Project, panel_id: str) -> list[dict[str, Any]]:
    p = side_path(project, panel_id)
    if not p.exists():
        return []
    obj = yamlio.safe_load(p.read_text())
    return _mappings((obj if isinstance(obj, dict) else {}).get("added"), p)


def _planned_hash(pr: dict[str, Any]) -> str:
    return _hash({"frozen_at": pr.get("frozen_at"), "side_configs": pr.get("side_configs")})


def _entry_hash(entry: dict[str, Any]) -> str:
    return _hash({k: v for k, v in entry.items() if k != "hash"})


def side_entries(project: Project, panel_id: str, pr: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Every side config of this freeze, each with ``planned`` (named in the freeze itself), ``since`` (when it
    was named) and ``intact`` (its stored hash still fits). Additions to an earlier freeze aren't among them."""
    if pr is None:
        return []
    out = []
    if pr.get("side_configs"):
        ok = _planned_hash(pr) == pr.get("side_configs_hash")
        for e in _mappings(pr["side_configs"], path_for(project, panel_id)):
            out.append({**e, "planned": True, "since": pr.get("frozen_at"), "intact": ok})
    for e in _added(project, panel_id):
        if (e.get("freeze") or {}).get("frozen_at") == pr.get("frozen_at"):
            out.append({**e, "planned": False, "since": e.get("added_at"), "intact": _entry_hash(e) == e.get("hash")})
    return out


def _is_side(entry: dict[str, Any], config: Any, cfg_hash: str | None, neutral: tuple[str, ...]) -> bool:
    """These settings are the ones the side config was named with (keys neutral at the freeze aside)."""
    if cfg_hash is not None and cfg_hash == entry.get("config_hash"):
        return True
    return isinstance(config, dict) and isinstance(entry.get("config"), dict) \
        and result_hash(config, neutral) == result_hash(entry["config"], neutral)


def never_scored(project: Project, panel_id: str, pr: dict[str, Any]) -> "SideConfigs":
    """Every side config this panel's freezes ever named, superseded ones too: freezing again without one doesn't
    make it a result. Only freezing it as the main config does."""
    neutral = frozen_neutral(pr)
    entries = side_entries(project, panel_id, pr)
    for h in pr.get("history") or []:
        entries += _mappings(h.get("side_configs") or [], path_for(project, panel_id))
    entries += _added(project, panel_id)   # to earlier freezes as well; one twice does no harm
    return SideConfigs(tuple(e for e in entries if e["config_name"] != pr.get("config_name")
                             and not _is_side(e, pr.get("config"), pr.get("config_hash"), neutral)), neutral)


@dataclass(frozen=True)
class SideConfigs:
    """What a score has to leave out of a panel (:func:`never_scored`), by name and by settings."""

    entries: tuple[dict[str, Any], ...] = ()
    neutral: tuple[str, ...] = NEUTRAL_KEYS

    def config(self, name: str | None, config: Any) -> str | None:
        """The side config that ``name``, holding ``config``, is (None: it isn't one)."""
        for e in self.entries:
            if e["config_name"] == name or _is_side(e, config, config_hash(config), self.neutral):
                return str(e["config_name"])
        return None

    def record(self, rec: dict[str, Any]) -> str | None:
        """The side config whose settings ``rec`` ran with."""
        for e in self.entries:
            if _is_side(e, rec.get("config"), rec.get("config_hash"), self.neutral):
                return str(e["config_name"])
        return None


# Every page asks for each panel's side configs, and a freeze holds its whole gate config: kept while both files stay the same.
_SIDES: dict[Path, tuple[Any, SideConfigs]] = {}


def side_configs(project: Project, panel_id: str) -> SideConfigs:
    files = (path_for(project, panel_id), side_path(project, panel_id))
    key = tuple((st.st_mtime_ns, st.st_size, st.st_ino) if (st := _stat(f)) else None for f in files)
    if key[0] is None:
        return SideConfigs()
    hit = _SIDES.get(files[0])
    if hit is None or hit[0] != key:
        pr = load(project, panel_id) or {}
        hit = (key, never_scored(project, panel_id, pr))
        _SIDES[files[0]] = hit
    return hit[1]


def _stat(path: Path) -> os.stat_result | None:
    try:
        return path.stat()
    except FileNotFoundError:
        return None


def _side_entry(panel: Panel, name: str, seeds: list[int], *, main_name: str | None, main: Any, main_hash: str | None,
                neutral: tuple[str, ...], others: list[dict[str, Any]], records: list[dict[str, Any]],
                frozen_at: datetime | None = None) -> dict[str, Any]:
    """One side config as a freeze or an addition stores it. ``runs_before``: its runs on those seeds that exist
    already and, for an addition, those on any seed since the freeze (``frozen_at``): its result could be known."""
    cfgs = panel.configs()
    if name not in cfgs:
        raise PreregError(f"{panel.id}: no config {name!r} for a side config (have: {', '.join(cfgs) or 'none'})")
    if name in wiring_configs(panel):
        raise PreregError(f"{panel.id}: {name!r} is a wiring check (run.wiring_only), so its runs show nothing to compare")
    entry: dict[str, Any] = {"config_name": name, "seeds": format_seeds(seeds), "config_hash": config_hash(cfgs[name]), "config": cfgs[name]}
    if name == main_name or _is_side(entry, main, main_hash, neutral):
        raise PreregError(f"{panel.id}: {name!r} has the settings the final runs use ({main_name!r}), so its runs are final runs, not a side config's")
    for o in others:
        both = sorted(set(seeds) & set(parse_seeds(o["seeds"])))
        if both and (o["config_name"] == name or _is_side(entry, o.get("config"), o.get("config_hash"), neutral)):
            raise PreregError(f"{panel.id}: side config {name!r} is already named for seeds {format_seeds(both)}"
                              + (f" (as {o['config_name']!r}, with the same settings)" if o["config_name"] != name else ""))
    before = [r["id"] for r in records if _is_side(entry, r.get("config"), r.get("config_hash"), neutral)
              and ((r.get("seed") is not None and int(r["seed"]) in seeds) or _since(r, frozen_at))]
    if before:
        entry["runs_before"] = before
    return entry


def _since(rec: dict[str, Any], t0: datetime | None) -> bool:
    t = _first_ran(rec)
    return t0 is not None and t is not None and t >= t0


def add_side(project: Project, panel_ref: str, specs: list[str], *, reason: str | None, when: str | None = None) -> tuple[Path, list[dict[str, Any]]]:
    """Name side configs after the freeze, in a file of their own: the freeze isn't touched, and each addition
    keeps when and why it was made and which of its runs were already there."""
    panel = Panel.load(project, panel_ref)
    pr = load(project, panel.id)
    if pr is None:
        raise PreregError(f"{panel.id} isn't preregistered — `pawtrace prereg freeze {panel.id} --seeds A-B --side NAME=SEEDS`")
    if pr.get("config_hash") is None:
        raise PreregError(f"{panel.id}: its freeze holds no config, so every run on a reserved seed is a final run — freeze again with --side")
    if not (reason or "").strip():
        raise PreregError("add-side needs --reason (why it's named after the freeze)")
    sides = parse_sides(specs, parse_seeds(pr["seeds"]["reserved"]))
    if not sides:
        raise PreregError("add-side needs --side NAME=SEEDS")
    out = side_path(project, panel.id)
    out.parent.mkdir(parents=True, exist_ok=True)
    with folder_lock(out.parent):
        have = _added(project, panel.id)
        others = side_entries(project, panel.id, pr)
        records = RunStore(project.runs_dir).headers(panel.id)
        finals = len(final_records(pr, records, wiring_configs(panel)))
        new = []
        for name, seeds in sides.items():
            e = _side_entry(panel, name, seeds, main_name=pr.get("config_name"), main=pr.get("config"), main_hash=pr.get("config_hash"),
                            neutral=frozen_neutral(pr), others=[*others, *new], records=records, frozen_at=_ts(pr.get("frozen_at")))
            e = {"freeze": {k: pr.get(k) for k in ("frozen_at", "gates_hash")}, "added_at": when or now(), "reason": reason, **e,
                 "final_runs_before": finals, "git": {k: v for k, v in git_state(project.root).items() if k in ("commit", "dirty")}}
            e["hash"] = _entry_hash(e)
            new.append(e)
        _write(out, SIDE_HEADER.format(panel=panel.id, file=out.name), {"panel": panel.id, "added": [*have, *new]})
    return out, new


def _write(path: Path, header: str, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(header + yaml.safe_dump(obj, sort_keys=False, allow_unicode=True))
    tmp.replace(path)


# -- freezing ----------------------------------------------------------------


def freeze(
    project: Project,
    panel_ref: str,
    seeds: str,
    *,
    config_name: str | None = None,
    reason: str | None = None,
    force: bool = False,
    when: str | None = None,
    sides: list[str] | None = None,
) -> tuple[Path, dict[str, Any]]:
    panel = Panel.load(project, panel_ref)
    problems = validate(panel.gate_cfg())
    if problems:
        raise PreregError(f"{panel.id}: fix the gate config first: {'; '.join(problems)}")
    if not panel.gate_cfg()["gates"]:
        raise PreregError(f"{panel.id} has no gates to freeze")
    blockers = freeze_blockers(panel)
    if blockers:
        raise PreregError(
            f"{panel.id}: gates rest on figure values no person has checked, or values with no source — "
            "a person reviews them first (`pawtrace review`):\n  " + "\n  ".join(blockers)
        )
    reserved = parse_seeds(seeds)

    cfgs = panel.configs()
    name = config_name or panel.default_config_name()
    if cfgs and name not in cfgs:
        raise PreregError(f"{panel.id}: no config {name!r} (have: {', '.join(cfgs)})")
    config = cfgs.get(name) if cfgs else None

    old = load(project, panel.id)
    if old is not None and not reason:
        raise PreregError(f"{panel.id} is already preregistered ({old.get('frozen_at')}); freezing again needs --reason")

    used = used_seeds(project, panel.id)
    clash = {s: used[s] for s in reserved if s in used}
    if clash and not force:
        shown = "; ".join(f"{s}: {', '.join(w[:2])}" for s, w in list(clash.items())[:5])
        raise PreregError(
            f"{len(clash)} reserved seed(s) are already used ({shown}) — pick fresh seeds, or --force (recorded in the file)"
        )

    planned: list[dict[str, Any]] = []
    records = RunStore(project.runs_dir).headers(panel.id) if sides else []
    for side, side_seeds in parse_sides(sides or [], reserved).items():
        planned.append(_side_entry(panel, side, side_seeds, main_name=name, main=config,
                                   main_hash=config_hash(config) if config is not None else None,
                                   neutral=tuple(panel.neutral_keys()), others=planned, records=records))
    ran = {e["config_name"]: e["runs_before"] for e in planned if e.get("runs_before")}
    if ran and not force:
        raise PreregError("side configs that already ran on their seeds can't be planned any more ("
                          + "; ".join(f"{n}: {', '.join(ids[:2])}" for n, ids in ran.items())
                          + ") — name fresh seeds, or --force (they show as added late)")

    try:
        inputs = panel.score_inputs()
    except Exception as exc:  # noqa: BLE001 - a missing or broken reference file, bad seeds
        raise PreregError(f"{panel.id}: can't record what the final runs are judged against: {exc}") from exc
    if inputs.get("unreadable"):
        raise PreregError(f"{panel.id}: can't record what the final runs are judged against: " + "; ".join(panel.reference_hashes()[1].values()))
    paper = Paper(panel.paper, project.paper_dir(panel.paper))
    devs = _deviations(paper)
    gcfg = panel.gate_cfg()
    rec: dict[str, Any] = {
        "panel": panel.id,
        "frozen_at": when or now(),
        "git": {k: v for k, v in git_state(project.root).items() if k in ("commit", "dirty")},
        "gates_hash": gates_hash(gcfg),
        "gate_config": gcfg,
        "config_name": name,
        "config_hash": config_hash(config) if config is not None else None,
        "config": config,
        "seeds": {"reserved": format_seeds(reserved)},
        "deviations_hash": _hash(devs),
        "deviations": devs,
        "inputs": inputs,
        "inputs_hash": _hash(inputs),
    }
    if planned:
        rec["side_configs"] = planned
        rec["side_configs_hash"] = _planned_hash(rec)
    if clash:
        rec["forced_seeds"] = format_seeds(sorted(clash))
    if reason:
        rec["reason"] = reason
    history = list((old or {}).get("history") or [])
    if old is not None:
        was = {k: old.get(k) for k in ("frozen_at", "gates_hash", "config_hash", "seeds", "deviations_hash", "inputs_hash", "reason") if k in old}
        if old.get("side_configs"):   # with their settings: they still never count (never_scored)
            was["side_configs"] = old["side_configs"]
        history.append(was)
    rec["history"] = history

    out = path_for(project, panel.id)
    _write(out, HEADER.format(panel=panel.id), rec)
    return out, rec


# -- checking ----------------------------------------------------------------


def _ts(s: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(s))
    except (TypeError, ValueError):
        return None


def _latest_check(rec: dict[str, Any]) -> dict[str, Any] | None:
    checks = rec.get("checks") or []
    return checks[-1] if checks else None


def _first_ran(rec: dict[str, Any]) -> datetime | None:
    """When a record's seed was first used: a rerun keeps its record, with a new ``created_at``."""
    return _ts(rec.get("first_created_at") or rec.get("created_at"))


def config_edited(pr: dict[str, Any]) -> bool:
    """The file's ``config`` block isn't the one its ``config_hash`` was taken of."""
    return pr.get("config") is not None and config_hash(pr["config"]) != pr.get("config_hash")


def frozen_neutral(pr: dict[str, Any]) -> tuple[str, ...]:
    """The keys that couldn't change a result as the freeze had them: a key called neutral afterwards excuses
    nothing. A file that doesn't say (from before ``inputs``, or edited since) gets only the built-in ones."""
    was = pr.get("inputs")
    keys = was.get("neutral_keys") if isinstance(was, dict) and _hash(was) == pr.get("inputs_hash") else None
    return tuple(map(str, keys)) if isinstance(keys, list) else NEUTRAL_KEYS


def _other_config(pr: dict[str, Any], rec: dict[str, Any]) -> bool:
    """The record didn't run with the frozen config (keys neutral at the freeze aside)."""
    if pr.get("config_hash") is None or rec.get("config_hash") == pr["config_hash"]:
        return False
    if not isinstance(pr.get("config"), dict) or config_edited(pr):  # nothing to compare settings with
        return True
    return config_changed(rec, pr["config"], frozen_neutral(pr)) is not None


def final_records(pr: dict[str, Any], records: list[dict[str, Any]], wiring: Any = ()) -> list[dict[str, Any]]:
    """Records that count as final runs: run (not imported) on a reserved seed after the freeze,
    with the frozen config."""
    reserved = set(parse_seeds(pr["seeds"]["reserved"]))
    t0 = _ts(pr.get("frozen_at"))
    out = []
    for r in records:
        t = _first_ran(r)
        if r.get("source") != "run" or is_wiring(r, wiring) or r.get("seed") is None or int(r["seed"]) not in reserved:
            continue
        if t0 is None or t is None or t < t0:
            continue
        if _other_config(pr, r):
            continue
        out.append(r)
    return out


def check(project: Project, panel_id: str, pr: dict[str, Any] | None = None) -> dict[str, Any]:
    """Problems with a panel's preregistration and its runs, plus a summary of the final runs."""
    pr = pr if pr is not None else load(project, panel_id)
    problems: list[dict[str, str]] = []

    def add(level: str, msg: str) -> None:
        problems.append({"level": level, "panel": panel_id, "message": msg})

    if pr is None:
        return {"panel": panel_id, "preregistered": False, "problems": [], "final_runs": [], "remaining_seeds": None}

    frozen = pr.get("gates_hash")
    if gates_hash(pr.get("gate_config") or {}) != frozen:
        add("error", "preregistration file was edited: its gate_config doesn't match its gates_hash — restore it from git")
    try:
        reserved = parse_seeds(pr["seeds"]["reserved"])
    except (KeyError, TypeError, PreregError) as exc:
        add("error", f"preregistration has no valid seeds.reserved ({exc})")
        reserved = []
    t0 = _ts(pr.get("frozen_at"))
    if t0 is None:
        add("error", f"preregistration frozen_at {pr.get('frozen_at')!r} isn't an ISO timestamp")

    panel = Panel.load(project, panel_id)
    now_hash = panel.check_hash()
    if now_hash != frozen:
        add("error", f"gates changed since the preregistration ({frozen} → {now_hash}) — revert, or `pawtrace prereg freeze {panel_id} --reason …` to supersede it on the record")
    was = pr.get("inputs")
    if (was is not None or pr.get("inputs_hash")) and _hash(was) != pr.get("inputs_hash"):
        add("error", "preregistration file was edited: its inputs don't match their inputs_hash — restore it from git")
    for what, msg in panel.input_changes(was or {}):
        if what == "seeds" and panel.seeds() == reserved:
            continue  # the panel now lists the final seeds, as planned
        add("error" if what in ("references", "headline") else "warn", f"{msg} since the preregistration")
    rules = (was or {}).get("gate_rules")
    if was is not None and rules != GATE_RULES:   # a file without inputs says "not recorded" on its own line
        add("warn", (f"preregistered under gate rules {rules}" if rules is not None else "the preregistration doesn't say which gate rules it was made under")
            + f"; pawtrace now judges by {GATE_RULES}, which can change a verdict on the same gates and data (docs/design.md § Gate rules)")
    name = pr.get("config_name")
    cfgs = panel.configs()
    if config_edited(pr):
        add("error", "preregistration file was edited: its config doesn't match its config_hash — restore it from git")
    if pr.get("config_hash") is not None:
        if name not in cfgs:
            add("error", f"frozen config {name!r} is gone from the panel")
        elif config_hash(cfgs[name]) != pr["config_hash"] and not (
                isinstance(pr.get("config"), dict) and not config_edited(pr)
                and result_hash(cfgs[name], frozen_neutral(pr)) == result_hash(pr["config"], frozen_neutral(pr))):
            add("error", f"config {name!r} changed since the preregistration")
    paper = Paper(panel.paper, project.paper_dir(panel.paper))
    if _hash(_deviations(paper)) != pr.get("deviations_hash"):
        add("error", "the adopted deviations changed since the preregistration — re-freeze with --reason, or revert the ledger")

    neutral = frozen_neutral(pr)
    sides = []
    never = SideConfigs()
    try:
        never = never_scored(project, panel_id, pr)   # edited entries too: they stay out of the score all the same
        sides = side_entries(project, panel_id, pr)
        for s in sides:
            s["seed_list"] = parse_seeds(s.get("seeds") or "")
    except PreregError as exc:
        add("error", f"side configs can't be read ({exc}) — restore the file from git")
        sides = []
    if any(s["planned"] and not s["intact"] for s in sides):
        add("error", "preregistration file was edited: its side_configs don't match their side_configs_hash — restore it from git")
    for s in sides:
        if not s["planned"] and not s["intact"]:
            add("error", f"side config {s['config_name']!r}: its entry in {side_path(project, panel_id).name} under prereg/side was edited — restore it from git")
    sides = [s for s in sides if s["intact"]]
    for s in sides:
        s["runs"], s["early"] = [], []
        cfg = cfgs.get(s["config_name"])
        if cfg is None:
            add("error", f"side config {s['config_name']!r} is gone from the panel")
        elif not _is_side(s, cfg, config_hash(cfg), neutral):
            add("error", f"side config {s['config_name']!r} changed since it was named ({s['since']})")
    scored = panel.default_config_name()
    if side := never.config(scored, cfgs.get(scored)) if scored in cfgs else None:
        add("error", f"the panel's scored config is {scored!r}, which the preregistration names as a side config"
            + (f" ({side!r})" if side != scored else "") + " — a side config never counts towards the score, so nothing does; set run.default_config back")

    rset = set(reserved)
    records = RunStore(project.runs_dir).list(panel_id)
    final: dict[int, list[dict[str, Any]]] = {}
    outside = []
    other_rules = []
    for r in records:
        seed = r.get("seed")
        t = _first_ran(r)
        after = t0 is not None and t is not None and t >= t0
        for s in sides:   # named after the freeze: what was known by then, from the records' own dates
            if not s["planned"] and after and (named := _ts(s["since"])) is not None and t < named:
                if _is_side(s, r.get("config"), r.get("config_hash"), neutral):
                    s["early"].append(r["id"])
        side = None
        if r.get("source") == "run" and seed is not None and _other_config(pr, r):
            mine = [s for s in sides if _is_side(s, r.get("config"), r.get("config_hash"), neutral)]
            side = next((s for s in mine if int(seed) in s["seed_list"]), mine[0] if mine else None)
            if side and int(seed) in side["seed_list"] and (after or int(seed) not in rset):
                named = _ts(side["since"])
                side["runs"].append(r)
                if named is None or t is None or t < named:
                    side["early"].append(r["id"])
                continue
        if seed is None or int(seed) not in rset:
            if after:
                outside.append(r["id"])
            continue
        seed = int(seed)
        if r.get("source") == "import":
            add("warn", f"run {r['id']}: imported record on reserved seed {seed} — an import can't show it ran after the freeze")
            continue
        if not after:
            add("error", f"run {r['id']}: reserved seed {seed} was used before the preregistration — it isn't fresh")
            continue
        if side is not None:
            add("error", f"run {r['id']}: side config {side['config_name']!r} is named for seeds "
                         f"{format_seeds(sorted({x for s in mine for x in s['seed_list']}))}, not reserved seed {seed} — that seed is spent")
            continue
        if _other_config(pr, r):
            add("error", f"run {r['id']}: reserved seed {seed} run with config {r.get('config_name')!r} ({r.get('config_hash')}), not the frozen {name!r} — that seed is spent")
            continue
        chk = _latest_check(r)
        if chk is None:
            add("warn", f"final run {r['id']} was never checked")
        elif chk.get("gates_hash") != frozen:
            add("error", f"final run {r['id']}: last checked with gates {chk.get('gates_hash')}, preregistered {frozen}")
        elif chk.get("gate_rules") != (rules if rules is not None else GATE_RULES):
            other_rules.append(r["id"])
        judged = (was or {}).get("references") or {}
        if other := sorted(n for n, h in ((chk or {}).get("references") or {}).items() if judged.get(n, h) != h):
            add("error", f"final run {r['id']}: last checked against another reference ({', '.join(other)}) than the preregistration's")
        if (r.get("git") or {}).get("dirty"):
            add("warn", f"final run {r['id']} ran from a dirty tree")
        if r.get("reruns"):
            add("warn", f"final run {r['id']}: reserved seed {seed} was run {int(r['reruns']) + 1} times and only the last result is kept"
                + (" (an earlier one gave other data: its checks are under past_checks)" if r.get("past_checks") else "") + " — say so")
        final.setdefault(seed, []).append(r)
    for seed, rs in sorted(final.items()):
        if len(rs) > 1:
            add("warn", f"reserved seed {seed} has {len(rs)} final runs ({', '.join(r['id'] for r in rs)}) — report one and say which")
    for s in sides:
        known = sum((t := _first_ran(r)) is not None and (named := _ts(s["since"])) is not None and t < named for rs in final.values() for r in rs)
        s["final_runs_before"] = max(known, s.get("final_runs_before") or 0)
    side_rows = [_side_row(s, frozen, add) for s in sides]
    if other_rules:
        add("warn", f"{len(other_rules)} final run(s) were last checked by other gate rules than {rules or GATE_RULES}, or by unrecorded ones: "
                    f"`pawtrace check {panel_id} --all` judges them again")
    if outside:
        add("warn", f"{len(outside)} run(s) after the preregistration used seeds outside the reserved set ({format_seeds(pr['seeds']['reserved']) if reserved else '?'}) — they aren't final runs")

    rows = []
    for seed, rs in sorted(final.items()):
        r = rs[-1]
        chk = _latest_check(r) or {}
        rep = chk.get("report") or {}
        rows.append({"seed": seed, "run": r["id"], "pass": rep.get("pass") if rep else None, "gates_hash": chk.get("gates_hash"),
                     "reruns": int(r.get("reruns") or 0)})
    return {
        "panel": panel_id,
        "preregistered": True,
        "frozen_at": pr.get("frozen_at"),
        "gates_hash": frozen,
        "config_name": name,
        "inputs": "recorded" if was is not None else "not recorded",
        "reserved": format_seeds(reserved) if reserved else None,
        "final_runs": rows,
        "remaining_seeds": format_seeds([s for s in reserved if s not in final]) if len(final) < len(reserved) else "",
        "side_configs": side_rows,
        "outside_reserved": outside,
        "problems": problems,
    }


def _side_row(s: dict[str, Any], frozen: Any, add: Any) -> dict[str, Any]:
    """A side config and its runs as ``check`` reports them, with a warning when it wasn't planned."""
    name = s["config_name"]
    early = list(dict.fromkeys([*(s.get("runs_before") or []), *s["early"]]))
    status = "late" if early else "planned" if s["planned"] else "added"
    why = f" (reason given: {s['reason']})" if s.get("reason") else ""
    if s["planned"] and early:
        add("warn", f"side config {name!r} was added late: it had already run ({', '.join(early[:3])}) when the freeze named it, so say so when reporting it")
    elif early:
        shown = ", ".join(early[:3]) + (f" and {len(early) - 3} more" if len(early) > 3 else "")
        add("warn", f"side config {name!r} was added late ({s['since']}): {len(early)} of its runs came first ({shown}). The freeze didn't name it{why}, so say so when reporting it")
    elif not s["planned"] and s.get("final_runs_before"):
        add("warn", f"side config {name!r} was added {s['since']}, when {s['final_runs_before']} final run(s) were already in. The freeze didn't name it{why}, so say so when reporting it")
    rows = []
    for r in s["runs"]:
        chk = _latest_check(r) or {}
        same = chk.get("gates_hash") == frozen
        rows.append({"seed": int(r["seed"]), "run": r["id"], "pass": (chk.get("report") or {}).get("pass") if same else None,
                     "reruns": int(r.get("reruns") or 0)})
    left = sorted(set(s["seed_list"]) - {x["seed"] for x in rows})
    return {"config_name": name, "status": status, "named_at": s["since"], "reason": s.get("reason"), "seeds": s["seeds"],
            "runs": sorted(rows, key=lambda x: x["seed"]), "runs_before": early, "remaining_seeds": format_seeds(left) if left else "", "scored": False}


SIDE_STATUS = {"planned": "planned", "added": "added after the freeze", "late": "added late, after its runs"}


def format_check(res: dict[str, Any]) -> str:
    if not res["preregistered"]:
        return f"{res['panel']}: not preregistered"
    n_pass = sum(1 for r in res["final_runs"] if r["pass"])
    lines = [
        f"{res['panel']}: preregistered {res['frozen_at']} · gates {res['gates_hash']} · config {res['config_name']} · reserved seeds {res['reserved']}",
        f"  final runs: {len(res['final_runs'])} ({n_pass} pass); seeds left: {res['remaining_seeds'] or 'none'}",
    ]
    if res["inputs"] == "not recorded":
        lines.append("  references, headline and gate rules at the freeze: not recorded (from before pawtrace kept them)")
    for s in res["side_configs"]:
        lines.append(f"  side config {s['config_name']} ({SIDE_STATUS[s['status']]}; seeds {s['seeds']}): {len(s['runs'])} run(s), "
                     f"{sum(1 for r in s['runs'] if r['pass'])} pass; seeds left: {s['remaining_seeds'] or 'none'}; not scored")
    lines += [f"  {p['level']:5} {p['message']}" for p in res["problems"]]
    return "\n".join(lines)
