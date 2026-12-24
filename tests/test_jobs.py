"""What's running: the records runs keep of themselves (activity.py), a job runner's JSON (jobs.py), and the two
together. No real job runner is asked anywhere here."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pawtrace import activity as act
from pawtrace import jobs as jb
from pawtrace.project import Project
from test_board import _isolated, ask, serve  # noqa: F401 - fixtures
from test_board import root as plain_root  # noqa: F401
from test_runs_cli import jcall

@pytest.fixture
def root(plain_root):  # noqa: F811
    """The usual project, without the record its own first run left."""
    for f in act.folder().iterdir():
        f.unlink()
    return plain_root


NOW = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


def job(id="unit-1", state="running", **k):
    labels = {f"pawtrace.{a}": v for a, v in k.pop("labels", {"project": "proj", "paper": "demo"}).items()}
    return {"id": id, "name": k.pop("name", id), "state": state, "queued_at": None, "started_at": NOW, "ended_at": None, "active_s": 60, "position": None,
            "reason": None, "progress": None, "exit_code": None, "gpu": 0, "research": True, "cwd": "/nowhere", "labels": labels, **k}


def doc(*jobs, **k):
    return json.dumps({"version": 1, "host": "box", "at": NOW, "jobs": list(jobs), **k})


def shown(root, *listed, name="proj"):  # noqa: F811
    return jb.merge(jb.parse(doc(*listed))["jobs"], act.records(), name, [root])


def start(root, *argv, **env):  # noqa: F811
    code = "import sys; from pawtrace.cli import main; sys.exit(main())"
    return subprocess.Popen([sys.executable, "-c", code, "job", "--project", str(root), *argv], env={**os.environ, **env},
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.PIPE)


def until(what, seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        if got := what():
            return got
        time.sleep(0.05)
    raise AssertionError("it never happened")


def record(**k):
    """A record by this process, as `pawtrace run` would make it."""
    base = {"kind": "run", "project": "proj", "root": None, "paper": "demo", "panel": "demo/p1", "seeds": [0], "name": "p1 · seed 0", "task": None,
            "by": "Ada Example", "agent": None, "parent": None, "runner_job": None, "count": None}
    return act.Recording({**base, **k})


# -- the runner's JSON -------------------------------------------------------------------------------------


def test_bad_answers_are_refused_and_bad_values_are_none():
    for bad in ("", "[]", '{"version": 2, "jobs": []}', '{"version": 1, "jobs": {}}'):
        with pytest.raises(jb.JobsError):
            jb.parse(bad)
    got = jb.parse(doc({"id": "x", "state": "running", "active_s": "long", "progress": {"done": 3}, "started_at": "soon", "labels": 3, "position": True, "gpu": -1, "cwd": 5},
                       {"id": "y", "state": "flying"}, {"state": "running"}, 7, job(active_s=float("inf")), at="?"))
    x, y = got["jobs"]
    assert got["at"] is None and x["name"] == "x" and y["active_s"] is None
    assert all(x[k] is None for k in ("active_s", "progress", "started_at", "position", "gpu", "cwd", "exit_code", "research"))


def test_only_this_projects_jobs_have_names(root):  # noqa: F811
    listed = (job("a"), job("b", labels={}, cwd=str(root / "papers")), job("c", labels={"project": "secret-thing"}, cwd=str(root), name="secret-name"),
              job("d", labels={}, cwd=str(root) + "-beside", name="other-name"), job("e", "done", labels={}, cwd="/x"),
              job("f", "paused", reason="paused for dev work (secret-name)"), job("g", "queued", reason="behind other-name"), job("h", "paused"))
    jobs, others = shown(root, *listed)
    assert [j["id"] for j in jobs] == ["a", "b", "f", "g", "h"] and others == 2
    assert [j["reason"] for j in jobs[2:]] == ["paused for other work", None, None]
    text = json.dumps(jobs)
    assert "secret" not in text and "other-name" not in text and str(root) not in text and "cwd" not in text


def test_the_command_is_the_user_configs_alone(root, tmp_path, monkeypatch, capsys):  # noqa: F811
    mark = tmp_path / "ran"
    with (root / "pawtrace.yaml").open("a") as fh:
        fh.write(f"\njobs: [touch, {mark}]\n")
    v = jcall(capsys, root, "jobs")[1]
    assert not mark.exists() and v["sources"][0]["runner"] is False and v["sources"][0]["known"]
    cfg = tmp_path / "cfg/pawtrace"
    cfg.mkdir(parents=True)
    f = tmp_path / "jobs.json"
    f.write_text(doc(job("a")))
    (cfg / "ui.yaml").write_text(f"jobs: {f}\n")
    assert [j["id"] for j in jcall(capsys, root, "jobs")[1]["sources"][0]["jobs"]] == ["a"]
    (cfg / "ui.yaml").write_text(f"projects: {{proj: {{jobs: [touch, {mark}]}}}}\njobs: [cat, {f}]\n")
    assert len(jcall(capsys, root, "jobs")[1]["sources"][0]["jobs"]) == 1 and not mark.exists()


def test_a_slow_or_broken_runner_keeps_the_last_answer(root, tmp_path):  # noqa: F811
    f = tmp_path / "jobs.json"
    f.write_text(doc(job("a")))
    clock = [0.0]
    src = jb.Source(f, clock=lambda: clock[0])
    proj = Project.load(root / "pawtrace.yaml")
    look = lambda: jb.view(proj, [root], src)["sources"][0]
    first = look()
    assert first["pending"] and not first["known"] and first["problem"] is None  # nothing waits for the answer
    until(lambda: look()["known"])
    f.write_text("oops")
    clock[0] += 60
    look()
    got = until(lambda: (x := look())["problem"] and x)
    assert not got["known"] and got["at"] == NOW and [j["id"] for j in got["jobs"]] == ["a"]

    t = time.time()
    with pytest.raises(jb.JobsError, match="no answer in 0.3 s"):
        jb.ask(["sh", "-c", "sleep 30 & sleep 30"], 0.3)
    assert time.time() - t < 5
    for argv, why in ((["/no/such/runner"], "no runner where"), (["/"], "can't be started"), (["sh", "-c", "echo hi; exit 3"], "exit code 3"), (["echo", "hi"], "isn't JSON")):
        with pytest.raises(jb.JobsError, match=why):
            jb.ask(argv)


def test_a_job_that_vanishes_is_stopped_with_an_unknown_result(root, tmp_path):  # noqa: F811
    f = tmp_path / "jobs.json"
    src = jb.Source(f)

    def now(src, *jobs):
        src.projects.add("proj")
        f.write_text(doc(*jobs))
        src.refresh()
        return {j["id"]: (j["state"], j["reason"]) for j in jb.view(Project.load(root / "pawtrace.yaml"), [root], src)["sources"][0]["jobs"]}

    local = job("mine", labels={}, cwd=str(root))
    now(src, job("a"), job("b", "queued"), job("c"), local, job("x", labels={"project": "other"}, name="other-name"))
    assert now(src, job("c", "done")) == {"c": ("done", None), "a": ("stopped", "unknown result"), "b": ("stopped", "unknown result"), "mine": ("stopped", "unknown result")}
    f.write_text("")  # no answer isn't an empty one
    src.refresh()
    assert src.problem and len(src.answer["jobs"]) == 5
    assert now(src, job("a"), job("c", "done"))["a"] == ("running", None)  # it's back
    again = jb.Source(f)  # the machine came back up, and with it a new server
    assert now(again)["a"] == ("stopped", "unknown result") and "a" in now(again)
    kept = next(Path(os.environ["PAWTRACE_STATE_DIR"]).glob("jobs-seen-*.json"))
    assert str(root) not in kept.read_text() and "other" not in kept.read_text() and kept.stat().st_mode & 0o77 == 0


def test_an_answer_that_fails_is_not_an_empty_one(root):  # noqa: F811
    src = jb.Source(["sh", "-c", "exit 1"])
    src.refresh()
    s = jb.view(Project.load(root / "pawtrace.yaml"), [root], src)["sources"][0]
    assert not s["known"] and "exit code 1" in s["problem"] and s["others"] is None


def test_odd_but_right_values():
    (j,) = jb.parse(doc(job(progress={"done": 41.5, "total": 100}, gpu=None, position=None, exit_code=None)))["jobs"]
    assert j["progress"] == {"done": 41.5, "total": 100}


# -- records -----------------------------------------------------------------------------------------------


def test_a_run_shows_while_it_goes_and_changes_nothing(root, capsys, monkeypatch):  # noqa: F811
    seen = []
    from pawtrace.panel import Panel

    real = Panel.run
    monkeypatch.setattr(Panel, "run", lambda self, *a, **k: (seen.append(act.records()), Path(os.environ["PAWTRACE_PROGRESS"]).write_text("412/1000\n") if len(seen) == 2 else None,
                                                              seen.append(act.records()), real(self, *a, **k))[3])
    args = ("run", "p1", "--config", "adopted", "--seed", "0", "--seed", "1")
    code, out = jcall(capsys, root, *args)
    (r,) = seen[0]
    assert (r["state"], r["paper"], r["panel"], r["seeds"], r["by"], r["name"]) == ("running", "demo", "demo/p1", [0, 1], "Ada Example", "p1 · 2 seeds")
    assert r["progress"] == {"done": 0, "total": 2} and seen[2][0]["progress"] == {"done": 1, "total": 2}
    (r,) = act.records()
    assert r["state"] == "done" and "PAWTRACE_PROGRESS" not in os.environ
    assert subprocess.run(["git", "-C", str(root), "status", "--porcelain", "--", "."], capture_output=True, text=True).stdout.count("activity") == 0
    # the same run with recording impossible: the same ids and the same verdicts
    monkeypatch.setattr(Panel, "run", real)
    blocked = Path(os.environ["PAWTRACE_STATE_DIR"]) / "blocked"
    blocked.write_text("a file, not a folder")
    monkeypatch.setenv("PAWTRACE_STATE_DIR", str(blocked))
    code2, out2 = jcall(capsys, root, *args)
    assert code2 == code and [(x["run"].split("+")[0], x["report"]) for x in out2["runs"]] == [(x["run"].split("+")[0], x["report"]) for x in out["runs"]]


def test_a_run_that_raises_has_failed(root, capsys, monkeypatch):  # noqa: F811
    from pawtrace.panel import Panel, PanelError

    def boom(*_a, **_k):
        raise PanelError("no")

    monkeypatch.setattr(Panel, "run", boom)
    assert jcall(capsys, root, "run", "p1", "--config", "adopted")[0] == 2
    assert [r["state"] for r in act.records()] == ["failed"]


def test_job_passes_everything_through(root):  # noqa: F811
    p = start(root, "--paper", "demo", "--task", "t-1", "--name", "a sweep", "--", sys.executable, "-c",
              "import sys,os; print(sys.stdin.read().upper()); print('err', file=sys.stderr); print(sys.argv[1:]); sys.exit(7)", "--project", "x y", "--")
    out, err = p.communicate(b"abc")
    assert (p.returncode, out.decode().split("\n")[:2], err) == (7, ["ABC", "['--project', 'x y', '--']"], b"err\n")
    (r,) = act.records()
    assert (r["state"], r["exit_code"], r["task"], r["name"], r["by"]) == ("failed", 7, "demo/t-1", "a sweep", "Ada Example")
    assert "sys.stdin" not in "".join(f.read_text() for f in act.folder().iterdir())  # no command line is kept
    for argv, code in ((["/no/such/command"], 127), ([str(root)], 126)):
        assert start(root, "--", *argv).wait() == code
    assert start(root).wait() == 2


def test_job_passes_signals_through(root):  # noqa: F811
    script = "import signal,time,sys,os\nsignal.signal(signal.SIGUSR1, lambda *_: sys.exit(5))\nopen(os.environ['PAWTRACE_PROGRESS'],'w').write('1/4')\ntime.sleep(60)"
    for sig, want in ((signal.SIGUSR1, 5), (signal.SIGTERM, -signal.SIGTERM), (signal.SIGINT, None)):
        p = start(root, "--paper", "demo", "--", sys.executable, "-c", script)
        until(lambda: any(r["state"] == "running" and r["progress"] == {"done": 1, "total": 4} for r in act.records()))
        p.send_signal(sig)
        p.communicate(timeout=20)
        assert p.returncode == want or want is None and p.returncode in (-signal.SIGINT, 1), (sig, p.returncode)
        assert not [r for r in act.records() if r["state"] == "running"]


def test_job_runs_even_when_it_cant_be_recorded(root, tmp_path):  # noqa: F811
    blocked = tmp_path / "blocked"
    blocked.write_text("")
    p = start(root, "--", "echo", "hi", PAWTRACE_STATE_DIR=str(blocked))
    out, err = p.communicate()
    assert p.returncode == 0 and out == b"hi\n" and b"the run goes on" in err
    p = subprocess.run([sys.executable, "-c", "import sys; from pawtrace.cli import main; sys.exit(main())", "job", "--", "echo", "hi"], cwd=tmp_path, capture_output=True)
    assert p.returncode == 0 and p.stdout == b"hi\n"  # not even in a project


def test_a_crash_does_not_run_forever(root):  # noqa: F811
    p = start(root, "--paper", "demo", "--", "sleep", "60")
    f = until(lambda: next((f for f in act.folder().glob("*.json") if "child" in json.loads(f.read_text())), None))
    p.kill()
    p.wait()
    assert act.records()[0]["state"] == "running"  # the command itself goes on
    child = json.loads(f.read_text())["child"]
    os.kill(child, signal.SIGSTOP)
    until(lambda: act.records()[0]["state"] == "paused")
    os.kill(child, signal.SIGKILL)
    r = until(lambda: next((r for r in act.records() if r["state"] == "stopped"), None))
    assert (r["state"], r["reason"], r["active_s"], r["ended_at"]) == ("stopped", "unknown result", None, None)
    # a pid used again by another process, or a power cut in between: still gone
    rec = json.loads(f.read_text())
    rec.update(child=None, state="running", why=None)
    f.write_text(json.dumps({**rec, "pid": os.getpid()}))
    assert act.records()[0]["state"] == "stopped"
    f.write_text(json.dumps({**rec, "pid": os.getpid(), "pid_start": act.process(os.getpid())[0]}))
    assert act.records()[0]["state"] == "running"
    f.write_text(json.dumps({**rec, "pid": os.getpid(), "pid_start": act.process(os.getpid())[0], "boot": "another"}))
    assert act.records()[0]["state"] == "stopped"


def test_a_crash_long_ago_still_shows_once_its_noticed():
    r = record()
    rec = json.loads(r.path.read_text())
    r.path.write_text(json.dumps({**rec, "pid": 2**22 + 1}))
    os.utime(r.path, (1, 1))
    record()  # tidies up, but not that
    assert [x["state"] for x in act.records() if x["id"] == r.id] == ["stopped"] == [x["state"] for x in act.records() if x["id"] == r.id]
    os.utime(r.path, (1, 1))
    assert not [x for x in act.records() if x["id"] == r.id]


def test_another_machines_records_are_left_alone():
    r = record()
    r.path.write_text(json.dumps({**json.loads(r.path.read_text()), "host": "elsewhere"}))
    os.utime(r.path, (1, 1))
    record()
    assert r.path.exists() and r.id not in {x["id"] for x in act.records()}


def test_progress_added_line_by_line():
    r = record()
    r.progress_file.write_text("".join(f"{i}/5000\n" for i in range(1, 3001)))
    assert act.records()[0]["progress"] == {"done": 3000, "total": 5000}


def test_a_signal_to_the_whole_group_arrives_once(root, tmp_path):  # noqa: F811
    log = tmp_path / "log"
    script = f"import signal,time,os\nf=open({str(log)!r},'a',buffering=1)\nsignal.signal(signal.SIGTERM, lambda *_: f.write('term\\n'))\nf.write('up\\n')\nend=time.time()+60\nwhile time.time()<end: time.sleep(0.05)"
    code = "import sys; from pawtrace.cli import main; sys.exit(main())"
    p = subprocess.Popen([sys.executable, "-c", code, "job", "--project", str(root), "--", sys.executable, "-c", script], start_new_session=True)
    try:
        until(lambda: log.exists() and "up" in log.read_text())
        assert os.getpgid(p.pid) == p.pid != os.getpgrp()  # its own group: nothing else is in it
        for n in (1, 2):
            os.killpg(p.pid, signal.SIGTERM)
            until(lambda: log.read_text().count("term") == n)
            time.sleep(0.4)
            assert log.read_text().count("term") == n
        for n in (3, 4):
            p.send_signal(signal.SIGTERM)  # to the wrapper alone: passed on
            until(lambda: log.read_text().count("term") == n)
    finally:
        os.killpg(p.pid, signal.SIGKILL)
        p.wait()


def test_no_signal_is_lost_under_nohup(root, tmp_path):  # noqa: F811
    """A hangup that the wrapper ignores mustn't make it think the next signal went to everyone."""
    ready = tmp_path / "ready"
    code = "import signal,sys; signal.signal(signal.SIGHUP, signal.SIG_IGN); from pawtrace.cli import main; sys.exit(main())"
    p = subprocess.Popen([sys.executable, "-c", code, "job", "--project", str(root), "--", "sh", "-c", f"touch {ready}; exec sleep 60"], start_new_session=True)
    try:
        until(ready.exists)
        os.killpg(p.pid, signal.SIGHUP)
        time.sleep(0.3)
        assert p.poll() is None
        p.send_signal(signal.SIGTERM)
        assert p.wait(10) == -signal.SIGTERM
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()


