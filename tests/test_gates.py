import math

import numpy as np
import pytest

from pawtrace.data import Series
from pawtrace.gates import GateConfigError, evaluate, gates_hash, validate
from pawtrace.gates import library as L


def curve(y, x=None):
    return Series.from_y(y) if x is None else Series(x=x, y=y)


def test_window_mean_closed_vs_left():
    s = curve([1, 2, 3, 4])
    assert L.window_mean(s, hi=2) == 2.0  # x in {0,1,2}
    assert L.window_mean(s, hi=2, closed="left") == 1.5
    assert math.isnan(L.window_mean(s, lo=10))


def test_head_tail_and_block_means_min_count():
    s = curve(np.arange(65, dtype=float))
    assert L.head_mean(s, 5) == 2.0
    assert L.tail_mean(s, 5) == 62.0
    bm = L.block_means(s, width=30, count=3, min_count=30)
    assert bm[:2].tolist() == [14.5, 44.5] and math.isnan(bm[2])  # 5-sample tail isn't an episode


def test_pearson_trailing_vs_interior_missing():
    a = np.array([1.0, 2, 3, 4, 5, np.nan])
    b = np.array([1.0, 2, 3, 4, 6, 7])
    assert L.pearson(a, b) > 0.9  # trailing missing: shorter run
    a2 = np.array([1.0, np.nan, 3, 4, 5, 6])
    assert math.isnan(L.pearson(a2, b))  # interior missing: broken data
    assert math.isnan(L.pearson(a, b, trailing="nan"))  # strict: any missing entry


def test_half_crossing_and_max_abs():
    v = np.array([1.0, 1, 1, 1, 0.8, 0.6, 0.5, 0.5, 0.5, 0.5])
    assert L.half_crossing(v) == 5.0
    assert math.isnan(L.half_crossing(v[:7]))
    assert math.isnan(L.max_abs(np.array([0.1, np.nan])))


def test_within_block_std_removes_block_means():
    y = np.r_[np.full(30, 1.0), np.full(30, 5.0)]
    assert L.within_block_std(curve(y), lo=0, hi=60, block=30) == 0.0


def test_resample_and_value_at():
    a = curve([0.0, 10.0], x=[0.0, 10.0])
    b = curve([9, 9, 9], x=[0.0, 5.0, 10.0])
    assert L.resample(a, b).y.tolist() == [0.0, 5.0, 10.0]
    assert L.value_at(a, x=2.5) == 2.5
    bars = Series(x=["ctrl", "drug"], y=[3.0, 1.0], kind="bars")
    assert L.value_at(bars, label="drug") == 1.0
    assert math.isnan(L.value_at(bars, label="nope"))


def test_checks_fail_on_nan():
    nan = float("nan")
    assert not L.rel_close(nan, 1.0, 0.5)
    assert not L.less_than(nan, 1.0)
    assert not L.ratio_in_band(1.0, 0.0, [0, 2])
    assert not L.ratio_in_band(-1.0, -1.0, [0.5, 2], ref_positive=True)
    assert L.ratio_in_band(-1.0, -1.0, [0.5, 2])


BAR_CFG = {
    "metrics": {
        "ours_drop": {"op": "sub", "a": "ours_ctrl", "b": "ours_drug"},
        "paper_drop": {"op": "sub", "a": "paper_ctrl", "b": "paper_drug"},
        "ours_ctrl": {"op": "value_at", "of": "run.bars", "label": "ctrl"},
        "ours_drug": {"op": "value_at", "of": "run.bars", "label": "drug"},
        "paper_ctrl": {"op": "value_at", "of": "ref.paper", "label": "ctrl"},
        "paper_drug": {"op": "value_at", "of": "ref.paper", "label": "drug"},
    },
    "gates": {
        "order": {"check": "label_order", "of": "run.bars", "order": ["ctrl", "mid", "drug"], "why": "ordering"},
        "drop": {"check": "ratio_in_band", "value": "ours_drop", "ref": "paper_drop", "band": [0.5, 2], "why": "size"},
        "info": {"check": "at_least", "value": "ours_ctrl", "min": 100, "required": False},
    },
}


