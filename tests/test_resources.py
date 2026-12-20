"""``run.resources``: what one run of a panel needs from the machine (recorded and printed, never acted on).

Projects come from ``test_runs_cli.make_project`` (paper ``demo`` with panel ``p1``, no resources).
These tests add panels that declare ``run.resources`` in various shapes, plus a second paper.
"""
from __future__ import annotations

import pytest

from pawtrace.panel import PanelError, Panel, check_resources
from pawtrace.project import Project
from test_runs_cli import PANEL_P1, call, jcall, make_project


def panel_yaml(name: str, resources: str | None = None) -> str:
    text = PANEL_P1.replace("panel: p1", f"panel: {name}")
    if resources is not None:
        anchor = '  pythonpath: ["."]\n'
        assert text.count(anchor) == 1
        text = text.replace(anchor, anchor + f"  resources: {resources}\n")
    return text


def add_panel(root, pid: str, resources: str | None = None) -> None:
    paper, name = pid.split("/", 1)
    d = root / "papers" / paper / "panels"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.yaml").write_text(panel_yaml(name, resources))


@pytest.fixture()
def root(tmp_path):
    r = make_project(tmp_path)
    add_panel(r, "demo/p2", "{mem_bound: true, gpu: 2, cpu_threads: 2, ram_gb: 4.5}")
    add_panel(r, "demo/p3", "{mem_bound: all}")
    add_panel(r, "other/solo", "{gpu: false, cpu_threads: 1, ram_gb: 8}")
    return r


@pytest.fixture()
def root_with_bad(root):
    add_panel(root, "demo/bad", "{cpu_threads: 0}")
    return root


# -- normalization ------------------------------------------------------------

def test_booleans_normalize_to_ints_and_all_is_kept():
    out, errs = check_resources({"mem_bound": True, "gpu": False, "cpu_threads": 2, "ram_gb": 4.5})
    assert errs == []
    assert out == {"mem_bound": 1, "gpu": 0, "cpu_threads": 2, "ram_gb": 4.5}
    assert out["mem_bound"] == 1 and out["gpu"] == 0

    out, errs = check_resources({"mem_bound": "all"})
    assert errs == [] and out == {"mem_bound": "all"}

    out, errs = check_resources({"mem_bound": 3, "gpu": 2})
    assert errs == [] and out == {"mem_bound": 3, "gpu": 2}


def test_only_declared_keys_come_back_in_fixed_order():
    out, errs = check_resources({"ram_gb": 1, "gpu": 0})
    assert errs == []
    assert list(out) == ["gpu", "ram_gb"]
    assert check_resources({})[0] == {} and check_resources({})[1] == []


@pytest.mark.parametrize(
    "raw, key",
    [
        ({"colour": 1}, "colour"),                      # unknown key
        ({"mem_bound": "some"}, "mem_bound"),           # string other than "all"
        ({"mem_bound": -1}, "mem_bound"),               # negative
        ({"mem_bound": 1.5}, "mem_bound"),              # not an int
        ({"gpu": "all"}, "gpu"),                        # "all" is for mem_bound only
        ({"gpu": -2}, "gpu"),
        ({"cpu_threads": True}, "cpu_threads"),         # bools rejected
        ({"cpu_threads": 0}, "cpu_threads"),            # must be >= 1
        ({"cpu_threads": "4"}, "cpu_threads"),
        ({"ram_gb": True}, "ram_gb"),
        ({"ram_gb": 0}, "ram_gb"),
        ({"ram_gb": -1.0}, "ram_gb"),
        ({"ram_gb": "8GB"}, "ram_gb"),
        ({"ram_gb": float("inf")}, "ram_gb"),
    ],
)
def test_bad_values_are_reported_with_their_key(raw, key):
    out, errs = check_resources(raw)
    assert len(errs) == 1, errs
    assert f"run.resources.{key}" in errs[0]


def test_mapping_required():
    out, errs = check_resources(["mem_bound"])
    assert out == {} and len(errs) == 1 and "expected a mapping" in errs[0]
    assert check_resources(None)[1]  # `resources:` with nothing under it


# -- the panel's accessor and lint ---------------------------------------------------

def test_panel_resources_none_when_absent_and_normalized_when_declared(root):
    project = Project.find(str(root))
    assert Panel.load(project, "demo/p1").resources() is None
    assert Panel.load(project, "demo/p2").resources() == {"mem_bound": 1, "gpu": 2, "cpu_threads": 2, "ram_gb": 4.5}
    assert Panel.load(project, "demo/p3").resources() == {"mem_bound": "all"}


