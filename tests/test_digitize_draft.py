"""AI drafts of a figure (``pawtrace digitize --draft`` and the page's button): who may ask, what the model is
told, that a draft never goes over a person's work, that nothing counts until a person has reviewed it, and the
two plain-code checks. The plots are made up here; the "model" is a small script that answers from a file."""
from __future__ import annotations

import base64
import io
import json
import shlex
import sys
import time
from pathlib import Path

import numpy as np
import pytest
import yaml

from pawtrace import cli
from pawtrace import provenance as pv
from pawtrace.digitize import checks, draft
from pawtrace.digitize.command import build_session
from pawtrace.digitize.core import DigitizeError
from pawtrace.digitize.guide import waiting_compare
from pawtrace.panel import Panel
from pawtrace.project import Project
from test_digitize_server import SPEC, _args, _json, _post, _req, serve  # noqa: F401

Image = pytest.importorskip("PIL.Image")
ImageDraw = pytest.importorskip("PIL.ImageDraw")

W, H = 700, 500
BOX = (80, 40, 660, 440)  # the axes: x 0..10 along the bottom, y 0..1 up the side


def at(x: float, y: float) -> list[float]:
    return [BOX[0] + 58.0 * x, BOX[3] - 400.0 * y]


def curve(x):
    return 0.5 + 0.35 * np.sin(np.asarray(x) * 1.1)


def other(x):
    return 0.15 + 0.03 * np.asarray(x)


def plot(ticks: bool = True, dashed: bool = False, second: bool = False) -> bytes:
    im = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(im)
    d.rectangle(BOX, outline="black", width=2)
    if ticks:
        for i in range(0, 11, 2):
            d.line([*at(i, 0), at(i, 0)[0], BOX[3] + 8], fill="black", width=2)
        for v in (0, 0.25, 0.5, 0.75, 1):
            d.line([BOX[0] - 8, at(0, v)[1], *at(0, v)], fill="black", width=2)
    lines = [(curve, (200, 30, 30))] + ([(other, (30, 60, 200))] if second else [])
    for f, colour in lines:
        x = np.linspace(0.1, 9.9, 900)
        p = [tuple(at(a, b)) for a, b in zip(x, f(x))]
        for i in range(0, len(p) - 1, 20):
            d.line(p[i:i + (12 if dashed else 21)], fill=colour, width=3)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


GOOD = [at(x, float(curve(x))) for x in np.linspace(0.1, 9.9, 60)]
CLICKS = {"x1": at(0, 0), "x2": at(10, 0), "y1": at(0, 0), "y2": at(0, 1)}


def state(points=GOOD, clicks=None, name="line", **more) -> dict:
    c = {**CLICKS, **(clicks or {})}
    axis = lambda a, hi: {"scale": "linear", "points": [{"px": c[a + "1"], "value": 0}, {"px": c[a + "2"], "value": hi}]}  # noqa: E731
    return {"calibration": {"x": axis("x", 10), "y": axis("y", 1)},
            "series": [{"name": name, "kind": "curve", "points": [{"px": list(p)} for p in points]},
                       *({"name": n, "kind": "curve", "points": [{"px": list(p)} for p in v]} for n, v in more.items())]}


PANEL = """\
panel: fig3
outputs:
  line: {kind: curve}
metrics:
  top: {op: window_stat, of: run.line, stat: max, lo: 0, hi: 10}
gates:
  secretgate:
    check: in_range
    value: top
    lo: 0.7312
    hi: 0.9468
    why: "about 0.8519 by eye, WHYNOTE"
    source: {from: figure, figure: "Fig. 1", method: by-eye, by: agent, read: 0.8519}
    history: []
figure:
  image: IMAGE
figures:
  "Fig. 1":
    x: {ticks: [0, 10], label: "Time (s)"}
    y: {ticks: [0, 1], label: "Level"}
    series:
      line: "the red line"
"""

FAKE = """\
import json, sys, pathlib
here = pathlib.Path(__file__).parent
req = json.load(sys.stdin)
n = len(list(here.glob("asked-*.json")))
(here / f"asked-{n}.json").write_text(json.dumps(req))
if (here / "hold").exists():
    import time
    while (here / "hold").exists(): time.sleep(0.02)
print((here / "reply.json").read_text())
"""


