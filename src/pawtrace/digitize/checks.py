"""Plain-code checks on a trace over its figure: where should a person look first?

No model is involved. Two checks, both on the figure's own pixels:

- ``ticks``: does each axis click sit on a printed tick mark? It finds the axis line under the two
  clicks and the short marks that stick out of it. It can't read numbers, so a click on the wrong tick
  passes.
- ``line``: does each traced curve stay on its line? It takes the line's colour from the pixels under
  the trace, then reports stretches of the trace with no line under them (``off-line``) and stretches
  of the line the trace doesn't follow (``missed``). Printed error bars on placed points aren't missed
  line; they're left out where that's certain (``error_bars``) and counted (``bars``).

Every check says whether it ran, and why not when it couldn't. No flags means only that these two found
nothing; it never means the trace is right.

``run_checks`` takes the page's own state (pixels), so it works on a draft, on a trace a person is
still editing and on a saved file. Decoding the image needs Pillow (the ``extract`` extra); without it
every check reports that it couldn't run.
"""
from __future__ import annotations

import io
from typing import Any

import numpy as np

MAX_FLAGS = 12       # per series: past this the first ones already say "look at all of it"
INK = 60.0           # RGB distance from the background that counts as printed
MAX_PIXELS = 40_000_000


class CantCheck(ValueError):
    """Why a check couldn't run, in words for the reviewer."""


# -- the image ---------------------------------------------------------------------


