"""The guided figure check: ``figures:`` entries, the digitizer's step list, comparing a person's
trace with the gate thresholds read off the same figure, and writing (only) the decision a person
clicks into the panel YAML, comments and all."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import yaml

from pawtrace import provenance as pv
from pawtrace.data import Series
from pawtrace.digitize.command import build_session
from pawtrace.digitize.core import DigitizeError
from pawtrace.digitize.guide import GuideError, edit_gate_text, suggest, waiting_compare, yaml_num
from pawtrace.gates.library import OPS
from pawtrace.panel import Panel
from pawtrace.project import Project
from test_digitize_server import CAL, _args, _json, _post, make_project, px_of, serve  # noqa: F401

PANEL = """\
# a comment at the top that must survive
panel: fig3
outputs:
  psd_off: {kind: curve, x: "frequency (Hz)", y: "PSD, stimulation off"}
metrics:
  peak: {op: window_stat, of: run.psd_off, stat: max, lo: 20, hi: 30}
  bg: {op: window_stat, of: run.psd_off, stat: median, lo: 5, hi: 100}
  contrast: {op: ratio, a: peak, b: bg}
  level_c: {op: value_at, of: run.power_curve, x: 2.5}
gates:
  narrow:
    check: at_least
    value: contrast
    min: 5   # keep this comment
    why: "Fig. 9H by eye: about 30x"
    source: {from: figure, figure: "Fig. 9H", method: by-eye, by: agent, read: 30}
    added: 2026-11-06
    history: []

  level:
    check: in_range
    value: peak
    lo: 1.0
    hi: 40.0
    why: "Fig. 9H: peak about 10"
    source: {from: figure, figure: "Fig. 9H", method: by-eye, by: agent, read: 10}
    added: 2026-11-06
    history: []
  dir:
    check: greater_than
    a: peak
    b: bg
    source: {from: figure, figure: "Fig. 9H", method: by-eye, by: agent}
  near_c:
    check: in_range
    value: level_c
    lo: 0.02
    hi: 0.25
    source: {from: figure, figure: "Fig. 9C", method: by-eye, by: agent, read: 0.09}
    history: []
figure:
  image: IMAGE
figures:
  "Fig. 9H":
    view: [0, 0, 4, 3]
    x: {ticks: [0, 100], label: "Frequency (Hz)"}
    y: {ticks: [0, 40]}
    series:
      psd_off: "the grey line"
  "Fig. 9C":
    series: {power: {trace: "the dots", kind: scatter}}
    metrics:
      level_c: {op: value_at, of: trace.power, x: 2.5}
