"""Asking an AI model for a first trace of a figure, for a person to check.

pawtrace itself calls no model and knows no provider. It writes the request, hands it to a command the
person running it has set (``--draft-cmd`` or ``$PAWTRACE_DRAFT_CMD``), and reads the answer back. With
no command set, drafting is off and nothing else changes. The command is taken from the person's own
command line or environment, never from a project's files.

The command gets one JSON object on stdin::

    {"protocol": 1, "system": "...", "prompt": "...", "image": {"mime": "image/png", "base64": "..."}}

and prints one on stdout::

    {"text": "<the model's answer>", "model": "...", "effort": "...", "tokens": 5000}

The prompt holds the axis ticks to find and what to trace. It's built from those alone
(:func:`build_prompt`), so a gate, a threshold, an expected value or an earlier reading can't get in.

Using a command that calls a hosted model sends the figure to that provider. So a figure is drafted only
when its paper is known and its ``rights.rules.ai_tools`` says so (:func:`refusal`).
"""
from __future__ import annotations

import base64
import io
import json
import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import rights as rts
from ..project import Project
from ..spec import Paper
from .core import KINDS, SCALES, DigitizeError, _num, _utc_now

TIMEOUT = 900     # seconds
SEND = 1400       # the figure goes out at this many pixels on its longer side
MAX_POINTS = 2000
AXES = ("x1", "x2", "y1", "y2")
SYSTEM = "You read data points off figures in papers. Work only from the image you are given."


class DraftError(DigitizeError):
    """Why there's no draft, in words for the person who asked."""


