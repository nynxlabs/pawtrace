"""Side configs of a preregistration: comparison runs named in the freeze (planned) or after it (added,
late once their runs exist), and never part of a score. Uses the project from ``test_runs_cli``."""
from __future__ import annotations

import json

import pytest
import yaml

from pawtrace import prereg
from pawtrace import replication as rp
from pawtrace.panel import Panel
from pawtrace.project import Project
from pawtrace.shown import shown
from test_runs_cli import _git, call, jcall, make_project

PANEL = "papers/demo/panels/p1.yaml"
FREEZE = "papers/demo/prereg/p1.yaml"
ADDED = "papers/demo/prereg/side/p1.yaml"


@pytest.fixture
def root(tmp_path, capsys):
    r = make_project(tmp_path)
    p = r / PANEL
    text = p.read_text()
    assert "adopted: {a: 2.0}" in text
    indent = text[: text.index("adopted: {a: 2.0}")].rsplit("\n", 1)[1]
    p.write_text(text.replace("adopted: {a: 2.0}", f"adopted: {{a: 2.0}}\n{indent}alt_x: {{a: 3.0}}\n{indent}alt_y: {{a: 0.5}}\n{indent}same: {{a: 2.0}}"))
    assert jcall(capsys, r, "modules", "enable", "preregistration")[0] == 0
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "side configs")
    return r


def freeze(capsys, root, *extra):
    return jcall(capsys, root, "prereg", "freeze", "p1", *extra)


def add(capsys, root, *extra):
    return jcall(capsys, root, "prereg", "add-side", "p1", *extra)


def run(capsys, root, config, *seeds):
    code, data = jcall(capsys, root, "run", "p1", "--config", config, *[x for s in seeds for x in ("--seed", str(s))])
    assert "runs" in data, data
    return [r["run"] for r in data["runs"]]


def check(capsys, root):
    code, data = jcall(capsys, root, "prereg", "check", "p1")
    (res,) = data["panels"]
    return code, res, [(p["level"], p["message"]) for p in res["problems"]]


def commit(root):
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "x")


# -- planned ---------------------------------------------------------------------


def test_planned_side_runs_are_accepted_and_kept_apart(root, capsys):
    code, data = freeze(capsys, root, "--seeds", "100-101", "--side", "alt_x", "--side", "alt_y=100,300")
    assert code == 0
    assert [(s["config_name"], s["seeds"], s["config"]) for s in data["prereg"]["side_configs"]] == [
        ("alt_x", "100-101", {"a": 3.0}), ("alt_y", "100,300", {"a": 0.5})]
    commit(root)
    run(capsys, root, "adopted", 100, 101)
    run(capsys, root, "alt_x", 100)
    run(capsys, root, "alt_y", 100, 300)
    code, res, probs = check(capsys, root)
    assert (code, probs) == (0, [])
    assert [r["seed"] for r in res["final_runs"]] == [100, 101] and res["outside_reserved"] == []
    x, y = res["side_configs"]
    assert (x["status"], [r["seed"] for r in x["runs"]], x["remaining_seeds"], x["scored"]) == ("planned", [100], "101", False)
    assert (y["status"], [r["pass"] for r in y["runs"]], y["remaining_seeds"]) == ("planned", [True, True], "")
    code, out, _ = call(capsys, "prereg", "check", "p1", "--project", str(root))
    assert "side config alt_x (planned; seeds 100-101): 1 run(s), 1 pass; seeds left: 101; not scored" in out
    assert "final runs: 2 (2 pass)" in out
    assert jcall(capsys, root, "lint")[0] == 0


