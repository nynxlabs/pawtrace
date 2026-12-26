"""Panels held for a person's check of their figure values: outside the stage score, always counted
beside it, and only while they never ran.

``demo/p1`` is ``test_runs_cli``'s panel (one gate, passes on ``adopted``); ``demo/p2`` is a copy whose
threshold an agent read off a figure."""
from __future__ import annotations

import json
import subprocess

import pytest
import yaml

from pawtrace import board
from pawtrace import replication as rp
from pawtrace.project import Project
from test_replication import PANEL, _isolated_state, commit, freeze, lint_errors  # noqa: F401 - the fixture isolates state
from test_runs_cli import call, jcall, make_project

BY_EYE = {"from": "figure", "figure": "Fig. 2", "method": "by-eye", "by": "agent"}
P2 = PANEL.replace("p1.yaml", "p2.yaml")
HELD = {"held_panels": 1, "held_gates": 1}


@pytest.fixture
def held(tmp_path, capsys):
    r = make_project(tmp_path)
    o = yaml.safe_load((r / PANEL).read_text())
    o["panel"] = "p2"
    next(iter(o["gates"].values()))["source"] = dict(BY_EYE)
    (r / P2).write_text(yaml.safe_dump(o, sort_keys=False))
    assert jcall(capsys, r, "stage", "start", "demo")[0] == 0
    assert jcall(capsys, r, "run", "demo/p1", "--seed", "0")[0] == 0
    commit(r, "one panel ran, one waits")
    return r


def edit(root, fn):
    o = yaml.safe_load((root / P2).read_text())
    fn(o)
    (root / P2).write_text(yaml.safe_dump(o, sort_keys=False))


def gate(o):
    return next(iter(o["gates"].values()))


def score(root, **kw):
    return rp.score(Project.find(root), "demo", "paper-only", legacy=True, **kw)


def assert_counted(root, required=2):
    sc = score(root)
    assert "held" not in sc["panels"]["demo/p2"] and "held_panels" not in sc["score"]
    assert (sc["score"]["gates_required"], sc["score"]["panels"]) == (required, 2)


def test_a_panel_waiting_for_a_plot_check_is_held_beside_the_score(held):
    sc = score(held)
    assert sc["score"] == {"gates_passed": 1, "gates_required": 1, "panels_passed": 1, "panels_run": 1, "panels": 1, **HELD}
    assert sc["panels"]["demo/p2"]["held"] == ["gate " + next(iter(yaml.safe_load((held / P2).read_text())["gates"]))]
    assert sc["panels"]["demo/p2"]["n_required"] == 1 and "held" not in sc["panels"]["demo/p1"]


def test_every_place_that_prints_the_score_prints_the_held_count(held, capsys):
    said = "1/1 gates (1 panel held, 1 gate)"
    code, out, _ = call(capsys, "stage", "freeze", "demo", "--name", "a", "--project", str(held))
    assert code == 0 and said in out and "1/1 panels pass" in out
    assert said in call(capsys, "stage", "status", "demo", "--project", str(held))[1]
    text = call(capsys, "stage", "report", "demo", "--project", str(held))[1]
    assert "now (live) 1/1 (1 panel held, 1 gate)" in text
    assert "held for a person's check of its figure values, not in the total (1 gates)" in next(x for x in text.splitlines() if x.startswith("| demo/p2 |"))
    assert "1/1 (1 panel held, 1 gate)" in call(capsys, "status", "--project", str(held))[1]
    assert "1/1 +1 held" in call(capsys, "overview", "--project", str(held))[1]
    snap = board._snap_score({"score": {"gates_passed": 0, "gates_required": 0, "panels_run": 0, "panels": 0, **HELD}})
    assert board.cell_text({"kind": "frozen", "score": snap}) == "no run +1 held"


def test_a_panel_that_ran_is_never_held(held, capsys):
    edit(held, lambda o: gate(o).pop("source"))
    assert jcall(capsys, held, "run", "demo/p2", "--config", "paper_only", "--seed", "3")[0] in (0, 1)  # another config and seed than the scored ones
    edit(held, lambda o: gate(o).update(source=dict(BY_EYE)))
    assert_counted(held)
    code, data = freeze(capsys, held, "a")
    assert code == 2 and "no person has checked" in data["error"]


@pytest.mark.parametrize("change", [{"stage": "code"}, {"role": "sensitivity", "label": "x"}])
def test_a_run_the_score_doesnt_read_still_ends_the_hold(held, change):
    (src,) = (held / "runs/demo/p1").glob("*.json")
    to = held / "runs/demo/p2" / src.name
    to.parent.mkdir(parents=True)
    to.write_text(json.dumps({**json.loads(src.read_text()), "panel": "demo/p2", **change}))
    assert_counted(held)