def load_pixels(data: bytes) -> np.ndarray:
    """RGB floats (h, w, 3), upright as a browser shows it, on white where it's transparent."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise CantCheck("reading the image needs Pillow: pip install pawtrace[extract]") from None
    try:
        im = Image.open(io.BytesIO(data))
        if im.width * im.height > MAX_PIXELS:
            raise CantCheck(f"the image is too large to check ({im.width} x {im.height} pixels)")
        im = ImageOps.exif_transpose(im).convert("RGBA")
        white = Image.new("RGBA", im.size, (255, 255, 255, 255))
        return np.asarray(Image.alpha_composite(white, im).convert("RGB"), dtype=np.float32)
    except (OSError, Image.DecompressionBombError) as exc:
        raise CantCheck(f"the image couldn't be read: {exc}") from None


def background(rgb: np.ndarray) -> np.ndarray:
    """The most common colour."""
    q = (rgb.reshape(-1, 3) // 8).astype(np.int64)
    key = q[:, 0] << 10 | q[:, 1] << 5 | q[:, 2]
    top = np.bincount(key).argmax()
    return np.median(rgb.reshape(-1, 3)[key == top], axis=0)


def _runs(b: np.ndarray) -> list[tuple[int, int]]:
    """[start, end) of every run of True."""
    d = np.diff(np.r_[0, np.asarray(b, dtype=np.int8), 0])
    return list(zip(np.flatnonzero(d == 1).tolist(), np.flatnonzero(d == -1).tolist()))


def _grow(mask: np.ndarray, r: float) -> np.ndarray:
    """``mask`` grown by a disc of radius ``r``."""
    h, w = mask.shape
    out = np.zeros_like(mask)
    n = int(r)
    for dy in range(-n, n + 1):
        k = int((r * r - dy * dy) ** 0.5)
        src = mask[max(0, -dy):h - max(0, dy)]
        if not src.size:
            continue
        c = np.cumsum(np.pad(src, ((0, 0), (k + 1, k))), axis=1, dtype=np.int32)
        out[max(0, dy):h - max(0, -dy)] |= (c[:, 2 * k + 1:] - c[:, :w]) > 0
    return out


def _label(mask: np.ndarray) -> np.ndarray:
    """Connected parts (8 neighbours), numbered from 1; 0 outside."""
    lab = np.zeros(mask.shape, dtype=np.int32)
    parent = [0]

    def root(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    prev: list[tuple[int, int, int]] = []
    for y in np.flatnonzero(mask.any(axis=1)).tolist():
        if prev and prev_y != y - 1:
            prev = []
        cur = []
        for a, b in _runs(mask[y]):
            parent.append(len(parent))
            i = len(parent) - 1
            for pa, pb, pi in prev:
                if pa <= b and a <= pb:
                    ri, rp = root(i), root(pi)
                    parent[max(ri, rp)] = min(ri, rp)
            lab[y, a:b] = i
            cur.append((a, b, i))
        prev, prev_y = cur, y
    return np.array([root(i) for i in range(len(parent))], dtype=np.int32)[lab]


# -- tick marks --------------------------------------------------------------------


def axis_line(ink: np.ndarray, a: tuple[float, float], b: tuple[float, float]) -> tuple[int, int, int, int]:
    """The printed axis under two clicks, for an axis that runs along the columns.

    ``a``/``b`` are (along, across). Returns (first row, last row, first column, last column).
    """
    h, w = ink.shape
    if abs(a[1] - b[1]) > max(4.0, 0.03 * abs(a[0] - b[0])):
        raise CantCheck("the axis isn't straight along the image")
    lo, hi = sorted((int(np.clip(a[0], 0, w - 1)), int(np.clip(b[0], 0, w - 1))))
    if hi - lo < 10:
        raise CantCheck("the two clicks are too close together")
    at = (a[1] + b[1]) / 2
    full = ink[:, lo:hi + 1].mean(axis=1) >= 0.9
    rows = np.flatnonzero(full)
    if not rows.size or abs(rows + 0.5 - at).min() > max(12.0, 0.15 * h):
        raise CantCheck("no printed axis line near the clicks")
    r0 = r1 = int(rows[abs(rows + 0.5 - at).argmin()])
    while r0 > 0 and full[r0 - 1]:
        r0 -= 1
    while r1 < h - 1 and full[r1 + 1]:
        r1 += 1
    if r1 - r0 + 1 > max(8, 0.02 * h):
        raise CantCheck("no printed axis line near the clicks, only a filled area")
    # along the whole line: through small gaps, up to where it ends
    on = ink[r0:r1 + 1].any(axis=0)
    e0, e1 = lo, hi
    while e0 > 0 and on[max(0, e0 - 3):e0].any():
        e0 -= 1
    while e1 < w - 1 and on[e1 + 1:e1 + 4].any():
        e1 += 1
    while not on[e0]:
        e0 += 1
    while not on[e1]:
        e1 -= 1
    return r0, r1, e0, e1


def tick_marks(ink: np.ndarray, line: tuple[int, int, int, int], printed: np.ndarray) -> tuple[list[float], list[float]]:
    """(tick marks along the axis, other places where a mark could be hidden).

    ``ink``: only what's printed in the axis's own colour; ``printed``: anything. A mark can hide in the
    corner, or under a curve where the even spacing of the others says there is one.
    """
    h, w = ink.shape
    r0, r1, e0, e1 = line
    reach = int(max(14, 0.05 * h))
    widest = max(4, int(0.012 * (e1 - e0)))
    a, b = max(0, e0 - 3), min(w, e1 + 4)
    best: list[float] = []
    corners = [e0 + 0.5, e1 + 0.5]
    inward = False
    mid = h / 2
    for part, side in ((ink[r1 + 1:r1 + 1 + reach, a:b], 1), (ink[max(0, r0 - reach):r0, a:b][::-1], -1)):
        if part.shape[0] < 2:
            continue
        run = np.where(part.all(axis=0), part.shape[0], (~part).argmax(axis=0))
        # (middle, length) of each narrow mark that sticks out of the line; the frame's own sides aren't marks
        marks = [((s + e) / 2 + a, int(np.median(run[s:e]))) for s, e in _runs(run >= 2) if e - s <= widest]
        # (the line may run past them, by the other axis's tick)
        sides = [m for m in marks if m[1] >= part.shape[0] and min(abs(m[0] - e0), abs(m[0] - e1)) <= reach]
        corners += [m[0] for m in sides]
        marks = [m for m in marks if m not in sides]
        # tick marks come in sets of one length; a curve that touches the axis doesn't
        good = [m[0] for m in marks if sum(abs(m[1] - n[1]) <= max(1, 0.15 * m[1]) for n in marks) >= 2]
        if len(good) > len(best):
            best, inward = good, (side < 0) == ((r0 + r1) / 2 > mid)
    hidden = corners if best and inward else []
    gaps = np.diff(sorted(best))
    if len(gaps) >= 2 and gaps.min() >= 6:
        step = float(np.median(gaps))
        n = np.round((np.array(best) - best[0]) / step)
        if len(set(n.tolist())) == len(best):
            step, start = np.polyfit(n, best, 1)
            if abs(start + step * n - best).max() <= 1.5:
                for i in range(int(np.floor((e0 - start) / step)), int(np.ceil((e1 - start) / step)) + 1):
                    at = start + step * i
                    c = int(at)
                    if e0 <= at <= e1 + 1 and abs(np.array(best) - at).min() > 2 and any(
                            0 <= q < h and printed[q, max(0, c - 1):c + 2].any() for q in (r0 - 2, r1 + 2)):
                        hidden = [*hidden, float(at)]
    return best, hidden


def check_ticks(rgb: np.ndarray, bg: np.ndarray, cal: dict[str, Any], offset: tuple[int, int]) -> tuple[list[dict], list[dict], dict]:
    """(flags, reports, lines found per axis)."""
    ink_all = np.linalg.norm(rgb - bg, axis=2) > INK
    size = rgb.shape[:2]
    flags: list[dict[str, Any]] = []
    ran: list[dict[str, Any]] = []
    lines: dict[str, Any] = {}
    for ax in ("x", "y"):
        k = 0 if ax == "x" else 1
        ink = ink_all if ax == "x" else ink_all.T
        clicks = [(p["px"][k] - offset[k], p["px"][1 - k] - offset[1 - k]) for p in cal[ax]["points"]]
        try:
            line = lines[ax] = axis_line(ink, *clicks)
            pix = rgb if ax == "x" else rgb.transpose(1, 0, 2)
            a, b = sorted(int(np.clip(c[0], 0, size[1 - k] - 1)) for c in clicks)
            own = np.median(pix[line[0]:line[1] + 1, a:b + 1].reshape(-1, 3), axis=0)
            marks, frame = tick_marks(ink & colour_mask(pix, bg, own, soft=0.3, strong=9.0), line, ink)
            if not marks:
                raise CantCheck("no tick marks found on the axis line")
        except CantCheck as exc:
            ran.append({"check": "ticks", "axis": ax, "ran": False, "why": str(exc)})
            continue
        ran.append({"check": "ticks", "axis": ax, "ran": True, "marks": len(marks)})
        span = abs(clicks[0][0] - clicks[1][0])
        tol = max(2.5, 0.005 * span)
        for i, (c, _) in enumerate(clicks):
            near = min([*marks, *frame], key=lambda m: abs(m - c))
            if abs(near - c) <= tol:
                continue
            row = (line[0] + line[1] + 1) / 2
            spot = [c + offset[k], row + offset[1 - k]]
            mark = [near + offset[k], row + offset[1 - k]]
            if ax == "y":
                spot, mark = spot[::-1], mark[::-1]
            pad = max(8.0, abs(near - c) + 4)
            flags.append({"check": "ticks", "kind": "tick", "axis": ax, "click": f"{ax}{i + 1}",
                          "box": [spot[0] - pad, spot[1] - pad, spot[0] + pad, spot[1] + pad],
                          "nearest": [round(v, 1) for v in mark],
                          "text": f"{ax.upper()}{i + 1} is {abs(near - c):.0f} px from the nearest tick mark"})
    return flags, ran, lines


# -- the line under a curve ----------------------------------------------------------


def _polyline(points: list[dict[str, Any]], offset: tuple[int, int]) -> np.ndarray:
    """The curve as it's saved and drawn: points joined in x order, one sample per pixel."""
    p = np.array([q["px"] for q in points], dtype=float).reshape(-1, 2) - offset
    p = p[np.argsort(p[:, 0], kind="stable")]
    out = []
    for a, b in zip(p[:-1], p[1:]):
        n = max(1, int(np.ceil(np.hypot(*(b - a)))))
        out.append(a + (b - a) * (np.arange(n) / n)[:, None])
    return np.vstack([*out, p[-1:]])


