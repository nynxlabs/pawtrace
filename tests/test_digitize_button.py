"""The digitize page's main button, in a headless browser. Skipped where playwright or its browser isn't installed
(``uv run --with playwright pytest tests/test_digitize_button.py``)."""
from __future__ import annotations

import json

import pytest

from test_digitize_signoff import bars, to_json  # noqa: F401
from test_digitize_draft import GOOD, H, W, _args, at, build_session, model, other, out_of, proj, run_cli, serve, session  # noqa: F401

sync_api = pytest.importorskip("playwright.sync_api")


@pytest.fixture(scope="module")
def browser():
    with sync_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except sync_api.Error as exc:
            pytest.skip(f"no browser: {str(exc).splitlines()[0]}")
        yield b
        b.close()


@pytest.fixture
def show(browser, serve):  # noqa: F811
    pages = []

    def _show(sess, layout="side"):
        page = browser.new_page(viewport={"width": 1200, "height": 800}, bypass_csp=True)  # its polling evaluates strings
        page.add_init_script(f"localStorage.setItem('pawtrace.digitize.layout', '{layout}')")
        page.goto(serve(sess).url)
        page.wait_for_selector("body.ready")
        page.set_default_timeout(5000)
        pages.append(page)
        return page

    yield _show
    for p in pages:
        p.close()


def button(page, text, enabled=True):
    """The main button says ``text``, once the checks have caught up."""
    page.wait_for_function("([t, on]) => { const b = document.querySelector('#save'); return b.textContent === t && b.disabled !== on; }",
                           arg=[text, enabled], timeout=5000)


def rev(root):
    return json.loads(out_of(root).read_text())["meta"].get("review")


def grab(page, name, i):
    """Select a point with a click, as a person would."""
    page.evaluate("() => { document.activeElement.blur(); setTool('edit'); }")
    x, y = page.evaluate("([n, i]) => { const r = cv.getBoundingClientRect(), p = toScr(S.series.find((s) => s.name === n).points[i].px); return [p[0] + r.x, p[1] + r.y]; }", [name, i])
    page.mouse.click(x, y)


@pytest.fixture
def drafted(proj, model):  # noqa: F811
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 0
    return proj


def test_untouched_edited_undone_accepted(drafted, show):
    page = show(session(drafted))
    button(page, "Looks good")
    assert not page.is_visible("#reviewed") and not page.is_visible("#savelater")
    # not a change: the view, a pen colour, a selected point, an empty series
    page.keyboard.press("+")
    page.evaluate("() => { const c = document.querySelector('.cl'); c.value = '#123456'; c.dispatchEvent(new Event('change')); }")
    grab(page, "line", 10)
    page.keyboard.press("n")
    button(page, "Looks good")
    grab(page, "line", 10)
    page.keyboard.press("ArrowUp")
    button(page, "Save, review done")
    assert page.is_visible("#savelater")
    page.keyboard.press("ArrowDown")   # back by hand counts as back, too
    button(page, "Looks good")
    page.keyboard.press("Delete")
    button(page, "Save, review done")
    page.keyboard.press("Control+z")
    button(page, "Looks good")
    page.select_option("#xscale", "log")
    page.wait_for_function("document.querySelector('#save').textContent !== 'Looks good'")
    page.locator("#xscale").blur()
    page.keyboard.press("Control+z")
    button(page, "Looks good")
    page.click("#save")
    button(page, "Reviewed", enabled=False)
    assert rev(drafted)["outcome"] == "accepted-unchanged" and rev(drafted)["reviewed_by"] == "human"


def test_ctrl_s_never_finishes_a_review(drafted, show):
    before = out_of(drafted).read_bytes()
    page = show(session(drafted))
    button(page, "Looks good")
    page.keyboard.press("Control+s")
    page.wait_for_function("document.querySelector('#st-msg').textContent.includes('Nothing new to save')")
    assert out_of(drafted).read_bytes() == before
    grab(page, "line", 10)
    page.keyboard.press("Shift+ArrowUp")
    page.keyboard.press("Control+s")
    page.wait_for_function("document.querySelector('#st-msg').textContent.includes('not reviewed yet')")
    assert rev(drafted)["complete"] is False and rev(drafted)["changes"]["moved"] == 1
    button(page, "Save, review done")
    page.click("#save")
    button(page, "Reviewed", enabled=False)
    assert rev(drafted)["outcome"] == "corrected" and rev(drafted)["changes"]["moved"] == 1
    grab(page, "line", 10)
    page.keyboard.press("Delete")
    button(page, "Save, review done")   # an edit after the review opens it again
    page.keyboard.press("Control+z")
    button(page, "Save")                # as reviewed; saving again keeps it so
    page.wait_for_timeout(700)   # the page sends its state after 400 ms
    page.reload()
    page.wait_for_selector("body.ready")
    button(page, "Save")


