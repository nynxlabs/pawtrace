"""What a score may rest on: a run counts only with the settings its config holds now, a check only
counts for the data it judged, and a frozen snapshot notices when what it was judged against moved.

Uses the project from ``test_runs_cli`` (paper ``demo``, panel ``p1``, ``y_i = a (i + seed)``, gate
``window_mean(y) >= 5``): ``adopted`` (a = 2) passes, ``paper_only`` (a = 1) fails at seed 0."""
from __future__ import annotations

import json
import multiprocessing
from unittest import mock

import pytest
import yaml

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


# -- what a freeze was judged against --------------------------------------------------------------


REF = "papers/demo/ref.json"


@pytest.fixture
def judged(staged, capsys):
    """p1 judged against a reference (our mean, 9, is above the paper's), run and committed."""
    (staged / REF).write_text(json.dumps({"series": {"p": {"xy": {"x": [0, 1, 2], "y": [5.0, 6.0, 7.0]}}}}))

    def cfg(o):
        o["references"] = {"paper": {"path": REF, "source": "text"}, "drawn": {"path": REF, "source": "text"}}
        o["metrics"]["p"] = {"op": "window_mean", "of": "ref.paper"}
        o["gates"]["r"] = {"check": "greater_than", "a": "m", "b": "p", "why": "above the paper"}
    edit_yaml(staged, PANEL, cfg)
    assert jcall(capsys, staged, "run", "p1")[0] == 0
    commit(staged)
    return staged


def drop_inputs(root):
    """Make the frozen snapshot look like one from before pawtrace recorded the inputs."""
    path = root / "papers/demo/stages/paper-only--a.yaml"
    old = yaml.safe_load(path.read_text())
    for row in old["panels"].values():
        row.pop("inputs", None)
    old["hash"] = rp.record_hash(old)
    path.write_text(yaml.safe_dump(old, sort_keys=False))
    commit(root, "an old snapshot")
    _git(root, "tag", "-f", "-a", old["tag"], "-m", "old")


CHANGES = {
    "reference": (lambda r: (r / REF).write_text(json.dumps({"series": {"p": {"xy": {"x": [0, 1, 2], "y": [1.0, 1.0, 1.0]}}}})), "reference paper changed"),
    "seeds": (lambda r: edit_yaml(r, PANEL, lambda o: o["run"].update(seeds=[3])), "run.seeds changed ([0] → [3])"),
    "headline": (lambda r: edit_yaml(r, PANEL, lambda o: o["run"].update(headline="mean")), "run.headline changed"),
}


@pytest.mark.parametrize("what", CHANGES)
def test_a_later_stage_cannot_move_what_a_freeze_was_judged_by(judged, capsys, what):
    change, msg = CHANGES[what]
    assert freeze(capsys, judged, "a")[0] == 0
    assert jcall(capsys, judged, "stage", "open", "demo", "--stage", "code", "--reason", "nothing to look up")[0] == 0
    commit(judged)
    assert lint_errors(capsys, judged)[1] == []
    change(judged)
    assert any(msg in m and "paper-only/a" in m for m in lint_errors(capsys, judged)[1])
    # a snapshot that never recorded them is only that: not recorded
    drop_inputs(judged)
    assert not any(msg in m for m in lint_errors(capsys, judged)[1])
    assert jcall(capsys, judged, "stage", "status", "demo")[1]["papers"][0]["snapshots"][0]["inputs"] == "not recorded"
    assert "not recorded for paper-only/a" in call(capsys, "stage", "report", "demo", "--project", str(judged))[1]


def test_the_open_stage_only_warns(judged, capsys):
    assert freeze(capsys, judged, "a")[0] == 0
    CHANGES["reference"][0](judged)
    code, data = jcall(capsys, judged, "lint")
    got = [p for p in data["problems"] if "reference paper changed" in p["message"]]
    assert [p["level"] for p in got] == ["warn"] and not any("drawn" in p["message"] for p in data["problems"])


def test_a_later_stage_may_score_another_default_config(judged, capsys):
    assert freeze(capsys, judged, "a")[0] == 0
    jcall(capsys, judged, "stage", "open", "demo", "--stage", "code", "--reason", "nothing to look up")
    edit_yaml(judged, PANEL, lambda o: o["run"].update(default_config="paper_only"))
    code, data = jcall(capsys, judged, "lint")
    assert [p["level"] for p in data["problems"] if "the default config changed" in p["message"]] == ["warn"]