def test_bar_chart_gates_and_info_gate():
    inputs = {
        "run.bars": Series(x=["ctrl", "mid", "drug"], y=[10.0, 7.0, 4.0], kind="bars"),
        "ref.paper": Series(x=["ctrl", "mid", "drug"], y=[9.0, 6.5, 5.0], kind="bars"),
    }
    rep = evaluate(BAR_CFG, inputs)
    assert rep.verdicts == {"order": True, "drop": True, "info": False}
    assert rep.passed  # info gate doesn't count
    out = rep.to_json()
    assert out["n_required"] == 2 and out["metrics"]["ours_drop"] == 6.0


def test_missing_input_fails_gate_not_report():
    rep = evaluate(BAR_CFG, {"run.bars": Series(x=["ctrl"], y=[1.0])})
    assert not rep.results["drop"].passed
    assert "missing input series" in rep.results["drop"].error


def test_validate_and_cycles():
    assert validate({"metrics": {"a": {"op": "nope"}}, "gates": {"g": {"check": "at_least", "value": "zz", "min": 0}}})
    cyc = {"metrics": {"a": {"op": "sub", "a": "b", "b": 1}, "b": {"op": "sub", "a": "a", "b": 1}},
           "gates": {"g": {"check": "at_least", "value": "a", "min": 0}}}
    with pytest.raises(GateConfigError, match="cycle"):
        evaluate(cyc, {})
    with pytest.raises(GateConfigError):
        evaluate({"gates": {"g": {"check": "bogus"}}}, {})


def test_gates_hash_ignores_notes():
    a = {"metrics": {}, "gates": {"g": {"check": "at_least", "value": 1, "min": 0, "why": "x"}}}
    b = {"metrics": {}, "gates": {"g": {"check": "at_least", "value": 1, "min": 0, "why": "y", "history": [1]}}}
    c = {"metrics": {}, "gates": {"g": {"check": "at_least", "value": 1, "min": 0.1}}}
    assert gates_hash(a) == gates_hash(b) != gates_hash(c)


# --- windows, smoothing, progress, arithmetic and conditions ---------------


def test_window_stat_percentile_and_window_fraction():
    s = curve(np.arange(1.0, 101.0))  # 1..100 at x 0..99
    assert L.window_stat(s, "percentile", q=25) == float(np.percentile(s.y, 25))
    assert L.window_stat(s, "percentile", q=50) == L.window_stat(s, "median")
    with pytest.raises(TypeError):
        L.window_stat(s, "percentile")
    assert L.window_fraction(s, lo=90, at_least=95.5) == 0.5  # x 90..99 -> y 91..100
    assert L.window_fraction(s, hi=9, at_most=2) == 0.2
    assert math.isnan(L.window_fraction(s, lo=500, at_least=0))
    with pytest.raises(TypeError):
        L.window_fraction(s, at_least=1, at_most=2)


def test_smooth_shrink_edges():
    s = curve([0.0, 0.0, 3.0, 0.0, 0.0])
    pad = L.smooth(s, 3)
    shrink = L.smooth(s, 3, edges="shrink")
    assert pad.y.tolist() == [0.0, 1.0, 1.0, 1.0, 0.0]
    assert shrink.y.tolist() == [0.0, 1.0, 1.0, 1.0, 0.0]
    edge = L.smooth(curve([3.0, 0.0, 0.0, 0.0]), 4, edges="shrink")
    # window i-2 .. i+1: first sample averages y[0:2] only
    assert edge.y[0] == 1.5 and edge.y[1] == 1.0