def test_flagged_spots_first(proj, model, show):  # noqa: F811
    model.answer({"line": [p for p in GOOD if not at(3, 0)[0] < p[0] < at(6, 0)[0]]})
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 0
    page = show(session(proj))
    button(page, "Looks good", enabled=False)
    page.wait_for_selector("#savewhy [data-do=flag]")
    assert "not opened yet" in page.inner_text("#savewhy")
    page.evaluate("document.querySelector('#save').click(); mainSave()")
    assert rev(proj)["complete"] is False
    n = page.evaluate("flags.length")
    page.reload()
    page.wait_for_selector("body.ready")
    for _ in range(n):
        page.wait_for_selector("#savewhy [data-do=flag]")
        page.click("#savewhy [data-do=flag]")
    button(page, "Looks good")
    page.wait_for_timeout(700)
    page.reload()   # what was opened stays opened
    page.wait_for_selector("body.ready")
    button(page, "Looks good")
    page.click("#save")
    button(page, "Reviewed", enabled=False)
    assert rev(proj)["spots"] == {"flagged": n, "opened": n}


def test_hidden_series_are_named(proj, model, show, tmp_path):  # noqa: F811
    from test_digitize_draft import plot

    (tmp_path / "fig.png").write_bytes(plot(second=True))
    f = proj / "papers" / "demo" / "panels" / "fig3.yaml"
    f.write_text(f.read_text().replace('      line: "the red line"\n', '      line: "the red line"\n      blue: "the blue line"\n'))
    model.answer({"line": GOOD, "blue": [at(x / 4, float(other(x / 4))) for x in range(1, 40)]})
    assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 0
    page = show(session(proj))
    button(page, "Looks good")
    page.keyboard.press("h")
    button(page, "Looks good")
    why = page.inner_text("#savewhy")
    assert "blue" in why or "line" in why
    page.click("#savewhy [data-do=show]")
    assert page.inner_text("#savewhy") == ""


@pytest.mark.parametrize("agent", [False, True])
def test_plain_save(proj, model, show, agent):  # noqa: F811
    if agent:
        assert run_cli(proj, "--draft", "--draft-cmd", model.cmd) == 0
    page = show(session(proj, agent=agent))
    page.wait_for_timeout(300)
    assert page.inner_text("#save") == "Save" and page.inner_text("#savewhy") == "" and not page.is_visible("#savelater")


def test_a_draft_asked_for_on_the_page(proj, model, show):  # noqa: F811
    page = show(session(proj, model))
    assert page.inner_text("#save") == "Save"
    page.click("#askai")
    button(page, "Looks good")
    assert page.is_visible("#savelater") and not out_of(proj).exists()
    page.keyboard.press("Control+s")   # the draft is in no file yet: kept, not reviewed
    page.wait_for_function("document.querySelector('#st-msg').textContent.includes('not reviewed yet')")
    assert rev(proj)["complete"] is False
    button(page, "Looks good")
    page.click("#save")
    button(page, "Reviewed", enabled=False)
    assert rev(proj)["outcome"] == "accepted-unchanged"


@pytest.mark.parametrize("layout", ["side", "bar"])
def test_an_agents_reference_placed_by_hand(proj, show, layout):  # noqa: F811
    ref = proj / "papers" / "demo" / "ref.json"
    ref.write_text(json.dumps({"series": {"line": {"x": [1, 2, 3], "y": [0.2, 0.4, 0.6]}}}))
    f = proj / "papers" / "demo" / "panels" / "fig3.yaml"
    f.write_text(f.read_text() + "references:\n  paper: {path: papers/demo/ref.json, series: line, "
                                 "source: {from: figure, figure: 'Fig. 1', method: by-eye, by: agent}}\n")
    page = show(build_session(_args(review=("demo/fig3", "paper"), project=str(proj))), layout)
    assert page.inner_text("#save") == "Save"   # no axes yet
    for k, p in (("x1", at(0, 0)), ("x2", at(10, 0)), ("y1", at(0, 0)), ("y2", at(0, 1))):
        page.evaluate("([k, p]) => { setTool('calib'); calNext = k; click(p); }", [k, p])
    page.wait_for_function("S.series[0].points.length === 3")
    page.wait_for_function("document.querySelector('#save').textContent === 'Looks good'")
    assert page.is_visible("#save")
    grab(page, "line", 1)
    page.keyboard.press("Shift+ArrowUp")
    page.wait_for_function("document.querySelector('#save').textContent === 'Save, review done'")
    page.keyboard.press("Control+z")
    page.wait_for_function("document.querySelector('#save').textContent === 'Looks good'")