def test_a_runner_that_leaves_something_holding_its_output(tmp_path):
    t = time.time()
    with pytest.raises(jb.JobsError, match="no answer"):
        jb.ask([sys.executable, "-c", "import subprocess; subprocess.Popen(['sleep','3'], start_new_session=True)"], 1)
    assert time.time() - t < 2.5
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(jb.JobsError, match="can't be read"):
        jb.ask(tmp_path / "pipe")


def test_what_the_shell_opened_reaches_the_command(root, tmp_path):  # noqa: F811
    code = "import sys; from pawtrace.cli import main; sys.exit(main())"
    out = subprocess.run(["bash", "-c", f'"$0" -c "$1" job --project "$2" -- cat <(echo hello); "$0" -c "$1" job --project "$2" -- sh -c "echo x >&9" 9>{tmp_path}/lock',
                          sys.executable, code, str(root)], capture_output=True, text=True)
    assert out.stdout == "hello\n" and out.returncode == 0 and (tmp_path / "lock").read_text() == "x\n"


def test_old_records_go_and_running_ones_stay():
    old, going = record(), record()
    old.end("done", 0)
    for r in (old, going):
        os.utime(r.path, (1, 1))
    assert [r["id"] for r in act.records()] == [going.id]
    new = record()
    assert {f.stem for f in act.folder().glob("*.json")} == {going.id, new.id}
    assert act.folder().stat().st_mode & 0o77 == 0 and new.path.stat().st_mode & 0o77 == 0


