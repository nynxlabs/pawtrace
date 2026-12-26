"""What a person did with an agent's trace: accepted it as it was, or corrected it, and by how much.

The *base* is the trace as the agent left it. Every point the page gets from it carries ``was``, the base
point it is (``"3@line"``: point 3 of series ``line``), so a dragged point counts as moved rather than as one
removed and one added, also over several sessions (``meta.was`` in the file). A person's save records the
difference in ``meta.review.changes``; a file without that is an agent's own save.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ..data import Series

PX = 0.0051  # pixels are saved to 0.01


@dataclass
class Base:
    series: dict[str, dict[str, Any]]  # name -> kind, x, y, yerr, px, err, label (lists; None where not known)
    axes: dict[str, Any] | None = None  # its calibration, when it was made on this same image
    began_as: str = "ai-draft"  # ai-draft | agent-trace
    earlier: dict[str, Any] | None = None  # changes a person saved before, when the version before them isn't in the file
    doc: dict[str, Any] | None = field(default=None, repr=False)  # the base as a document, when it's one
    unsaved: bool = False  # drafted on the page: no file holds it yet, so the first save keeps it in its history


def was_id(name: str, i: int) -> str:
    return f"{i}@{name}"


def _entry(obj: Any) -> dict[str, Any]:
    if isinstance(obj, Series):
        label = [str(v) for v in obj.x] if obj.categorical else None
        return {"kind": "bars" if obj.categorical else obj.kind, "x": label or obj.xf.tolist(), "y": obj.y.tolist(),
                "yerr": None if obj.yerr is None else obj.yerr.tolist(), "px": None, "err": None, "label": label}
    if not obj.get("meta"):
        return _entry(Series.from_json(obj))
    xy, meta = obj.get("xy") or obj, obj["meta"]
    x, y = list(xy.get("x") or []), list(xy.get("y") or [])
    px = meta.get("px")
    bars = any(isinstance(v, str) for v in x)
    return {"kind": obj.get("kind") or ("bars" if bars else "curve"), "x": x, "y": y, "yerr": obj.get("yerr"),
            "px": px if isinstance(px, list) and len(px) == len(y) else None,
            "err": meta.get("err_px") or [None] * len(y), "label": x if bars else None}


def agent_version(doc: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The newest version in ``doc`` or its history that no person has edited, and None; when there's none,
    ``doc`` itself and the changes a person had already made to it (None if they changed nothing)."""
    meta = doc.get("meta") or {}
    for v in [doc, *reversed(meta.get("history") or [])]:
        if isinstance(v.get("series"), dict) and not ((v.get("meta") or {}).get("review") or {}).get("changes"):
            return v, None
    ch = meta["review"]["changes"]
    return doc, None if unchanged(ch) else ch


def base_of(doc: dict[str, Any] | None, original: dict[str, Series], image_sha: str | None, began_as: str) -> Base:
    """The base of an opened file: ``doc``, or the series read from another format."""
    if doc is None:
        return Base({n: _entry(s) for n, s in original.items()}, began_as=began_as)
    v, earlier = agent_version(doc)
    dig = (v.get("meta") or {}).get("digitization") or {}
    same = bool(image_sha) and (dig.get("image") or {}).get("sha256") == image_sha
    series = {n: _entry(s) for n, s in v["series"].items() if (s.get("xy") or s).get("y")}
    if not same:  # its pixels are another image's
        for e in series.values():
            e.update(px=None, err=[None] * len(e["y"]))
    return Base(series, dig.get("calibration") if same else None, began_as, earlier, v)


def _off(a: Any, b: Any, tol: float = PX) -> bool:
    if a is None or b is None:
        return a is not b
    return bool(np.abs(np.asarray(a, float) - np.asarray(b, float)).max() > tol)


def _value_off(a: Any, b: Any) -> bool:
    if isinstance(a, str) or isinstance(b, str):
        return a != b
    a, b = float(a or 0), float(b or 0)
    return abs(a - b) > 1e-9 * max(1.0, abs(b))


def _differs(b: dict[str, Any], i: int, e: dict[str, Any], j: int) -> bool:
    """Whether point ``j`` of a saved series isn't base point ``i`` any more: another value, and not just because the
    axes moved under it (then its pixel is the same)."""
    err = lambda s, k: s["yerr"][k] if s["yerr"] else 0  # noqa: E731
    if not (_value_off(e["x"][j], b["x"][i]) or _value_off(e["y"][j], b["y"][i]) or _value_off(err(e, j), err(b, i))):
        return False
    if b["px"] is None or e["px"] is None:
        return True
    return (_off(e["px"][j], b["px"][i]) or _off(e["err"][j], b["err"][i])
            or (e["label"] or [None] * (j + 1))[j] != (b["label"] or [None] * (i + 1))[i])


