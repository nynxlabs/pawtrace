"""Where a panel's paper values came from, and which figure values still need a person's eyes.

Numbers read off a plot (a position on its axes: curves, scatter, bars, box plots, histograms,
heatmaps), whether traced with a tool or read by eye, are easy to get slightly wrong, and a gate
built on a wrong number passes or fails for the wrong reason. So every value a gate compares
against says where it came from, and a value an agent read off a plot counts only after a person
has checked it over the figure. Numbers printed in the paper (text, tables, captions, a label
printed inside a figure) need no review: ``from: text | table | caption``.

``source:`` on a reference (or on a gate, for thresholds read off a figure)::

    source: text                                   # printed in the text (also: table, caption)
    source: {from: text, where: "§3.1, table 2"}
    source: {from: figure, figure: "Fig. 2C", method: by-eye, by: agent}
    source: {from: figure, figure: "Fig. 11E", method: digitize, by: human}
    #  method: digitize | by-eye        by: human | agent
    #  image:        the figure image, when the panel's figure: doesn't name it (project-relative)
    #  digitization: gates only — the curves-json file a person traces the figure into
    #  reference:    gates only — the reference (``name`` or ``paper/panel:name``) holding the
    #                figure values the thresholds were read from; its review settles the gate
    #  read:         gates only — the number the by-eye reading gave for the gate's value; the
    #                guided check suggests thresholds that keep their margin around the traced value

The file wins over the YAML: a curves-json file saved by ``pawtrace digitize`` records who made
it (``meta.digitization.by``) and whether a person reviewed it (``meta.review``), and a hash of
its numbers at that save (``meta.digitization.series_sha256``), so numbers edited after the
person's save count as unreviewed again.

States: ``text`` (nothing to review), ``human`` (a person made it), ``reviewed`` (an agent made
it and a person checked it), ``pending`` (figure values no person has checked), ``unknown``
(a reference that doesn't say where its numbers came from).
"""
from __future__ import annotations

import functools
import hashlib
import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import rights as rts
from .gates import CHECKS, OPS
from .project import Project
from .spec import load_yaml

PRINTED = ("text", "table", "caption")  # numbers printed in the paper: nothing to read off a plot
FROM = (*PRINTED, "figure")  # figure: a position on a plot's axes
METHODS = ("digitize", "by-eye")
BY = ("human", "agent")
SOURCE_KEYS = {"from", "where", "figure", "method", "by", "image", "digitization", "reference", "note", "read"}
BY_EYE = re.compile(r"\bby[- ]eye\b|\beyeball", re.I)
OK_STATES = ("text", "human", "reviewed")
IMAGE = "<figure-image>"  # placeholder in a command when nothing names the figure image


class SourceError(ValueError):
    pass


