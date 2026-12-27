"""``pawtrace digitize``: set up a session from the command line and serve it until Done / Ctrl+C."""
from __future__ import annotations

import json
import os
import sys
import webbrowser
from pathlib import Path
from typing import Any

from .. import rights as rts
from ..localweb import announce, run_open_cmd, stop_on_sigterm
from ..panel import Panel, PanelError
from ..project import Project, ProjectError
from ..provenance import document_record
from ..spec import Paper
from .core import DigitizeError, load_document, sha256_file
from . import signoff
from .draft import Drafter, DraftError, draft_of, draft_state, refusal
from .guide import default_digitization, figure_labels, figure_spec, guide
from .server import DigitizeServer, Figure, Session, file_state, git_info, load_original

AI_NOTE = ("{paper}: rights.rules.ai_tools is never. This tool makes no model calls and uploads nothing; "
           "colour snap is plain image matching and stays off unless you turn it on for this figure "
           "(the saved file records it).")


def _project(args: Any) -> Project | None:
    try:
        return Project.find(args.project) if args.project else Project.find()
    except ProjectError:
        if args.review or args.panel:
            raise
        return None


def _crop(text: str | None) -> list[float] | None:
    if not text:
        return None
    parts = [float(v) for v in text.replace(" ", "").split(",")]
    if len(parts) != 4:
        raise DigitizeError("--crop needs x0,y0,x1,y1 (PDF points from the page's top-left)")
    return parts


def _figure_spec(panel: Panel | None, ref_name: str | None, label: str | None = None) -> dict[str, Any]:
    """``figure:`` from the reference block, else the panel's ``figures:`` entry for ``label``, else
    the panel's ``figure:`` (``{image, page, crop, dpi, view}``)."""
    if panel is None:
        return {}
    ref = ((panel.cfg.get("references") or {}).get(ref_name) or {}) if ref_name else {}
    if ref.get("figure"):
        fig = ref["figure"]
        return fig if isinstance(fig, dict) else {"image": fig}
    return figure_spec(panel, label)


def _ref_label(panel: Panel, ref_name: str | None) -> str | None:
    src = ((panel.cfg.get("references") or {}).get(ref_name) or {}).get("source") if ref_name else None
    return str(src["figure"]) if isinstance(src, dict) and src.get("figure") else None


def _paper_note(proj: Project | None, paper: str | None) -> str | None:
    if not proj or not paper:
        return None
    spec = Paper(paper, proj.paper_dir(paper)).spec
    if spec and rts.ai_tools(spec) == "never":
        return AI_NOTE.format(paper=paper)
    return None


def session_name(proj: Project | None, paper: str | None, what: str) -> str:
    """A short name for a session's tab: "Biswas 2024 · Fig. 6" (first author and year from the paper's
    spec, else its id), or just the figure without a paper."""
    if not paper:
        return what
    meta = (Paper(paper, proj.paper_dir(paper)).spec.get("paper") if proj else None) or {}
    authors = meta.get("authors") if isinstance(meta, dict) else None
    first = authors[0] if isinstance(authors, list) and authors else authors
    if not isinstance(first, str) or not first.strip() or not meta.get("year"):
        return f"{paper} · {what}"
    words = first.split(",")[0].split()
    if "," not in first:  # "Given Names van der Surname": the last word and the lowercase particles before it
        i = len(words) - 1
        while i > 1 and words[i - 1].islower():
            i -= 1
        words = words[i:]
    return f"{' '.join(words)} {meta['year']} · {what}"


