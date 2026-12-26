"""Finishing the review of an agent's trace: accepted as it was, or corrected, and what the file says about it."""
from __future__ import annotations

import json

import pytest

from pawtrace.digitize.core import DigitizeError
from test_digitize_draft import (ASK, CLICKS, GOOD, _args, _json, _post, _req, at, build_session, gate_state, model, out_of,  # noqa: F401
                                 proj, run_cli, serve, session, state, wait)


def opened(srv) -> dict:
    return _json(_req(srv, "GET", f"/api/session?t={srv.session.token}"))


def page_state(d: dict) -> dict:
    """What the page would send for a trace it opened and nobody touched."""
    return {"calibration": d["preload"]["calibration"], "series": [
        {"name": s["name"], "kind": s["kind"], "color": s["color"], "points": s["points"]} for s in d["preload"]["series"]]}


def review(root) -> dict:
    return json.loads(out_of(root).read_text())["meta"]["review"]


@pytest.fixture
def drafted(proj, model):  # noqa: F811
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 0
    return proj


NONE = {"moved": 0, "added": 0, "removed": 0, "axes_moved": False}


def test_accepted_unchanged(drafted, serve):  # noqa: F811
    srv = serve(session(drafted, by="Ada"))
    st = page_state(opened(srv))
    st["series"][0]["color"] = [1, 2, 3, 255]   # a pen colour isn't a change
    info = _json(_post(srv, "/api/save", {"state": st, "looks_good": True, "spots": {"flagged": 2, "opened": 2}, "hidden": ["line"]}))
    assert info["reviewed"] and info["outcome"] == "accepted-unchanged"
    rev = review(drafted)
    assert (rev["reviewed_by"], rev["name"], rev["complete"], rev["began_as"], rev["changes"]) == ("human", "Ada", True, "ai-draft", NONE)
    assert rev["spots"] == {"flagged": 2, "opened": 2} and rev["hidden"] == ["line"]
    assert json.loads(out_of(drafted).read_text())["meta"]["digitization"]["draft"]["model"] == "made-up-1"
    assert gate_state(drafted)[0] == "reviewed"
    # opened again it's reviewed, and a re-save (another colour) keeps what the review said
    srv = serve(session(drafted, by="Ada"))
    d = opened(srv)
    assert d["ai"]["reviewed"]
    _json(_post(srv, "/api/save", {"state": page_state(d), "reviewed": True}))
    assert review(drafted)["spots"] == {"flagged": 2, "opened": 2} and review(drafted)["outcome"] == "accepted-unchanged"


def test_corrected_counts_what_changed(drafted, serve):  # noqa: F811
    srv = serve(session(drafted))
    st = page_state(opened(srv))
    pts = st["series"][0]["points"]
    pts[3]["px"] = [pts[3]["px"][0] + 80, pts[3]["px"][1]]   # past its neighbours, so the saved order changes
    pts[4]["px"] = [pts[4]["px"][0], pts[4]["px"][1] + 5]
    del pts[10]
    pts += [{"px": at(5.01, 0.2)}, {"px": at(5.02, 0.2)}, {"px": at(5.03, 0.2)}]
    status, _, body = _post(srv, "/api/save", {"state": st, "looks_good": True})
    assert status == 400 and b"aren't the agent's" in body and gate_state(drafted)[0] == "pending"
    _json(_post(srv, "/api/save", {"state": st, "reviewed": True}))
    rev = review(drafted)
    assert rev["outcome"] == "corrected" and rev["began_as"] == "ai-draft"
    assert rev["changes"] == {"moved": 2, "added": 3, "removed": 1, "axes_moved": False}