class Model:
    """The stand-in for a draft command, and what it was asked."""

    def __init__(self, folder: Path):
        self.dir = folder
        folder.mkdir()
        (folder / "fake.py").write_text(FAKE)
        self.cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(folder / 'fake.py'))}"
        self.answer({"line": GOOD})

    def answer(self, series: dict, axes=None, text=None) -> None:
        k = draft.SEND / max(W, H)
        up = lambda p: [p[0] * k, p[1] * k]  # noqa: E731
        obj = {"axes": {n: up(p) for n, p in (axes or CLICKS).items()}, "series": {n: [up(p) for p in v] for n, v in series.items()}}
        (self.dir / "reply.json").write_text(json.dumps({"text": text or f"Here:\n{json.dumps(obj)}", "model": "made-up-1", "effort": "low", "tokens": 4321}))

    @property
    def asked(self) -> list[dict]:
        return [json.loads(p.read_text()) for p in sorted(self.dir.glob("asked-*.json"))]


@pytest.fixture
def model(tmp_path, monkeypatch):
    monkeypatch.delenv("PAWTRACE_DRAFT_CMD", raising=False)
    monkeypatch.delenv("PAWTRACE_DRAFT_LOCAL", raising=False)
    return Model(tmp_path / "model")


@pytest.fixture
def proj(tmp_path):
    root = tmp_path / "proj"
    (root / "papers" / "demo" / "panels").mkdir(parents=True)
    (root / "pawtrace.yaml").write_text("pawtrace: 1\nname: t\nprofile: minimal\n")
    (tmp_path / "fig.png").write_bytes(plot())
    (root / "papers" / "demo" / "panels" / "fig3.yaml").write_text(PANEL.replace("IMAGE", str(tmp_path / "fig.png")))
    rule(root, "allowed")
    return root


def rule(root: Path, ai, paper="demo", **rights) -> None:
    s = json.loads(json.dumps(SPEC))
    s["paper"]["id"] = paper
    s["rights"].update(rights)
    if ai is None:
        del s["rights"]["rules"]["ai_tools"]
    else:
        s["rights"]["rules"]["ai_tools"] = ai
    d = root / "papers" / paper
    d.mkdir(parents=True, exist_ok=True)
    (d / "spec.yaml").write_text(yaml.safe_dump(s, sort_keys=False))


def out_of(root: Path) -> Path:
    return root / "papers" / "demo" / "digitization" / "fig1.json"


def run_cli(root: Path, *more: str) -> int:
    return cli.main(["digitize", "--project", str(root), "--panel", "demo/fig3", "--figure", "Fig. 1", *more])


def session(root: Path, model: Model | None = None, **kw):
    return build_session(_args(panel="demo/fig3", figure="Fig. 1", project=str(root), draft_cmd=model.cmd if model else None, **kw))


ASK = {"axes": {"x": {"ticks": [0, 10], "scale": "linear"}, "y": {"ticks": [0, 1], "scale": "linear"}},
       "series": [{"name": "line", "kind": "curve", "trace": "the red line"}]}


def wait(srv) -> dict:
    for _ in range(500):
        job = _json(_req(srv, "GET", f"/api/ai-draft?t={srv.session.token}"))
        if job["state"] != "running":
            return job
        time.sleep(0.02)
    raise AssertionError("no answer")


# -- who may ask ---------------------------------------------------------------------


@pytest.mark.parametrize("ai, rights, says", [
    ("never", {}, "ai_tools is never"),
    (None, {}, "not set, which counts as never"),
    ("sometimes", {}, "counts as never"),
    ("local-only", {}, "local-only"),
    ("allowed", {"access": "under-review"}, "under review"),
])
def test_refused_before_the_image_is_opened(proj, model, monkeypatch, capsys, ai, rights, says):
    rule(proj, ai, **rights)
    monkeypatch.setattr("pawtrace.digitize.command.Figure.load", lambda *a, **k: pytest.fail("the image was opened"))
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 2
    err = capsys.readouterr().err
    assert says in err and "by hand" in err
    assert not model.asked and not out_of(proj).exists()


def test_refused_without_a_spec_or_a_paper(proj, model, tmp_path):
    (proj / "papers" / "demo" / "spec.yaml").unlink()
    with pytest.raises(DigitizeError, match="no spec.yaml"):
        session(proj, model, draft=True)
    with pytest.raises(DigitizeError, match="which paper"):
        build_session(_args(image=str(tmp_path / "fig.png"), out=str(tmp_path / "o.json"), draft=True, draft_cmd=model.cmd, project=str(proj)))


