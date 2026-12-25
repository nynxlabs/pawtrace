"""Checkpoints: the store and lanes, the run record's provenance, `pawtrace run` resuming, and
`pawtrace resume-check` (straight vs killed-and-resumed).

Store tests use ``tmp_path`` directly. CLI tests build a toy project the way ``test_runs_cli.py``
does (git repo, one paper ``demo``, one panel ``p1``) whose panel ``toy_mod.py:make`` is a
deterministic series that checkpoints every step (or every ``TOY_EVERY`` steps), resumes from its
newest checkpoint, and can be made to fail at step ``TOY_FAIL_AT`` (an env var, so the config hash
stays the same). ``y_k = y_{k-1} * 1.01 + seed``.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import types
from pathlib import Path
from typing import Any

import pytest
import yaml

from pawtrace import checkpoint as ckpt
from pawtrace import cli
from pawtrace.checkpoint import (
    FORMAT,
    Checkpoints,
    CheckpointError,
    KeyMismatch,
    key_hash,
    provenance,
)
from pawtrace.resumecheck import compare

# ---------------------------------------------------------------------------
# toy project (same shape as test_runs_cli.py)
# ---------------------------------------------------------------------------

SPEC = {
    "paper": {"id": "demo", "title": "Demo", "authors": [], "year": 2024, "doi": "", "version": "published"},
    "rights": {
        "license": "CC-BY-4.0", "copy_url": "https://example.org/demo.pdf", "open_version": "https://example.org/demo.pdf",
        "access": "open-access", "rules": {"redistribute": False, "quotes_in_spec": True, "ai_tools": "allowed"}, "permissions": [],
    },
    "policy": {
        "when_silent": ["authors-code", "convention", "author-question", "deviation"],
        "authors_code": {"url": "", "license": "unknown", "use": "reference-only"},
        "off_limits": [],
    },
    "items": [{"id": "eq.1", "kind": "equation", "text": "y_k = y_{k-1} * 1.01 + seed", "section": "§1", "status": "stated"}],
}

TOY_PANEL = """\
panel: p1
title: "Toy"
claim: "a deterministic series that checkpoints as it runs"
spec_items: [eq.1]
run:
  entry: "toy_mod.py:make"
  pythonpath: ["."]
  configs:
    adopted: {steps: %(steps)d}
metrics:
  m: {op: window_mean, of: run.y}
gates:
  g: {check: at_least, value: m, min: -1000000000, why: "toy series is finite"}
