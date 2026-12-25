"""What a score may rest on: a run counts only with the settings its config holds now, a check only
counts for the data it judged, and a frozen snapshot notices when what it was judged against moved.

Uses the project from ``test_runs_cli`` (paper ``demo``, panel ``p1``, ``y_i = a (i + seed)``, gate
``window_mean(y) >= 5``): ``adopted`` (a = 2) passes, ``paper_only`` (a = 1) fails at seed 0."""
from __future__ import annotations

import json
import multiprocessing
import time
from unittest import mock

import pytest
import yaml

from pawtrace import prereg, seedstats
from pawtrace import replication as rp
from pawtrace.gates import GATE_RULES
from pawtrace.panel import Panel, PanelError
from pawtrace.project import Project
from pawtrace.runs import RunStore
from pawtrace.shown import shown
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
    assert shown(Project.find(root), "demo/p1").report is None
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


def test_a_scored_panel_needs_readable_references(judged, capsys):
    (judged / REF).unlink()
    commit(judged)
    total, row = score(judged)
    assert total["unreadable"] == ["demo/p1"] and total["gates_required"] == 2 and "not found" in row["error"]
    code, data = freeze(capsys, judged, "a")
    assert code == 2 and "not found" in data["error"]


GONE = {"file": lambda r: (r / REF).unlink(),
        "variable": lambda r: edit_yaml(r, PANEL, lambda o: o["references"]["paper"].update(path="${nowhere}/ref.json"))}


@pytest.mark.parametrize("how", GONE)
def test_a_planned_panel_with_an_unreadable_reference_never_blocks_the_freeze(judged, capsys, how):
    GONE[how](judged)
    edit_yaml(judged, PANEL, lambda o: o["run"].update(seeds=[5]))   # no run there
    commit(judged)
    code, data = freeze(capsys, judged, "a")
    assert code == 0, data
    row = yaml.safe_load((judged / "papers/demo/stages/paper-only--a.yaml").read_text())["panels"]["demo/p1"]
    assert "paper" in row["inputs"]["unreadable"] and "pass" not in row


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
    sel = shown(Project.find(judged), "demo/p1")   # every other view says so too
    assert sel.carried == "paper-only/a" and sel.report["n_passed"] == row["n_passed"] and sel.run["id"] == row["run"]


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


# -- every view shows the run the score is read from ---------------------------------------------------


def views(capsys, root):
    """The panel as `status`, `panels`, the paper page and the overview's tallies have it."""
    from pawtrace.stages import paper_stages
    from pawtrace.views import load_paper
    from pawtrace.webui import data as wd

    proj = Project.find(root)
    (st,) = jcall(capsys, root, "status")[1]["panels"]
    (pn,) = jcall(capsys, root, "panels")[1]["panels"]
    (pv,) = load_paper(proj, "demo").panels
    home = wd.home(proj)["papers"][0]["panels"]
    check = next(s for s in paper_stages(proj, "demo", RunStore(proj.runs_dir)) if s.name == "check")
    assert st["latest_run"] == pn["latest"] == (pv.shown.label or None)
    assert st["pass"] is pn["pass"] is pv.verdict
    assert st.get("other_run") == pn.get("other_run") == pv.shown.other_json()
    assert (home["pass"], home["fail"], home["unchecked"]) == (st["pass"] is True, st["pass"] is False, st["pass"] is None)
    assert check.state == ("todo" if st["pass"] is None else "done" if st["pass"] else "active")
    return st


def plotted(capsys, root):
    return jcall(capsys, root, "overlay", "p1", "--out", str(root / "runs" / "o.png"))[1]


@pytest.mark.parametrize("in_stage", [True, False])
def test_a_newer_run_of_another_config_or_seed_is_not_the_verdict(tmp_path, capsys, in_stage):
    root = make_project(tmp_path)
    if in_stage:
        jcall(capsys, root, "stage", "start", "demo")
    edit_yaml(root, PANEL, lambda o: o["gates"].update(g={"check": "in_range", "value": "m", "lo": 5, "hi": 10}))
    ours = jcall(capsys, root, "run", "p1")[1]["runs"][0]["run"]
    for other in (["--config", "paper_only"], ["--seed", "3"], ["--set", "a=0.1"]):   # all newer, all fail
        assert jcall(capsys, root, "run", "p1", *other)[0] == 1
    st = views(capsys, root)
    assert st["latest_run"] == ours and st["pass"] is True and st["runs"] == 4 and st["note"] == ""
    assert score(root)[1]["run"] == ours
    assert plotted(capsys, root)["run"] == ours
    assert jcall(capsys, root, "check", "p1")[1]["runs"][0]["run"] == ours


