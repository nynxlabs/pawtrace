"""The run (or runs) a panel is shown by: the ones its stage score is read from, never just the newest.

``pawtrace status``, ``panels``, ``check`` and ``overlay``, the overview's tallies and every page ask here,
and here asks the scorer (:func:`pawtrace.replication.headline_runs`), so they can't disagree about
which config, seed and settings count. The verdict shown is the saved check of that run, marked when the
panel's gates were edited after it (``gates_changed``), a reference they read differs (``references_changed``) or pawtrace's
gate rules do (``rules``); a mean over seeds has no saved check and is
judged when it's shown.

A panel whose runs all fall outside the score (another config, another seed, other settings, an
earlier stage) has no verdict. Its newest such run is kept apart in ``other``, with ``why`` it isn't
the score. Wiring checks and sensitivity readings are never either.
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import headline as hl
from . import replication as rp
from .data import PanelData
from .panel import Panel, rules_note
from .prereg import format_seeds
from .project import Project
from .runs import RunStore, config_changed, headline_records, last_report, wiring_names


@dataclass
class Shown:
    panel: str
    runs: list[dict[str, Any]] = field(default_factory=list)  # what the score stands on ([]: nothing yet)
    report: dict[str, Any] | None = None    # its verdict, in the form of a saved check
    config: str | None = None               # the config scored
    mean: bool = False                      # ``runs`` are combined, one per listed seed
    gates_changed: bool = False             # the saved check is of other gates than the panel has now
    references_changed: list[str] = field(default_factory=list)     # references the gates read that differ since the verdict
    references_unreadable: list[str] = field(default_factory=list)  # and those whose file isn't here, so nothing says
    rules: str | None = None                # the verdict is by other gate rules than pawtrace's now, or by unrecorded ones
    carried: str | None = None              # the snapshot whose result stands (nothing ran in this stage)
    other: dict[str, Any] | None = None     # the newest run outside the score, when there's no score
    why: str | None = None                  # why ``other`` isn't the score
    total: int = 0                          # every record of the panel, whatever it is

    @property
    def run(self) -> dict[str, Any] | None:
        """The run the score stands on (of a mean, its last seed's)."""
        return self.runs[-1] if self.runs else None

    @property
    def label(self) -> str:
        """The run, in words: its id, or the seeds of a mean."""
        if self.mean and self.runs:
            return f"mean of seeds {format_seeds([int(r['seed']) for r in self.runs])}" if len(self.runs) > 1 else self.runs[0]["id"]
        return self.runs[-1]["id"] if self.runs else ""

    @property
    def data(self) -> PanelData:
        """What the score is judged on."""
        datas = [PanelData.from_json(r["data"]) for r in self.runs]
        return hl.combine(datas)[0] if self.mean else datas[-1]

    def to_plot(self) -> tuple[str, PanelData, dict[str, Any] | None, str | None]:
        """(label, data, verdict, why it isn't the score) of what's shown: the score's run or mean, else ``other``."""
        if self.runs:
            return self.label, self.data, self.report, None
        assert self.other is not None
        return self.other["id"], PanelData.from_json(self.other["data"]), last_report(self.other), self.why

    def other_json(self) -> dict[str, Any] | None:
        """``other`` as the views and ``--json`` give it: never under the keys a score uses."""
        if self.other is None:
            return None
        rep = last_report(self.other) or {}
        return {"run": self.other["id"], "source": self.other.get("source"), "config": self.other.get("config_name"),
                "seed": self.other.get("seed"), "why": self.why, "pass": rep.get("pass"),
                "n_passed": rep.get("n_passed"), "n_required": rep.get("n_required")}

    def marks(self) -> dict[str, Any]:
        """What a reader has to know about the verdict beyond pass or fail; only what applies."""
        out: dict[str, Any] = {}
        if len(self.runs) > 1:
            out["scored_runs"] = [r["id"] for r in self.runs]
        if self.gates_changed:
            out["gates_changed"] = True
        for key in ("references_changed", "references_unreadable"):
            if getattr(self, key):
                out[key] = getattr(self, key)
        if self.rules:
            out["gate_rules_changed"] = self.rules
        if self.carried:
            out["carried"] = self.carried
        if self.other is not None:
            out["other_run"] = self.other_json()
        return out

    def note(self) -> str:
        """:meth:`marks` in words ("" when there's nothing to add)."""
        bits = ["gates changed since"] if self.gates_changed else []
        bits += [f"reference {', '.join(self.references_changed)} changed since"] if self.references_changed else []
        bits += [self.rules] if self.rules else []
        if bits and not self.carried:
            bits[-1] += f": `pawtrace check {self.panel}`"
        bits += [f"can't read reference {', '.join(self.references_unreadable)} here"] if self.references_unreadable else []
        bits += [f"carried from {self.carried}"] if self.carried else []
        return "; ".join(bits) or self.other_text()

    @property
    def stale(self) -> str:
        """What the verdict was judged by that isn't so now, in a word or two for beside it ("" when nothing)."""
        return ", ".join([*(["old gates"] if self.gates_changed else []), *(["old references"] if self.references_changed else []),
                          *(["old gate rules"] if self.rules else [])])

    def other_text(self) -> str:
        """One line on ``other``: "not the score (config x, not y): FAIL 1/3"."""
        o = self.other_json()
        if o is None:
            return ""
        verdict = "not checked" if o["pass"] is None else f"{'PASS' if o['pass'] else 'FAIL'} {o['n_passed']}/{o['n_required']}"
        return f"not the score ({o['why']}): {verdict}"


def shown(project: Project, panel_id: str, store: RunStore | None = None, panel: Panel | None = None) -> Shown:
    """What to show for ``panel_id``. Cheap: no run's data is read, except a mean's (kept while nothing changes)."""
    store = store or RunStore(project.runs_dir)
    recs = store.lazy(panel_id)
    out = Shown(panel_id, total=len(recs))
    heads = headline_records(recs, wiring_names(project, panel_id))
    try:
        panel = panel or Panel.load(project, panel_id)
        gates = panel.check_hash()
        stage, legacy, under = _stage(project, panel.paper)
        config, seed = rp._scored_as(under, None, None)
        mine = [r for r in heads if stage is None or r.get("stage") == stage or (legacy and not r.get("stage"))]
        head = rp.headline_runs(panel, mine, config=config, seed=seed)
    except Exception as exc:  # noqa: BLE001 - a broken panel shows in lint; its runs are still worth naming
        if heads:
            out.other, out.why = heads[-1], f"the panel can't be read: {exc}"
        return out
    out.config = head.config
    if head.used:
        out.runs, out.mean = head.used, head.mode == "mean"
        if out.mean:
            out.report = _mean_report(panel, store, out)
            _references(panel, out, dict.fromkeys(panel.read_references(), ""))
            out.references_changed = []   # judged just now
        else:
            out.report = last_report(head.used[0])
            saved = (head.used[0].get("checks") or [{}])[-1]
            out.gates_changed = bool(out.report and saved.get("gates_hash") and saved["gates_hash"] != gates)
            if out.report:
                out.rules = rules_note(saved.get("gate_rules"))
                _references(panel, out, saved.get("references") or {})
        return out
    if under and not head.candidates and not head.side and _carried(panel, out, under, head, seed, recs):
        return out
    pool = head.candidates or mine or heads
    if pool:
        out.other = pool[-1]
        out.why = _why_not(panel, out.other, head, stage, legacy)
    return out


def _references(panel: Panel, out: Shown, was: dict[str, str]) -> None:
    changed, missing = panel.moved_references(was)
    out.references_changed, out.references_unreadable = sorted(changed), sorted(missing)


def _stage(project: Project, paper: str) -> tuple[str | None, bool, dict[str, Any] | None]:
    """(the stage this checkout is in, whether runs from before stages count in it, the snapshot similar work
    builds on). No stage: every run counts."""
    try:
        cur = rp.current(project, paper)
    except (rp.StageError, ValueError, OSError):  # shows in lint
        cur = None
    if not cur:
        return None, True, None
    return cur["stage"], cur.get("base") is None, rp._frozen_under(project, paper) if cur["stage"] == rp.SIMILAR else None


def _why_not(panel: Panel, rec: dict[str, Any], head: rp.HeadlineRuns, stage: str | None, legacy: bool) -> str:
    if stage is not None and rec.get("stage") != stage and not (legacy and not rec.get("stage")):
        return f"from the {rec['stage']} stage, not {stage}" if rec.get("stage") else f"from before the {stage} stage"
    if head.side:
        return rp._side_why(head.side)
    if of := next((x["why"] for x in head.skipped if x["run"] == rec["id"]), None):
        return of
    if head.config is not None and rec.get("config_name") != head.config:
        if rec.get("config_name") is not None:
            return f"config {rec['config_name']}, not {head.config}"
        if rec.get("source") != "import" or rec not in head.candidates:
            return f"it names no config, and the score is read from {head.config}"
    changed = None if rec.get("source") == "import" else \
        config_changed(rec, panel.configs().get(head.config) or {} if head.config else {}, panel.neutral_keys())
    if changed:
        return changed
    if head.mode == "mean":
        return f"seed {rec.get('seed')} alone; the mean also needs seed{'s' if len(head.missing) > 1 else ''} {format_seeds(head.missing)}"
    return f"seed {rec.get('seed')}, not {head.seeds[0]}"


def _carried(panel: Panel, out: Shown, under: dict[str, Any], head: rp.HeadlineRuns, seed: int | None, recs: list[dict[str, Any]]) -> bool:
    row: dict[str, Any] = {"gates_hash": panel.check_hash(), "configs": rp.panel_configs(panel)}
    if not rp._carry(panel, row, under, panel.id, head.config, head.mode, seed):
        return False
    ids = [row["run"]] if row.get("run") else (row.get("seed_set") or {}).get("runs") or []
    runs = [r for r in recs if r["id"] in ids]
    out.runs = runs if len(runs) == len(ids) else []   # the snapshot holds the verdict either way
    out.mean, out.carried = head.mode == "mean", row["carried"]
    out.rules = rules_note((row.get("inputs") or {}).get("gate_rules"))
    out.references_unreadable = row.get("unreadable") or []
    failing = set(row.get("failing") or [])
    out.report = {"pass": bool(row["pass"]), "n_passed": row["n_passed"], "n_required": row["n_required"],
                  "gates": {g: {"pass": g not in failing, "required": True} for g in panel.required_gates()},
                  "metrics": row.get("metrics") or {}}
    return True


# A mean is judged from every seed's data, too much to read again for each page: kept by the state of the
# files it came from.
_MEANS: OrderedDict[Any, dict[str, Any]] = OrderedDict()
_MEANS_LOCK = threading.Lock()


def _file_key(path: Path) -> tuple[str, int, int]:
    st = path.stat()
    return str(path), st.st_mtime_ns, st.st_size


def _mean_report(panel: Panel, store: RunStore, out: Shown) -> dict[str, Any] | None:
    try:
        files = [store.path(panel.id, r["id"]) for r in out.runs]
        files += [panel.path, *(panel.project.path(x["path"]) for x in (panel.cfg.get("references") or {}).values())]
        key = tuple(_file_key(Path(p)) for p in files)
        with _MEANS_LOCK:
            if key in _MEANS:
                _MEANS.move_to_end(key)
                return _MEANS[key]
        rep = panel.check(out.data).to_json()
    except Exception:  # noqa: BLE001 - a reference that can't be read shows in lint: no verdict
        return None
    with _MEANS_LOCK:
        _MEANS[key] = rep
        while len(_MEANS) > 256:
            _MEANS.popitem(last=False)
    return rep