def axes_differ(a: dict[str, Any], b: dict[str, Any]) -> bool:
    for ax in ("x", "y"):
        if (a[ax].get("scale") or "linear") != (b[ax].get("scale") or "linear"):
            return True
        for p, q in zip(a[ax]["points"], b[ax]["points"]):
            if _off(p["px"], q["px"]) or _value_off(p["value"], q["value"]):
                return True
    return False


def ids(base: Base, name: str, obj: dict[str, Any]) -> list[str | None]:
    """Which base point each point of an opened series is."""
    n = len((obj.get("xy") or obj).get("y") or [])
    was = (obj.get("meta") or {}).get("was")
    if isinstance(was, list) and len(was) == n and any(was):
        return was
    b = base.series.get(name)
    if b and len(b["y"]) == n:
        return [was_id(name, i) for i in range(n)]
    return [None] * n


def edited(base: Base, name: str, obj: dict[str, Any]) -> list[bool]:
    """Which points of an opened series a person already changed."""
    e, out = _entry(obj), []
    for j, w in enumerate(ids(base, name, obj)):
        hit = _find(base, w)
        out.append(hit is None or _differs(base.series[hit[0]], hit[1], e, j))
    return out


def _find(base: Base, was: Any) -> tuple[str, int] | None:
    if not isinstance(was, str):
        return None
    i, _, name = was.partition("@")
    if not i.isdigit() or name not in base.series or int(i) >= len(base.series[name]["y"]):
        return None
    return name, int(i)


def changes(base: Base, doc: dict[str, Any]) -> dict[str, Any]:
    """How a document about to be saved differs from the base. Colours, order and what was hidden don't count."""
    seen: set[tuple[str, int]] = set()
    moved = added = 0
    came: dict[str, str] = {}  # saved series -> the base series its points come from
    for name, obj in doc["series"].items():
        e = _entry(obj)
        was = (obj.get("meta") or {}).get("was")
        for j in range(len(e["y"])):
            hit = _find(base, was[j]) if was else _same_pixel(base, name, e, j, seen)
            if hit is None or hit in seen:
                added += 1
                continue
            seen.add(hit)
            came.setdefault(name, hit[0])
            moved += _differs(base.series[hit[0]], hit[1], e, j)
    for name in doc["series"]:
        if name not in came and name in base.series and name not in came.values():
            came[name] = name  # every point of it is new, and it's still that series
    out: dict[str, Any] = {
        "moved": moved, "added": added, "removed": sum(len(b["y"]) for b in base.series.values()) - len(seen),
        "axes_moved": base.axes is not None and axes_differ(doc["meta"]["digitization"]["calibration"], base.axes),
    }
    more = {
        "series_added": [n for n in doc["series"] if n not in came],
        "series_removed": [n for n in base.series if n not in came.values()],
        "series_renamed": {b: n for n, b in came.items() if b != n},
        "kinds_changed": [n for n, b in came.items() if (doc["series"][n].get("kind") or "curve") != base.series[b]["kind"]],
        "earlier": base.earlier,
    }
    return {**out, **{k: v for k, v in more.items() if v}}


def _same_pixel(base: Base, name: str, e: dict[str, Any], j: int, seen: set[tuple[str, int]]) -> tuple[str, int] | None:
    """For a save that doesn't say which points it kept: the base point at the same pixel."""
    b = base.series.get(name)
    if not b or b["px"] is None or e["px"] is None:
        return None
    return next(((name, i) for i, p in enumerate(b["px"]) if (name, i) not in seen and not _off(p, e["px"][j])), None)


def unchanged(ch: dict[str, Any]) -> bool:
    return not any(ch.values())


def merge(base: Base | None, new: Base) -> Base:
    """A second draft: its series join, and the first one's axes stay (the page fills only what's empty)."""
    if base is None:
        return new
    assert new.doc is not None
    dig = {**new.doc["meta"]["digitization"], "calibration": base.axes or new.axes}
    doc = {"series": {**((base.doc or {}).get("series") or {}), **new.doc["series"]}, "meta": {"digitization": dig}}
    return Base({**base.series, **new.series}, base.axes or new.axes, base.began_as, base.earlier, doc, True)