@pytest.mark.parametrize(("argv", "why"), [
    (["--config", "paper_only", "--seed", "1"], "config paper_only, not adopted"),
    (["--seed", "3"], "seed 3, not 0"),
    (["--set", "a=9.0"], "it ran with a: 9.0 (now 2.0)")])
def test_a_panel_with_only_other_runs_has_no_verdict_but_names_them(tmp_path, capsys, argv, why):
    root = make_project(tmp_path)
    run = jcall(capsys, root, "run", "p1", *argv)[1]["runs"][0]["run"]   # passes its gates
    st = views(capsys, root)
    assert st["latest_run"] is None and st["n_passed"] is None and st["failing"] == []
    assert st["other_run"]["run"] == run and st["other_run"]["why"] == why and st["other_run"]["pass"] is True
    assert st["note"] == f"not the score ({why}): PASS 1/1"
    assert f"not the score ({why}): PASS 1/1" in call(capsys, "panels", "--project", str(root))[1]
    assert any(why in w for w in plotted(capsys, root)["warnings"])
    assert jcall(capsys, root, "check", "p1")[1]["not_the_score"] == why


def test_wiring_checks_are_never_shown_or_plotted(tmp_path, capsys):
    root = make_project(tmp_path)
    edit_yaml(root, PANEL, lambda o: o["run"].update(wiring_only=["smoke"], configs={**o["run"]["configs"], "smoke": {"a": 9.0}}))
    wired = jcall(capsys, root, "run", "p1", "--config", "smoke")[1]["runs"][0]["run"]
    st = views(capsys, root)
    assert st["latest_run"] is None and "other_run" not in st and st["runs"] == 1
    for cmd in ("check", "overlay"):
        code, data = jcall(capsys, root, cmd, "p1")
        assert code == 2 and "wiring checks" in data["error"] and "--run" in data["error"]
    assert jcall(capsys, root, "check", "p1", "--run", wired)[0] == 0


def test_a_verdict_of_edited_gates_is_marked_until_checked_again(tmp_path, capsys):
    root = make_project(tmp_path)
    jcall(capsys, root, "run", "p1")
    assert "gates_changed" not in views(capsys, root)
    edit_yaml(root, PANEL, lambda o: o["gates"]["g"].update(min=50))
    st = views(capsys, root)
    assert st["pass"] is True and st["gates_changed"] is True and "gates changed since" in st["note"]
    assert "PASS (old gates)" in call(capsys, "status", "--project", str(root))[1]
    assert jcall(capsys, root, "check", "p1")[0] == 1
    st = views(capsys, root)
    assert st["pass"] is False and "gates_changed" not in st


def test_a_mean_is_shown_as_the_mean(tmp_path, capsys):
    root = make_project(tmp_path)
    edit_yaml(root, PANEL, lambda o: (o["run"].update(seeds=[0, 1], headline="mean", default_config="paper_only"),
                                      o["gates"]["g"].update(min=4.9)))
    jcall(capsys, root, "run", "p1", "--seed", "1")   # alone: 5.5, passes; seed 0: 4.5, fails; the mean: 5.0, passes
    st = views(capsys, root)
    assert st["pass"] is None and "the mean also needs seed 0" in st["note"]
    assert jcall(capsys, root, "run", "p1", "--seed", "0")[0] == 1
    st = views(capsys, root)
    assert st["latest_run"] == "mean of seeds 0-1" and st["pass"] is True and len(st["scored_runs"]) == 2
    assert score(root)[1]["pass"] is True and plotted(capsys, root)["run"] == "mean of seeds 0-1"
    code, data = jcall(capsys, root, "check", "p1")
    assert code == 0 and data["mean"]["pass"] is True and [r["report"]["pass"] for r in data["runs"]] == [False, True]
    edit_yaml(root, PANEL, lambda o: o["gates"]["g"].update(min=5.1))   # judged when shown: nothing to mark
    st = views(capsys, root)
    assert st["pass"] is False and "gates_changed" not in st


def test_runs_of_the_stage_before_are_named_not_scored(staged, capsys):
    jcall(capsys, staged, "run", "p1")
    commit(staged)
    freeze(capsys, staged, "a")
    assert views(capsys, staged)["pass"] is True
    assert jcall(capsys, staged, "stage", "open", "demo", "--stage", "code", "--reason", "nothing to look up")[0] == 0
    st = views(capsys, staged)
    assert st["pass"] is None and st["other_run"]["why"] == "from the paper-only stage, not code"


