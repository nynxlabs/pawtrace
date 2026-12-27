"""Several windows and commands from outside: a trace's draft on the server (what lets its unsaved
clicks move to another window), session names for tabs, and ``pawtrace open`` through a stand-in app."""
from __future__ import annotations

import http.client
import json
import threading
from types import SimpleNamespace

import pytest
import yaml

from pawtrace.cli import main
from pawtrace.digitize.command import session_name
from pawtrace.localweb import TOKEN_HEADER
from pawtrace.project import Project
from test_webui import _json, _req, env, start  # noqa: F401  (fixtures)

STATE = {"cal": {"x1": [1.5, 2]}, "series": [{"name": "a", "points": [{"px": [1, 2]}]}], "dirty": True}


def _start(srv, out="papers/demo/digitization/new.json", **kw) -> str:
    body = {"co": "0", "mode": "new", "image": {"root": 0, "rel": "fig.png"}, "out": out, **kw}
    return _json(_req(srv, "POST", "/api/digitize/start", token=srv.token, body=body))["id"]


def test_a_trace_keeps_its_unsaved_clicks_for_the_next_window(start, env):  # noqa: F811
    srv = start()
    sid = _start(srv)
    draft = f"/dz/{sid}/api/draft"
    assert _json(_req(srv, "GET", f"/dz/{sid}/api/session", token=srv.token))["draft"] is None
    assert _json(_req(srv, "POST", draft, token=srv.token, body={"base": 0, "state": STATE})) == {"rev": 1}
    # what the page loads in the other window, byte for byte what it had
    assert _json(_req(srv, "GET", f"/dz/{sid}/api/session", token=srv.token))["draft"] == {"rev": 1, "state": STATE}
    # a window that missed the newest clicks can't overwrite them
    stale = _json(_req(srv, "POST", draft, token=srv.token, body={"base": 0, "state": {**STATE, "series": []}}), 409)
    assert stale["rev"] == 1
    assert _json(_req(srv, "GET", draft, token=srv.token))["state"] == STATE
    _json(_req(srv, "POST", draft, token=srv.token, body={"base": 1, "state": "x"}), 400)
    listed = _json(_req(srv, "GET", "/api/digitize/sessions", token=srv.token))["sessions"]
    key = listed[0].pop("key")
    assert listed == [{"id": sid, "name": "fig.png", "unsaved": True}]
    # the same trace in a new session (after a restart, say) has the same key; another file's hasn't
    again, other = _start(srv), _start(srv, out="papers/demo/digitization/other.json")
    keys = {s["id"]: s["key"] for s in _json(_req(srv, "GET", "/api/digitize/sessions", token=srv.token))["sessions"]}
    assert keys[again] == key != keys[other] and len(key) == 16
    assert not (env.root / "papers/demo/digitization/new.json").exists()  # a draft is never a file
    assert _req(srv, "GET", draft)[0] == 403


def test_sessions_are_named_by_paper_and_figure(env):  # noqa: F811
    spec = env.root / "papers" / "demo" / "spec.yaml"

    def name(**paper):
        s = yaml.safe_load(spec.read_text())
        s["paper"] = paper
        spec.write_text(yaml.safe_dump(s))
        return session_name(Project.find(str(env.root)), "demo", "Fig. 6")

    assert name(authors=["Jane Q. Doe", "A. Other"], year=2024) == "Doe 2024 · Fig. 6"
    assert name(authors=["Doe, Jane"], year=2024) == "Doe 2024 · Fig. 6"
    assert name(authors=["Sacha J. van der Berg"], year=2009) == "van der Berg 2009 · Fig. 6"
    assert name(title="no authors") == "demo · Fig. 6"
    assert session_name(None, None, "fig6.png") == "fig6.png"


@pytest.fixture
def app():
    """A stand-in for the desktop app: takes one command, answers with ``reply(command)``."""
    conns = []

    def attach(srv, reply):
        c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
        c.request("GET", "/api/app/events", headers={TOKEN_HEADER: srv.token})
        res = c.getresponse()
        conns.append(c)
        got = SimpleNamespace(command=None)

        def run():
            for line in iter(res.readline, b""):
                if line.startswith(b"data: "):
                    got.command = json.loads(line[6:])
                    _req(srv, "POST", "/api/app/answer", token=srv.token, body={"id": got.command["id"], **reply(got.command)})
                    return

        got.thread = threading.Thread(target=run, daemon=True)
        got.thread.start()
        while not srv.app.apps:
            pass
        return got

    yield attach
    for c in conns:
        c.close()


def test_open_reaches_the_app_and_answers_with_what_opened(start, app, tmp_path, capsys):  # noqa: F811
    srv = start()
    sid = _start(srv)
    got = app(srv, lambda c: {"result": {"window": "2", "opened": c["pages"], "already": []}})
    url = tmp_path / "serve.url"
    url.write_text(srv.url)
    assert main(["open", f"digitize/{sid}", "pawtrace:overview", "t/notes/other.md", "--window", "new", "--url-file", str(url), "--json"]) == 0
    pages = [f"pawtrace:digitize/{sid}", "pawtrace:overview", "t/notes/other.md"]
    assert {k: got.command[k] for k in ("do", "pages", "window", "show")} == {"do": "open", "pages": pages, "window": "new", "show": False}
    assert json.loads(capsys.readouterr().out)["opened"] == pages


def test_open_says_why_it_cannot(start, app):  # noqa: F811
    srv = start()

    def ask(status, **body):
        return _json(_req(srv, "POST", "/api/app/open", token=srv.token, body=body), status)["error"]

    assert _req(srv, "POST", "/api/app/open", body={"pages": ["overview"]})[0] == 403
    assert _req(srv, "GET", "/api/app/events")[0] == 403
    assert "no pawtrace desktop app" in ask(409, pages=["overview"])
    app(srv, lambda c: {"error": "no window 9"})
    assert "digitize session" in ask(404, pages=["digitize/nope"])
    assert "no page or file" in ask(404, pages=["t/notes/../../etc/passwd"])
    assert "no page or file" in ask(404, pages=["pawtrace:nope"])
    assert "no project" in ask(404, pages=["@other/overview"])
    ask(400, pages=[])
    ask(400, pages=["overview"], window="left")
    ask(400, pages=["overview"], show="yes")
    assert ask(409, pages=["overview"], window="9") == "no window 9"
    _json(_req(srv, "POST", "/api/app/answer", token=srv.token, body={"id": "x"}), 404)
