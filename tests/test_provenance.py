"""Figure provenance and the human review queue: ``source:`` on references and gates, lint,
``pawtrace review``, the prereg freeze refusal, and what ``pawtrace digitize`` records."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from pawtrace import provenance as pv
from pawtrace.digitize.core import apply_review, build_document, write_document
from pawtrace.panel import Panel
from pawtrace.project import Project
from test_digitize_core import NOW, _state, px
from test_runs_cli import SPEC, call, jcall, make_project

PANEL_P2 = """\
panel: p2
title: "Panel two"
run:
  entry: "panels_mod.py:make"
  configs: {paper_only: {a: 1.0}, adopted: {a: 2.0}}
references:
  fig: {path: papers/demo/ref/fig.json, format: curves-json, series: a,
        source: {from: figure, figure: "Fig. 3", method: by-eye, by: agent}}
  txt: {path: papers/demo/ref/txt.json, format: json-table, series: v, source: text}
  bare: {path: papers/demo/ref/txt.json, format: json-table, series: v}
metrics:
  fm: {op: window_mean, of: ref.fig}
  tm: {op: value_at, of: ref.txt, label: A}
  ratio: {op: ratio, a: fm, b: tm}
  bm: {op: value_at, of: ref.bare, label: A}
gates:
  g_fig: {check: at_least, value: ratio, min: 0, why: "reads the figure reference through a metric"}
  g_txt: {check: at_least, value: tm, min: 0, why: "text only"}
  g_eye: {check: at_most, value: tm, max: 9, why: "Fig. 4: about 3 by eye"}
  g_src: {check: at_most, value: tm, max: 9, why: "Fig. 4B level",
          source: {from: figure, figure: "Fig. 4B", method: by-eye, by: agent}}
  g_on: {check: at_most, value: tm, max: 9, why: "Fig. 3 peak",
         source: {from: figure, figure: "Fig. 3", method: by-eye, by: agent, reference: fig}}
