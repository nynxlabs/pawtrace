"""What a score may rest on: a run counts only with the settings its config holds now, a check only
counts for the data it judged, and a frozen snapshot notices when what it was judged against moved.

Uses the project from ``test_runs_cli`` (paper ``demo``, panel ``p1``, ``y_i = a (i + seed)``, gate
``window_mean(y) >= 5``): ``adopted`` (a = 2) passes, ``paper_only`` (a = 1) fails at seed 0."""
from __future__ import annotations

import json
from unittest import mock

import pytest

from pawtrace import replication as rp
from pawtrace.panel import Panel, PanelError
from pawtrace.project import Project
from pawtrace.runs import RunStore, last_report, latest_verdict
from test_replication import PANEL, _isolated_state, commit, edit_yaml, freeze, lint_errors  # noqa: F401 - the fixture isolates state
from test_runs_cli import _git, call, jcall, make_project, run_files


@pytest.fixture
def staged(tmp_path, capsys):
    r = make_project(tmp_path)
    assert jcall(capsys, r, "stage", "start", "demo")[0] == 0
    commit(r, "staged")
    return r


def score(root, **kw):
    sc = rp.score(Project.find(root), "demo", "paper-only", legacy=True, **kw)
    return sc["score"], sc["panels"]["demo/p1"]


# -- a run counts only with the settings its config holds now ------------------------------------


def test_a_run_with_a_changed_setting_never_replaces_the_real_one(staged, capsys):
    assert jcall(capsys, staged, "run", "p1", "--config", "paper_only")[0] == 1
    real = run_files(staged)[0].stem
    assert jcall(capsys, staged, "run", "p1", "--config", "paper_only", "--set", "a=9.0")[0] == 0  # newer, passes
    total, row = score(staged, config="paper_only")
    assert row["run"] == real and total["gates_passed"] == 0
    (left,) = row["skipped_runs"]
    assert left["run"] != real and left["seed"] == 0 and left["why"] == "it ran with a: 9.0 (now 1.0)"
    code, out, _ = call(capsys, "stage", "freeze", "demo", "--name", "a", "--config", "paper_only", "--project", str(staged))
    assert code == 0 and f"left out run {left['run']} (seed 0): it ran with a: 9.0 (now 1.0)" in out
    assert f"left out run {left['run']}" in call(capsys, "stage", "report", "demo", "--project", str(staged))[1]


def test_a_config_edited_after_its_run_needs_a_new_run(staged, capsys):
    assert jcall(capsys, staged, "run", "p1")[0] == 0
    edit_yaml(staged, PANEL, lambda o: o["run"]["configs"]["adopted"].update(a=3.0))
    total, row = score(staged)
    assert "run" not in row and total["panels_run"] == 0 and len(row["skipped_runs"]) == 1


def test_a_mean_never_mixes_in_a_changed_setting(staged, capsys):
    edit_yaml(staged, PANEL, lambda o: o["run"].update(seeds=[0, 1], headline="mean"))
    jcall(capsys, staged, "run", "p1", "--seed", "0")
    jcall(capsys, staged, "run", "p1", "--seed", "1", "--set", "a=9.0")
    commit(staged)
    assert score(staged)[1]["missing_seeds"] == [1]
    code, data = freeze(capsys, staged, "a")
    assert code == 2 and "seeds 1" in data["error"] and "it ran with a: 9.0" in data["error"]


@pytest.mark.parametrize(("key", "declared"), [("workers", None), ("cache", ["cache"])])
def test_a_key_that_cannot_change_a_result_keeps_the_run(staged, capsys, key, declared):
    edit_yaml(staged, PANEL, lambda o: o["run"]["configs"]["adopted"].update({key: 2}))
    jcall(capsys, staged, "run", "p1")

    def change(o):
        o["run"]["configs"]["adopted"][key] = 8
        if declared:
            o["run"]["neutral_keys"] = declared
    edit_yaml(staged, PANEL, change)
    total, row = score(staged)
    assert total["gates_passed"] == 1 and "skipped_runs" not in row


def test_an_import_with_other_settings_only_gets_a_warning(staged, tmp_path, capsys):
    edit_yaml(staged, PANEL, lambda o: o.pop("import"))
    f = tmp_path / "x.panel.json"
    f.write_text(json.dumps({"series": {"y": {"y": [9.0] * 10}}, "meta": {"seed": 0, "config": {"a": 7.0}}}))
    assert jcall(capsys, staged, "import", "p1", str(f), "--config", "adopted")[0] == 0
    total, row = score(staged)
    assert total["gates_passed"] == 1
    assert "it ran with a: 7.0 (now 2.0)" in row["import_warnings"][0]


def test_neutral_keys_must_be_a_list(staged, capsys):
    edit_yaml(staged, PANEL, lambda o: o["run"].update(neutral_keys="cache"))
    assert any("run.neutral_keys" in m for m in lint_errors(capsys, staged)[1])


# -- a check only counts for the data it judged ---------------------------------------------------


def test_a_rerun_whose_check_cannot_run_keeps_no_old_verdict(tmp_path, capsys):
    root = make_project(tmp_path)
    _git(root, "rm", "-q", "--cached", "panels_mod.py")  # model code git doesn't see: a rerun is the same record
    _git(root, "commit", "-q", "-m", "model lives elsewhere")
    assert jcall(capsys, root, "run", "p1")[0] == 0
    assert jcall(capsys, root, "run", "p1")[0] == 0   # same data again: the first check still holds
    (f,) = run_files(root)
    assert len(json.loads(f.read_text())["checks"]) == 2
    mod = root / "panels_mod.py"
    mod.write_text(mod.read_text().replace("(i + seed)", "0"))
    with mock.patch.object(Panel, "check", side_effect=PanelError("reference r: gone.json not found")):
        assert jcall(capsys, root, "run", "p1")[0] == 2
    assert run_files(root) == [f]
    rec = json.loads(f.read_text())
    assert rec["data"]["series"]["y"]["y"] == [0.0] * 10 and rec["checks"] == [] and rec["reruns"] == 2
    assert last_report(latest_verdict(RunStore(root / "runs"), Project.find(root), "demo/p1")) is None
    (past,) = rec["past_checks"]
    assert past["checks"][0]["report"]["pass"] is True and past["data_hash"]


# -- figure readings nobody checked --------------------------------------------------------------


def by_eye(o):
    o["gates"]["g"]["source"] = {"from": "figure", "figure": "Fig. 1", "method": "by-eye", "by": "agent"}


def test_import_refuses_what_run_refuses(staged, tmp_path, capsys):
    edit_yaml(staged, PANEL, by_eye)
    f = tmp_path / "x.json"
    f.write_text(json.dumps({"y": [9.0] * 10, "seed": 0}))
    for argv in (["run", "p1"], ["import", "p1", str(f)], ["import", "p1", str(f), "--no-check"]):
        code, data = jcall(capsys, staged, *argv)
        assert code == 2 and "no person has checked" in data["error"] and "gate g" in data["error"]
    assert run_files(staged) == []


def test_freeze_refuses_what_run_refuses(staged, capsys):
    assert jcall(capsys, staged, "run", "p1")[0] == 0   # from before the gate said where its number came from
    edit_yaml(staged, PANEL, by_eye)
    commit(staged)
    code, data = freeze(capsys, staged, "a")
    assert code == 2 and "demo/p1: gate g" in data["error"]
    edit_yaml(staged, PANEL, lambda o: o["gates"]["g"]["source"].update(by="human"))
    commit(staged)
    assert freeze(capsys, staged, "a")[0] == 0
