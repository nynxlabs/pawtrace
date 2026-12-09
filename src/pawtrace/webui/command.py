"""``pawtrace serve``: the local JSON API for one project or several, until Ctrl+C or ``POST /api/quit``.

``pawtrace serve projA projB`` serves each project under ``/p/<name>/`` (the first also at ``/``),
in one server with one token. ``--notes DIR`` goes to the project whose folder holds DIR (with one
project, always to it); ``--notes NAME=DIR`` names the project (its ``name:`` in ``pawtrace.yaml``).

Machine-specific settings (notes folders outside the repo, how to open a note in an
editor, the theme file) come from the command line or the user config
``$XDG_CONFIG_HOME/pawtrace/ui.yaml``, never from the project. The front end shows that file
as ``pawtrace/settings.yaml`` (offering :data:`SETTINGS_EXAMPLE` until it exists)::

    edit_cmd: "myeditor {path}"      # POST /api/files/open; {path} is the file's absolute path
    theme: ~/.config/some/theme.json  # a theme file (docs/api.md § Theme file)
    by: "Your Name"                   # recorded on digitizations started through the API
    read_only: false                  # true: no file writes; write_checkout: true lets the API write in checkouts
    branches: false                   # true: with a tree: map in pawtrace.yaml, also show the other checkouts
    hide: ["__init__.py"]             # file/folder name globs the file tree and find skip (still open by path)
    frame_ancestors: ["http://127.0.0.1:8795"]   # apps allowed to frame the digitize page
    projects:
      my-project:                     # the project's name: in pawtrace.yaml
        notes: [~/notes/my-project]
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import yaml

from ..localweb import announce, stop_on_sigterm
from ..project import Project
from .notes import NotesError
from .server import UiConfig, UiServer, UiState

SETTINGS_EXAMPLE = """\
# pawtrace's settings on this machine (ui.yaml). Uncomment what you need; restart pawtrace serve.
# edit_cmd: "myeditor {path}"      # open a note in an editor; {path} is the file's absolute path
# theme: ~/.config/some/theme.json  # a theme file (docs/api.md § Theme file)
# by: "Your Name"                   # recorded on digitizations started from the app
# read_only: false                  # true: no file writes
# write_checkout: false             # true: let the app write inside checkouts
# branches: false                   # true: with a tree: map in pawtrace.yaml, also show the other checkouts
# hide: ["__init__.py"]             # file/folder name globs the file tree skips
# projects:
#   my-project:                     # the project's name: in pawtrace.yaml
#     notes: [~/notes/my-project]
"""


def user_config_path() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "pawtrace" / "ui.yaml"


def load_user_config(path: Path | None = None) -> dict[str, Any]:
    p = path or user_config_path()
    if not p.is_file():
        return {}
    try:
        cfg = yaml.safe_load(p.read_text()) or {}
    except (OSError, yaml.YAMLError) as exc:
        print(f"pawtrace serve: ignoring {p}: {exc}", file=sys.stderr)
        return {}
    return cfg if isinstance(cfg, dict) else {}


def _globs(v: Any) -> list[str]:
    """``hide:`` as a list of name globs; one string counts as one glob."""
    if isinstance(v, str):
        v = [v]
    return [str(x).strip() for x in v if str(x).strip()] if isinstance(v, list) else []


def _projects(args: Any) -> list[Project]:
    given = args.project if isinstance(args.project, list) else [args.project] if args.project else []
    projs = [Project.find(p) for p in given] if given else [Project.find()]
    seen: dict[Path, str] = {}
    for proj in projs:
        root = proj.root.resolve()
        if root in seen:
            raise NotesError(f"{proj.root} is given twice (as {seen[root]})")
        seen[root] = str(proj.root)
    return projs


def _notes_for(projs: list[Project], given: list[str]) -> dict[int, list[str]]:
    """Each ``--notes`` value by project index: ``NAME=DIR`` names the project; a plain DIR goes to the
    project whose folder holds it, or with one project, to that one."""
    out: dict[int, list[str]] = {}
    names = {p.name: i for i, p in enumerate(projs)}
    for raw in given:
        name, eq, rest = raw.partition("=")
        if eq and name in names:
            out.setdefault(names[name], []).append(rest)
            continue
        if len(projs) == 1:
            out.setdefault(0, []).append(raw)
            continue
        d = Path(raw).expanduser().resolve()
        hits = [i for i, p in enumerate(projs) if d == p.root.resolve() or p.root.resolve() in d.parents]
        if len(hits) != 1:
            raise NotesError(f"--notes {raw}: say which project it's for, as NAME=DIR "
                             f"(one of {', '.join(sorted(names))}); a plain DIR must sit inside exactly one project's folder")
        out.setdefault(hits[0], []).append(raw)
    return out


def build_configs(args: Any) -> list[UiConfig]:
    """One :class:`UiConfig` per project given (the nearest project upward when none is)."""
    projs = _projects(args)
    notes = _notes_for(projs, list(args.notes or []))
    return [build_config(args, proj, notes.get(i)) for i, proj in enumerate(projs)]


def build_config(args: Any, proj: Project | None = None, notes_given: list[str] | None = None) -> UiConfig:
    if proj is None:
        proj = _projects(args)[0]
        notes_given = list(args.notes or [])
    config_path = Path(args.config).expanduser() if getattr(args, "config", None) else user_config_path()
    user = load_user_config(config_path)
    per = ((user.get("projects") or {}).get(proj.name) or {}) if isinstance(user.get("projects"), dict) else {}
    notes = list(notes_given or []) or list(per.get("notes") or [])
    return UiConfig(
        project=proj.root,
        notes=notes,
        edit_cmd=args.edit_cmd or per.get("edit_cmd") or user.get("edit_cmd"),
        theme=args.theme or per.get("theme") or user.get("theme"),
        by=args.by or per.get("by") or user.get("by"),
        frame_ancestors=list(getattr(args, "frame_ancestor", None) or per.get("frame_ancestors") or user.get("frame_ancestors") or []),
        read_only=bool(args.read_only or per.get("read_only") or user.get("read_only")),
        write_checkout=bool(args.write_checkout or per.get("write_checkout") or user.get("write_checkout")),
        frontend=getattr(args, "frontend", None) or per.get("frontend") or user.get("frontend"),
        settings=config_path,
        docs=True,
        branches=bool(per.get("branches") or user.get("branches")),
        hide=_globs(per.get("hide") if per.get("hide") is not None else user.get("hide")),
    )


def run(args: Any, emit) -> int:
    from .theme import resolve

    states: list[UiState] = []
    for cfg in build_configs(args):
        cfg.theme = resolve(cfg.theme)
        states.append(UiState(cfg, share_with=states[0] if states else None))
    server = UiServer(states, port=args.port or 0)
    url = server.url
    announce("pawtrace serve", url, url_file=args.url_file)
    for st in states:
        at = f"at {st.base}/" if st.base else "at /"
        print(f"  project {st.project_name} {at} · {st.root} · {len(st.checkouts)} checkout(s) · {len(st.roots)} notes folder(s)",
              file=sys.stderr, flush=True)
    print("  Ctrl+C or POST /api/quit to stop", file=sys.stderr, flush=True)
    stop_on_sigterm()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    emit({"stopped": True}, "pawtrace serve stopped")
    return 0