def test_another_papers_figure_keeps_its_own_rule(proj, model, tmp_path):
    rule(proj, "never", paper="closed")
    inside = proj / "papers" / "closed" / "fig.png"
    inside.write_bytes(plot())
    ask = dict(paper="demo", out=str(tmp_path / "o.json"), draft=True, draft_cmd=model.cmd, project=str(proj))
    with pytest.raises(DigitizeError, match="another paper.*closed"):
        build_session(_args(image=str(inside), **ask))
    (proj / "papers" / "closed" / "panels").mkdir()   # outside its folder, but named by one of its panels
    named = tmp_path / "elsewhere.png"
    named.write_bytes(plot())
    (proj / "papers" / "closed" / "panels" / "p.yaml").write_text(f"figures:\n  A: {{image: {named}}}\n")
    with pytest.raises(DigitizeError, match="another paper.*closed"):
        build_session(_args(image=str(named), **ask))


def test_local_only_needs_a_local_command(proj, model):
    rule(proj, "local-only")
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd, "--draft-local") == 0
    assert len(model.asked) == 1


def test_the_page_asks_the_rule_again(proj, model, serve):  # noqa: F811
    srv = serve(session(proj, model))
    assert _json(_req(srv, "GET", f"/api/session?t={srv.session.token}"))["ai"]["refused"] is None
    rule(proj, "never")
    status, _, body = _post(srv, "/api/ai-draft", ASK)
    assert status == 400 and b"never" in body and not model.asked
    assert "never" in _json(_req(srv, "GET", f"/api/session?t={srv.session.token}"))["ai"]["refused"]


def test_off_without_a_command(proj, model, serve, capsys):  # noqa: F811
    assert run_cli(proj, "--draft") == 2
    assert "no draft command" in capsys.readouterr().err
    srv = serve(session(proj))
    ai = _json(_req(srv, "GET", f"/api/session?t={srv.session.token}"))["ai"]
    assert ai["on"] is False and ai["made"] is None
    status, _, body = _post(srv, "/api/ai-draft", ASK)
    assert status == 400 and b"no draft command" in body


# -- what the model is told, and what comes back -------------------------------------------


def test_the_request_holds_only_ticks_and_series(proj, model):
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 0
    req = model.asked[0]
    assert set(req) == {"protocol", "system", "prompt", "image"}
    assert '"x2": 10 on the x axis' in req["prompt"] and "the red line" in req["prompt"] and "Time (s)" in req["prompt"]
    for secret in ("0.7312", "0.9468", "0.8519", "secretgate", "WHYNOTE", "in_range", "demo", "Fig. 1"):
        assert secret not in req["prompt"] + req["system"]
    im = Image.open(io.BytesIO(base64.b64decode(req["image"]["base64"])))
    assert max(im.size) == draft.SEND and not im.info


def test_the_page_cannot_slip_more_into_the_prompt(proj, model, serve):  # noqa: F811
    srv = serve(session(proj, model))
    body = json.loads(json.dumps(ASK))
    body["series"][0].update(where=["0.7312"], points=[[1, 2]], read=0.8519)
    body["axes"]["x"]["label"] = "0.9468"
    body["gates"] = "secretgate"
    _json(_post(srv, "/api/ai-draft", body))
    assert wait(srv)["state"] == "done"
    assert not any(s in model.asked[0]["prompt"] for s in ("0.7312", "0.8519", "0.9468", "secretgate"))


def test_a_draft_lands_where_the_figure_is(proj, model):
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 0
    doc = json.loads(out_of(proj).read_text())
    s = doc["series"]["line"]["xy"]
    assert np.abs(np.array(s["y"]) - curve(s["x"])).max() < 0.005
    dig = doc["meta"]["digitization"]
    assert dig["by"] == "agent" and dig["method"] == "ai-draft"
    assert {k: dig["draft"][k] for k in ("model", "effort", "tokens", "series")} == {"model": "made-up-1", "effort": "low", "tokens": 4321, "series": ["line"]}
    assert dig["draft"]["date"]


@pytest.mark.parametrize("text, says", [
    ("I can't read this", "no axes and series"),
    ('{"axes": {"x1": [1, 2]}, "series": {"line": [[1, 2]]}}', "X2"),
    ('{"axes": {"x1": [9999, 2], "x2": [1, 2], "y1": [1, 2], "y2": [1, 2]}, "series": {}}', "outside the figure"),
    ('{"axes": {"x1": [NaN, 2], "x2": [1, 2], "y1": [1, 2], "y2": [1, 2]}, "series": {}}', "finite"),
    ('{"axes": {"x1": [1, 2], "x2": [9, 2], "y1": [1, 2], "y2": [1, 9]}, "series": {"other": [[1, 2]]}}', "nothing usable"),
])
def test_a_bad_answer_saves_nothing(proj, model, capsys, text, says):
    model.answer({}, text=text)
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 2
    assert says in capsys.readouterr().err
    assert not out_of(proj).exists()


