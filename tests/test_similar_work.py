"""The similar-work stage: its own exposure and lock, hints on its entries, skipping it, and the late
step for a paper that was already past it. Same project as ``test_replication``."""
from __future__ import annotations

import pytest
import yaml

from pawtrace import replication as rp
from pawtrace.project import Project
from pawtrace.spec import is_authors_code
from test_replication import LEDGER, SPEC, _isolated_state, commit, edit_yaml, freeze, lint_errors, root  # noqa: F401
from test_runs_cli import _git, call, jcall, make_project

LINK = "https://example.org/related-paper"
HINT = {"link": LINK, "license": "CC-BY-4.0", "relation": "same-model"}
STAGES = "papers/demo/stages"


def open_(capsys, r, stage, *extra):
    return jcall(capsys, r, "stage", "open", "demo", "--stage", stage, *extra)


def declare(capsys, r, source=LINK):
    return jcall(capsys, r, "similar-work", "declare", "demo", "--source", source)


def add_entry(r, **over):
    e = {"id": "sim.b", "item": "par.b", "type": "gap-fill", "value": 1, "source": "similar-work", "reason": "stated there",
         "status": "adopted", "stage": "similar-work", "hint": dict(HINT), "revises": ["gap.b"], **over}
    edit_yaml(r, LEDGER, lambda o: o["entries"].append({k: v for k, v in e.items() if v is not None}))


def tree_hashes(r, *paths):
    return [_git(r, "hash-object", p).strip() for p in paths]


@pytest.fixture
def frozen(root, capsys):  # noqa: F811
    assert freeze(capsys, root, "first-pass")[0] == 0
    return root


@pytest.fixture
def similar(frozen, capsys):
    """On a new branch in the similar-work stage, nothing read yet."""
    _git(frozen, "switch", "-q", "-c", "similar")
    code, data = open_(capsys, frozen, "similar-work")
    assert code == 0 and data["current"]["base"] == "paper-only/first-pass" and "late" not in data["current"]
    commit(frozen, "open similar work")
    return frozen


@pytest.fixture
def past_it(frozen, capsys):
    """A paper whose code stage was frozen before anyone looked at similar work, as a pawtrace
    without the stage left it: no ``skipped`` in current.yaml."""
    _git(frozen, "switch", "-q", "-c", "code")
    assert open_(capsys, frozen, "code", "--reason", "x")[0] == 0
    edit_yaml(frozen, f"{STAGES}/current.yaml", lambda o: (o.pop("skipped"), o.pop("reason")))
    assert jcall(capsys, frozen, "code", "declare", "demo", "--source", "https://example.org/code")[0] == 0
    edit_yaml(frozen, SPEC, lambda o: o["policy"]["authors_code"].update(use="allowed"))
    edit_yaml(frozen, LEDGER, lambda o: o["entries"].append(
        {"id": "code.b", "item": "par.b", "type": "gap-fill", "value": 2, "source": "authors-code", "reason": "the code",
         "status": "adopted", "stage": "code", "revises": ["gap.b"]}))
    commit(frozen, "code stage")
    assert freeze(capsys, frozen, "final")[0] == 0
    return frozen


# -- the lock ---------------------------------------------------------------------------


def test_reading_similar_work_locks_the_paper_only_stage(root, capsys):  # noqa: F811
    assert declare(capsys, root)[0] == 0
    for cmd, what in ((("run", "p1"), "record runs"), (("check", "p1"), "record checks")):
        code, _, err = call(capsys, *cmd, "--project", str(root))
        assert code == 2 and f"can't {what}" in err and "has read similar work for this paper" in err
        assert "has read the authors' code" not in err
    code, errs = lint_errors(capsys, root)
    assert code == 1 and any("in the paper-only stage, but this context has read similar work" in e for e in errs)
    code, data = freeze(capsys, root, "first-pass")
    assert code == 2 and "can't freeze its paper-only stage" in data["error"]
    code, data = jcall(capsys, root, "stage", "status", "demo")
    assert code == 1 and data["papers"][0]["lock"]["read"] == ["similar-work"] and data["papers"][0]["paper_only_locked"]
    _git(root, "add", "-A")
    code, _, err = call(capsys, "guard", "--staged", "--project", str(root))
    assert code == 1 and "similar work" in err and "refusing" in err


