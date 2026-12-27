"""Printed error bars aren't stretches the trace missed, and nothing else gets away with looking like one."""
from __future__ import annotations

import io

import numpy as np
import pytest

from pawtrace.digitize import checks
from test_digitize_draft import BOX, H, W, Image, ImageDraw, at, kinds, state

X = np.linspace(0.6, 9.4, 12)


def mean(x):
    return 0.45 + 0.3 * np.cos(np.asarray(x) * 0.5)


def fig(bars, level=mean, cap=6, marker=4, colour=(0, 0, 0), extra=None, bg="white") -> bytes:
    """A line with markers; ``bars``: {point: (up, down)} in pixels."""
    im = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(im)
    d.rectangle(BOX, outline="black" if bg == "white" else "white", width=2)
    d.line([tuple(at(a, float(level(a)))) for a in np.linspace(X[0], X[-1], 600)], fill=colour, width=2)
    for i, (up, down) in bars.items():
        x, y = (round(v) for v in at(X[i], float(level(X[i]))))
        d.line([x, y - up, x, y + down], fill=colour, width=2)
        for e in ([y - up] if up else []) + ([y + down] if down else []):
            if cap:
                d.line([x - cap, e, x + cap, e], fill=colour, width=2)
    if marker:
        for a in X:
            x, y = at(a, float(level(a)))
            d.ellipse([x - marker, y - marker, x + marker, y + marker], fill=colour)
    if extra:
        extra(d)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def pts(level=mean, skip=()) -> list[list[float]]:
    return [at(a, float(level(a))) for i, a in enumerate(X) if i not in skip]


def run(data, points):
    res = checks.run_checks(data, state(points))
    (line,) = [c for c in res["checks"] if c["check"] == "line"]
    assert line["ran"], line
    return res["flags"], line.get("bars", 0)


ALL = {i: (18 + 2 * (i % 5), 18 + 2 * (i % 5)) for i in range(len(X))}


@pytest.mark.parametrize("marker, colour, bg", [(4, (0, 0, 0), "white"), (0, (200, 30, 30), "white"), (6, (0, 90, 200), "white"), (4, (255, 220, 80), "black")])
def test_error_bars_arent_flagged(marker, colour, bg):
    flags, bars = run(fig(ALL, marker=marker, colour=colour, bg=bg), pts())
    assert flags == [] and bars == len(X)


def test_clicks_a_little_off_the_middle():
    jitter = np.random.default_rng(1).uniform(-1.5, 1.5, (len(X), 2))
    assert run(fig(ALL), (np.array(pts()) + jitter).tolist())[0] == []


def test_a_few_capped_bars_are_enough():
    assert run(fig({3: (22, 22)}), pts()) == ([], 1)


@pytest.mark.parametrize("bars, cap", [
    ({5: (30, 0)}, 6), ({5: (0, 30)}, 6), ({5: (40, 15)}, 6),      # one-sided, uneven
    ({5: (30, 30)}, 0), (dict.fromkeys(range(12), (30, 30)), 0),   # no crossbars: could be spikes
    ({5: (130, 130)}, 6),                                          # not short
])
def test_unclear_strokes_stay_flagged(bars, cap):
    flags, n = run(fig(bars, cap=cap), pts())
    assert kinds({"flags": flags}, "missed") and n == 0


@pytest.mark.parametrize("drift", [0, 0.01, 0.04])
def test_two_sided_spikes_on_a_baseline_stay_flagged(drift):
    flat = lambda x: 0.3 + drift * np.asarray(x)  # noqa: E731
    flags, n = run(fig(ALL, level=flat, cap=0, marker=0), pts(flat))
    assert len(flags) >= len(X) and n == 0


def test_a_skipped_marker_shows():
    flags, n = run(fig(ALL), pts(skip=(4,)))
    assert n == len(X) - 1 and len(flags) >= 1
    assert all(f["box"][0] < at(X[4], 0)[0] < f["box"][2] for f in flags)


def test_a_line_that_goes_on_from_a_bar_stays_flagged():
    def branch(d):
        x, y = at(X[6], float(mean(X[6])))
        d.line([x, y - 22, x + 60, y - 70], fill=(0, 0, 0), width=2)
    flags, _ = run(fig({6: (22, 22)}, extra=branch), pts())
    assert any(f["kind"] == "missed" and f["box"][2] > at(X[6], 0)[0] + 50 for f in flags)


@pytest.mark.parametrize("cap", [6, 0])
@pytest.mark.parametrize("first", range(1, 9, 2))
def test_damaged_traces_with_error_bars(first, cap):
    data, good = fig(ALL, cap=cap), pts()
    lo, hi = good[first][0], good[first + 1][0]
    over = lambda fs: any(f["box"][0] < hi and f["box"][2] > lo for f in fs)  # noqa: E731
    assert over(run(data, pts(skip=(first, first + 1)))[0])                       # cut straight across
    off = [[x, y - (16 if i in (first, first + 1) else 0)] for i, (x, y) in enumerate(good)]
    assert over(run(data, off)[0])                                                # pushed off the line
    assert run(data, good[:first + 2])[0]                                         # stops early


def test_a_real_wave_the_trace_cuts_through():
    """Points where a fast wave crosses the trace: every one has print straight above and below it."""
    x = np.linspace(X[0], X[-1], 5000)
    for period in (0.16, 0.3, 0.8):
        im = Image.new("RGB", (W, H), "white")
        d = ImageDraw.Draw(im)
        d.rectangle(BOX, outline="black", width=2)
        d.line([tuple(at(a, float(mean(a) + 0.08 * np.sin(2 * np.pi * a / period)))) for a in x], fill=(0, 0, 0), width=1)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        zero = np.arange(np.ceil(X[0] / period), X[-1] / period) * period
        res = checks.run_checks(buf.getvalue(), state([at(a, float(mean(a))) for a in zero]))
        line = next(c for c in res["checks"] if c["check"] == "line")
        assert res["flags"] and "bars" not in line, period


def test_a_terminal_says_what_was_left_out():
    from pawtrace.digitize.command import check_lines

    out = "\n".join(check_lines(checks.run_checks(fig(ALL), state(pts()))))
    assert f"left out: printed error bars at {len(X)} points of line" in out
