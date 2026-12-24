"""The overview (board.py), tasks (tasks.py) and their CLI and server routes. Uses the project from
``test_runs_cli`` (paper ``demo``, panel ``p1``: ``adopted`` passes, ``paper_only`` fails at seed 0)."""
from __future__ import annotations

import http.client
import json
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from pawtrace import board as bd
from pawtrace import runs as rn
from pawtrace import tasks as tk
from pawtrace.localweb import TOKEN_HEADER
from pawtrace.project import Project
from pawtrace.webui.server import UiConfig, UiServer, UiState
from test_replication import add_gap, add_gap_fill, commit, edit_yaml, freeze
from test_runs_cli import _git, jcall, make_project

SPEC, LEDGER, PANEL = "papers/demo/spec.yaml", "papers/demo/ledger.yaml", "papers/demo/panels/p1.yaml"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    for k, d in (("PAWTRACE_STATE_DIR", "state"), ("PAWTRACE_CODE_DIR", "code"), ("PAWTRACE_CACHE_DIR", "cache"), ("XDG_CONFIG_HOME", "cfg")):
        monkeypatch.setenv(k, str(tmp_path / d))
    monkeypatch.setenv("PAWTRACE_CLAIMANT", "Ada Example")
    monkeypatch.delenv("PAWTRACE_ACTOR", raising=False)


@pytest.fixture
def root(tmp_path, capsys):
    r = make_project(tmp_path)
    (r / ".gitignore").write_text("__pycache__/\n")  # runs are tracked, so other branches and tags hold them
    assert jcall(capsys, r, "run", "p1", "--config", "adopted")[0] == 0
    commit(r)
    return r


def board(root: Path, me: str | None = "Ada Example"):
    return bd.collect(Project.load(root / "pawtrace.yaml"), me)


def demo(root: Path):
    return board(root)["papers"]["demo"]


def tasks(root: Path, **want):
    return [t for t in demo(root)["tasks"] if all(t.get(k) == v for k, v in want.items())]


def branch(root: Path, name: str) -> None:
    _git(root, "switch", "-q", "-c", name)


# -- scores -----------------------------------------------------------------------------------


def test_an_unfrozen_score_is_live_and_a_freeze_is_frozen(root, capsys):
    c = demo(root)["cells"]["paper-only"]
    assert c["kind"] == "live" and c["score"]["passed"] == c["score"]["required"] > 0
    assert jcall(capsys, root, "stage", "start", "demo")[0] == 0
    commit(root)
    assert freeze(capsys, root, "first")[0] == 0
    c = demo(root)["cells"]["paper-only"]
    assert (c["kind"], c["name"], c["tag"]) == ("frozen", "first", "pawtrace/demo/paper-only/first")


def test_a_snapshot_without_its_tag_or_edited_since_is_not_frozen(root, capsys):
    jcall(capsys, root, "stage", "start", "demo")
    commit(root)
    freeze(capsys, root, "first")
    _git(root, "tag", "-d", "pawtrace/demo/paper-only/first")
    p = demo(root)
    assert p["cells"]["paper-only"]["kind"] == "live" and "no tag" in p["problems"][0]
    edit_yaml(root, "papers/demo/stages/paper-only--first.yaml", lambda o: o["score"].update(gates_passed=99))
    commit(root)
    _git(root, "tag", "-m", "x", "pawtrace/demo/paper-only/first")
    p = demo(root)
    assert p["cells"]["paper-only"]["kind"] != "frozen" and any("isn't what was frozen" in x for x in p["problems"])


def test_a_tag_set_by_hand_is_shown_but_not_as_frozen(root):
    _git(root, "tag", "-m", "x", "pawtrace/demo/paper-only/by-hand")
    c = demo(root)["cells"]["paper-only"]
    assert c["kind"] == "tagged" and c["score"]["passed"] == c["score"]["required"]


def test_a_paper_only_on_another_branch_shows_with_its_score(root):
    main = subprocess.run(["git", "-C", str(root), "branch", "--show-current"], capture_output=True, text=True).stdout.strip()
    branch(root, "feature/other")
    (root / "papers/other").mkdir()
    for d in ("papers", "runs"):
        subprocess.run(["cp", "-r", f"{root}/{d}/demo/.", f"{root}/{d}/other"], check=True)
    for f in (root / "runs/other").rglob("*.json"):
        f.write_text(f.read_text().replace('"demo/', '"other/'))
    _git(root, "add", "-A", "-f")
    _git(root, "commit", "-q", "-m", "other")
    _git(root, "switch", "-q", main)
    p = board(root)["papers"]["other"]
    assert p["branch"] == "feature/other" and p["cells"]["paper-only"]["kind"] == "live"
    assert not (root / "papers/other").exists()


