"""Guided figure checks: what to click in ``pawtrace digitize``, and what a person's trace says
about the gate thresholds that were read off the same figure.

A panel may describe each figure its values were read from under ``figures:``, keyed by the
label the ``source:`` entries use::

    figures:
      "Fig. 2H":
        image: papers/x/figures/fig2.webp   # default: the panel's figure: image (also page, crop, dpi for PDFs)
        view: [1640, 1640, 2500, 2478]      # image pixels (x0, y0, x1, y1) the page opens on; nothing is cut
        x: {ticks: [0, 150], label: "Frequency (Hz)"}            # the two ticks to calibrate on (scale: log too)
        y: {ticks: [0, 7.0e-8], label: "PSD (V^2/Hz)"}
        series:                              # what to trace, by series name (default: the run series the gates read)
          psd_pd: "DBS Off, the grey line"
          psd_dbs: {trace: "DBS On, the black line", kind: curve}
        metrics:                             # how the gates' values read the trace (``trace.<series>``)
          dbs_beta_ratio: {op: value_at, of: trace.power_130hz, x: 2.5}
          run.r2abs_RR: {op: fold_abs, of: trace.r2_RR}

By default a traced series stands in for the run series of the same name (``run.<name>``), so
the panel's own metrics compute each gate's value from the trace; ``metrics:`` overrides a
metric (or binds a ``run.<series>``) where the figure plots something else.

A gate whose thresholds were placed around a by-eye reading says so with ``source.read`` (the
value the reading gave, in the gate value's units). The compare step then suggests thresholds
that keep the same margin around the traced value. Nothing changes without the person's click:
:func:`decide` writes an accepted change (or a kept one) into the panel YAML with provenance.
"""
from __future__ import annotations

import copy
import hashlib
import math
import re
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from .. import formats
from ..data import Series
from ..gates.engine import _Resolver, is_required
from ..gates.library import CHECKS, OPS
from .core import DigitizeError, load_document
from .draft import draft_of

# Threshold arguments per check (what a person may change), and the checks whose thresholds sit
# around the gate's value (so a by-eye reading can move them).
THRESHOLDS: dict[str, tuple[str, ...]] = {
    "at_least": ("min",), "at_most": ("max",), "in_range": ("lo", "hi"), "abs_diff_at_most": ("max",),
    "rel_close": ("tol",), "at_least_fraction": ("frac",), "equals": ("expected",),
}
AROUND_VALUE = ("at_least", "at_most", "in_range")
TRACE_PREFIXES = ("run.", "ref.", "trace.")
WINDOW_ARGS = ("lo", "hi", "x", "label", "start", "end")


class GuideError(ValueError):
    pass


def _norm(label: Any) -> str:
    return re.sub(r"\s+", " ", str(label or "")).strip().lower()


def figure_entry(panel: Any, label: str | None) -> dict[str, Any]:
    """The panel's ``figures:`` entry for ``label`` (case and spacing don't matter), or ``{}``."""
    figs = panel.cfg.get("figures") or {}
    if not label or not isinstance(figs, dict):
        return {}
    for k, v in figs.items():
        if _norm(k) == _norm(label):
            return dict(v) if isinstance(v, dict) else {}
    return {}


def figure_labels(panel: Any) -> list[str]:
    figs = panel.cfg.get("figures") or {}
    return [str(k) for k in figs] if isinstance(figs, dict) else []


def figure_spec(panel: Any, label: str | None) -> dict[str, Any]:
    """``{image, page, crop, dpi, view}`` for a figure: its ``figures:`` entry over the panel's ``figure:``."""
    base = panel.cfg.get("figure") or {}
    base = dict(base) if isinstance(base, dict) else {"image": base}
    entry = figure_entry(panel, label)
    if entry.get("image"):
        base = {}  # another image: the panel's page/crop don't apply to it
    for k in ("image", "page", "crop", "dpi", "view"):
        if entry.get(k) is not None:
            base[k] = entry[k]
    return base


def figure_gates(panel: Any, label: str) -> dict[str, dict[str, Any]]:
    """Gates whose thresholds were read off ``label`` (``source.from: figure``, not via a reference)."""
    out: dict[str, dict[str, Any]] = {}
    for gid, g in (panel.cfg.get("gates") or {}).items():
        src = (g or {}).get("source") if isinstance(g, dict) else None
        if isinstance(src, dict) and src.get("from") == "figure" and not src.get("reference") \
                and _norm(src.get("figure")) == _norm(label):
            out[str(gid)] = g
    return out