def _raster(poly: np.ndarray, shape: tuple[int, int]) -> np.ndarray:
    m = np.zeros(shape, dtype=bool)
    x, y = np.floor(poly).astype(int).T
    ok = (x >= 0) & (y >= 0) & (x < shape[1]) & (y < shape[0])
    m[y[ok], x[ok]] = True
    return m


def line_colour(rgb: np.ndarray, bg: np.ndarray, poly: np.ndarray) -> np.ndarray:
    """The colour most of the trace runs on: the strongest print close to each of up to 200 spots."""
    h, w = rgb.shape[:2]
    found = []
    for x, y in poly[np.linspace(0, len(poly) - 1, min(200, len(poly))).astype(int)]:
        for r in (2, 6):
            x0, y0 = max(0, int(x) - r), max(0, int(y) - r)
            box = rgb[y0:int(y) + r + 1, x0:int(x) + r + 1].reshape(-1, 3) if x < w and y < h and x >= 0 and y >= 0 else np.zeros((0, 3))
            if not len(box):
                break
            far = np.linalg.norm(box - bg, axis=1)
            if far.max() > INK:
                # colours before black, as the page does: axes, outlines and text are black
                found.append(box[np.where(far > INK, far + 2 * (box.max(axis=1) - box.min(axis=1)), -1).argmax()])
                break
    if len(found) < 5:
        raise CantCheck("there's nothing printed under most of the trace")
    f = np.array(found)
    near = np.linalg.norm(f[:, None] - f[None], axis=2) < 70
    return np.median(f[near[near.sum(axis=1).argmax()]], axis=0)