def test_a_run_nobody_planned_still_fails(root, capsys):
    freeze(capsys, root, "--seeds", "100-102", "--side", "alt_x=100")
    commit(root)
    run(capsys, root, "alt_y", 100)       # never named
    run(capsys, root, "alt_x", 101)       # named, for another seed
    jcall(capsys, root, "run", "p1", "--config", "alt_x", "--seed", "102", "--set", "a=9")   # its name, other settings
    code, res, probs = check(capsys, root)
    assert code == 1
    errs = [m for lvl, m in probs if lvl == "error"]
    assert len(errs) == 3 and all("is spent" in m for m in errs)
    assert any("'alt_y'" in m and "not the frozen 'adopted'" in m for m in errs)
    assert any("side config 'alt_x' is named for seeds 100, not reserved seed 101" in m for m in errs)
    assert res["side_configs"][0]["runs"] == [] and res["final_runs"] == []
    assert jcall(capsys, root, "lint")[0] == 1


def test_freeze_refuses_side_configs_that_cant_be_one(root, capsys):
    for side, why in (("nope", "no config 'nope'"), ("adopted", "the settings the final runs use"),
                      ("same", "the settings the final runs use"), ("alt_x=", "bad side config"), ("alt_x=3-1", "end before start")):
        code, data = freeze(capsys, root, "--seeds", "100", "--side", side)
        assert code == 2 and why in data["error"], (side, data)
    code, data = freeze(capsys, root, "--seeds", "100", "--side", "alt_x=1", "--side", "alt_x=2")
    assert code == 2 and "given twice" in data["error"]
    assert not (root / FREEZE).exists()


def test_a_side_config_that_already_ran_isnt_planned_even_with_force(root, capsys):
    run(capsys, root, "alt_x", 7)
    code, data = freeze(capsys, root, "--seeds", "100", "--side", "alt_x=7")
    assert code == 2 and "already ran on their seeds" in data["error"]
    assert freeze(capsys, root, "--seeds", "100", "--side", "alt_x=7", "--force")[0] == 0
    _, res, probs = check(capsys, root)
    assert res["side_configs"][0]["status"] == "late"
    assert any(lvl == "warn" and "added late" in m for lvl, m in probs)


# -- added after the freeze --------------------------------------------------------


def test_added_after_its_runs_shows_as_late_for_good(root, capsys):
    freeze(capsys, root, "--seeds", "100-101")
    commit(root)
    ids = run(capsys, root, "alt_x", 100)
    assert check(capsys, root)[0] == 1
    before = (root / FREEZE).read_bytes()
    code, data = add(capsys, root, "--side", "alt_x=100-101")
    assert code == 2 and "--reason" in data["error"]
    assert add(capsys, root, "--side", "alt_x=100-101", "--reason", "made-up reason")[0] == 0
    assert (root / FREEZE).read_bytes() == before      # the freeze itself is never rewritten
    run(capsys, root, "alt_x", 101)
    code, res, probs = check(capsys, root)
    (s,) = res["side_configs"]
    assert code == 0 and s["status"] == "late" and s["runs_before"] == ids and s["reason"] == "made-up reason"
    assert any(lvl == "warn" and "'alt_x' was added late" in m and ids[0] in m and "made-up reason" in m for lvl, m in probs)
    # its early record gone (runs aren't in git): still late
    (root / "runs/demo/p1" / f"{ids[0]}.json").unlink()
    assert check(capsys, root)[1]["side_configs"][0]["status"] == "late"


def test_a_record_that_turns_up_later_makes_it_late(root, capsys):
    """Added where the runs weren't visible (another machine): the record's own date tells."""
    freeze(capsys, root, "--seeds", "100")
    (rid,) = run(capsys, root, "alt_x", 100)
    f = root / "runs/demo/p1" / f"{rid}.json"
    kept = f.read_text()
    f.unlink()
    add(capsys, root, "--side", "alt_x", "--reason", "r")
    assert check(capsys, root)[1]["side_configs"][0]["status"] == "added"
    f.write_text(kept)
    assert check(capsys, root)[1]["side_configs"][0]["status"] == "late"