def test_a_freeze_needs_readable_references(judged, capsys):
    (judged / REF).unlink()
    edit_yaml(judged, PANEL, lambda o: o["run"].update(seeds=[5]))   # no run there: nothing else reads the file
    commit(judged)
    code, data = freeze(capsys, judged, "a")
    assert code == 2 and "can't record what its score rests on" in data["error"]


@pytest.mark.parametrize("what", CHANGES)
def test_a_preregistration_notices_moved_inputs(judged, capsys, what):
    change, msg = CHANGES[what]
    jcall(capsys, judged, "modules", "enable", "preregistration")
    assert jcall(capsys, judged, "prereg", "freeze", "p1", "--seeds", "100-101")[0] == 0
    assert jcall(capsys, judged, "prereg", "check", "p1")[1]["panels"][0]["problems"] == []
    change(judged)
    (res,) = jcall(capsys, judged, "prereg", "check", "p1")[1]["panels"]
    assert [p["level"] for p in res["problems"] if msg in p["message"]] == ["warn" if what == "seeds" else "error"]
    path = judged / "papers/demo/prereg/p1.yaml"
    old = yaml.safe_load(path.read_text())
    del old["inputs"], old["inputs_hash"]
    path.write_text(yaml.safe_dump(old, sort_keys=False))
    (res,) = jcall(capsys, judged, "prereg", "check", "p1")[1]["panels"]
    assert res["problems"] == [] and res["inputs"] == "not recorded"


def test_a_preregistered_panel_may_list_its_reserved_seeds(judged, capsys):
    jcall(capsys, judged, "modules", "enable", "preregistration")
    jcall(capsys, judged, "prereg", "freeze", "p1", "--seeds", "100-101")
    edit_yaml(judged, PANEL, lambda o: o["run"].update(seeds="100-101"))
    assert jcall(capsys, judged, "prereg", "check", "p1")[1]["panels"][0]["problems"] == []


# -- a panel nobody can read -----------------------------------------------------------------------


def test_an_unreadable_panel_never_shrinks_the_total(staged, capsys):
    (staged / "papers/demo/panels/p2.yaml").write_text((staged / PANEL).read_text().replace("panel: p1", "panel: p2"))
    jcall(capsys, staged, "run", "p1")
    commit(staged)
    assert freeze(capsys, staged, "a")[1]["snapshot"]["score"]["gates_required"] == 2
    (staged / "papers/demo/panels/p2.yaml").write_text("panel: p2\ngates: {g: [\n")
    commit(staged)
    sc = rp.score(Project.find(staged), "demo", "paper-only", legacy=True)
    assert (sc["score"]["gates_passed"], sc["score"]["gates_required"]) == (1, 2)
    assert sc["score"]["unreadable"] == ["demo/p2"]
    assert "1/2 (incomplete: can't read demo/p2)" in call(capsys, "stage", "report", "demo", "--project", str(staged))[1]
    code, data = freeze(capsys, staged, "b")
    assert code == 2 and "can't be read" in data["error"] and "demo/p2" in data["error"]


# -- the stage lock --------------------------------------------------------------------------------


@pytest.mark.parametrize("committed", [False, True])
def test_deleting_current_yaml_never_resets_the_stage(staged, capsys, committed):
    (staged / "papers/demo/stages/current.yaml").unlink()
    if committed:
        commit(staged, "gone")
    code, data = jcall(capsys, staged, "stage", "start", "demo")
    assert code == 2 and "was deleted: restore it" in data["error"]


def test_the_guard_sees_a_snapshot_moved_away(staged, capsys):
    assert freeze(capsys, staged, "a")[0] == 0
    _git(staged, "mv", "papers/demo/stages/paper-only--a.yaml", "papers/demo/stages/paper-only--b.yaml")
    assert any("paper-only--a.yaml: a frozen snapshot can't change" in p for p in rp.guard_staged(Project.find(staged)))
    _git(staged, "reset", "-q", "--hard")
    (staged / "elsewhere").mkdir()
    _git(staged, "mv", "papers/demo/stages/paper-only--a.yaml", "elsewhere/a.yaml")
    assert any("paper-only--a.yaml: a frozen snapshot can't change" in p for p in rp.guard_staged(Project.find(staged)))


# -- preregistration and reruns ----------------------------------------------------------------------