@dataclass
class Drafter:
    """The command that asks the model. ``local``: it keeps the figure on this machine."""

    cmd: str
    local: bool = False

    @classmethod
    def configured(cls, cmd: str | None = None, local: bool = False) -> "Drafter | None":
        cmd = cmd or os.environ.get("PAWTRACE_DRAFT_CMD") or ""
        local = local or os.environ.get("PAWTRACE_DRAFT_LOCAL", "").strip().lower() in ("1", "true", "yes")
        return cls(cmd, local) if cmd.strip() else None

    def ask(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            argv = shlex.split(self.cmd)
            r = subprocess.run(argv, input=json.dumps(request).encode(), capture_output=True, timeout=TIMEOUT)
        except ValueError as exc:
            raise DraftError(f"the draft command can't be read: {exc}") from None
        except OSError as exc:
            raise DraftError(f"the draft command didn't start: {exc.strerror or exc}") from None
        except subprocess.TimeoutExpired:
            raise DraftError(f"the draft command gave no answer in {TIMEOUT // 60} minutes") from None
        if r.returncode:
            raise DraftError(f"the draft command failed (exit {r.returncode}): {r.stderr.decode(errors='replace').strip()[-400:] or 'no message'}")
        try:
            out = json.loads(r.stdout)
        except ValueError:
            out = None
        if not isinstance(out, dict) or not isinstance(out.get("text"), str):
            raise DraftError('the draft command must print one JSON object with "text"')
        return out


# -- may this figure be sent? ----------------------------------------------------------


def _rule(proj: Project, paper: str, local: bool) -> str | None:
    try:
        spec = Paper(paper, proj.paper_dir(paper)).spec
    except Exception as exc:  # noqa: BLE001 - a spec nobody can read says nothing, so no
        return f"{paper}: its spec.yaml can't be read ({exc}), so its ai_tools rule isn't known; no draft"
    by_hand = "trace this figure by hand"
    if not spec:
        return f"{paper}: no spec.yaml, so its ai_tools rule isn't known, which counts as never: {by_hand}"
    if rts.rights_of(spec).get("access") == "under-review":
        return f"{paper} is under review, and manuscripts under review never go to AI tools: {by_hand}"
    rule = rts.ai_tools(spec)
    if rule == "never":
        said = rts.rules_of(spec).get("ai_tools") == "never"
        return f"{paper}: rights.rules.ai_tools is {'never' if said else 'not set, which counts as never'}: {by_hand}"
    if rule == "local-only" and not local:
        return (f"{paper}: rights.rules.ai_tools is local-only, and the draft command isn't declared local "
                f"(--draft-local, only for a model on this machine): {by_hand}")
    return None


def refusal(proj: Project | None, paper: str | None, local: bool, image: Path | None = None) -> str | None:
    """Why this figure may not go to the draft command; None when it may. Nothing here opens the image.

    Fails closed: no paper, no spec, or no rule means no. With ``image``, also no when the file belongs to
    another paper whose rule says no (its folder, or a figure one of its panels names).
    """
    if proj is None or not paper:
        return "no draft: which paper the figure is from isn't known, so neither is its ai_tools rule (pass --paper or --panel)"
    why = _rule(proj, paper, local)
    if why or image is None:
        return why
    path = Path(image).expanduser().resolve()
    for other in proj.papers():
        if other != paper and (path.is_relative_to(proj.paper_dir(other).resolve()) or path in _named(proj, other)):
            why = _rule(proj, other, local)
            if why:
                return f"{path.name} is a figure of another paper. {why}"
    return None


def _named(proj: Project, paper: str) -> set[Path]:
    """The images a paper's panels name."""
    from ..panel import Panel  # noqa: PLC0415

    out: set[Path] = set()
    for pid in proj.panel_ids(paper):
        try:
            cfg = Panel.load(proj, pid).cfg
        except Exception:  # noqa: BLE001 - lint reports panels that don't load
            continue
        figs = cfg.get("figures")
        refs = cfg.get("references")
        for f in (cfg.get("figure"), *(figs.values() if isinstance(figs, dict) else ()),
                  *((r or {}).get("figure") for r in (refs.values() if isinstance(refs, dict) else ()) if isinstance(r, dict) or r is None)):
            name = f.get("image") if isinstance(f, dict) else f
            if isinstance(name, str):
                try:
                    out.add(proj.path(name).resolve())
                except Exception:  # noqa: BLE001 - an unset ${var}
                    continue
    return out


# -- the request -----------------------------------------------------------------------


def clean_axes(raw: Any) -> dict[str, dict[str, Any]]:
    """``{x, y: {ticks: [a, b], scale, label}}``, checked."""
    out = {}
    for ax in ("x", "y"):
        a = raw.get(ax) if isinstance(raw, dict) else None
        ticks = a.get("ticks") if isinstance(a, dict) else None
        if not isinstance(ticks, (list, tuple)) or len(ticks) != 2:
            raise DraftError(f"a draft needs the values of two {ax} ticks")
        v = [_num(t, f"{ax} tick") for t in ticks]
        scale = a.get("scale") or "linear"
        if scale not in SCALES:
            raise DraftError(f"{ax} scale must be one of {', '.join(SCALES)}")
        if v[0] == v[1] or (scale == "log" and min(v) <= 0):
            raise DraftError(f"the two {ax} ticks must differ" + (" and be above 0 on a log axis" if scale == "log" else ""))
        out[ax] = {"ticks": v, "scale": scale, "label": str(a.get("label") or "")[:200]}
    return out


def clean_series(raw: Any) -> list[dict[str, Any]]:
    """``[{name, kind, trace, labels}]``, checked; every other key is dropped here."""
    out: list[dict[str, Any]] = []
    for s in raw if isinstance(raw, list) else []:
        name = str((s or {}).get("name") or "").strip()
        kind = s.get("kind") or "curve"
        if not name or kind not in KINDS or any(name == o["name"] for o in out):
            raise DraftError("each series to draft needs a name of its own and a kind (curve, scatter or bars)")
        labels = s.get("labels")
        labels = labels.split(",") if isinstance(labels, str) else labels if isinstance(labels, list) else []
        out.append({"name": name, "kind": kind, "trace": str(s.get("trace") or name)[:500],
                    "labels": [str(v).strip() for v in labels if str(v).strip()]})
    if not out:
        raise DraftError("nothing to draft: every series already has points, or none is named")
    return out


def build_prompt(width: int, height: int, axes: dict[str, Any], series: list[dict[str, Any]]) -> str:
    """The whole text the model gets: which ticks to find and what to trace, nothing else."""
    x, y = axes["x"], axes["y"]
    label = lambda a: f' ({a["label"]})' if a["label"] else ""  # noqa: E731
    how = {"curve": "a line", "scatter": "markers", "bars": "bars"}
    what = "\n".join(f'- "{s["name"]}" ({how[s["kind"]]}): {s["trace"]}' + (
        f"; one point per bar, in this order: {', '.join(s['labels'])}" if s["kind"] == "bars" and s["labels"] else "")
        for s in series)
    log = lambda a: ", logarithmic" if a["scale"] == "log" else ""  # noqa: E731
    return f'''Trace this plot from a paper ({width}x{height} pixels).
First find the axes. Give the pixel position of these tick marks (the tick itself, not its number, and not the corner of the box unless the tick is there):
- "x1": {x["ticks"][0]:g} on the x axis{label(x)}{log(x)}
- "x2": {x["ticks"][1]:g} on the x axis
- "y1": {y["ticks"][0]:g} on the y axis{label(y)}{log(y)}
- "y2": {y["ticks"][1]:g} on the y axis
Then trace these series:
{what}
For a line, give the points in drawing order, so that straight lines between them follow it closely: more points where it bends, both ends of every jump, few where it is straight, up to 200 per series. For markers or bars (the top of each), one point each. Leave out legend samples and other plots. Where something hides the line, give your best guess.
Answer with one JSON object only: {{"axes": {{"x1": [x, y], "x2": [x, y], "y1": [x, y], "y2": [x, y]}}, "series": {{"<series name>": [[x, y], ...]}}}}, everything in pixels of this image (x to the right, y down, decimals allowed).'''


def read_answer(text: str) -> dict[str, Any]:
    """The last complete JSON object with ``axes`` and ``series`` (a model may correct its first answer)."""
    got = None
    i = text.find("{")
    while i >= 0:
        try:
            obj, n = json.JSONDecoder().raw_decode(text[i:])
        except (ValueError, RecursionError):
            i = text.find("{", i + 1)
            continue
        if isinstance(obj, dict) and isinstance(obj.get("axes"), dict) and isinstance(obj.get("series"), dict):
            got = obj
        i = text.find("{", i + n)
    if got is None:
        raise DraftError("the model's answer has no axes and series to read")
    return got


def _word(v: Any) -> str:
    return " ".join(str(v).split())[:80] if isinstance(v, (str, int, float)) and str(v).strip() else "not reported"


def make_draft(data: bytes, view: list[float] | None, axes: Any, series: Any, drafter: Drafter) -> dict[str, Any]:
    """One draft, in the image's own pixels: ``{axes, ticks, series, problems, meta}``.

    The caller has asked :func:`refusal` first. A series the answer leaves out or garbles is listed in
    ``problems`` rather than guessed at.
    """
    axes, series = clean_axes(axes), clean_series(series)
    try:
        from PIL import Image  # noqa: PLC0415
    except ImportError:
        raise DraftError("drafting needs Pillow: pip install pawtrace[extract]") from None
    from .checks import CantCheck, load_pixels  # noqa: PLC0415

    try:
        rgb = load_pixels(data)
    except CantCheck as exc:
        raise DraftError(str(exc)) from None
    h, w = rgb.shape[:2]
    x0, y0, x1, y1 = (0, 0, w, h) if not view else (
        max(0, int(view[0])), max(0, int(view[1])), min(w, int(view[2])), min(h, int(view[3])))
    if x1 - x0 < 20 or y1 - y0 < 20:
        raise DraftError("the figure is too small to draft")
    im = Image.fromarray(rgb[y0:y1, x0:x1].astype("uint8"))   # only the plot itself is sent
    k = SEND / max(im.size)
    im = im.resize((max(1, round(im.width * k)), max(1, round(im.height * k))), Image.LANCZOS)
    kx, ky = im.width / (x1 - x0), im.height / (y1 - y0)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    reply = drafter.ask({"protocol": 1, "system": SYSTEM, "prompt": build_prompt(im.width, im.height, axes, series),
                         "image": {"mime": "image/png", "base64": base64.b64encode(buf.getvalue()).decode()}})
    answer = read_answer(reply["text"])

    def place(p: Any, what: str) -> list[float]:
        if not isinstance(p, list) or len(p) != 2:
            raise DraftError(f"{what} isn't an [x, y]")
        a, b = _num(p[0], what), _num(p[1], what)
        if not (-0.02 * im.width <= a <= 1.02 * im.width and -0.02 * im.height <= b <= 1.02 * im.height):
            raise DraftError(f"{what} lies outside the figure")
        return [round(a / kx + x0, 2), round(b / ky + y0, 2)]

    got = {n: place(answer["axes"].get(n), f"the draft's {n.upper()}") for n in AXES}
    out, problems = [], []
    for s in series:
        try:
            pts = answer["series"].get(s["name"])
            if not isinstance(pts, list) or not pts:
                raise DraftError("the draft has no points for it")
            if len(pts) > MAX_POINTS:
                raise DraftError(f"the draft has more than {MAX_POINTS} points for it")
            points: list[dict[str, Any]] = [{"px": place(p, f"point {i}")} for i, p in enumerate(pts, 1)]
            if s["kind"] == "bars":
                labels = s["labels"] or [f"bar {i}" for i in range(1, len(points) + 1)]
                if len(labels) != len(points):
                    raise DraftError(f"the draft has {len(points)} bars for {len(labels)} labels")
                for p, lab in zip(points, labels):
                    p["label"] = lab
            out.append({"name": s["name"], "kind": s["kind"], "points": points})
        except DigitizeError as exc:
            problems.append(f"{s['name']}: {exc}")
    if not out:
        raise DraftError("the draft has nothing usable: " + "; ".join(problems))
    tokens = reply.get("tokens")
    meta = {"model": _word(reply.get("model")), "effort": _word(reply.get("effort")), "date": _utc_now(),
            "tokens": tokens if isinstance(tokens, int) and not isinstance(tokens, bool) else None,
            "series": [s["name"] for s in out]}
    return {"axes": got, "ticks": axes, "series": out, "problems": problems, "meta": meta}


def draft_state(draft: dict[str, Any]) -> dict[str, Any]:
    """The page's state for a draft: what a save and the checks take."""
    axis = lambda ax: {"scale": draft["ticks"][ax]["scale"], "points": [  # noqa: E731
        {"px": draft["axes"][f"{ax}{i + 1}"], "value": draft["ticks"][ax]["ticks"][i]} for i in (0, 1)]}
    return {"calibration": {"x": axis("x"), "y": axis("y")}, "series": draft["series"]}


def draft_of(doc: dict[str, Any] | None) -> dict[str, Any] | None:
    """A saved file's draft record (model, effort, date), or None for a trace nobody asked a model for."""
    meta = (doc or {}).get("meta")
    dig = meta.get("digitization") if isinstance(meta, dict) else None
    d = dig.get("draft") if isinstance(dig, dict) else None
    return d if isinstance(d, dict) else None
