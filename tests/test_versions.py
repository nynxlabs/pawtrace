"""Where a copy stands against the shared repo (versions.py), and what the overview marks as not shared yet.
Every remote here is a folder on disk."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from pawtrace import versions as vs
from pawtrace.project import Project
from test_board import _isolated, add, demo, root, tasks  # noqa: F401 - fixtures
from test_replication import commit
from test_runs_cli import _git, jcall


def clone(src: Path, dst: Path) -> Path:
    subprocess.run(["git", "clone", "-q", str(src), str(dst)], check=True, capture_output=True)
    for k, v in (("user.name", "T"), ("user.email", "t@example.invalid"), ("commit.gpgsign", "false")):
        _git(dst, "config", k, v)
    return dst


def note(repo: Path, name: str) -> None:
    (repo / name).write_text(name)
    commit(repo, name)


@pytest.fixture
def shared(root, tmp_path):  # noqa: F811
    _git(root, "branch", "-M", "main")
    subprocess.run(["git", "clone", "-q", "--bare", str(root), str(tmp_path / "shared.git")], check=True, capture_output=True)
    return tmp_path / "shared.git"


@pytest.fixture
def mine(shared, tmp_path):
    return clone(shared, tmp_path / "mine")


def ahead_of_us(shared: Path, tmp_path: Path, n: int = 1) -> None:
    other = clone(shared, tmp_path / f"other{n}")
    for i in range(n):
        note(other, f"theirs{n}-{i}")
    _git(other, "push", "-q", "origin", "main")


def test_current_ahead_behind_and_both(mine, shared, tmp_path):
    assert vs.compare(mine)["state"] == "current" and not vs.compare(mine)["clear"]
    note(mine, "ours")
    assert vs.compare(mine)["state"] == "ahead"
    ahead_of_us(shared, tmp_path)
    assert vs.compare(mine)["state"] == "ahead"  # nothing is fetched by looking
    _git(mine, "fetch", "-q")
    c = vs.compare(mine)
    assert (c["state"], c["ahead"], c["behind"], c["clear"]) == ("diverged", 1, 1, True)
    assert c["command"] == f"git -C {mine} merge origin/main" and c["fetched_at"]
    _git(mine, "reset", "-q", "--hard", "HEAD~1")
    assert vs.compare(mine)["command"].endswith("merge --ff-only origin/main")


def test_a_feature_branch_is_normal_until_it_is_far_behind(mine, shared, tmp_path):
    _git(mine, "switch", "-q", "-c", "feature/x")
    (mine / "draft").write_text("x")
    ahead_of_us(shared, tmp_path, 3)
    _git(mine, "fetch", "-q")
    c = vs.compare(mine)
    assert c["behind"] == 3 and c["changes"] == 1 and not c["clear"]
    ahead_of_us(shared, tmp_path, vs.FAR)
    _git(mine, "fetch", "-q")
    assert vs.compare(mine)["clear"]


def test_a_copy_with_no_history_in_common(mine):
    _git(mine, "switch", "-q", "--orphan", "alone")
    note(mine, "alone")
    c = vs.compare(mine)
    assert c["state"] == "unrelated" and c["clear"] and "origin/main" in c["command"]


def test_a_fork_is_compared_with_the_shared_repo(mine, shared, tmp_path):
    fork = tmp_path / "fork.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(shared), str(fork)], check=True, capture_output=True)
    ahead_of_us(shared, tmp_path)
    c = clone(fork, tmp_path / "forked")
    got = vs.compare(c, str(shared))
    assert got["state"] == "no-shared" and got["clear"] and "remote add upstream" in got["command"]
    _git(c, "remote", "add", "lab", str(shared))
    assert vs.compare(c, str(shared))["state"] == "not-fetched"
    _git(c, "fetch", "-q", "lab")
    assert vs.compare(c, str(shared))["base"] == "lab/main" and vs.compare(c, str(shared))["behind"] == 1
    assert vs.compare(c)["base"] == "origin/main"  # nothing named: the remote it follows
    _git(c, "remote", "rename", "lab", "upstream")
    assert vs.compare(c)["base"] == "upstream/main"


def test_addresses_match_however_they_are_written(mine):
    _git(mine, "remote", "set-url", "origin", "git@github.com:Lab/Thing.git")
    for url in ("https://github.com/lab/thing", "https://github.com/lab/thing.git", "ssh://git@github.com/lab/thing"):
        assert vs.shared_remote(mine, url) == "origin"
    assert vs.shared_remote(mine, "https://github.com/lab/thing-two") is None


def test_a_partial_clone_keeps_its_remotes(shared, tmp_path):
    _git(shared, "config", "uploadpack.allowFilter", "true")
    subprocess.run(["git", "clone", "-q", "--filter=blob:none", f"file://{shared}", str(tmp_path / "part")], check=True, capture_output=True)
    assert vs.remotes(tmp_path / "part") == {"origin": f"file://{shared}"} and vs.compare(tmp_path / "part")["state"] == "current"


def test_fetch_only_fetches(mine, shared, tmp_path, capsys):
    ahead_of_us(shared, tmp_path)
    before = (_git(mine, "rev-parse", "HEAD"), _git(mine, "for-each-ref", "refs/heads"), _git(mine, "status", "--porcelain"))
    code, out = jcall(capsys, mine, "versions", "--fetch")
    assert code == 0 and out["repos"][0]["behind"] == 1 and out["repos"][0]["fetched_at"]
    assert before == (_git(mine, "rev-parse", "HEAD"), _git(mine, "for-each-ref", "refs/heads"), _git(mine, "status", "--porcelain"))
    subprocess.run(["rm", "-rf", str(shared)], check=True)
    code, out = jcall(capsys, mine, "versions", "--fetch")
    assert code == 1 and "couldn't fetch origin" in out["errors"][0]


def test_two_repos_and_one_that_is_not_here(mine, shared, tmp_path):
    code = clone(shared, tmp_path / "code")
    with (mine / "pawtrace.yaml").open("a") as fh:
        fh.write(f"\nrepos:\n  - {{name: data, path: .}}\n  - {{name: code, path: [../nope, ../code], shared: {shared}}}\n  - {{name: gone, path: ../gone}}\n")
    got = vs.look(Project.load(mine / "pawtrace.yaml"))["repos"]
    assert [(r["name"], r["state"]) for r in got] == [("data", "current"), ("code", "current"), ("gone", "missing")]
    assert got[1]["path"] == str(code)


@pytest.mark.parametrize("toml,want", [
    ('[project]\ndependencies = ["pawtrace[extract] @ git+https://github.com/x/pawtrace@ed8a07b"]', {"rev": "ed8a07b"}),
    ('[project]\ndependencies = ["pawtrace.git-other", "numpy"]', None),
    ('[dependency-groups]\ndev = ["pawtrace==0.1.0"]', {"spec": "==0.1.0"}),
    ('[tool.uv.sources]\npawtrace = {git = "https://x/p.git", rev = "abc1234"}', {"rev": "abc1234"}),
])
def test_reading_a_pin(tmp_path, toml, want):
    (tmp_path / "pyproject.toml").write_text(toml)
    got = vs.pin_in(tmp_path)
    assert got == want


def test_the_running_pawtrace_against_the_pin(tmp_path, monkeypatch):
    def state(rev):
        (tmp_path / "pyproject.toml").write_text(f'[tool.uv.sources]\npawtrace = {{git = "x", rev = "{rev}"}}')
        return vs.pawtrace_pin([tmp_path])["state"]

    monkeypatch.setattr(vs, "installed", lambda: {"version": "1", "commit": "a" * 40, "source": None})
    assert state("a" * 7) == "same" and state("b" * 7) == "different" and state("main") == "unknown"
    assert vs.pawtrace_pin([tmp_path / "none"]) is None


def test_what_only_this_copy_has_is_marked(mine, capsys):
    t = add(capsys, mine, "a line")
    assert tasks(mine, id=t["id"])[0]["shared"] is False and demo(mine)["cells"]["paper-only"]["shared"] is True
    commit(mine)
    assert tasks(mine, id=t["id"])[0]["shared"] is False
    _git(mine, "push", "-q", "origin", "HEAD:refs/heads/ideas")  # any branch of the shared repo will do
    assert tasks(mine, id=t["id"])[0]["shared"] is True
    jcall(capsys, mine, "task", "take", t["id"])
    assert tasks(mine, id=t["id"])[0]["shared"] is False
    (mine / "papers/demo/panels/p2.yaml").write_text((mine / "papers/demo/panels/p1.yaml").read_text())
    assert demo(mine)["cells"]["paper-only"]["shared"] is False


def test_a_freeze_is_shared_once_pushed(mine, capsys):
    jcall(capsys, mine, "stage", "start", "demo")
    commit(mine)
    assert jcall(capsys, mine, "stage", "freeze", "demo", "--name", "first")[0] == 0
    assert demo(mine)["cells"]["paper-only"]["shared"] is False
    _git(mine, "push", "-q", "origin", "main")
    assert demo(mine)["cells"]["paper-only"]["shared"] is True


def test_nothing_is_marked_without_a_remote(root, capsys):  # noqa: F811
    t = add(capsys, root, "a line")
    assert "shared" not in tasks(root, id=t["id"])[0] and vs.look(Project.load(root / "pawtrace.yaml"))["repos"][0]["state"] == "no-remote"
    assert json.dumps(vs.look(Project.load(root / "pawtrace.yaml")))