def test_panel_resources_raises_on_bad_mapping(root_with_bad):
    panel = Panel.load(Project.find(str(root_with_bad)), "demo/bad")
    with pytest.raises(PanelError, match="run.resources.cpu_threads"):
        panel.resources()


def test_lint_reports_bad_resources_as_errors(root_with_bad):
    project = Project.find(str(root_with_bad))
    problems = Panel.load(project, "demo/bad").lint()
    errors = [p for p in problems if p["level"] == "error"]
    assert any("run.resources.cpu_threads" in p["message"] for p in errors), problems
    assert not any("run.resources" in p["message"] for p in Panel.load(project, "demo/p2").lint())


def test_lint_flags_unknown_resource_key(tmp_path):
    root = make_project(tmp_path)
    add_panel(root, "demo/typo", "{mem_bound: true, cpus: 2}")
    problems = Panel.load(Project.find(str(root)), "demo/typo").lint()
    assert any(p["level"] == "error" and "run.resources.cpus" in p["message"] for p in problems)


# -- the CLI -------------------------------------------------------------------

def test_cli_json_for_one_declared_panel(root, capsys):
    code, obj = jcall(capsys, root, "resources", "demo/p2")
    assert code == 0
    assert obj == {"panels": [{"panel": "demo/p2", "declared": True,
                               "resources": {"mem_bound": 1, "gpu": 2, "cpu_threads": 2, "ram_gb": 4.5}}]}


def test_cli_bare_panel_id_works(root, capsys):
    code, obj = jcall(capsys, root, "resources", "p3")
    assert code == 0
    assert obj["panels"] == [{"panel": "demo/p3", "declared": True, "resources": {"mem_bound": "all"}}]


def test_cli_undeclared_panel_is_not_declared(root, capsys):
    code, obj = jcall(capsys, root, "resources", "demo/p1")
    assert code == 0
    assert obj == {"panels": [{"panel": "demo/p1", "declared": False, "resources": None}]}


def test_cli_glob_over_bare_part_and_full_id(root, capsys):
    code, obj = jcall(capsys, root, "resources", "demo/p?")
    assert code == 0
    assert [r["panel"] for r in obj["panels"]] == ["demo/p1", "demo/p2", "demo/p3"]

    code, obj = jcall(capsys, root, "resources", "p?")  # bare part of the id
    assert code == 0
    assert [r["panel"] for r in obj["panels"]] == ["demo/p1", "demo/p2", "demo/p3"]

    code, obj = jcall(capsys, root, "resources", "other/*")
    assert code == 0
    assert obj["panels"] == [{"panel": "other/solo", "declared": True,
                              "resources": {"gpu": 0, "cpu_threads": 1, "ram_gb": 8}}]


def test_cli_no_panel_argument_lists_every_panel(root, capsys):
    code, obj = jcall(capsys, root, "resources")
    assert code == 0
    assert [r["panel"] for r in obj["panels"]] == Project.find(str(root)).panel_ids()
    declared = {r["panel"]: r["declared"] for r in obj["panels"]}
    assert declared["demo/p1"] is False and declared["demo/p2"] is True


def test_cli_bad_panel_is_an_error_that_names_it(root_with_bad, capsys):
    code, obj = jcall(capsys, root_with_bad, "resources", "demo/bad")
    assert code == 2
    assert "demo/bad" in obj["error"] and "run.resources.cpu_threads" in obj["error"]
    code, obj = jcall(capsys, root_with_bad, "resources")  # every panel: the bad one stops the listing
    assert code == 2 and "demo/bad" in obj["error"]


def test_cli_text_output(root, capsys):
    code, out, _ = call(capsys, "resources", "--project", str(root), "demo/p2", "demo/p1")
    assert code == 0
    lines = out.strip().splitlines()
    assert lines[0].split() == ["demo/p2", "mem_bound=1", "gpu=2", "cpu_threads=2", "ram_gb=4.5"]
    assert lines[1].split()[0] == "demo/p1" and lines[1].strip().endswith("(not declared)")


def test_cli_unknown_panel_is_an_error(root, capsys):
    code, _, err = call(capsys, "resources", "--project", str(root), "demo/nope")
    assert code == 2
    assert err.startswith("pawtrace: ") and "no panel" in err


def test_cli_glob_matching_nothing_is_an_error(root, capsys):
    code, _, err = call(capsys, "resources", "--project", str(root), "zzz*")
    assert code == 2
    assert "no panel matches" in err


def test_cli_json_error_shape(root, capsys):
    code, obj = jcall(capsys, root, "resources", "demo/nope")
    assert code == 2
    assert obj["type"] == "CliError" and "no panel" in obj["error"]