def test_the_last_answer_counts():
    a = draft.read_answer('{"axes": {}, "series": {"a": 1}} no, better: {"axes": {}, "series": {"a": 2}} {"note": 1}')
    assert a["series"] == {"a": 2}


# -- never over a person's work -----------------------------------------------------------


def test_never_over_a_saved_file(proj, model, serve, capsys):  # noqa: F811
    srv = serve(session(proj, model))
    _json(_post(srv, "/api/save", {"state": state()}))   # a person's own trace
    before = out_of(proj).read_bytes()
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd, "--force") == 2
    assert "never goes over a saved file" in capsys.readouterr().err
    status, _, body = _post(srv, "/api/ai-draft", ASK)
    assert status == 400 and b"never goes over" in body
    assert out_of(proj).read_bytes() == before and not model.asked


def test_a_trace_saved_while_the_draft_is_on_its_way_wins(proj, model, serve):  # noqa: F811
    srv = serve(session(proj, model))
    (model.dir / "hold").touch()
    _json(_post(srv, "/api/ai-draft", ASK))
    status, _, body = _post(srv, "/api/ai-draft", ASK)
    assert status == 400 and b"already on its way" in body
    _json(_post(srv, "/api/save", {"state": state()}))
    (model.dir / "hold").unlink()
    job = wait(srv)
    assert job["state"] == "failed" and "never goes over" in job["error"]
    doc = json.loads(out_of(proj).read_text())
    assert doc["meta"]["digitization"]["by"] == "human" and "draft" not in doc["meta"]["digitization"]


def test_a_file_that_appears_during_a_cli_draft_stays(proj, model):
    sess = session(proj, model, agent=True, draft=True)
    out_of(proj).parent.mkdir(parents=True, exist_ok=True)
    out_of(proj).write_text('{"series": {}, "mine": 1}')
    with pytest.raises(ValueError):
        sess.draft_now(ASK["axes"], ASK["series"])
    assert json.loads(out_of(proj).read_text())["mine"] == 1


# -- nothing counts until a person has reviewed it ---------------------------------------------


def gate_state(root: Path) -> tuple[str, str]:
    p = Panel.load(Project.find(root), "demo/fig3")
    it = next(i for i in pv.panel_items(p) if i.name == "secretgate")
    return it.state, it.detail


def test_a_draft_counts_only_after_a_persons_review(proj, model, serve):  # noqa: F811
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 0
    panel = lambda: Panel.load(Project.find(proj), "demo/fig3")  # noqa: E731
    st, detail = gate_state(proj)
    assert st == "pending" and "AI draft (made-up-1, effort low" in detail
    assert pv.run_blockers(panel()) and pv.freeze_blockers(panel())
    assert waiting_compare(Project.find(proj)) == []

    srv = serve(session(proj))   # a person opens the same figure: the draft is there, labelled
    d = _json(_req(srv, "GET", f"/api/session?t={srv.session.token}"))
    assert d["ai"]["made"]["model"] == "made-up-1" and d["ai"]["reviewed"] is False
    assert len(d["preload"]["series"][0]["points"]) == len(GOOD)
    # saved without the tick: still a draft, and the compare step has nothing to say
    assert _json(_post(srv, "/api/save", {"state": state()}))["reviewed"] is False
    assert gate_state(proj)[0] == "pending" and pv.run_blockers(panel())
    for path, body in (("/api/compare", {}), ("/api/decide", {"gate": "secretgate", "action": "keep"})):
        status, _, msg = _post(srv, path, body)
        assert status == 400 and b"AI draft" in msg

    assert _json(_post(srv, "/api/save", {"state": state(), "reviewed": True}))["reviewed"] is True
    doc = json.loads(out_of(proj).read_text())
    assert doc["meta"]["review"]["reviewed_by"] == "human" and doc["meta"]["digitization"]["draft"]["model"] == "made-up-1"
    assert gate_state(proj)[0] == "reviewed" and not pv.run_blockers(panel())
    assert waiting_compare(Project.find(proj))[0]["gates"] == ["secretgate"]
    row = _json(_post(srv, "/api/compare", {}))["rows"][0]
    assert row["trace"] == pytest.approx(0.85, abs=0.01)
    _json(_post(srv, "/api/decide", {"gate": "secretgate", "action": "accept", "thresholds": {"lo": 0.8, "hi": 0.9}}))
    assert panel().cfg["gates"]["secretgate"]["source"]["by"] == "agent"   # so the file goes on deciding
    assert gate_state(proj)[0] == "reviewed" and waiting_compare(Project.find(proj)) == []

    doc["series"]["line"]["xy"]["y"][3] += 0.1   # numbers changed by hand afterwards
    out_of(proj).write_text(json.dumps(doc))
    assert gate_state(proj)[0] == "pending"