def series_sha256(series: Any) -> str:
    """Hash of a curves-json ``series`` block, as it reads back from the file."""
    blob = json.dumps(series, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(blob.encode()).hexdigest()


def parse_source(raw: Any) -> dict[str, Any] | None:
    """Normalize a ``source:`` value; ``None`` when absent. Raises SourceError when malformed."""
    if raw is None:
        return None
    if isinstance(raw, str):
        if raw in PRINTED:
            return {"from": raw}
        raise SourceError(f"source {raw!r}: write `text`, `table` or `caption`, or a mapping with from: figure, method and by")
    if not isinstance(raw, dict):
        raise SourceError("source must be `text` or a mapping")
    extra = set(raw) - SOURCE_KEYS
    if extra:
        raise SourceError(f"source: unknown key(s) {', '.join(sorted(extra))} (known: {', '.join(sorted(SOURCE_KEYS))})")
    src = dict(raw)
    if src.get("from") not in FROM:
        raise SourceError(f"source.from must be one of {', '.join(FROM)}, got {src.get('from')!r}")
    if src["from"] == "figure":
        if src.get("method") not in METHODS:
            raise SourceError(f"source.method must be one of {', '.join(METHODS)}, got {src.get('method')!r}")
        if src.get("by") not in BY:
            raise SourceError(f"source.by must be one of {', '.join(BY)}, got {src.get('by')!r}")
    for key in ("figure", "where", "image", "digitization", "reference", "note"):
        if key in src and not isinstance(src[key], str):
            raise SourceError(f"source.{key} must be a string")
    if "read" in src and (isinstance(src["read"], bool) or not isinstance(src["read"], (int, float))):
        raise SourceError("source.read must be a number (the value the by-eye reading gave)")
    return src


def file_record(path: Path) -> dict[str, Any] | None:
    """What a curves-json file saved by ``pawtrace digitize`` says about who made and checked it.

    ``None`` for files without that record (other formats, hand-written JSON).
    """
    if not path.is_file() or path.suffix.lower() != ".json" or path.stat().st_size > 64 * 1024 * 1024:
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return document_record(doc)


def document_record(doc: Any) -> dict[str, Any] | None:
    """:func:`file_record` for a document already read."""
    if not isinstance(doc, dict) or not isinstance(doc.get("series"), dict):
        return None
    meta = doc.get("meta") if isinstance(doc.get("meta"), dict) else {}
    dig = meta.get("digitization") if isinstance(meta.get("digitization"), dict) else {}
    rev = meta.get("review") if isinstance(meta.get("review"), dict) else {}
    if not dig and not rev:
        return None
    rec: dict[str, Any] = {
        "made_by": dig.get("by") if dig.get("by") in BY else None,
        "name": dig.get("name"),
        "date": dig.get("date"),
        "tool": dig.get("tool"),
    }
    if rev:
        rec["review"] = {
            "by": rev.get("reviewed_by"),
            "name": rev.get("name"),
            "date": rev.get("date"),
            "complete": rev.get("complete", True),
        }
    if dig.get("draft"):  # a model's first trace: whatever else the file says, only a person's review settles it
        rec["draft"] = dig["draft"] if isinstance(dig["draft"], dict) else {}
    stored = dig.get("series_sha256")
    if stored:
        try:
            rec["edited"] = stored != series_sha256(doc["series"])
        except ValueError:
            rec["edited"] = True
    return rec


def _signed_off(rec: dict[str, Any] | None) -> tuple[str | None, str]:
    """(state, detail) a digitize record gives on its own: human / reviewed / pending / None."""
    if rec is None:
        return None, ""
    if rec.get("edited"):
        return "pending", "its numbers changed after the last `pawtrace digitize` save"
    rev = rec.get("review")
    if rev:
        # A review re-saves the file as the reviewer, so only the review's own record counts.
        if rev.get("by") == "human" and rev.get("complete", True):
            who = rev.get("name") or "a person"
            return "reviewed", f"reviewed by {who}" + (f" on {str(rev['date'])[:10]}" if rev.get("date") else "")
        if rev.get("by") == "agent":
            return "pending", "only an agent's draft review so far"
        if "draft" in rec:
            return "pending", _draft_detail(rec["draft"])
        return "pending", "a review was saved but not marked reviewed"
    if "draft" in rec:
        return "pending", _draft_detail(rec["draft"])
    if rec.get("made_by") == "human":
        who = rec.get("name") or "a person"
        return "human", f"digitized by {who}" + (f" on {str(rec['date'])[:10]}" if rec.get("date") else "")
    if rec.get("made_by") == "agent":
        return "pending", "digitized by an agent"
    return None, ""


def _draft_detail(d: dict[str, Any]) -> str:
    return (f"an AI draft ({d.get('model') or 'model not reported'}, effort {d.get('effort') or 'not reported'}, "
            f"{str(d.get('date') or 'no date')[:10]}) no person has marked reviewed")


def signed_off(doc: Any) -> bool:
    """Whether a digitize document counts as a person's: traced by one, or reviewed by one, and unchanged since."""
    return _signed_off(document_record(doc))[0] in ("human", "reviewed")


# -- gate dependencies -------------------------------------------------------------


def gate_inputs(cfg: dict[str, Any]) -> dict[str, set[str]]:
    """``{gate id: {"ref.x", "run.y", ...}}`` — every input series each gate reads, through its metrics."""
    metrics = cfg.get("metrics") or {}
    memo: dict[str, set[str]] = {}

    def names(spec_refs: tuple[str, ...], args: dict[str, Any]) -> list[str]:
        out: list[str] = []
        for r in spec_refs:
            v = args.get(r)
            for x in (v if isinstance(v, list) else [v]):
                if isinstance(x, str):
                    out.append(x)
        return out

    def resolve(name: str, stack: tuple[str, ...]) -> set[str]:
        if name.startswith(("run.", "ref.")):
            return {name}
        if name in memo:
            return memo[name]
        m = metrics.get(name)
        if not isinstance(m, dict) or name in stack:
            return set()
        spec = OPS.get(m.get("op"))
        got: set[str] = set()
        if spec is not None:
            for n in names(spec.refs, m):
                got |= resolve(n, stack + (name,))
        memo[name] = got
        return got

    out: dict[str, set[str]] = {}
    for gid, g in (cfg.get("gates") or {}).items():
        if not isinstance(g, dict):
            continue
        spec = CHECKS.get(g.get("check"))
        got: set[str] = set()
        if spec is not None:
            for n in names(spec.refs, g):
                got |= resolve(n, ())
        out[gid] = got
    return out


# -- items -----------------------------------------------------------------------


@dataclass
class Item:
    """One paper value (a reference, or a gate's thresholds) and its review state."""

    paper: str
    panel: str
    kind: str  # reference | gate
    name: str
    state: str  # text | human | reviewed | pending | unknown
    detail: str = ""
    source: dict[str, Any] | None = None
    gates: list[str] = field(default_factory=list)  # reference: the gates that read it
    path: str | None = None  # reference file, or the gate's digitization
    image: str | None = None  # project-relative image to digitize from, when the panel doesn't name one
    ai_never: bool = False
    needs_image: bool = False  # neither the panel's figure: nor source.image names the image
    on: tuple[str, str] | None = None  # gate: the (panel, reference) whose review settles it
    also: list[str] = field(default_factory=list)  # reference: others in the same file, settled by the same review
    problems: list[tuple[str, str]] = field(default_factory=list)  # (level, message)

    @property
    def figure(self) -> str:
        return str((self.source or {}).get("figure") or "")

    @property
    def made(self) -> str:
        s = self.source or {}
        if s.get("from") != "figure":
            return str(s.get("from") or "?")
        return f"{s.get('by')} {s.get('method')}"

    def command(self, *, by: str | None = None, open_cmd: str | None = None) -> str | None:
        """The ``pawtrace digitize`` command that puts this value in front of a person."""
        if self.state != "pending":
            return None
        if self.kind in ("gate", "config") and self.on:
            argv = ["pawtrace", "digitize", "--review", *self.on]
        elif self.kind == "reference":
            argv = ["pawtrace", "digitize", "--review", self.panel, self.name]
            if self.image or self.needs_image:
                argv.append(self.image or IMAGE)
        else:
            argv = ["pawtrace", "digitize"]
            if self.image or self.needs_image:
                argv.append(self.image or IMAGE)
            argv += ["--panel", self.panel]
            if self.figure and self.kind == "gate":  # the guided check covers gates; config values trace plainly
                argv += ["--figure", self.figure]
            argv += ["--out", self.path or ""]
        if by:
            argv += ["--by", by]
        if open_cmd:
            argv += ["--open-cmd", open_cmd]
        return " ".join(a if a == IMAGE else shlex.quote(a) for a in argv)

    def start(self) -> dict[str, Any] | None:
        """What a front end posts to ``/api/digitize/start`` to open this value's guided check."""
        if self.state != "pending" or self.needs_image:
            return None
        if self.kind in ("gate", "config") and self.on:
            return {"mode": "review", "panel": self.on[0], "reference": self.on[1]}
        if self.kind == "reference":
            return {"mode": "review", "panel": self.panel, "reference": self.name}
        return {"mode": "new", "panel": self.panel, "figure": (self.figure or None) if self.kind == "gate" else None,
                "out": self.path}

    def to_json(self, *, by: str | None = None, open_cmd: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "paper": self.paper, "panel": self.panel, "kind": self.kind, "name": self.name,
            "state": self.state, "detail": self.detail, "figure": self.figure or None, "made": self.made,
            "source": self.source, "gates": self.gates, "path": self.path, "ai_never": self.ai_never,
        }
        if self.also:
            out["also"] = self.also
        cmd = self.command(by=by, open_cmd=open_cmd)
        if cmd:
            out["command"] = cmd
        start = self.start()
        if start:
            out["start"] = start
        if self.problems:
            out["problems"] = [{"level": lvl, "message": msg} for lvl, msg in self.problems]
        return out


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    s = re.sub(r"^fig(ure)?-", "fig", s)
    return s or "figure"


def _rel(project: Project, path: Path) -> str:
    try:
        return str(path.resolve().relative_to(project.root.resolve()))
    except ValueError:
        return str(path)


def _printed(src: dict[str, Any]) -> str:
    where = src.get("where")
    kind = {"text": "the text", "table": "a table", "caption": "a caption"}[src["from"]]
    return f"printed in {kind}" + (f": {where}" if where else "")


def _has_image(panel: Any, label: Any) -> bool:
    """Whether the panel names an image for ``label``: its ``figures:`` entry, else its ``figure:``."""
    from .digitize.guide import figure_spec  # noqa: PLC0415

    return bool(figure_spec(panel, str(label) if label else None).get("image"))


def _paper_never(proj: Project, paper: str) -> bool:
    path = proj.paper_dir(paper) / "spec.yaml"
    try:
        st = path.stat()
    except OSError:
        return False
    return _spec_never(path, st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)


@functools.lru_cache(maxsize=512)
def _spec_never(path: Path, *_state: int) -> bool:
    """Read once per version of the file: it's asked for every panel, and a spec can be long."""
    spec = load_yaml(path)
    return bool(spec) and rts.ai_tools(spec) == "never"


def reference_items(panel: Any) -> list[Item]:
    """Every reference of ``panel`` with its state."""
    proj: Project = panel.project
    never = _paper_never(proj, panel.paper)
    has_figure = bool(panel.cfg.get("figure"))
    deps = gate_inputs(panel.gate_cfg())
    items: list[Item] = []
    for name, ref in (panel.cfg.get("references") or {}).items():
        ref = ref or {}
        users = sorted(g for g, d in deps.items() if f"ref.{name}" in d)
        it = Item(panel.paper, panel.id, "reference", name, "unknown", gates=users, path=ref.get("path"), ai_never=never)
        try:
            it.source = parse_source(ref.get("source"))
        except SourceError as exc:
            it.problems.append(("error", f"reference {name}: {exc}"))
        if (it.source or {}).get("reference") or (it.source or {}).get("digitization"):
            it.problems.append(("error", f"reference {name}: source.reference and source.digitization are for gates"))
        rec = None
        if ref.get("path"):
            try:
                rec = file_record(proj.path(ref["path"]))
            except Exception:  # noqa: BLE001 - a bad path is lint's job elsewhere
                rec = None
        file_state, file_detail = _signed_off(rec)
        src = it.source or {}
        if not (ref.get("figure") or has_figure or _has_image(panel, src.get("figure"))):
            it.image = src.get("image") if src.get("from") == "figure" else None
            it.needs_image = not it.image
        if rec is not None and not rec.get("review") and rec.get("made_by") and src.get("from") == "figure" \
                and src.get("by") != rec["made_by"]:
            it.problems.append(("warn", f"reference {name}: source says by {src.get('by')}, but the file was digitized by {rec['made_by']} (the file wins)"))
        if file_state is not None:
            it.state, it.detail = file_state, file_detail
            if it.source is None or it.source.get("from") in PRINTED:
                if it.source is not None:
                    it.problems.append(("warn", f"reference {name}: source says text, but the file is a figure digitization"))
                it.source = {**(it.source or {}), "from": "figure", "method": "digitize", "by": (rec or {}).get("made_by") or "agent"}
        elif (copy := _reviewed_copy(proj, ref)) is not None:
            it.state, it.detail = "pending", (f"a person reviewed it into {copy}: point the reference at it "
                                              f"(path: {copy}, format: curves-json, no options:)")
        elif it.source is None:
            it.state, it.detail = "unknown", "no source: say whether its numbers came from the text or a figure"
        elif src.get("from") in PRINTED:
            it.state, it.detail = "text", _printed(src)
        elif src.get("by") == "human":
            it.state, it.detail = "human", f"{src.get('method')} by a person"
        else:
            it.state, it.detail = "pending", f"{src.get('method')} by an agent, no human review"
        made_by_agent = (it.source or {}).get("by") == "agent" or (rec or {}).get("made_by") == "agent"
        if never and made_by_agent and it.state != "text":
            it.problems.append(("error", f"reference {name}: an agent-made figure value on a paper whose ai_tools rule is never — only a person digitizes this paper's figures"))
        if it.state == "pending":
            using = f"; gates using it: {', '.join(users)}" if users else ""
            it.problems.append(("warn", f"reference {name} ({_what(it)}): {it.detail}{using} — `pawtrace review`"))
        elif it.state == "unknown":
            it.problems.append(("warn", f"reference {name}: no source — add `source: text` (or table / caption: printed numbers) or `source: {{from: figure, method: …, by: …}}` (read off a plot)"))
        items.append(it)
    return items


def _reviewed_copy(proj: Project, ref: dict[str, Any]) -> str | None:
    """A reviewed curves-json beside a reference in another format (what ``digitize --review`` writes).

    The person's review lands in ``<name>.json`` next to a CSV; until the panel points at it the
    reference still reads the unchecked numbers, so the queue says where the checked ones are.
    """
    if not ref.get("path") or str(ref.get("format") or "curves-json") == "curves-json":
        return None
    try:
        src = proj.path(ref["path"])
    except Exception:  # noqa: BLE001
        return None
    sib = src.with_suffix(".json")
    if sib == src or not sib.is_file():
        return None
    try:
        doc = json.loads(sib.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    orig = (((doc.get("meta") or {}).get("review") or {}).get("original") or {}) if isinstance(doc, dict) else {}
    state, _ = _signed_off(file_record(sib))
    if state == "reviewed" and str(orig.get("path") or "") in (str(ref["path"]), _rel(proj, src)):
        return _rel(proj, sib)
    return None


def _target(panel: Any, refs: list[Item], target: str) -> tuple[str, str, Item | None, str]:
    """Resolve a gate's ``source.reference`` (``name`` or ``paper/panel:name``) → (panel id, name, item, error)."""
    pid, _, name = target.rpartition(":")
    if not pid or pid == panel.id:
        found = next((r for r in refs if r.name == name), None)
        return panel.id, name, found, "" if found else f"no reference {name!r} in this panel"
    from .panel import Panel  # noqa: PLC0415 - panel imports this module

    try:
        other = Panel.load(panel.project, pid)
    except Exception as exc:  # noqa: BLE001
        return pid, name, None, f"can't load panel {pid}: {exc}"
    found = next((r for r in reference_items(other) if r.name == name), None)
    return other.id, name, found, "" if found else f"no reference {name!r} in {other.id}"


def panel_items(panel: Any) -> list[Item]:
    """Every reference of ``panel`` and every gate whose thresholds came from a figure (or say they did)."""
    proj: Project = panel.project
    never = _paper_never(proj, panel.paper)
    has_figure = bool(panel.cfg.get("figure"))
    deps = gate_inputs(panel.gate_cfg())
    items = reference_items(panel)
    figure_refs = {f"ref.{it.name}" for it in items if (it.source or {}).get("from") == "figure"}

    for gid, g in (panel.cfg.get("gates") or {}).items():
        if not isinstance(g, dict):
            continue
        raw = g.get("source")
        if raw is None:
            # A why that mentions a by-eye reading is fine when the gate reads a reference that already says so.
            if BY_EYE.search(str(g.get("why") or "")) and not (deps.get(gid, set()) & figure_refs):
                it = Item(panel.paper, panel.id, "gate", gid, "unknown", detail="its why mentions a by-eye reading, but it has no source", ai_never=never)
                it.problems.append(("warn", f"gate {gid}: its why mentions a by-eye reading — record `source: {{from: figure, figure: …, method: by-eye, by: …}}`"))
                items.append(it)
            continue
        it = Item(panel.paper, panel.id, "gate", gid, "unknown", ai_never=never)
        try:
            it.source = parse_source(raw)
        except SourceError as exc:
            it.problems.append(("error", f"gate {gid}: {exc}"))
            items.append(it)
            continue
        src = it.source or {}
        if src.get("from") in PRINTED:
            it.state, it.detail = "text", _printed(src)
            items.append(it)
            continue
        _resolve_figure_value(panel, items, it, f"gate {gid}", "its thresholds", never, has_figure)
        items.append(it)

    # Config values read off a figure: run.sources: {key: source}.
    for key, raw in ((panel.cfg.get("run") or {}).get("sources") or {}).items():
        it = Item(panel.paper, panel.id, "config", str(key), "unknown", ai_never=never)
        try:
            it.source = parse_source(raw)
        except SourceError as exc:
            it.problems.append(("error", f"config value {key}: {exc}"))
            items.append(it)
            continue
        if (it.source or {}).get("from") in PRINTED:
            it.state, it.detail = "text", _printed(it.source)
        else:
            _resolve_figure_value(panel, items, it, f"config value {key}", "it", never, has_figure)
        items.append(it)
    return items


def _resolve_figure_value(panel: Any, items: list[Item], it: Item, label: str, what: str, never: bool,
                          has_figure: bool) -> None:
    """State of a gate threshold or config value read off a figure (``source.from: figure``)."""
    proj: Project = panel.project
    src = it.source or {}
    if never and src.get("by") == "agent":
        it.problems.append(("error", f"{label}: an agent read {what} off a figure of a paper whose ai_tools rule is never"))
    if src.get("reference") and src.get("digitization"):
        it.problems.append(("error", f"{label}: source.reference and source.digitization both set — pick one"))
    if src.get("by") == "human":
        it.state, it.detail = "human", f"{src.get('method')} by a person"
    elif src.get("reference"):
        # Read off the same figure values a reference holds: the reference's review settles it too.
        tpanel, tname, target, err = _target(panel, items, str(src["reference"]))
        it.on = (tpanel, tname)
        if target is None:
            it.problems.append(("error", f"{label}: source.reference {src['reference']!r}: {err}"))
            it.state, it.detail = "pending", f"source.reference: {err}"
        elif target.state in ("human", "reviewed"):
            it.state, it.detail = "reviewed", f"read off the figure values of {_name(target, panel.id)}, {target.detail}"
        elif target.state == "text":
            it.state, it.detail = "text", f"{_name(target, panel.id)} is from the text"
        else:
            it.state, it.detail = "pending", f"{src.get('method')} by an agent; settled by the review of {_name(target, panel.id)}"
            it.path = target.path
    else:
        if not (has_figure or _has_image(panel, src.get("figure"))):
            it.image = src.get("image")
            it.needs_image = not it.image
        dig = src.get("digitization")
        default = f"{_rel(proj, proj.paper_dir(panel.paper))}/digitization/{_slug(src.get('figure') or panel.id.split('/', 1)[1])}.json"
        it.path = dig or default
        # The file the thresholds are checked against: the named one, else a trace at the default path.
        used = dig or (default if proj.path(default).is_file() else None)
        rec = file_record(proj.path(used)) if used else None
        file_state, file_detail = _signed_off(rec)
        if file_state in ("human", "reviewed"):
            it.state, it.detail = "reviewed", f"checked against {used}, {file_detail}"
        elif used and file_state == "pending":
            it.state, it.detail = "pending", f"{used}: {file_detail}"
        elif dig and not proj.path(dig).exists():
            it.state, it.detail = "pending", f"{src.get('method')} by an agent; {dig} isn't digitized yet"
        else:
            it.state, it.detail = "pending", f"{src.get('method')} by an agent, no human check"
    if it.state == "pending":
        it.problems.append(("warn", f"{label} ({_what(it)}): {it.detail} — `pawtrace review`"))


def _name(it: Item, here: str) -> str:
    return f"ref.{it.name}" if it.panel == here else f"{it.panel} ref.{it.name}"


def _what(it: Item) -> str:
    return ", ".join(x for x in (it.figure, it.made) if x)


def lint_panel(panel: Any) -> list[dict[str, str]]:
    return [{"level": lvl, "panel": panel.id, "message": msg} for it in panel_items(panel) for lvl, msg in it.problems]


def _blockers(panel: Any, *, config: dict[str, Any] | None, all_references: bool, ok: tuple[str, ...] = OK_STATES) -> list[str]:
    items = panel_items(panel)
    refs = {it.name: it for it in items if it.kind == "reference"}
    deps = gate_inputs(panel.gate_cfg())
    out: list[str] = []

    def add(msg: str) -> None:
        if msg not in out:
            out.append(msg)

    for it in items:
        if it.kind == "gate" and it.state not in ok:
            add(f"gate {it.name}: {it.detail}")
        elif it.kind == "config" and it.state not in ok and (config is None or _has_key(config, it.name)):
            add(f"config value {it.name}: {it.detail}")
    for gid, d in deps.items():
        for name in sorted(x[4:] for x in d if x.startswith("ref.")):
            r = refs.get(name)
            if r is not None and r.state not in ok:
                add(f"gate {gid} reads ref.{name}: {r.detail}")
    if all_references:
        for r in refs.values():
            if r.state not in ok:
                add(f"ref.{r.name}: {r.detail}")
    for it in items:
        for lvl, msg in it.problems:
            if lvl == "error":
                add(msg)
    return out


def freeze_blockers(panel: Any) -> list[str]:
    """Why a panel's gates can't be frozen yet: gates (or config values) that rest on figure
    values no person has checked, or on references with no source."""
    return _blockers(panel, config=None, all_references=False)


def wiring_configs(panel: Any) -> list[str]:
    """Config names the panel declares as wiring checks (``run.wiring_only``): their verdicts mean nothing."""
    raw = (panel.cfg.get("run") or {}).get("wiring_only") or []
    return [str(x) for x in (raw if isinstance(raw, list) else [raw])]


def _has_key(config: dict[str, Any], dotted: str) -> bool:
    if dotted in config:  # a flat key, e.g. from `--set a.b=…`
        return True
    cur: Any = config
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


def run_blockers(panel: Any, config: dict[str, Any] | None = None, *, unchecked: bool = True) -> list[str]:
    """Why ``pawtrace run`` refuses this panel: a gate, reference or config value rests on a figure
    value no person has checked, or a reference doesn't say where its numbers came from.

    Text-sourced values pass. A config value in ``run.sources`` counts only when ``config`` has it.
    ``unchecked=False``: what's left once the wait for a person's check is set aside.
    """
    return _blockers(panel, config=config, all_references=True, ok=OK_STATES if unchecked else (*OK_STATES, "pending"))


def waiting_figures(panel: Any, config: dict[str, Any] | None = None) -> list[str]:
    """The figure values ``pawtrace run`` refuses this panel for because no person has checked them, by
    name (``gate g``, ``ref.x``, ``config value k``). A reference with no source isn't one: nothing says
    it came from a figure, and no check of a plot settles it."""
    label = {"gate": "gate {}", "reference": "ref.{}", "config": "config value {}"}
    return [label[it.kind].format(it.name) for it in panel_items(panel)
            if it.state == "pending" and (it.kind != "config" or config is None or _has_key(config, it.name))]


# -- the queue ---------------------------------------------------------------------


def collect(project: Project, papers: list[str] | None = None) -> tuple[list[Item], list[dict[str, str]]]:
    """Every item in ``papers`` (default all), plus panels that failed to load."""
    from .panel import Panel  # noqa: PLC0415 - panel imports this module lazily too

    items: list[Item] = []
    errors: list[dict[str, str]] = []
    for p in papers or project.papers():
        for pid in project.panel_ids(p):
            try:
                items += panel_items(Panel.load(project, pid))
            except Exception as exc:  # noqa: BLE001 - reported, the rest of the queue still shows
                errors.append({"panel": pid, "error": str(exc)})
    return items, errors


def group_gates(items: list[Item]) -> list[Item]:
    """Fold pending gates into the entry a person works through.

    A gate whose ``source.reference`` is a reference waiting for review joins that
    reference's entry (reviewing it settles the gate too); other pending gates of one panel
    that read the same figure into the same file become one entry.
    """
    refs = {(it.panel, it.name): it for it in items if it.kind == "reference" and it.state == "pending"}
    out: list[Item] = []
    seen: dict[tuple[str, str, Any], Item] = {}
    files: dict[tuple[str, str], Item] = {}
    for it in items:
        if it.kind == "reference" and it.state == "pending" and it.path:
            # One review session covers every reference that reads the same file.
            first = files.get((it.panel, it.path))
            if first is not None:
                first.also.append(it.name)
                first.gates += [g for g in it.gates if g not in first.gates]
                refs[(it.panel, it.name)] = first
                continue
            files[(it.panel, it.path)] = it
        if it.kind not in ("gate", "config") or it.state != "pending":
            out.append(it)
            continue
        ref = refs.get(it.on) if it.on else None
        if ref is not None:
            label = it.name if it.kind == "gate" else f"config {it.name}"
            label = label if it.panel == ref.panel else f"{it.panel}:{label}"
            if label not in ref.gates:
                ref.gates.append(label)
            continue
        key = (it.panel, it.kind, it.on or it.path)
        if key in seen:
            first = seen[key]
            first.gates.append(it.name)
            first.name = ", ".join(first.gates)
            continue
        it.gates = [it.name]
        seen[key] = it
        out.append(it)
    return out


def format_queue(items: list[Item], *, root: Path, by: str | None = None, open_cmd: str | None = None,
                 show_all: bool = False, compare: list[dict[str, Any]] | None = None) -> str:
    pending = [it for it in items if it.state == "pending"]
    unknown = [it for it in items if it.state == "unknown"]
    lines: list[str] = []
    if pending:
        lines.append(f"{len(pending)} figure value(s) waiting for a person's check (run the commands from {root},")
        lines.append("or `pawtrace review --start N` to open entry N with a step list):")
        for n, it in enumerate(pending, start=1):
            what = {"reference": "reference", "config": "config value"}.get(it.kind) or ("gate" if len(it.gates) == 1 else "gates")
            lines.append("")
            name = ", ".join([it.name, *it.also])
            what = "references" if it.also else what
            lines.append(f"  [{n}] {it.panel} · {what} {name}" + (f" — {it.figure}" if it.figure else "") + f" ({it.made})")
            lines.append(f"    {it.detail}")
            if it.kind == "reference" and it.gates:
                lines.append(f"    gates using it: {', '.join(it.gates)}")
            if it.also:
                lines.append(f"    one review covers {', '.join([it.name, *it.also])} (they read the same file)")
            if it.kind in ("gate", "config") and not it.on:
                lines.append("    trace the figure these thresholds were read from; after saving, the page compares each")
                lines.append("    threshold with your trace and you keep it or accept a new one")
            if it.ai_never:
                lines.append("    this paper's ai_tools rule is never: a person digitizes it, agents don't open it")
            if it.needs_image:
                lines.append(f"    no figure: in the panel and no source.image — replace {IMAGE} with the image path")
            lines.append(f"    $ {it.command(by=by, open_cmd=open_cmd)}")
    else:
        lines.append("nothing waiting for review")
    if compare:
        lines.append("")
        lines.append(f"{len(compare)} traced figure(s) whose thresholds still wait for a look against the trace:")
        for n, c in enumerate(compare, start=len(pending) + 1):
            lines.append(f"  [{n}] {c['panel']} — {c['figure']}: {', '.join(c['gates'])} ({c['path']})")
    if unknown:
        lines.append("")
        lines.append(f"{len(unknown)} value(s) don't say where they came from (an agent can mark them; `pawtrace lint` lists them):")
        lines += [f"  {it.panel} · {it.kind} {it.name}" for it in unknown]
    if show_all:
        done = [it for it in items if it.state in OK_STATES]
        if done:
            lines.append("")
            lines.append("done:")
            lines += [f"  {it.panel} · {it.kind} {it.name}: {it.state} — {it.detail}" for it in done]
    return "\n".join(lines)


def render_markdown(items: list[Item], *, by: str | None = None, open_cmd: str | None = None) -> str:
    """REVIEW.md: the queue as a generated page (never hand-edited)."""
    pending = [it for it in items if it.state == "pending"]
    unknown = [it for it in items if it.state == "unknown"]
    done = [it for it in items if it.state in OK_STATES and it.state != "text"]
    out = ["# Figure values waiting for review", "",
           "Generated by `pawtrace review --write`; don't edit it by hand. Every value read off a figure by an agent",
           "counts only after a person checks it over the figure. Run the commands from the project folder.", ""]
    if not pending:
        out.append("Nothing is waiting.")
    for it in pending:
        title = f"{it.panel} · {it.kind} {', '.join([it.name, *it.also])}" + (f" — {it.figure}" if it.figure else "")
        out += [f"## {title}", "", f"- made: {it.made}; {it.detail}"]
        if it.kind == "reference" and it.gates:
            out.append(f"- gates using it: {', '.join(it.gates)}")
        if it.ai_never:
            out.append("- this paper's ai_tools rule is never: a person digitizes it")
        out += ["", "```bash", it.command(by=by, open_cmd=open_cmd) or "", "```", ""]
    if unknown:
        out += ["", "## No source yet", ""] + [f"- {it.panel} · {it.kind} {it.name}" for it in unknown]
    if done:
        out += ["", "## Checked by a person", ""] + [f"- {it.panel} · {it.kind} {it.name}: {it.detail}" for it in done]
    return "\n".join(out).rstrip() + "\n"