def test_a_preregistration_shows_reruns(judged, capsys):
    jcall(capsys, judged, "modules", "enable", "preregistration")
    jcall(capsys, judged, "run", "p1", "--seed", "100")
    jcall(capsys, judged, "prereg", "freeze", "p1", "--seeds", "100-101", "--force")
    commit(judged)
    jcall(capsys, judged, "run", "p1", "--seed", "101")
    jcall(capsys, judged, "run", "p1", "--seed", "101")
    (res,) = jcall(capsys, judged, "prereg", "check", "p1")[1]["panels"]
    assert any("seed 101 was run 2 times" in p["message"] for p in res["problems"])
    assert [r["reruns"] for r in res["final_runs"]] == [1]


def test_a_rerun_never_makes_a_used_seed_fresh(judged, capsys):
    jcall(capsys, judged, "modules", "enable", "preregistration")
    jcall(capsys, judged, "run", "p1", "--seed", "100")
    store = RunStore(judged / "runs")
    (rec,) = [r for r in store.list("demo/p1") if r["seed"] == 100]
    jcall(capsys, judged, "prereg", "freeze", "p1", "--seeds", "100-101", "--force")
    # the same record again, after the freeze: a new created_at, the first one kept
    store.record_run("demo/p1", Panel.load(Project.find(judged), "p1").run(None, 100)[0], seed=100,
                     config_name="adopted", config={"a": 2.0}, git=rec["git"])
    (res,) = jcall(capsys, judged, "prereg", "check", "p1")[1]["panels"]
    assert any("reserved seed 100 was used before the preregistration" in p["message"] for p in res["problems"])
    assert res["final_runs"] == []


def test_a_preregistration_ignores_keys_that_cannot_change_a_result(judged, capsys):
    jcall(capsys, judged, "modules", "enable", "preregistration")
    jcall(capsys, judged, "prereg", "freeze", "p1", "--seeds", "100")
    edit_yaml(judged, PANEL, lambda o: o["run"]["configs"]["adopted"].update(workers=8))
    jcall(capsys, judged, "run", "p1", "--seed", "100")
    (res,) = jcall(capsys, judged, "prereg", "check", "p1")[1]["panels"]
    assert not any(p["level"] == "error" for p in res["problems"]) and len(res["final_runs"]) == 1


# -- several agents writing at once --------------------------------------------------------------------


def _many(root, go, n):
    proj = Project.find(root)
    store = RunStore(proj.runs_dir)
    panel = Panel.load(proj, "p1")
    go.wait()
    for i in range(10):
        rec = store.list("demo/p1")[0]
        store.add_check(rec, panel.check_record(rec))
        rp.record_exposure(proj, "demo", source=f"https://example.org/{n}/{i}", commit=None, how="test")


def test_writers_at_once_lose_nothing(staged, capsys):
    jcall(capsys, staged, "run", "p1")
    ctx = multiprocessing.get_context("fork")
    go = ctx.Event()
    ps = [ctx.Process(target=_many, args=(staged, go, n)) for n in range(4)]
    for p in ps:
        p.start()
    go.set()
    for p in ps:
        p.join(60)
    assert [p.exitcode for p in ps] == [0] * 4
    assert len(json.loads(run_files(staged)[0].read_text())["checks"]) == 41
    assert len(rp.exposures(Project.find(staged), "demo")) == 40


def test_a_check_of_replaced_data_is_refused(staged, capsys):
    jcall(capsys, staged, "run", "p1")
    store = RunStore(staged / "runs")
    (old,) = store.list("demo/p1")
    new = json.loads(json.dumps(old))
    new["data"]["series"]["y"]["y"] = [0.0] * 10
    new["checks"] = []
    store.save(new)
    rep = Panel.load(Project.find(staged), "p1").check_record(old)
    with pytest.raises(ValueError, match="was rerun while it was being checked"):
        store.add_check(old, rep)
    assert store.list("demo/p1")[0] == new


# -- smaller leaks -------------------------------------------------------------------------------------


def test_what_a_panel_does_to_its_config_stays_in_that_run(tmp_path, capsys):
    root = make_project(tmp_path)
    (root / "panels_mod.py").write_text("def make(config, seed):\n    config['p']['a'] += 1\n    config['extra'] = 1\n"
                                        "    return {'y': [config['p']['a']] * 3}\n")
    edit_yaml(root, PANEL, lambda o: o["run"].update(configs={"adopted": {"p": {"a": 1}}}))
    commit(root)
    jcall(capsys, root, "run", "p1", "--seed", "0", "--seed", "1")
    recs = RunStore(root / "runs").list("demo/p1")
    assert [r["data"]["series"]["y"]["y"][0] for r in recs] == [2, 2]
    assert [r["config"] for r in recs] == [{"p": {"a": 1}}] * 2