def snap(stage, name, base=None, passed=1):
    return {"stage": stage, "name": name, "base": base, "score": {"gates_passed": passed, "gates_required": 9}}


def test_which_snapshot_counts():
    """The furthest stage's newest and what it builds on; never the best score."""
    a, b, c = snap("paper-only", "a", passed=9), snap("paper-only", "b"), snap("paper-only", "c")
    assert bd.counted([a, b])["paper-only"] is b
    code = snap("code", "x", base="paper-only/b")
    assert bd.counted([a, b, c, code]) == {"paper-only": b, "code": code}
    late = snap("similar-work", "s")
    assert bd.counted([a, b, late, code])["similar-work"] is late
    assert bd.counted([]) == {}


# -- verdicts --------------------------------------------------------------------------------


def test_a_saved_verdict_that_no_longer_holds_is_named(root):
    assert demo(root)["verdicts"] == []
    f = next((root / "runs/demo/p1").glob("*.json"))
    rec = json.loads(f.read_text())
    rep = rec["checks"][-1]["report"]
    rep["n_passed"], rep["pass"] = 0, False
    for g in rep["gates"].values():
        g["pass"] = False
    before = json.dumps(rec, indent=1) + "\n"
    f.with_suffix(".tmp").write_text(before)
    f.with_suffix(".tmp").replace(f)
    v = demo(root)["verdicts"]
    assert v[0]["changed"] and v[0]["saved"][0] == 0 and v[0]["now"][0] == v[0]["now"][1]
    assert tasks(root, auto="recheck")[0]["n"] == 1
    assert f.read_text() == before  # nothing is written


# -- computed tasks ----------------------------------------------------------------------------


def test_computed_tasks_come_and_go_with_the_records(root, capsys):
    edit_yaml(root, SPEC, add_gap)
    assert [t["text"] for t in tasks(root, auto="gaps")] == ["1 gap to fill"]
    code, out = jcall(capsys, root, "task", "take", "demo/gaps")
    assert code == 0 and tasks(root, auto="gaps")[0]["who"] == "you"
    assert "text" not in yaml.safe_load((root / "papers/demo/tasks/auto-gaps.yaml").read_text())
    assert jcall(capsys, root, "task", "done", "demo/gaps")[0] == 1  # only the records can
    edit_yaml(root, LEDGER, add_gap_fill)
    assert tasks(root, auto="gaps") == []


def test_a_gap_filled_on_another_branch_is_not_still_open(root):
    edit_yaml(root, SPEC, add_gap)
    commit(root)
    branch(root, "fill")
    edit_yaml(root, LEDGER, add_gap_fill)
    commit(root)
    _git(root, "switch", "-q", "-")
    assert tasks(root, auto="gaps") == []


# -- tasks ----------------------------------------------------------------------------------------


def add(capsys, root, text, *extra):
    code, out = jcall(capsys, root, "task", "add", "demo", text, *extra)
    assert code == 0, out
    return out["task"]


def test_task_cli_round_trip(root, capsys, monkeypatch):
    t = add(capsys, root, "ask for the dataset", "--blocks", "the freeze", "--link", "https://example.org/issues/1")
    assert t["owner"] is None and t["by"] == "Ada Example" and t["link"]
    ref = f"demo/{t['id']}"
    assert jcall(capsys, root, "task", "take", ref, "--agent", "helper")[1]["task"]["owner"] == "Ada Example"
    listed = jcall(capsys, root, "task", "list", "--mine")[1]["tasks"]
    assert [x["id"] for x in listed] == [t["id"]] and listed[0]["history"][-1]["agent"] == "helper"
    monkeypatch.setenv("PAWTRACE_CLAIMANT", "Bo Sample")
    for action in ("take", "release", "done"):
        code, out = jcall(capsys, root, "task", action, ref)
        assert code == 1 and "Ada Example's" in out["error"], action
    assert jcall(capsys, root, "task", "edit", ref, "--text", "mine now")[0] == 1
    monkeypatch.setenv("PAWTRACE_CLAIMANT", "ada  example")  # the same name, typed differently
    assert jcall(capsys, root, "task", "release", ref)[0] == 0
    assert [x["id"] for x in jcall(capsys, root, "task", "list", "--unassigned")[1]["tasks"]] == [t["id"]]
    assert jcall(capsys, root, "task", "take", ref)[0] == jcall(capsys, root, "task", "done", t["id"])[0] == 0
    assert jcall(capsys, root, "task", "list")[1]["tasks"] == []
    assert jcall(capsys, root, "task", "list", "--all")[1]["tasks"][0]["status"] == "done"
    assert jcall(capsys, root, "task", "add", "nope", "x")[0] == 1