def test_on_grid_progress_first_x():
    s = curve([10.0, 10.0, 6.0, 2.0, 2.0], x=[0.0, 1.0, 2.0, 3.0, 4.0])
    g = L.on_grid(s, 0, 4, 9)  # x step 0.5
    assert g.xf.tolist() == [0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0]
    p = L.progress(g, start=10.0, end=2.0)
    assert p.y[0] == 0.0 and p.y[-1] == 1.0
    assert L.first_x(p, at_least=0.5) == 2.0  # y 6 is halfway from 10 to 2
    assert math.isnan(L.first_x(p, at_least=1.5))
    assert L.first_x(g, at_most=4.0) == 2.5
    assert np.isnan(L.progress(g, start=10.0, end=2.0, direction="up").y).all()
    assert np.isnan(L.progress(g, start=5.0, end=5.0).y).all()  # no movement: undefined
    assert L.on_grid(s, 4, 6, 3).y.tolist() == [2.0, 2.0, 2.0]  # end value held past the data


def test_elementwise_arithmetic_and_abs():
    a = curve([1.0, 2.0, 3.0])
    b = curve([1.0, 1.0, 0.0])
    assert L.sub(3.0, 1.0) == 2.0 and isinstance(L.sub(3.0, 1.0), float)
    d = L.sub(a, b)
    assert isinstance(d, Series) and d.y.tolist() == [0.0, 1.0, 3.0]
    r = L.ratio(a, b)
    assert r.y[:2].tolist() == [1.0, 2.0] and math.isnan(r.y[2])
    assert L.mul(a, 2.0).y.tolist() == [2.0, 4.0, 6.0]
    with pytest.raises(ValueError):
        L.sub(a, curve([1.0, 2.0, 3.0], x=[0.0, 1.0, 5.0]))
    assert L.abs_(-2.5) == 2.5
    assert L.abs_(L.sub(b, a)).y.tolist() == [0.0, 1.0, 3.0]


def test_across_and_only_if():
    assert L.across([3.0, 1.0, 2.0], "ptp") == 2.0
    assert L.across([30.0, 25], "min") == 25.0
    assert math.isnan(L.across([1.0, float("nan")], "mean"))
    assert L.only_if(4.2, 500.0, min=500) == 4.2
    assert math.isnan(L.only_if(4.2, 499.0, min=500))
    assert np.isnan(L.only_if(curve([1.0, 2.0]), 1.0, min=2).y).all()


def test_in_range_closed():
    assert L.in_range(150.0, 150, 187.5)
    assert not L.in_range(150.0, 150, 187.5, closed="right")
    assert L.in_range(187.5, 150, 187.5, closed="right")
    assert not L.in_range(187.5, 150, 187.5, closed="neither")


def test_gate_config_with_new_ops():
    run = curve([10.0, 10.0, 10.0, 7.0, 4.0, 4.0, 4.0])
    cfg = {
        "metrics": {
            "pre": {"op": "window_mean", "of": "run.y", "hi": 2},
            "late": {"op": "window_mean", "of": "run.y", "lo": 4},
            "g": {"op": "on_grid", "of": "run.y", "lo": 2, "hi": 6, "n": 41},
            "prog": {"op": "progress", "of": "g", "start": "pre", "end": "late", "direction": "down"},
            "t50": {"op": "first_x", "of": "prog", "at_least": 0.5},
            "levels": {"op": "across", "of": ["pre", "late", 99], "stat": "max"},
        },
        "gates": {
            "t50_at_3": {"check": "abs_diff_at_most", "a": "t50", "b": 3.0, "max": 1e-9},
            "max_is_99": {"check": "equals", "value": "levels", "expected": 99},
        },
    }
    rep = evaluate(cfg, {"run.y": run})
    assert rep.passed, rep.to_json()


def test_from_y_scalar_is_one_sample():
    s = Series.from_y(True)
    assert len(s) == 1 and s.y.tolist() == [1.0] and s.xf.tolist() == [0.0]


