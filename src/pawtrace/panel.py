"""Panels: the one framework-like piece of pawtrace.

A panel YAML names the **panel contract** — a function in the project's own
repo, ``fn(config: dict, seed: int) -> PanelData`` (or a dict of series) — plus
the digitized references, metrics, gates and overlay settings. pawtrace never
owns the model code; it calls the function, records what came back, and checks it.

Panel YAML keys (see ``docs/panel-format.md``)::

    panel / title / claim / spec_items
    scored:      false                                # a side analysis: beside the stage score, not in
                                                      # it (only a panel without required gates; default true)
    outputs:     {name: {kind, x, y}}                 # what the function returns
    run:         {entry: "pkg.mod:fn" | "path.py:fn", pythonpath: [...],
                  configs: {paper_only: {...}, adopted: {...}}, default_config,
                  seeds: [0, 1] | "0-15",
                  headline: first-seed | mean,             # how stage scores combine the seeds
                  seeds_from: <ledger entry id>,           # the entry that says how many repeats (lint)
                  wiring_only: [config names whose verdicts mean nothing],
                  sources: {config key: source},      # config values read off a figure
                  neutral_keys: [threads, cache_dir], # config keys that can't change a result (workers is
                                                      # always one): a run counts when the rest matches
                  resources: {mem_bound, gpu, cpu_threads, ram_gb}}  # what one run needs from the machine
    import:      {format: json-fields | panel-json, series: {name: {y: field, x?: field}}, seed, config, commit}
                 # no import: mapping (or a *.panel.json file): the file is PanelData JSON, and
                 # seed / config / commit default to its meta.seed / meta.config / meta.commit
    references:  {name: {path, format, series, bin_near_duplicates, transform, status, figure?, source}}
                 # source: text | {from: figure, figure, method: digitize|by-eye, by: human|agent}
                 # (pawtrace.provenance; gates take the same source: for thresholds read off a figure)
    figure:      {image, page?, crop?, dpi?}               # for `pawtrace digitize`
    metrics / gates                                   # gates as config (pawtrace.gates)
    overlay:     {series, references, xlabel, ylabel, xlim, ylim}
"""
from __future__ import annotations

import copy
import functools
import hashlib
import importlib
import importlib.util
import json
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from . import formats, yamlio
from .data import PanelData, Series, coerce_panel_data, sort_and_bin
from .gates import GATE_RULES, GateReport, evaluate, gates_hash, validate
from .gates.engine import is_required
from .project import Project, ProjectError
from .provenance import gate_inputs, lint_panel


class PanelError(RuntimeError):
    pass


class ReferenceMissing(PanelError):
    """A reference whose file isn't here (not in this clone, or its path names a variable that isn't set):
    nothing says it changed, but nothing can be judged against it either."""

    def __init__(self, msg: str, path: Path | None = None):
        super().__init__(msg)
        self.path = path


HEADLINES = ("first-seed", "mean")
RESOURCE_KEYS = ("mem_bound", "gpu", "cpu_threads", "ram_gb")


def _count(v: Any, lo: int) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= lo


def check_resources(raw: Any) -> tuple[dict[str, Any], list[str]]:
    """Normalize ``run.resources``: what one run needs from the machine. pawtrace records and
    prints it; a job runner decides what to do with it.

    Returns (the declared keys in RESOURCE_KEYS order, the problems; no problems = an empty list).
    Booleans normalize to 1 / 0; ``mem_bound: all`` stays "all".
    """
    if not isinstance(raw, dict):
        return {}, [f"run.resources: expected a mapping with {', '.join(RESOURCE_KEYS)}, got {type(raw).__name__}"]
    out: dict[str, Any] = {}
    errs: list[str] = []
    for key, v in raw.items():
        if key not in RESOURCE_KEYS:
            errs.append(f"run.resources.{key}: unknown key (one of {', '.join(RESOURCE_KEYS)})")
        elif key == "mem_bound":
            if isinstance(v, bool):
                out[key] = int(v)
            elif _count(v, 0) or v == "all":
                out[key] = v
            else:
                errs.append(f"run.resources.mem_bound {v!r}: true, false, an int >= 0, or \"all\"")
        elif key == "gpu":
            if isinstance(v, bool):
                out[key] = int(v)
            elif _count(v, 0):
                out[key] = v
            else:
                errs.append(f"run.resources.gpu {v!r}: true, false, or an int >= 0")
        elif key == "cpu_threads":
            if _count(v, 1):
                out[key] = v
            else:
                errs.append(f"run.resources.cpu_threads {v!r}: an int >= 1")
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0:
            out[key] = v
        else:
            errs.append(f"run.resources.ram_gb {v!r}: a number > 0 (GB)")
    return {k: out[k] for k in RESOURCE_KEYS if k in out}, errs