def colour_mask(rgb: np.ndarray, bg: np.ndarray, colour: np.ndarray, soft: float = 0.45, strong: float = 1.6) -> np.ndarray:
    """Pixels of that colour, its soft edges (mixes with the background) included.

    ``soft``/``strong``: how much fainter or stronger than the colour still counts."""
    d = colour - bg
    size = float(np.linalg.norm(d))
    v = rgb - bg
    a = v @ d / size**2
    rest = np.linalg.norm(v - a[..., None] * d, axis=2)
    return (a > soft) & (a < strong) & (rest < 0.2 * size)


def _spans(mask: np.ndarray, axis: int) -> np.ndarray:
    """At each True pixel, how long its run along ``axis`` is."""
    m = mask if axis == 1 else mask.T
    out = np.zeros(m.shape, dtype=np.int32)
    for i in np.flatnonzero(m.any(axis=1)).tolist():
        for a, b in _runs(m[i]):
            out[i, a:b] = b - a
    return out if axis == 1 else out.T


def _box_of(ys: np.ndarray, xs: np.ndarray, offset: tuple[int, int], pad: float = 4.0) -> list[float]:
    return [float(xs.min() + offset[0] - pad), float(ys.min() + offset[1] - pad),
            float(xs.max() + 1 + offset[0] + pad), float(ys.max() + 1 + offset[1] + pad)]


def _bar_half(ys: np.ndarray, xs: np.ndarray, stroke: tuple[int, int], x: int, up: bool, thick: float, widest: float) -> str | None:
    """Whether a missed part is one end of a printed error bar through a point: ``cap`` (a crossbar at its tip),
    ``stem`` (just the stroke), or None. ``ys``, ``xs``: its pixels, ``stroke``: the first and last row of the printed
    stroke at the point's column ``x``. Everything else about the part has to be explained by the bar.
    """
    if not len(ys):
        return None
    tip = stroke[0] if up else stroke[1]
    if abs((ys.min() if up else ys.max()) - tip) > 1:   # it goes on past the stroke's end, or stops short of it
        return None
    left, right = x - xs.min(), xs.max() - x
    if left + right + 1 > widest or abs(left - right) > max(2, 0.25 * (left + right)):   # as far out on both sides
        return None
    stem = thick + 3
    if left + right + 1 <= stem:
        return "stem"
    for y in np.unique(ys):   # wide only at the tip, where a line's own peak or bend is widest at its foot
        row = xs[ys == y]
        if abs(y - tip) > thick + 1 and np.ptp(row) + 1 > stem:
            return None
    return "cap"