def test_an_agent_cannot_sign_off_a_draft(proj, model, serve):  # noqa: F811
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 0
    srv = serve(session(proj, agent=True))
    _json(_post(srv, "/api/save", {"state": state(), "reviewed": True}))
    assert json.loads(out_of(proj).read_text())["meta"]["review"]["reviewed_by"] == "agent"
    assert gate_state(proj)[0] == "pending"
    person = serve(session(proj))
    _json(_post(person, "/api/save", {"state": state(), "reviewed": True}))
    assert gate_state(proj)[0] == "reviewed"
    with pytest.raises(DigitizeError, match="already exists"):   # and an agent doesn't reopen a checked one
        session(proj, agent=True)


def test_a_reviewed_draft_reopens_unticked_when_the_figure_changed(proj, model, serve, tmp_path):  # noqa: F811
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 0
    _json(_post(serve(session(proj)), "/api/save", {"state": state(), "reviewed": True}))
    assert session(proj).describe()["ai"]["reviewed"] is True
    (tmp_path / "fig.png").write_bytes(plot(second=True))
    d = session(proj).describe()
    assert d["preload"] is None and d["ai"]["reviewed"] is False and d["ai"]["made"]


def test_negative_ticks(proj, model, tmp_path):
    out = tmp_path / "o.json"
    assert cli.main(["digitize", str(tmp_path / "fig.png"), "--project", str(proj), "--paper", "demo", "--out", str(out), "--draft",
                     "--draft-cmd", model.cmd, "--x-ticks=0,10", "--y-ticks=-80,40", "--trace", "line=the red line"]) == 0
    assert '"y1": -80 on the y axis' in model.asked[0]["prompt"]


def test_a_draft_asked_for_on_the_page_is_labelled_too(proj, model, serve):  # noqa: F811
    srv = serve(session(proj, model))
    _json(_post(srv, "/api/ai-draft", ASK))
    job = wait(srv)
    assert job["state"] == "done" and job["result"]["axes"]["x2"] == pytest.approx(CLICKS["x2"], abs=0.02)
    assert not out_of(proj).exists()   # nothing on disk until the person saves
    _json(_post(srv, "/api/save", {"state": state()}))
    assert gate_state(proj)[0] == "pending"


def test_a_draft_used_as_a_reference_waits_too(proj, model, serve):  # noqa: F811
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 0
    f = proj / "papers" / "demo" / "panels" / "fig3.yaml"
    f.write_text(f.read_text() + "references:\n  paper: {path: papers/demo/digitization/fig1.json, format: curves-json, series: line, source: text}\n")
    ref = lambda: pv.reference_items(Panel.load(Project.find(proj), "demo/fig3"))[0].state  # noqa: E731
    assert ref() == "pending"
    srv = serve(build_session(_args(review=("demo/fig3", "paper"), project=str(proj))))
    placed = _json(_req(srv, "GET", f"/api/session?t={srv.session.token}"))
    assert placed["ai"]["made"]
    for reviewed, want in ((False, "pending"), (True, "reviewed")):
        _json(_post(srv, "/api/save", {"state": state(), "reviewed": reviewed}))
        assert ref() == want
    assert json.loads(out_of(proj).read_text())["meta"]["digitization"]["draft"]["model"] == "made-up-1"


# -- the checks -------------------------------------------------------------------------


def kinds(res: dict, kind: str) -> list[dict]:
    return [f for f in res["flags"] if f["kind"] == kind]


@pytest.mark.parametrize("dashed", [False, True])
@pytest.mark.parametrize("second", [False, True])
def test_a_good_trace_has_no_flags(dashed, second):
    more = {"other": [at(x, float(other(x))) for x in (0.1, 9.9)]} if second else {}
    res = checks.run_checks(plot(dashed=dashed, second=second), state(**more))
    assert res["flags"] == [] and all(c["ran"] for c in res["checks"])