def test_nobody_hands_a_task_to_someone_else(root, capsys):
    for bad in (["task", "assign", "demo/x", "Bo"], ["task", "add", "demo", "x", "--owner", "Bo"]):
        with pytest.raises(SystemExit):
            jcall(capsys, root, *bad)


def test_a_quiet_owners_task_can_be_released(root, capsys, monkeypatch):
    t = add(capsys, root, "a line")
    jcall(capsys, root, "task", "take", t["id"])
    monkeypatch.setenv("PAWTRACE_CLAIMANT", "Bo Sample")
    edit_yaml(root, f"papers/demo/tasks/{t['id']}.yaml", lambda o: o.update(updated="2026-01-01T00:00:00+00:00"))
    assert tasks(root, id=t["id"])[0]["quiet"]
    assert jcall(capsys, root, "task", "take", t["id"])[0] == 1  # released first, so the history says so
    assert jcall(capsys, root, "task", "release", t["id"])[0] == 0
    assert jcall(capsys, root, "task", "take", t["id"])[1]["task"]["owner"] == "Bo Sample"
    again = jcall(capsys, root, "task", "take", t["id"])
    assert again[0] == 0 and again[1]["task"]["rev"] == 5 and not tasks(root, id=t["id"])[0]["quiet"]


def test_authors_and_jobs_are_not_owners(root, capsys):
    t = add(capsys, root, "answer our questions", "--waits-on", "Authors")
    assert tasks(root, id=t["id"])[0]["who"] == "authors"
    assert jcall(capsys, root, "task", "take", t["id"])[0] == 1
    assert jcall(capsys, root, "task", "done", t["id"])[0] == 0


@pytest.mark.parametrize("raw", ["you", "Me", "", "authors", "job", "nobody", "a\nb\x00"])
def test_names_that_are_not_names(raw):
    with pytest.raises(tk.TaskError):
        tk.person(raw)


@pytest.mark.parametrize("raw,ok", [("https://example.org/a?b=1", True), ("http://example.org", False), ("javascript:alert(1)", False),
                                    ("https://a@example.org", False), ("https://", False), ('https://x.org/"><script>', False), ("https://x.org:bad/", False)])
def test_only_plain_https_links(raw, ok):
    assert (tk.https(raw) == raw) is ok


def test_who_a_task_waits_on():
    rows = [{"owner": "Ada Example"}, {"owner": "Bo"}, {}, {"waits_on": "job"}, {"waits_on": "authors"}]
    assert [tk.party(t, "ada example") for t in rows] == ["you", "other", "open", "job", "authors"]
    assert tk.party({"owner": "Ada"}, None) == "other"


def test_changes_at_once_all_land(root, capsys):
    t = add(capsys, root, "one line")
    proj = Project.load(root / "pawtrace.yaml")

    def change(i):
        return bd.edit(proj, "demo", t["id"], "edit", by=f"p{i}", **{"detail" if i % 2 else "blocks": f"d{i}"})

    with ThreadPoolExecutor(6) as pool:
        list(pool.map(change, range(6)))
    now = tasks(root, id=t["id"])[0]
    assert now["rev"] == 7 and len(now["history"]) == 6
    with pytest.raises(tk.TaskError, match="changed since"):
        bd.edit(proj, "demo", t["id"], "edit", by="late", rev=1, text="lost")


def test_adds_on_two_branches_merge_cleanly_and_show_before_they_do(root, capsys):
    main = subprocess.run(["git", "-C", str(root), "branch", "--show-current"], capture_output=True, text=True).stdout.strip()
    branch(root, "theirs")
    add(capsys, root, "their line")
    commit(root)
    _git(root, "switch", "-q", main)
    add(capsys, root, "our line")
    commit(root)
    assert {t["text"] for t in tasks(root)} == {"their line", "our line"}
    _git(root, "merge", "-q", "--no-edit", "theirs")
    assert {t["text"] for t in tasks(root)} == {"their line", "our line"}


def test_the_newest_copy_of_a_task_wins_across_branches(root, capsys):
    main = subprocess.run(["git", "-C", str(root), "branch", "--show-current"], capture_output=True, text=True).stdout.strip()
    t = add(capsys, root, "a line")
    commit(root)
    branch(root, "work")
    jcall(capsys, root, "task", "done", t["id"])
    commit(root)
    _git(root, "switch", "-q", main)
    assert yaml.safe_load((root / f"papers/demo/tasks/{t['id']}.yaml").read_text())["status"] == "open"
    assert tasks(root, id=t["id"])[0]["status"] == "done"
    jcall(capsys, root, "task", "reopen", f"demo/{t['id']}")
    assert tasks(root, id=t["id"])[0]["status"] == "open"