def test_the_web_overlay_draws_the_scored_run(tmp_path, capsys):
    from types import SimpleNamespace

    from pawtrace.webui.server import BadRequest, UiState

    root = make_project(tmp_path)
    ours = jcall(capsys, root, "run", "p1")[1]["runs"][0]["run"]
    jcall(capsys, root, "run", "p1", "--config", "paper_only")
    me = SimpleNamespace(project=lambda co: Project.find(root), lock=mock.MagicMock(), file_ref=lambda *a: None,
                         files=SimpleNamespace(url=lambda p: str(p)))
    out = UiState.overlay(me, "0", "demo/p1")
    assert out["run"] == ours and out["warnings"] == []
    for f in run_files(root):
        f.unlink()
    with pytest.raises(BadRequest):
        UiState.overlay(me, "0", "demo/p1")


# -- what a verdict was judged by, besides its gates ---------------------------------------------------


def edit_check(root, fn):
    """Change the last saved check of the only run record."""
    (f,) = run_files(root)
    rec = json.loads(f.read_text())
    fn(rec["checks"][-1])
    f.write_text(json.dumps(rec))


def refreeze(root, name, fn):
    """Rewrite a snapshot as another pawtrace would have written it."""
    f = root / f"papers/demo/stages/{name}.yaml"
    snap = yaml.safe_load(f.read_text())
    fn(snap["panels"]["demo/p1"])
    snap["hash"] = rp.record_hash(snap)
    f.write_text(yaml.safe_dump(snap, sort_keys=False))


@pytest.mark.parametrize("was", [None, 1])
def test_a_verdict_by_other_gate_rules_is_marked_until_checked_again(tmp_path, capsys, was):
    root = make_project(tmp_path)
    jcall(capsys, root, "run", "p1")
    assert "gate_rules_changed" not in views(capsys, root)
    edit_check(root, lambda c: c.update(gate_rules=was) if was else c.pop("gate_rules"))
    st = views(capsys, root)
    assert st["pass"] is True and ("version not recorded" if was is None else "gate rules 1") in st["gate_rules_changed"]
    assert "PASS (old gate rules)" in call(capsys, "status", "--project", str(root))[1]
    assert "gate rules" in call(capsys, "panels", "--project", str(root))[1]
    assert terminal(root) == "pass 1/1, old gate rules"
    jcall(capsys, root, "check", "p1")
    assert "gate_rules_changed" not in views(capsys, root)


def terminal(root):
    from pawtrace.tui.widgets import verdict_text

    sel = shown(Project.find(root), "demo/p1")
    return verdict_text(sel.report["pass"], f"{sel.report['n_passed']}/{sel.report['n_required']}", sel).plain.partition(" ")[2].strip()


@pytest.mark.parametrize("was", [None, 1])
def test_a_snapshot_by_other_gate_rules_says_so(judged, capsys, was):
    freeze(capsys, judged, "a")
    row = yaml.safe_load((judged / "papers/demo/stages/paper-only--a.yaml").read_text())["panels"]["demo/p1"]
    assert row["inputs"]["gate_rules"] == GATE_RULES
    assert "gate rules" not in rp.render_report(rp.report(Project.find(judged), "demo"))
    refreeze(judged, "paper-only--a", lambda r: r["inputs"].update(gate_rules=was) if was else r["inputs"].pop("gate_rules"))
    probs = rp.frozen_problems(Project.find(judged), "demo")
    assert [p["level"] for p in probs if "gate rules" in p["message"]] == ["warn"]
    assert "Scored by other gate rules: paper-only/a" in rp.render_report(rp.report(Project.find(judged), "demo"))


def test_a_preregistration_records_the_gate_rules(judged, capsys):
    path, rec = prereg.freeze(Project.find(judged), "p1", "100-101")
    assert rec["inputs"]["gate_rules"] == GATE_RULES
    assert not any("gate rules" in p["message"] for p in prereg.check(Project.find(judged), "demo/p1")["problems"])
    rec["inputs"]["gate_rules"] = 1
    rec["inputs_hash"] = prereg._hash(rec["inputs"])
    path.write_text(yaml.safe_dump(rec))
    assert any("under gate rules 1" in p["message"] for p in prereg.check(Project.find(judged), "demo/p1")["problems"])