def error_bars(parts: list[tuple[np.ndarray, np.ndarray]], points: np.ndarray, mask: np.ndarray, blocked: np.ndarray, thick: float,
               size: tuple[int, int], marker: float) -> tuple[set[int], int]:
    """(the missed parts that are printed error bars, how many points have one).

    Only what can't be a line the trace missed: a vertical stroke through a point someone placed, about as long above it
    as below, free at both ends (nothing printed goes on from there, and no axis or other line hides what does), with a
    level crossbar at each end. What's within ``marker`` pixels of the point may be its marker. Bars without crossbars
    look like spikes the trace cuts through (a baseline drawn through two-sided pulses), so those count only when at
    least three points, and half of all of them, have one, and the points don't sit at one level. Anything less clear
    stays flagged: one-sided and uneven bars, bars that touch each other, and a bar on a marker nobody placed a point on.
    """
    h, w = mask.shape
    widest, longest = max(12.0, 0.05 * size[0]), 0.25 * size[1]
    beside = _grow(blocked, 2)
    free = {i: (xs.min(), xs.max(), ys.min(), ys.max()) for i, (ys, xs) in enumerate(parts) if not beside[ys, xs].any()}
    capped: dict[int, list[int]] = {}
    plain: dict[int, list[int]] = {}
    reach: dict[int, float] = {}
    for n, (px, py) in enumerate(points):
        near = [i for i, b in free.items() if b[0] - 3 <= px <= b[1] + 3 and b[2] - longest <= py <= b[3] + longest]
        if not near:
            continue
        for x in sorted(range(int(px) - 2, int(px) + 3), key=lambda c: abs(c + 0.5 - px)):
            y = int(py)
            if not (0 <= x < w and 0 <= y < h and mask[y, x]):
                continue
            a = b = y
            while a > 0 and mask[a - 1, x]:
                a -= 1
            while b < h - 1 and mask[b + 1, x]:
                b += 1
            up, down = py - a, b + 1 - py
            if max(up, down) > longest or abs(up - down) > max(3.0, 0.3 * max(up, down)):
                continue
            ends = np.s_[max(0, a - 2):a + 1, max(0, x - 1):x + 2], np.s_[b:b + 3, max(0, x - 1):x + 2]
            if blocked[ends[0]].any() or blocked[ends[1]].any():
                continue
            kinds = {}
            for i in near:
                ys, xs = parts[i]
                sides = [top for top in (True, False) if (free[i][2] < py if top else free[i][3] >= py)]
                kind = _bar_half(ys, xs, (a, b), x, sides[0], thick, widest) if len(sides) == 1 else None
                if not kind:   # without the marker, which can also join the two ends into one part
                    away = np.hypot(ys - py, xs - px) > marker
                    halves = [(away & (ys < py if top else ys >= py), top) for top in sides]
                    got = [_bar_half(ys[m], xs[m], (a, b), x, top, thick, widest) for m, top in halves]
                    kind = None if None in got else "cap" if set(got) == {"cap"} else "stem"
                if kind:
                    kinds[i] = kind
            if kinds:
                (capped if set(kinds.values()) == {"cap"} else plain)[n] = list(kinds)
                reach[n] = max(up, down)
                break
    both = {**plain, **capped}
    if len(both) < 3 or 2 * len(both) < len(points) or np.ptp(points[list(both), 1]) < np.median(list(reach.values())):
        both = capped
    return {i for v in both.values() for i in v}, len(both)


