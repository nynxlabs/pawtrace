"""Replication stages (paper-only → similar-work → code → authors): freezing snapshots, the immutability of
frozen content, the clean-room lock and the side-by-side report. Uses the project from
``test_runs_cli`` (paper ``demo``, panel ``p1``: ``adopted`` passes, ``paper_only`` fails at seed 0)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from pawtrace import replication as rp
from pawtrace.project import Project
from test_runs_cli import _git, call, jcall, make_project

SPEC = "papers/demo/spec.yaml"
LEDGER = "papers/demo/ledger.yaml"
PANEL = "papers/demo/panels/p1.yaml"


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    monkeypatch.setenv("PAWTRACE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("PAWTRACE_CODE_DIR", str(tmp_path / "code"))
    monkeypatch.delenv("PAWTRACE_ACTOR", raising=False)


def edit_yaml(root: Path, rel: str, fn) -> None:
    p = root / rel
    obj = yaml.safe_load(p.read_text())
    fn(obj)
    p.write_text(yaml.safe_dump(obj, sort_keys=False))


def commit(root: Path, msg: str = "work") -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", msg)


def add_gap(obj):
    obj["items"].append({"id": "par.b", "kind": "parameter", "text": "offset b", "section": "§2", "status": "missing"})


def add_gap_fill(obj):
    obj["entries"] = [{"id": "gap.b", "item": "par.b", "type": "gap-fill", "value": 0, "source": "convention",
                       "reason": "the paper doesn't say; zero is the usual choice", "status": "adopted"}]


@pytest.fixture
def root(tmp_path, capsys):
    """A staged paper with a gap filled by convention, one run, committed."""
    r = make_project(tmp_path)
    edit_yaml(r, SPEC, add_gap)
    edit_yaml(r, LEDGER, add_gap_fill)
    assert jcall(capsys, r, "stage", "start", "demo")[0] == 0
    code, data = jcall(capsys, r, "run", "p1", "--config", "paper_only")
    assert code == 1  # fails at seed 0
    commit(r, "paper-only first pass")
    return r


def freeze(capsys, root, name, *extra):
    return jcall(capsys, root, "stage", "freeze", "demo", "--name", name, *extra)


def lint_errors(capsys, root):
    code, data = jcall(capsys, root, "lint")
    return code, [p["message"] for p in data["problems"] if p["level"] == "error"]


# -- start, stamp, freeze --------------------------------------------------------------


def test_add_paper_starts_in_paper_only(tmp_path, capsys):
    r = make_project(tmp_path)
    code, data = jcall(capsys, r, "add-paper", "other")
    assert code == 0
    cur = yaml.safe_load((r / "papers/other/stages/current.yaml").read_text())
    assert cur["stage"] == "paper-only" and cur["base"] is None


def test_runs_are_stamped_with_the_stage(root):
    (rec_path,) = sorted((root / "runs" / "demo" / "p1").glob("*.json"))
    rec = json.loads(rec_path.read_text())
    assert rec["stage"] == "paper-only" and rec["stage_base"] is None


def test_freeze_commits_tags_and_scores(root, capsys):
    head = _git(root, "rev-parse", "HEAD").strip()
    code, data = freeze(capsys, root, "first-pass")
    assert code == 0, data
    snap = data["snapshot"]
    assert snap["commit"] == head and snap["tag"] == "pawtrace/demo/paper-only/first-pass"
    assert snap["score"] == {"gates_passed": 0, "gates_required": 1, "panels_passed": 0, "panels_run": 0, "panels": 1}
    assert snap["open_items"] == [] and "gap.b" in snap["entries"]
    path = root / "papers/demo/stages/paper-only--first-pass.yaml"
    assert path.read_text().startswith("# frozen paper-only snapshot first-pass of demo")
    # the freeze is its own commit, tagged
    assert _git(root, "rev-parse", "pawtrace/demo/paper-only/first-pass^{commit}").strip() == _git(root, "rev-parse", "HEAD").strip()
    assert _git(root, "status", "--porcelain").strip() == ""
    assert lint_errors(capsys, root) == (0, [])


def test_freeze_needs_a_commit_not_a_push_and_says_how_to_share(root, tmp_path, capsys):
    def remote(name):
        _git(tmp_path, "init", "-q", "--bare", str(tmp_path / name))
        _git(root, "remote", "add", name, str(tmp_path / name))

    def unpushed():
        return {s["id"]: s["unpushed"] for s in jcall(capsys, root, "stage", "status", "demo")[1]["papers"][0]["snapshots"]}

    branch = _git(root, "branch", "--show-current").strip()
    tag = "pawtrace/demo/paper-only/{}".format
    # no remote: it freezes all the same
    code, data = freeze(capsys, root, "one")
    assert code == 0 and data["push"]["command"] is None
    assert unpushed() == {"paper-only/one": True}
    # one remote: the exact command, which pushes the branch and the tag
    remote("public")
    code, data = freeze(capsys, root, "two")
    assert code == 0 and data["push"]["command"] == f"git push public {branch} {tag('two')}"
    _git(root, *data["push"]["command"].split()[1:])
    assert tag("two") in _git(root, "ls-remote", "--tags", "public")
    assert unpushed() == {"paper-only/one": False, "paper-only/two": False}
    # several and none chosen: never guess, one may be public
    remote("private")
    code, data = freeze(capsys, root, "three")
    assert data["push"]["remote"] is None and data["push"]["command"].startswith("git push <remote> ")
    assert unpushed()["paper-only/three"] is True and unpushed()["paper-only/two"] is False
    _git(root, "config", "remote.pushDefault", "private")
    code, out = call(capsys, "stage", "freeze", "demo", "--name", "four", "--project", str(root))[:2]
    assert f"git push private {branch} {tag('four')}" in out
    assert "(not pushed)" in call(capsys, "stage", "status", "demo", "--project", str(root))[1]
    # a dry freeze has nothing to push
    assert freeze(capsys, root, "five", "--no-commit")[1]["push"] is None


def test_score_counts_the_default_config_only(root, capsys):
    # root's only run is paper_only (fails); the default config (adopted) hasn't run in this stage
    proj = Project.find(root)
    sc = rp.score(proj, "demo", "paper-only", legacy=True)
    assert sc["panels"]["demo/p1"].get("run") is None and sc["score"]["gates_passed"] == 0
    assert jcall(capsys, root, "run", "p1")[0] == 0
    sc = rp.score(proj, "demo", "paper-only", legacy=True)
    assert sc["panels"]["demo/p1"]["config"] == "adopted" and sc["score"]["gates_passed"] == 1


def test_score_uses_one_seed_and_a_chosen_config(root, capsys):
    proj = Project.find(root)
    assert jcall(capsys, root, "run", "p1", "--config", "paper_only", "--seed", "1")[0] == 0  # passes at seed 1
    # the first listed seed (0) is scored, not the latest run
    sc = rp.score(proj, "demo", "paper-only", legacy=True, config="paper_only")
    assert sc["panels"]["demo/p1"]["seed"] == 0 and sc["score"]["gates_passed"] == 0
    sc = rp.score(proj, "demo", "paper-only", legacy=True, config="paper_only", seed=1)
    assert sc["score"]["gates_passed"] == 1
    # an unknown config falls back to the default (adopted, which hasn't run)
    sc = rp.score(proj, "demo", "paper-only", legacy=True, config="nope")
    assert sc["panels"]["demo/p1"]["config"] == "adopted" and sc["panels"]["demo/p1"].get("run") is None


def test_backfill_freeze_records_how_it_scored(root, capsys):
    code, data = freeze(capsys, root, "first-pass", "--config", "paper_only", "--seed", "0", "--unstamped-runs")
    assert code == 0
    assert data["snapshot"]["scoring"] == {"config": "paper_only", "seed": 0, "unstamped_runs": True}
    assert data["snapshot"]["panels"]["demo/p1"]["run"]


def test_freeze_refuses_uncommitted_work_and_reused_names(root, capsys):
    edit_yaml(root, SPEC, lambda o: o["items"][0].update(text="changed"))
    code, data = freeze(capsys, root, "first-pass")
    assert code == 2 and "commit the paper's files first" in data["error"]
    _git(root, "checkout", "--", SPEC)
    assert freeze(capsys, root, "first-pass")[0] == 0
    code, data = freeze(capsys, root, "first-pass")
    assert code == 2 and "already exists" in data["error"]


def test_freeze_starts_an_unstaged_paper_only_when_asked(tmp_path, capsys):
    r = make_project(tmp_path)
    code, data = freeze(capsys, r, "first-pass")
    assert code == 2 and "isn't staged" in data["error"]
    code, data = freeze(capsys, r, "first-pass", "--stage", "paper-only", "--note", "backfill")
    assert code == 0 and data["snapshot"]["note"] == "backfill"
    assert yaml.safe_load((r / "papers/demo/stages/current.yaml").read_text())["stage"] == "paper-only"
    assert "papers/demo/stages/current.yaml" in _git(r, "show", "--name-only", "HEAD")


# -- later stages can't touch what an earlier one froze ---------------------------------------


@pytest.fixture
def code_stage(root, capsys):
    assert freeze(capsys, root, "first-pass")[0] == 0
    _git(root, "switch", "-q", "-c", "code-stage")
    code, data = jcall(capsys, root, "stage", "open", "demo", "--stage", "code", "--reason", "nothing to look up")
    assert code == 0 and data["current"]["base"] == "paper-only/first-pass"
    commit(root, "open code stage")
    return root


def test_stage_only_moves_on(code_stage, capsys):
    code, data = jcall(capsys, code_stage, "stage", "open", "demo", "--stage", "paper-only")
    assert code == 2 and "only move on" in data["error"]


def test_frozen_items_entries_gates_and_configs_are_immutable(code_stage, capsys):
    assert lint_errors(capsys, code_stage) == (0, [])
    edit_yaml(code_stage, SPEC, lambda o: o["items"][1].update(status="stated"))
    edit_yaml(code_stage, LEDGER, lambda o: o["entries"][0].update(value=3))
    text = (code_stage / PANEL).read_text()
    (code_stage / PANEL).write_text(text.replace("min: 5", "min: 4").replace("paper_only: {a: 1.0}", "paper_only: {a: 1.5}"))
    code, errs = lint_errors(capsys, code_stage)
    assert code == 1
    joined = "\n".join(errs)
    assert "item par.b is frozen in paper-only/first-pass and was changed" in joined
    assert "ledger entry gap.b is frozen in paper-only/first-pass and was changed; add a new entry with `revises: [gap.b]`" in joined
    assert "gates changed since paper-only/first-pass" in joined
    assert "config paper_only is frozen in paper-only/first-pass" in joined


def test_new_entries_revise_and_record_contradictions(code_stage, capsys):
    def code_fill(o):
        o["entries"].append({"id": "code.b", "item": "par.b", "type": "gap-fill", "value": 1, "source": "authors-code",
                             "reason": "the code sets b = 1", "status": "adopted", "stage": "code", "revises": ["gap.b"]})
        o["entries"].append({"id": "code.eq1", "item": "eq.1", "type": "interpretation", "value": "y = a i", "source": "authors-code",
                             "reason": "the code drops the seed term", "status": "adopted", "stage": "code",
                             "contradicts_paper": "paper: y = a (i + seed); code: y = a i"})
    edit_yaml(code_stage, LEDGER, code_fill)
    edit_yaml(code_stage, SPEC, lambda o: o["policy"]["authors_code"].update(use="allowed"))
    text = (code_stage / PANEL).read_text()
    (code_stage / PANEL).write_text(text.replace("    adopted: {a: 2.0}", "    adopted: {a: 2.0}\n    from_code: {a: 2.0}"))
    assert lint_errors(capsys, code_stage) == (0, [])
    # an entry can't claim a stage that's already frozen
    edit_yaml(code_stage, LEDGER, lambda o: o["entries"][1].update(stage="paper-only"))
    code, errs = lint_errors(capsys, code_stage)
    assert code == 1 and any("says stage: paper-only" in e for e in errs)
    edit_yaml(code_stage, LEDGER, lambda o: o["entries"][1].update(stage="code", revises=["nope"]))
    code, errs = lint_errors(capsys, code_stage)
    assert any("revises 'nope'" in e for e in errs)


def test_a_hand_edited_snapshot_is_caught(code_stage, capsys):
    path = code_stage / "papers/demo/stages/paper-only--first-pass.yaml"
    path.write_text(path.read_text().replace("gates_passed: 0", "gates_passed: 1"))
    code, errs = lint_errors(capsys, code_stage)
    assert code == 1 and any("edited after it was frozen" in e for e in errs)
    _git(code_stage, "add", "-A")
    code, out, err = call(capsys, "guard", "--staged", "--project", str(code_stage))
    assert code == 1 and "a frozen snapshot can't change once committed" in err


def test_skipping_or_deferring_a_stage_needs_a_reason(root, tmp_path, capsys):
    assert freeze(capsys, root, "first-pass")[0] == 0
    code, data = jcall(capsys, root, "stage", "open", "demo", "--stage", "authors")
    assert code == 2 and "skips similar-work, code" in data["error"]
    code, data = jcall(capsys, root, "stage", "open", "demo", "--stage", "authors", "--reason", "no code was published")
    assert code == 0 and data["current"]["skipped"] == ["similar-work", "code"]
    other = make_project(tmp_path, "other")
    code, data = jcall(capsys, other, "stage", "start", "demo", "--stage", "code")
    assert code == 2 and "defers paper-only" in data["error"]
    code, data = jcall(capsys, other, "stage", "start", "demo", "--stage", "code", "--reason", "the model is the authors' code by design")
    assert code == 0 and data["current"]["deferred"] == ["paper-only", "similar-work"]


# -- the clean-room lock --------------------------------------------------------------------


def test_declared_exposure_locks_the_paper_only_stage(root, capsys):
    code, data = jcall(capsys, root, "code", "declare", "demo", "--source", "https://example.org/authors/code")
    assert code == 0
    code, out, err = call(capsys, "run", "p1", "--project", str(root))
    assert code == 2 and "can't record runs" in err and "has read the authors' code" in err
    code, out, err = call(capsys, "check", "p1", "--project", str(root))
    assert code == 2 and "can't record checks" in err
    assert call(capsys, "check", "p1", "--no-save", "--project", str(root))[0] in (0, 1)
    code, errs = lint_errors(capsys, root)
    assert code == 1 and any("in the paper-only stage, but this context has read the authors' code" in e for e in errs)
    code, data = freeze(capsys, root, "first-pass")
    assert code == 2 and "can't freeze its paper-only stage" in data["error"]
    code, data = jcall(capsys, root, "stage", "status", "demo")
    assert code == 1 and data["papers"][0]["paper_only_locked"] is True


def test_deleting_the_exposure_record_doesnt_unlock(root, capsys):
    assert jcall(capsys, root, "code", "declare", "demo", "--source", "https://example.org/authors/code")[0] == 0
    commit(root, "oops: read the code")
    (root / "papers/demo/stages/exposures.yaml").unlink()
    gitdir = Path(_git(root, "rev-parse", "--absolute-git-dir").strip())
    (gitdir / "pawtrace-exposures.jsonl").unlink()
    commit(root, "hide it")
    reasons = rp.exposure_reasons(Project.find(root), "demo")
    assert reasons and "history has an exposure record" in reasons[0]
    assert call(capsys, "run", "p1", "--project", str(root))[0] == 2


def test_deleting_current_yaml_doesnt_unlock(root, capsys):
    assert jcall(capsys, root, "code", "declare", "demo", "--source", "https://example.org/authors/code")[0] == 0
    (root / "papers/demo/stages/current.yaml").unlink()
    code, errs = lint_errors(capsys, root)
    assert code == 1 and any("current.yaml was deleted" in e for e in errs)
    assert call(capsys, "run", "p1", "--project", str(root))[0] == 2


def test_authors_code_entries_dont_belong_in_paper_only(root, capsys):
    edit_yaml(root, LEDGER, lambda o: o["entries"].append(
        {"id": "code.x", "item": "par.b", "type": "gap-fill", "value": 1, "source": "authors-code", "reason": "r", "status": "proposed"}))
    code, errs = lint_errors(capsys, root)
    assert any("source authors-code in the paper-only stage" in e for e in errs)
    commit(root)
    code, data = freeze(capsys, root, "first-pass")
    assert code == 2 and "authors-code" in data["error"]
    # nothing frozen yet: the paper may still start at code instead (paper-only deferred)
    code, data = jcall(capsys, root, "stage", "start", "demo", "--stage", "code", "--reason", "already uses the code")
    assert code == 0 and data["current"]["deferred"] == ["paper-only", "similar-work"] and data["current"]["history"][0]["stage"] == "paper-only"


def test_guard_checks_the_index_not_the_working_tree(code_stage, capsys):
    edit_yaml(code_stage, SPEC, lambda o: o["items"][1].update(status="stated"))
    _git(code_stage, "add", SPEC)                                                  # the index has the edit …
    edit_yaml(code_stage, SPEC, lambda o: o["items"][1].update(status="missing"))  # … the working tree is back to frozen
    assert lint_errors(capsys, code_stage) == (0, [])
    code, out, err = call(capsys, "guard", "--staged", "--project", str(code_stage))
    assert code == 1 and "item par.b is frozen" in err


def test_worktree_marker_locks_before_anything_is_committed(root, capsys):
    proj = Project.find(root)
    rp.record_exposure(proj, "demo", source="https://example.org/authors/code", commit=None, how="test")
    (root / "papers/demo/stages/exposures.yaml").unlink()   # never committed, file gone: the marker remains
    assert any("this worktree opened" in r for r in rp.exposure_reasons(proj, "demo"))


def test_actor_marker_follows_the_agent_to_a_clean_worktree(root, tmp_path, capsys, monkeypatch):
    assert freeze(capsys, root, "first-pass")[0] == 0
    clean = tmp_path / "clean-room"
    _git(root, "worktree", "add", "-q", "-b", "best-effort", str(clean))
    _git(root, "switch", "-q", "-c", "code-stage")
    assert jcall(capsys, root, "stage", "open", "demo", "--stage", "code", "--reason", "nothing to look up")[0] == 0
    monkeypatch.setenv("PAWTRACE_ACTOR", "agent-123")
    assert jcall(capsys, root, "code", "declare", "demo", "--source", "https://example.org/authors/code")[0] == 0
    # the code stage itself is fine
    assert lint_errors(capsys, root) == (0, [])
    # the same agent in the clean-room worktree is refused
    code, out, err = call(capsys, "run", "p1", "--project", str(clean))
    assert code == 2 and "actor agent-123 opened" in err
    # another agent there is not
    monkeypatch.setenv("PAWTRACE_ACTOR", "agent-456")
    assert call(capsys, "run", "p1", "--project", str(clean))[0] in (0, 1)


def test_guard_refuses_commits_into_a_locked_paper_only_stage(root, capsys):
    proj = Project.find(root)
    path = rp.install_hook(proj, "/nonexistent/python")
    assert "pawtrace guard --install" in path.read_text()
    # the recorded interpreter is gone: the hook still finds pawtrace through PAWTRACE_PYTHON
    import sys as _sys
    edit_yaml(root, SPEC, lambda o: o["paper"].update(title="Demo 2"))
    _git(root, "add", "-A")
    r = subprocess.run(["sh", str(path)], cwd=root, capture_output=True, text=True, env={**__import__("os").environ, "PAWTRACE_PYTHON": _sys.executable})
    assert r.returncode == 0, r.stderr
    r = subprocess.run(["sh", str(path)], cwd=root, capture_output=True, text=True,
                       env={"PATH": "/usr/bin:/bin", "HOME": str(root)})
    assert r.returncode == 1 and "can't find pawtrace" in r.stderr
    assert jcall(capsys, root, "code", "declare", "demo", "--source", "https://example.org/authors/code")[0] == 0
    edit_yaml(root, SPEC, lambda o: o["items"][0].update(text="from the code"))
    _git(root, "add", "-A")
    code, out, err = call(capsys, "guard", "--staged", "--project", str(root))
    assert code == 1 and "refusing" in err and "papers/demo/spec.yaml" in err


def test_guard_keeps_exposures_append_only(code_stage, capsys):
    assert jcall(capsys, code_stage, "code", "declare", "demo", "--source", "https://example.org/a")[0] == 0
    commit(code_stage, "exposure")
    edit_yaml(code_stage, "papers/demo/stages/exposures.yaml", lambda o: o["exposures"].clear())
    _git(code_stage, "add", "-A")
    code, out, err = call(capsys, "guard", "--staged", "--project", str(code_stage))
    assert code == 1 and "append-only" in err


# -- opening the authors' code ---------------------------------------------------------------


@pytest.fixture
def authors_repo(tmp_path):
    src = tmp_path / "authors"
    src.mkdir()
    (src / "model.py").write_text("B = 1\n")
    for args in (["init", "-q"], ["add", "-A"]):
        _git(src, *args)
    subprocess.run(["git", "-c", "user.name=A", "-c", "user.email=a@example.invalid", "-c", "commit.gpgsign=false",
                    "commit", "-q", "-m", "code"], cwd=src, check=True)
    return src


def test_code_open_is_refused_in_paper_only_and_when_off_limits(root, authors_repo, capsys):
    code, data = jcall(capsys, root, "code", "open", "demo", "--url", str(authors_repo))
    assert code == 2 and "paper-only stage on this branch" in data["error"]
    assert not (root / "papers/demo/stages/exposures.yaml").exists()
    edit_yaml(root, SPEC, lambda o: o["policy"]["authors_code"].update(use="off-limits"))
    code, data = jcall(capsys, root, "code", "open", "demo", "--url", str(authors_repo))
    assert code == 2 and "off-limits" in data["error"]


def test_code_open_in_the_code_stage_fetches_and_records(code_stage, authors_repo, tmp_path, capsys):
    code, data = jcall(capsys, code_stage, "code", "open", "demo", "--url", str(authors_repo))
    assert code == 0, data
    assert Path(data["path"]).is_relative_to(tmp_path / "code") and (Path(data["path"]) / "model.py").exists()
    (ex,) = yaml.safe_load((code_stage / "papers/demo/stages/exposures.yaml").read_text())["exposures"]
    assert ex["commit"] == _git(authors_repo, "rev-parse", "HEAD").strip() and ex["how"] == "pawtrace code open"
    assert ex["branch"] == "code-stage"
    assert lint_errors(capsys, code_stage) == (0, [])
    code, data = jcall(capsys, code_stage, "code", "open", "demo", "--url", str(authors_repo), "--dest", str(code_stage / "vendor"))
    assert code == 2 and "inside the project's repo" in data["error"]


# -- scores side by side ----------------------------------------------------------------------


def test_report_puts_every_stage_side_by_side(code_stage, capsys):
    # the code stage: the code gives b and the adopted config passes
    def code_fill(o):
        o["entries"].append({"id": "code.b", "item": "par.b", "type": "gap-fill", "value": 1, "source": "authors-code",
                             "reason": "the code sets b = 1", "status": "adopted", "stage": "code", "revises": ["gap.b"],
                             "contradicts_paper": "paper: silent; code: b = 1"})
    edit_yaml(code_stage, LEDGER, code_fill)
    edit_yaml(code_stage, SPEC, lambda o: o["policy"]["authors_code"].update(use="allowed"))
    commit(code_stage, "code stage entries")
    code, data = jcall(capsys, code_stage, "run", "p1", "--config", "adopted")
    assert code == 0  # runs/ is gitignored in this project: nothing to commit
    assert freeze(capsys, code_stage, "final")[0] == 0
    # the clean-room branch keeps going and freezes a best effort later
    _git(code_stage, "switch", "-q", "master") if "master" in _git(code_stage, "branch") else _git(code_stage, "switch", "-q", "main")
    code, data = jcall(capsys, code_stage, "stage", "report", "demo")
    assert code == 0
    heads = [f"{c['stage']}/{c['name']}" for c in data["columns"]]
    assert heads == ["paper-only/first-pass", "code/final", "paper-only/now"]
    assert [c["score"]["gates_passed"] for c in data["columns"]] == [0, 1, 0]
    ch = {c["of"]: c for c in data["changes"]}
    assert ch["code/final"]["against"] == "paper-only/first-pass"
    assert ch["code/final"]["revised"] == {"code.b": ["gap.b"]}
    assert ch["code/final"]["contradicts_paper"] == {"code.b": "paper: silent; code: b = 1"}
    assert ch["code/final"]["added_by_source"] == {"authors-code": 1}
    assert ch["code/final"]["panels_moved"] == {"demo/p1": [0, 1]}
    code, out, _ = call(capsys, "stage", "report", "demo", "--project", str(code_stage))
    assert "paper-only/first-pass 0/1 → code/final 1/1" in out
    assert "where the source disagrees with the paper" in out