def test_a_verdict_against_another_reference_is_marked_until_checked_again(judged, capsys):
    assert "references_changed" not in views(capsys, judged)
    CHANGES["reference"][0](judged)
    st = views(capsys, judged)
    assert st["pass"] is True and st["references_changed"] == ["paper"]   # not `drawn`: no gate reads it
    assert "reference paper changed since" in call(capsys, "panels", "--project", str(judged))[1]
    assert "PASS (old references)" in call(capsys, "status", "--project", str(judged))[1]
    assert terminal(judged) == "pass 2/2, old references"
    stats = seedstats.panel_stats("demo/p1", RunStore(judged / "runs").list("demo/p1"), gates_hash=None,
                                  references=Panel.load(Project.find(judged), "p1").reference_hashes()[0])
    assert len(stats["stale"]) == 1 and not stats["configs"]
    jcall(capsys, judged, "check", "p1")
    assert "references_changed" not in views(capsys, judged)


@pytest.fixture
def private(judged, capsys):
    """A frozen paper on its code stage, whose reference git ignores: a clone doesn't have it."""
    _git(judged, "rm", "-q", "--cached", REF)
    (judged / ".gitignore").write_text(REF + "\n")
    _git(judged, "add", "-A")
    _git(judged, "commit", "-q", "--amend", "-m", "work")   # so no commit ever held it
    assert freeze(capsys, judged, "a")[0] == 0
    jcall(capsys, judged, "stage", "open", "demo", "--stage", "similar-work")
    return judged


def about(problems, text):
    return [p["level"] for p in problems if text in p["message"]]


@pytest.mark.parametrize("how", GONE)
def test_a_reference_missing_from_this_clone_warns_and_never_says_changed(private, capsys, how):
    jcall(capsys, private, "modules", "enable", "preregistration")
    assert jcall(capsys, private, "prereg", "freeze", "p1", "--seeds", "100")[0] == 0
    GONE[how](private)
    probs = rp.frozen_problems(Project.find(private), "demo")
    assert set(about(probs, "nothing says whether it changed")) == {"warn"} and not about(probs, "reference paper changed")
    assert not [p for p in probs if p["level"] == "error"]
    _git(private, "add", "-A")
    assert jcall(capsys, private, "guard", "--staged")[0] == 0
    found = prereg.check(Project.find(private), "demo/p1")["problems"]
    assert set(about(found, "nothing says whether it changed")) == {"warn"} and not [p for p in found if p["level"] == "error"]
    st = shown(Project.find(private), "demo/p1")   # the carried result still shows, and says what nobody can confirm
    assert st.carried and "paper" in st.references_unreadable and "can't read reference" in st.note()
    commit(private)
    rp.similar_declare(Project.find(private), "demo", source="https://example.org/x")
    commit(private)
    code, data = freeze(capsys, private, "b")
    assert code == 2 and "carried results whose references can't be read here" in data["error"]


def test_deleting_a_committed_reference_is_a_change(judged, capsys):
    freeze(capsys, judged, "a")
    jcall(capsys, judged, "stage", "open", "demo", "--stage", "code", "--reason", "nothing to look up")
    commit(judged)
    _git(judged, "rm", "-q", REF)
    code, data = jcall(capsys, judged, "guard", "--staged")
    assert code != 0 and any("reference paper was deleted" in m for m in data["problems"])


def rewrite_prereg(root, fn):
    path = root / "papers/demo/prereg/p1.yaml"
    pr = yaml.safe_load(path.read_text())
    fn(pr)
    path.write_text(yaml.safe_dump(pr, sort_keys=False))


def prereg_errors(root):
    return [p["message"] for p in prereg.check(Project.find(root), "demo/p1")["problems"] if p["level"] == "error"]


def final_runs(root):
    return prereg.final_records(prereg.load(Project.find(root), "demo/p1"), RunStore(root / "runs").list("demo/p1"))


def test_an_edited_config_block_never_stands_for_the_frozen_config(judged, capsys):
    prereg.freeze(Project.find(judged), "p1", "100")
    rewrite_prereg(judged, lambda pr: pr["config"].update(a=9.0))
    edit_yaml(judged, PANEL, lambda o: o["run"]["configs"]["adopted"].update(a=9.0))
    jcall(capsys, judged, "run", "p1", "--seed", "100")
    errs = prereg_errors(judged)
    assert any("its config doesn't match its config_hash" in m for m in errs)
    assert any("config 'adopted' changed" in m for m in errs) and any("that seed is spent" in m for m in errs)
    assert final_runs(judged) == []