def test_a_wiring_check_ends_the_hold(held, capsys):
    edit(held, lambda o: o["run"].update(wiring_only=["paper_only"]))
    assert jcall(capsys, held, "run", "demo/p2", "--config", "paper_only", "--seed", "0")[0] in (0, 1)
    assert_counted(held)


def test_deleting_the_runs_doesnt_hold_a_panel_again(held, capsys):
    edit(held, lambda o: gate(o).pop("source"))
    jcall(capsys, held, "run", "demo/p2", "--seed", "0")
    (rec,) = (held / "runs/demo/p2").glob("*.json")
    subprocess.run(["git", "add", "-f", str(rec)], cwd=held, check=True)
    commit(held, "its run")
    rec.unlink()
    edit(held, lambda o: gate(o).update(source=dict(BY_EYE)))
    commit(held, "the run deleted, the threshold marked by-eye")
    assert_counted(held)


def test_a_result_in_a_snapshot_here_ends_the_hold(held, monkeypatch):
    monkeypatch.setattr(rp, "snapshots", lambda *a: [{"panels": {"demo/p2": {"pass": False}}}])
    assert_counted(held)


@pytest.mark.parametrize("source", [{**BY_EYE, "by": "human"}, "text", None])
def test_a_checked_or_printed_value_isnt_held(held, source):
    edit(held, lambda o: gate(o).pop("source") if source is None else gate(o).update(source=source))
    assert_counted(held)


def test_a_reference_without_a_source_isnt_held(held):
    (held / "papers/demo/ref.json").write_text(json.dumps({"series": {"a": {"x": [0, 1], "y": [1.0, 2.0]}}}))
    edit(held, lambda o: (gate(o).pop("source"), o.update(references={"bare": {"path": "papers/demo/ref.json"}})))
    assert_counted(held)


def test_a_config_value_holds_only_the_config_that_has_it(held):
    edit(held, lambda o: (gate(o).pop("source"), o["run"].update(sources={"b": dict(BY_EYE)}), o["run"]["configs"]["paper_only"].update(b=1.0)))
    assert "held_panels" not in score(held)["score"]
    assert score(held, config="paper_only")["panels"]["demo/p2"]["held"] == ["config value b"]


def test_a_side_analysis_stays_a_side_analysis(held):
    edit(held, lambda o: (o.update(scored=False), gate(o).update(required=False)))
    sc = score(held)["score"]
    assert sc["side_panels"] == 1 and "held_panels" not in sc


def test_a_frozen_snapshot_keeps_its_score(held, capsys):
    snap = freeze(capsys, held, "a")[1]["snapshot"]
    assert snap["score"]["held_gates"] == 1
    path = held / "papers/demo/stages/paper-only--a.yaml"
    before = path.read_bytes()
    edit(held, lambda o: gate(o).update(source={**BY_EYE, "by": "human"}))
    assert jcall(capsys, held, "run", "demo/p2", "--seed", "0")[0] in (0, 1)
    rep = rp.report(Project.find(held), "demo")
    assert [c["score"]["gates_required"] for c in rep["columns"]] == [1, 2]
    assert rep["columns"][0]["score"]["held_gates"] == 1 and "held_panels" not in rep["columns"][1]["score"]
    assert path.read_bytes() == before and lint_errors(capsys, held) == (0, [])


def test_a_freeze_still_refuses_what_a_check_wouldnt_settle(held, capsys):
    (held / "papers/demo/ref.json").write_text(json.dumps({"series": {"a": {"x": [0, 1], "y": [1.0, 2.0]}}}))
    edit(held, lambda o: o.update(references={"bare": {"path": "papers/demo/ref.json"}}))
    commit(held, "a held panel with a reference that has no source")
    assert score(held)["score"]["held_panels"] == 1
    code, data = freeze(capsys, held, "a")
    assert code == 2 and "ref.bare: no source" in data["error"] and "no human" not in data["error"]


def test_a_score_with_every_panel_held_cant_be_frozen(held, capsys):
    (held / PANEL).unlink()
    commit(held, "only the held panel is left")
    code, data = freeze(capsys, held, "a")
    assert code == 2 and "every scored panel is held" in data["error"]


def test_a_branch_read_without_a_checkout_sees_deleted_runs_too(held, capsys):
    def at_head():
        repo = board.open_repo(Project.find(held))
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=held, capture_output=True, text=True, check=True).stdout.strip()
        return board._at_commit(repo, Project.find(held), head, "demo", lambda p: rp.score(p, "demo", "paper-only", legacy=True)["score"])

    assert at_head()["held_panels"] == 1
    test_deleting_the_runs_doesnt_hold_a_panel_again(held, capsys)
    assert "held_panels" not in at_head()
