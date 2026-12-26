"""The local web server behind ``pawtrace digitize``.

Stdlib only (``http.server``). It binds to loopback, serves one static page
(``static/digitize.html``), the figure image and a small JSON API, and writes the
curves-json file when the page saves. The guards (loopback ``Host``, session token,
JSON-only POSTs) are in :mod:`pawtrace.localweb`. ``pawtrace serve`` mounts the same
routes under ``/dz/<id>/`` (:func:`route_get`, :func:`route_post`).

No model calls, no uploads: the image and the clicks stay on this machine, unless the person running it has
set a draft command and asks for a draft (:mod:`.draft`).
"""
from __future__ import annotations

import contextlib
import json
import subprocess
import threading
from dataclasses import dataclass, field
from http.server import ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import numpy as np

from .. import __version__, formats
from ..localweb import TOKEN_HEADER, GuardedHandler, new_token
from ..data import Series
from ..project import folder_lock
from .checks import run_checks
from .draft import Drafter, DraftError, clean_axes, clean_series, draft_of, draft_state, make_draft, refusal
from . import signoff
from .core import (
    Calibration,
    DigitizeError,
    apply_review,
    build_document,
    carry_history,
    load_document,
    residual,
    sha256_file,
    write_document,
)

IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}


@dataclass
class Figure:
    """The figure the page shows: image bytes plus what provenance records about them."""

    data: bytes
    mime: str
    info: dict[str, Any]  # file name, sha256 of the source file, pdf page/crop/dpi

    @classmethod
    def load(cls, path: Path, *, page: int | None = None, crop: list[float] | None = None, dpi: int = 200,
             view: list[float] | None = None) -> "Figure":
        """``view``: the box (image pixels x0, y0, x1, y1) the page opens zoomed on; the image isn't cut."""
        path = Path(path)
        if not path.is_file():
            raise FileNotFoundError(f"figure image not found: {path}")
        ext = path.suffix.lower()
        info: dict[str, Any] = {"file": path.name, "sha256": sha256_file(path)}
        if view is not None:
            if not (isinstance(view, (list, tuple)) and len(view) == 4
                    and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in view)
                    and view[0] < view[2] and view[1] < view[3]):
                raise DigitizeError("figure view must be [x0, y0, x1, y1] in image pixels, x0 < x1 and y0 < y1")
            info["view"] = [float(v) for v in view]
        if ext == ".pdf":
            return cls(_render_pdf(path, page or 1, crop, dpi), "image/png", {**info, "page": page or 1, "crop": crop, "dpi": dpi})
        if page is not None or crop is not None:
            raise DigitizeError("--page and --crop are for PDF figures")
        if ext not in IMAGE_TYPES:
            raise DigitizeError(f"unsupported image type {ext!r} (png, jpg, gif, webp, or pdf with --page)")
        return cls(path.read_bytes(), IMAGE_TYPES[ext], info)


_PDFIUM = threading.Lock()  # pdfium isn't thread-safe: two PDF figures opened at once crashed the whole server


def _render_pdf(path: Path, page: int, crop: list[float] | None, dpi: int) -> bytes:
    """Render one PDF page (1-based) to PNG; ``crop`` = x0,y0,x1,y1 in PDF points from the top-left."""
    try:
        import io

        import pypdfium2 as pdfium
    except ImportError as exc:
        raise DigitizeError("PDF figures need the extract extra: pip install pawtrace[extract]") from exc
    # closed inside the lock too, so no garbage collection on another thread closes it later
    with _PDFIUM, contextlib.closing(pdfium.PdfDocument(str(path))) as doc:
        if not 1 <= page <= len(doc):
            raise DigitizeError(f"{path.name} has {len(doc)} pages; --page {page} is out of range")
        pg = doc[page - 1]
        w, h = pg.get_size()
        box = (0.0, 0.0, 0.0, 0.0)
        if crop:
            x0, y0, x1, y1 = crop
            if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
                raise DigitizeError(f"--crop {crop} is outside the page ({w:.0f} x {h:.0f} pt)")
            box = (x0, h - y1, w - x1, y0)  # pdfium crop: left, bottom, right, top margins
        image = pg.render(scale=dpi / 72.0, crop=box).to_pil().copy()  # to_pil shares the bitmap's memory
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


class StaleDraft(ValueError):
    """A draft based on an older version than the one kept."""