def check_line(rgb: np.ndarray, bg: np.ndarray, poly: np.ndarray, others: list[np.ndarray], colours: list[np.ndarray],
               lines: dict[str, Any], offset: tuple[int, int], points: np.ndarray) -> tuple[list[dict[str, Any]], float, int]:
    """(flags, share of the trace it couldn't compare, printed error bars left out) for one curve. ``points``: the ones
    placed. ``others``: the other traced curves, whose lines aren't this one's to follow, and ``colours``, theirs."""
    shape = rgb.shape[:2]
    colour = line_colour(rgb, bg, poly)
    mask = colour_mask(rgb, bg, colour)

    # the plot: inside its axis lines where those were found, else around everything traced
    allp = np.vstack([poly, *others])
    x0, y0 = allp.min(axis=0) - 0.03 * np.ptp(allp, axis=0) - 5
    x1, y1 = allp.max(axis=0) + 0.03 * np.ptp(allp, axis=0) + 5
    if "x" in lines:
        x0, x1 = lines["x"][2], lines["x"][3]
    if "y" in lines:
        y0, y1 = lines["y"][2], lines["y"][3]
    x0, y0, x1, y1 = (int(np.clip(v, 0, m - 1)) for v, m in ((x0, shape[1]), (y0, shape[0]), (x1, shape[1]), (y1, shape[0])))
    if x1 - x0 < 20 or y1 - y0 < 20:
        raise CantCheck("the plot is too small to check")
    side = min(x1 - x0, y1 - y0)
    frame = np.zeros(shape, dtype=bool)   # the axes and the box around the plot: a line on top of them can't be told apart
    for along in (0, 1):                  # 0: horizontal lines, 1: vertical ones
        m = mask[y0:y1 + 1, x0:x1 + 1] if along == 0 else mask[y0:y1 + 1, x0:x1 + 1].T
        full = m.mean(axis=1) >= 0.85
        lim = max(4, int(0.015 * len(full)))
        for i in [*range(min(lim, len(full))), *range(max(0, len(full) - lim), len(full))]:
            if full[i]:
                if along == 0:
                    frame[y0 + i] = True
                else:
                    frame[:, x0 + i] = True
    if "x" in lines:
        frame[max(0, lines["x"][0] - 1):lines["x"][1] + 2] = True
    if "y" in lines:
        frame[:, max(0, lines["y"][0] - 1):lines["y"][1] + 2] = True
    inside = np.zeros(shape, dtype=bool)
    inside[y0:y1 + 1, x0:x1 + 1] = True
    mask &= inside

    trace = _raster(poly, shape)
    near = mask & ~frame & _grow(trace, 3)
    if near.sum() < 10:
        raise CantCheck("too little of the line's colour lies under the trace")
    across = np.minimum(_spans(mask, 0), _spans(mask, 1))[near]
    thick = float(np.median(across))
    filled = thick > max(9.0, 0.03 * side)
    tol = max(2.0, 0.008 * side) + (1.0 if filled else thick / 2)
    if filled:   # an area: the trace follows its top or its bottom edge, whichever it's nearer to
        up = mask & ~np.vstack([np.zeros((1, shape[1]), bool), mask[:-1]])
        down = mask & ~np.vstack([mask[1:], np.zeros((1, shape[1]), bool)])
        side_edge = mask & ~(np.pad(mask, ((0, 0), (1, 0)))[:, :-1] & np.pad(mask, ((0, 0), (0, 1)))[:, 1:])
        close = _grow(trace, tol)
        edge = up if (up & close).sum() >= (down & close).sum() else down
        follow, there = edge, edge | side_edge
        ground = np.flatnonzero(down.any(axis=1))   # where the area is empty the trace runs along its foot
        there[int(np.bincount(np.nonzero(down)[0]).argmax()) if edge is up else int(ground[0])] = True
    else:
        follow = there = mask
    shortest = max(8.0, 0.02 * (x1 - x0))
    flags: list[dict[str, Any]] = []

    # 1. the trace with no line under it. On the frame, and outside the plot, there's nothing to compare with.
    xi, yi = np.floor(poly).astype(int).T
    ok = (xi >= 0) & (yi >= 0) & (xi < shape[1]) & (yi < shape[0])
    xi, yi, spots = xi[ok], yi[ok], poly[ok]
    printed = _grow(np.linalg.norm(rgb - bg, axis=2) > INK, 1)
    unseen = _grow(frame & inside, tol) | ~inside   # and where another traced line runs on top of this one
    for o in others:
        unseen |= _grow(_raster(o, shape), tol) & printed
    on = _grow(there, tol)[yi, xi]
    hidden = unseen[yi, xi] & ~on
    off = ~on & ~hidden
    gaps = [b - a for a, b in _runs(off)]
    dash = float(np.percentile(gaps, 80)) if len(gaps) >= 8 else 0.0   # a dashed line leaves many short, similar gaps
    dash = dash if dash <= 0.05 * (x1 - x0) else 0.0
    joined = off.copy()
    for a, b in _runs(~off):
        if a > 0 and b < len(off) and b - a <= 4:
            joined[a:b] = True
    for a, b in _runs(joined):
        if b - a >= max(shortest, 1.6 * dash):
            s = spots[a:b]
            flags.append({"kind": "off-line", "size": b - a, "box": _box_of(np.floor(s[:, 1]), np.floor(s[:, 0]), offset),
                          "text": "the trace has no line under it here"})

    # 2. the line with no trace on it: only parts that hang together with what the trace follows, so a legend
    # sample or a label of the same colour isn't taken for the line
    covered = _grow(trace, tol)
    crossed = np.zeros(shape, dtype=bool)
    for o in others:
        crossed |= _grow(_raster(o, shape), tol)
    bars = 0
    left = follow & ~covered & ~crossed & ~(_grow(frame, tol) if frame.any() else frame)
    link = max(2.0, 0.8 * (dash + 2 * tol) if dash else 0.0)
    if left.any():
        mine = np.linalg.norm(rgb - colour, axis=2)
        for c in colours:   # not another traced line's: neither its own pixels nor, for a stronger line, its soft edges
            if np.linalg.norm(c - colour) > INK:
                theirs = np.linalg.norm(rgb - c, axis=2)
                left &= mine <= theirs
                if np.linalg.norm(c - bg) > np.linalg.norm(colour - bg):
                    left &= ~_grow((theirs < 40) & (mine > 40), 2)
    if left.any():
        # a line goes on past another one that crosses it
        parts = _label(_grow(left, link) | (crossed & _grow(mask, tol)))
        touch = set(np.unique(parts[follow & covered]).tolist()) - {0}
        ys, xs = np.nonzero(left)
        which = parts[ys, xs]
        found = []
        for i in np.unique(which):
            sel = which == i
            size = float(max(np.ptp(xs[sel]), np.ptp(ys[sel])) + 1)
            if i in touch and size >= shortest and sel.sum() >= shortest:
                found.append((size, ys[sel], xs[sel]))
        skip: set[int] = set()
        if found and not filled:   # (the line's own width is the lower quarter: big markers pull the median up)
            skip, bars = error_bars([(a, b) for _, a, b in found], points, mask, (crossed & printed) | frame | ~inside,
                                    float(np.percentile(across, 25)), (x1 - x0, y1 - y0), shortest)
        for i, (size, a, b) in enumerate(found):
            if i not in skip:
                flags.append({"kind": "missed", "size": size, "box": _box_of(a, b, offset),
                              "text": "the line goes on here without the trace"})
    return flags, float(hidden.mean()) if len(hidden) else 0.0, bars