# -- seen twice ------------------------------------------------------------------------------------------------


def test_a_run_inside_a_runners_job_shows_once(root):  # noqa: F811
    record(runner_job="unit-1")
    jobs, others = shown(root, job("unit-1", "paused", labels={}, name="their name for it"), job("unit-2", labels={}))
    (j,) = jobs
    assert (j["state"], j["paper"], j["name"], j["by"], j["runs"]) == ("paused", "demo", "p1 · seed 0", "Ada Example", None) and others == 1
    assert "their name" not in json.dumps(jobs)
    foreign = job("unit-1", labels={"project": "secret", "paper": "secret-paper", "by": "Secret Person", "task": "secret/t"}, name="secret-name")
    for r in act.folder().glob("*.json"):
        r.write_text(r.read_text().replace("unit-1", "secret-unit"))
    (j,), others = shown(root, {**foreign, "id": "secret-unit"})
    assert "secret" not in json.dumps(j).lower() and (j["paper"], j["by"], others) == ("demo", "Ada Example", 0)
    for r in act.folder().glob("*.json"):
        r.write_text(r.read_text().replace("secret-unit", "unit-1"))
    # the runner's own labels win; what they leave out the run fills in
    (j,), _ = shown(root, job("unit-1", labels={"project": "proj", "by": "Bo Sample"}, name="sweep"))
    assert (j["by"], j["paper"], j["name"]) == ("Bo Sample", "demo", "sweep")