@pytest.mark.parametrize("what", ["click", "value", "scale"])
def test_moved_axes_are_a_correction_but_no_moved_points(drafted, serve, what):  # noqa: F811
    srv = serve(session(drafted))
    st = page_state(opened(srv))
    x = st["calibration"]["x"]
    if what == "click":
        x["points"][1]["px"] = [x["points"][1]["px"][0] - 6, x["points"][1]["px"][1]]
    elif what == "value":
        x["points"][1]["value"] = 12
    else:
        x["points"][0]["value"], x["scale"] = 1, "log"
    _json(_post(srv, "/api/save", {"state": st, "reviewed": True}))
    assert review(drafted)["changes"] == {**NONE, "axes_moved": True} and review(drafted)["outcome"] == "corrected"


def test_series_renamed_added_removed_and_kind(drafted, serve):  # noqa: F811
    srv = serve(session(drafted))
    st = page_state(opened(srv))
    st["series"][0].update(name="red", kind="scatter")
    st["series"].append({"name": "mine", "kind": "curve", "points": [{"px": at(1, 0.1)}, {"px": at(2, 0.1)}]})
    st["series"].append({"name": "empty", "kind": "curve", "points": []})   # nothing in it: not a change
    _json(_post(srv, "/api/save", {"state": st, "reviewed": True}))
    assert review(drafted)["changes"] == {**NONE, "added": 2, "series_added": ["mine"], "series_renamed": {"line": "red"}, "kinds_changed": ["red"]}
    srv = serve(session(drafted))
    st["series"] = [st["series"][1]]
    _json(_post(srv, "/api/save", {"state": st, "reviewed": True}))
    assert review(drafted)["changes"] == {**NONE, "added": 2, "removed": len(GOOD), "series_added": ["mine"], "series_removed": ["line"]}


def test_edits_saved_for_later_still_count_when_the_review_is_finished(drafted, serve):  # noqa: F811
    srv = serve(session(drafted))
    st = page_state(opened(srv))
    st["series"][0]["points"][4]["px"][1] += 5
    del st["series"][0]["points"][0]
    assert _json(_post(srv, "/api/save", {"state": st}))["reviewed"] is False
    assert "outcome" not in review(drafted) and gate_state(drafted)[0] == "pending"

    srv = serve(session(drafted))   # another day: nothing touched, and it's still not the agent's trace
    d = opened(srv)
    assert d["ai"]["base"]["series"]["line"]["n"] == len(GOOD)
    assert _post(srv, "/api/save", {"state": page_state(d), "looks_good": True})[0] == 400
    _json(_post(srv, "/api/save", {"state": page_state(d), "reviewed": True}))
    assert review(drafted)["outcome"] == "corrected" and review(drafted)["changes"] == {**NONE, "moved": 1, "removed": 1}


def test_an_agents_session_can_never_accept(drafted, serve):  # noqa: F811
    srv = serve(session(drafted, agent=True))
    d = opened(srv)
    assert d["ai"]["agent"]
    status, _, body = _post(srv, "/api/save", {"state": page_state(d), "looks_good": True, "reviewed": True})
    assert status == 400 and b"only a person" in body
    _json(_post(srv, "/api/save", {"state": page_state(d), "reviewed": True}))
    assert "outcome" not in review(drafted) and gate_state(drafted)[0] == "pending"


def test_a_persons_own_trace_has_nothing_to_accept(proj, serve):  # noqa: F811
    srv = serve(session(proj))
    assert opened(srv)["ai"]["base"] is None
    assert _post(srv, "/api/save", {"state": state(), "looks_good": True})[0] == 400
    _json(_post(srv, "/api/save", {"state": state()}))
    assert "review" not in json.loads(out_of(proj).read_text())["meta"]