@pytest.mark.parametrize("old_file", [False, True])
def test_a_key_called_neutral_after_the_freeze_excuses_nothing(judged, capsys, old_file):
    prereg.freeze(Project.find(judged), "p1", "100")
    if old_file:
        rewrite_prereg(judged, lambda pr: (pr.pop("inputs"), pr.pop("inputs_hash")))
    edit_yaml(judged, PANEL, lambda o: (o["run"].update(neutral_keys=["a"]), o["run"]["configs"]["adopted"].update(a=9.0)))
    jcall(capsys, judged, "run", "p1", "--seed", "100")
    errs = prereg_errors(judged)
    assert any("config 'adopted' changed" in m for m in errs) and any("that seed is spent" in m for m in errs)
    assert final_runs(judged) == []


def test_seed_stats_leave_out_runs_with_changed_settings(tmp_path, capsys):
    root = make_project(tmp_path)
    jcall(capsys, root, "modules", "enable", "seed-stats")
    jcall(capsys, root, "run", "p1", "--seed", "0", "--seed", "1")
    jcall(capsys, root, "run", "p1", "--seed", "2", "--set", "a=0.1")
    jcall(capsys, root, "run", "p1", "--seed", "3", "--set", "workers=8")
    (st,) = jcall(capsys, root, "seed-stats", "p1")[1]["panels"]
    assert [(g["config"], g["pass"]["k"], g["pass"]["n"]) for g in st["configs"]] == [("adopted", 3, 3)]
    (left,) = st["changed"]
    assert left["seed"] == 2 and left["why"] == "it ran with a: 0.1 (now 2.0)"
    assert any("a: 0.1 (now 2.0)" in h for h in st["hints"])


def test_a_run_with_keys_its_config_lacks_says_how_to_count_it(tmp_path, capsys):
    """What a panel function's own defaults left in old records, and what `--set` of an unlisted key leaves too."""
    root = make_project(tmp_path)
    run = jcall(capsys, root, "run", "p1", "--set", "gain=9")[1]["runs"][0]["run"]
    st = views(capsys, root)
    assert st["latest_run"] is None
    assert st["other_run"]["why"] == ("it ran with gain: 9 (now not set); if the panel's own code filled it in, "
                                      "add it to the config and the run counts")
    edit_yaml(root, PANEL, lambda o: o["run"]["configs"]["adopted"].update(gain=9))
    assert views(capsys, root)["latest_run"] == run


def _import_as(root, src, go, label):
    from pathlib import Path

    from pawtrace.data import PanelData

    path = Path.exists

    def slow(self, *a, **k):   # widen the gap between "is it there?" and the write
        there = path(self, *a, **k)
        if self.name.startswith("imp-") and not there:
            time.sleep(0.5)
        return there
    Path.exists = slow
    go.wait()
    try:
        RunStore(root / "runs").record_import("demo/p1", PanelData.from_json({"series": {"y": {"y": [1.0]}}}), source=src, info={},
                                              role="sensitivity", label=label)
    except ValueError:
        raise SystemExit(3) from None


def test_one_file_imported_twice_at_once_is_one_record(tmp_path):
    root = make_project(tmp_path)
    src = tmp_path / "x.json"
    src.write_text("{}")
    ctx = multiprocessing.get_context("fork")
    go = ctx.Event()
    ps = [ctx.Process(target=_import_as, args=(root, src, go, x)) for x in ("half", "double")]
    for p in ps:
        p.start()
    go.set()
    for p in ps:
        p.join(60)
    assert sorted(p.exitcode for p in ps) == [0, 3]   # the later one is refused, never silently dropped or overwriting


def test_final_runs_checked_by_other_gate_rules_are_counted_once(judged, capsys):
    prereg.freeze(Project.find(judged), "p1", "100-101")
    jcall(capsys, judged, "run", "p1", "--seed", "100", "--seed", "101")
    assert not about(prereg.check(Project.find(judged), "demo/p1")["problems"], "gate rules")
    for f in run_files(judged):
        rec = json.loads(f.read_text())
        rec["checks"][-1].pop("gate_rules")
        f.write_text(json.dumps(rec))
    found = prereg.check(Project.find(judged), "demo/p1")["problems"]
    assert about(found, "2 final run(s) were last checked by other gate rules") == ["warn"] == about(found, "gate rules")