def test_added_before_its_runs_is_never_called_planned(root, capsys):
    freeze(capsys, root, "--seeds", "100-101")
    commit(root)
    add(capsys, root, "--side", "alt_x=100", "--reason", "r")
    commit(root)
    run(capsys, root, "alt_x", 100)
    run(capsys, root, "adopted", 100)
    code, res, probs = check(capsys, root)
    assert (code, probs, res["side_configs"][0]["status"]) == (0, [], "added")
    add(capsys, root, "--side", "alt_y=101", "--reason", "seen the result")      # a final run is in by now
    commit(root)
    run(capsys, root, "alt_y", 101)
    _, res, probs = check(capsys, root)
    assert [s["status"] for s in res["side_configs"]] == ["added", "added"]
    assert any(lvl == "warn" and "'alt_y'" in m and "1 final run(s) were already in" in m for lvl, m in probs)
    out = call(capsys, "prereg", "show", "p1", "--project", str(root))[1]
    assert "alt_y" in out and "(seen the result)" in out


def test_adding_doesnt_excuse_a_seed_used_before_the_freeze(root, capsys):
    run(capsys, root, "alt_x", 100)
    freeze(capsys, root, "--seeds", "100", "--force")
    add(capsys, root, "--side", "alt_x", "--reason", "r")
    code, _, probs = check(capsys, root)
    assert code == 1 and any("was used before the preregistration" in m for _, m in probs)


def test_add_side_needs_a_freeze_and_no_overlap(root, capsys):
    code, data = add(capsys, root, "--side", "alt_x=1", "--reason", "r")
    assert code == 2 and "isn't preregistered" in data["error"]
    freeze(capsys, root, "--seeds", "100-101", "--side", "alt_x=100")
    code, data = add(capsys, root, "--side", "alt_x=100-101", "--reason", "r")
    assert code == 2 and "already named for seeds 100" in data["error"]
    assert add(capsys, root, "--side", "alt_x=101", "--reason", "r")[0] == 0


def test_a_new_freeze_leaves_old_side_configs_behind(root, capsys):
    freeze(capsys, root, "--seeds", "100", "--side", "alt_x")
    add(capsys, root, "--side", "alt_y", "--reason", "r")
    code, out, _ = call(capsys, "prereg", "freeze", "p1", "--seeds", "200", "--side", "alt_x", "--reason", "new", "--project", str(root))
    assert code == 0 and "also had side configs alt_y" in out
    rec = yaml.safe_load((root / FREEZE).read_text())
    assert [(s["config_name"], s["seeds"]) for s in rec["history"][0]["side_configs"]] == [("alt_x", "100")]
    assert [s["config_name"] for s in check(capsys, root)[1]["side_configs"]] == ["alt_x"]


def test_a_run_on_another_seed_makes_an_addition_late(root, capsys):
    freeze(capsys, root, "--seeds", "100")
    commit(root)
    (rid,) = run(capsys, root, "alt_x", 300)
    add(capsys, root, "--side", "alt_x=301", "--reason", "r")
    (s,) = check(capsys, root)[1]["side_configs"]
    assert s["status"] == "late" and s["runs_before"] == [rid]


def test_final_runs_that_turn_up_later_still_show_on_an_addition(root, capsys):
    freeze(capsys, root, "--seeds", "100")
    (rid,) = run(capsys, root, "adopted", 100)
    f = root / "runs/demo/p1" / f"{rid}.json"
    kept = f.read_text()
    f.unlink()
    add(capsys, root, "--side", "alt_x", "--reason", "r")
    f.write_text(kept)
    assert any("1 final run(s) were already in" in m for _, m in check(capsys, root)[2])


def test_add_side_refuses_a_freeze_without_a_config(root, capsys):
    freeze(capsys, root, "--seeds", "100")
    rec = yaml.safe_load((root / FREEZE).read_text())
    rec.update({"config_name": None, "config_hash": None, "config": None})
    (root / FREEZE).write_text(yaml.safe_dump(rec, sort_keys=False))
    code, data = add(capsys, root, "--side", "alt_x", "--reason", "r")
    assert code == 2 and "holds no config" in data["error"]


# -- freezes from before side configs ------------------------------------------------


