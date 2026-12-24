"""``pawtrace serve``: the local JSON API for one project or several, until Ctrl+C or ``POST /api/quit``.

``pawtrace serve projA ours=~/notes projB`` serves a workspace: every project and notes-only folder
(``NAME=DIR``: shown as NAME) side by side in one tree, in that order, from one server with one token. Each project's views are under ``/p/<name>/`` (the first's also at ``/``).
``--notes DIR`` goes to the project whose folder holds DIR (with one project, always to it);
``--notes NAME=DIR`` names the project (its ``name:`` in ``pawtrace.yaml``).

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
    sidebar_button: auto              # the app's show/hide sidebar button: auto (shown), always or never
    new_tab_button: auto              # the + in each tab bar: auto (only where there's no keyboard), always or never
    jobs: [myrunner, status, --json]  # a job runner's JSON for "running now": a command, or a file's path (pawtrace/jobs.py)
    jobs_id: MYRUNNER_JOB             # the environment variable a runner's job finds its own id in
    jobs_progress: MYRUNNER_PROGRESS  # and the one that names the file it may write its progress to
    frame_ancestors: ["http://127.0.0.1:8795"]   # apps allowed to frame the digitize page
    projects:
      my-project:                     # the project's name: in pawtrace.yaml
        notes: [~/notes/my-project]
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any

import yaml

from ..localweb import announce, stop_on_sigterm
from ..project import CONFIG_NAME, Project
from .notes import NotesError
from .files import Space
from .server import UiConfig, UiServer, UiState, folder_space

SETTINGS_EXAMPLE = """\
# pawtrace's settings on this machine (ui.yaml). Uncomment what you need; restart pawtrace serve.
# edit_cmd: "myeditor {path}"      # open a note in an editor; {path} is the file's absolute path
# theme: ~/.config/some/theme.json  # a theme file (docs/api.md § Theme file)
# by: "Your Name"                   # recorded on digitizations started from the app
# read_only: false                  # true: no file writes
# write_checkout: false             # true: let the app write inside checkouts
# branches: false                   # true: with a tree: map in pawtrace.yaml, also show the other checkouts
# hide: ["__init__.py"]             # file/folder name globs the file tree skips
# sidebar_button: auto              # the show/hide sidebar button: auto (shown), always or never
# new_tab_button: auto              # the + in each tab bar: auto (only without a keyboard), always or never
# jobs: [myrunner, status, --json]  # a job runner's JSON for "running now": a command, or a file's path
# jobs_id: MYRUNNER_JOB             # the environment variable its jobs find their own id in
# jobs_progress: MYRUNNER_PROGRESS  # and the one that names the file they may write their progress to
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


FOLDER_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)=(.+)$")


def _entries(args: Any) -> list[Project | tuple[str, Path]]:
    """The workspace in the order given: ``NAME=DIR`` is a notes-only folder shown as NAME; anything
    else must be a project (a folder in or under a ``pawtrace.yaml``), so a project whose config is
    missing stops serve instead of showing up as plain notes. At least one project; none given = the
    nearest upward."""
    given = args.project if isinstance(args.project, list) else [args.project] if args.project else []
    out: list[Project | tuple[str, Path]] = []
    for g in given:
        m = FOLDER_RE.match(g)
        if m and not Path(g).expanduser().exists():
            d = Path(m.group(2)).expanduser()
            if not d.is_dir():
                raise NotesError(f"{g}: not a folder: {d}")
            out.append((m.group(1), d))
        else:
            out.append(Project.find(g))
    if not given:
        out.append(Project.find())
    if not any(isinstance(e, Project) for e in out):
        raise NotesError(f"no project among {', '.join(given)}: give at least one folder with a {CONFIG_NAME}")
    seen: dict[Path, str] = {}
    for e in out:
        where = e.root if isinstance(e, Project) else e[1]
        root = where.resolve()
        if root in seen:
            raise NotesError(f"{where} is given twice (as {seen[root]})")
        seen[root] = str(where)
    return out


def _projects(args: Any) -> list[Project]:
    return [e for e in _entries(args) if isinstance(e, Project)]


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
    return [e for e in build_entries(args) if isinstance(e, UiConfig)]


def build_entries(args: Any) -> list[UiConfig | tuple[str, Path]]:
    """The workspace in order: a :class:`UiConfig` per project, (name, folder) per notes-only folder."""
    entries = _entries(args)
    projs = [e for e in entries if isinstance(e, Project)]
    notes = _notes_for(projs, list(args.notes or []))
    out: list[UiConfig | tuple[str, Path]] = []
    for e in entries:
        out.append(build_config(args, e, notes.get(projs.index(e))) if isinstance(e, Project) else e)
    return out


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
        jobs=user.get("jobs"),  # the machine's own say, never a project's: it can be a command
        docs=True,
        branches=bool(per.get("branches") or user.get("branches")),
        hide=_globs(per.get("hide") if per.get("hide") is not None else user.get("hide")),
    )


def run(args: Any, emit) -> int:
    from .theme import resolve

    built = build_entries(args)
    read_only = next(c for c in built if isinstance(c, UiConfig)).read_only
    states: list[UiState] = []
    entries: list[UiState | Space] = []
    for e in built:
        if isinstance(e, UiConfig):
            e.theme = resolve(e.theme)
            states.append(UiState(e, share_with=states[0] if states else None))
            entries.append(states[-1])
        else:
            entries.append(folder_space(e[1], read_only, name=e[0]))
    server = UiServer(entries, port=args.port or 0)
    url = server.url
    announce("pawtrace serve", url, url_file=args.url_file)
    for e in entries:
        if isinstance(e, UiState):
            print(f"  project {e.project_name} (views at {e.base or ''}/api/) · {e.root} · {len(e.checkouts)} checkout(s) · {len(e.roots)} notes folder(s)",
                  file=sys.stderr, flush=True)
        else:
            print(f"  notes folder {e.label} · {e.root}{'' if e.writable else ' (read-only)'}", file=sys.stderr, flush=True)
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