def test_bars_slid_onto_their_places(bars, show):  # noqa: F811
    ref = lambda: build_session(_args(review=("demo/fig3", "paper"), project=str(bars)))  # noqa: E731
    page = show(ref())
    for k, p in (("x1", at(0, 0)), ("x2", at(10, 0)), ("y1", at(0, 0)), ("y2", at(0, 1))):
        page.evaluate("([k, p]) => { setTool('calib'); calNext = k; click(p); }", [k, p])
    page.wait_for_function("S.series[0].points.length === 2")

    def drag(i, dx, dy):
        page.evaluate("() => { document.activeElement.blur(); setTool('edit'); }")
        x, y = page.evaluate("(i) => { const r = cv.getBoundingClientRect(), p = toScr(S.series[0].points[i].px); return [p[0] + r.x, p[1] + r.y]; }", i)
        page.mouse.move(x, y)
        page.mouse.down()
        page.mouse.move(x + dx, y + dy, steps=4)
        page.mouse.up()

    drag(0, 60, 2)
    drag(1, -50, -3)
    button(page, "Looks good")
    page.click("#save")
    button(page, "Reviewed", enabled=False)
    f = bars / "papers" / "demo" / "bars.json"
    doc = json.loads(f.read_text())
    assert doc["meta"]["review"]["outcome"] == "accepted-unchanged" and doc["series"]["rate"]["xy"]["y"] == [0.3, 0.61234567]
    to_json(bars)
    page = show(ref())
    assert page.evaluate("S.series[0].points.map((p) => p.px)") == doc["series"]["rate"]["meta"]["px"]   # not back in a row
    button(page, "Reviewed", enabled=False)
    drag(0, 0, 30)
    button(page, "Save, review done", enabled=False if page.evaluate("flags.length") else True)
    page.click("#save")
    button(page, "Reviewed", enabled=False)
    rev_ = json.loads(f.read_text())["meta"]["review"]
    assert rev_["outcome"] == "corrected" and rev_["changes"]["moved"] == 1


@pytest.mark.parametrize("ink, bg", [((0, 0, 0), "white"), ((0, 150, 136), "white"), ((214, 36, 159), "white"), ((255, 255, 255), "black")])
def test_a_placed_error_bar_shows_and_says_so(proj, show, tmp_path, ink, bg):  # noqa: F811
    from test_digitize_error_bars import ALL, X, fig, mean

    (tmp_path / "fig.png").write_bytes(fig(ALL, colour=ink, bg=bg))
    page = show(session(proj))
    for k, p in (("x1", at(0, 0)), ("x2", at(10, 0)), ("y1", at(0, 0)), ("y2", at(0, 1))):
        page.evaluate("([k, p]) => { setTool('calib'); calNext = k; click(p); }", [k, p])
    x, y = at(X[2], float(mean(X[2])))
    pixels = """([x, y]) => { zoomBox(regionBox()); draw(); const [a, b] = toScr([x, y]), q = devicePixelRatio, d = ctx.getImageData((a - 14) * q, (b - 34) * q, 28 * q, 68 * q).data; return [...d]; }"""
    page.evaluate("(p) => { setTool('add'); click(p); }", [x, y])
    page.wait_for_timeout(100)
    before = page.evaluate(pixels, [x, y])
    page.evaluate("(p) => { setTool('err'); click(p); }", [x + 1, y - 22])
    after = page.evaluate(pixels, [x, y])
    changed = sum(1 for i in range(0, len(before), 4) if sum(abs(before[i + j] - after[i + j]) for j in range(3)) > 200)
    assert changed > 100   # on top of a printed bar of the same colour, and still plainly there
    said = page.inner_text("#st-msg")
    assert said.startswith("error bar set on line, point 1 (x 2.2") and "± 0.055" in said
    page.evaluate("document.activeElement.blur()")
    page.keyboard.press("x")
    assert page.inner_text("#st-msg").startswith("error bar cleared on line, point 1")