def test_a_draft_made_on_the_page(proj, model, serve):  # noqa: F811
    model.answer({"line": GOOD[::-1]})
    srv = serve(session(proj, model))
    _json(_post(srv, "/api/ai-draft", ASK))
    res = wait(srv)["result"]
    assert res["base"]["began_as"] == "ai-draft" and res["series"][0]["points"][0]["was"] == "0@line"
    assert res["series"][0]["points"][0]["px"] == pytest.approx(GOOD[0], abs=0.5)
    st = state()
    st["calibration"] = srv.session.base.axes
    st["series"] = [{**res["series"][0], "points": [dict(p) for p in res["series"][0]["points"]]}]
    st["series"][0]["points"][2]["px"] = at(1, 0.9)
    _json(_post(srv, "/api/save", {"state": st}))
    # the draft itself was never saved, so the file keeps it: a later session still compares to it
    doc = json.loads(out_of(proj).read_text())
    assert len(doc["meta"]["history"]) == 1 and doc["meta"]["history"][0]["meta"]["digitization"]["by"] == "agent"
    srv = serve(session(proj))
    _json(_post(srv, "/api/save", {"state": page_state(opened(srv)), "reviewed": True}))
    assert review(proj)["changes"] == {**NONE, "moved": 1}


def test_a_second_draft_joins_the_first(proj, model, serve):  # noqa: F811
    srv = serve(session(proj, model))
    _json(_post(srv, "/api/ai-draft", ASK))
    wait(srv)
    axes = json.loads(json.dumps(srv.session.base.axes))
    model.answer({"two": GOOD[:20]}, axes={**CLICKS, "x1": at(0.2, 0)})
    _json(_post(srv, "/api/ai-draft", {**ASK, "series": [{"name": "two", "kind": "curve", "trace": "the other"}]}))
    wait(srv)
    base = srv.session.base
    assert set(base.series) == {"line", "two"} and base.axes == axes
    pts = lambda n: [{"px": p, "was": f"{i}@{n}"} for i, p in enumerate(base.series[n]["px"])]  # noqa: E731
    st = {"calibration": axes, "series": [{"name": n, "kind": "curve", "points": pts(n)} for n in ("line", "two")]}
    _json(_post(srv, "/api/save", {"state": st}))
    srv = serve(session(proj))
    assert _json(_post(srv, "/api/save", {"state": page_state(opened(srv)), "looks_good": True}))["outcome"] == "accepted-unchanged"


# -- an agent's earlier trace, opened with --review ----------------------------------------


@pytest.fixture
def reference(proj):  # noqa: F811
    """A reference an agent read by eye, with no pixels: the person sets the axes and its points are placed."""
    (proj / "papers" / "demo" / "ref.json").write_text(json.dumps({"series": {"line": {"x": [1, 2, 3], "y": [0.2, 0.4, 0.6]}}}))
    f = proj / "papers" / "demo" / "panels" / "fig3.yaml"
    f.write_text(f.read_text() + "references:\n  paper: {path: papers/demo/ref.json, series: line, "
                                 "source: {from: figure, figure: 'Fig. 1', method: by-eye, by: agent}}\n")
    return proj


def ref_session(root, **kw):
    return build_session(_args(review=("demo/fig3", "paper"), project=str(root), **kw))


def placed(srv) -> list[dict]:
    return _json(_post(srv, "/api/place", {"calibration": state()["calibration"]}))["series"]["line"]


def ref_state(points: list[dict]) -> dict:
    return {"calibration": state()["calibration"], "series": [{"name": "line", "kind": "curve", "points": points}]}


def test_an_agents_reference(reference, serve):  # noqa: F811
    f = reference / "papers" / "demo" / "ref.json"
    srv = serve(ref_session(reference))
    assert opened(srv)["ai"]["base"]["began_as"] == "agent-trace" and opened(srv)["ai"]["base"]["axes"] is None
    pts = placed(srv)
    assert [p["was"] for p in pts] == ["0@line", "1@line", "2@line"] and not any(p.get("edited") for p in pts)
    assert _json(_post(srv, "/api/save", {"state": ref_state(pts), "looks_good": True}))["outcome"] == "accepted-unchanged"
    rev = json.loads(f.read_text())["meta"]["review"]
    assert rev["began_as"] == "agent-trace" and rev["changes"] == NONE and rev["complete"]
    assert opened(serve(ref_session(reference)))["ai"]["reviewed"]