def default_digitization(panel: Any, label: str) -> str:
    """Where the gates of ``label`` say the trace goes (their ``source.digitization``, else the default)."""
    from ..provenance import _rel, _slug  # noqa: PLC0415 - provenance imports digitize lazily

    for g in figure_gates(panel, label).values():
        dig = (g.get("source") or {}).get("digitization")
        if dig:
            return str(dig)
    proj = panel.project
    return f"{_rel(proj, proj.paper_dir(panel.paper))}/digitization/{_slug(label)}.json"


# -- what to trace ---------------------------------------------------------------


def _metrics(panel: Any, entry: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """(metrics with the figure's overrides, ``run.<series>`` bindings from the figure)."""
    over = entry.get("metrics") or {}
    if not isinstance(over, dict):
        raise GuideError("figures: … metrics: must be a mapping")
    metrics = dict(panel.cfg.get("metrics") or {})
    binds: dict[str, Any] = {}
    for k, v in over.items():
        if str(k).startswith("run."):
            binds[str(k)] = v
        else:
            metrics[str(k)] = v
    return metrics, binds


def _refs(spec_refs: tuple[str, ...], args: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for r in spec_refs:
        v = args.get(r)
        for x in (v if isinstance(v, list) else [v]):
            if isinstance(x, str):
                out.append(x)
    return out


def _reads(metrics: dict[str, Any], binds: dict[str, Any], gates: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """``{series: [window args]}`` — which parts of each input series the gates read (through their metrics)."""
    found: dict[str, list[dict[str, Any]]] = {}
    seen: set[str] = set()

    def visit_op(m: dict[str, Any]) -> None:
        spec = OPS.get(m.get("op"))
        if spec is None:
            return
        win = {k: m[k] for k in WINDOW_ARGS if k in m and not isinstance(m[k], (dict, list))}
        for n in _refs(spec.refs, m):
            if n.startswith(TRACE_PREFIXES):
                targets = [n]
                if n in binds:  # a run series computed from traced ones: the window applies to those
                    b = binds[n] if isinstance(binds[n], dict) else {}
                    bspec = OPS.get(b.get("op"))
                    targets = [t for t in _refs(bspec.refs, b) if t.startswith(TRACE_PREFIXES)] if bspec else []
                    if win and b.get("op") == "fold_abs":
                        win = {**win, "both_sides": True}
                    if n not in seen:
                        seen.add(n)
                        visit_op(b)
                for t in targets:
                    lst = found.setdefault(t.split(".", 1)[1], [])
                    if win and win not in lst:
                        lst.append(win)
            else:
                visit(n)

    def visit(name: str) -> None:
        if name in seen:
            return
        seen.add(name)
        m = metrics.get(name)
        if isinstance(m, dict):
            visit_op(m)

    for g in gates.values():
        spec = CHECKS.get(g.get("check"))
        if spec is None:
            continue
        for n in _refs(spec.refs, g):
            if n.startswith(TRACE_PREFIXES):
                if n in binds:
                    visit_op(binds[n])
                else:
                    found.setdefault(n.split(".", 1)[1], [])
            else:
                visit(n)
    return found


def _fmt(v: Any) -> str:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return str(v)
    f = float(v)
    if f == int(f) and abs(f) < 1e6:
        return str(int(f))
    if 1e-3 <= abs(f) < 1e6:
        return f"{f:.6g}"
    return f"{f:.3g}"


def _window_text(w: dict[str, Any], unit: str) -> str:
    u = f" {unit}" if unit else ""
    pm = "±" if w.get("both_sides") else ""
    if "label" in w:
        return f"the {w['label']} bar"
    if "x" in w:
        return f"x = {pm}{_fmt(w['x'])}{u}" if w["x"] else f"x = 0{u}"
    lo, hi = w.get("lo", w.get("start")), w.get("hi", w.get("end"))
    if lo is not None and hi is not None:
        return f"{pm}{_fmt(lo)}–{_fmt(hi)}{u}"
    if lo is not None:
        return f"from {_fmt(lo)}{u}"
    if hi is not None:
        return f"up to {_fmt(hi)}{u}"
    return "all of it"


def _unit(label: Any) -> str:
    m = re.search(r"\(([^)]*)\)\s*$", str(label or ""))
    return m.group(1) if m else ""


def _series_list(panel: Any, entry: dict[str, Any], reads: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    outputs = panel.cfg.get("outputs") or {}
    raw = entry.get("series")
    names: list[tuple[str, Any]]
    if isinstance(raw, dict) and raw:
        names = list(raw.items())
    else:
        names = [(n, None) for n in reads]
    out = []
    for name, spec in names:
        spec = spec if isinstance(spec, dict) else {"trace": spec} if spec else {}
        o = outputs.get(name) if isinstance(outputs, dict) else None
        o = o if isinstance(o, dict) else {}
        kind = spec.get("kind") or o.get("kind") or "curve"
        what = spec.get("trace") or o.get("y") or name
        out.append({"name": str(name), "kind": kind if kind in ("curve", "scatter", "bars") else "curve",
                    "trace": str(what), "labels": spec.get("labels"), "reads": reads.get(str(name), [])})
    return out


def _axis(entry: dict[str, Any], key: str) -> dict[str, Any]:
    a = entry.get(key) or {}
    if not isinstance(a, dict):
        return {}
    ticks = a.get("ticks")
    ok = isinstance(ticks, list) and len(ticks) == 2 and all(isinstance(t, (int, float)) and not isinstance(t, bool) for t in ticks)
    return {"ticks": [float(t) for t in ticks] if ok else None, "label": a.get("label"),
            "scale": a.get("scale") if a.get("scale") in ("linear", "log") else None}


def guide(panel: Any, label: str | None, *, mode: str, focus: str | None = None,
          series_names: list[str] | None = None) -> dict[str, Any]:
    """What the digitize page shows as its step list (see digitize.html ``renderSteps``)."""
    entry = figure_entry(panel, label)
    gates = figure_gates(panel, label) if (label and mode == "new") else {}
    metrics, binds = _metrics(panel, entry)
    reads = _reads(metrics, binds, gates)
    x, y = _axis(entry, "x"), _axis(entry, "y")
    if mode == "review":
        series = [{"name": n, "kind": "curve", "trace": n, "labels": None, "reads": []} for n in (series_names or [])]
    else:
        series = _series_list(panel, entry, reads)
    unit = _unit(x.get("label"))
    for s in series:
        s["where"] = [_window_text(w, unit) for w in s.pop("reads")]
    return {
        "figure": label,
        "panel": panel.id,
        "mode": mode,
        "x": x,
        "y": y,
        "series": series,
        "focus": focus,
        "gates": [{"gate": gid, "why": g.get("why"), "required": is_required(g)} for gid, g in gates.items()],
        "compare": bool(gates),
        "has_view": bool(figure_spec(panel, label).get("view")) if label else False,
    }


# -- comparing a trace with the thresholds ------------------------------------------


def _finite(v: Any) -> bool:
    return isinstance(v, (int, float, np.floating)) and not isinstance(v, bool) and math.isfinite(float(v))


def sig3(v: float) -> float:
    if v == 0 or not math.isfinite(v):
        return float(v)
    return float(f"{v:.3g}")


def suggest(check: str, current: dict[str, float], read: Any, traced: Any) -> dict[str, float] | None:
    """Thresholds that keep their margin around the value when the reading moves from ``read`` to ``traced``.

    Ratio when the reading, the trace and every threshold are positive (spectra, ratios, levels);
    a shift otherwise. ``None`` when the gate has no reading to move from.
    """
    if check not in AROUND_VALUE or not _finite(read) or not _finite(traced) or not current:
        return None
    read, traced = float(read), float(traced)
    if read > 0 and traced > 0 and all(t > 0 for t in current.values()):
        out = {k: sig3(t * traced / read) for k, t in current.items()}
    else:
        out = {k: sig3(t + traced - read) for k, t in current.items()}
    if check == "in_range" and not out["lo"] < out["hi"]:
        return None
    return out


def trace_inputs(path: Path, binds: dict[str, Any]) -> dict[str, Series]:
    series = formats.read(path, "curves-json")
    inputs: dict[str, Series] = {}
    for name, s in series.items():
        inputs[f"trace.{name}"] = s
        inputs[f"run.{name}"] = s
    for key, spec in binds.items():
        res = _Resolver({"_bind": spec}, inputs, prefixes=TRACE_PREFIXES)
        try:
            inputs[key] = res.get("_bind")
        except Exception as exc:  # noqa: BLE001 - reported on every gate that reads it
            inputs.pop(key, None)
            inputs[f"!{key}"] = exc  # type: ignore[assignment]
    return inputs


def _jsonnum(v: Any) -> Any:
    if isinstance(v, (np.floating, np.integer)):
        v = v.item()
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def doc_sha(doc: dict[str, Any]) -> str | None:
    return ((doc.get("meta") or {}).get("digitization") or {}).get("series_sha256")


def _refuse_draft(doc: dict[str, Any]) -> None:
    from ..provenance import signed_off  # noqa: PLC0415

    if draft_of(doc) and not signed_off(doc):
        raise GuideError("this trace started as an AI draft: check it over the figure, then click Looks good (or Save, review done). "
                         "Until then it counts for nothing, so there's nothing to compare")


def compare(panel: Any, label: str, out: Path) -> dict[str, Any]:
    """One row per gate read off ``label``: the by-eye reading, the traced value, thresholds now and suggested."""
    gates = figure_gates(panel, label)
    doc = load_document(out)
    if doc is None:
        raise GuideError(f"{out.name} isn't saved yet: save the trace first")
    _refuse_draft(doc)
    entry = figure_entry(panel, label)
    metrics, binds = _metrics(panel, entry)
    inputs = trace_inputs(out, binds)
    errors = {k[1:]: str(v) for k, v in inputs.items() if k.startswith("!")}
    inputs = {k: v for k, v in inputs.items() if not k.startswith("!")}
    res = _Resolver(metrics, inputs, prefixes=TRACE_PREFIXES)
    sha = doc_sha(doc)
    wanted = {s["name"]: s["trace"] for s in _series_list(panel, entry, _reads(metrics, binds, gates))}
    rows = []
    for gid, g in gates.items():
        check = str(g.get("check"))
        spec = CHECKS.get(check)
        src = g.get("source") or {}
        current = {k: float(g[k]) for k in THRESHOLDS.get(check, ()) if _finite(g.get(k))}
        row: dict[str, Any] = {
            "gate": gid, "check": check, "required": is_required(g), "why": g.get("why"),
            "read": _jsonnum(src.get("read")) if _finite(src.get("read")) else None,
            "thresholds": current, "trace": None, "passes": None, "error": None, "suggest": None,
            "decided": _decided(g, sha),
        }
        if row["read"] is None:  # a change already made keeps the agent's reading in its history entry
            row["read"] = next((h["read"] for h in reversed(g.get("history") or [])
                                if isinstance(h, dict) and _finite(h.get("read"))), None)
        if spec is None:
            row["error"] = f"unknown check {check!r}"
            rows.append(row)
            continue
        raw = {k: v for k, v in g.items() if k not in ("check", "why", "required", "added", "history", "notes", "source")}
        try:
            args = {k: (res.get(v) if k in spec.refs else v) for k, v in raw.items()}
            shown = {k: _jsonnum(args[k]) for k in spec.refs if k in args and not isinstance(args[k], Series)}
            row["trace"] = shown.get("value") if set(shown) == {"value"} else shown
            row["passes"] = bool(spec.fn(**args))
        except Exception as exc:  # noqa: BLE001 - shown on the row
            msg = str(exc)
            missing = re.search(r"missing input series '(?:run|trace)\.([^']+)'", msg)
            if missing:
                name = missing.group(1)
                msg = (f"your trace has no points for {wanted[name]} (series {name}): trace it and save again"
                       if name in wanted else f"your trace has no series {name}")
            for k, e in errors.items():
                if k in msg:
                    msg = f"{k}: {e}"
            row["error"] = msg
        traced = row["trace"] if not isinstance(row["trace"], dict) else None
        src_read = src.get("read") if _finite(src.get("read")) else None  # not a reading a change already used
        row["suggest"] = suggest(check, current, src_read, traced)
        if row["suggest"] is None:
            if check not in AROUND_VALUE:
                row["suggest_note"] = "this check's threshold isn't a margin around a reading, so nothing to suggest"
            elif src.get("by") == "human":
                row["suggest_note"] = "already set from a person's trace"
            elif row["read"] is None:
                row["suggest_note"] = "the agent didn't record its by-eye number (source.read), so nothing to suggest"
            elif traced is None:
                row["suggest_note"] = "no value from your trace yet, so nothing to suggest"
            else:
                row["suggest_note"] = "no threshold keeps the same margin here"
        rows.append(row)
    rec = (doc.get("meta") or {}).get("digitization") or {}
    return {
        "figure": label, "panel": panel.id, "file": out.name, "digitization_sha256": sha,
        "panel_sha256": hashlib.sha256(panel.path.read_bytes()).hexdigest(),
        "made_by": rec.get("by"), "rows": rows,
    }


def _decided(g: dict[str, Any], sha: str | None) -> dict[str, Any] | None:
    if not sha:
        return None
    for h in reversed(g.get("history") or []):
        if isinstance(h, dict) and h.get("digitization_sha256") == sha:
            return h
    return None


# -- writing a decision into the panel YAML ---------------------------------------------


def yaml_num(v: float) -> str:
    """A number as YAML 1.1 (PyYAML) reads back as the same float/int (``1.0e-08``, not ``1e-08``)."""
    f = float(v)
    if f == int(f) and abs(f) < 1e15 and "e" not in repr(f):
        return repr(f)
    s = repr(f)
    if "e" in s:
        mant, exp = s.split("e")
        if "." not in mant:
            mant += ".0"
        s = f"{mant}e{exp}"
    return s


def _flow(obj: Any) -> str:
    return yaml.safe_dump(obj, default_flow_style=True, sort_keys=False, width=1_000_000, allow_unicode=True).strip()


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _content(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#")


def edit_gate_text(text: str, gid: str, *, set_vals: dict[str, float], source: dict[str, Any] | None,
                   history: dict[str, Any]) -> str:
    """Change one gate in a panel YAML's text, keeping every comment and every other line as it was.

    Handles the block style panels are written in (``gates:`` → ``  <gate>:`` → ``    key: value``);
    anything else raises, and the caller checks the result parses to exactly the intended change.
    """
    lines = text.split("\n")
    try:
        top = next(i for i, ln in enumerate(lines) if re.match(r"^gates:\s*(#.*)?$", ln))
    except StopIteration:
        raise GuideError("no top-level gates: block in the panel YAML") from None
    start = None
    for i in range(top + 1, len(lines)):
        ln = lines[i]
        if _content(ln) and _indent(ln) == 0:
            break
        if re.match(rf"^\s+{re.escape(gid)}:\s*(#.*)?$", ln):
            start = i
            break
    if start is None:
        raise GuideError(f"gate {gid}: not written as a block under gates: — edit it by hand")
    gi = _indent(lines[start])
    end = start + 1
    while end < len(lines) and (not _content(lines[end]) or _indent(lines[end]) > gi):
        end += 1
    while end > start + 1 and not _content(lines[end - 1]):
        end -= 1
    body = list(range(start + 1, end))
    kids = [i for i in body if _content(lines[i])]
    if not kids:
        raise GuideError(f"gate {gid}: empty block")
    ci = _indent(lines[kids[0]])
    pad = " " * ci

    def key_line(key: str) -> int | None:
        for i in body:
            if _indent(lines[i]) == ci and re.match(rf"^\s*{re.escape(key)}:(\s|$)", lines[i]):
                return i
        return None

    def sub_end(i: int) -> int:
        j = i + 1
        while j < end and (not _content(lines[j]) or _indent(lines[j]) > ci):
            j += 1
        while j > i + 1 and not _content(lines[j - 1]):
            j -= 1
        return j

    new = list(lines)
    edits: list[tuple[int, int, list[str]]] = []  # (from, to, replacement), applied bottom-up
    for key, val in set_vals.items():
        i = key_line(key)
        if i is None:
            raise GuideError(f"gate {gid}: no {key}: line to change")
        m = re.match(rf"^(\s*{re.escape(key)}:\s*)([^#\s][^#]*?)(\s+#.*)?$", lines[i])
        if not m or sub_end(i) != i + 1:
            raise GuideError(f"gate {gid}: {key}: isn't a plain number on one line — edit it by hand")
        edits.append((i, i + 1, [m.group(1) + yaml_num(val) + (m.group(3) or "")]))
    if source is not None:
        i = key_line("source")
        repl = [f"{pad}source: {_flow(source)}"]
        if i is None:
            j = key_line("added") or key_line("history")
            edits.append((j, j, repl) if j is not None else (end, end, repl))
        else:
            edits.append((i, sub_end(i), repl))
    item = f"{pad}  - {_flow(history)}"
    i = key_line("history")
    if i is None:
        edits.append((end, end, [f"{pad}history:", item]))
    else:
        after = lines[i].split(":", 1)[1].split("#", 1)[0].strip()
        if after == "[]":
            comment = lines[i][len(lines[i].split("#", 1)[0]):] if "#" in lines[i] else ""
            edits.append((i, i + 1, [f"{pad}history:" + (f"  {comment.strip()}" if comment else ""), item]))
        elif after == "":
            j = sub_end(i)
            if any(_content(lines[k]) and not lines[k].strip().startswith("- ") and _indent(lines[k]) <= ci + 2
                   for k in range(i + 1, j)):
                raise GuideError(f"gate {gid}: history: isn't a list — edit it by hand")
            edits.append((j, j, [item]))
        else:
            raise GuideError(f"gate {gid}: history: is written inline — edit it by hand")
    for a, b, repl in sorted(edits, key=lambda e: e[0], reverse=True):
        new[a:b] = repl
    return "\n".join(new)


def decide(panel: Any, label: str, out: Path, body: dict[str, Any], *, by: str | None,
           today: str | None = None) -> dict[str, Any]:
    """Record a person's decision on one gate: ``accept`` (new thresholds) or ``keep``.

    Refuses unless the trace on disk is a person's own ``pawtrace digitize`` save whose numbers
    are unchanged, the panel file is the one the page compared against, and (for a change) the
    panel isn't preregistered. Writes only that gate, and checks the file parses to exactly that.
    """
    from .. import prereg  # noqa: PLC0415
    from ..provenance import _rel, series_sha256  # noqa: PLC0415

    gid = str(body.get("gate") or "")
    action = body.get("action")
    if action not in ("accept", "keep"):
        raise GuideError("action must be accept or keep")
    text = panel.path.read_text(encoding="utf-8")
    if body.get("panel_sha256") and hashlib.sha256(text.encode()).hexdigest() != body["panel_sha256"]:
        raise GuideError("the panel file changed since this page compared it: compare again")
    doc = load_document(out)
    if doc is None:
        raise GuideError("save the trace first")
    dig = (doc.get("meta") or {}).get("digitization") or {}
    _refuse_draft(doc)
    if dig.get("by") != "human" and not draft_of(doc):  # a draft a person reviewed is theirs to decide on
        raise GuideError("only a person's own trace can settle a threshold")
    sha = dig.get("series_sha256")
    if not sha or sha != series_sha256(doc.get("series")):
        raise GuideError(f"{out.name} was edited after it was saved: open it and save again")
    if body.get("digitization_sha256") and body["digitization_sha256"] != sha:
        raise GuideError("the trace changed since this page compared it: compare again")
    table = compare(panel, label, out)
    row = next((r for r in table["rows"] if r["gate"] == gid), None)
    if row is None:
        raise GuideError(f"gate {gid} wasn't read off {label}")
    g = (panel.cfg.get("gates") or {})[gid]
    rel = _rel(panel.project, out)
    stamp = today or date.today().isoformat()
    entry: dict[str, Any] = {"date": stamp}
    if action == "keep":
        entry["change"] = "kept"
    entry["by"] = "human"
    if by:
        entry["name"] = by
    set_vals: dict[str, float] = {}
    source = None
    old_src = dict(g.get("source") or {})
    if action == "keep" and old_src.get("digitization") != rel:
        source = {**old_src, "digitization": rel}  # the trace it was checked against (settles the gate)
    if action == "accept":
        want = body.get("thresholds") or {}
        if not isinstance(want, dict) or not want:
            raise GuideError("accept needs the new thresholds")
        allowed = set(row["thresholds"])
        for k, v in want.items():
            if k not in allowed:
                raise GuideError(f"{gid}: {k} isn't one of its thresholds ({', '.join(sorted(allowed)) or 'none'})")
            try:
                f = float(v)
            except (TypeError, ValueError):
                raise GuideError(f"{gid}: {k} must be a number") from None
            if not math.isfinite(f):
                raise GuideError(f"{gid}: {k} must be a finite number")
            set_vals[k] = f
        merged = {**row["thresholds"], **set_vals}
        if row["check"] == "in_range" and not merged["lo"] < merged["hi"]:
            raise GuideError(f"{gid}: lo must be below hi")
        changed = {k: v for k, v in set_vals.items() if v != row["thresholds"].get(k)}
        if changed and prereg.load(panel.project, panel.id):
            raise GuideError(f"{panel.id} is preregistered: a threshold change needs `pawtrace prereg freeze --reason …` after it")
        entry["change"] = "thresholds" if changed else "confirmed"
        if changed:
            entry["from"] = {k: row["thresholds"][k] for k in changed}
            entry["to"] = changed
        note = f"thresholds checked against {by or 'a person'}'s trace of {label}"
        source = {"from": "figure", "figure": str((g.get("source") or {}).get("figure") or label),
                  "method": "digitize", "by": "agent" if draft_of(doc) else "human", "digitization": rel, "note": note}
        set_vals = changed
    if row.get("trace") is not None:
        t = row["trace"]
        r4 = lambda v: float(f"{v:.4g}") if _finite(v) else v  # noqa: E731
        entry["trace"] = {k: r4(v) for k, v in t.items()} if isinstance(t, dict) else r4(t)
    if row.get("read") is not None:
        entry["read"] = row["read"]
    entry["digitization"] = rel
    entry["digitization_sha256"] = sha
    if body.get("note"):
        entry["note"] = str(body["note"])[:500]

    new_text = edit_gate_text(text, gid, set_vals=set_vals, source=source, history=entry)
    expected = copy.deepcopy(yaml.safe_load(text))
    eg = expected["gates"][gid]
    eg.update(set_vals)
    if source is not None:
        eg["source"] = source
    eg["history"] = [*(eg.get("history") or []), entry]
    try:
        got = yaml.safe_load(new_text)
    except yaml.YAMLError:
        got = None
    if got != expected:
        raise GuideError(f"gate {gid}: couldn't write the change safely — edit it by hand")
    if panel.path.read_text(encoding="utf-8") != text:
        raise GuideError("the panel file changed while saving: compare again")
    tmp = panel.path.with_suffix(panel.path.suffix + ".tmp")
    tmp.write_text(new_text, encoding="utf-8")
    tmp.replace(panel.path)
    return {"gate": gid, "action": action, "entry": entry, "set": set_vals, "panel": panel.id}


# -- traces saved, thresholds not yet compared ---------------------------------------------


def waiting_compare(project: Any, papers: list[str] | None = None) -> list[dict[str, Any]]:
    """Figures a person has traced whose agent-read gates have no compare decision for that trace yet.

    The trace alone already settles the gates (the file wins); this list is so the thresholds
    still get looked at against it.
    """
    from ..panel import Panel  # noqa: PLC0415
    from ..provenance import file_record, series_sha256, signed_off  # noqa: PLC0415

    out: list[dict[str, Any]] = []
    for p in papers or project.papers():
        for pid in project.panel_ids(p):
            try:
                panel = Panel.load(project, pid)
            except Exception:  # noqa: BLE001 - the review queue reports panels that don't load
                continue
            groups: dict[tuple[str, str], list[str]] = {}
            for gid, g in (panel.cfg.get("gates") or {}).items():
                src = (g or {}).get("source") if isinstance(g, dict) else None
                if not (isinstance(src, dict) and src.get("from") == "figure" and not src.get("reference")
                        and src.get("figure") and src.get("by") == "agent"):
                    continue
                label = str(src["figure"])
                path = str(src.get("digitization") or default_digitization(panel, label))
                groups.setdefault((label, path), []).append(str(gid))
            for (label, path), gids in groups.items():
                f = project.path(path)
                rec = file_record(f)
                if not rec or rec.get("edited"):
                    continue
                doc = load_document(f) or {}
                if not signed_off(doc) if "draft" in rec else rec.get("made_by") != "human" or rec.get("review"):
                    continue
                try:
                    sha = series_sha256(doc.get("series"))
                except ValueError:
                    continue
                gates = panel.cfg.get("gates") or {}
                todo = [gid for gid in gids if _decided(gates[gid], sha) is None]
                if todo:
                    out.append({"paper": panel.paper, "panel": panel.id, "figure": label, "path": path, "gates": todo,
                                "start": {"mode": "new", "panel": panel.id, "figure": label, "out": path}})
    return out