# -- all of it ---------------------------------------------------------------------


def run_checks(data: bytes, state: dict[str, Any], *, view: list[float] | None = None) -> dict[str, Any]:
    """``{flags, checks}`` for the page's state: calibration and series in image pixels.

    ``checks`` has one entry per axis and per series: ``ran``, and ``why`` when it didn't.
    """
    series = [s for s in state.get("series") or [] if s.get("points")]
    nothing = lambda why: {"flags": [], "checks": [  # noqa: E731
        *({"check": "ticks", "axis": a, "ran": False, "why": why} for a in ("x", "y")),
        *({"check": "line", "series": s["name"], "ran": False, "why": why} for s in series)]}
    try:
        rgb = load_pixels(data)
    except CantCheck as exc:
        return nothing(str(exc))
    offset = (0, 0)
    if view:
        h, w = rgb.shape[:2]
        x0, y0, x1, y1 = (int(np.clip(v, 0, m)) for v, m in zip(view, (w, h, w, h)))
        if x1 - x0 < 20 or y1 - y0 < 20:
            return nothing("the figure's view is outside the image")
        rgb, offset = rgb[y0:y1, x0:x1], (x0, y0)
    bg = background(rgb)
    flags, ran, lines = check_ticks(rgb, bg, state["calibration"], offset)
    curves = {s["name"]: _polyline(s["points"], offset) for s in series if s.get("kind", "curve") == "curve" and len(s["points"]) > 1}
    colours: dict[str, np.ndarray] = {}
    for n, p in curves.items():
        try:
            colours[n] = line_colour(rgb, bg, p)
        except CantCheck:
            continue  # said on its own entry below
    for s in series:
        name = s["name"]
        if s.get("kind", "curve") != "curve":
            ran.append({"check": "line", "series": name, "ran": False, "why": f"it reads lines, not {s['kind']}"})
            continue
        try:
            if name not in curves:
                raise CantCheck("one point isn't a line")
            placed = np.array([q["px"] for q in s["points"]], dtype=float).reshape(-1, 2) - offset
            got, unseen, bars = check_line(rgb, bg, curves[name], [p for n, p in curves.items() if n != name],
                                     [c for n, c in colours.items() if n != name], lines, offset, placed)
        except CantCheck as exc:
            ran.append({"check": "line", "series": name, "ran": False, "why": str(exc)})
            continue
        got.sort(key=lambda f: -f["size"])
        entry = {"check": "line", "series": name, "ran": True, "unseen": round(unseen, 2)}
        if bars:
            entry["bars"] = bars
        if len(got) > MAX_FLAGS:
            entry["more"] = len(got) - MAX_FLAGS
        ran.append(entry)
        for f in got[:MAX_FLAGS]:
            f.pop("size")
            flags.append({"check": "line", "series": name, **f, "text": f"{name}: {f['text']}"})
    for f in flags:
        f["box"] = [round(v, 1) for v in f["box"]]
    return {"flags": flags, "checks": ran}