def test_an_old_freeze_reads_as_before(root, capsys):
    freeze(capsys, root, "--seeds", "100-101")
    rec = yaml.safe_load((root / FREEZE).read_text())
    assert not any(k.startswith("side") for k in rec)      # without --side the file is what it always was
    for k in ("inputs", "inputs_hash"):                    # and one from before `inputs` too
        rec.pop(k)
    (root / FREEZE).write_text(yaml.safe_dump(rec, sort_keys=False))
    commit(root)
    run(capsys, root, "adopted", 100)
    code, res, probs = check(capsys, root)
    assert code == 0 and res["side_configs"] == [] and [r["seed"] for r in res["final_runs"]] == [100]
    run(capsys, root, "alt_x", 101)
    code, _, probs = check(capsys, root)
    assert code == 1 and any("run with config 'alt_x'" in m and "is spent" in m for _, m in probs)
    add(capsys, root, "--side", "alt_x=101", "--reason", "r")
    code, res, _ = check(capsys, root)
    assert code == 0 and res["side_configs"][0]["status"] == "late"


# -- edited files ------------------------------------------------------------------


def test_side_configs_written_in_by_hand_are_refused(root, capsys):
    freeze(capsys, root, "--seeds", "100")
    commit(root)
    run(capsys, root, "alt_x", 100)
    rec = yaml.safe_load((root / FREEZE).read_text())
    rec["side_configs"] = [{"config_name": "alt_x", "seeds": "100", "config_hash": prereg.config_hash({"a": 3.0}), "config": {"a": 3.0}}]
    (root / FREEZE).write_text(yaml.safe_dump(rec, sort_keys=False))
    code, res, probs = check(capsys, root)
    msgs = [m for lvl, m in probs if lvl == "error"]
    assert code == 1 and any("side_configs don't match" in m for m in msgs) and any("is spent" in m for m in msgs)
    assert res["side_configs"] == []


def test_an_edited_addition_is_refused(root, capsys):
    freeze(capsys, root, "--seeds", "100")
    commit(root)
    run(capsys, root, "alt_x", 100)
    add(capsys, root, "--side", "alt_x", "--reason", "r")
    obj = yaml.safe_load((root / ADDED).read_text())
    obj["added"][0].pop("runs_before")
    (root / ADDED).write_text(yaml.safe_dump(obj, sort_keys=False))
    code, _, probs = check(capsys, root)
    assert code == 1 and any("was edited" in m for _, m in probs) and any("is spent" in m for _, m in probs)
    (root / ADDED).write_text("added: 3\n")
    code, _, probs = check(capsys, root)
    assert code == 1 and any("can't be read" in m for _, m in probs)


def test_a_side_config_changed_after_it_was_named(root, capsys):
    freeze(capsys, root, "--seeds", "100", "--side", "alt_x")
    p = root / PANEL
    p.write_text(p.read_text().replace("alt_x: {a: 3.0}", "alt_x: {a: 3.5}"))
    code, _, probs = check(capsys, root)
    assert code == 1 and any("side config 'alt_x' changed since it was named" in m for _, m in probs)


# -- never in the score --------------------------------------------------------------


def score(root, **kw):
    return rp.score(Project.find(root), "demo", "paper-only", legacy=True, **kw)


def test_a_side_config_never_counts_towards_the_score(root, capsys):
    freeze(capsys, root, "--seeds", "0", "--side", "alt_x")
    commit(root)
    run(capsys, root, "alt_x", 0)
    proj = Project.find(root)
    assert score(root)["score"]["gates_passed"] == 0
    sh = shown(proj, "demo/p1")
    assert sh.report is None and sh.other is not None
    # asked for by name
    sc = score(root, config="alt_x")
    assert sc["score"]["gates_passed"] == 0 and sc["score"]["panels_run"] == 0 and sc["panels"]["demo/p1"]["side_config"] == "alt_x"
    # made the panel's default
    p = root / PANEL
    text = p.read_text()
    cfg = yaml.safe_load(text)
    cfg["run"]["default_config"] = "alt_x"
    p.write_text(yaml.safe_dump(cfg, sort_keys=False))
    assert score(root)["score"]["gates_passed"] == 0
    assert "never counts" in shown(proj, "demo/p1").why
    code, _, probs = check(capsys, root)
    assert code == 1 and any("names as a side config" in m for _, m in probs)
    # its settings given to the default config
    p.write_text(text.replace("adopted: {a: 2.0}", "adopted: {a: 3.0}"))
    assert score(root)["score"]["gates_passed"] == 0
    p.write_text(text)
    # the planned config counts as ever
    run(capsys, root, "adopted", 0)
    run(capsys, root, "alt_x", 0)
    sc = score(root)
    assert sc["score"]["gates_passed"] == sc["score"]["gates_required"] > 0 and sc["panels"]["demo/p1"]["config"] == "adopted"
    assert sc["score"] == score(root, seed=0)["score"]