def test_many_runs_in_one_job_are_one_line_with_a_count(root):  # noqa: F811
    runs = [record(runner_job="unit-1", seeds=[i], name=f"p1 · seed {i}") for i in range(30)]
    for r in runs[:20]:
        r.end("done", 0)
    runs[20].end("failed", 1)
    (j,), _ = shown(root, job("unit-1", progress={"done": 21, "total": 30}))
    assert j["runs"] == {"total": 30, "running": 9, "failed": 1, "done": 20} and j["state"] == "running" and j["progress"]["total"] == 30
    (j,), _ = shown(root)  # the runner is away: still one line
    assert j["runs"]["total"] == 30 and j["state"] == "running" and j["paper"] == "demo" and j["by"] == "Ada Example"


def test_runs_inside_pawtrace_job_are_one_line(root):  # noqa: F811
    outer = record(kind="job", name="a sweep", panel=None, task="demo/t-1", runner_job="unit-1")
    for i in range(3):
        record(parent=outer.id, seeds=[i], runner_job="unit-1")
    outer2 = record(kind="job", name="alone", panel=None)
    record(parent=outer2.id)
    jobs, _ = shown(root)
    assert sorted((j["name"], (j["runs"] or {}).get("total")) for j in jobs) == [("a sweep", 3), ("alone", None)]
    (a, b), _ = shown(root, job("unit-1", labels={}))
    assert (a["task"], a["runs"]["total"], a["state"]) == ("demo/t-1", 3, "running") and b["name"] == "alone" and b["panel"] == "demo/p1"