def build_session(args: Any) -> Session:
    proj = _project(args)
    panel: Panel | None = None
    ref_name: str | None = None
    if args.review:
        panel_ref, ref_name = args.review
        panel = Panel.load(proj, panel_ref)
    elif args.panel:
        panel = Panel.load(proj, args.panel)
        ref_name = args.reference

    label = getattr(args, "figure", None) or (_ref_label(panel, ref_name) if panel else None)
    if getattr(args, "figure", None) and panel is None:
        raise DigitizeError("--figure needs --panel (the figure is one of the panel's)")
    if getattr(args, "figure", None) and panel is not None and not args.review:
        known = [*figure_labels(panel), *{str((g.get("source") or {}).get("figure")) for g in (panel.cfg.get("gates") or {}).values()
                                          if isinstance(g, dict) and isinstance(g.get("source"), dict) and g["source"].get("figure")}]
        if not any(k.strip().lower() == label.strip().lower() for k in known):
            raise DigitizeError(f"{panel.id} has no figure {label!r} (figures: or a gate's source.figure; have: {', '.join(dict.fromkeys(known)) or 'none'})")
    paper = panel.paper if panel else args.paper
    drafting = bool(getattr(args, "draft", False))
    drafter = Drafter.configured(getattr(args, "draft_cmd", None), bool(getattr(args, "draft_local", False)))
    if drafting:  # before the image is opened
        if args.review:
            raise DraftError("--draft is for a figure with no trace yet, not for --review")
        why = refusal(proj, paper, bool(drafter and drafter.local))
        if why:
            raise DraftError(why)
        if drafter is None:
            raise DraftError("no draft command is set: pass --draft-cmd or set $PAWTRACE_DRAFT_CMD (see the README on drafting)")
    note = _paper_note(proj, paper)
    if getattr(args, "agent", False) and note:
        raise DigitizeError(f"{paper}: rights.rules.ai_tools is never — only a person digitizes this paper's figures (drop --agent)")

    fig = _figure_spec(panel, ref_name, label)
    image = args.image or fig.get("image")
    if not image:
        raise DigitizeError("which figure? pass the image (or a PDF with --page), or set figure: in the panel YAML")
    image_path = proj.path(image) if (proj and not args.image) else Path(os.path.expanduser(image))
    page = args.page if args.page is not None else fig.get("page")
    crop = _crop(args.crop) if args.crop else fig.get("crop")
    dpi = args.dpi or int(fig.get("dpi") or 200)
    view = fig.get("view") if not (args.image or args.page is not None or args.crop) else None
    if drafting:
        why = refusal(proj, paper, drafter.local, image_path)  # type: ignore[union-attr]
        if why:
            raise DraftError(why)
    figure = Figure.load(image_path, page=page, crop=crop, dpi=dpi, view=view)

    if args.review:
        assert panel is not None and ref_name is not None and proj is not None
        refs = panel.cfg.get("references") or {}
        if ref_name not in refs:
            raise PanelError(f"{panel.id} has no reference {ref_name!r} (have: {', '.join(refs) or 'none'})")
        spec = dict(refs[ref_name] or {})
        src = proj.path(spec["path"])
        if not src.is_file():
            raise FileNotFoundError(f"reference {ref_name}: {src} not found")
        fmt = spec.get("format")
        options = spec.get("options") or {}
        if getattr(args, "options", None):
            try:
                options = json.loads(args.options)
            except json.JSONDecodeError as exc:
                raise DigitizeError(f"--options is not JSON: {exc}") from None
            if not isinstance(options, dict):
                raise DigitizeError("--options must be a JSON object")
        before = file_state(src)
        original, doc = load_original(src, fmt, options)
        fmt = fmt or "curves-json"
        if args.out:
            out = Path(args.out)
            if out.exists() and out.resolve() != src.resolve() and not args.force:
                raise DigitizeError(f"{out} already exists, and this page wouldn't show what's in it; --force to replace it")
        elif fmt == "curves-json" and doc is not None:
            out = src  # in place; the old version goes into meta.history (and stays in git)
        else:
            out = src.with_suffix(".json")
            if out.exists() and out.resolve() != src.resolve():
                raise DigitizeError(f"{out} already exists; pass --out for the reviewed file")
        info = {"path": _rel(src, proj.root), "format": fmt, "sha256": sha256_file(src), "git": git_info(src),
                "series": spec.get("series"), "made_by": _made_by(doc)}
        focus = spec.get("series")
        began = _agents(doc, spec.get("source"))
        return Session(
            figure=figure, out=out, mode="review", by=args.by, note=note, agent=bool(getattr(args, "agent", False)),
            title=f"check {panel.id} · {ref_name}" + (f" — {label}" if label else ""), original=original, original_info=info,
            previous=doc if out.resolve() == src.resolve() else None,
            opened=before if out.resolve() == src.resolve() else file_state(out), focus=focus, root=proj.root,
            guide=guide(panel, label, mode="review", focus=focus, series_names=list(original)),
            project=proj, panel_id=panel.id, figure_label=label, name=session_name(proj, paper, label or ref_name),
            paper=paper, image_path=image_path, drafter=drafter, ai=draft_of(doc),
            base=signoff.base_of(doc, original, figure.info["sha256"], began) if began else None,
        )

    if not args.out and not (label and panel is not None):
        raise DigitizeError("pass --out FILE for a new digitization (curves-json)")
    out = Path(args.out) if args.out else proj.path(default_digitization(panel, label))  # type: ignore[union-attr,arg-type]
    if args.out and proj is not None and label and not out.is_absolute():
        out = proj.path(args.out)
    previous = None
    before = file_state(out)
    if drafting and out.exists():
        raise DraftError(f"{out} already exists, and a draft never goes over a saved file (--force doesn't change that)")
    if out.exists() and not args.force:
        doc = load_document(out)
        made = ((doc or {}).get("meta") or {}).get("digitization") or {}
        checked = bool(((doc or {}).get("meta") or {}).get("review", {}).get("complete"))
        if draft_of(doc) and not (checked and getattr(args, "agent", False)):
            previous = doc  # an AI draft, opened for a person to check (an agent leaves a checked one alone)
        elif label and doc is not None and made.get("by") == ("agent" if getattr(args, "agent", False) else "human") \
                and not (doc.get("meta") or {}).get("review"):
            previous = doc  # a guided check carries on with its own earlier trace (the old one goes into history)
        else:
            hint = " (it's a digitization: open it with --review <panel> <reference>)" if doc else ""
            raise DigitizeError(f"{out} already exists{hint}; --force to replace it")
    title = f"{panel.id} · {ref_name}" if panel and ref_name else (panel.id if panel else image_path.name)
    if label:
        title = f"{panel.id} · {label}"  # type: ignore[union-attr]
    return Session(figure=figure, out=out, mode="new", by=args.by, note=note, title=f"trace {title}",
                   agent=bool(getattr(args, "agent", False)), previous=previous, opened=before, root=proj.root if proj else None,
                   guide=guide(panel, label, mode="new") if (panel is not None and label) else None,
                   project=proj, panel_id=panel.id if panel else None, figure_label=label, paper=paper,
                   image_path=image_path, drafter=drafter, ai=draft_of(previous),
                   base=signoff.base_of(previous, {}, figure.info["sha256"], "ai-draft") if draft_of(previous) else None,
                   name=session_name(proj, paper, label or ref_name or image_path.name))