def test_it_is_not_an_exposure_to_the_authors_code(root, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setenv("PAWTRACE_ACTOR", "agent-1")
    assert declare(capsys, root)[0] == 0
    proj = Project.find(root)
    assert rp.exposure_reasons(proj, "demo") == [] and rp.exposures(proj, "demo") == []
    assert len(rp.exposure_reasons(proj, "demo", rp.SIMILAR)) == 3   # tracked file, worktree marker, actor marker
    assert not (root / STAGES / "exposures.yaml").exists()


def test_it_locks_no_other_paper(root, capsys, monkeypatch):  # noqa: F811
    monkeypatch.setenv("PAWTRACE_ACTOR", "agent-1")
    assert jcall(capsys, root, "add-paper", "other")[0] == 0
    assert declare(capsys, root)[0] == 0
    proj = Project.find(root)
    assert rp.lock_reasons(proj, "demo") and rp.lock_reasons(proj, "other") == []
    # one reading can be about several papers
    assert jcall(capsys, root, "similar-work", "declare", "demo", "other", "--source", LINK)[0] == 0
    assert rp.lock_reasons(proj, "other")


def test_the_lock_follows_the_actor_and_survives_deleting_the_record(similar, tmp_path, capsys, monkeypatch):
    clean = tmp_path / "clean"
    _git(similar, "worktree", "add", "-q", "-b", "best-effort", str(clean), "pawtrace/demo/paper-only/first-pass")
    monkeypatch.setenv("PAWTRACE_ACTOR", "agent-1")
    assert jcall(capsys, similar, "similar-work", "open", "demo")[0] == 0
    assert lint_errors(capsys, similar) == (0, [])   # the similar-work stage itself is fine
    assert call(capsys, "run", "p1", "--project", str(clean))[0] == 2
    monkeypatch.setenv("PAWTRACE_ACTOR", "agent-2")
    assert call(capsys, "run", "p1", "--project", str(clean))[0] in (0, 1)
    commit(similar, "reading")
    (similar / STAGES / rp.SIMILAR_EXPOSURES).unlink()
    commit(similar, "hide it")
    assert "history has an exposure record" in rp.exposure_reasons(Project.find(similar), "demo", rp.SIMILAR)[0]


def test_similar_work_records_are_append_only(similar, capsys):
    assert declare(capsys, similar)[0] == 0
    commit(similar, "reading")
    edit_yaml(similar, f"{STAGES}/{rp.SIMILAR_EXPOSURES}", lambda o: o["exposures"].clear())
    _git(similar, "add", "-A")
    code, _, err = call(capsys, "guard", "--staged", "--project", str(similar))
    assert code == 1 and "append-only" in err


def test_the_stage_is_sealed_from_the_authors_code(similar, capsys):
    code, data = jcall(capsys, similar, "code", "open", "demo", "--url", "https://example.org/code")
    assert code == 2 and "similar-work stage on this branch" in data["error"]
    assert jcall(capsys, similar, "code", "declare", "demo", "--source", "https://example.org/code")[0] == 0
    code, _, err = call(capsys, "run", "p1", "--project", str(similar))
    assert code == 2 and "in its similar-work stage and this context has read the authors' code" in err
    code, data = jcall(capsys, similar, "stage", "status", "demo")
    assert code == 1 and data["papers"][0]["lock"]["stage"] == "similar-work" and not data["papers"][0]["paper_only_locked"]


def test_a_context_that_read_the_code_cant_open_the_stage(frozen, capsys):
    assert jcall(capsys, frozen, "code", "declare", "demo", "--source", "https://example.org/code")[0] == 0
    code, data = open_(capsys, frozen, "similar-work")
    assert code == 2 and "can't start a similar-work stage" in data["error"]


def test_opening_the_search_needs_the_stage(root, capsys):  # noqa: F811
    code, data = jcall(capsys, root, "similar-work", "open", "demo")
    assert code == 2 and "freeze paper-only first" in data["error"]
    assert not (root / STAGES / rp.SIMILAR_EXPOSURES).exists()


# -- entries ------------------------------------------------------------------------------


def test_entries_say_where_the_hint_came_from(similar, capsys):
    add_entry(similar)
    code, errs = lint_errors(capsys, similar)
    assert code == 1 and any("nothing says it was read" in e for e in errs)
    assert declare(capsys, similar)[0] == 0
    assert lint_errors(capsys, similar) == (0, [])


@pytest.mark.parametrize("over, says", [
    ({"hint": None}, "no hint"),
    ({"hint": {"link": LINK, "relation": "same-model"}}, "hint without license"),
    ({"hint": {**HINT, "relation": "a friend"}}, "relation must be one of"),
    ({"hint": "see the other paper"}, "hint must be"),
    ({"hint": [HINT, "and another"]}, "hint must be"),
    ({"hint": {**HINT, "link": "https://github.com/lab/model/blob/main/run.py"}}, "is the paper's own code"),
    ({"hint": {**HINT, "link": "https://mirror.example.org/x"}}, "off-limits"),
    ({"revises": None}, "say what it revises (gap.b"),
    ({"source": "authors-code"}, "belongs to the code stage"),
    ({"source": "author"}, "belong to the authors stage"),
])
def test_incomplete_or_misplaced_entries_are_errors(similar, capsys, over, says):
    edit_yaml(similar, SPEC, lambda o: o["policy"].update(
        authors_code={"url": "https://github.com/lab/model.git", "license": "MIT", "use": "allowed"},
        off_limits=["mirror.example.org"]))
    assert declare(capsys, similar)[0] == 0
    add_entry(similar, **over)
    code, errs = lint_errors(capsys, similar)
    assert code == 1 and any(says in e for e in errs), errs


def test_several_hints_and_an_explicit_nothing_to_revise(similar, capsys):
    assert declare(capsys, similar)[0] == 0
    add_entry(similar, hint=[HINT, {**HINT, "relation": "our-inference"}], revises=[])
    assert lint_errors(capsys, similar) == (0, [])


def test_hints_dont_slip_into_other_stages(root, past_it, capsys):  # noqa: F811
    _git(past_it, "switch", "-q", "-c", "authors")
    assert open_(capsys, past_it, "authors")[0] == 0
    add_entry(past_it, stage="authors")
    code, errs = lint_errors(capsys, past_it)
    assert code == 1 and any("record it as a late step" in e for e in errs)


def test_paper_only_refuses_hints(root, capsys):  # noqa: F811
    add_entry(root, stage=None)
    code, errs = lint_errors(capsys, root)
    assert code == 1 and any("a similar-work hint in the paper-only stage" in e for e in errs)


def test_the_papers_own_code_isnt_similar_work(similar, capsys):
    edit_yaml(similar, SPEC, lambda o: o["policy"]["authors_code"].update(url="git@github.com:lab/model.git"))
    code, data = declare(capsys, similar, "https://github.com/Lab/model/tree/main")
    assert code == 2 and "code declare" in data["error"]
    spec = {"policy": {"authors_code": {"url": "https://github.com/lab/model"}}}
    assert is_authors_code(spec, "http://www.github.com/lab/model/")
    assert not is_authors_code(spec, "https://github.com/lab/model-two")
    assert not is_authors_code({"policy": {"authors_code": {"url": "https://github.com/lab"}}}, "https://github.com/lab/other")
    assert not is_authors_code({}, "https://github.com/lab/model")
    db = {"policy": {"authors_code": {"url": "https://models.example.org/206"}}}
    assert is_authors_code(db, "https://models.example.org/206/src?tab=files") and not is_authors_code(db, "https://models.example.org/2067")
    q = {"policy": {"authors_code": {"url": "https://models.example.org/show?model=206"}}}
    assert is_authors_code(q, "https://models.example.org/show?model=206#x") and not is_authors_code(q, "https://models.example.org/show?model=9")


# -- score and report -----------------------------------------------------------------------


def test_the_stage_has_its_own_snapshot_tag_and_score(similar, capsys):
    code, data = freeze(capsys, similar, "sweep")
    assert code == 2 and "nothing says what similar work was read" in data["error"]
    assert jcall(capsys, similar, "similar-work", "open", "demo")[0] == 0
    add_entry(similar)
    commit(similar, "hints")
    assert jcall(capsys, similar, "run", "p1")[0] == 0   # the default config passes
    code, data = freeze(capsys, similar, "sweep")
    snap = data["snapshot"]
    assert code == 0 and snap["tag"] == "pawtrace/demo/similar-work/sweep" and "late" not in snap
    assert snap["score"]["gates_passed"] == 1 and snap["entry_info"]["sim.b"]["hint"] == [HINT]
    # the code stage builds on it, with nothing skipped
    _git(similar, "switch", "-q", "-c", "code")
    code, data = open_(capsys, similar, "code")
    assert code == 0 and data["current"]["base"] == "similar-work/sweep" and "skipped" not in data["current"]
    commit(similar, "open code")
    edit_yaml(similar, LEDGER, lambda o: o["entries"][1].update(value=9))
    assert any("sim.b is frozen in similar-work/sweep" in e for e in lint_errors(capsys, similar)[1])
    _git(similar, "checkout", "--", LEDGER)

    text = call(capsys, "stage", "report", "demo", "--project", str(similar))[1]
    assert "paper-only/first-pass 0/1 → similar-work/sweep 1/1 → code/now (live) 0/1" in text
    assert f"  - sim.b: same-model, {LINK} (CC-BY-4.0)" in text and "sim.b (revises gap.b)" in text
    assert "paper-only/first-pass 0/1 → similar-work/sweep 1/1" in call(capsys, "status", "--project", str(similar))[1]
    scores = rp.stage_scores(Project.find(similar), "demo")
    assert [(s["label"], s["score"]["gates_passed"]) for s in scores] == [("paper-only", 0), ("similar-work", 1)]


def pass_paper_only(capsys, r):
    """paper-only passes its panel, and the similar-work stage opens on that."""
    assert jcall(capsys, r, "run", "p1")[0] == 0
    assert freeze(capsys, r, "passes")[1]["snapshot"]["score"]["gates_passed"] == 1
    _git(r, "switch", "-q", "-c", "similar")
    assert open_(capsys, r, "similar-work")[0] == 0
    assert declare(capsys, r)[0] == 0
    add_entry(r)
    commit(r, "hint")


def test_a_panel_the_search_didnt_touch_keeps_its_result(root, capsys):  # noqa: F811
    pass_paper_only(capsys, root)
    snap = freeze(capsys, root, "sweep")[1]["snapshot"]
    assert snap["score"] == {"gates_passed": 1, "gates_required": 1, "panels_passed": 1, "panels_run": 1, "panels": 1, "panels_carried": 1}
    assert snap["panels"]["demo/p1"]["carried"] == "paper-only/passes" and lint_errors(capsys, root) == (0, [])
    assert "1/1 PASS (carried from paper-only/passes, not rerun)" in call(capsys, "stage", "report", "demo", "--project", str(root))[1]
    # a run of its own counts instead
    assert jcall(capsys, root, "run", "p1")[0] == 0
    assert "carried" not in freeze(capsys, root, "rerun")[1]["snapshot"]["panels"]["demo/p1"]
    # and the code stage still counts only its own runs
    _git(root, "switch", "-q", "-c", "code")
    assert open_(capsys, root, "code")[0] == 0
    assert rp.score(Project.find(root), "demo", "code", legacy=False)["score"]["gates_passed"] == 0


def test_it_is_scored_on_the_config_the_snapshot_under_it_was(past_it, capsys):
    """The code snapshot was frozen on a named config; the late step mustn't fall back to the default."""
    path = past_it / "papers/demo/panels/p1.yaml"
    path.write_text(path.read_text().replace("    adopted: {a: 2.0}", "    adopted: {a: 2.0}\n    as_run: {a: 2.0}"))
    commit(past_it, "a config from the code")
    assert jcall(capsys, past_it, "run", "p1", "--config", "as_run")[0] == 0
    assert freeze(capsys, past_it, "as-run", "--config", "as_run")[1]["snapshot"]["score"]["gates_passed"] == 1
    assert open_(capsys, past_it, "similar-work", "--late", "--reason", "new")[0] == 0
    assert declare(capsys, past_it)[0] == 0
    add_entry(past_it, revises=["code.b"])
    commit(past_it, "hint")
    snap = freeze(capsys, past_it, "sweep")[1]["snapshot"]
    assert snap["score"]["gates_passed"] == 1 and snap["scoring"] == {"config": "as_run"}
    assert snap["panels"]["demo/p1"]["carried"] == "code/as-run"
    assert freeze(capsys, past_it, "default", "--config", "adopted")[1]["snapshot"]["score"]["gates_passed"] == 0


@pytest.mark.parametrize("old, new", [("adopted: {a: 2.0}", "adopted: {a: 2.5}"), ("min: 5", "min: 4")])
def test_a_changed_config_or_gate_isnt_carried(root, capsys, old, new):  # noqa: F811
    pass_paper_only(capsys, root)
    path = root / "papers/demo/panels/p1.yaml"
    assert old in path.read_text()
    path.write_text(path.read_text().replace(old, new))
    row = rp.score(Project.find(root), "demo", "similar-work", legacy=False)
    assert row["score"]["gates_passed"] == 0 and "panels_carried" not in row["score"]


def test_a_second_snapshot_after_the_code_stage_opened(similar, capsys, monkeypatch):
    """The code branch carries this stage's own reading record along; that isn't later contact."""
    monkeypatch.setenv("PAWTRACE_ACTOR", "searcher")
    assert jcall(capsys, similar, "similar-work", "open", "demo")[0] == 0
    add_entry(similar)
    commit(similar, "hint")
    assert freeze(capsys, similar, "sweep")[0] == 0
    _git(similar, "switch", "-q", "-c", "code")
    monkeypatch.setenv("PAWTRACE_ACTOR", "coder")
    assert open_(capsys, similar, "code")[0] == 0
    commit(similar, "open code")
    _git(similar, "switch", "-q", "similar")
    code, data = freeze(capsys, similar, "again")
    assert code == 2 and "actor coder worked on its later stages" in data["error"]
    monkeypatch.setenv("PAWTRACE_ACTOR", "searcher")
    assert freeze(capsys, similar, "again")[0] == 0


def test_declaring_for_several_papers_is_all_or_none(root, capsys):  # noqa: F811
    assert jcall(capsys, root, "add-paper", "other")[0] == 0
    edit_yaml(root, "papers/other/spec.yaml", lambda o: o["policy"]["authors_code"].update(url="ssh://git@github.com/lab/model"))
    code, data = jcall(capsys, root, "similar-work", "declare", "demo", "other", "--source", "https://github.com/lab/model")
    assert code == 2 and "other's own code" in data["error"]
    assert rp.exposure_reasons(Project.find(root), "demo", rp.SIMILAR) == []


# -- skipping -----------------------------------------------------------------------------------


def test_skipping_it_needs_a_reason(frozen, capsys):
    code, data = open_(capsys, frozen, "code")
    assert code == 2 and "skips similar-work" in data["error"]
    code, data = open_(capsys, frozen, "code", "--reason", "no related papers")
    assert code == 0 and data["current"]["skipped"] == ["similar-work"] and data["current"]["base"] == "paper-only/first-pass"
    assert lint_errors(capsys, frozen) == (0, [])
    assert "skipped similar-work (no related papers)" in call(capsys, "stage", "report", "demo", "--project", str(frozen))[1]


def test_a_search_that_found_nothing_is_a_skip_not_a_zero_score(similar, capsys):
    assert jcall(capsys, similar, "similar-work", "open", "demo")[0] == 0
    code, data = open_(capsys, similar, "code")
    assert code == 2 and "added nothing" in data["error"]
    code, data = open_(capsys, similar, "code", "--reason", "searched: nothing on b")
    assert code == 0 and data["current"]["base"] == "paper-only/first-pass" and data["current"]["skipped"] == ["similar-work"]
    commit(similar, "open code")
    assert lint_errors(capsys, similar) == (0, [])


def test_a_stage_that_added_something_must_be_frozen(similar, capsys):
    assert declare(capsys, similar)[0] == 0
    add_entry(similar)
    code, data = open_(capsys, similar, "code", "--reason", "searched: nothing")
    assert code == 2 and "freeze the similar-work stage first" in data["error"]


# -- the late step -------------------------------------------------------------------------------


def test_a_late_step_rewrites_nothing_and_says_late(past_it, capsys):
    snaps = [f"{STAGES}/paper-only--first-pass.yaml", f"{STAGES}/code--final.yaml"]
    before, tags = tree_hashes(past_it, *snaps), _git(past_it, "show-ref", "--tags")
    code, data = open_(capsys, past_it, "similar-work")
    assert code == 2 and "--late" in data["error"]
    code, data = open_(capsys, past_it, "similar-work", "--late")
    assert code == 2 and "needs --reason" in data["error"]
    _git(past_it, "switch", "-q", "-c", "late")
    code, data = open_(capsys, past_it, "similar-work", "--late", "--reason", "the stage is new")
    assert code == 0 and data["current"]["late"] is True and data["current"]["base"] == "code/final"
    # this context has read the code: fine for a late step, which sits on top of it
    assert jcall(capsys, past_it, "similar-work", "open", "demo")[0] == 0
    add_entry(past_it, revises=["code.b"])
    commit(past_it, "late hints")
    assert lint_errors(capsys, past_it) == (0, [])
    assert jcall(capsys, past_it, "run", "p1")[0] == 0
    code, data = freeze(capsys, past_it, "sweep")
    assert code == 0 and data["snapshot"]["late"] is True and data["snapshot"]["base"] == "code/final"
    assert tree_hashes(past_it, *snaps) == before
    assert all(t in _git(past_it, "show-ref", "--tags") for t in tags.splitlines())

    label = "similar-work/sweep (late, on top of code)"
    text = call(capsys, "stage", "report", "demo", "--project", str(past_it))[1]
    assert f"paper-only/first-pass 0/1 → code/final 0/1 → {label} 1/1" in text and f"### {label} (against code/final)" in text
    assert label in call(capsys, "stage", "status", "demo", "--project", str(past_it))[1]
    assert label in call(capsys, "status", "--project", str(past_it))[1]
    assert [s["label"] for s in rp.stage_scores(Project.find(past_it), "demo")] == ["paper-only", "code", "similar-work (late, on top of code)"]

    from pawtrace.webui import data as webdata
    rows = webdata._replication(Project.find(past_it), "demo")
    assert rows["now"]["label"] == "similar-work (late, on top of code)" and rows["scores"][-1]["score"]["gates_passed"] == 1

    # a second late step from the code branch is refused too
    _git(past_it, "switch", "-q", "code")
    code, data = open_(capsys, past_it, "similar-work", "--late", "--reason", "x")
    assert code == 2 and "already has a late similar-work step" in data["error"]
    _git(past_it, "switch", "-q", "late")

    # only authors comes after it, and it's one search per paper
    assert open_(capsys, past_it, "code", "--reason", "x")[0] == 2
    assert open_(capsys, past_it, "similar-work", "--late", "--reason", "x")[0] == 2
    code, data = open_(capsys, past_it, "authors")
    assert code == 0 and data["current"]["base"] == "similar-work/sweep" and "skipped" not in data["current"]
    commit(past_it, "open authors")
    assert lint_errors(capsys, past_it) == (0, [])
    assert open_(capsys, past_it, "similar-work", "--late", "--reason", "x")[0] == 2


def test_a_late_step_cant_hold_code_facts_or_drop_its_label(past_it, capsys):
    assert open_(capsys, past_it, "similar-work", "--late", "--reason", "new")[0] == 0
    assert declare(capsys, past_it)[0] == 0
    add_entry(past_it, source="authors-code")
    assert any("belongs to the code stage" in e for e in lint_errors(capsys, past_it)[1])
    edit_yaml(past_it, f"{STAGES}/current.yaml", lambda o: o.pop("late"))
    assert any("stages only move on" in e for e in lint_errors(capsys, past_it)[1])


def test_a_late_step_goes_on_the_newest_snapshot(past_it, capsys):
    _git(past_it, "switch", "-q", "-c", "older")
    _git(past_it, "switch", "-q", "code")
    edit_yaml(past_it, LEDGER, lambda o: o["entries"].append(
        {"id": "code.c", "item": "eq.1", "type": "interpretation", "value": 1, "source": "authors-code", "reason": "r",
         "status": "adopted", "stage": "code"}))
    commit(past_it, "more code facts")
    assert freeze(capsys, past_it, "second")[0] == 0
    _git(past_it, "switch", "-q", "older")
    code, data = open_(capsys, past_it, "similar-work", "--late", "--reason", "new")
    assert code == 2 and "code/second is" in data["error"] and "pawtrace/demo/code/second" in data["error"]
    assert open_(capsys, past_it, "similar-work", "--late", "--reason", "new", "--base", "code/final")[0] == 0


def test_late_without_a_code_stage_stays_sealed_from_the_code(frozen, capsys):
    """No code was opened (paper-only → authors → late similar work): reading it now would leak in."""
    _git(frozen, "switch", "-q", "-c", "authors")
    assert open_(capsys, frozen, "authors", "--reason", "no code published")[0] == 0
    commit(frozen, "authors")
    assert freeze(capsys, frozen, "final")[0] == 0
    code, data = open_(capsys, frozen, "similar-work", "--late", "--reason", "new")
    assert code == 0 and rp.stage_label(data["current"]) == "similar-work (late, on top of authors)"
    assert jcall(capsys, frozen, "code", "declare", "demo", "--source", "https://example.org/code")[0] == 0
    assert call(capsys, "run", "p1", "--project", str(frozen))[0] == 2


# -- the blind pass --------------------------------------------------------------------------------


@pytest.fixture
def blind_room(past_it, tmp_path, monkeypatch):
    """A fresh worktree from the paper-only tag, while the code stage is frozen on another branch."""
    room = tmp_path / "blind"
    _git(past_it, "worktree", "add", "-q", "-b", "blind", str(room), "pawtrace/demo/paper-only/first-pass")
    monkeypatch.setenv("PAWTRACE_ACTOR", "fresh-agent")
    return room


def test_a_blind_pass_is_judged_by_who_does_it_not_by_the_project(past_it, blind_room, capsys):
    assert (past_it / STAGES / "exposures.yaml").exists()   # the code was read, on another branch
    code, data = open_(capsys, blind_room, "similar-work")
    assert code == 2 and "blind pass" in data["error"] and "--reason" in data["error"]
    code, data = open_(capsys, blind_room, "similar-work", "--reason", "seen: the paper-only snapshot, nothing later")
    assert code == 0 and data["current"]["blind"] is True and data["current"]["base"] == "paper-only/first-pass"
    assert jcall(capsys, blind_room, "similar-work", "open", "demo")[0] == 0
    add_entry(blind_room)
    commit(blind_room, "blind hints")
    assert lint_errors(capsys, blind_room) == (0, [])
    assert jcall(capsys, blind_room, "run", "p1")[0] == 0
    code, data = jcall(capsys, blind_room, "stage", "report", "demo")   # would show what the code stage found
    assert code == 2 and "blind pass" in data["error"]
    code, data = jcall(capsys, blind_room, "stage", "status", "demo")   # nor their scores
    assert data["papers"][0]["blind"] and [x["id"] for x in data["papers"][0]["snapshots"]] == ["paper-only/first-pass"]
    assert [x["stage"] for x in rp.stage_scores(Project.find(blind_room), "demo")] == ["paper-only"]
    code, data = freeze(capsys, blind_room, "blind")
    assert code == 0 and data["snapshot"]["blind"] is True and data["snapshot"]["actor"] == "fresh-agent"

    # a late step on the code snapshot sits beside it, and the report tells them apart
    assert open_(capsys, past_it, "similar-work", "--late", "--reason", "new")[0] == 0
    text = call(capsys, "stage", "report", "demo", "--project", str(past_it))[1]
    assert ("paper-only/first-pass 0/1 → similar-work/blind (blind, from paper-only) 1/1 → code/final 0/1 → "
            "similar-work/now (late, on top of code) (live) 0/1") in text


def test_a_blind_pass_needs_an_actor_with_no_later_contact(past_it, blind_room, capsys, monkeypatch):
    why = ("--reason", "nothing")
    monkeypatch.delenv("PAWTRACE_ACTOR")
    code, data = open_(capsys, blind_room, "similar-work", *why)
    assert code == 2 and "set PAWTRACE_ACTOR" in data["error"]
    # the actor who froze the code stage, or whose reading its branch records (from another machine, say)
    monkeypatch.setenv("PAWTRACE_ACTOR", "coder")
    edit_yaml(past_it, SPEC, lambda o: o["paper"].update(venue="x"))
    monkeypatch.setenv("PAWTRACE_STATE_DIR", str(past_it.parent / "another-machine"))
    assert jcall(capsys, past_it, "code", "declare", "demo", "--source", "https://example.org/code")[0] == 0
    commit(past_it, "read more")
    monkeypatch.setenv("PAWTRACE_ACTOR", "freezer")
    assert freeze(capsys, past_it, "second")[0] == 0
    monkeypatch.setenv("PAWTRACE_STATE_DIR", str(past_it.parent / "this-machine"))
    for who, says in (("coder", "read https://example.org/code"), ("freezer", "froze code/second")):
        monkeypatch.setenv("PAWTRACE_ACTOR", who)
        code, data = open_(capsys, blind_room, "similar-work", *why)
        assert code == 2 and "can't do a blind pass" in data["error"] and says in data["error"]
    monkeypatch.setenv("PAWTRACE_ACTOR", "fresh-agent")
    assert open_(capsys, blind_room, "similar-work", *why)[0] == 0


def test_the_code_lock_still_holds_in_a_blind_pass(past_it, blind_room, capsys, monkeypatch):
    monkeypatch.setenv("PAWTRACE_ACTOR", "reader")
    assert jcall(capsys, past_it, "code", "declare", "demo", "--source", "https://example.org/code")[0] == 0
    code, data = open_(capsys, blind_room, "similar-work", "--reason", "nothing")
    assert code == 2 and "has read the authors' code" in data["error"] and "actor reader" in data["error"]
    # the worktree the code was read in stays locked, whoever is asking
    monkeypatch.setenv("PAWTRACE_ACTOR", "fresh-agent")
    commit(past_it, "read more")
    _git(past_it, "switch", "-q", "-c", "blind-here", "pawtrace/demo/paper-only/first-pass")
    code, data = open_(capsys, past_it, "similar-work", "--reason", "nothing")
    assert code == 2 and "this worktree opened" in data["error"]


def test_an_open_code_stage_makes_it_blind_too(similar, tmp_path, capsys, monkeypatch):
    """Nothing later is frozen yet, but a code stage is open on another branch."""
    room = tmp_path / "blind"
    _git(similar, "worktree", "add", "-q", "-b", "blind", str(room), "pawtrace/demo/paper-only/first-pass")
    assert "blind" not in jcall(capsys, room, "stage", "open", "demo", "--stage", "similar-work")[1]["current"]   # only similar work so far
    _git(room, "checkout", "-q", "--", ".")
    _git(similar, "switch", "-q", "-c", "code", "pawtrace/demo/paper-only/first-pass")
    monkeypatch.setenv("PAWTRACE_ACTOR", "coder")
    assert open_(capsys, similar, "code", "--reason", "x")[1]["current"]["opened_by"] == "coder"
    commit(similar, "open code")
    code, data = open_(capsys, room, "similar-work", "--reason", "nothing")
    assert code == 2 and "opened code on heads/code" in data["error"]
    monkeypatch.setenv("PAWTRACE_ACTOR", "fresh-agent")
    code, data = open_(capsys, room, "similar-work", "--reason", "nothing")
    assert code == 0 and data["current"]["blind"] is True


def test_removing_the_blind_mark_changes_nothing(past_it, blind_room, capsys, monkeypatch):
    assert open_(capsys, blind_room, "similar-work", "--reason", "nothing")[0] == 0
    assert declare(capsys, blind_room)[0] == 0
    edit_yaml(blind_room, f"{STAGES}/current.yaml", lambda o: o.pop("blind"))
    commit(blind_room, "unmark")
    assert jcall(capsys, blind_room, "stage", "report", "demo")[0] == 2
    monkeypatch.delenv("PAWTRACE_ACTOR")
    code, data = freeze(capsys, blind_room, "sweep")
    assert code == 2 and "set PAWTRACE_ACTOR" in data["error"]
    monkeypatch.setenv("PAWTRACE_ACTOR", "fresh-agent")
    assert freeze(capsys, blind_room, "sweep")[1]["snapshot"]["blind"] is True


def test_whoever_opened_a_late_step_cant_go_blind(past_it, blind_room, capsys, monkeypatch):
    monkeypatch.setenv("PAWTRACE_ACTOR", "late-agent")
    _git(past_it, "switch", "-q", "-c", "late")
    assert open_(capsys, past_it, "similar-work", "--late", "--reason", "new")[0] == 0
    commit(past_it, "open late step")
    code, data = open_(capsys, blind_room, "similar-work", "--reason", "nothing")
    assert code == 2 and "opened similar-work (late, on top of code)" in data["error"]


def test_a_broken_stage_file_is_one_papers_problem(similar, capsys):
    from pawtrace.webui import data as webdata
    (similar / STAGES / "current.yaml").write_text("<<<<<<< HEAD\nstage: code\n=======\n")
    assert webdata.home(Project.find(similar))["papers"][0]["replication"] == []
    assert any("not readable as YAML" in e for e in lint_errors(capsys, similar)[1])


def test_past_the_stage_the_error_names_both_ways(past_it, capsys):
    code, data = open_(capsys, past_it, "similar-work")
    assert code == 2 and "blind pass" in data["error"] and "--late" in data["error"]


def test_late_is_only_for_a_paper_past_the_stage(frozen, capsys):
    code, data = open_(capsys, frozen, "similar-work", "--late", "--reason", "x")
    assert code == 2 and "without --late" in data["error"]
    code, data = open_(capsys, frozen, "code", "--late", "--reason", "x")
    assert code == 2 and "only the similar-work stage" in data["error"]


# -- papers from before the stage existed --------------------------------------------------------


def test_an_old_paper_loads_and_scores_the_same(past_it, capsys):
    """current.yaml names no skipped stage, and nothing in the project knows about similar work."""
    cur = yaml.safe_load((past_it / STAGES / "current.yaml").read_text())
    assert "skipped" not in cur
    assert lint_errors(capsys, past_it) == (0, [])
    code, data = jcall(capsys, past_it, "stage", "status", "demo")
    assert code == 0 and [s["id"] for s in data["papers"][0]["snapshots"]] == ["paper-only/first-pass", "code/final"]
    for s in rp.snapshots(Project.find(past_it), "demo"):
        assert rp.record_hash(s) == s["hash"] and "late" not in s and not any("hint" in e for e in s["entry_info"].values())
    code, data = open_(capsys, past_it, "authors")
    assert code == 0 and "skipped" not in data["current"]


def test_a_paper_can_start_at_similar_work(tmp_path, capsys):
    r = make_project(tmp_path, "late-start")
    assert declare(capsys, r)[0] == 0
    code, data = jcall(capsys, r, "stage", "start", "demo")
    assert code == 2 and "can't start a paper-only stage" in data["error"]
    code, data = jcall(capsys, r, "stage", "start", "demo", "--stage", "similar-work", "--reason", "read related papers first")
    assert code == 0 and data["current"]["deferred"] == ["paper-only"]
    assert lint_errors(capsys, r) == (0, [])