@pytest.mark.parametrize("click, shift", [("x1", (9, 0)), ("x2", (-7, 0)), ("y1", (0, -6)), ("y2", (0, 10))])
def test_ticks_off_the_mark_are_flagged(click, shift):
    bad = [CLICKS[click][0] + shift[0], CLICKS[click][1] + shift[1]]
    res = checks.run_checks(plot(), state(clicks={click: bad}))
    assert [f["click"] for f in kinds(res, "tick")] == [click]
    assert res["flags"][0]["nearest"][0 if click[0] == "x" else 1] == pytest.approx(CLICKS[click][0 if click[0] == "x" else 1], abs=2)


def test_ticks_that_cant_be_found_are_said_to_be_unchecked():
    res = checks.run_checks(plot(ticks=False), state())
    got = {c["axis"]: c for c in res["checks"] if c["check"] == "ticks"}
    assert not got["x"]["ran"] and "tick marks" in got["x"]["why"] and not got["y"]["ran"]


def test_a_stretch_cut_across_is_flagged_both_ways():
    cut = [p for p in GOOD if not at(1, 0)[0] < p[0] < at(4, 0)[0]]
    res = checks.run_checks(plot(), state(cut))
    for kind in ("missed", "off-line"):
        assert kinds(res, kind)
        for f in kinds(res, kind):
            assert f["series"] == "line" and f["box"][0] >= at(0.7, 0)[0] and f["box"][2] <= at(4.3, 0)[0]


def test_a_trace_that_stops_early_is_flagged():
    res = checks.run_checks(plot(second=True), state([p for p in GOOD if p[0] < at(7, 0)[0]]))
    (f,) = kinds(res, "missed")
    assert f["box"][0] == pytest.approx(at(7, 0)[0], abs=15) and f["box"][2] == pytest.approx(at(9.9, 0)[0], abs=10)


def test_a_line_missed_past_a_crossing_is_flagged():
    cross = lambda x: 0.95 - 0.09 * np.asarray(x)  # noqa: E731
    im = Image.open(io.BytesIO(plot())).convert("RGB")
    ImageDraw.Draw(im).line([tuple(at(0.1, float(cross(0.1)))), tuple(at(9.9, float(cross(9.9))))], fill=(30, 60, 200), width=3)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    hit = next(x for x in np.linspace(4, 9, 500) if curve(x) > cross(x)) if curve(4) < cross(4) else 2.0
    res = checks.run_checks(buf.getvalue(), state(other=[at(0.1, float(cross(0.1))), at(hit - 1, float(cross(hit - 1)))]))
    missed = [f for f in kinds(res, "missed") if f["series"] == "other"]
    assert missed and max(f["box"][2] for f in missed) > at(9.5, 0)[0]


def test_checks_that_cant_run_say_so(monkeypatch):
    s = state()
    s["series"].append({"name": "dots", "kind": "scatter", "points": [{"px": at(1, 1)}]})
    by = {c.get("series"): c for c in checks.run_checks(plot(), s)["checks"]}
    assert not by["dots"]["ran"] and "scatter" in by["dots"]["why"]
    blank = checks.run_checks(plot(), state([at(2, 0.95), at(8, 0.95)]))
    assert [c["ran"] for c in blank["checks"] if c["check"] == "line"] == [False]
    data = plot()
    monkeypatch.setitem(sys.modules, "PIL", None)
    res = checks.run_checks(data, s)
    assert res["flags"] == [] and not any(c["ran"] for c in res["checks"]) and "Pillow" in res["checks"][0]["why"]


def test_no_flags_is_never_called_right(proj, model, capsys):
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 0
    out = capsys.readouterr().out
    assert "DRAFT, not checked by a person" in out and "doesn't make the draft right" in out
    assert "made-up-1, effort low, 4321 tokens" in out


def test_checks_over_http(proj, serve):  # noqa: F811
    srv = serve(session(proj))
    res = _json(_post(srv, "/api/checks", {"state": state([p for p in GOOD if p[0] < at(7, 0)[0]])}))
    assert kinds(res, "missed")
    assert _post(srv, "/api/checks", {"state": {"calibration": {}}})[0] == 400


def test_the_package_names_no_provider():
    """pawtrace calls no model itself: the command is the person's, and no provider appears in the code."""
    src = Path(draft.__file__).parent
    text = "".join(p.read_text().lower() for p in src.rglob("*") if p.suffix in (".py", ".html"))
    assert not [w for w in ("claude", "anthropic", "openai", "gemini", "api_key") if w in text]