def test_changed_apart_names_the_other_copy():
    a = {"t": {"id": "t", "rev": 2, "updated": "2026-01-02", "text": "x", "owner": "Ada"}}
    b = {"t": {"id": "t", "rev": 2, "updated": "2026-01-01", "text": "x", "owner": "Bo"}}
    got = tk.newest([("m", a), ("w", b), ("n", a)])["t"]
    assert got["owner"] == "Ada" and [(x["branch"], x["owner"]) for x in got["also"]] == [("w", "Bo")]


def test_a_task_file_with_a_merge_conflict_shows(root):
    d = root / "papers/demo/tasks"
    d.mkdir()
    (d / "x-1.yaml").write_text("id: x-1\n<<<<<<< HEAD\ntext: a\n=======\ntext: b\n>>>>>>> other\n")
    t = tasks(root, id="x-1")[0]
    assert t["broken"] and "merge conflict" in t["text"]


def test_a_task_older_than_the_records_is_flagged(root, capsys, monkeypatch):
    t = add(capsys, root, "a line")
    commit(root)
    assert "maybe_old" not in tasks(root, id=t["id"])[0]
    monkeypatch.setenv("GIT_AUTHOR_DATE", f"@{int(time.time()) + 3600} +0000")
    (root / "papers/demo/notes.md").write_text("only a note\n")
    commit(root, "a note")
    assert "maybe_old" not in tasks(root, id=t["id"])[0]
    edit_yaml(root, SPEC, add_gap)
    commit(root, "new item")
    assert tasks(root, id=t["id"])[0]["maybe_old"]["subject"] == "new item"


def test_a_task_waiting_on_an_open_one_is_not_up_for_grabs(root, capsys):
    one = add(capsys, root, "first this")
    two = add(capsys, root, "then this", "--waits-on", one["id"])
    who = lambda: {t["id"]: t["who"] for t in tasks(root)}
    assert who() == {one["id"]: "open", two["id"]: "later"}
    assert len(jcall(capsys, root, "task", "list", "--unassigned")[1]["tasks"]) == 2  # still nobody's
    jcall(capsys, root, "task", "edit", one["id"], "--waits-on", two["id"])
    assert set(who().values()) == {"open"}  # each waits on the other: neither may vanish
    jcall(capsys, root, "task", "done", one["id"])
    assert who()[two["id"]] == "open"


def test_what_a_row_shows_first():
    def t(i, **k):
        return {"id": i, "status": "open", "owner": None, "at": i, **k}

    order = [t("a", waits_on="d"), t("b", waits_on="job"), t("c", auto="gaps"), t("d"), t("e", blocks="the freeze"), t("f", status="done")]
    assert [x["id"] for x in tk.rank(order)] == ["e", "d", "c", "b", "a", "f"]


def test_anyone_reopens_a_finished_task_and_it_starts_open(root, capsys, monkeypatch):
    t = add(capsys, root, "a line")
    jcall(capsys, root, "task", "take", t["id"])
    monkeypatch.setenv("PAWTRACE_CLAIMANT", "Bo Sample")
    assert jcall(capsys, root, "task", "reopen", t["id"])[0] == 1  # not done: this would take it from its owner
    monkeypatch.setenv("PAWTRACE_CLAIMANT", "Ada Example")
    jcall(capsys, root, "task", "done", t["id"])
    monkeypatch.setenv("PAWTRACE_CLAIMANT", "Bo Sample")
    out = jcall(capsys, root, "task", "reopen", t["id"])[1]["task"]
    assert out["status"] == "open" and out["owner"] is None