@dataclass
class Reference:
    name: str
    series: Series
    path: Path
    status: str = "ok"


@dataclass
class Panel:
    id: str
    cfg: dict[str, Any]
    path: Path
    project: Project

    @classmethod
    def load(cls, project: Project, ref: str) -> "Panel":
        pid = project.resolve_panel_id(ref)
        path = project.panel_path(pid)
        cfg = yamlio.safe_load(path.read_text()) or {}
        if not isinstance(cfg, dict):
            raise PanelError(f"{path}: expected a mapping")
        return cls(pid, cfg, path, project)

    @property
    def paper(self) -> str:
        return self.id.split("/", 1)[0]

    @property
    def title(self) -> str:
        return str(self.cfg.get("title") or self.id)

    def gate_cfg(self) -> dict[str, Any]:
        return {"metrics": self.cfg.get("metrics") or {}, "gates": self.cfg.get("gates") or {}}

    def check_hash(self) -> str:
        """The ``gates_hash`` a check of this panel records now (metric + gate definitions)."""
        return gates_hash(self.gate_cfg())

    # -- references ------------------------------------------------------
    def references(self) -> dict[str, Reference]:
        out: dict[str, Reference] = {}
        for name, spec in (self.cfg.get("references") or {}).items():
            spec = dict(spec or {})
            path = self._reference_path(name, spec)
            out[name] = Reference(name, _read_reference(name, spec, path), path, str(spec.get("status", "ok")))
        return out

    def _reference_path(self, name: str, spec: dict[str, Any]) -> Path:
        try:
            path = self.project.path(spec["path"])
        except ProjectError as exc:   # ${var} that isn't set on this machine
            raise ReferenceMissing(f"reference {name}: {exc}") from exc
        if not os.access(path, os.R_OK):
            raise ReferenceMissing(f"reference {name}: {path} " + ("can't be read" if os.path.lexists(path) else "not found"), path)
        return path

    def reference_hash(self, name: str) -> str:
        """Hash of one reference as the gates read it (kept while its file and its lines in the panel stay the same)."""
        spec = dict((self.cfg.get("references") or {}).get(name) or {})
        path = self._reference_path(name, spec)
        st = path.stat()
        return _hash_reference(name, json.dumps(spec, sort_keys=True, default=str), path, (st.st_mtime_ns, st.st_size, st.st_ino))

    def reference_hashes(self) -> tuple[dict[str, str], dict[str, str]]:
        """({name: hash}, {name: why it isn't here}) of every reference. Raises when one that is here can't be used."""
        have, missing = {}, {}
        for name in self.cfg.get("references") or {}:
            try:
                have[name] = self.reference_hash(name)
            except ReferenceMissing as exc:
                missing[name] = str(exc)
        return have, missing

    def moved_references(self, was: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
        """({name: what happened to it}, {name: why it can't be read here}) for the references in ``was``
        (name: hash) that aren't as they were. A file git has had is deleted, not merely missing here."""
        changed, missing = {}, {}
        for name, h in was.items():
            if name not in (self.cfg.get("references") or {}):
                changed[name] = "was removed"
                continue
            try:
                if self.reference_hash(name) != h:
                    changed[name] = "changed"
            except ReferenceMissing as exc:
                if exc.path is not None and self.project.ever_committed(exc.path):
                    changed[name] = "was deleted"
                else:
                    missing[name] = str(exc)
            except Exception as exc:  # noqa: BLE001 - it is here, and no longer what it was
                changed[name] = f"can't be used any more: {exc}"
        return changed, missing

    def read_references(self) -> set[str]:
        """The references the gates read, directly or through a metric."""
        return {n[4:] for d in gate_inputs(self.gate_cfg()).values() for n in d if n.startswith("ref.")}

    def score_inputs(self) -> dict[str, Any]:
        """What this panel's score rests on besides its gates and configs, for a freeze to record: each
        reference as the gates read it (after binning and transforms), hashed; the seeds, how they
        combine, the config scored by default, the config keys taken as neutral and the version of the gate
        rules. References whose file isn't here are listed under ``unreadable`` instead."""
        have, missing = self.reference_hashes()
        return {"references": have, **({"unreadable": sorted(missing)} if missing else {}), **self._score_settings()}

    def _score_settings(self) -> dict[str, Any]:
        return {"seeds": self.seeds(), "headline": self.headline(), "default_config": self.default_config_name(),
                "neutral_keys": list(self.neutral_keys()), "gate_rules": GATE_RULES}

    def input_changes(self, was: dict[str, Any]) -> list[tuple[str, str]]:
        """(what, message) for everything in a frozen :meth:`score_inputs` that is different now. ``what``
        is its key, ``overlay`` for a changed reference no gate reads, or ``unreadable`` for a reference
        nothing can be said about, since its file isn't here (or wasn't at the freeze). pawtrace's own gate rules aren't the
        panel's doing: :func:`rules_note` says when they differ."""
        read = self.read_references()
        changed, missing = self.moved_references(was.get("references") or {})
        out = [("references" if n in read else "overlay", f"reference {n} {what}") for n, what in changed.items()]
        out += [("unreadable", f"{why}, so nothing says whether it changed") for why in missing.values()]
        out += [("unreadable", f"reference {n} couldn't be read at the freeze, so nothing says whether it changed")
                for n in was.get("unreadable") or [] if n in read]
        try:
            now = self._score_settings()
        except Exception as exc:  # noqa: BLE001 - bad seeds
            return [*out, ("references", f"its seeds can't be read any more: {exc}")]
        for key, label in (("seeds", "run.seeds"), ("headline", "run.headline"), ("default_config", "the default config"),
                           ("neutral_keys", "run.neutral_keys")):
            if key in was and was[key] != now[key]:
                out.append((key, f"{label} changed ({was[key]} → {now[key]})"))
        return out

    # -- the panel contract ---------------------------------------------------
    def configs(self) -> dict[str, dict[str, Any]]:
        return dict((self.cfg.get("run") or {}).get("configs") or {})

    def default_config_name(self) -> str | None:
        run = self.cfg.get("run") or {}
        if run.get("default_config"):
            return str(run["default_config"])
        cfgs = self.configs()
        return "adopted" if "adopted" in cfgs else (next(iter(cfgs)) if cfgs else None)

    def neutral_keys(self) -> tuple[str, ...]:
        """Config keys that can't change a result: :data:`pawtrace.runs.NEUTRAL_KEYS` and ``run.neutral_keys``."""
        from .runs import NEUTRAL_KEYS

        raw = (self.cfg.get("run") or {}).get("neutral_keys")
        return tuple(dict.fromkeys([*NEUTRAL_KEYS, *(map(str, raw) if isinstance(raw, list) else ())]))

    def seeds(self) -> list[int]:
        raw = (self.cfg.get("run") or {}).get("seeds")
        if raw is None or raw == []:
            return [0]
        if isinstance(raw, str):  # "0-15" / "0-3,7"
            from .prereg import parse_seeds

            return parse_seeds(raw)
        return list(dict.fromkeys(int(s) for s in (raw if isinstance(raw, list) else [raw])))  # each seed once

    def resources(self) -> dict[str, Any] | None:
        """``run.resources`` normalized, only the keys the panel declares; None when it doesn't
        declare any (nothing is known: a runner picks its own default). Raises PanelError on a bad
        mapping; lint reports the same problems."""
        run = self.cfg.get("run") or {}
        if not isinstance(run, dict) or "resources" not in run:
            return None
        out, errs = check_resources(run["resources"])
        if errs:
            raise PanelError(f"{self.id}: " + "; ".join(errs))
        return out

    def headline(self) -> str:
        """How a stage score reads this panel's seeds (``run.headline``): ``first-seed`` (default)
        scores the first listed seed's record; ``mean`` scores the mean over every listed seed."""
        return str((self.cfg.get("run") or {}).get("headline") or "first-seed")

    def scored(self) -> bool:
        """Whether a stage score counts this panel. ``scored: false`` marks a side analysis (a search, a
        diagnostic) that rebuilds nothing in the paper; lint refuses it on a panel with required
        gates, so it can't take a failing gate out of the score."""
        return self.cfg.get("scored") is not False or bool(self.required_gates())

    def required_gates(self) -> list[str]:
        return [k for k, g in (self.gate_cfg().get("gates") or {}).items() if is_required(g)]

    def entry(self) -> Any:
        run = self.cfg.get("run") or {}
        target = run.get("entry")
        if not target:
            raise PanelError(f"{self.id}: no run.entry (panel contract) — import saved artifacts instead")
        for p in run.get("pythonpath") or ["."]:
            sp = str(self.project.path(p))
            if sp not in sys.path:
                sys.path.insert(0, sp)
        mod_name, _, fn_name = str(target).partition(":")
        if not fn_name:
            raise PanelError(f"run.entry must be 'module:function' or 'file.py:function', got {target!r}")
        if mod_name.endswith(".py"):
            file = self.project.path(mod_name)
            spec = importlib.util.spec_from_file_location(f"pawtrace_panel_{file.stem}", file)
            if spec is None or spec.loader is None:
                raise PanelError(f"can't load {file}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        else:
            module = importlib.import_module(mod_name)
        try:
            return getattr(module, fn_name)
        except AttributeError:
            raise PanelError(f"{mod_name} has no {fn_name}") from None

    def run(self, config_name: str | None = None, seed: int = 0, overrides: dict[str, Any] | None = None) -> tuple[PanelData, dict[str, Any]]:
        """Call the project's panel function; returns (data, the exact config used)."""
        name = config_name or self.default_config_name()
        cfgs = self.configs()
        if name is not None and name not in cfgs:
            raise PanelError(f"{self.id}: no config {name!r} (have: {', '.join(cfgs) or 'none'})")
        config = copy.deepcopy(dict(cfgs.get(name) or {} if name else {}))
        config.update(copy.deepcopy(overrides or {}))
        # the function gets its own copy: what it changes reaches neither the record nor the next seed
        data = coerce_panel_data(self.entry()(copy.deepcopy(config), seed))
        return data, config

    # -- importing saved artifacts --------------------------------------------
    def import_artifact(self, path: str | Path) -> tuple[PanelData, dict[str, Any]]:
        """Read a saved artifact through the panel's ``import:`` mapping.

        Returns (data, info) with ``info`` = {seed, config, commit} when the mapping names them.
        """
        spec = self.cfg.get("import") or {}
        path = Path(path)
        bare = not spec or path.name.endswith(".panel.json")
        fmt = "panel-json" if bare else spec.get("format", "json-fields")
        if fmt == "panel-json":
            payload = json.loads(path.read_text())
            data = PanelData.from_json(payload)
            if bare:  # no mapping: the record's seed / config / commit come from the file's meta
                spec = {k: f"meta.{k}" for k in ("seed", "config", "commit")}
        elif fmt == "json-fields":
            payload = json.loads(path.read_text())
            series: dict[str, Series] = {}
            for name, m in (spec.get("series") or {}).items():
                y = _field(payload, m["y"])
                if y is None:
                    raise PanelError(f"{path}: no field {m['y']!r} for series {name}")
                x = _field(payload, m["x"]) if m.get("x") else None
                yerr = _field(payload, m["yerr"]) if m.get("yerr") else None
                series[name] = Series(x=x, y=y, yerr=yerr) if x is not None else Series.from_y(y, yerr=yerr)
            data = PanelData(series=series)
        else:
            raise PanelError(f"unknown import format {fmt!r} (json-fields, panel-json)")
        info: dict[str, Any] = {}
        for key in ("seed", "config", "commit"):
            if spec.get(key) and _field(payload, spec[key]) is not None:
                info[key] = _field(payload, spec[key])
        return data, info

    # -- checking --------------------------------------------------------
    def inputs(self, data: PanelData) -> dict[str, Series]:
        inp = {f"run.{k}": s for k, s in data.series.items()}
        inp.update({f"ref.{k}": r.series for k, r in self.references().items()})
        return inp

    def check(self, data: PanelData, *, partial: bool = False) -> GateReport:
        """Evaluate the gates on ``data``. ``partial``: only the gates whose run series ``data``
        holds (a sensitivity record of part of the panel); the rest are listed as skipped."""
        inputs = self.inputs(data)
        rep = evaluate(self.gate_cfg(), inputs, partial=partial)
        rep.references = {n: _series_hash(inputs[f"ref.{n}"]) for n in sorted(self.read_references()) if f"ref.{n}" in inputs}
        return rep

    def check_record(self, rec: dict[str, Any]) -> GateReport:
        """Check a run record the way its role asks: a sensitivity record on the gates of the series it holds."""
        from .runs import is_sensitivity

        return self.check(PanelData.from_json(rec["data"]), partial=is_sensitivity(rec))

    def lint(self) -> list[dict[str, str]]:
        """Problems (level error/warn) a person or agent should fix before trusting results."""
        out: list[dict[str, str]] = []

        def add(level: str, msg: str) -> None:
            out.append({"level": level, "panel": self.id, "message": msg})

        for p in validate(self.gate_cfg()):
            add("error", p)
        for gid, g in (self.cfg.get("gates") or {}).items():
            if isinstance(g, dict) and not g.get("why"):
                add("warn", f"gate {gid} has no why (what paper claim it checks)")
        if not self.cfg.get("references"):
            add("warn", "no digitized references — gates can only check internal shape")
        for name, spec in (self.cfg.get("references") or {}).items():
            if str((spec or {}).get("status", "ok")) != "ok":
                add("warn", f"reference {name} status is {spec.get('status')!r}")
            try:
                if not self.project.path(spec["path"]).exists():
                    add("error", f"reference {name}: {spec['path']} not found")
            except Exception as exc:  # noqa: BLE001
                add("error", f"reference {name}: {exc}")
        run = self.cfg.get("run") or {}
        if run and "paper_only" not in (run.get("configs") or {}):
            add("warn", "no paper_only config — keep a text-only config runnable next to the adopted one")
        cfgs = run.get("configs") or {}
        if "scored" in self.cfg and not isinstance(self.cfg["scored"], bool):
            add("error", f"scored: {self.cfg['scored']!r} — true or false")
        elif self.cfg.get("scored") is False and self.required_gates():
            add("error", f"scored: false, but gates {', '.join(self.required_gates())} are required — a side "
                         "analysis only reports (required: false on each gate, or drop scored: false); it's still scored")
        wo = run.get("wiring_only") or []
        for name in (wo if isinstance(wo, list) else [wo]):
            if str(name) not in cfgs:
                add("error", f"run.wiring_only names {name!r}, which isn't under run.configs")
        nk = run.get("neutral_keys")
        if nk is not None and not (isinstance(nk, list) and all(isinstance(k, str) for k in nk)):
            add("error", f"run.neutral_keys {nk!r}: a list of config key names")
        if str(run.get("headline") or "first-seed") not in HEADLINES:
            add("error", f"run.headline {run.get('headline')!r}: one of {', '.join(HEADLINES)}")
        if "resources" in run:
            for msg in check_resources(run["resources"])[1]:
                add("error", msg)
        try:
            self.seeds()
        except Exception as exc:  # noqa: BLE001
            add("error", f"run.seeds: {exc}")
        for key in (run.get("sources") or {}):
            if not any(isinstance(c, dict) and _field(c, str(key)) is not None for c in cfgs.values()):
                add("warn", f"run.sources.{key}: no config under run.configs has it")
        if not run and not self.cfg.get("import"):
            add("error", "neither run.entry (panel contract) nor import mapping")
        out += lint_panel(self)
        return out


def _read_reference(name: str, spec: dict[str, Any], path: Path) -> Series:
    all_series = formats.read(path, spec.get("format"), **(spec.get("options") or {}))
    key = spec.get("series")
    if key is None:
        if len(all_series) != 1:
            raise PanelError(f"reference {name}: file has {len(all_series)} series; set series:")
        key = next(iter(all_series))
    if key not in all_series:
        raise PanelError(f"reference {name}: no series {key!r} in {path} (have: {', '.join(all_series)})")
    s = all_series[key]
    if spec.get("bin_near_duplicates") and not s.categorical:
        x, y = sort_and_bin(s.xf, s.y, rel_width=float(spec.get("bin_width", 0.0025)))
        s = Series(x=x, y=y, kind=s.kind)
    elif not s.categorical:
        order = np.argsort(s.xf, kind="mergesort")
        s = Series(x=s.xf[order], y=s.y[order], yerr=None if s.yerr is None else s.yerr[order], kind=s.kind)
    t = spec.get("transform") or {}
    if t and not s.categorical:
        s = Series(
            x=s.xf * float(t.get("x_scale", 1.0)) + float(t.get("x_offset", 0.0)),
            y=s.y * float(t.get("y_scale", 1.0)) + float(t.get("y_offset", 0.0)),
            kind=s.kind,
        )
    return s


@functools.lru_cache(maxsize=1024)
def _hash_reference(name: str, spec: str, path: Path, _state: tuple[int, int, int]) -> str:
    return _series_hash(_read_reference(name, json.loads(spec), path))


def rules_note(was: Any) -> str | None:
    """How a result judged by gate rules ``was`` (None: from before they were recorded) stands to the ones
    pawtrace judges by now; None when they're the same."""
    if was == GATE_RULES:
        return None
    return f"judged by gate rules {was if was is not None else '(version not recorded)'}, pawtrace's are now {GATE_RULES}"


def _series_hash(s: Series) -> str:
    """Hash of a resolved series, to 12 digits (the last bits of a mean can differ between machines)."""
    doc = s.to_json()
    num = {k: [v if isinstance(v, str) else f"{v:.12g}" for v in doc[k]] for k in ("x", "y", "yerr") if k in doc}
    return hashlib.sha256(json.dumps(num, sort_keys=True).encode()).hexdigest()[:16]


def _field(obj: Any, dotted: str) -> Any:
    cur = obj
    for part in str(dotted).split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.lstrip("-").isdigit():
            cur = cur[int(part)]
        else:
            return None
    return cur