class SaveConflict(ValueError):
    """The output file isn't the one this session opened or last saved."""


def file_state(path: Path) -> str | None:
    """sha256 of a file, None when it isn't there: what a session opened, and what a save may replace."""
    return sha256_file(path) if Path(path).is_file() else None


@dataclass
class Session:
    """One digitize session: a new digitization, or a review of an existing reference."""

    figure: Figure
    out: Path
    mode: str = "new"  # new | review
    title: str = ""
    name: str = ""  # short, for a tab: "Biswas 2024 · Fig. 6"
    by: str | None = None
    note: str | None = None  # shown on the page (e.g. the paper's ai_tools rule)
    original: dict[str, Series] = field(default_factory=dict)
    original_info: dict[str, Any] = field(default_factory=dict)  # path, format, sha256, git
    previous: dict[str, Any] | None = None  # the curves-json doc a review overwrites in place
    focus: str | None = None  # the series the panel reference points at
    root: Path | None = None  # project root (for paths printed back)
    agent: bool = False  # an agent's draft: by agent, and a review never signs off
    guide: dict[str, Any] | None = None  # the step list (digitize.guide.guide)
    project: Any = None  # the Project, for the compare step
    panel_id: str | None = None
    figure_label: str | None = None
    panel_writable: bool = True  # whether the compare step may write the panel YAML
    token: str = field(default_factory=new_token)
    saves: list[dict[str, Any]] = field(default_factory=list)
    # The page's state as it last sent it, saved or not, so the page can carry on in another window or
    # after a reload. In memory only; ``rev`` counts the versions.
    draft: dict[str, Any] | None = None
    draft_rev: int = 0
    # The state of ``out`` this session's work starts from (:func:`file_state`, taken before the file was read;
    # by default as it is now), then of its own last save. Any other state is somebody else's work.
    opened: str | None = ""
    paper: str | None = None
    image_path: Path | None = None
    drafter: Drafter | None = None  # None: no draft command set, so the page offers no drafts
    # Who drafted (model, effort, date, series), once a model's trace is part of this session's work. From
    # then on every save says so and counts for nothing until a person marks it reviewed. Never unset.
    ai: dict[str, Any] | None = None
    ai_job: dict[str, Any] | None = None  # the last request: {id, state: running|done|failed, result?, error?}
    base: signoff.Base | None = None  # an agent's trace this session works on, as the agent left it
    last_review: dict[str, Any] | None = None  # the review in the file, once a person's
    conflict: Path | None = None  # where this session's version went when ``out`` had changed

    def __post_init__(self) -> None:
        if self.opened == "":
            self.opened = file_state(self.out)
        if self.last_review is None and self.base and self._signed():
            self.last_review = self.previous["meta"].get("review")  # type: ignore[index]

    def _signed(self) -> bool:
        """A person signed off the file this session opened, and the page shows it."""
        from ..provenance import signed_off  # noqa: PLC0415

        return bool(self._preload() and signed_off(self.previous))

    # -- what the page loads ---------------------------------------------------
    def describe(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "title": self.title,
            "note": self.note,
            "out": self.out.name,
            "image": self.figure.info,
            "focus": self.focus,
            "original": {name: _series_json(s) for name, s in self.original.items()},
            "preload": self._preload(),
            "draft": self.get_draft(),
            "tool_version": __version__,
            "guide": self.guide,
            "ai": self._ai_view(),
            "saved": load_document(self.out) is not None if self.guide and self.guide.get("compare") else False,
        }

    # -- a model's draft ---------------------------------------------------------
    def _ai_view(self) -> dict[str, Any]:
        return {
            "on": self.drafter is not None and self.mode == "new",
            "refused": refusal(self.project, self.paper, self.drafter.local) if self.drafter and self.mode == "new" else None,
            "local": bool(self.drafter and self.drafter.local),
            "made": self.ai, "reviewed": bool((self.ai or self.base) and self._signed()),
            "agent": self.agent, "job": self.ai_job, "base": self._base_view(),
        }

    def _base_view(self) -> dict[str, Any] | None:
        """What the page compares its points to, to know whether anything changed."""
        b = self.base
        return b and {"began_as": b.began_as, "axes": b.axes, "edited": bool(b.earlier), "series": {
            n: {"kind": e["kind"], "n": len(e["y"]), "px": e["px"], "err": e["err"], "label": e["label"]} for n, e in b.series.items()}}

    def _no_trace_yet(self) -> None:
        if self.out.exists() and not draft_of(load_document(self.out)):
            raise DraftError(f"{self.out.name} already holds a saved trace, and a draft never goes over one")

    def may_draft(self) -> Drafter:
        """The draft command, once everything that forbids a draft of this figure has been asked."""
        if self.drafter is None:
            raise DraftError("no draft command is set (--draft-cmd or $PAWTRACE_DRAFT_CMD)")
        if self.mode != "new":
            raise DraftError("a draft is for a figure with no trace yet, not for a review")
        why = refusal(self.project, self.paper, self.drafter.local, self.image_path)
        if why:
            raise DraftError(why)
        self._no_trace_yet()
        return self.drafter

    def draft_now(self, axes: Any, series: Any) -> dict[str, Any]:
        """Ask for a draft and wait for it."""
        drafter = self.may_draft()
        res = make_draft(self.figure.data, self.figure.info.get("view"), axes, series, drafter)
        self._drafted(res)
        return res

    def _drafted(self, res: dict[str, Any]) -> None:
        self._no_trace_yet()  # a person may have saved one meanwhile
        meta = res["meta"]
        doc = build_document(draft_state(res), image=dict(self.figure.info), tool_version=__version__, made_by="agent")
        doc["meta"]["digitization"].update(method="ai-draft", draft=dict(meta))
        new = signoff.base_of(doc, {}, self.figure.info.get("sha256"), "ai-draft")
        new.unsaved = True
        self.base = signoff.merge(self.base, new)
        for s in res["series"]:  # as the base has them: in its order, each point with its id
            s["points"] = _stored_points(doc["series"][s["name"]], [signoff.was_id(s["name"], i) for i in range(len(s["points"]))])
        earlier = (self.ai or {}).get("series") or []
        self.ai = {**meta, "series": list(dict.fromkeys([*earlier, *meta["series"]]))}

    def start_draft(self, body: dict[str, Any], lock: threading.Lock) -> dict[str, Any]:
        """Ask in the background (it takes a minute); the page polls. Called with ``lock`` held."""
        if self.ai_job and self.ai_job["state"] == "running":
            raise DraftError("a draft of this figure is already on its way")
        drafter = self.may_draft()
        guide = self.guide or {}
        axes = {ax: {**(a if isinstance(a := (body.get("axes") or {}).get(ax), dict) else {}),
                     "label": (guide.get(ax) or {}).get("label")} for ax in ("x", "y")}
        axes, series = clean_axes(axes), clean_series(body.get("series"))
        job = self.ai_job = {"id": new_token()[:12], "state": "running"}

        def work() -> None:
            try:
                res = make_draft(self.figure.data, self.figure.info.get("view"), axes, series, drafter)
                with lock:
                    self._drafted(res)
                    res["base"] = self._base_view()
                    job.update(result=res, state="done")
            except DigitizeError as exc:
                job.update(error=str(exc), state="failed")
            except Exception as exc:  # noqa: BLE001 - the page has to hear about it
                job.update(error=f"the draft failed: {type(exc).__name__}: {exc}", state="failed")

        threading.Thread(target=work, daemon=True).start()
        return job

    def check(self, body: dict[str, Any]) -> dict[str, Any]:
        state = body.get("state")
        if not isinstance(state, dict):
            raise DigitizeError("state must be an object")
        cal = Calibration.from_json(state.get("calibration"))
        return run_checks(self.figure.data, {"calibration": cal.to_json(), "series": state.get("series")},
                          view=self.figure.info.get("view"))

    def get_draft(self) -> dict[str, Any] | None:
        return {"rev": self.draft_rev, "state": self.draft} if self.draft is not None else None

    def put_draft(self, body: dict[str, Any]) -> int:
        """Keep the page's state if it was based on the newest one (``base``: the rev it had), so two
        windows on one session can't undo each other's clicks unnoticed."""
        state = body.get("state")
        if not isinstance(state, dict):
            raise DigitizeError("draft: state must be an object")
        if body.get("base") != self.draft_rev:
            raise StaleDraft("this trace changed in another window")
        self.draft, self.draft_rev = state, self.draft_rev + 1
        return self.draft_rev

    @property
    def unsaved(self) -> bool:
        return bool(self.draft and self.draft.get("dirty"))

    def _preload(self) -> dict[str, Any] | None:
        """Calibration + pixel points from an earlier ``pawtrace digitize`` save of the same image."""
        doc = self.previous
        if not doc:
            return None
        dig = (doc.get("meta") or {}).get("digitization") or {}
        if not dig.get("calibration") or (dig.get("image") or {}).get("sha256") != self.figure.info.get("sha256"):
            return None
        try:
            cal = Calibration.from_json(dig["calibration"])
        except DigitizeError:
            return None
        series = []
        for name, obj in (doc.get("series") or {}).items():
            meta = obj.get("meta") or {}
            if self.mode == "review":
                pts = self._tag(name, _placed_points(cal, self.original.get(name), meta.get("px"), meta.get("err_px")))
            else:
                pts = _stored_points(obj, signoff.ids(self.base, name, obj) if self.base else None)
            if pts is None:
                continue
            series.append({"name": name, "kind": obj.get("kind", "curve"), "color": obj.get("color_rgba"), "points": pts})
        return {"calibration": dig["calibration"], "series": series, "assist": (dig.get("assist") or {}).get("snap_to_color")}

    def _tag(self, name: str, pts: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        """Review: say which of the agent's points each placed one is, and whether it already differs from it."""
        s = self.original.get(name)
        if not (pts and self.base and s is not None):
            return pts
        obj = ((self.previous or {}).get("series") or {}).get(name)
        if not obj or not obj.get("meta"):
            obj = {"x": list(s.x) if s.categorical else s.xf.tolist(), "y": s.y.tolist(), "yerr": None if s.yerr is None else s.yerr.tolist()}
        was, edited = signoff.ids(self.base, name, obj), signoff.edited(self.base, name, obj)
        for p in pts:
            i = p["src"]
            if was[i]:
                p["was"] = was[i]
            if s.categorical and "px" in p:  # its height on the figure: sliding a bar sideways onto its place isn't a change
                p["y0"] = p["px"][1]
            if edited[i] or (s.yerr is not None and s.yerr[i] > 0 and "err_px" not in p):  # an error bar that can't be drawn here
                p["edited"] = True
        return pts

    def place(self, calibration: dict[str, Any]) -> dict[str, Any]:
        """Pixel positions of the original series under a calibration (review mode)."""
        cal = Calibration.from_json(calibration)
        out = {}
        for name, s in self.original.items():
            out[name] = self._tag(name, _placed_points(cal, s, None, None))
        return out

    # -- saving ----------------------------------------------------------------
    def build(self, body: dict[str, Any]) -> dict[str, Any]:
        state = body.get("state") or {}
        image = dict(self.figure.info)
        size = body.get("image_size")
        if isinstance(size, list) and len(size) == 2:
            image["width"], image["height"] = int(size[0]), int(size[1])
        reviewer = "agent" if self.agent else "human"
        accept = bool(body.get("looks_good"))
        if accept and (self.agent or not self.base):
            raise DigitizeError("an agent's session can't accept a trace: only a person can say it looks good" if self.agent
                                else "there's no agent's trace here to accept")
        done = bool(body.get("reviewed")) or accept
        who = "agent" if self.ai else reviewer
        if self.base and self.mode == "review":
            _name_kept(state, {n: {p["src"]: p.get("was") for p in self._tag(n, [{"src": i} for i in range(len(s))]) or []}
                               for n, s in self.original.items()})
        doc = build_document(state, image=image, by=self.by, assist=body.get("assist"), tool_version=__version__,
                             original=self.original if self.mode == "review" else None, made_by=who)
        if self.ai:
            doc["meta"]["digitization"].update(method="ai-draft", draft=dict(self.ai))
        if self.mode == "review":
            res = residual(self.original, doc)
            doc = apply_review(doc, original=self.original_info, residual=res, by=self.by, previous=self.previous,
                               reviewer=reviewer)
            if not done:
                doc["meta"]["review"]["reviewed_by"] = None
                doc["meta"]["review"]["complete"] = False
            else:
                doc["meta"]["review"]["complete"] = True
        elif self.previous is not None:
            doc = carry_history(doc, self.previous)  # carrying on with a saved trace: the old one goes into history
        if self.base and self.base.unsaved and not self.agent:  # and so does a draft no file holds
            d = self.base.doc or {}
            doc["meta"].setdefault("history", []).append(
                {"replaced": doc["meta"]["digitization"]["date"], "meta": d["meta"], "series": d["series"]})
        if self.ai and self.mode != "review":
            doc["meta"]["review"] = {"reviewed_by": reviewer if done else None, **({"name": self.by} if self.by else {}),
                                     "date": doc["meta"]["digitization"]["date"], "complete": done}
        if self.base and not self.agent:
            self._record_signoff(doc, body, done, accept)
        return doc

    def _record_signoff(self, doc: dict[str, Any], body: dict[str, Any], done: bool, accept: bool) -> None:
        """What the person did with the agent's trace. The numbers are compared here, whatever the page says."""
        assert self.base is not None
        ch = signoff.changes(self.base, doc)
        same = signoff.unchanged(ch)
        if accept and not same:
            raise DigitizeError("these aren't the agent's points and axes any more, so they can't be accepted as unchanged: save them as corrected")
        rev = doc["meta"]["review"]
        rev.update(began_as=self.base.began_as, changes=ch)
        if done:
            rev["outcome"] = "accepted-unchanged" if same else "corrected"
            last = self.last_review or {}  # a re-save of a finished review doesn't send these again
            for k, ok in (("spots", _is_spots), ("hidden", _is_names)):
                v = body.get(k) if ok(body.get(k)) else last.get(k)
                if v:
                    rev[k] = v

    # -- the compare step (guided figure checks) ----------------------------------------
    def _panel(self) -> Any:
        from ..panel import Panel  # noqa: PLC0415

        if not (self.guide and self.guide.get("compare") and self.project and self.panel_id and self.figure_label):
            raise DigitizeError("this session has no thresholds to compare")
        return Panel.load(self.project, self.panel_id)

    def compare(self) -> dict[str, Any]:
        from .guide import compare  # noqa: PLC0415

        self._still_ours()
        out = compare(self._panel(), self.figure_label or "", self.out)
        out["can_decide"] = self.panel_writable and not self.agent
        return out

    def decide(self, body: dict[str, Any]) -> dict[str, Any]:
        from .guide import decide  # noqa: PLC0415

        if self.agent:
            raise DigitizeError("an agent's session can't settle thresholds: only a person decides them")
        if not self.panel_writable:
            raise DigitizeError("this server can't write the panel file (read-only); decide in a writable checkout")
        self._still_ours()
        res = decide(self._panel(), self.figure_label or "", self.out, body, by=self.by)
        res["compare"] = self.compare()
        return res

    def _changed(self) -> bool:
        """``out`` holds work this session hasn't seen (a file that's gone holds none)."""
        now = file_state(self.out)
        return now is not None and now != self.opened

    def _still_ours(self) -> None:
        if self._changed():
            raise SaveConflict(f"{self.out.name} was changed outside this session, so these aren't the points on this "
                               "page. Open the figure again to work from the saved file.")

    def _keep_beside(self, doc: dict[str, Any]) -> Path:
        """This session's version, in a file of its own next to ``out`` (the same one at every try)."""
        n = 0
        while self.conflict is None:
            n += 1
            p = self.out.with_name(f"{self.out.stem}.conflict-{n}{self.out.suffix}")
            try:
                p.open("x").close()
            except FileExistsError:
                continue
            self.conflict = p
        write_document(self.conflict, doc)
        return self.conflict

    def save(self, body: dict[str, Any]) -> dict[str, Any]:
        doc = self.build(body)
        with folder_lock(self.out.parent):   # another session may be in another process
            if self._changed():
                mine = self._keep_beside(doc)
                raise SaveConflict(f"not saved over {self.out.name}: it was changed outside this session (another digitize "
                                   f"page?). Both versions are kept: that one, and this page's as {mine.name} in the same "
                                   "folder. Open the figure again to carry on from the one you want.")
            write_document(self.out, doc)
            self.opened = file_state(self.out)
        rev = doc["meta"].get("review") or {}
        self.last_review = rev if rev.get("complete") else None
        info = {
            "path": str(self.out),
            "series": {k: v["n"] for k, v in doc["series"].items()},
            "reviewed": bool((doc["meta"].get("review") or {}).get("complete")),
        }
        if rev.get("changes"):
            info.update(outcome=rev.get("outcome"), changes=rev["changes"])
        if self.mode == "review":
            info["residual"] = doc["meta"]["review"]["residual"]
        self.saves.append(info)
        return info


def _series_json(s: Series) -> dict[str, Any]:
    return {
        "x": list(s.x) if s.categorical else s.xf.tolist(),
        "y": s.y.tolist(),
        "yerr": None if s.yerr is None else s.yerr.tolist(),
        "kind": "bars" if s.categorical and s.kind == "curve" else s.kind,
        "categorical": s.categorical,
        "color": s.meta.get("color_rgba"),
    }


def _name_kept(state: dict[str, Any], was: dict[str, dict[int, str | None]]) -> None:
    """Points a review kept (``src``) that don't say which of the agent's points they are."""
    for s in state.get("series") or []:
        for p in s.get("points") or []:
            if p.get("src") is not None and not p.get("was"):
                p["was"] = was.get(s.get("name"), {}).get(p["src"])


def _is_spots(v: Any) -> bool:
    return isinstance(v, dict) and set(v) == {"flagged", "opened"} and all(type(n) is int and n >= 0 for n in v.values())


def _is_names(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(n, str) for n in v)


def _stored_points(obj: dict[str, Any], was: list[str | None] | None = None) -> list[dict[str, Any]] | None:
    """A saved series' points as clicked (``meta.px``), for carrying on with an earlier trace."""
    meta = obj.get("meta") or {}
    px, err = meta.get("px"), meta.get("err_px") or []
    xs = (obj.get("xy") or {}).get("x") or []
    if not isinstance(px, list):
        return None
    pts = []
    for i, p in enumerate(px):
        q: dict[str, Any] = {"px": p}
        if obj.get("kind") == "bars" and i < len(xs):
            q["label"] = xs[i]
        if i < len(err) and err[i]:
            q["err_px"] = err[i]
        if was and was[i]:
            q["was"] = was[i]
        pts.append(q)
    return pts


def _placed_points(cal: Calibration, s: Series | None, px: Any, err_px: Any) -> list[dict[str, Any]] | None:
    """Page points for series ``s``: stored pixels when they match, else placed through the calibration.

    Label (bar/table) series have no x position in data units, so their points are
    spread evenly along the calibrated x axis for the person to drag onto the bars.
    """
    if s is None:
        return None
    n = len(s)
    if isinstance(px, list) and len(px) == n:
        pix = np.asarray(px, dtype=float)
    elif s.categorical:
        ax = cal.x
        t = (np.arange(n) + 0.5) / max(n, 1)
        xs = ax.p1[0] + t * (ax.p2[0] - ax.p1[0])
        ys = cal.to_pixel(np.column_stack([np.full(n, _mid_x(cal)), s.y]))[:, 1]
        pix = np.column_stack([xs, ys])
    else:
        pix = cal.to_pixel(np.column_stack([s.xf, s.y]))
    errs: list[Any] = [None] * n
    if isinstance(err_px, list) and len(err_px) == n:
        errs = err_px
    elif s.yerr is not None:
        xs_data = _mid_x(cal) if s.categorical else s.xf
        top = cal.to_pixel(np.column_stack([np.broadcast_to(xs_data, (n,)), s.y + s.yerr]))
        errs = [[float(pix[i, 0]), float(top[i, 1])] if np.isfinite(top[i]).all() and s.yerr[i] > 0 else None for i in range(n)]
    pts = []
    for i in range(n):
        p = {"px": [round(float(pix[i, 0]), 2), round(float(pix[i, 1]), 2)], "src": i}
        if not np.isfinite(pix[i]).all():
            continue  # e.g. a non-positive value on a log axis
        if s.categorical:
            p["label"] = s.x[i]
        if errs[i] is not None:
            p["err_px"] = errs[i]
        pts.append(p)
    return pts


def _mid_x(cal: Calibration) -> float:
    a, b = cal.x.v1, cal.x.v2
    return float(np.sqrt(a * b)) if cal.x.scale == "log" else (a + b) / 2.0


def git_info(path: Path) -> dict[str, Any]:
    """Commit that last touched ``path`` and whether it has uncommitted edits (None outside git)."""
    def run(*args: str) -> str | None:
        try:
            r = subprocess.run(["git", "-C", str(path.parent), *args], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return r.stdout.strip() if r.returncode == 0 else None

    commit = run("log", "-1", "--format=%H", "--", path.name)
    if not commit:
        return {"commit": None}
    dirty = run("status", "--porcelain", "--", path.name)
    return {"commit": commit, "dirty": bool(dirty)}


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def page_html() -> bytes:
    return resources.files("pawtrace.digitize").joinpath("static/digitize.html").read_bytes()


DIGITIZE_CSP = ("default-src 'none'; img-src 'self' blob:; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "connect-src 'self'; frame-ancestors {ancestors}; base-uri 'none'; form-action 'none'")


def digitize_csp(ancestors: list[str] | tuple[str, ...] = ()) -> str:
    """The page's CSP. ``ancestors`` = extra origins allowed to frame it (beside its own server)."""
    return DIGITIZE_CSP.format(ancestors=" ".join(["'self'", *ancestors]))


def route_get(h: GuardedHandler, sess: Session, path: str, ancestors: tuple[str, ...] = ()) -> bool:
    """GET routes of one digitize session, relative to where it's mounted. False = not ours."""
    if path in ("/", ""):
        h.send_bytes(200, page_html(), "text/html; charset=utf-8", {"Content-Security-Policy": digitize_csp(ancestors)})
    elif path == "/image":
        h.send_bytes(200, sess.figure.data, sess.figure.mime)
    elif path == "/api/session":
        h.send_json(sess.describe())
    elif path == "/api/ai-draft":
        h.send_json(sess.ai_job or {"state": "none"})
    elif path == "/api/draft":
        h.send_json(sess.get_draft() or {"rev": 0, "state": None})
    else:
        return False
    return True


def route_post(h: GuardedHandler, sess: Session, path: str, body: dict[str, Any], lock: threading.Lock,
               on_quit: Any) -> bool:
    """POST routes of one digitize session. ``on_quit`` runs after /api/quit answers."""
    try:
        if path == "/api/checks":  # reads only the image and what's sent, and takes a moment: no lock
            h.send_json(sess.check(body))
            return True
        with lock:
            if path == "/api/ai-draft":
                h.send_json(sess.start_draft(body, lock))
            elif path == "/api/place":
                h.send_json({"series": sess.place(body.get("calibration") or {})})
            elif path == "/api/preview":
                doc = sess.build(body)
                h.send_json({"residual": (doc["meta"].get("review") or {}).get("residual"),
                             "series": {k: v["n"] for k, v in doc["series"].items()}})
            elif path == "/api/draft":
                h.send_json({"rev": sess.put_draft(body)})
            elif path == "/api/save":
                h.send_json(sess.save(body))
            elif path == "/api/compare":
                h.send_json(sess.compare())
            elif path == "/api/decide":
                h.send_json(sess.decide(body))
            elif path == "/api/quit":
                h.send_json({"ok": True})
                on_quit()
            else:
                return False
    except StaleDraft as exc:
        h.send_json({"error": str(exc), "rev": sess.draft_rev}, 409)
    except SaveConflict as exc:
        h.send_json({"error": str(exc), "conflict": sess.conflict.name if sess.conflict else None}, 409)
    except (DigitizeError, ValueError, KeyError, TypeError) as exc:
        h.send_json({"error": str(exc)}, 400)
    return True


class _Handler(GuardedHandler):
    server: "DigitizeServer"

    def _session_token(self) -> str:
        return self.server.session.token

    def do_GET(self) -> None:  # noqa: N802
        if not self.allowed(self.get_token()):
            return
        if not route_get(self, self.server.session, urlparse(self.path).path):
            self.send_bytes(404, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        if not self.allowed(self.headers.get(TOKEN_HEADER)):
            return
        body = self.read_json()
        if body is None:
            return
        quit_ = lambda: threading.Thread(target=self.server.shutdown, daemon=True).start()  # noqa: E731
        if not route_post(self, self.server.session, urlparse(self.path).path, body, self.server.lock, quit_):
            self.send_bytes(404, b"not found", "text/plain")


class DigitizeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, session: Session, port: int = 0):
        self.session = session
        self.lock = threading.Lock()
        super().__init__(("127.0.0.1", port), _Handler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/?t={self.session.token}"


def load_original(path: Path, fmt: str | None, options: dict[str, Any]) -> tuple[dict[str, Series], dict[str, Any] | None]:
    """The reference file's series (raw, no panel transform) and, for curves-json, the whole document."""
    fmt = fmt or formats.guess_format(path)
    series = formats.read(path, fmt, **options)
    doc = load_document(path) if fmt == "curves-json" else None
    return series, doc
