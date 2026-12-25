"""What a stage score stands on: record roles (sensitivity readings beside the headline), imports
matched on their config, a mean-over-seeds headline with its frozen seed set, and the lint that
compares a panel's seeds with the ledger and imports with the panel's declared outputs.

Uses the project from ``test_runs_cli`` (paper ``demo``, panel ``p1``, ``y_i = a (i + seed)``, gate
``window_mean(y) >= 5``): ``paper_only`` (a = 1) has mean 4.5 + seed, so it fails at seed 0 and
passes from seed 1; ``adopted`` (a = 2) passes everywhere."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from pawtrace import headline as hl
from pawtrace import replication as rp
from pawtrace.data import PanelData, Series
from pawtrace.gates import evaluate
from pawtrace.project import Project
from pawtrace.runs import RunStore
from pawtrace.shown import shown
from test_replication import LEDGER, PANEL, SPEC, commit, edit_yaml, freeze, lint_errors
from test_runs_cli import _git, call, jcall, make_project


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("PAWTRACE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PAWTRACE_CODE_DIR", str(tmp_path / "code"))
    monkeypatch.delenv("PAWTRACE_ACTOR", raising=False)


def two_series_panel(o):
    """p1 with a second output z and a gate on it, like a panel with two scenarios."""
    o["outputs"] = {"y": {"kind": "curve", "x": "i", "y": "y"}, "z": {"kind": "curve", "x": "i", "y": "z"}}
    o["metrics"]["mz"] = {"op": "window_mean", "of": "run.z"}
    o["gates"]["gz"] = {"check": "at_most", "value": "mz", "max": 3, "why": "z stays low"}


def panel_json(path: Path, *, a: float, seed: int, z: float | None = None, config: str | None = None) -> Path:
    series = {"y": Series.from_y([a * (i + seed) for i in range(10)])}
    if z is not None:
        series["z"] = Series.from_y([z] * 10)
    meta = {"seed": seed, **({"config": config} if config else {})}
    path.write_text(json.dumps(PanelData(series=series, meta=meta).to_json()))
    return path


@pytest.fixture
def staged(tmp_path, capsys):
    r = make_project(tmp_path)
    edit_yaml(r, PANEL, lambda o: o.pop("import"))   # no mapping: *.panel.json files, seed from meta
    assert jcall(capsys, r, "stage", "start", "demo")[0] == 0
    commit(r, "staged")
    return r


# -- the gate engine: checking part of a panel ------------------------------------------------


def test_partial_check_judges_only_the_gates_of_the_series_present():
    cfg = {"metrics": {"my": {"op": "window_mean", "of": "run.y"}, "mz": {"op": "window_mean", "of": "run.z"},
                       "both": {"op": "across", "of": ["my", "mz"], "stat": "max"}},
           "gates": {"gy": {"check": "at_least", "value": "my", "min": 1},
                     "gz": {"check": "at_most", "value": "mz", "max": 3},
                     "gb": {"check": "at_most", "value": "both", "max": 100}}}
    inputs = {"run.y": Series.from_y([2.0] * 5)}
    full = evaluate(cfg, inputs)
    assert full.to_json()["n_required"] == 3 and not full.passed
    part = evaluate(cfg, inputs, partial=True).to_json()
    assert part["n_required"] == 1 and part["pass"] is True
    assert part["skipped"] == {"gz": ["run.z"], "gb": ["run.z"]}
    assert part["gates_hash"] == full.gates_hash   # still the panel's gates


# -- record roles: sensitivity readings ---------------------------------------------------------


def test_sensitivity_import_is_never_the_headline(staged, tmp_path, capsys):
    edit_yaml(staged, PANEL, two_series_panel)
    commit(staged, "two outputs")
    main = panel_json(tmp_path / "main.panel.json", a=2.0, seed=0, z=1.0)
    sens = panel_json(tmp_path / "low.panel.json", a=1.0, seed=0)          # only y, and it fails y's gate
    code, data = jcall(capsys, staged, "import", "p1", str(main), "--config", "adopted")
    assert code == 0 and data["warnings"] == []
    code, data = jcall(capsys, staged, "import", "p1", str(sens), "--role", "sensitivity", "--label", "low a")
    assert code == 1
    (row,) = data["imported"]
    assert row["role"] == "sensitivity" and row["label"] == "low a"
    rep = row["report"]
    assert rep["n_required"] == 1 and rep["skipped"] == {"gz": ["run.z"]}   # z isn't in it: not checked, not failed
    proj = Project.find(staged)
    store = RunStore(proj.runs_dir)
    rec = store.load("demo/p1", row["run"])
    assert rec["role"] == "sensitivity" and rec["label"] == "low a" and rec["config_name"] is None
    # the newest record is the sensitivity one, but status and the stage score skip it
    assert shown(proj, "demo/p1", store).run["config_name"] == "adopted"
    sc = rp.score(proj, "demo", "paper-only", legacy=True)
    p1 = sc["panels"]["demo/p1"]
    assert p1["config"] == "adopted" and p1["pass"] is True and sc["score"]["gates_passed"] == 2
    (s,) = p1["sensitivity"]
    assert s["label"] == "low a" and s["n_required"] == 1 and s["pass"] is False and s["skipped"] == ["gz"]
    # re-checking it keeps it partial
    code, data = jcall(capsys, staged, "check", "p1", "--run", row["run"])
    assert data["runs"][0]["report"]["n_required"] == 1
    # the report lists it beside the headline
    code, out, _ = call(capsys, "stage", "report", "demo", "--project", str(staged))
    assert "Sensitivity readings" in out and "| paper-only/now (live) | demo/p1 | low a | 0 | 0/1 |" in out


def test_role_needs_a_label_and_one_file_is_one_record(staged, tmp_path, capsys):
    f = panel_json(tmp_path / "x.panel.json", a=2.0, seed=0)
    code, data = jcall(capsys, staged, "import", "p1", str(f), "--role", "sensitivity")
    assert code == 2 and "needs --label" in data["error"]
    code, data = jcall(capsys, staged, "import", "p1", str(f), "--label", "x")
    assert code == 2 and "--role" in data["error"]
    code, data = jcall(capsys, staged, "import", "p1", str(f), "--config", "nope")
    assert code == 2 and "no config 'nope'" in data["error"]
    assert jcall(capsys, staged, "import", "p1", str(f), "--config", "adopted")[0] == 0
    assert jcall(capsys, staged, "import", "p1", str(f), "--config", "adopted")[0] == 0     # same again: same record
    code, data = jcall(capsys, staged, "import", "p1", str(f), "--role", "sensitivity", "--label", "x")
    assert code == 2 and "already imported" in data["error"]


# -- imports matched on their config ----------------------------------------------------------


def test_an_import_of_another_config_cant_become_the_headline(staged, tmp_path, capsys):
    proj = Project.find(staged)
    good = panel_json(tmp_path / "good.panel.json", a=2.0, seed=0)
    other = panel_json(tmp_path / "other.panel.json", a=1.0, seed=0)
    assert jcall(capsys, staged, "import", "p1", str(good), "--config", "adopted")[0] == 0
    assert jcall(capsys, staged, "import", "p1", str(other), "--config", "paper_only")[0] == 1   # newer, seed 0
    p1 = rp.score(proj, "demo", "paper-only", legacy=True)["panels"]["demo/p1"]
    assert p1["config"] == "adopted" and p1["pass"] is True
    # once the panel has a named import, unnamed ones (from before --config) stop counting, on every seed
    unnamed = panel_json(tmp_path / "unnamed.panel.json", a=0.5, seed=0)
    code, data = jcall(capsys, staged, "import", "p1", str(unnamed))
    assert any("no --config" in w for w in data["warnings"])
    p1 = rp.score(proj, "demo", "paper-only", legacy=True)["panels"]["demo/p1"]
    assert p1["config"] == "adopted" and p1["pass"] is True
    assert jcall(capsys, staged, "import", "p1", str(panel_json(tmp_path / "u1.panel.json", a=2.0, seed=1)))[0] == 0
    one = rp.score(proj, "demo", "paper-only", legacy=True, seed=1)["panels"]["demo/p1"]
    assert one.get("run") is None


def test_runs_and_unnamed_imports_keep_the_old_newest_rule(staged, tmp_path, capsys):
    """Before any named import, the newest of a run and an unnamed import scores, as it always did."""
    proj = Project.find(staged)
    assert jcall(capsys, staged, "run", "p1")[0] == 0                         # adopted, passes
    assert jcall(capsys, staged, "import", "p1", str(panel_json(tmp_path / "u.panel.json", a=0.5, seed=0)))[0] == 1
    p1 = rp.score(proj, "demo", "paper-only", legacy=True)["panels"]["demo/p1"]
    assert p1["config"] is None and p1["pass"] is False


def test_unnamed_imports_still_score_as_before(staged, tmp_path, capsys):
    """Records imported before --config existed keep their score (frozen snapshots reproduce)."""
    proj = Project.find(staged)
    for s in (0, 1):
        assert jcall(capsys, staged, "import", "p1", str(panel_json(tmp_path / f"s{s}.panel.json", a=1.0, seed=s)))[0] in (0, 1)
    p1 = rp.score(proj, "demo", "paper-only", legacy=True)["panels"]["demo/p1"]
    assert p1["config"] is None and p1["seed"] == 0 and p1["pass"] is False   # seed 0, as before
    assert set(p1) == {"gates_hash", "configs", "config", "seed", "n_required", "n_passed", "run", "pass", "failing",
                       "import_warnings", "data_hash"}


def test_import_without_a_mapping_reads_the_seed_from_meta_or_the_flag(staged, tmp_path, capsys):
    f = panel_json(tmp_path / "a.panel.json", a=2.0, seed=3)
    code, data = jcall(capsys, staged, "import", "p1", str(f))
    assert data["imported"][0]["seed"] == 3
    g = panel_json(tmp_path / "b.panel.json", a=2.0, seed=1)
    code, data = jcall(capsys, staged, "import", "p1", str(g), "--seed", "7")
    assert data["imported"][0]["seed"] == 7
    code, data = jcall(capsys, staged, "import", "p1", str(g), "--seed", "8")   # same file, another seed
    assert code == 2 and "already imported" in data["error"]
    edit_yaml(staged, PANEL, lambda o: o["run"].update(seeds=[2, 0, 2]))
    from pawtrace.panel import Panel
    assert Panel.load(Project.find(staged), "p1").seeds() == [2, 0]


# -- a mean-over-seeds headline ---------------------------------------------------------------


def mean_panel(o):
    o["run"]["seeds"] = "0-2"
    o["run"]["headline"] = "mean"


def test_mean_headline_scores_the_mean_over_the_listed_seeds(staged, capsys):
    edit_yaml(staged, PANEL, mean_panel)
    commit(staged, "mean headline")
    proj = Project.find(staged)
    assert jcall(capsys, staged, "run", "p1", "--config", "paper_only", "--seed", "0")[0] == 1
    p1 = rp.score(proj, "demo", "paper-only", legacy=True, config="paper_only")["panels"]["demo/p1"]
    assert p1["missing_seeds"] == [1, 2] and p1["n_passed"] == 0
    code, data = freeze(capsys, staged, "early", "--config", "paper_only")
    assert code == 2 and "seeds 1, 2" in data["error"]
    for s in ("1", "2"):
        jcall(capsys, staged, "run", "p1", "--config", "paper_only", "--seed", s)
    p1 = rp.score(proj, "demo", "paper-only", legacy=True, config="paper_only")["panels"]["demo/p1"]
    # seed 0 alone fails (4.5); the mean of 4.5, 5.5, 6.5 passes
    assert p1["headline"] == "mean" and p1["pass"] is True and p1["seeds_passing"] == 2
    assert p1["seed_set"]["seeds"] == [0, 1, 2] and len(p1["seed_set"]["runs"]) == 3
    assert p1["metrics"]["m"] == pytest.approx(5.5)
    m = p1["spread"]["metrics"]["m"]
    assert (m["mean"], m["sd"], m["min"], m["max"]) == pytest.approx((5.5, 1.0, 4.5, 6.5))
    y = p1["spread"]["series"]["y"]
    assert y["mean"][1] == pytest.approx(2.0) and y["min"][1] == pytest.approx(1.0) and y["max"][1] == pytest.approx(3.0)
    # --seed still scores one seed
    one = rp.score(proj, "demo", "paper-only", legacy=True, config="paper_only", seed=0)["panels"]["demo/p1"]
    assert one["seed"] == 0 and one["pass"] is False and "seed_set" not in one
    # freeze keeps the seed set; lint catches a record behind it changing
    code, data = freeze(capsys, staged, "mean-pass", "--config", "paper_only")
    assert code == 0, data
    snap = data["snapshot"]["panels"]["demo/p1"]
    assert snap["seed_set"] == p1["seed_set"] and data["snapshot"]["score"]["gates_passed"] == 1
    assert lint_errors(capsys, staged) == (0, [])
    rec_path = RunStore(proj.runs_dir).path("demo/p1", snap["seed_set"]["runs"][1])
    rec = json.loads(rec_path.read_text())
    rec["data"]["series"]["y"]["y"][0] = 99.0
    rec_path.write_text(json.dumps(rec))
    code, errs = lint_errors(capsys, staged)
    assert any("records behind demo/p1's headline mean changed" in e for e in errs)
    code, out, _ = call(capsys, "stage", "report", "demo", "--project", str(staged))
    assert "1/1 PASS (mean of 3 seeds; 2 pass alone)" in out


def test_sensitivity_readings_follow_the_mean_headline(staged, tmp_path, capsys):
    edit_yaml(staged, PANEL, mean_panel)
    commit(staged, "mean headline")
    proj = Project.find(staged)
    for s in (0, 1):
        f = panel_json(tmp_path / f"low{s}.panel.json", a=1.0, seed=s)
        assert jcall(capsys, staged, "import", "p1", str(f), "--role", "sensitivity", "--label", "low a")[0] in (0, 1)
    p1 = rp.score(proj, "demo", "paper-only", legacy=True)["panels"]["demo/p1"]
    assert "seed_set" not in p1 and p1["n_passed"] == 0          # no headline records at all
    (s,) = p1["sensitivity"]
    assert s["combine"] == "mean" and s["seed_set"]["seeds"] == [0, 1]
    assert s["metrics"]["m"] == pytest.approx(5.0) and s["pass"] is True and s["seeds_passing"] == 1
    # a series one seed lacks is left out of the mean, and says so
    f = tmp_path / "low2.panel.json"
    f.write_text(json.dumps(PanelData(series={"w": Series.from_y([1.0])}, meta={"seed": 2}).to_json()))
    jcall(capsys, staged, "import", "p1", str(f), "--role", "sensitivity", "--label", "low a")
    (s,) = rp.score(proj, "demo", "paper-only", legacy=True)["panels"]["demo/p1"]["sensitivity"]
    assert s["left_out"] == ["y", "w"] and s["skipped"] == ["g"]


def test_combine_leaves_out_series_that_dont_line_up():
    a = PanelData(series={"y": Series.from_y([1.0, 2.0]), "t": Series(x=["p", "q"], y=[1.0, np.nan])})
    b = PanelData(series={"y": Series.from_y([3.0, 4.0, 5.0]), "t": Series(x=["p", "q"], y=[3.0, 1.0])})
    data, spread, left = hl.combine([a, b])
    assert left == ["y"] and list(data.series) == ["t"]
    assert data.series["t"].y[0] == pytest.approx(2.0) and np.isnan(data.series["t"].y[1])   # a missing cell stays missing
    assert spread["t"]["mean"] == [2.0, None]


# -- lint -------------------------------------------------------------------------------------


def repeats_entry(o, value="0-15 (16 seeds)"):
    o["entries"] = [{"id": "gap.repeats", "item": "eq.1", "type": "gap-fill", "value": {"seeds": value},
                     "source": "convention", "reason": "the paper doesn't say how many runs", "status": "adopted"}]


def panel_warnings(capsys, root):
    code, data = jcall(capsys, root, "lint")
    return [p["message"] for p in data["problems"] if p.get("panel") == "demo/p1"]


def test_lint_compares_the_panel_seeds_with_the_ledger(staged, capsys):
    edit_yaml(staged, LEDGER, repeats_entry)
    edit_yaml(staged, PANEL, lambda o: o["run"].update(seeds=[0]))
    warns = panel_warnings(capsys, staged)
    assert any("run.seeds lists 1 (0) but ledger gap.repeats says seeds 0-15" in w for w in warns)
    edit_yaml(staged, PANEL, lambda o: o["run"].update(seeds="0-15"))
    warns = panel_warnings(capsys, staged)
    assert any("not how they combine" in w for w in warns)
    edit_yaml(staged, PANEL, lambda o: o["run"].update(headline="mean"))
    assert not any("seeds" in w for w in panel_warnings(capsys, staged))
    edit_yaml(staged, PANEL, lambda o: o["run"].update(headline="median", seeds_from="gap.nope"))
    code, data = jcall(capsys, staged, "lint")
    errs = [p["message"] for p in data["problems"] if p["level"] == "error"]
    assert any("run.headline 'median'" in e for e in errs) and any("gap.nope" in e for e in errs)


@pytest.mark.parametrize("value, want", [
    ("0-15 (16 seeds)", (set(range(16)), 16)), ([0, 1, 2], ({0, 1, 2}, 3)), (5, (None, 5)),
    ("five runs", (None, None)), ("16 seeds on the GPU build", (None, 16)), ({"n": 4}, (None, 4)), ("0, 2, 4", ({0, 2, 4}, 3)),
])
def test_parse_repeats(value, want):
    assert hl.parse_repeats(value) == want


def test_import_warns_on_dropped_outputs_and_unrecorded_sensitivities(staged, tmp_path, capsys):
    edit_yaml(staged, PANEL, two_series_panel)
    edit_yaml(staged, LEDGER, lambda o: o.update(entries=[{
        "id": "dev.low_a", "item": "eq.1", "type": "deviation", "value": {"a": 1.0}, "source": "deviation",
        "reason": "a sensitivity check at low a", "status": "adopted", "tested_on": {"seeds": [0], "runs": []},
        "sensitivity": [{"panel": "p1", "label": "low a"}]}]))
    commit(staged, "outputs + sensitivity")
    f = panel_json(tmp_path / "y.panel.json", a=2.0, seed=0)               # no z
    code, data = jcall(capsys, staged, "import", "p1", str(f), "--config", "adopted")
    assert any("no z (declared under outputs:)" in w for w in data["warnings"])
    assert any("dev.low_a adopts the sensitivity reading 'low a'" in w for w in data["warnings"])
    code, data = jcall(capsys, staged, "lint")
    assert any("dev.low_a adopts" in p["message"] for p in data["problems"])
    s = panel_json(tmp_path / "low.panel.json", a=1.0, seed=0)
    code, data = jcall(capsys, staged, "import", "p1", str(s), "--role", "sensitivity", "--label", "low a")
    assert data["warnings"] == []      # a sensitivity record may hold part of the panel
    code, data = jcall(capsys, staged, "lint")
    assert not any("dev.low_a adopts" in p["message"] for p in data["problems"])
    edit_yaml(staged, LEDGER, lambda o: o["entries"][0].update(sensitivity=[{"label": "no panel"}]))
    assert any("sensitivity entries are {panel, label}" in e for e in lint_errors(capsys, staged)[1])


# -- side analyses: panels beside the score -----------------------------------------------------


def _side(r, required=False):
    """A second panel p2, a copy of p1 marked ``scored: false``."""
    import yaml
    o = yaml.safe_load((r / PANEL).read_text())
    o.update(panel="p2", scored=False)
    for g in o["gates"].values():
        g["required"] = required
    path = (r / PANEL).with_name("p2.yaml")
    path.write_text(yaml.safe_dump(o))
    return path


def test_a_side_analysis_is_listed_but_not_in_the_totals(staged, capsys):
    assert jcall(capsys, staged, "run", "demo/p1", "--config", "adopted", "--seed", "0")[0] == 0
    proj = Project.load(staged / "pawtrace.yaml")
    before = rp.score(proj, "demo", "paper-only", legacy=True)["score"]
    assert "side_panels" not in before
    _side(staged)
    jcall(capsys, staged, "run", "demo/p2", "--config", "adopted", "--seed", "0")
    got = rp.score(proj, "demo", "paper-only", legacy=True)
    assert got["score"] == {**before, "side_panels": 1}
    assert got["panels"]["demo/p2"]["scored"] is False and got["panels"]["demo/p2"]["run"]
    assert "scored" not in got["panels"]["demo/p1"]
    assert not [e for e in lint_errors(capsys, staged) if "scored" in str(e)]
    text = rp.render_report(rp.report(proj, "demo"))
    row = next(l for l in text.splitlines() if l.startswith("| demo/p2 |"))
    name, ok = next(iter(got["panels"]["demo/p2"]["reported"].items()))
    assert f"side analysis, not in the total: {name} {'yes' if ok else 'no'}" in row
    assert "side analysis" not in next(l for l in text.splitlines() if l.startswith("| demo/p1 |"))


def test_a_side_analysis_missing_seeds_doesnt_block_the_freeze(staged, capsys):
    jcall(capsys, staged, "run", "demo/p1", "--config", "adopted", "--seed", "0")
    path = _side(staged)
    edit_yaml(staged, path.relative_to(staged), lambda o: o["run"].update(seeds=[0, 1], headline="mean"))
    jcall(capsys, staged, "run", "demo/p2", "--config", "adopted", "--seed", "0")
    commit(staged, "a side analysis with one of two seeds")
    code, out = call(capsys, "stage", "freeze", "demo", "--name", "with-side", "--project", str(staged))[:2]
    assert code == 0 and "1 side analyses not counted" in out


def test_scored_false_cant_hide_a_required_gate(staged, capsys):
    proj = Project.load(staged / "pawtrace.yaml")
    before = rp.score(proj, "demo", "paper-only", legacy=True)["score"]
    path = _side(staged, required=True)
    assert any("scored: false" in str(e) for e in lint_errors(capsys, staged))
    got = rp.score(proj, "demo", "paper-only", legacy=True)["score"]
    assert got["panels"] == before["panels"] + 1 and got["gates_required"] == before["gates_required"] * 2
    path.write_text(path.read_text().replace("scored: false", "scored: 'no'"))
    assert any("true or false" in str(e) for e in lint_errors(capsys, staged))