def test_a_run_in_another_worktree_changes_the_stamp(root, tmp_path):
    _git(root, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"))
    proj = Project.load(root / "pawtrace.yaml")
    before = bd.stamp(proj)
    assert bd.stamp(proj) == before
    (tmp_path / "side/runs/demo/p1/new.json").write_text("{}")
    assert bd.stamp(proj) != before


def test_runs_kept_outside_the_repo(root, tmp_path):
    (root / "runs").rename(tmp_path / "elsewhere")
    with (root / "pawtrace.yaml").open("a") as fh:
        fh.write(f"\npaths: {{runs: {tmp_path / 'elsewhere'}}}\n")
    assert demo(root)["cells"]["paper-only"]["kind"] == "live"


def test_a_throwaway_copy_leaves_nothing_kept(root, monkeypatch):
    monkeypatch.setattr(rn, "HEADERS_ON_DISK", 1)
    _git(root, "tag", "-m", "x", "pawtrace/demo/paper-only/by-hand")
    assert demo(root)["cells"]["paper-only"]["kind"] == "tagged"
    assert not [d for d in rn._HEADERS if "pawtrace-board-" in str(d)]
    assert len(list((rn.cache_dir() / "headers").glob("*.json"))) <= 1


def test_a_blind_pass_sees_nothing_from_other_branches(root, capsys, monkeypatch):
    t = add(capsys, root, "a line")
    commit(root)
    branch(root, "later")
    monkeypatch.setenv("GIT_AUTHOR_DATE", f"@{int(time.time()) + 3600} +0000")
    edit_yaml(root, SPEC, add_gap)
    commit(root, "what the code says")
    add(capsys, root, "their task")
    commit(root)
    _git(root, "switch", "-q", "-")
    monkeypatch.setattr(bd, "_blind", lambda *_: False)
    assert "what the code says" in json.dumps(board(root))
    monkeypatch.setattr(bd, "_blind", lambda *_: True)
    bd._BOARDS.data.clear()
    seen = json.dumps(board(root))
    assert "what the code says" not in seen and "their task" not in seen and t["id"] in seen


def test_changing_a_task_scores_nothing(root, capsys, monkeypatch):
    """Agents run these all the time: a write reads task files, and the records of one paper for a computed task."""
    other = root / "papers/other"
    other.mkdir()
    (other / "spec.yaml").write_text("paper: {id: other, title: x}\n")
    edit_yaml(root, SPEC, add_gap)
    commit(root)

    def no(*_a, **_k):
        raise AssertionError("this builds the overview")

    for mod, name in ((bd, "_score"), (bd, "_cells"), (bd, "_collect"), (bd, "collect"), (bd, "changes"), (bd, "judge_again"), (bd.rp, "score"), (bd.vs, "look")):
        monkeypatch.setattr(mod, name, no)
    seen = []
    real = bd._facts
    monkeypatch.setattr(bd, "_facts", lambda p, paper, kinds=(): (seen.append((paper, *kinds)), real(p, paper, kinds))[1])
    t = add(capsys, root, "a line")
    for action, extra in (("take", ()), ("edit", ("--detail", "more")), ("release", ()), ("done", ()), ("reopen", ())):
        for ref in (f"demo/{t['id']}", t["id"], t["id"][:-1]):
            code, out = jcall(capsys, root, "task", action, ref, *extra)
            # reopening an open task is refused, but it was found
            assert code == 0 or "isn't done" in out["error"], (action, ref, out)
    assert seen == []
    assert jcall(capsys, root, "task", "take", "demo/gaps")[0] == jcall(capsys, root, "task", "release", "demo/gaps")[0] == 0
    assert set(seen) == {("demo", "gaps")}


def test_a_list_scores_nothing_and_says_what_the_overview_says(root, capsys, monkeypatch):
    edit_yaml(root, SPEC, add_gap)
    add(capsys, root, "a line")
    want = [t for p in board(root)["papers"].values() for t in p["tasks"]]
    monkeypatch.setattr(bd, "_score", lambda *_: 1 / 0)
    monkeypatch.setattr(bd, "_cells", lambda *_: 1 / 0)
    assert len(want) == 2 and jcall(capsys, root, "task", "list", "--all")[1]["tasks"] == want
    assert jcall(capsys, root, "task", "list", "--paper", "demo", "--all")[1]["tasks"] == want
    assert jcall(capsys, root, "task", "list", "--paper", "nope")[0] == 1


def test_more_branches_mean_no_more_git_processes(root, capsys, monkeypatch):
    def cost(*argv):
        for c in (bd._COMMITS, bd._BLOBS, bd._LOGS, bd._PAPERS, bd._PLACES):
            c.data.clear()
        n = []
        real = subprocess.Popen.__init__
        with monkeypatch.context() as m:
            m.setattr(subprocess.Popen, "__init__", lambda self, args, *a, **k: (n.append(args), real(self, args, *a, **k))[1])
            assert jcall(capsys, root, "task", *argv)[0] == 0
        return len(n)

    t = add(capsys, root, "a line")
    commit(root)
    branch(root, "first")
    (root / "papers/demo/x.txt").write_text("x")
    commit(root)
    few = cost("take", t["id"]), cost("list")
    for i in range(6):
        branch(root, f"b{i}")
        (root / f"papers/demo/x{i}.txt").write_text(str(i))
        commit(root)
    assert cost("take", t["id"]) <= few[0] and cost("list") <= few[1]


def test_a_task_that_lives_on_another_branch_can_be_changed(root, capsys):
    branch(root, "side")
    t = add(capsys, root, "their line")
    commit(root)
    _git(root, "switch", "-q", "-")
    assert not (root / "papers/demo/tasks").exists()
    assert jcall(capsys, root, "task", "take", t["id"][:-2])[1]["task"]["rev"] == 2
    assert tasks(root, id=t["id"])[0]["owner"] == "Ada Example"


def test_a_broken_spec_refuses_a_computed_task_and_nothing_else(root, capsys):
    t = add(capsys, root, "a line")
    for bad in ("paper: [", "- just\n- a list\n", "items:\n- {status: missing}\n"):
        (root / SPEC).write_text(bad)
        code, out = jcall(capsys, root, "task", "take", "demo/gaps")
        assert code == 1 and out["result"] == "refused" and "can't be read" in out["error"]
        assert jcall(capsys, root, "task", "take", t["id"])[0] == 0
        assert [x["id"] for x in jcall(capsys, root, "task", "list", "--paper", "")[1]["tasks"]] == [t["id"]]


def test_a_full_cache_loses_nothing(root, monkeypatch):
    for i in range(6):
        branch(root, f"b{i}")
        (root / "papers/demo/x.txt").write_text(str(i))
        commit(root)
    repo = bd.open_repo(Project.load(root / "pawtrace.yaml"))
    commits = [r.commit for r in repo.refs]
    monkeypatch.setattr(bd, "_COMMITS", bd._Cache(3))
    repo.trees(commits[:3])
    assert set(repo.trees(commits)) == set(commits) and all("demo" in t for t in repo.trees(commits).values())


def test_a_name_from_a_request_never_leaves_the_papers_folder(root, tmp_path):
    out = root / "elsewhere/tasks"
    out.mkdir(parents=True)
    (out / "x-1.yaml").write_text("text: not a task of a paper\n")
    proj = Project.load(root / "pawtrace.yaml")
    for name in ("../elsewhere", "demo/../../elsewhere", "", ".", "..", "demo\nHEAD:papers", str(root / "elsewhere")):
        with pytest.raises(tk.TaskError):
            bd.edit(proj, name, "x-1", "take", by="Bo")
        with pytest.raises(tk.TaskError):
            tk.add(proj, name, "x", by="Bo", known=lambda: bd.known_papers(proj))
    assert "owner" not in (out / "x-1.yaml").read_text()


# -- done recently ----------------------------------------------------------------------------------------


def did(root):
    return [(r["paper"], r["who"], r["agent"], sorted((d["verb"], d["what"]) for d in r["done"])) for r in board(root)["recent"]]


def test_nothing_done_yet(root, capsys):
    assert board(root)["recent"] == []
    t = add(capsys, root, "a line")
    jcall(capsys, root, "task", "edit", t["id"], "--detail", "more")
    assert board(root)["recent"] == []  # written and edited isn't done


def test_tasks_taken_and_finished(root, capsys):
    a, b = add(capsys, root, "one"), add(capsys, root, "two")
    jcall(capsys, root, "task", "take", a["id"], "--agent", "helper")
    assert did(root) == [("demo", "Ada Example", "helper", [("took", "one")])]
    jcall(capsys, root, "task", "release", a["id"])
    assert did(root) == []  # nobody has it any more
    for t in (a, b):
        jcall(capsys, root, "task", "take", t["id"])
        jcall(capsys, root, "task", "done", t["id"])
    assert did(root) == [("demo", "Ada Example", None, [("finished", "one"), ("finished", "two")])]
    jcall(capsys, root, "task", "reopen", b["id"])
    assert did(root) == [("demo", "Ada Example", None, [("finished", "one")])]


def test_a_long_pause_or_another_person_is_another_line():
    e = lambda h, who: {"at": f"2026-01-01T{h}:00+00:00", "paper": "p", "who": who, "verb": "finished", "what": h}
    got = bd._together([e("10:00", "Ada"), e("10:50", "Ada"), e("11:40", "Ada"), e("13:00", "Ada"), e("10:20", "Bo"), e("10:20", "Bo")])
    assert [(x["who"], len(x["done"])) for x in got] == [("Ada", 1), ("Ada", 3), ("Bo", 1)]


def test_a_freeze_says_what_the_score_was(root, capsys, monkeypatch):
    jcall(capsys, root, "stage", "start", "demo")
    commit(root)
    freeze(capsys, root, "zeta")
    monkeypatch.setattr(bd, "TOGETHER", 0)
    monkeypatch.setenv("PAWTRACE_ACTOR", "helper-1")
    _git(root, "config", "user.name", "Bo Sample")
    freeze(capsys, root, "alpha")  # its tag holds the first one too, and sorts before it
    new, old = board(root)["recent"]
    assert (new["who"], new["agent"], old["who"], old["agent"]) == ("Bo Sample", "helper-1", "Test Runner", None)
    assert "was" not in new["done"][0] and new["done"][0]["score"]["passed"] > 0  # the same score didn't move
    one, two = ({"stage": "code", "name": n, "frozen_at": f"2026-01-0{i}T00:00:00+00:00", "_tag": n,
                 "score": {"gates_passed": g, "gates_required": 9, "panels_run": 1}} for n, i, g in (("a", 1, 3), ("b", 2, 5)))
    a, b = bd._freeze_events([two, one], {})
    assert "was" not in {k for k, v in a.items() if v} and (b["was"]["passed"], b["score"]["passed"]) == (3, 5)


def test_traced_and_checked_figures(root):
    d = root / "papers/demo/digitization"
    d.mkdir()
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    trace = lambda by, **review: json.dumps({"series": {}, "meta": {"digitization": {"by": by, "name": "Ada Example", "date": now}, **review}})
    (d / "fig1.json").write_text(trace("human"))
    (d / "fig2.json").write_text(trace("agent"))
    (d / "bad.json").write_text("{")
    (d / "odd.json").write_text('{"meta": {"digitization": 3, "review": []}}')
    assert did(root) == [("demo", "Ada Example", None, [("traced", "fig1")])]
    (d / "fig2.json").write_text(trace("agent", review={"reviewed_by": "human", "name": "Bo", "date": now, "complete": True}))
    assert ("demo", "Bo", None, [("checked", "fig2")]) in did(root)
    # a check saved half-way isn't a trace, and one that's done isn't both
    half = {"reviewed_by": "human", "name": "Bo", "date": now}
    (d / "fig3.json").write_text(trace("human", review={**half, "complete": False}))
    (d / "fig4.json").write_text(trace("human", review=half))
    assert sorted(x for r in did(root) for x in r[3]) == [("checked", "fig2"), ("checked", "fig4"), ("traced", "fig1")]
    (d / "fig3.json").unlink()
    (d / "fig4.json").unlink()
    commit(root)
    (d / "fig1.json").write_text(trace("human").replace(now, "2020-01-01T00:00:00+00:00"))  # another copy, another date
    assert [x for r in did(root) for x in r[3]].count(("traced", "fig1")) == 1
    _git(root, "checkout", "-q", "--", ".")
    # on a branch that isn't checked out, too, and once however many branches hold it
    _git(root, "branch", "traces")
    _git(root, "reset", "-q", "--hard", "HEAD~1")
    assert not d.exists() and {x[3][0] for x in did(root)} == {("traced", "fig1"), ("checked", "fig2")}


# -- contact cards ---------------------------------------------------------------------------------------


def test_a_person_writes_their_own_card(root, capsys, monkeypatch):
    code, out = jcall(capsys, root, "people", "set", "--github", "@ada-example", "--discord", "ada_e", "--link", "Site=https://example.org")
    assert code == 0 and out["card"]["github_url"] == "https://github.com/ada-example" and out["card"]["discord_url"] is None
    code, out = jcall(capsys, root, "people", "set", "--discord-id", "123456789012345678", "--discord", "")
    assert out["card"]["github"] == "ada-example" and out["card"]["discord"] is None
    assert out["card"]["discord_url"] == "https://discord.com/users/123456789012345678"
    assert [c["name"] for c in board(root)["people"]] == ["Ada Example"]
    (root / "people/broken.yaml").write_text("name: [")
    assert jcall(capsys, root, "people", "set", "--discord", "ada_e")[0] == 0
    monkeypatch.setenv("PAWTRACE_CLAIMANT", "Ada-Example")  # another person whose file would have the same name
    assert jcall(capsys, root, "people", "set", "--github", "x")[0] == 2


def test_cards_only_carry_what_is_safe(root):
    d = root / "people"
    d.mkdir()
    (d / "x.yaml").write_text("""
name: <b>Bo</b>
github: ../evil
discord_id: "12; x"
email: bo@example.org
links: [{label: a, url: "javascript:alert(1)"}, {label: b, url: "http://example.org"}, {label: ok, url: "https://example.org"}, 3]
""")
    (d / "broken.yaml").write_text("name: [")
    b = board(root)
    (c,) = b["people"]
    assert c["github"] is c["github_url"] is c["discord_url"] is None and c["links"] == [{"label": "ok", "url": "https://example.org"}]
    assert "email" not in c and "bo@example.org" not in json.dumps(b) and len(b["problems"]) == 6


# -- grouping -----------------------------------------------------------------------------------------


def test_a_project_without_any_of_this_lists_its_papers(root):
    b = board(root)
    assert b["title"] == "proj"
    assert [g["papers"] for g in b["groups"]] == [["demo"]] and b["by"] is None and not b["problems"]


def test_a_project_outside_git_works(root):
    subprocess.run(["rm", "-rf", str(root / ".git")], check=True)
    b = board(root)
    assert b["papers"]["demo"]["cells"]["paper-only"]["kind"] == "live" and "shared" not in b["papers"]["demo"]["tasks"]


def test_grouping_comes_from_the_config(root):
    for p in ("rig", "part", "extra"):
        (root / f"papers/{p}").mkdir()
        (root / f"papers/{p}/spec.yaml").write_text(f"paper: {{id: {p}, title: {p}}}\n")
    with (root / "pawtrace.yaml").open("a") as fh:
        fh.write("""
title: lab/thing/
overview:
  by: rig
  fold: [part]
  papers:
    rig: {name: Rig 1, role: rig}
    demo: {name: Demo, runs_on: rig, confirmed: false, marks: {code: done, authors: 9/9}}
    part: {role: part, runs_on: [rig, demo]}
    gone: {name: Gone}
""")
    b = board(root)
    assert b["title"] == "lab/thing/" and b["by"] == "rig"
    assert [(g["name"], g["paper"], g["papers"]) for g in b["groups"]] == [("Rig 1", "rig", ["demo"]), ("", None, ["extra"])]
    assert b["folded"] == [{"role": "part", "papers": ["part"]}]
    d = b["papers"]["demo"]
    assert not d["confirmed"] and d["cells"]["code"]["word"] == "done" and d["cells"]["authors"] is None
    assert len(b["problems"]) == 3 and "runs_on" not in d  # a number as a mark, two hosts, a paper that isn't there


def test_overview_cli(root, capsys):
    from test_runs_cli import call

    assert jcall(capsys, root, "overview")[1]["papers"]["demo"]["cells"]
    code, out = call(capsys, "overview", "--project", str(root))[:2]
    assert code == 0 and "demo" in out and "~" in out


# -- the kept headers ------------------------------------------------------------------------------------


def test_headers_are_kept_on_disk_and_follow_changes(root, monkeypatch):
    monkeypatch.setattr(rn, "HEADERS_ON_DISK", 1)
    store = rn.RunStore(root / "runs")
    first = store.headers("demo/p1")
    rn._HEADERS.clear()
    reads = []
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (reads.append(self), real(self, *a, **k))[1])
    assert store.headers("demo/p1") == first
    assert not [p for p in reads if "runs" in p.parts and p.parent.name == "p1"]
    rec = store.list("demo/p1")[0]
    rec["note"] = "x"
    store.save(rec)
    rn._HEADERS.clear()
    assert store.headers("demo/p1")[0]["note"] == "x"
    assert store.lazy("demo/p1")[0]["data"] == rec["data"]


