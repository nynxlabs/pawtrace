"""What a score may rest on: a run counts only with the settings its config holds now, a check only
counts for the data it judged, and a frozen snapshot notices when what it was judged against moved.

Uses the project from ``test_runs_cli`` (paper ``demo``, panel ``p1``, ``y_i = a (i + seed)``, gate
``window_mean(y) >= 5``): ``adopted`` (a = 2) passes, ``paper_only`` (a = 1) fails at seed 0."""
from __future__ import annotations

import json

import pytest

from pawtrace import replication as rp
from pawtrace.project import Project
from test_replication import PANEL, _isolated_state, commit, edit_yaml, freeze, lint_errors  # noqa: F401 - the fixture isolates state
from test_runs_cli import call, jcall, make_project, run_files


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