def test_a_blank_required_leaves_the_gate_required(staged, capsys):
    edit_yaml(staged, PANEL, lambda o: o["gates"]["g"].update(required=None))
    assert jcall(capsys, staged, "run", "p1", "--config", "paper_only")[0] == 1
    total, row = score(staged, config="paper_only")
    assert (total["gates_passed"], total["gates_required"]) == (0, 1) and row["failing"] == ["g"]


def test_seed_stats_leave_out_a_config_listed_as_wiring_later(tmp_path, capsys):
    root = make_project(tmp_path)
    jcall(capsys, root, "modules", "enable", "seed-stats")
    jcall(capsys, root, "run", "p1", "--config", "paper_only")
    edit_yaml(root, PANEL, lambda o: o["run"].update(wiring_only=["paper_only"]))
    (st,) = jcall(capsys, root, "seed-stats", "p1")[1]["panels"]
    assert st["configs"] == [] and any("1 wiring-check record" in h for h in st["hints"])


def test_a_one_seed_snapshot_notices_its_record_changing(staged, capsys):
    jcall(capsys, staged, "run", "p1")
    assert freeze(capsys, staged, "a")[0] == 0
    assert lint_errors(capsys, staged)[1] == []
    (f,) = run_files(staged)
    rec = json.loads(f.read_text())
    f.write_text(json.dumps({**rec, "data": {"series": {"y": {"y": [99.0] * 10}}}}))
    assert any("the record behind demo/p1's headline" in m for m in lint_errors(capsys, staged)[1])
    f.unlink()
    assert lint_errors(capsys, staged)[1] == []   # not here: a warning, as for a mean


def test_a_carried_result_keeps_what_it_was_judged_by(judged, capsys):
    assert freeze(capsys, judged, "a")[0] == 0
    drop_inputs(judged)   # frozen before inputs were recorded, so lint can't object to the new reference
    assert jcall(capsys, judged, "stage", "open", "demo", "--stage", "similar-work")[0] == 0
    jcall(capsys, judged, "similar-work", "declare", "demo", "--source", "https://example.org/other-paper")
    CHANGES["reference"][0](judged)
    commit(judged)
    code, data = freeze(capsys, judged, "sweep")
    assert code == 0, data
    row = data["snapshot"]["panels"]["demo/p1"]
    assert row["carried"] == "paper-only/a" and "inputs" not in row


def test_a_recorded_reference_that_moved_stops_the_carry(judged, capsys):
    assert freeze(capsys, judged, "a")[0] == 0
    jcall(capsys, judged, "stage", "open", "demo", "--stage", "similar-work")
    CHANGES["reference"][0](judged)
    sc = rp.score(Project.find(judged), "demo", "similar-work", legacy=False)
    assert "carried" not in sc["panels"]["demo/p1"] and sc["score"]["gates_passed"] == 0


def test_the_guard_reads_the_staged_reference(judged, capsys):
    assert freeze(capsys, judged, "a")[0] == 0
    jcall(capsys, judged, "stage", "open", "demo", "--stage", "code", "--reason", "nothing to look up")
    commit(judged)
    good = (judged / REF).read_text()
    CHANGES["reference"][0](judged)
    (judged / "papers/demo/notes.md").write_text("x")
    _git(judged, "add", "papers/demo/notes.md")
    assert rp.guard_staged(Project.find(judged)) == []          # the edit isn't part of this commit
    _git(judged, "add", REF)
    (judged / REF).write_text(good)
    assert any("reference paper changed" in p for p in rp.guard_staged(Project.find(judged)))


def test_a_preregistration_without_its_inputs_was_edited(judged, capsys):
    jcall(capsys, judged, "modules", "enable", "preregistration")
    jcall(capsys, judged, "prereg", "freeze", "p1", "--seeds", "100")
    edit_yaml(judged, "papers/demo/prereg/p1.yaml", lambda o: o.pop("inputs"))
    (res,) = jcall(capsys, judged, "prereg", "check", "p1")[1]["panels"]
    assert any("was edited" in p["message"] for p in res["problems"])