# -- the server -----------------------------------------------------------------------------------------


@pytest.fixture
def serve(root, tmp_path):
    made = []

    def start(**kw):
        cfg = {"project": root, "by": "Ada Example", "write_checkout": True, "state_dir": tmp_path / "ui", **kw}
        srv = UiServer(UiState(UiConfig(**cfg)))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        made.append(srv)
        return srv

    yield start
    for s in made:
        s.shutdown()
        s.server_close()


def ask(srv, path, body=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=30)
    try:
        c.request("POST" if body is not None else "GET", path, json.dumps(body) if body is not None else None,
                  {TOKEN_HEADER: srv.token, "Content-Type": "application/json"})
        r = c.getresponse()
        return r.status, json.loads(r.read())
    finally:
        c.close()


def test_tasks_over_the_api(serve, root):
    srv = serve()
    code, t = ask(srv, "/api/task", {"action": "add", "paper": "demo", "text": "a line"})
    assert code == 200 and t["by"] == "Ada Example"
    code, t2 = ask(srv, "/api/task", {"action": "take", "paper": "demo", "id": t["id"], "rev": 1})
    assert code == 200 and t2["owner"] == "Ada Example"
    code, err = ask(srv, "/api/task", {"action": "done", "paper": "demo", "id": t["id"], "rev": 1})
    assert code == 409 and "changed since" in err["error"]
    b = ask(srv, "/api/overview")[1]
    assert b["can_write"] and b["papers"]["demo"]["tasks"][0]["who"] == "you"
    for bad in ({"action": "add", "paper": "../x", "text": "a"}, {"action": "take", "paper": "demo", "id": "../../x", "rev": 1},
                {"action": "nope", "paper": "demo", "id": t["id"], "rev": 2}, {"action": "take", "paper": "../x", "id": t["id"], "rev": 1}):
        assert ask(srv, "/api/task", bad)[0] in (400, 409), bad


def test_tasks_need_a_name_and_a_writable_project(serve):
    add_one = {"action": "add", "paper": "demo", "text": "a line"}
    assert ask(serve(by=None), "/api/task", add_one)[0] == 409
    assert ask(serve(read_only=True), "/api/task", add_one)[0] == 403


def test_a_change_on_another_branch_reaches_open_pages(serve, root, capsys):
    srv = serve()
    q = srv.state.hub.subscribe()
    time.sleep(0.5)
    with (root / ".git/refs/heads/elsewhere").open("w") as fh:
        fh.write(subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True).stdout)
    event, data = q.get(timeout=8)
    assert event == "change" and data["tree"] is False