def test_a_runners_job_started_by_pawtrace_job(root):  # noqa: F811
    outer = record(kind="job", name="a sweep", panel=None)
    record(parent=outer.id, runner_job="unit-1")
    for listed in ((), (job("unit-1", "queued", labels={}),)):  # also while the runner hasn't answered
        (j,), others = shown(root, *listed)
        assert j["name"] == "a sweep" and others == 0 and j["state"] == ("queued" if listed else "running")
    record(parent=outer.id, runner_job="unit-2")
    (j,), _ = shown(root, job("unit-1", labels={}), job("unit-2", labels={}))
    assert j["name"] == "a sweep" and j["runs"]["total"] == 2


def test_an_answer_that_stopped_moving_is_not_known(root, tmp_path):  # noqa: F811
    f = tmp_path / "jobs.json"
    f.write_text(doc(job("a"), at="2026-01-01T00:00:00+00:00"))
    src = jb.Source(f)
    src.refresh()
    s = jb.view(Project.load(root / "pawtrace.yaml"), [root], src)["sources"][0]
    assert not s["known"] and s["at"].startswith("2026-01-01") and len(s["jobs"]) == 1


def test_the_runners_id_comes_from_the_variable_the_user_names(root, tmp_path, monkeypatch):  # noqa: F811
    cfg = tmp_path / "cfg/pawtrace"
    cfg.mkdir(parents=True)
    (cfg / "ui.yaml").write_text("jobs_id: MY_JOB\n")
    proj = Project.load(root / "pawtrace.yaml")
    monkeypatch.setenv("MY_JOB", "unit-9")
    assert act.facts(proj, kind="run", by=None, agent=None)["runner_job"] == "unit-9"
    (cfg / "ui.yaml").write_text("[")
    monkeypatch.setenv("PAWTRACE_RUNNER_JOB", "unit-8")
    assert act.facts(proj, kind="run", by=None, agent=None)["runner_job"] == "unit-8"


