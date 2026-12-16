"""What a panel's score stands on: one seed or the mean of several, and the readings beside it.

A stage score (:func:`pawtrace.replication.score`) reads one headline per panel. ``run.headline``
says how the panel's listed seeds (``run.seeds``) make it:

    first-seed   the record on the first listed seed (the default; what every snapshot before
                 ``run.headline`` existed used)
    mean         one record per listed seed, combined: each series' mean over the seeds (sd as its
                 error bar), the gates judged on the mean; the spread (sd, min, max) of every
                 short series and every scalar metric, and how many seeds pass on their own, go
                 in the score beside it

Records with ``role: sensitivity`` are never the headline: they're listed beside it, each label
checked on the gates of the series it holds.

Lint helpers here too: a panel's seed list against the ledger entry that says how many repeats the
paper's numbers rest on, and ledger entries that adopt a sensitivity reading no record holds.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import numpy as np

from .data import PanelData, Series

STATS_MAX_POINTS = 64   # series longer than this keep only their mean in the combined data, not their spread
_REPEATS = re.compile(r"(^|[._-])(repeats?|seeds?|replicates?|n_runs|runs_per)($|[._-])")


def _f(v: Any) -> float | None:
    v = float(v)
    return v if np.isfinite(v) else None


def data_hash(rec: dict[str, Any]) -> str:
    """Hash of a record's data: what a frozen seed set pins."""
    return hashlib.sha256(json.dumps(rec.get("data"), sort_keys=True, default=str).encode()).hexdigest()[:16]


def seed_set(records: list[dict[str, Any]]) -> dict[str, Any]:
    """The seeds a combined headline rests on: seeds, record ids and one hash over (seed, id, data)."""
    rows = sorted(((int(r["seed"]), r["id"], data_hash(r)) for r in records))
    return {"seeds": [s for s, _, _ in rows], "runs": [i for _, i, _ in rows],
            "hash": hashlib.sha256(json.dumps(rows).encode()).hexdigest()[:16]}


def _same_x(a: Series, b: Series) -> bool:
    if a.categorical != b.categorical or len(a) != len(b):
        return False
    if a.categorical:
        return list(a.x) == list(b.x)
    return bool(np.allclose(a.xf, b.xf, equal_nan=True))


def combine(datas: list[PanelData]) -> tuple[PanelData, dict[str, Any], list[str]]:
    """Mean over runs, series by series: (combined data, spread per short series, series left out).

    A series joins when every run has it on the same x; its combined y is the mean (NaN where any
    run has NaN, so a missing cell still fails its gate), yerr the sample sd. The spread is the mean,
    sd, min and max per point, for series of at most :data:`STATS_MAX_POINTS` points."""
    if not datas:
        raise ValueError("nothing to combine")
    out: dict[str, Series] = {}
    spread: dict[str, Any] = {}
    left_out: list[str] = []
    names = list(datas[0].series)
    for d in datas[1:]:
        names += [n for n in d.series if n not in names]
    for name in names:
        ss = [d.series.get(name) for d in datas]
        if any(s is None for s in ss) or not all(_same_x(ss[0], s) for s in ss[1:]):
            left_out.append(name)
            continue
        ys = np.vstack([s.y for s in ss])
        mean = ys.mean(axis=0)
        sd = ys.std(axis=0, ddof=1) if len(ss) > 1 else np.zeros_like(mean)
        first = ss[0]
        out[name] = Series(x=list(first.x) if first.categorical else first.xf.copy(), y=mean, yerr=sd, kind=first.kind)
        if len(first) <= STATS_MAX_POINTS:
            spread[name] = {
                "x": list(first.x) if first.categorical else [_f(v) for v in first.xf],
                "mean": [_f(v) for v in mean], "sd": [_f(v) for v in sd],
                "min": [_f(v) for v in ys.min(axis=0)], "max": [_f(v) for v in ys.max(axis=0)],
            }
    return PanelData(series=out, meta={"combined": "mean", "n": len(datas)}), spread, left_out