def test_tiny_units_are_not_mistaken_for_zero_or_flat():
    # Real units can be tiny (a power spectrum in V^2/Hz near 1e-13): zero and flat are judged
    # against exact zero or the values' own size, never an absolute epsilon.
    u = 1e-13
    assert L.ratio(3 * u, u) == pytest.approx(3.0)
    r = L.ratio(curve([2 * u, 3 * u, 1.0]), curve([u, u, 0.0]))
    assert r.y[:2].tolist() == pytest.approx([2.0, 3.0]) and math.isnan(r.y[2])
    assert math.isnan(L.ratio(1.0, 0.0)) and math.isnan(L.ratio(1.0, float("nan")))
    assert math.isnan(L.ratio(1.0, u, eps=1e-12))  # an absolute floor is still there on request
    assert math.isnan(L.ratio(curve([1.0]), curve([u]), eps=1e-12).y[0])
    assert L.ratio_in_band(2 * u, u, [1.5, 2.5]) and not L.ratio_in_band(2 * u, 0.0, [0, 10])
    assert L.rel_close(1.05 * u, u, 0.1) and not L.rel_close(2 * u, u, 0.1)
    assert L.rel_close(0.0, 0.0, 0.1) and not L.rel_close(u, 0.0, 0.1)
    assert L.progress(curve([4 * u, 3 * u, 2 * u]), 4 * u, 2 * u).y.tolist() == pytest.approx([0, 0.5, 1])
    assert np.isnan(L.progress(curve([u, u]), u, u).y).all()
    y = np.array([1.0, 3, 2, 5, 4]) * u
    assert L.pearson(y, 2 * y) == pytest.approx(1.0)
    assert L.pearson_curves(curve(y), curve(2 * y)) == pytest.approx(1.0)
    assert math.isnan(L.pearson(np.full(5, u), y))  # a flat series still has no r
    # roundoff-sized denominators next to their numerator are zero, at any scale
    assert math.isnan(L.ratio(1.0, 1e-13)) and math.isnan(L.ratio(u, 1e-26))
    assert math.isnan(L.ratio(curve([u]), curve([1e-26])).y[0]) and L.ratio(0.0, u) == 0.0
    assert not L.ratio_in_band(1.0, 1e-13, [0, 1e20])
    # flat is relative to float roundoff, not to a large offset's size
    off = 1e5 + np.array([1.0, 3, 2, 5, 4]) * 1e-8
    assert L.pearson(off, off) == pytest.approx(1.0)
    assert math.isnan(L.pearson(np.array([np.nan, np.nan]), np.array([1.0, 2.0]), min_n=0))


def test_tiny_unit_spectrum_gates_end_to_end():
    f = np.arange(0.0, 201.0)
    pd = 1e-15 + 9.5e-14 * np.exp(-0.5 * ((f - 26) / 1.5) ** 2)  # a narrow 26 Hz peak, V^2/Hz
    dbs = 0.07 * pd + 1.5e-14 * np.exp(-0.5 * ((f - 130) / 1.0) ** 2)
    cfg = {
        "metrics": {
            "pd_peak": {"op": "window_stat", "of": "run.pd", "stat": "max", "lo": 24, "hi": 27},
            "pd_beta": {"op": "window_stat", "of": "run.pd", "stat": "max", "lo": 13, "hi": 30},
            "pd_bg": {"op": "window_stat", "of": "run.pd", "stat": "median", "lo": 5, "hi": 100},
            "dbs_beta": {"op": "window_stat", "of": "run.dbs", "stat": "mean", "lo": 22, "hi": 30},
            "pd_beta_mean": {"op": "window_stat", "of": "run.pd", "stat": "mean", "lo": 22, "hi": 30},
            "peak_share": {"op": "ratio", "a": "pd_peak", "b": "pd_beta"},
            "narrow": {"op": "ratio", "a": "pd_peak", "b": "pd_bg"},
            "suppression": {"op": "ratio", "a": "dbs_beta", "b": "pd_beta_mean"},
        },
        "gates": {
            "peak_in_window": {"check": "at_least", "value": "peak_share", "min": 0.999, "why": "t"},
            "narrowband": {"check": "at_least", "value": "narrow", "min": 5, "why": "t"},
            "suppressed": {"check": "at_most", "value": "suppression", "max": 0.5, "why": "t"},
        },
    }
    rep = evaluate(cfg, {"run.pd": Series(x=f, y=pd), "run.dbs": Series(x=f, y=dbs)})
    assert rep.passed, rep.to_json()


# -- an undefined comparison never passes ---------------------------------------------------------