"""

FIG = {"series": {"a": {"x": [0, 1, 2], "y": [1.0, 2.0, 3.0]}}}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = make_project(tmp_path)
    ref = r / "papers" / "demo" / "ref"
    ref.mkdir()
    (ref / "fig.json").write_text(json.dumps(FIG))
    (ref / "txt.json").write_text(json.dumps({"v": {"A": 2.0}}))
    (r / "papers" / "demo" / "panels" / "p2.yaml").write_text(PANEL_P2)
    return r


def panel(root: Path, pid: str = "demo/p2") -> Panel:
    return Panel.load(Project.find(root), pid)


def states(root: Path) -> dict[str, str]:
    return {f"{it.kind}:{it.name}": it.state for it in pv.panel_items(panel(root))}


def edit_panel(root: Path, fn) -> None:
    p = root / "papers" / "demo" / "panels" / "p2.yaml"
    cfg = yaml.safe_load(p.read_text())
    fn(cfg)
    p.write_text(yaml.safe_dump(cfg, sort_keys=False))


def doc_with(series: dict, *, by: str = "human", review: str | None = None, complete: bool = True) -> dict:
    """A curves-json document the way ``pawtrace digitize`` saves it."""
    meta: dict = {"tool": "pawtrace digitize", "method": "manual", "by": by, "date": NOW,
                  "series_sha256": pv.series_sha256(series)}
    doc: dict = {"series": series, "meta": {"digitization": meta}}
    if review is not None:
        doc["meta"]["review"] = {"reviewed_by": review if complete else None, "date": NOW, "complete": complete}
    return doc


# -- source: ----------------------------------------------------------------------


def test_parse_source_shorthand_and_errors():
    assert pv.parse_source(None) is None
    assert pv.parse_source("text") == {"from": "text"}
    assert pv.parse_source({"from": "figure", "method": "digitize", "by": "human"})["by"] == "human"
    for bad, msg in [
        ("figure", "write `text`"),
        ({"from": "slide"}, "source.from"),
        ({"from": "figure", "by": "agent"}, "source.method"),
        ({"from": "figure", "method": "by-eye", "by": "robot"}, "source.by"),
        ({"from": "text", "page": 3}, "unknown key"),
        ({"from": "figure", "method": "by-eye", "by": "agent", "figure": 3}, "source.figure"),
    ]:
        with pytest.raises(pv.SourceError, match=msg):
            pv.parse_source(bad)


def test_gate_inputs_follow_metrics_to_references(root):
    deps = pv.gate_inputs(panel(root).gate_cfg())
    assert deps["g_fig"] == {"ref.fig", "ref.txt"}
    assert deps["g_txt"] == {"ref.txt"}


# -- states and lint ----------------------------------------------------------------


def test_states_from_the_yaml(root):
    assert states(root) == {
        "reference:fig": "pending",  # an agent's by-eye reading
        "reference:txt": "text",
        "reference:bare": "unknown",  # no source
        "gate:g_eye": "unknown",  # its why says "by eye", no source
        "gate:g_src": "pending",
        "gate:g_on": "pending",  # settled by ref fig's review
    }
    items = {it.name: it for it in pv.panel_items(panel(root))}
    assert items["fig"].gates == ["g_fig"]
    assert items["g_src"].path == "papers/demo/digitization/fig4b.json"
    assert items["g_on"].on == ("demo/p2", "fig")


def test_lint_warns_on_each_unchecked_value(root, capsys):
    code, data = jcall(capsys, root, "lint", "demo")
    msgs = [p["message"] for p in data["problems"] if p.get("panel") == "demo/p2"]
    assert code == 0  # warnings only
    assert any(m.startswith("reference fig (Fig. 3, agent by-eye): by-eye by an agent, no human review; gates using it: g_fig") for m in msgs)
    assert any(m.startswith("reference bare: no source") for m in msgs)
    assert any(m.startswith("gate g_eye: its why mentions a by-eye reading") for m in msgs)
    assert any(m.startswith("gate g_src (Fig. 4B, agent by-eye)") for m in msgs)
    assert not any("reference txt" in m or "gate g_txt" in m for m in msgs)


def test_by_eye_why_is_fine_when_the_gate_reads_a_figure_reference(root):
    edit_panel(root, lambda c: c["gates"]["g_fig"].update(why="by eye, see ref.fig"))
    assert "gate:g_fig" not in states(root)


def test_bad_source_is_a_lint_error(root, capsys):
    edit_panel(root, lambda c: c["references"]["txt"].update(source={"from": "figure", "method": "by-eye", "by": "robot"}))
    code, data = jcall(capsys, root, "lint", "demo")
    assert code == 1
    assert any(p["level"] == "error" and "reference txt: source.by" in p["message"] for p in data["problems"])


# -- the file wins: digitize records ------------------------------------------------


def test_human_review_settles_the_reference_and_the_gates_on_it(root):
    path = root / "papers" / "demo" / "ref" / "fig.json"
    write_document(path, doc_with(FIG["series"], review="human"))
    s = states(root)
    assert s["reference:fig"] == "reviewed" and s["gate:g_on"] == "reviewed"
    # numbers edited after the person's save count as unchecked again
    doc = json.loads(path.read_text())
    doc["series"]["a"]["y"][0] = 9.0
    path.write_text(json.dumps(doc))
    items = {it.name: it for it in pv.panel_items(panel(root))}
    assert items["fig"].state == "pending" and "changed after" in items["fig"].detail
    assert items["g_on"].state == "pending"


@pytest.mark.parametrize(("doc", "state", "detail"), [
    (doc_with(FIG["series"], by="human"), "human", "digitized by"),
    (doc_with(FIG["series"], by="agent"), "pending", "digitized by an agent"),
    (doc_with(FIG["series"], review="agent"), "pending", "agent's draft"),
    (doc_with(FIG["series"], review="human", complete=False), "pending", "not marked reviewed"),
])
def test_digitize_records(root, doc, state, detail):
    write_document(root / "papers" / "demo" / "ref" / "fig.json", doc)
    it = next(i for i in pv.panel_items(panel(root)) if i.name == "fig")
    assert it.state == state and detail in it.detail


def test_a_digitize_file_needs_no_source(root):
    edit_panel(root, lambda c: c["references"]["fig"].pop("source"))
    write_document(root / "papers" / "demo" / "ref" / "fig.json", doc_with(FIG["series"], by="human"))
    it = next(i for i in pv.panel_items(panel(root)) if i.name == "fig")
    assert it.state == "human" and it.source["method"] == "digitize"


def test_gate_digitization_by_a_person_settles_it(root):
    edit_panel(root, lambda c: c["gates"]["g_src"]["source"].update(digitization="papers/demo/digitization/fig4b.json"))
    it = next(i for i in pv.panel_items(panel(root)) if i.name == "g_src")
    assert it.state == "pending" and "isn't digitized yet" in it.detail
    write_document(root / "papers" / "demo" / "digitization" / "fig4b.json", doc_with({"b": {"x": [1], "y": [3.0]}}))
    it = next(i for i in pv.panel_items(panel(root)) if i.name == "g_src")
    assert it.state == "reviewed" and "checked against papers/demo/digitization/fig4b.json" in it.detail


def test_gate_on_another_panels_reference(root):
    edit_panel(root, lambda c: c["gates"]["g_on"]["source"].update(reference="demo/p1:nope"))
    it = next(i for i in pv.panel_items(panel(root)) if i.name == "g_on")
    assert it.state == "pending" and any(lvl == "error" and "no reference 'nope' in demo/p1" in m for lvl, m in it.problems)


# -- ai_tools: never ------------------------------------------------------------------


def never(root: Path) -> None:
    spec = json.loads(json.dumps(SPEC))
    spec["rights"]["rules"]["ai_tools"] = "never"
    (root / "papers" / "demo" / "spec.yaml").write_text(yaml.safe_dump(spec, sort_keys=False))


def test_agent_values_on_a_never_paper_are_errors(root, capsys):
    never(root)
    code, data = jcall(capsys, root, "lint", "demo")
    errs = [p["message"] for p in data["problems"] if p["level"] == "error"]
    assert code == 1
    assert any(m.startswith("reference fig: an agent-made figure value") for m in errs)
    assert any(m.startswith("gate g_src: an agent read its thresholds") for m in errs)


def test_digitize_refuses_agent_drafts_on_a_never_paper(root, capsys):
    never(root)
    code, _, err = call(capsys, "digitize", "--panel", "demo/p2", "--agent", "--out", str(root / "x.json"), "--project", str(root))
    assert code == 2 and "only a person digitizes" in err


# -- pawtrace review ------------------------------------------------------------------


def test_review_queue_json_and_commands(root, capsys):
    code, data = jcall(capsys, root, "review", "--by", "A Person", "--open-cmd", "my-open {url}")
    assert code == 0 and data["pending"] == 2 and data["unknown"] == 2
    items = {(i["kind"], i["name"]): i for i in data["items"]}
    ref = items[("reference", "fig")]
    assert ref["gates"] == ["g_fig", "g_on"]  # g_on folded into the reference's entry
    assert ref["command"] == "pawtrace digitize --review demo/p2 fig <figure-image> --by 'A Person' --open-cmd 'my-open {url}'"
    gate = items[("gate", "g_src")]
    assert gate["command"] == ("pawtrace digitize <figure-image> --panel demo/p2 --figure 'Fig. 4B' --out papers/demo/digitization/fig4b.json "
                               "--by 'A Person' --open-cmd 'my-open {url}'")
    assert ("gate", "g_on") not in items
    assert {k for k, v in items.items() if v["state"] == "unknown"} == {("reference", "bare"), ("gate", "g_eye")}


def test_review_uses_the_panels_figure_and_writes_review_md(root, capsys):
    edit_panel(root, lambda c: c.update(figure={"image": "figs/f.png"}))
    code, out, _ = call(capsys, "review", "--project", str(root), "--write")
    assert code == 0
    assert "$ pawtrace digitize --review demo/p2 fig\n" in out + "\n"
    assert "$ pawtrace digitize --panel demo/p2 --figure 'Fig. 4B' --out papers/demo/digitization/fig4b.json" in out
    md = (root / "REVIEW.md").read_text()
    assert md.startswith("# Figure values waiting for review")
    assert "pawtrace digitize --review demo/p2 fig" in md and "## No source yet" in md


def test_review_lists_nothing_once_everything_is_settled(root, capsys):
    write_document(root / "papers" / "demo" / "ref" / "fig.json", doc_with(FIG["series"], review="human"))

    def settle(c):
        c["references"]["bare"]["source"] = "text"
        c["gates"]["g_eye"]["source"] = {"from": "figure", "figure": "Fig. 4", "method": "by-eye", "by": "human"}
        c["gates"]["g_src"]["source"]["by"] = "human"

    edit_panel(root, settle)
    code, out, _ = call(capsys, "review", "--project", str(root), "--all")
    assert code == 0 and out.startswith("nothing waiting for review")
    assert "demo/p2 · gate g_on: reviewed" in out


# -- prereg freeze ----------------------------------------------------------------------


def test_freeze_refuses_until_a_person_checked_the_figure_values(root, capsys):
    assert jcall(capsys, root, "modules", "enable", "preregistration")[0] == 0
    code, out, err = call(capsys, "prereg", "freeze", "p2", "--seeds", "100-101", "--force", "--project", str(root))
    assert code == 2
    assert "gate g_src: by-eye by an agent, no human check" in err
    assert "gate g_fig reads ref.fig: by-eye by an agent, no human review" in err
    assert "gate tm" not in err and "g_txt" not in err

    write_document(root / "papers" / "demo" / "ref" / "fig.json", doc_with(FIG["series"], review="human"))

    def settle(c):
        c["references"]["bare"]["source"] = "text"
        c["gates"]["g_eye"]["source"] = "text"
        c["gates"]["g_src"]["source"]["by"] = "human"

    edit_panel(root, settle)
    code, data = jcall(capsys, root, "prereg", "freeze", "p2", "--seeds", "100-101")
    assert code == 0, data


def test_freeze_blocks_gates_on_unmarked_references(root):
    edit_panel(root, lambda c: c["gates"].update({"g_bare": {"check": "at_least", "value": "bm", "min": 0, "why": "w"}}))
    assert any(b.startswith("gate g_bare reads ref.bare: no source") for b in pv.freeze_blockers(panel(root)))


def test_source_is_not_part_of_the_gates_hash(root):
    before = panel(root).check_hash()
    edit_panel(root, lambda c: c["gates"]["g_txt"].update(source={"from": "text", "where": "§2"}))
    assert panel(root).check_hash() == before


# -- what pawtrace digitize writes ------------------------------------------------------


def test_build_document_records_who_and_a_hash_of_the_numbers(tmp_path):
    state = _state([{"name": "A", "points": [{"px": px(1, 2)}, {"px": px(3, 4)}]}])
    doc = build_document(state, image={}, now=NOW, made_by="agent")
    dig = doc["meta"]["digitization"]
    assert dig["by"] == "agent"
    path = tmp_path / "d.json"
    write_document(path, doc)
    rec = pv.file_record(path)
    assert rec["made_by"] == "agent" and rec["edited"] is False  # the hash survives the JSON round trip
    assert build_document(state, image={}, now=NOW)["meta"]["digitization"]["by"] == "human"
    reviewed = apply_review(doc, original={}, residual={}, now=NOW, reviewer="agent")
    assert reviewed["meta"]["review"]["reviewed_by"] == "agent"


def test_webui_review_queue(root):
    from pawtrace.webui import data as dv

    q = dv.review_queue(Project.find(root))
    assert q["pending"] == 2
    assert q["states"][("demo/p2", "fig")]["state"] == "pending"


def test_references_in_one_file_share_one_entry_and_a_reviewed_copy_is_named(root, capsys):
    ref = root / "papers" / "demo" / "ref"
    (ref / "rates.csv").write_text("label,h,p\nA,1,2\nB,3,4\n")

    def two(c):
        for name, col in (("rh", "h"), ("rp", "p")):
            c["references"][name] = {"path": "papers/demo/ref/rates.csv", "format": "table-csv", "series": col,
                                     "source": {"from": "figure", "figure": "Fig. 6", "method": "by-eye", "by": "agent"}}

    edit_panel(root, two)
    code, data = jcall(capsys, root, "review")
    (entry,) = [i for i in data["items"] if i["name"] in ("rh", "rp")]
    assert entry["also"] == ["rp"] and entry["command"].startswith("pawtrace digitize --review demo/p2 rh")
    # the person's review of the CSV lands beside it; until the panel points there it stays queued
    doc = doc_with({"h": {"x": ["A", "B"], "y": [1.0, 3.0]}}, review="human")
    doc["meta"]["review"]["original"] = {"path": "papers/demo/ref/rates.csv", "format": "table-csv"}
    write_document(ref / "rates.json", doc)
    it = next(i for i in pv.panel_items(panel(root)) if i.name == "rh")
    assert it.state == "pending" and "path: papers/demo/ref/rates.json, format: curves-json" in it.detail
    edit_panel(root, lambda c: c["references"]["rh"].update(path="papers/demo/ref/rates.json", format="curves-json"))
    assert next(i for i in pv.panel_items(panel(root)) if i.name == "rh").state == "reviewed"


def test_gates_on_missing_references_stay_separate(root):
    def bad(c):
        for g in ("g_src", "g_eye"):
            c["gates"][g]["source"] = {"from": "figure", "method": "by-eye", "by": "agent", "reference": f"nope_{g}"}

    edit_panel(root, bad)
    grouped = pv.group_gates(pv.panel_items(panel(root)))
    gates = [i for i in grouped if i.kind == "gate" and i.state == "pending"]
    assert sorted(i.name for i in gates) == ["g_eye", "g_src"]
    assert {i.command() for i in gates} == {"pawtrace digitize --review demo/p2 nope_g_src", "pawtrace digitize --review demo/p2 nope_g_eye"}


# -- pawtrace run -------------------------------------------------------------------


def settle_all(root: Path) -> None:
    write_document(root / "papers" / "demo" / "ref" / "fig.json", doc_with(FIG["series"], review="human"))

    def settle(c):
        c["references"]["bare"]["source"] = "text"
        c["gates"]["g_eye"]["source"] = "text"
        c["gates"]["g_src"]["source"]["by"] = "human"

    edit_panel(root, settle)


def test_run_refuses_while_figure_values_wait_for_review(root, capsys):
    code, out, err = call(capsys, "run", "p2", "--project", str(root))
    assert code == 2 and out == ""
    assert "demo/p2: this run would rest on figure values no person has checked" in err
    for line in ("gate g_src: by-eye by an agent, no human check", "gate g_fig reads ref.fig:", "ref.bare: no source"):
        assert line in err
    assert "`pawtrace review demo`" in err and "run.wiring_only" in err
    assert not (root / "runs" / "demo" / "p2").exists()  # nothing ran, nothing recorded


def test_run_goes_ahead_once_a_person_checked_everything(root, capsys):
    settle_all(root)
    code, data = jcall(capsys, root, "run", "p2", "--seed", "0")
    assert code in (0, 1) and data["runs"][0]["report"]["gates"]  # a real verdict, either way
    assert "wiring_only" not in data["runs"][0]


def test_a_wiring_check_runs_and_records_its_verdict_as_not_meaningful(root, capsys):
    edit_panel(root, lambda c: c["run"].update(wiring_only=["smoke"], configs={**c["run"]["configs"], "smoke": {"a": 0.1}}))
    code, data = jcall(capsys, root, "run", "p2", "--config", "smoke", "--seed", "3")
    assert code == 0
    (row,) = data["runs"]
    assert row["wiring_only"] is True and row["verdict"].startswith("not meaningful")
    rec = json.loads(next((root / "runs" / "demo" / "p2").glob("*.json")).read_text())
    assert rec["wiring_only"] is True and rec["verdict"].startswith("not meaningful")
    # the other configs are still refused, and status doesn't show the wiring run as a verdict
    assert call(capsys, "run", "p2", "--config", "adopted", "--project", str(root))[0] == 2
    code, st = jcall(capsys, root, "status")
    p2 = next(p for p in st["panels"] if p["panel"] == "demo/p2")
    assert p2["latest_run"] is None and p2["runs"] == 1


def test_config_values_read_off_a_figure(root, capsys):
    settle_all(root)
    edit_panel(root, lambda c: c["run"].update(
        sources={"a": {"from": "figure", "figure": "Fig. 5", "method": "by-eye", "by": "agent"}},
        configs={"paper_only": {"b": 1.0}, "adopted": {"a": 2.0}}))
    p = panel(root)
    assert pv.run_blockers(p, {"b": 1.0}) == []  # this config doesn't use the value
    assert pv.run_blockers(p, {"a": 2.0}) == ["config value a: by-eye by an agent, no human check"]
    code, _, err = call(capsys, "run", "p2", "--config", "adopted", "--project", str(root))
    assert code == 2 and "config value a" in err
    assert any(b.startswith("config value a") for b in pv.freeze_blockers(p))
    code, data = jcall(capsys, root, "review")
    (item,) = [i for i in data["items"] if i["kind"] == "config"]
    assert item["command"] == "pawtrace digitize <figure-image> --panel demo/p2 --out papers/demo/digitization/fig5.json"
    edit_panel(root, lambda c: c["run"]["sources"].update(a="text"))
    assert pv.run_blockers(panel(root), {"a": 2.0}) == []


def test_lint_checks_wiring_only_and_sources_names(root, capsys):
    edit_panel(root, lambda c: c["run"].update(wiring_only=["smok"], sources={"zz": "text"}))
    code, data = jcall(capsys, root, "lint", "demo")
    msgs = {(p["level"], p["message"]) for p in data["problems"] if p.get("panel") == "demo/p2"}
    assert code == 1
    assert ("error", "run.wiring_only names 'smok', which isn't under run.configs") in msgs
    assert ("warn", "run.sources.zz: no config under run.configs has it") in msgs


def test_seed_stats_and_final_runs_skip_wiring_checks():
    from pawtrace import prereg, seedstats

    st = seedstats.panel_stats("demo/p2", [{"id": "w1", "wiring_only": True, "config_name": "smoke"}], gates_hash=None)
    assert st["hints"][0].startswith("1 wiring-check record(s) left out")
    pr = {"seeds": {"reserved": "1"}, "frozen_at": "2026-01-01T00:00:00Z"}
    rec = {"id": "w", "source": "run", "seed": 1, "created_at": "2026-02-01T00:00:00Z", "wiring_only": True}
    assert prereg.final_records(pr, [rec]) == []
    assert prereg.final_records(pr, [{**rec, "wiring_only": False}]) != []


def test_printed_numbers_need_no_review(root, capsys):
    assert pv.parse_source("table") == {"from": "table"} and pv.parse_source("caption") == {"from": "caption"}
    write_document(root / "papers" / "demo" / "ref" / "fig.json", doc_with(FIG["series"], review="human"))

    def printed(c):
        c["references"]["bare"]["source"] = {"from": "table", "where": "table 2"}
        c["gates"]["g_eye"]["source"] = {"from": "caption", "where": "Fig. 4 caption: 3.0"}
        c["gates"]["g_src"]["source"] = "text"

    edit_panel(root, printed)
    items = {it.name: it for it in pv.panel_items(panel(root))}
    assert items["bare"].state == "text" and items["bare"].detail == "printed in a table: table 2"
    assert items["g_eye"].state == "text" and items["g_eye"].detail.startswith("printed in a caption")
    assert pv.run_blockers(panel(root)) == []


def test_old_smoke_records_are_wiring_checks_by_config_name(root, capsys):
    """Records made before the flag existed (or before a config joined run.wiring_only) still drop out."""
    from pawtrace.runs import RunStore, is_wiring
    from pawtrace.shown import shown

    settle_all(root)
    edit_panel(root, lambda c: c["run"].update(configs={**c["run"]["configs"], "smoke": {"a": 0.1}}))
    assert jcall(capsys, root, "run", "p2", "--config", "smoke", "--seed", "1")[0] in (0, 1)  # a real run then
    edit_panel(root, lambda c: c["run"].update(wiring_only=["smoke"]))
    proj = Project.find(root)
    (rec,) = RunStore(proj.runs_dir).list("demo/p2")
    assert "wiring_only" not in rec and is_wiring(rec, ["smoke"])
    assert shown(proj, "demo/p2").run is None and shown(proj, "demo/p2").other is None
    code, data = jcall(capsys, root, "panels")
    assert next(p for p in data["panels"] if p["panel"] == "demo/p2")["latest"] is None


def test_wiring_runs_get_their_own_id(root, capsys):
    settle_all(root)
    edit_panel(root, lambda c: c["run"].update(wiring_only=["smoke"], configs={**c["run"]["configs"], "smoke": {"a": 2.0}}))
    a = jcall(capsys, root, "run", "p2", "--config", "adopted", "--seed", "0")[1]["runs"][0]["run"]
    w = jcall(capsys, root, "run", "p2", "--config", "smoke", "--seed", "0")[1]["runs"][0]["run"]
    assert w == a + "w"  # same config and seed, separate records


def test_flat_set_keys_count_for_config_sources(root):
    edit_panel(root, lambda c: c["run"].update(sources={"opt.lr": {"from": "figure", "method": "by-eye", "by": "agent"}}))
    assert any(b.startswith("config value opt.lr") for b in pv.run_blockers(panel(root), {"opt.lr": 0.1}))