def _rel(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return path.name


def _agents(doc: dict[str, Any] | None, source: Any) -> str | None:
    """How a trace an agent made began (``ai-draft`` or ``agent-trace``); None for a person's, or when nothing says."""
    if draft_of(doc):
        return "ai-draft"
    rec = document_record(doc) or {}
    earlier = (((doc or {}).get("meta") or {}).get("review") or {}).get("began_as")
    if earlier or rec.get("made_by") == "agent":
        return earlier or "agent-trace"
    if not rec and isinstance(source, dict) and source.get("from") == "figure" and source.get("by") == "agent":
        return "agent-trace"  # the file wins; it says nothing here
    return None


def _made_by(doc: dict[str, Any] | None) -> Any:
    meta = (doc or {}).get("meta") or {}
    dig = meta.get("digitization") or {}
    return {k: dig[k] for k in ("tool", "method", "by", "date") if k in dig} or None


def _ticks(text: str | None, ax: str) -> list[float] | None:
    if not text:
        return None
    try:
        v = [float(t) for t in text.split(",")]
    except ValueError:
        v = []
    if len(v) != 2:
        raise DraftError(f"--{ax}-ticks needs two values, e.g. 0,100")
    return v


def _wanted(args: Any, sess: Session) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """The ticks and series a draft is asked for: the panel's ``figures:`` entry, else the command line."""
    guide_ = sess.guide or {}
    axes = {}
    for ax in ("x", "y"):
        a = guide_.get(ax) or {}
        axes[ax] = {"ticks": _ticks(getattr(args, f"{ax}_ticks", None), ax) or a.get("ticks"),
                    "scale": "log" if getattr(args, f"{ax}_log", False) else a.get("scale"), "label": a.get("label")}
        if not axes[ax]["ticks"]:
            raise DraftError(f"which two {ax} ticks? set {ax}: {{ticks: [a, b]}} on the figure in the panel YAML, or pass --{ax}-ticks a,b")
    series = []
    for t in getattr(args, "trace", None) or []:
        name, eq, what = t.partition("=")
        name, _, kind = name.partition(":")
        if not eq or not name.strip() or not what.strip():
            raise DraftError("--trace needs NAME=what to trace (or NAME:scatter=…, NAME:bars=…)")
        series.append({"name": name, "kind": kind or "curve", "trace": what.strip()})
    series = series or [{k: s.get(k) for k in ("name", "kind", "trace", "labels")} for s in guide_.get("series") or []]
    if not series:
        raise DraftError("what should it trace? list series: on the figure in the panel YAML, or pass --trace NAME='the blue line'")
    return axes, series


def check_lines(res: dict[str, Any]) -> list[str]:
    """What the checks found, for a terminal."""
    out = [f"  look here first: {f['text']} (pixels {', '.join(f'{v:.0f}' for v in f['box'])})" for f in res["flags"]]
    for c in res["checks"]:
        what = f"{c['axis']} ticks" if c["check"] == "ticks" else f"line {c['series']}"
        if not c["ran"]:
            out.append(f"  not checked: {what}: {c['why']}")
        elif c.get("unseen", 0) >= 0.05:
            out.append(f"  partly checked: {what}: {c['unseen']:.0%} of it runs on an axis or behind another line")
        if c.get("bars"):
            out.append(f"  left out: printed error bars at {c['bars']} point{'' if c['bars'] == 1 else 's'} of {c['series']}, not counted as missed line")
    if not res["flags"]:
        out.append("  the checks flagged nothing. That doesn't make the draft right: every point still needs a look.")
    return out


def run_draft(args: Any, emit) -> int:
    """``--draft``: ask for one, save it as a draft, say where to look, and stop. A person opens it to review."""
    args.agent = True  # nothing this command does can be a person's sign-off
    sess = build_session(args)
    axes, series = _wanted(args, sess)
    print("  asking the draft command" + ("" if sess.drafter.local else " (this sends the figure to its model provider)"),  # type: ignore[union-attr]
          file=sys.stderr, flush=True)
    got = sess.draft_now(axes, series)
    state = draft_state(got)
    info = sess.save({"state": state})
    checks = sess.check({"state": state})
    m = got["meta"]
    text = [f"DRAFT, not checked by a person: {info['path']} ({', '.join(f'{k} {v}' for k, v in info['series'].items())})",
            f"  by {m['model']}, effort {m['effort']}" + (f", {m['tokens']} tokens" if m["tokens"] is not None else ""),
            *(f"  not drafted: {p}" for p in got["problems"]), *check_lines(checks),
            "  it counts for nothing until a person opens it (the same command without --draft), checks it and clicks Looks good, or corrects it and finishes the review"]
    emit({"out": info["path"], "draft": sess.ai, "series": info["series"], "problems": got["problems"], "reviewed": False, **checks}, "\n".join(text))
    return 0


def run(args: Any, emit) -> int:
    if getattr(args, "draft", False):
        return run_draft(args, emit)
    sess = build_session(args)
    if sess.note:
        print(f"note: {sess.note}", file=sys.stderr)
    server = DigitizeServer(sess, port=args.port or 0)
    url = server.url
    # The URL carries the session token: print it only to a terminal, never to a log (localweb.announce).
    announce("pawtrace digitize", url, url_file=getattr(args, "url_file", None))
    print(f"  saves {sess.out}  ·  Done in the page or Ctrl+C here to stop", file=sys.stderr, flush=True)
    if args.open_cmd:
        run_open_cmd(args.open_cmd, url, server.server_address[1], name="pawtrace digitize")
    elif args.browser:
        webbrowser.open(url)
    stop_on_sigterm()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    result = {"out": str(sess.out), "mode": sess.mode, "saves": sess.saves}
    last = sess.saves[-1] if sess.saves else None
    text = "no save" if not last else f"saved {last['path']} ({', '.join(f'{k} {v}' for k, v in last['series'].items())})" + (
        ", reviewed" if last.get("reviewed") else "")
    if sess.conflict:
        result["conflict"] = str(sess.conflict)
        text += f"\n{sess.out} was changed outside this session; this session's later version is in {sess.conflict}"
    if args.review and last and Path(last["path"]).suffix == ".json" and sess.original_info.get("format") != "curves-json":
        text += f"\nupdate the panel reference: path: {_rel(Path(last['path']), sess.root or Path.cwd())}, format: curves-json (drop options:)"
    emit(result, text)
    return 0