def judged(metric, check, **series):
    cfg = {"metrics": {"m": metric}, "gates": {"g": check}}
    return evaluate(cfg, {k.replace("_", ".", 1): v for k, v in series.items()}).results["g"]


def test_a_fraction_of_missing_samples_fails():
    low = {"check": "at_most", "value": "m", "max": 0.1}
    op = {"op": "window_fraction", "of": "run.y", "at_least": 5}
    assert judged(op, low, run_y=curve([1.0, 2.0])).passed
    assert not judged(op, low, run_y=curve([np.nan] * 4)).passed
    assert not judged(op, low, run_y=curve([1.0, np.nan])).passed


@pytest.mark.parametrize("other", [curve([1.0, 2, 3, 4]), curve([1.0, 2, 3, 4, 5, 6])])
def test_vectors_of_other_lengths_are_an_error(other):
    five = curve([1.0, 2, 3, 4, 5])
    r = judged({"op": "pearson", "a": "run.y", "b": "ref.y"}, {"check": "at_least", "value": "m", "min": 0.9}, run_y=other, ref_y=five)
    assert not r.passed and "lengths differ" in r.error
    cfg = {"metrics": {"e": {"op": "rel_err", "a": "run.y", "b": "ref.y"}, "m": {"op": "max_abs", "of": "e"}},
           "gates": {"g": {"check": "at_most", "value": "m", "max": 0.1}}}
    r = evaluate(cfg, {"run.y": other, "ref.y": five}).results["g"]
    assert not r.passed and "lengths differ" in r.error


def test_labels_in_another_order_are_an_error():
    ours = Series(x=["d", "c", "b", "a"], y=[1.0, 2, 3, 4], kind="bars")
    paper = Series(x=["a", "b", "c", "d"], y=[1.0, 2, 3, 4], kind="bars")
    for op in (L.pearson, L.rel_err):
        with pytest.raises(ValueError, match="another order"):
            op(ours, paper)
        op(paper, paper)


def test_nothing_to_resample_is_missing_not_held():
    ours, paper = curve([1.0, 1.0], x=[0.0, 1.0]), curve([1.0, 1.0, 1.0], x=[0.5, 1.0, 9.0])
    got = L.resample(ours, paper).y
    assert got[:2].tolist() == [1.0, 1.0] and math.isnan(got[2])
    assert np.isnan(L.on_grid(ours, lo=5, hi=6, n=3).y).all()
    assert L.on_grid(ours, lo=0.5, hi=2, n=2).y.tolist() == [1.0, 1.0]  # held past one end, as documented


def test_curves_that_barely_overlap_have_no_correlation():
    x = np.arange(101.0)
    ours, paper = curve(x, x=x), curve(x, x=x + 95)
    assert math.isnan(L.pearson_curves(ours, paper))
    assert L.pearson_curves(ours, paper, min_overlap=0.01) == pytest.approx(1.0)
    assert L.pearson_curves(ours, curve(x, x=x + 20)) == pytest.approx(1.0)
    assert math.isnan(L.pearson_curves(ours, curve(x, x=x + 20), lo=0, hi=30))  # 10 of the 30 asked for


@pytest.mark.parametrize("ref", [0.0, -2.0])
def test_a_fraction_of_nothing_fails(ref):
    assert L.at_least_fraction(3.0, 2.0, frac=0.7)
    assert not L.at_least_fraction(0.0, ref, frac=0.7)
    assert not L.at_least_fraction(3.0, ref, frac=0.7)


def test_series_at_other_x_are_an_error():
    a, b = curve([1.0, 2, 3, 4], x=[0, 1, 2, 3]), curve([1.0, 2, 3, 4], x=[100, 101, 102, 103])
    for op in (L.pearson, L.rel_err):
        with pytest.raises(ValueError, match="different x"):
            op(a, b)


def test_a_run_that_covers_a_sliver_has_no_correlation():
    paper = curve(np.arange(100.0))
    assert math.isnan(L.pearson(L.resample(curve(np.arange(5.0)), paper), paper))
    assert L.pearson(L.resample(curve(np.arange(60.0)), paper), paper) == pytest.approx(1.0)