def test_progress_is_passed_on_to_the_runner(root, tmp_path, monkeypatch):  # noqa: F811
    cfg, theirs = tmp_path / "cfg/pawtrace", tmp_path / "theirs"
    cfg.mkdir(parents=True)
    (cfg / "ui.yaml").write_text("jobs_id: MY_JOB\njobs_progress: MY_PROGRESS\n")
    monkeypatch.setenv("MY_PROGRESS", str(theirs))
    outside = record(count={"done": 0, "total": 3})
    assert not theirs.exists()  # not in a runner's job
    theirs.write_text("")
    one = record(runner_job="unit-1", count={"done": 0, "total": 3})
    assert theirs.read_text() == "0/3"
    one.update(count={"done": 1, "total": 3})
    assert theirs.read_text() == "1/3" and one.progress_file == theirs
    theirs.write_text("41/90")  # the panel's own word
    one.update(count={"done": 2, "total": 3})
    assert theirs.read_text() == "41/90"
    get = lambda r: next(x["progress"] for x in act.records() if x["id"] == r.id)
    assert get(one) == {"done": 41, "total": 90}
    one.end("done", 0)
    two = record(runner_job="unit-1", count={"done": 0, "total": 7})
    assert theirs.read_text() == "0/7" and get(one) == {"done": 41, "total": 90}
    inner = record(runner_job="unit-1", parent=two.id, count={"done": 0, "total": 5})
    two.end("done", 0)
    theirs.write_text("7/900")  # the script around it counts
    three = record(runner_job="unit-1", count={"done": 0, "total": 2})
    three.end("done", 0)
    assert theirs.read_text() == "7/900" and get(three) == {"done": 0, "total": 2} and inner.progress_file != theirs and outside.shared is None


# -- the server --------------------------------------------------------------------------------------------------


def test_the_page_gets_its_jobs_without_waiting(serve, root, tmp_path):  # noqa: F811
    srv = serve(jobs=["sh", "-c", "sleep 20"])
    t = time.time()
    code, v = ask(srv, "/api/jobs?co=0")
    assert code == 200 and time.time() - t < 5 and v["sources"][0]["pending"]
    f = tmp_path / "jobs.json"
    f.write_text(doc(job("a", labels={}, cwd=str(root))))
    srv = serve(jobs=str(f))
    got = until(lambda: (s := ask(srv, "/api/jobs")[1]["sources"][0])["known"] and s)
    assert [j["id"] for j in got["jobs"]] == ["a"] and got["host"] == "box"
    assert ask(serve(), "/api/jobs")[1]["sources"][0]["runner"] is False