def test_freezing_again_doesnt_make_a_side_config_count(root, capsys):
    freeze(capsys, root, "--seeds", "0", "--side", "alt_x")
    add(capsys, root, "--side", "alt_y", "--reason", "r")
    commit(root)
    run(capsys, root, "alt_x", 0)
    freeze(capsys, root, "--seeds", "200", "--reason", "new seeds")
    for name in ("alt_x", "alt_y"):
        assert score(root, config=name)["panels"]["demo/p1"]["side_config"] == name
    freeze(capsys, root, "--seeds", "300", "--config", "alt_x", "--reason", "alt_x is the reading now")
    row = score(root, config="alt_x")["panels"]["demo/p1"]
    assert "side_config" not in row and row["config"] == "alt_x" and row["run"]
    assert score(root, config="alt_y")["panels"]["demo/p1"]["side_config"] == "alt_y"


def test_an_unnamed_import_with_a_side_configs_settings_doesnt_count(root, capsys):
    freeze(capsys, root, "--seeds", "0", "--side", "alt_x")
    (rid,) = run(capsys, root, "alt_x", 0)
    f = root / "runs/demo/p1" / f"{rid}.json"
    rec = json.loads(f.read_text())
    rec.update({"source": "import", "config_name": None})
    f.write_text(json.dumps(rec))
    row = score(root)["panels"]["demo/p1"]
    assert row["n_passed"] == 0 and "side config" in row["skipped_runs"][0]["why"]


def test_stage_freeze_refuses_to_score_a_side_config(root, capsys):
    freeze(capsys, root, "--seeds", "0", "--side", "alt_x")
    commit(root)
    run(capsys, root, "adopted", 0)
    run(capsys, root, "alt_x", 0)
    proj = Project.find(root)
    with pytest.raises(rp.StageError, match="side config of a preregistration never counts"):
        rp.freeze(proj, "demo", "try", stage="paper-only", config="alt_x", unstamped=True)
    rp.freeze(proj, "demo", "first", stage="paper-only", unstamped=True)


def test_unreadable_side_configs_make_the_score_incomplete(root, capsys):
    freeze(capsys, root, "--seeds", "0", "--side", "alt_x")
    commit(root)
    run(capsys, root, "adopted", 0)
    (root / ADDED).parent.mkdir()
    (root / ADDED).write_text("added: 3\n")
    sc = score(root)
    assert sc["score"]["unreadable"] == ["demo/p1"] and sc["score"]["gates_passed"] == 0


def test_seed_stats_final_leaves_side_configs_out(root, capsys):
    jcall(capsys, root, "modules", "enable", "seed-stats")
    freeze(capsys, root, "--seeds", "100-101", "--side", "alt_x")
    run(capsys, root, "adopted", 100)
    run(capsys, root, "alt_x", 100, 101)
    _, data = jcall(capsys, root, "seed-stats", "p1", "--final")
    (g,) = data["panels"][0]["configs"]
    assert g["config"] == "adopted" and [s["seed"] for s in g["seeds"]] == [100]


def test_a_neutral_key_doesnt_make_another_config(root, capsys):
    p = root / PANEL
    p.write_text(p.read_text().replace("same: {a: 2.0}", "same: {a: 2.0, workers: 4}"))
    code, data = freeze(capsys, root, "--seeds", "100", "--side", "same")
    assert code == 2 and "the settings the final runs use" in data["error"]
    assert Panel.load(Project.find(root), "demo/p1").default_config_name() == "adopted"