"""

OFF = [(5, 1), (20, 2), (25, 20), (30, 2), (60, 1), (100, 1)]  # peak 20, median(5..100) 1.5 -> contrast 13.3


@pytest.fixture
def proj(tmp_path: Path):
    root, png, _ = make_project(tmp_path)
    spec = root / "papers" / "demo" / "spec.yaml"
    s = yaml.safe_load(spec.read_text())
    s["rights"]["rules"]["ai_tools"] = "allowed"
    spec.write_text(yaml.safe_dump(s, sort_keys=False))
    (root / "papers" / "demo" / "panels" / "fig3.yaml").write_text(PANEL.replace("IMAGE", str(png)))
    return root


def panel_text(root: Path) -> str:
    return (root / "papers" / "demo" / "panels" / "fig3.yaml").read_text()


def session(root: Path, figure: str = "Fig. 9H", **kw):
    return build_session(_args(panel="demo/fig3", figure=figure, project=str(root), **kw))


def save_trace(srv, points, name="psd_off", kind="curve") -> dict:
    state = {"calibration": CAL, "series": [{"name": name, "kind": kind, "points": [{"px": px_of(x, y)} for x, y in points]}]}
    return _json(_post(srv, "/api/save", {"state": state, "image_size": [4, 3]}))


# -- the step list -------------------------------------------------------------------


def test_guided_session_opens_on_the_figure_with_steps(proj):
    sess = session(proj)
    assert sess.out == proj / "papers" / "demo" / "digitization" / "fig9h.json"  # the gates' default file
    assert sess.figure.info["view"] == [0.0, 0.0, 4.0, 3.0]
    g = sess.describe()["guide"]
    assert g["figure"] == "Fig. 9H" and g["compare"] is True
    assert g["x"]["ticks"] == [0.0, 100.0] and g["y"]["ticks"] == [0.0, 40.0]
    (s,) = g["series"]
    assert s["name"] == "psd_off" and s["trace"] == "the grey line" and s["kind"] == "curve"
    assert s["where"] == ["20–30 Hz", "5–100 Hz"]  # where the gates' metrics read it, in the x label's unit
    assert sorted(x["gate"] for x in g["gates"]) == ["dir", "level", "narrow"]
    assert sess.describe()["saved"] is False


def test_guide_series_default_to_the_run_series_the_gates_read(proj):
    p = proj / "papers" / "demo" / "panels" / "fig3.yaml"
    p.write_text(p.read_text().replace('    series:\n      psd_off: "the grey line"\n', ""))
    (s,) = session(proj).guide["series"]
    assert s["name"] == "psd_off" and s["trace"] == "PSD, stimulation off"  # from outputs:


def test_unknown_figure_is_refused(proj):
    with pytest.raises(DigitizeError, match="no figure 'Fig. 1'"):
        session(proj, figure="Fig. 1")


# -- compare and decide ------------------------------------------------------------------


def test_compare_then_accept_and_keep(proj, serve):
    srv = serve(session(proj, by="A Person"))
    save_trace(srv, OFF)
    cmp = _json(_post(srv, "/api/compare", {}))
    rows = {r["gate"]: r for r in cmp["rows"]}
    assert rows["narrow"]["trace"] == pytest.approx(20 / 1.5, rel=1e-3)
    assert rows["narrow"]["passes"] is True
    assert rows["narrow"]["suggest"] == {"min": pytest.approx(2.22)}  # 5 * 13.3 / 30, three digits
    assert rows["level"]["suggest"] == {"lo": pytest.approx(2.0), "hi": pytest.approx(80.0)}
    assert rows["dir"]["suggest"] is None and rows["dir"]["passes"] is True
    assert rows["dir"]["trace"] == {"a": pytest.approx(20.0), "b": pytest.approx(1.5)}
    assert cmp["can_decide"] is True

    before = panel_text(proj)
    res = _json(_post(srv, "/api/decide", {"gate": "narrow", "action": "accept", "thresholds": {"min": 2.22},
                                           "panel_sha256": cmp["panel_sha256"], "digitization_sha256": cmp["digitization_sha256"]}))
    after = panel_text(proj)
    assert after.startswith("# a comment at the top that must survive\n")
    assert "    min: 2.22   # keep this comment\n" in after
    changed = [ln for ln in after.splitlines() if ln not in before.splitlines()]
    assert len(changed) == 4  # min, source, history: (was []), its one item
    g = yaml.safe_load(after)["gates"]["narrow"]
    assert g["min"] == 2.22
    assert g["source"]["by"] == "human" and g["source"]["method"] == "digitize"
    assert g["source"]["digitization"] == "papers/demo/digitization/fig9h.json"
    (h,) = g["history"]
    assert h["change"] == "thresholds" and h["from"] == {"min": 5.0} and h["to"] == {"min": 2.22}
    assert h["by"] == "human" and h["name"] == "A Person" and h["read"] == 30
    assert h["digitization_sha256"] == cmp["digitization_sha256"]
    assert {r["gate"]: r["decided"] is not None for r in res["compare"]["rows"]} == {"narrow": True, "level": False, "dir": False}

    _json(_post(srv, "/api/decide", {"gate": "level", "action": "keep"}))
    lv = yaml.safe_load(panel_text(proj))["gates"]["level"]
    assert lv["lo"] == 1.0 and lv["hi"] == 40.0 and lv["source"]["by"] == "agent"
    assert lv["history"][-1]["change"] == "kept"
    _json(_post(srv, "/api/decide", {"gate": "dir", "action": "keep"}))  # no history: key yet → added
    assert yaml.safe_load(panel_text(proj))["gates"]["dir"]["history"][0]["change"] == "kept"

    states = {it.name: it.state for it in pv.panel_items(Panel.load(Project.find(proj), "demo/fig3")) if it.kind == "gate"}
    assert states["narrow"] == "human" and states["level"] == "reviewed" and states["near_c"] == "pending"


def test_decide_refusals(proj, serve):
    srv = serve(session(proj))
    save_trace(srv, OFF)
    cmp = _json(_post(srv, "/api/compare", {}))
    status, _, body = _post(srv, "/api/decide", {"gate": "narrow", "action": "accept", "thresholds": {"max": 1}})
    assert status == 400 and b"isn't one of its thresholds" in body
    status, _, body = _post(srv, "/api/decide", {"gate": "level", "action": "accept", "thresholds": {"lo": 5, "hi": 4}})
    assert status == 400 and b"lo must be below hi" in body
    status, _, body = _post(srv, "/api/decide", {"gate": "near_c", "action": "keep"})
    assert status == 400 and b"wasn't read off" in body
    status, _, body = _post(srv, "/api/decide", {"gate": "narrow", "action": "keep", "panel_sha256": "0" * 64})
    assert status == 400 and b"changed since" in body
    # numbers edited by hand after the save: no longer the person's trace
    out = proj / "papers" / "demo" / "digitization" / "fig9h.json"
    doc = json.loads(out.read_text())
    doc["series"]["psd_off"]["xy"]["y"][0] = 99
    out.write_text(json.dumps(doc))
    assert _post(srv, "/api/decide", {"gate": "narrow", "action": "keep"})[0] == 409   # not what this page shows
    srv = serve(session(proj))
    status, _, body = _post(srv, "/api/decide", {"gate": "narrow", "action": "keep"})
    assert status == 400 and b"edited after it was saved" in body
    assert "history: []" in panel_text(proj) and cmp["rows"]


def test_agent_sessions_cannot_decide(proj, serve):
    srv = serve(session(proj, agent=True))
    save_trace(srv, OFF)
    assert _json(_post(srv, "/api/compare", {}))["can_decide"] is False
    status, _, body = _post(srv, "/api/decide", {"gate": "narrow", "action": "keep"})
    assert status == 400 and b"only a person" in body


def test_figure_metric_overrides_read_the_trace(proj, serve):
    sess = session(proj, figure="Fig. 9C")
    assert sess.out.name == "fig9c.json"
    assert sess.guide["series"][0] == {"name": "power", "kind": "scatter", "trace": "the dots", "labels": None,
                                       "where": ["x = 2.5"]}
    srv = serve(sess)
    save_trace(srv, [(0, 10), (50, 4)], name="power", kind="scatter")  # CAL: value_at x=2.5 -> 9.7
    (row,) = _json(_post(srv, "/api/compare", {}))["rows"]
    assert row["gate"] == "near_c" and row["trace"] == pytest.approx(9.7)
    assert row["passes"] is False and row["suggest"] == {"lo": pytest.approx(2.16), "hi": pytest.approx(26.9)}


def test_waiting_compare_and_carrying_on(proj, serve):
    srv = serve(session(proj))
    save_trace(srv, OFF[:3])
    p = Project.find(proj)
    (w,) = waiting_compare(p)
    assert w["figure"] == "Fig. 9H" and sorted(w["gates"]) == ["dir", "level", "narrow"]
    assert w["start"] == {"mode": "new", "panel": "demo/fig3", "figure": "Fig. 9H", "out": "papers/demo/digitization/fig9h.json"}

    again = session(proj)  # the saved trace is the person's own: carry on with it
    pre = again.describe()["preload"]
    assert [len(s["points"]) for s in pre["series"]] == [3] and again.describe()["saved"] is True
    srv2 = serve(again)
    save_trace(srv2, OFF)
    doc = json.loads((proj / "papers" / "demo" / "digitization" / "fig9h.json").read_text())
    assert doc["series"]["psd_off"]["n"] == 6 and len(doc["meta"]["history"]) == 1
    for gid in ("narrow", "level", "dir"):
        _json(_post(srv2, "/api/decide", {"gate": gid, "action": "keep"}))
    assert waiting_compare(p) == []


def test_review_queue_items_carry_a_start(proj):
    items = pv.group_gates(pv.panel_items(Panel.load(Project.find(proj), "demo/fig3")))
    starts = sorted((it.figure, json.dumps(it.to_json()["start"], sort_keys=True)) for it in items if it.state == "pending")
    assert [f for f, _ in starts] == ["Fig. 9C", "Fig. 9H"]
    assert json.loads(starts[1][1]) == {"mode": "new", "panel": "demo/fig3", "figure": "Fig. 9H",
                                        "out": "papers/demo/digitization/fig9h.json"}
    assert "--figure 'Fig. 9H'" in next(it for it in items if it.figure == "Fig. 9H").command()


# -- pieces --------------------------------------------------------------------------------


def test_suggest_keeps_the_margin():
    assert suggest("at_least", {"min": 5.0}, 30, 15) == {"min": 2.5}
    assert suggest("in_range", {"lo": -0.15, "hi": 0.15}, 0.0, 0.05) == {"lo": pytest.approx(-0.1), "hi": pytest.approx(0.2)}
    assert suggest("at_least", {"min": 5.0}, None, 15) is None
    assert suggest("greater_than", {}, 1, 2) is None


def test_yaml_num_reads_back_as_the_same_number():
    for v in (2.22, 1e-08, 3.0e-7, 5.0, -0.15, 1e20, 123456.0):
        assert yaml.safe_load(f"v: {yaml_num(v)}")["v"] == v


def test_edit_gate_text_refuses_what_it_cant_edit_safely():
    flow = "gates:\n  g: {check: at_least, value: v, min: 1}\n"
    with pytest.raises(GuideError, match="edit it by hand"):
        edit_gate_text(flow, "g", set_vals={"min": 2}, source=None, history={"date": "x"})
    inline = "gates:\n  g:\n    check: at_least\n    min: 1\n    history: [{a: 1}]\n"
    with pytest.raises(GuideError, match="inline"):
        edit_gate_text(inline, "g", set_vals={}, source=None, history={"date": "x"})
    listed = "gates:\n  g:\n    check: at_least\n    min: 1\n    history:\n      - {a: 1}\nmetrics: {}\n"
    out = edit_gate_text(listed, "g", set_vals={"min": 2.0}, source=None, history={"b": 2})
    assert yaml.safe_load(out) == {"gates": {"g": {"check": "at_least", "min": 2.0, "history": [{"a": 1}, {"b": 2}]}}, "metrics": {}}


def test_fold_abs_pools_both_sides():
    s = Series(x=np.array([-4.0, -2.0, 0.0, 1.0, 3.0]), y=np.array([1.0, 3.0, 10.0, 6.0, 2.0]))
    f = OPS["fold_abs"].fn(of=s)
    assert list(f.xf) == [0.0, 1.0, 2.0, 3.0, 4.0]
    # |x|=1: right 6, left interp(-1) = 6.5 -> 6.25; |x|=4: only the left side reaches -> 1
    assert list(f.y) == pytest.approx([10.0, 6.25, 3.5, (2.0 + 2.0) / 2, 1.0])


def test_source_read_must_be_a_number():
    with pytest.raises(pv.SourceError, match="read must be a number"):
        pv.parse_source({"from": "figure", "figure": "F", "method": "by-eye", "by": "agent", "read": "about 3"})


def test_review_numbers_entries_and_start_checks_the_number(proj, capsys):
    from test_runs_cli import call

    code, out, _ = call(capsys, "review", "--project", str(proj))
    assert code == 0 and "[1] demo/fig3" in out and "[2] demo/fig3" in out and "--start N" in out
    code, out, err = call(capsys, "review", "--project", str(proj), "--start", "9")
    assert code != 0 and "the queue has 2 entries" in (out + err)


def test_windows_follow_a_bound_run_series(proj):
    p = proj / "papers" / "demo" / "panels" / "fig3.yaml"
    p.write_text(p.read_text().replace('    series:\n      psd_off: "the grey line"\n',
                                       '    series:\n      signed: "the line"\n    metrics:\n      run.psd_off: {op: fold_abs, of: trace.signed}\n'))
    (s,) = session(proj).guide["series"]
    assert s["name"] == "signed" and s["where"] == ["±20–30 Hz", "±5–100 Hz"]