def test_an_agents_reference_corrected_over_two_sittings(reference, serve):  # noqa: F811
    f = reference / "papers" / "demo" / "ref.json"
    srv = serve(ref_session(reference))
    pts = placed(srv)
    pts[1].update(px=at(2, 0.5), moved=True)
    _json(_post(srv, "/api/save", {"state": ref_state(pts)}))
    srv = serve(ref_session(reference))
    pts = opened(srv)["preload"]["series"][0]["points"]
    assert [bool(p.get("edited")) for p in pts] == [False, True, False]
    assert _post(srv, "/api/save", {"state": ref_state(pts), "looks_good": True})[0] == 400
    _json(_post(srv, "/api/save", {"state": ref_state(pts[:2]), "reviewed": True}))
    rev = json.loads(f.read_text())["meta"]["review"]
    assert rev["outcome"] == "corrected" and rev["changes"] == {**NONE, "moved": 1, "removed": 1}


def test_a_reference_with_no_source_keeps_the_tick(reference, serve):  # noqa: F811
    f = reference / "papers" / "demo" / "panels" / "fig3.yaml"
    f.write_text(f.read_text().replace(", source: {from: figure, figure: 'Fig. 1', method: by-eye, by: agent}", ""))
    assert ref_session(reference).base is None
    f.write_text(f.read_text().replace("series: line}", "series: line, source: {from: figure, figure: 'Fig. 1', method: digitize, by: human}}"))
    assert ref_session(reference).base is None


def test_junk_about_spots_is_dropped(drafted, serve):  # noqa: F811
    srv = serve(session(drafted))
    _json(_post(srv, "/api/save", {"state": page_state(opened(srv)), "looks_good": True, "spots": {"flagged": "<b>", "opened": 1}, "hidden": [3]}))
    assert "spots" not in review(drafted) and "hidden" not in review(drafted)
    with pytest.raises(DigitizeError):
        srv.session.build({"state": {"calibration": {}}, "looks_good": True})


@pytest.fixture
def bars(proj):  # noqa: F811
    """A CSV of bar heights an agent read: labels, no places along x, and no history once it's saved as JSON."""
    (proj / "papers" / "demo" / "bars.csv").write_text("label,rate\nA,0.3\nB,0.61234567\n")
    f = proj / "papers" / "demo" / "panels" / "fig3.yaml"
    f.write_text(f.read_text() + "references:\n  paper: {path: papers/demo/bars.csv, format: table-csv, series: rate, options: {value: rate}, "
                                 "source: {from: figure, figure: 'Fig. 1', method: by-eye, by: agent}}\n")
    return proj


def to_json(root) -> None:
    f = root / "papers" / "demo" / "panels" / "fig3.yaml"
    f.write_text(f.read_text().replace("bars.csv, format: table-csv, series: rate, options: {value: rate}", "bars.json, format: curves-json, series: rate"))


@pytest.mark.parametrize("finished", [True, False])
def test_a_csv_reopened_as_json_is_still_the_agents(bars, serve, finished):  # noqa: F811
    srv = serve(ref_session(bars))
    (name, pts), = _json(_post(srv, "/api/place", {"calibration": state()["calibration"]}))["series"].items()
    st = {"calibration": state()["calibration"], "series": [{"name": name, "kind": "bars", "points": pts}]}
    _json(_post(srv, "/api/save", {"state": st, "looks_good": finished}))
    to_json(bars)
    srv = serve(ref_session(bars))
    d = opened(srv)
    assert d["ai"]["reviewed"] is finished and d["ai"]["base"]["edited"] is False
    assert _json(_post(srv, "/api/save", {"state": page_state(d), "looks_good": True}))["outcome"] == "accepted-unchanged"