"""

TOY_MOD = '''\
"""Toy panel: a deterministic series that checkpoints as it runs."""
import json
import os
import time

from pawtrace import checkpoint


def make(config, seed):
    steps = int(config["steps"])
    fail_at = os.environ.get("TOY_FAIL_AT")
    every = int(os.environ.get("TOY_EVERY", "1"))
    nap = float(os.environ.get("TOY_SLEEP_S", "0"))
    noisy = os.environ.get("TOY_PID_NOISE") == "1"
    store = checkpoint.for_run()
    y = []
    with store.lane("toy", key={"steps": steps}, every_steps=every, every_s=None) as lane:
        start, resumed = 0, False
        ck = lane.latest()
        if ck is not None:
            y = ck.read_json("state.json")["y"]
            start = ck.step + 1
            lane.resumed(ck)
            resumed = True
        for step in range(start, steps):
            if fail_at is not None and step == int(fail_at):
                raise RuntimeError(f"TOY_FAIL_AT={step}: stopped on purpose")
            time.sleep(nap)
            prev = y[-1] if y else 1.0
            val = prev * 1.01 + seed
            if noisy and resumed:
                val += 1e-3 * (1 + os.getpid() % 7)
            y.append(val)
            if lane.due(step):
                with lane.save(step) as d:
                    (d / "state.json").write_text(json.dumps({"y": y}))
        lane.finish()
    return {"y": y}
'''


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout


def make_toy_project(tmp_path: Path, name: str = "proj", steps: int = 10) -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "pawtrace.yaml").write_text("pawtrace: 1\nname: proj\nprofile: minimal\nmodules: {}\n")
    pdir = root / "papers" / "demo"
    (pdir / "panels").mkdir(parents=True)
    (pdir / "spec.yaml").write_text(yaml.safe_dump(SPEC, sort_keys=False))
    (pdir / "ledger.yaml").write_text("entries: []\nquestions: []\n")
    (pdir / "panels" / "p1.yaml").write_text(TOY_PANEL % {"steps": steps})
    (root / "toy_mod.py").write_text(TOY_MOD)
    (root / ".gitignore").write_text("runs/\n")
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test Runner")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "initial")
    return root


def call(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def run_record(root: Path, panel: str = "demo/p1") -> dict[str, Any]:
    (path,) = sorted((root / "runs" / panel).glob("*.json"))
    return json.loads(path.read_text())


def ck_dirs(root: Path) -> list[Path]:
    return sorted((root / "runs" / "demo" / "p1" / "checkpoints").glob("*-s0"))


def _save(lane: ckpt.Lane, step: int, text: str = "x") -> None:
    with lane.save(step) as d:
        (d / "state.txt").write_text(text)


# ---------------------------------------------------------------------------
# 1. store and lane basics
# ---------------------------------------------------------------------------


def test_save_commits_folder_with_manifest(tmp_path):
    store = Checkpoints(tmp_path / "store", every_s=None)
    lane = store.lane("run-a", key={"seed": 1})
    payload = b"hello\n"
    with lane.save(7) as d:
        (d / "state.bin").write_bytes(payload)
    lane.close()
    (ck,) = lane.checkpoints()
    assert ck.path == tmp_path / "store" / "run-a" / "0001-k7"
    assert (ck.path / "state.bin").read_bytes() == payload
    man = json.loads((ck.path / "manifest.json").read_text())
    assert man["format"] == FORMAT
    assert (man["id"], man["seq"], man["step"]) == ("0001-k7", 1, 7)
    assert man["files"] == {"state.bin": {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}}
    assert man["key_sha256"] == key_hash({"seed": 1})


def test_latest_returns_newest(tmp_path):
    store = Checkpoints(tmp_path, every_s=None)
    lane = store.lane("lat", key="k")
    for step in (3, 4):
        _save(lane, step, str(step))
    assert lane.latest().step == 4
    lane.close()


def test_keep_prunes_to_newest_two(tmp_path):
    store = Checkpoints(tmp_path, every_s=None)
    lane = store.lane("kp", key="k", keep=2)
    for step in range(3):
        _save(lane, step, str(step))
    assert [c.id for c in lane.checkpoints()] == ["0002-k1", "0003-k2"]
    lane.close()


def test_seq_keeps_increasing_across_lane_objects(tmp_path):
    store = Checkpoints(tmp_path, every_s=None)
    lane = store.lane("seq", key="k")
    for step in range(3):
        _save(lane, step)
    lane.close()
    lane2 = store.lane("seq", key="k")
    _save(lane2, 3)
    # default keep is 3: the oldest (0001) is pruned by the fourth save; numbering never restarts
    assert [c.id for c in lane2.checkpoints()] == ["0002-k1", "0003-k2", "0004-k3"]
    lane2.close()


# ---------------------------------------------------------------------------
# 2. integrity
# ---------------------------------------------------------------------------


def _two_checkpoints(tmp_path: Path):
    store = Checkpoints(tmp_path / "s", every_s=None)
    lane = store.lane("int", key="K")
    _save(lane, 0, "first-state-aaaa")
    _save(lane, 1, "second-state-bbbb")
    newest = lane.checkpoints()[-1]
    return store, lane, newest


def test_truncated_checkpoint_is_skipped_with_journal_event(tmp_path):
    store, lane, newest = _two_checkpoints(tmp_path)
    (newest.path / "state.txt").write_text("second")          # truncated: size no longer matches
    assert lane.latest().step == 0
    skips = [e for e in store.events() if e["event"] == "skip"]
    assert skips and skips[-1]["id"] == newest.id and skips[-1]["lane"] == "int"
    lane.close()


def test_edited_checkpoint_same_size_is_skipped(tmp_path):
    store, lane, newest = _two_checkpoints(tmp_path)
    (newest.path / "state.txt").write_text("second-state-cccc")  # same length, different bytes
    assert len("second-state-cccc") == len("second-state-bbbb")
    assert lane.latest().step == 0
    assert any(e["event"] == "skip" and e["id"] == newest.id for e in store.events())
    lane.close()


def test_leftover_staging_folder_removed_on_open(tmp_path):
    store = Checkpoints(tmp_path, every_s=None)
    lane = store.lane("st", key=1)
    lane.close()
    stale = lane.path / ".staging-k9-99999-deadbeef"
    stale.mkdir()
    (stale / "half.bin").write_bytes(b"xx")
    lane2 = store.lane("st", key=1)
    assert not stale.exists()
    assert list(lane2.path.glob(".staging-*")) == []
    lane2.close()


def test_exception_inside_save_leaves_nothing(tmp_path):
    store = Checkpoints(tmp_path, every_s=None)
    lane = store.lane("exc", key=1)
    with pytest.raises(ValueError, match="boom"):
        with lane.save(3) as d:
            (d / "state.txt").write_text("half a checkpoint")
            raise ValueError("boom")
    assert lane.latest() is None
    assert list(lane.path.glob(".staging-*")) == []
    assert list(lane.path.glob("0*")) == []
    lane.close()


def test_manifest_name_in_staging_raises_on_commit(tmp_path):
    store = Checkpoints(tmp_path, every_s=None)
    lane = store.lane("man", key=1)
    with pytest.raises(CheckpointError, match="manifest.json"):
        with lane.save(1) as d:
            (d / "manifest.json").write_text("{}")
    assert lane.checkpoints() == []
    assert not list(lane.path.glob(".staging-*"))   # a failed commit drops its staged files
    lane.close()


# ---------------------------------------------------------------------------
# 3. key and fresh
# ---------------------------------------------------------------------------


def test_lane_with_another_key_raises_key_mismatch(tmp_path):
    store = Checkpoints(tmp_path, every_s=None)
    lane = store.lane("kk", key={"a": 1})
    _save(lane, 0)
    lane.close()
    other = store.lane("kk", key={"a": 2})
    with pytest.raises(KeyMismatch, match="another key"):
        other.latest()
    other.close()


def test_fresh_store_clears_old_checkpoints(tmp_path):
    base = Checkpoints(tmp_path, every_s=None)
    lane = base.lane("fr", key={"a": 1})
    _save(lane, 0)
    _save(lane, 1)
    lane.close()
    fresh = Checkpoints(tmp_path, fresh=True, every_s=None)
    lane2 = fresh.lane("fr", key={"a": 1})
    assert lane2.checkpoints() == []
    assert lane2.latest() is None
    assert any(e["event"] == "clear" and e["lane"] == "fr" for e in fresh.events())
    lane2.close()


# ---------------------------------------------------------------------------
# 4. lock
# ---------------------------------------------------------------------------


def test_lane_is_locked_while_open(tmp_path):
    store = Checkpoints(tmp_path, every_s=None)
    first = store.lane("lk", key=1)
    with pytest.raises(CheckpointError, match="open in another process"):
        store.lane("lk", key=1)
    first.close()
    second = store.lane("lk", key=1)
    second.close()


# ---------------------------------------------------------------------------
# 5. due()
# ---------------------------------------------------------------------------


def test_due_every_three_steps(tmp_path):
    store = Checkpoints(tmp_path, every_s=None)   # store-level None: no wall-clock policy at all
    lane = store.lane("d3", key=1, every_steps=3)
    assert [lane.due(s) for s in (0, 1)] == [False, False]
    assert lane.due(2) is True
    _save(lane, 2)
    assert lane.due(4) is False
    assert lane.due(5) is True
    lane.close()


def test_due_every_seconds_with_fake_clock(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(ckpt, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    store = Checkpoints(tmp_path, every_s=10, every_steps=None)
    lane = store.lane("ds", key=1)
    clock[0] = 105.0
    assert lane.due(0) is False
    clock[0] = 110.0
    assert lane.due(1) is True
    _save(lane, 1)                    # a save restarts the wall-clock interval
    clock[0] = 115.0
    assert lane.due(2) is False
    clock[0] = 120.0
    assert lane.due(3) is True
    lane.close()


# ---------------------------------------------------------------------------
# 6. resumed() + provenance() + finish()
# ---------------------------------------------------------------------------


def test_resumed_and_provenance_and_finish(tmp_path):
    store = Checkpoints(tmp_path, session="sess-A", every_s=None)
    key = {"steps": 3}
    lane = store.lane("toy", key=key)
    for step in range(3):
        _save(lane, step)
    lane.close()

    lane2 = store.lane("toy", key=key)
    ck = lane2.latest()
    assert ck is not None and ck.step == 2
    lane2.resumed(ck)
    prov = provenance(store, "sess-A")
    assert prov["session"] == "sess-A"
    assert [(r["lane"], r["id"], r["step"]) for r in prov["resumed"]] == [("toy", ck.id, 2)]
    assert prov["saved"]["toy"]["count"] == 3
    assert prov["saved"]["toy"]["last"] == {"id": "0003-k2", "step": 2}
    assert provenance(store, "someone-else")["resumed"] == []

    lane2.finish()
    assert not any((tmp_path / "toy").glob("0*"))
    assert provenance(store, "sess-A")["finished"] == ["toy"]


def test_finish_keep_files_keeps_checkpoints(tmp_path):
    store = Checkpoints(tmp_path, every_s=None)
    lane = store.lane("keep", key=1)
    _save(lane, 0)
    _save(lane, 1)
    lane.finish(keep_files=True)
    again = store.lane("keep", key=1)
    assert [c.step for c in again.checkpoints()] == [0, 1]
    again.close()


# ---------------------------------------------------------------------------
# 7. for_run()
# ---------------------------------------------------------------------------


def test_for_run_without_env_or_default_is_none(tmp_path, monkeypatch):
    monkeypatch.delenv(ckpt.ENV_DIR, raising=False)
    monkeypatch.delenv(ckpt.ENV_FRESH, raising=False)
    assert ckpt.for_run() is None
    store = ckpt.for_run(default_root=tmp_path / "default")
    assert store is not None and store.root == tmp_path / "default"


def test_for_run_uses_env_store(tmp_path, monkeypatch):
    monkeypatch.delenv(ckpt.ENV_FRESH, raising=False)
    monkeypatch.setenv(ckpt.ENV_DIR, str(tmp_path / "env"))
    store = ckpt.for_run(default_root=tmp_path / "default")
    assert store.root == tmp_path / "env"
    assert store.fresh is False


def test_for_run_fresh_env_starts_over(tmp_path, monkeypatch):
    monkeypatch.delenv(ckpt.ENV_FRESH, raising=False)
    monkeypatch.setenv(ckpt.ENV_DIR, str(tmp_path / "env"))
    first = ckpt.for_run()
    lane = first.lane("fe", key=1)
    _save(lane, 0)
    lane.close()
    monkeypatch.setenv(ckpt.ENV_FRESH, "1")
    store = ckpt.for_run()
    assert store.fresh is True
    lane2 = store.lane("fe", key=1)
    assert lane2.latest() is None
    lane2.close()


# ---------------------------------------------------------------------------
# 8. `pawtrace run` with checkpoints (in-process CLI, toy panel)
# ---------------------------------------------------------------------------


def test_failed_run_propagates_and_keeps_its_checkpoints(tmp_path, monkeypatch):
    root = make_toy_project(tmp_path, "fail")
    monkeypatch.setenv("TOY_FAIL_AT", "5")
    with pytest.raises(RuntimeError, match="TOY_FAIL_AT=5"):
        cli.main(["run", "p1", "--project", str(root)])
    assert list((root / "runs" / "demo" / "p1").glob("*.json")) == []   # nothing recorded
    (ck_dir,) = ck_dirs(root)
    names = sorted(p.name for p in (ck_dir / "toy").glob("0*"))
    assert names == ["0003-k2", "0004-k3", "0005-k4"]                  # the newest three survive


def test_rerun_resumes_from_last_checkpoint_and_matches_straight_run(tmp_path, monkeypatch, capsys):
    root = make_toy_project(tmp_path, "resumed")
    monkeypatch.setenv("TOY_FAIL_AT", "5")
    with pytest.raises(RuntimeError):
        cli.main(["run", "p1", "--project", str(root)])
    monkeypatch.delenv("TOY_FAIL_AT")
    code, _, err = call(capsys, "run", "p1", "--project", str(root))
    assert code == 0, err

    rec = run_record(root)
    assert rec["resumed"] is True
    (first,) = rec["checkpoints"]["resumed"]
    assert (first["lane"], first["id"], first["step"]) == ("toy", "0005-k4", 4)
    assert rec["checkpoints"]["saved"]["toy"]["count"] == 5             # steps 5..9 saved by this session
    ck_root = root / "runs" / "demo" / "p1" / "checkpoints"
    assert not ck_root.exists() or list(ck_root.iterdir()) == []      # the run's checkpoints are gone

    straight = make_toy_project(tmp_path, "straight")
    code, _, err = call(capsys, "run", "p1", "--project", str(straight))
    assert code == 0, err
    srec = run_record(straight)
    assert srec["resumed"] is False
    assert rec["data"]["series"] == srec["data"]["series"]              # bit-for-bit the same series


def test_keep_checkpoints_flag_keeps_the_run_folder(tmp_path, monkeypatch, capsys):
    root = make_toy_project(tmp_path, "keep")
    monkeypatch.setenv("TOY_FAIL_AT", "5")
    with pytest.raises(RuntimeError):
        cli.main(["run", "p1", "--project", str(root)])
    monkeypatch.delenv("TOY_FAIL_AT")
    code, _, err = call(capsys, "run", "p1", "--project", str(root), "--keep-checkpoints")
    assert code == 0, err
    (ck_dir,) = ck_dirs(root)
    assert (ck_dir / "journal.jsonl").exists()
    assert (ck_dir / "run.json").exists()
    events = [json.loads(line)["event"] for line in (ck_dir / "journal.jsonl").read_text().splitlines()]
    assert "resume" in events and "save" in events
    kept = [m for m in ck_dir.rglob("manifest.json")]   # the finished lane kept its checkpoints too
    assert kept


def test_fresh_after_failed_run_records_no_resume(tmp_path, monkeypatch, capsys):
    root = make_toy_project(tmp_path, "fresh")
    monkeypatch.setenv("TOY_FAIL_AT", "5")
    with pytest.raises(RuntimeError):
        cli.main(["run", "p1", "--project", str(root)])
    monkeypatch.delenv("TOY_FAIL_AT")
    code, _, err = call(capsys, "run", "p1", "--project", str(root), "--fresh")
    assert code == 0, err
    rec = run_record(root)
    assert rec["resumed"] is False
    assert rec["checkpoints"]["resumed"] == []
    assert rec["checkpoints"]["fresh"] is True
    assert rec["checkpoints"]["saved"]["toy"]["count"] == 10


def test_stale_checkpoints_refused_then_resumed_with_flag(tmp_path, monkeypatch, capsys):
    root = make_toy_project(tmp_path, "stale")
    monkeypatch.setenv("TOY_FAIL_AT", "5")
    with pytest.raises(RuntimeError):
        cli.main(["run", "p1", "--project", str(root)])
    monkeypatch.delenv("TOY_FAIL_AT")
    _git(root, "commit", "--allow-empty", "-q", "-m", "a later commit")

    code, out, err = call(capsys, "run", "p1", "--project", str(root))
    assert code == 2
    assert "--resume-stale" in err
    assert list((root / "runs" / "demo" / "p1").glob("*.json")) == []

    code, _, err = call(capsys, "run", "p1", "--project", str(root), "--resume-stale")
    assert code == 0, err
    rec = run_record(root)
    assert rec["resumed"] is True
    stale = rec["checkpoints"]["stale_resume"]
    (then,) = stale["checkpoints_from"]["repos"].values()
    (now,) = stale["now"]["repos"].values()
    assert then["commit"] != rec["git"]["commit"]
    assert now["commit"] == rec["git"]["commit"]


def test_stale_resume_stays_stale_on_the_next_resume(tmp_path, monkeypatch, capsys):
    root = make_toy_project(tmp_path, "stale2")
    monkeypatch.setenv("TOY_FAIL_AT", "3")
    with pytest.raises(RuntimeError):
        cli.main(["run", "p1", "--project", str(root)])
    _git(root, "commit", "--allow-empty", "-q", "-m", "a later commit")
    monkeypatch.setenv("TOY_FAIL_AT", "6")   # resumed with the old checkpoints, stops again
    with pytest.raises(RuntimeError):
        cli.main(["run", "p1", "--project", str(root), "--resume-stale"])
    monkeypatch.delenv("TOY_FAIL_AT")
    code, _, err = call(capsys, "run", "p1", "--project", str(root))   # same commit as the last try
    assert code == 2 and "--resume-stale" in err
    code, _, err = call(capsys, "run", "p1", "--project", str(root), "--resume-stale")
    assert code == 0, err
    assert "stale_resume" in run_record(root)["checkpoints"]


def _stopped(tmp_path, monkeypatch, name, *, git=True):
    """A toy project whose first run stopped at step 5, ready to be resumed."""
    root = make_toy_project(tmp_path, name)
    if not git:
        shutil.rmtree(root / ".git")
    monkeypatch.setenv("TOY_FAIL_AT", "5")
    with pytest.raises(RuntimeError):
        cli.main(["run", "p1", "--project", str(root)])
    monkeypatch.delenv("TOY_FAIL_AT")
    return root


@pytest.mark.parametrize("git", [False, True])
@pytest.mark.parametrize("how", ["edited", "added", "ignored"])
def test_code_git_does_not_see_still_stops_a_resume(tmp_path, monkeypatch, capsys, git, how):
    root = make_toy_project(tmp_path, "seen")
    if how == "ignored":
        (root / ".git/info/exclude").write_text("helper.py\n")
    if not git:
        shutil.rmtree(root / ".git")
    if how != "added":
        (root / "helper.py").write_text("GAIN = 1\n")
    monkeypatch.setenv("TOY_FAIL_AT", "5")
    with pytest.raises(RuntimeError):
        cli.main(["run", "p1", "--project", str(root)])
    monkeypatch.delenv("TOY_FAIL_AT")
    (root / "helper.py").write_text("GAIN = 2\n")

    code, _, err = call(capsys, "run", "p1", "--project", str(root))
    assert code == 2 and "helper.py " + ("added" if how == "added" else "changed") in err
    assert "--fresh" in err and "--resume-stale" in err
    assert list((root / "runs" / "demo" / "p1").glob("*.json")) == []
    code, _, err = call(capsys, "run", "p1", "--project", str(root), "--resume-stale")
    assert code == 0, err
    stale = run_record(root)["checkpoints"]["stale_resume"]
    assert stale["changed_files"] == ["helper.py " + ("added" if how == "added" else "changed")]
    assert stale["now"]["sources"]["files"] >= 2   # a count and one hash in the record, not the list


def test_data_and_outputs_beside_the_code_do_not_stop_a_resume(tmp_path, monkeypatch, capsys):
    root = _stopped(tmp_path, monkeypatch, "data", git=False)
    for name in ("data/big.npz", "data/notes.md", ".venv/lib/mod.py", "env/pyvenv.cfg", "env/lib/mod.py",
                 "x86_64/mech.c", "__pycache__/toy.pyc", "runs/copy.py"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("new")
    code, _, err = call(capsys, "run", "p1", "--project", str(root))
    assert code == 0, err
    rec = run_record(root)
    assert rec["resumed"] is True and "stale_resume" not in rec["checkpoints"]


def test_source_files_follow_links_once_and_reach_packages_named_like_output(tmp_path):
    for d in ("build", "x86_64", "arm64"):   # any of them can hold code; compiled mechanisms aren't a package
        (tmp_path / "p" / d).mkdir(parents=True)
        (tmp_path / "p" / d / "m.py").write_text("")
    (tmp_path / "p/x86_64/__init__.py").write_text("")
    (tmp_path / "other").mkdir()
    (tmp_path / "other/model.py").write_text("a = 1\n")
    (tmp_path / "p/linked").symlink_to(tmp_path / "other")
    (tmp_path / "p/loop").symlink_to(tmp_path / "p")
    got = ckpt.source_files([tmp_path / "p", tmp_path / "p/build"], tmp_path / "p")
    assert sorted(got) == [str((tmp_path / "other/model.py").resolve()), "build/m.py", "x86_64/__init__.py", "x86_64/m.py"]


@pytest.mark.parametrize("saved_before", [True, False])
def test_code_edited_between_seeds_never_mixes(tmp_path, monkeypatch, capsys, saved_before):
    """The entry file is read again for every seed: an edit during seed 0 reaches seed 1."""
    root = make_toy_project(tmp_path, "midway")
    mod = root / "toy_mod.py"
    code_a = mod.read_text().replace("fail_at is not None and", "fail_at is not None and seed == 1 and")
    mod.write_text(code_a)
    monkeypatch.setenv("TOY_FAIL_AT", "5")
    if saved_before:   # seed 1 has checkpoints from version A
        with pytest.raises(RuntimeError):
            cli.main(["run", "p1", "--project", str(root), "--seed", "1"])
        monkeypatch.delenv("TOY_FAIL_AT")
    real = cli._save_check

    def edit_after_seed_0(*a):
        real(*a)
        mod.write_text(code_a.replace("1.01", "1.02"))
    monkeypatch.setattr(cli, "_save_check", edit_after_seed_0)
    both = ["run", "p1", "--project", str(root), "--seed", "0", "--seed", "1"]
    if saved_before:
        code, _, err = call(capsys, *both)
        assert code == 2 and "changed while this command was running" in err and "toy_mod.py changed" in err
    else:              # seed 1 starts after the edit and stops: its checkpoints can't say what they're from
        with pytest.raises(RuntimeError):
            cli.main(both)
        monkeypatch.delenv("TOY_FAIL_AT")
        code, _, err = call(capsys, "run", "p1", "--project", str(root), "--seed", "1")
        assert code == 2 and "which version they're from is unknown" in err and "--resume-stale" in err


def test_a_seed_run_after_an_edit_is_not_recorded_as_the_first_commit(tmp_path, monkeypatch, capsys):
    root = make_toy_project(tmp_path, "edited")
    mod, real = root / "toy_mod.py", cli._save_check
    monkeypatch.setattr(cli, "_save_check", lambda *a: (real(*a), mod.write_text(mod.read_text() + "# edited\n")))
    code, _, err = call(capsys, "run", "p1", "--project", str(root), "--seed", "0", "--seed", "1")
    assert code == 0, err
    recs = sorted((json.loads(f.read_text()) for f in (root / "runs/demo/p1").glob("*.json")), key=lambda r: r["seed"])
    assert [r["git"]["dirty"] for r in recs] == [False, True]


@pytest.mark.parametrize("lost", ["sources", "run.json"])
def test_checkpoints_that_do_not_say_what_code_made_them_need_the_flag(tmp_path, monkeypatch, capsys, lost):
    root = _stopped(tmp_path, monkeypatch, "old")
    (ck_dir,) = ck_dirs(root)
    run_file = ck_dir / "run.json"
    if lost == "run.json":
        run_file.unlink()
    else:   # as an older pawtrace wrote it
        old = json.loads(run_file.read_text())
        del old["code"]["sources"]
        run_file.write_text(json.dumps(old))
    for _ in range(2):   # refusing once doesn't make them known
        code, _, err = call(capsys, "run", "p1", "--project", str(root))
        assert code == 2 and "don't say which source files" in err and "unknown" in err and "--resume-stale" in err
    code, _, err = call(capsys, "run", "p1", "--project", str(root), "--resume-stale")
    assert code == 0, err
    rec = run_record(root)
    assert rec["resumed"] is True and rec["checkpoints"]["stale_resume"]["unknown"] == "source files"


def test_run_scope_holds_one_run_at_a_time(tmp_path):
    code = {"repos": {"r": {"commit": "a"}}}
    with ckpt.run_scope(tmp_path / "ck", code=code):
        with pytest.raises(CheckpointError, match="another run"):
            with ckpt.run_scope(tmp_path / "ck", code=code):
                pass
    with ckpt.run_scope(tmp_path / "ck", code=code):   # free again once the first is done
        pass


def test_fresh_lane_reopened_in_the_same_session_keeps_its_own(tmp_path):
    old = Checkpoints(tmp_path, every_s=None, session="before")
    with old.lane("l", key=1) as lane:
        _save(lane, 1)
    store = Checkpoints(tmp_path, every_s=None, fresh=True, session="now")
    with store.lane("l", key=1) as lane:
        assert lane.latest() is None          # the earlier session's checkpoint is gone
        _save(lane, 2)
    with store.lane("l", key=1) as lane:      # a retried worker in the same fresh run
        assert lane.latest().step == 2


# ---------------------------------------------------------------------------
# 9. resume-check: compare() and the end-to-end command
# ---------------------------------------------------------------------------


def _series(y: list[float], x: list[float] | None = None) -> dict[str, Any]:
    return {"series": {"y": {"x": x if x is not None else list(range(len(y))), "y": y}}}


def test_compare_identical():
    c = compare(_series([1.0, 2.0]), _series([1.0, 2.0]))
    assert c["identical"] is True and c["within_tolerance"] is True
    assert c["series"]["y"]["identical"] is True


def test_compare_tolerance_needs_atol():
    a, b = _series([1.0, 2.0]), _series([1.0, 2.0 + 1e-7])
    strict = compare(a, b)
    assert strict["identical"] is False and strict["within_tolerance"] is False
    loose = compare(a, b, atol=1e-6)
    assert loose["identical"] is False
    assert loose["within_tolerance"] is True
    assert loose["series"]["y"]["y"]["max_abs_diff"] == pytest.approx(1e-7)


def test_compare_missing_series():
    a = _series([1.0, 2.0])
    b = _series([1.0, 2.0])
    b["series"]["z"] = {"x": [0, 1], "y": [5.0, 6.0]}
    c = compare(a, b)
    assert c["identical"] is False and c["within_tolerance"] is False
    assert c["series"]["z"] == {"missing_in": "straight"}
    assert c["series"]["y"]["identical"] is True


def test_compare_nan_equals_nan():
    c = compare(_series([float("nan"), 1.0]), _series([float("nan"), 1.0]))
    assert c["identical"] is True and c["within_tolerance"] is True


E2E_ENV = {"TOY_SLEEP_S": "0.05", "TOY_EVERY": "5"}


def test_resume_check_passes_when_killed_run_resumes_exactly(tmp_path, monkeypatch, capsys):
    root = make_toy_project(tmp_path, "rc-ok", steps=40)
    for k, v in E2E_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("TOY_PID_NOISE", raising=False)
    monkeypatch.delenv("TOY_FAIL_AT", raising=False)
    code, out, err = call(capsys, "resume-check", "p1", "--project", str(root), "--json",
                          "--kill-after-saves", "2", "--kill-delay-s", "0.07", "--timeout-s", "60")
    assert code == 0, err
    rep = json.loads(out)
    assert rep["passed"] is True
    assert rep["resumed"] is True
    assert rep["resumed_from"], rep
    assert rep["kill"]["saves_before_kill"] >= 2
    assert rep["compare"]["identical"] is True


def test_resume_check_fails_when_resumed_run_is_nondeterministic(tmp_path, monkeypatch, capsys):
    root = make_toy_project(tmp_path, "rc-bad", steps=40)
    for k, v in E2E_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("TOY_PID_NOISE", "1")
    monkeypatch.delenv("TOY_FAIL_AT", raising=False)
    code, out, err = call(capsys, "resume-check", "p1", "--project", str(root), "--json",
                          "--kill-after-saves", "2", "--kill-delay-s", "0.07", "--timeout-s", "60")
    assert code == 1, err
    rep = json.loads(out)
    assert rep["passed"] is False
    assert rep["resumed_from"], rep
    assert rep["compare"]["identical"] is False
    assert rep["compare"]["series"]["y"]["identical"] is False


def test_set_values_keep_the_scratch_placeholder_as_text():
    from pawtrace.cli import _parse_sets

    got = _parse_sets(["run_dir={scratch}/runs", "dirs=[{scratch}/a, b]", "n=3", "m={a: 1}", "plain={scratch}"])
    assert got == {"run_dir": "{scratch}/runs", "dirs": ["{scratch}/a", "b"], "n": 3, "m": {"a": 1},
                   "plain": "{scratch}"}


def test_save_s_counts_the_callers_work_and_commit_s_only_ours(tmp_path, monkeypatch):
    import time as _time

    clock = iter([100.0, 107.0, 107.25, 107.5, 107.5, 107.5, 107.5])
    store = Checkpoints(tmp_path, session="s", every_s=None)
    lane = store.lane("toy", key={})
    monkeypatch.setattr(ckpt.time, "monotonic", lambda: next(clock, 107.5))
    pending = lane.begin(1)                       # t0 = 100: the caller then works 7 s (a model step)
    (pending.path / "x.bin").write_bytes(b"x")
    ck = pending.commit()                         # commit starts at 107, ends at 107.25
    monkeypatch.setattr(ckpt.time, "monotonic", _time.monotonic)
    assert ck.manifest["save_s"] > ck.manifest["commit_s"] >= 0
    assert ck.manifest["save_s"] >= 7.0
    assert provenance(store, "s")["saved"]["toy"]["commit_s_max"] == ck.manifest["commit_s"]


def test_pawtrace_run_refuses_the_scratch_placeholder(tmp_path, capsys):
    from test_runs_cli import jcall, make_project

    root = make_project(tmp_path)
    code, data = jcall(capsys, root, "run", "p1", "--seed", "0", "--set", "out={scratch}/x")
    assert code == 2 and "{scratch}" in data["error"]