def metric_spread(reports: list[dict[str, Any]]) -> dict[str, Any]:
    """Mean, sd, min and max of each scalar metric over per-seed gate reports."""
    vals: dict[str, list[float]] = {}
    for rep in reports:
        for k, v in (rep.get("metrics") or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                vals.setdefault(k, []).append(float(v))
    out: dict[str, Any] = {}
    for k, xs in vals.items():
        if len(xs) != len(reports):  # missing or failed on some seed: no fair spread
            continue
        a = np.asarray(xs, dtype=float)
        out[k] = {"mean": _f(a.mean()), "sd": _f(a.std(ddof=1)) if len(a) > 1 else 0.0,
                  "min": _f(a.min()), "max": _f(a.max())}
    return out


# -- lint ---------------------------------------------------------------------------------


def parse_repeats(value: Any) -> tuple[set[int] | None, int | None]:
    """What a ledger value says about repeats: (the seeds, if it lists them; how many).

    Reads a ``seeds:`` / ``n:`` key of a mapping, a list of seeds, a count, or text like
    ``"0-15 (16 seeds)"``. (None, None) when it can't tell."""
    if isinstance(value, dict):
        for key in ("seeds", "n_seeds", "n", "repeats", "count"):
            if key in value:
                return parse_repeats(value[key])
        return None, None
    if isinstance(value, bool) or value is None:
        return None, None
    if isinstance(value, int):
        return None, value
    if isinstance(value, list):
        try:
            seeds = {int(v) for v in value}
        except (TypeError, ValueError):
            return None, None
        return seeds, len(seeds)
    text = str(value)
    m = re.match(r"\s*(\d+)\s*-\s*(\d+)", text)
    if m and int(m.group(2)) >= int(m.group(1)):
        seeds = set(range(int(m.group(1)), int(m.group(2)) + 1))
        return seeds, len(seeds)
    m = re.search(r"(\d+)\s*(?:seeds?|runs?|repeats?|repetitions?)\b", text)
    if m:
        return None, int(m.group(1))
    if re.fullmatch(r"\s*\d+(\s*,\s*\d+)+\s*", text):
        seeds = {int(v) for v in text.split(",")}
        return seeds, len(seeds)
    return None, None


def repeats_entry(panel: Any, paper: Any) -> dict[str, Any] | None:
    """The ledger entry that says how many repeats this panel's numbers rest on: ``run.seeds_from``,
    else an adopted entry on one of the panel's spec items whose id or item is named like
    ``*.repeats`` / ``*.seeds``."""
    run = panel.cfg.get("run") or {}
    entries = [e for e in (paper.entries or []) if isinstance(e, dict)]
    if run.get("seeds_from"):
        want = str(run["seeds_from"])
        return next((e for e in entries if str(e.get("id")) == want), {"id": want, "_missing": True})
    items = {str(i) for i in (panel.cfg.get("spec_items") or [])}
    for e in entries:
        if str(e.get("status")) != "adopted":
            continue
        eid, item = str(e.get("id")), str(e.get("item"))
        if (item in items or eid in items) and (_REPEATS.search(eid) or _REPEATS.search(item)):
            return e
    return None


def seed_problems(panel: Any, paper: Any) -> list[tuple[str, str]]:
    """(level, message): the panel's seed list against the ledger's repeats entry, and whether a
    panel with several seeds says how they combine."""
    out: list[tuple[str, str]] = []
    run = panel.cfg.get("run") or {}
    try:
        seeds = panel.seeds()
    except Exception:  # noqa: BLE001 - panel lint reports it
        return out
    e = repeats_entry(panel, paper) if paper is not None else None
    if e is not None and e.get("_missing"):
        out.append(("error", f"run.seeds_from names {e['id']!r}, which isn't in the ledger"))
    elif e is not None:
        want, n = parse_repeats(e.get("value"))
        from .prereg import format_seeds

        listed = f"run.seeds lists {len(seeds)} ({format_seeds(seeds)})"
        if want is not None and want != set(seeds):
            out.append(("warn", f"{listed} but ledger {e.get('id')} says seeds {format_seeds(sorted(want))}: "
                                "list the same seeds, and say how they combine (run.headline: mean)"))
        elif want is None and n is not None and n != len(seeds):
            out.append(("warn", f"{listed} but ledger {e.get('id')} says {n}: "
                                "list them, and say how they combine (run.headline: mean)"))
    if len(seeds) > 1 and not run.get("headline"):
        out.append(("warn", f"run.seeds lists {len(seeds)} seeds but not how they combine: stage scores read seed "
                            f"{seeds[0]} only (set run.headline: mean to score their mean, or first-seed to keep this)"))
    return out


def declared_sensitivities(paper: Any, panel_ids: list[str], resolve: Any) -> list[tuple[str, str, str]]:
    """(entry id, panel id, label) for each sensitivity reading an adopted ledger entry declares:
    ``sensitivity: [{panel, label}, ...]``. ``resolve`` turns a short panel name into its id."""
    out: list[tuple[str, str, str]] = []
    for e in paper.entries or []:
        if not isinstance(e, dict) or str(e.get("status")) != "adopted" or not e.get("sensitivity"):
            continue
        raw = e["sensitivity"]
        for s in (raw if isinstance(raw, list) else [raw]):
            if not isinstance(s, dict) or not s.get("label") or not s.get("panel"):
                continue
            try:
                pid = resolve(str(s["panel"]))
            except Exception:  # noqa: BLE001 - spec lint reports a bad panel
                pid = str(s["panel"])
            if pid in panel_ids:
                out.append((str(e.get("id")), pid, str(s["label"])))
    return out


def sensitivity_shape_problems(paper: Any) -> list[str]:
    out = []
    for e in paper.entries or []:
        if not isinstance(e, dict) or "sensitivity" not in e:
            continue
        raw = e["sensitivity"]
        for s in (raw if isinstance(raw, list) else [raw]):
            if not isinstance(s, dict) or not s.get("panel") or not s.get("label"):
                out.append(f"ledger {e.get('id')}: sensitivity entries are {{panel, label}} (the label a "
                           "`pawtrace import --role sensitivity --label` record carries)")
    return out


def missing_sensitivities(project: Any, paper_id: str, panel_id: str | None = None) -> list[str]:
    """Messages for adopted sensitivity readings (ledger ``sensitivity:``) with no record of that label."""
    from .runs import RunStore, is_sensitivity
    from .spec import Paper

    paper = Paper(paper_id, project.paper_dir(paper_id))
    pids = [panel_id] if panel_id else project.panel_ids(paper_id)
    store = RunStore(project.runs_dir)
    have: dict[str, set[str]] = {}
    out = []
    for eid, pid, label in declared_sensitivities(paper, project.panel_ids(paper_id), project.resolve_panel_id):
        if pid not in pids:
            continue
        if pid not in have:
            have[pid] = {str(r.get("label")) for r in store.headers(pid) if is_sensitivity(r)}
        if label not in have[pid]:
            out.append(f"ledger {eid} adopts the sensitivity reading {label!r} on {pid}, but no record has that label "
                       f"(`pawtrace import {pid} --role sensitivity --label '{label}' …`)")
    return out
