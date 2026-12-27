"""The local server behind ``pawtrace serve``: the backend a front end talks to.

Stdlib only, loopback only, the same guards as ``pawtrace digitize``
(:mod:`pawtrace.localweb`): a loopback ``Host`` and the session token on every request,
JSON-only POSTs. It serves two kinds of things (``docs/api.md``):

- **pawtrace views**: overview, paper, notes and forms, figures and provenance, built from
  the project's plain files on each request (:mod:`pawtrace.webui.data`);
- **a host interface** for a front end's adapter: spaces (checkouts, notes folders),
  list / stat / read / write files with compare-and-swap, open a file in the person's
  editor, and a small state store for tabs and preferences.

It writes only when asked: a file through the host interface (where the space allows it),
an overlay PNG (``pawtrace overlay``), or a digitization (``pawtrace digitize``, mounted
under ``/dz/<id>/``). No model calls, no uploads, nothing leaves the machine.

One server can serve several projects and notes-only folders (``pawtrace serve projA notes projB``),
a workspace: each project has its own :class:`UiState`, its views under ``/p/<slug>/api/…``, and
the first one's also without a prefix, so a one-project client never sees the difference. With
more than one entry, the file routes at the root (``/api/tree``, ``/api/file``, ``/api/events``,
``/api/find``) serve every entry side by side in one tree (:class:`fileapi.WorkspaceTree`), so one
front end window at ``/`` shows them all. The opaque ``/f/`` file keys, the digitize sessions under
``/dz/`` and the plotting lock are shared by every project's state, so those URLs need no prefix.
"""
from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import queue
import re
import secrets
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass, field
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlencode, urlparse

from .. import __version__
from .. import board as bd
from .. import jobs as jb
from .. import tasks as tk
from .. import versions as vs
from ..localweb import TOKEN_HEADER, BadRequest, GuardedHandler, new_token
from ..project import CONFIG_NAME, Project, ProjectError, git_top
from . import data as dv
from . import notes as nts
from . import fileapi as fa
from .applink import AppLink, open_command
from .files import WRITE_MAX, FilesError, Space, mime_of, parse_space, sha256_bytes
from .state import StateError, StateStore
from .theme import Theme

ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]+$")
PROJECT_RE = re.compile(r"^/p/([^/]+)(/.*)?$")  # /p/<slug>/…: one of several projects
FILE_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
# Data routes need the token; every other path is the front end's static files.
DATA_PREFIXES = ("/api/", "/api", "/f/", "/dz/")
# The front end at /: static files from a folder (the built web/ app, the bundled placeholder, or
# --frontend). They hold no project data, so they load without the token; every API call needs it.
APP_CSP = ("default-src 'none'; script-src 'self' 'wasm-unsafe-eval'; worker-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
           "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; frame-src 'self'; "
           "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
APP_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
             ".css": "text/css; charset=utf-8", ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png",
             ".ico": "image/x-icon", ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf", ".wasm": "application/wasm",
             ".map": "application/json", ".txt": "text/plain; charset=utf-8"}


def default_frontend() -> Path:
    """The committed build of ``web/`` (``app/``) when it's there, else the bundled placeholder."""
    built = Path(__file__).with_name("app")
    return built if (built / "index.html").is_file() else Path(__file__).with_name("frontend")
FILE_TYPES = {**nts.IMAGE_EXT, ".pdf": "application/pdf"}
# How long a project's layout (its git checkouts, the folders the tree serves) is reused before it's rebuilt
# in the background. A changed pawtrace.yaml rebuilds it at once; a new worktree shows up within this.
LAYOUT_TTL_S = 10.0
# GET views that read the whole project (seconds on a big one): identical requests in flight share one computation.
SHARED_VIEWS = frozenset({"/api/home", "/api/overview", "/api/versions", "/api/paper", "/api/figures", "/api/review", "/api/notes", "/api/settings"})


def slugify_entry(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(name)).strip("-.") or "folder"


def tree_entries(proj: Project) -> list[tuple[str, Path]]:
    """The project's ``tree:`` map as (name, folder; a list of folders = the first usable one), skipping folders that are missing or that
    leave the repo the project sits in (its own repo, or the one around it when it has its own),
    or the code checkout that links to it (see ``_linking_repo``)."""
    raw = proj.cfg.get("tree")
    if not isinstance(raw, dict):
        return []
    root = proj.root.resolve()
    bound = git_top(root)  # None outside git, or when the repo around it ignores the project
    if bound == root:  # the project is its own repo, nested in another: allow that one
        bound = _repo_top(root.parent) or root
    bound = bound or root
    out = []
    for name, rel in raw.items():
        # a folder, or a list of them: the first that's there and in bounds (one config for a project
        # that sits in its checkout in some worktrees and is linked in from elsewhere in another)
        rels = [rel] if isinstance(rel, str) else rel if isinstance(rel, list) else []
        if not str(name).strip():
            continue
        for r in rels:
            if not isinstance(r, str):
                continue
            p = (root / os.path.expanduser(r)).resolve()
            if (p == bound or bound in p.parents or _linking_repo(p, root)) and p.is_dir():
                out.append((str(name), p))
                break
    return out


def _linking_repo(p: Path, root: Path) -> bool:
    """Whether ``p`` lies in a git work tree whose top folder holds a symlink to the project root:
    a code checkout that keeps its project elsewhere (a notes folder, say) and links it in as
    ``.pawtrace``. Seen from the project, that checkout is outside every repo the project sits in,
    but the link shows the two belong together, so its folders may be in the tree."""
    top = _repo_top(p) if p.is_dir() else None
    if top is None or top == root:
        return False
    # the folder must be part of that checkout: a repo that ignores it (a home folder kept in git
    # with ``/*`` ignored, say) doesn't vouch for it, whatever links sit at its top
    try:
        r = subprocess.run(["git", "-C", str(top), "check-ignore", "-q", "--", str(p)], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return False
    if r.returncode != 1:  # 0 = ignored; anything else = git couldn't say
        return False
    try:
        return any(e.is_symlink() and e.resolve() == root for e in top.iterdir())
    except OSError:
        return False


@functools.lru_cache(maxsize=64)
def _repo_top(d: Path) -> Path | None:
    try:
        r = subprocess.run(["git", "-C", str(d), "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return Path(r.stdout.strip()).resolve() if r.returncode == 0 and r.stdout.strip() else None


@dataclass
class Layout:
    """A project's checkouts and the folders its file tree serves, built from git and the checkouts'
    pawtrace.yaml files (dozens of git calls on a project with many worktrees), kept between requests."""
    checkouts: list[dict[str, Any]]
    spaces: list[Space]
    configs: tuple[Any, ...]  # each checkout's pawtrace.yaml (path, mtime_ns, size, inode): a change rebuilds at once
    at: float  # monotonic time it was built
    trees: dict[tuple[bool, tuple[str, ...]], fa.Tree] = field(default_factory=dict)  # (own, hide) -> tree


def _config_stamps(checkouts: list[dict[str, Any]]) -> tuple[Any, ...]:
    out = []
    for c in checkouts:
        try:
            st = (Path(c["path"]) / CONFIG_NAME).stat()
            out.append((c["path"], st.st_mtime_ns, st.st_size, st.st_ino))
        except OSError:
            out.append((c["path"], None))
    return tuple(out)


class SingleFlight:
    """Identical requests in flight share one computation: the first runs it, the rest wait for its result.
    A page that reloads while a slow view is still being built joins that build instead of starting another."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.calls: dict[Any, dict[str, Any]] = {}

    def run(self, key: Any, fn: Callable[[], Any]) -> Any:
        with self.lock:
            call = self.calls.get(key)
            leader = call is None
            if leader:
                call = self.calls[key] = {"done": threading.Event()}
        if leader:
            try:
                call["result"] = fn()
            except BaseException as exc:  # every waiter sees the same error
                call["error"] = exc
            finally:
                with self.lock:
                    self.calls.pop(key, None)
                call["done"].set()
        else:
            call["done"].wait()
        if "error" in call:
            raise call["error"]
        return call["result"]


@dataclass
class UiConfig:
    project: Path
    notes: list[str] = field(default_factory=list)
    edit_cmd: str | None = None
    frame_ancestors: list[str] = field(default_factory=list)
    theme: str | None = None
    by: str | None = None
    read_only: bool = False  # notes folders read-only too
    write_checkout: bool = False  # let the host interface write inside checkouts
    state_dir: Path | None = None  # default $XDG_STATE_HOME/pawtrace/ui
    frontend: Path | None = None  # folder served at / (default: the committed web/ build, else the placeholder)
    settings: Path | None = None  # the user config file, shown as pawtrace/settings.yaml (None: not shown)
    jobs: Any = None  # where a job runner's JSON comes from (the user config's jobs:); None: no runner
    docs: bool = False  # pawtrace's own docs (README, docs/, playbooks/) in the pawtrace/ folder
    branches: bool = False  # with a tree: map, also show the project's other checkouts
    hide: list[str] = field(default_factory=list)  # name globs the file tree and find skip, e.g. __init__.py


class UiState:
    """What one ``pawtrace serve`` session knows about one project: its checkouts, notes folders,
    open digitize sessions. ``share_with``: another project's state in the same server, whose file
    keys, digitize sessions and plotting lock this one uses too."""

    def __init__(self, cfg: UiConfig, *, popen: Callable[..., Any] | None = None, share_with: "UiState | None" = None):
        self.cfg = cfg
        self.root = Project.find(cfg.project).root
        self.roots = nts.make_roots(cfg.notes)
        self.theme = Theme(cfg.theme)
        self.clock = time.monotonic
        self._layout: Layout | None = None
        self._layout_lock = threading.Lock()
        self._rebuild_lock = threading.Lock()
        self._refreshing = False
        self.jobs = share_with.jobs if share_with else jb.Source(jb.source_of(cfg.jobs))  # one runner, whichever projects
        if share_with is None:
            self.files = dv.Files()
            self.digitize: dict[str, Any] = {}  # id -> digitize Session (every project's)
            self.dz_locks: dict[str, threading.Lock] = {}  # id -> that session's save lock
            self.lock = threading.Lock()  # digitize sessions + overlay (matplotlib isn't thread-safe)
        else:
            self.files, self.digitize, self.dz_locks, self.lock = share_with.files, share_with.digitize, share_with.dz_locks, share_with.lock
        self.dz_mine: set[str] = set()  # the digitize sessions started for this project
        # set by UiServer: this project's prefix ("" for the first) and every project it serves
        self.slug = ""
        self.base = ""
        self.projects: list[dict[str, Any]] = []
        self.entries: list[dict[str, Any]] = []  # the workspace, in order (projects and notes-only folders)
        self.peers: list[UiState] = [self]  # every project's state in the server, this one included
        self.popen = popen or subprocess.Popen
        bad = [o for o in cfg.frame_ancestors if not ORIGIN_RE.match(o)]
        if bad:
            raise nts.NotesError(f"--frame-ancestor takes origins like http://127.0.0.1:8795, not {bad[0]!r}")
        self.ancestors = tuple(o.rstrip("/") for o in cfg.frame_ancestors)
        self.frontend = Path(cfg.frontend).expanduser() if cfg.frontend else default_frontend()
        if not (self.frontend / "index.html").is_file():
            raise nts.NotesError(f"--frontend: no index.html in {self.frontend}")
        self.state = StateStore.for_project(Project.load(self.root / CONFIG_NAME).name, cfg.state_dir)
        self.project_name = Project.load(self.root / CONFIG_NAME).name
        self.title = Project.load(self.root / CONFIG_NAME).title
        self.settings = None
        if cfg.settings:
            sp = Path(cfg.settings).expanduser()
            # the folder is the space and the label names the one file the tree serves from it
            self.settings = Space("settings", "settings", sp.parent, sp.name, not cfg.read_only)
        self.docs, source = fa.pawtrace_docs() if cfg.docs else ({}, False)
        self.docs_writable = source and not cfg.read_only
        self.layout()
        self.hub = fa.Hub(self.tree, lambda: fa.theme_rev(self.theme.path), lambda: fa.theme_snapshot(self.theme.path),
                          self.stamp)

    def stamp(self) -> str:
        """Changes when an overview of this project would."""
        return bd.stamp(Project.load(self.root / CONFIG_NAME))

    # -- layout: checkouts, spaces and trees, kept between requests ---------------------------
    def layout(self) -> Layout:
        """The current :class:`Layout`. Built on first use and again at once when a checkout's
        pawtrace.yaml changes; past ``LAYOUT_TTL_S`` (git's answers may be stale: a new worktree, a
        folder that appeared) the old one is served while a background thread rebuilds it, so no
        request waits on git."""
        with self._layout_lock:
            lay = self._layout
        if lay is None or _config_stamps(lay.checkouts) != lay.configs:
            with self._rebuild_lock:  # requests that see the change together share one rebuild
                with self._layout_lock:
                    lay = self._layout
                if lay is None or _config_stamps(lay.checkouts) != lay.configs:
                    lay = self._store(self._build_layout())
            return lay
        if self.clock() - lay.at > LAYOUT_TTL_S:
            self._refresh_in_background()
        return lay

    def _build_layout(self) -> Layout:
        at = self.clock()
        checkouts = dv.checkouts(self.root)
        configs = _config_stamps(checkouts)  # before reading them: an edit during the build shows as a change next time
        return Layout(checkouts, self._build_spaces(checkouts), configs, at)

    def _store(self, lay: Layout) -> Layout:
        with self._layout_lock:
            if self._layout is None or self._layout.at <= lay.at:  # never replace a newer build
                self._layout = lay
            return self._layout

    def _refresh_in_background(self) -> None:
        with self._layout_lock:
            if self._refreshing:
                return
            self._refreshing = True

        def run() -> None:
            try:
                self._store(self._build_layout())
            except Exception:  # noqa: BLE001 - keep serving the old layout; the next request tries again
                pass
            finally:
                with self._layout_lock:
                    self._refreshing = False

        threading.Thread(target=run, daemon=True, name="pawtrace-layout").start()

    @property
    def checkouts(self) -> list[dict[str, Any]]:
        """The project's checkouts (:func:`data.checkouts`), from the current layout."""
        return self.layout().checkouts

    def tree(self, own: bool = True) -> fa.Tree:
        """The project's file tree; ``own=False`` leaves out pawtrace's own folder (a workspace shows that once).
        Built once per layout and ``hide`` setting."""
        return self._tree_of(self.layout(), own)

    def _tree_of(self, lay: Layout, own: bool) -> fa.Tree:
        key = (own, tuple(self.cfg.hide))
        t = lay.trees.get(key)
        if t is None:
            t = lay.trees[key] = fa.Tree(lay.spaces, self.project_name, self.settings if own else None,
                                         self.docs if own else {}, self.docs_writable, self.cfg.hide)
        return t

    # -- spaces (host interface) -------------------------------------------------
    def spaces(self) -> list[Space]:
        """The folders the file API serves, in tree order (from the current :class:`Layout`)."""
        return list(self.layout().spaces)

    def _build_spaces(self, checkouts: list[dict[str, Any]]) -> list[Space]:
        """The folders the file API serves, in tree order.

        A project whose ``pawtrace.yaml`` has a ``tree:`` map shows those folders for the
        checkout ``serve`` was started in (``tree: {papers: papers, code: ../src}``, paths from
        the project folder), and other checkouts only when the user config sets
        ``branches: true``. Without a map, each notes folder and each checkout is one folder.
        A notes folder that is also a tree folder is listed once, as the tree folder."""
        mapped: list[Space] = []
        whole: list[Space] = []
        try:
            has_tree = bool(tree_entries(Project.load(self.root / CONFIG_NAME)))
        except ProjectError:
            has_tree = False
        for c in checkouts:
            try:
                proj = Project.load(Path(c["path"]) / CONFIG_NAME)
            except ProjectError:
                continue
            main = proj.root.resolve() == self.root.resolve()
            entries = tree_entries(proj) if main else []
            if entries:
                for name, path in entries:
                    inside = path == proj.root.resolve() or proj.root.resolve() in path.parents
                    writable = not self.cfg.read_only and (inside or self.cfg.write_checkout)
                    mapped.append(Space(f"co:{c['id']}:{slugify_entry(name)}", "checkout", path, name, writable, proj))
            elif main or self.cfg.branches or not has_tree:
                whole.append(Space(f"co:{c['id']}", "checkout", proj.root, c["label"],
                                   self.cfg.write_checkout and not self.cfg.read_only, proj))
        notes = []
        for r in self.roots:
            same = next((m.id for m in mapped if m.root == r.path.resolve()), None)
            notes.append(Space(f"notes:{r.id}", "notes", r.path, r.label, not self.cfg.read_only, alias=same))
        return mapped + notes + whole

    def space(self, sid: Any) -> Space:
        parse_space(sid)
        for sp in self.spaces():
            if sp.id == sid:
                return sp
        raise FilesError("unknown space", 404)

    def file_ref(self, path: Path | None, co: str | None = None) -> dict[str, str] | None:
        """``{space, path}`` for a file inside a checkout (``co``) or a notes folder, else None."""
        if path is None:
            return None
        rp = Path(path).resolve()
        for sp in self.spaces():
            if sp.kind == "checkout" and co is not None and sp.id.split(":")[1] != str(co):
                continue
            base = sp.root.resolve()
            if base in rp.parents:
                rel = rp.relative_to(base).as_posix()
                return {"space": sp.id, "path": rel, "tree": self.tree().path_of(sp.id, rel)}
        return None

    # -- lookups ---------------------------------------------------------------
    def project(self, co: str | None) -> Project:
        if co in (None, ""):
            co = "0"
        for c in self.checkouts:
            if c["id"] == co:
                try:
                    return Project.load(Path(c["path"]) / CONFIG_NAME)
                except ProjectError as exc:
                    raise BadRequest(str(exc), 404) from None
        raise BadRequest("unknown checkout", 404)

    def root_of(self, rid: Any) -> nts.Root:
        try:
            return self.roots[int(rid)]
        except (TypeError, ValueError, IndexError):
            raise BadRequest("unknown notes folder", 404) from None

    def note_path(self, rid: Any, rel: Any) -> Path:
        try:
            return self.root_of(rid).resolve(str(rel or ""))
        except nts.NotesError as exc:
            raise BadRequest(str(exc), 403) from None

    def writable(self, path: Path, project: Project) -> bool:
        """Digitize output must land in the checkout or a notes folder."""
        p = path.resolve()
        bases = [project.root.resolve(), *(r.path.resolve() for r in self.roots)]
        return any(p == b or b in p.parents for b in bases)

    def panel_writable(self, path: Path) -> bool:
        """Whether the compare step may write a panel YAML: in a notes folder, or a checkout with write_checkout."""
        if self.cfg.read_only:
            return False
        p = path.resolve()
        if any(p == r.path.resolve() or r.path.resolve() in p.parents for r in self.roots):
            return True
        return self.cfg.write_checkout

    def tasks_writable(self, project: Project) -> bool:
        """Whether the page may change tasks: unless read-only, where the file API may write the papers folder."""
        if self.cfg.read_only:
            return False
        p = project.papers_dir.resolve()
        bases = [sp.root.resolve() for sp in self.spaces() if sp.writable]
        return self.cfg.write_checkout or any(p == b or b in p.parents for b in bases)

    def task(self, body: dict[str, Any]) -> dict[str, Any]:
        """``POST /api/task``: add, take, release, finish, reopen or edit one, as this machine's ``by``."""
        proj = self.project(body.get("co"))
        if not self.tasks_writable(proj):
            raise BadRequest("this server is read-only for this project", 403)
        if not self.cfg.by:
            raise BadRequest("set your name in Settings first, so others see who it was", 409)
        action, paper = body.get("action"), str(body.get("paper") or "")
        words = {k: body[k] for k in ("text", "detail", "blocks", "waits_on", "link") if k in body}
        try:
            if action == "add":
                return tk.add(proj, paper, str(words.pop("text", "") or ""), by=self.cfg.by, known=lambda: bd.known_papers(proj), **words)
            if not isinstance(body.get("rev"), int):
                raise BadRequest("send the rev that was shown")
            return bd.edit(proj, paper, str(body.get("id") or ""), str(action), by=self.cfg.by, rev=body["rev"],
                           **(words if action == "edit" else {}))
        except tk.TaskError as exc:
            raise BadRequest(str(exc), 409) from None

    # -- views ------------------------------------------------------------------
    def meta(self) -> dict[str, Any]:
        """What a front end needs to start: from the kept layout, so it costs no git calls or file walks."""
        lay = self.layout()
        tree = self._tree_of(lay, True)
        return {
            "version": __version__,
            "project": self.project_name,
            "title": self.title,
            "checkouts": lay.checkouts,
            "notes": [{"id": r.id, "label": r.label, "path": str(r.path)} for r in self.roots],
            "can_edit": bool(self.cfg.edit_cmd),
            "spaces": [{**sp.to_json(), "tree": tree.slug_of.get(sp.id)} for sp in lay.spaces],
            "frame_ancestors": list(self.ancestors),
            "by": self.cfg.by,
            "slug": self.slug,
            "base": self.base,
            "projects": self.projects,
            "entries": self.entries,
        }

    def note(self, rid: Any, rel: Any) -> dict[str, Any]:
        p = self.note_path(rid, rel)
        if not p.is_file():
            raise BadRequest("not found", 404)
        try:
            text = nts.read_md(p)
        except nts.NotesError as exc:
            raise BadRequest(str(exc), 415) from None
        form = nts.parse_form(text)
        root = self.root_of(rid)
        # images the note links to, relative to its folder: hand out keys for the ones inside the root
        images = {}
        for ref in _image_refs(text):
            try:
                ip = root.resolve(str((Path(root.rel(p)).parent / ref).as_posix()))
            except nts.NotesError:
                continue
            if ip.is_file() and ip.suffix.lower() in nts.IMAGE_EXT:
                images[ref] = self.files.url(ip)
        return {"root": root.id, "rel": root.rel(p), "path": str(p),
                "file": {"space": f"notes:{root.id}", "path": root.rel(p), "tree": self.tree().path_of(f"notes:{root.id}", root.rel(p))},
                "title": nts.title_of(text, p.stem),
                "text": text, "images": images, **form}

    def open_file(self, body: dict[str, Any]) -> dict[str, Any]:
        """Open ``{space, path}`` in the person's editor: run ``--edit-cmd`` (argv, no shell)."""
        p = self.space(body.get("space")).resolve(str(body.get("path") or ""))
        if not p.is_file():
            raise FilesError("not a file", 400)
        if not self.cfg.edit_cmd:
            raise BadRequest("no --edit-cmd configured", 409)
        argv = [a.replace("{path}", str(p)) for a in shlex.split(self.cfg.edit_cmd)]
        try:
            self.popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise BadRequest(f"edit command failed: {exc}", 500) from None
        return {"ok": True, "path": str(p)}

    def overlay(self, co: Any, panel_id: Any) -> dict[str, Any]:
        from ..overlay import next_versioned, plot_panel
        from ..panel import Panel
        from ..shown import shown

        proj = self.project(co)
        panel = Panel.load(proj, str(panel_id))
        sel = shown(proj, panel.id, panel=panel)
        if not sel.runs and sel.other is None:
            raise BadRequest(f"no runs for {panel.id}" + (" but wiring checks or sensitivity readings" if sel.total and not sel.carried else ""), 409)
        label, data, report, why = sel.to_plot()
        out, _ = next_versioned(proj.images_dir / panel.paper / panel.id.split("/", 1)[1], "replication")
        with self.lock:
            try:
                info = plot_panel(panel, data, out, report=report)
            except RuntimeError as exc:
                raise BadRequest(str(exc), 409) from None
        return {"out": Path(info["out"]).name, "run": label, "url": self.files.url(Path(info["out"])),
                "file": self.file_ref(Path(info["out"]), str(co or "0")),
                "warnings": [*info.get("warnings", []), *([f"this run isn't the score: {why}"] if why else [])]}

    def start_digitize(self, body: dict[str, Any]) -> dict[str, Any]:
        from ..digitize.command import build_session
        from ..digitize.core import DigitizeError
        from ..panel import PanelError

        proj = self.project(body.get("co"))
        mode = body.get("mode") or "new"
        image = None
        if isinstance(body.get("image"), dict):
            image = str(self.note_path(body["image"].get("root"), body["image"].get("rel")))
        elif body.get("image"):
            raise BadRequest("image must be a figure from a notes folder", 400)
        out = body.get("out") or None
        if out:
            outp = Path(out).expanduser()
            outp = outp if outp.is_absolute() else proj.root / outp
            if not self.writable(outp, proj):
                raise BadRequest("the output file must be inside the checkout or a notes folder", 403)
            out = str(outp)
        args = argparse.Namespace(
            project=str(proj.root), image=image, out=out,
            review=(str(body.get("panel")), str(body.get("reference"))) if mode == "review" else None,
            panel=(body.get("panel") or None) if mode != "review" else None,
            reference=(body.get("reference") or None) if mode != "review" else None,
            figure=(str(body["figure"]) if body.get("figure") else None),
            paper=body.get("paper") or None, page=_int_or_none(body.get("page")), crop=body.get("crop") or None,
            dpi=_int_or_none(body.get("dpi")), by=body.get("by") or self.cfg.by, options=body.get("options") or None,
            force=bool(body.get("force")),
        )
        try:
            sess = build_session(args)
        except (DigitizeError, PanelError, ProjectError, FileNotFoundError, KeyError, ValueError) as exc:
            raise BadRequest(str(exc), 400) from None
        if not self.writable(sess.out, proj):
            raise BadRequest("the output file must be inside the checkout or a notes folder", 403)
        if sess.panel_id:
            sess.panel_writable = self.panel_writable(proj.panel_path(sess.panel_id))
        sid = new_token()[:12]
        with self.lock:
            self.digitize[sid] = sess
            self.dz_locks[sid] = threading.Lock()
            self.dz_mine.add(sid)
        return {"id": sid, "title": sess.title, "name": sess.name, "out": str(sess.out), "note": sess.note}

    def digitize_list(self) -> list[dict[str, Any]]:
        """This project's open digitize sessions (the dict holds every project's)."""
        with self.lock:
            self.dz_mine &= self.digitize.keys()
            return [{"id": k, "title": s.title, "name": s.name, "out": str(s.out), "mode": s.mode, "saves": len(s.saves), "unsaved": s.unsaved}
                    for k, s in self.digitize.items() if k in self.dz_mine]

    def digitize_names(self) -> list[dict[str, Any]]:
        """Every open digitize session, any project's: what a front end needs to title its tabs. ``key`` names the
        file the session writes, so the same trace opened again after a restart (a new ``id``) has the same one."""
        with self.lock:
            return [{"id": k, "name": s.name or s.title, "unsaved": s.unsaved,
                     "key": hashlib.sha256(str(s.out.resolve()).encode()).hexdigest()[:16]} for k, s in self.digitize.items()]


def _int_or_none(v: Any) -> int | None:
    if v in (None, ""):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        raise BadRequest(f"not a number: {v!r}") from None


def _image_refs(text: str) -> list[str]:
    import re

    refs = re.findall(r"!\[[^\]]*\]\(([^)\s]+)", text) + re.findall(r"!\[\[([^\]|]+)", text)
    return [r for r in dict.fromkeys(refs) if "://" not in r and not r.startswith("/")]


def folder_space(path: str | Path, read_only: bool = False, name: str | None = None) -> Space:
    """A notes-only folder for a workspace (``pawtrace serve projA ours=~/notes projB``): shown as one
    top folder called ``name`` (default: the folder's name), writable like a notes folder unless ``read_only``."""
    p = Path(path).expanduser()
    if not p.is_dir():
        raise nts.NotesError(f"not a folder: {p}")
    label = name or p.name
    return Space(f"folder:{fa.slugify(label)}", "notes", p, label, not read_only)


def _view(st: UiState, path: str, q: dict[str, str]) -> dict[str, Any]:
    """One of the ``SHARED_VIEWS``: built from the project's files, shared by identical requests in flight."""
    if path == "/api/home":
        co = q.get("co") or "0"
        proj = st.project(co)
        home = dv.home(proj)
        for p in home["papers"]:  # where the paper's folder is in the file tree (None: not shown)
            p["folder"] = (st.file_ref(proj.paper_dir(p["id"]), co) or {}).get("tree")
        return home
    if path == "/api/overview":
        proj = st.project(q.get("co") or "0")
        return {**bd.collect(proj, st.cfg.by), "can_write": st.tasks_writable(proj)}
    if path == "/api/versions":
        return vs.look(st.project(q.get("co") or "0"))
    if path == "/api/settings":
        from . import settings as us

        return us.view(st)
    if path == "/api/paper":
        co = q.get("co") or "0"
        view = dv.paper_view(st.project(co), q.get("id", ""), st.files)
        for pn in view["panels"]:
            pn["overlay_file"] = st.file_ref(Path(pn["overlay_path"]), co) if pn.get("overlay_path") else None
        return view
    if path == "/api/notes":
        notes = nts.list_notes(st.roots)
        tree = st.tree()
        for n in notes:
            n["file"] = {"space": f"notes:{n['root']}", "path": n["rel"], "tree": tree.path_of(f"notes:{n['root']}", n["rel"])}
        return {"notes": notes, "roots": [{"id": r.id, "label": r.label} for r in st.roots]}
    if path == "/api/figures":
        co = q.get("co") or "0"
        figs = dv.figures(st.project(co), st.roots, st.files, by=st.cfg.by)
        for r in figs["references"]:
            r["file"] = st.file_ref(Path(r["abspath"]), co) if r.get("abspath") else None
        tree = st.tree()
        for f in figs["figures"]:
            f["file"] = {"space": f"notes:{f['root']}", "path": f["rel"], "tree": tree.path_of(f"notes:{f['root']}", f["rel"])}
        for r in figs["readmes"]:
            r["file"] = {"space": f"notes:{r['root']}", "path": r["rel"], "tree": tree.path_of(f"notes:{r['root']}", r["rel"])}
        return {**figs, "sessions": st.digitize_list()}
    if path == "/api/review":
        rq = dv.review_queue(st.project(q.get("co") or "0"), by=st.cfg.by)
        rq.pop("states")
        return rq
    raise BadRequest("not found", 404)


class _Handler(GuardedHandler):
    server: "UiServer"
    st: UiState  # the project this request is for (_pick)
    prefix = ""  # its /p/<slug> prefix as the request named it ("" for none)

    def _tree(self) -> "fa.Tree | fa.WorkspaceTree":
        """The file routes' tree: the whole workspace at the root, one project's under its prefix."""
        return self.server.workspace_tree() if self.server.workspace and not self.prefix else self.st.tree()

    def _pick(self) -> bool:
        """Route ``/p/<slug>/…`` to that project's state, with ``self.path`` rewritten to what follows
        the prefix; any other path goes to the first project. False (and answered): no such project."""
        self.st, self.prefix = self.server.state, ""
        u = urlparse(self.path)
        m = PROJECT_RE.match(u.path)
        if not m:
            return True
        rest = (m.group(2) or "/") + (f"?{u.query}" if u.query else "")
        st = self.server.states.get(unquote(m.group(1)))
        if st is None:
            if urlparse(rest).path.startswith(DATA_PREFIXES):
                if self.allowed(self.get_token() if self.command in ("GET", "HEAD") else self.headers.get(TOKEN_HEADER)):
                    self.send_json({"error": "unknown project"}, 404)
            elif self.host_ok():  # a page of a project this server doesn't serve (any more): the first one's
                self._redirect("/")
            else:
                self.send_bytes(403, b"bad host", "text/plain")
            return False
        self.st, self.prefix, self.path = st, f"/p/{m.group(1)}", rest
        return True

    def _redirect(self, location: str, status: int = 303, cookie: bool = False) -> None:
        self.send_response(status)
        if cookie:
            self.send_header("Set-Cookie", self.token_cookie_header())
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- GET -------------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        if not self._pick():
            return
        path = urlparse(self.path).path
        if not path.startswith(DATA_PREFIXES):
            self._app(path)
            return
        if not self.allowed(self.get_token()):
            return
        st = self.st
        q = self.query()
        try:
            if path.startswith("/f/"):
                self._file(path[3:])
            elif path == "/api/spaces":
                self.send_json({"spaces": [sp.to_json() for sp in st.spaces()]})
            elif path == "/api/files/list":
                self.send_json(st.space(q.get("space")).list(q.get("path", ""), st.cfg.hide))
            elif path == "/api/files/stat":
                self.send_json(st.space(q.get("space")).stat(q.get("path", "")))
            elif path == "/api/files/read":
                data, fp = st.space(q.get("space")).read(q.get("path", ""))
                self.send_bytes(200, data, mime_of(fp), {"Content-Security-Policy": FILE_CSP,
                                                        "X-Pawtrace-Sha256": sha256_bytes(data),
                                                        "X-Pawtrace-Mtime": str(fp.stat().st_mtime)})
            elif path == "/api/state":
                key = q.get("key")
                self.send_json({"key": key, "value": st.state.get(key)} if key else {"state": st.state.get()})
            elif path.startswith("/dz/"):
                self._dz_get(path)
            elif path == "/api/health":  # "is the server up": no project work, so it answers while views are busy
                self.send_json({"ok": True, "version": __version__})
            elif path == "/api/meta":
                self.send_json(st.meta())
            elif path == "/api/theme":
                self.send_json(fa.theme_snapshot(st.theme.path))
            elif path == "/api/tree":
                if q.get("path"):
                    self.send_json({"error": "no lazy folders"}, 404)
                else:
                    self.send_json(self._tree().nodes())
            elif path == "/api/file":
                self._read_file(q.get("path", ""))
            elif path == "/api/find":
                self.send_json(fa.find(self._tree(), q.get("q", ""), int(q.get("limit") or 50)))
            elif path == "/api/events":
                self._events()
            elif path == "/api/digitize/sessions":
                self.send_json({"sessions": st.digitize_names()})
            elif path == "/api/app/events":
                self._app_events()
            elif path in SHARED_VIEWS:
                # a request after a write or a file change never joins a build that started before it
                key = (id(st), path, tuple(sorted((k, v) for k, v in q.items() if k != "t")), self.server.generation())
                self.send_json(self.server.flight.run(key, lambda: _view(st, path, q)))
            elif path == "/api/jobs":
                proj = st.project(q.get("co"))
                self.send_json(jb.view(proj, [Path(c["path"]) for c in st.checkouts], st.jobs))
            elif path == "/api/note":
                self.send_json(st.note(q.get("root"), q.get("rel")))
            elif path == "/api/stamp":
                self.send_json({"stamp": dv.stamp(st.project(q.get("co")), st.roots), "theme": fa.theme_rev(st.theme.path)})
            else:
                self.send_bytes(404, b"not found", "text/plain")
        except (BadRequest, FilesError, StateError) as exc:
            self.send_json({"error": str(exc)}, exc.status)
        except KeyError as exc:
            self.send_json({"error": str(exc).strip("'\"")}, 404)
        except Exception as exc:  # a broken panel or run file: say what, keep serving
            self.send_json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def _read_file(self, tree_path: str) -> None:
        sp, rel = self._tree().split(tree_path)
        if sp.kind == "settings" and not (sp.root / rel).is_file():
            # no config yet: offer the commented example; saving it creates the file (x-version new)
            from .command import SETTINGS_EXAMPLE
            self.send_bytes(200, SETTINGS_EXAMPLE.encode(), "text/plain; charset=utf-8",
                            {"Content-Security-Policy": FILE_CSP, "x-version": "new", "x-densk-writable": "1" if sp.writable else "0"})
            return
        data, fp = sp.read(rel)
        headers = {"Content-Security-Policy": FILE_CSP, "Accept-Ranges": "bytes"}
        if fa.text_kind(fp):
            headers["x-version"] = fa.version_of(data)
            headers["x-densk-writable"] = "1" if sp.can_write(fp) else "0"
        rng = fa.parse_range(self.headers.get("Range"), len(data))
        if rng == "bad":
            self.send_bytes(416, b"", "text/plain", {**headers, "Content-Range": f"bytes */{len(data)}"})
            return
        if rng is not None:
            start, end = rng  # type: ignore[misc]
            self.send_bytes(206, data[start:end + 1], mime_of(fp), {**headers, "Content-Range": f"bytes {start}-{end}/{len(data)}"})
            return
        self.send_bytes(200, data, mime_of(fp), headers)

    def _events(self) -> None:
        """Server-sent events until the client goes away: ``change`` batches and ``theme`` snapshots."""
        hub = self.server.hub if self.server.workspace and not self.prefix else self.st.hub
        q = hub.subscribe()
        try:
            self._stream(q.get)
        finally:
            hub.unsubscribe(q)

    def _app_events(self) -> None:
        """The desktop app's command stream (:mod:`pawtrace.webui.applink`): ``command`` events."""
        q = self.server.app.attach()
        try:
            self._stream(lambda timeout: ("command", q.get(timeout=timeout)))
        finally:
            self.server.app.detach(q)

    def _open(self, body: dict[str, Any]) -> dict[str, Any]:
        """Open pages in the desktop app: checked here, done there."""
        def is_file(path: str) -> bool:
            try:
                sp, rel = self._tree().split(path)
                return sp.resolve(rel).is_file()
            except (FilesError, KeyError):
                return False

        with self.st.lock:
            sessions = set(self.st.digitize)
        return self.server.app.ask(open_command(body, session=sessions.__contains__, project=self.server.states.__contains__, file=is_file))

    def _stream(self, get: Callable[..., tuple[str, Any]]) -> None:
        """Server-sent events from ``get(timeout=…)`` until the client goes away."""
        self.close_connection = True
        try:
            self.send_response(200)
            for k, v in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                         ("Referrer-Policy", "no-referrer"), ("Connection", "close")):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b"retry: 3000\n\n")
            self.wfile.flush()
            while not getattr(self.server, "closing", False):
                try:
                    event, data = get(timeout=15)
                    self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
                except queue.Empty:
                    self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _app(self, path: str) -> None:
        """A front-end file (host check only): /, /assets/…, /pdfjs/…. Unknown paths without an
        extension get index.html (app routes)."""
        if not self.host_ok():
            self.send_bytes(403, b"bad host", "text/plain")
            return
        if path == "/app" or path.startswith("/app/"):  # the old address
            self.send_response(308)
            self.send_header("Location", self.prefix + ("/" + path[len("/app/"):] if path.startswith("/app/") else "/"))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        q = self.query()
        # A page load with ?t=<token>: keep the token in an HttpOnly cookie and drop it from the URL.
        if q.get("t"):
            if not secrets.compare_digest(q["t"], self.server.token):
                self.send_bytes(403, b"bad token", "text/plain")
                return
            rest = {k: v for k, v in q.items() if k != "t"}
            self._redirect(path + ("?" + urlencode(rest) if rest else ""), cookie=True)
            return
        # The front end has one address, /: a window there shows every project (/p/<slug>/… pages go there).
        if self.prefix:
            self._redirect(path + ("?" + urlencode(q) if q else ""))
            return
        base = self.st.frontend.resolve()
        rel = unquote(path.lstrip("/")) or "index.html"
        target = (base / rel).resolve()
        if (target != base and base not in target.parents) or any(part.startswith(".") for part in Path(rel).parts):
            self.send_bytes(404, b"not found", "text/plain")
            return
        if not target.is_file():
            if Path(rel).suffix:
                self.send_bytes(404, b"not found", "text/plain")
                return
            target = base / "index.html"
        ctype = APP_TYPES.get(target.suffix.lower(), "application/octet-stream")
        body = target.read_bytes()
        if target.name == "index.html":
            from .settings import buttons

            # the app's two button settings, on <html> so the page has them before it draws anything (prepaint.js)
            sp = self.server.state.settings
            attrs = "".join(f' data-pt-{k.replace("_", "-")}="{v}"' for k, v in buttons(sp.root / sp.label if sp else None).items())
            body = body.replace(b"<html", b"<html" + attrs.encode(), 1)
        self.send_bytes(200, body, ctype, {"Content-Security-Policy": APP_CSP})

    def _file(self, key: str) -> None:
        p = self.st.files.get(key.split("?", 1)[0])
        if p is None or not p.is_file():
            self.send_bytes(404, b"not found", "text/plain")
            return
        ctype = FILE_TYPES.get(p.suffix.lower())
        if not ctype or p.stat().st_size > dv.MAX_FIGURE:
            self.send_bytes(415, b"not shown", "text/plain")
            return
        self.send_bytes(200, p.read_bytes(), ctype, {"Content-Security-Policy": FILE_CSP})

    def _dz(self, path: str) -> tuple[str, Any, str] | None:
        rest = path[len("/dz/"):]
        sid, _, sub = rest.partition("/")
        with self.st.lock:
            sess = self.st.digitize.get(sid)
        if sess is None:
            self.send_bytes(404, b"no such digitize session", "text/plain")
            return None
        return sid, sess, "/" + sub

    def _dz_get(self, path: str) -> None:
        from ..digitize.server import route_get

        got = self._dz(path)
        if got and not route_get(self, got[1], got[2], self.st.ancestors):
            self.send_bytes(404, b"not found", "text/plain")

    # -- POST ------------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        self.server.wrote()
        try:
            self._post()
        finally:
            self.server.wrote()

    def _post(self) -> None:
        if not self._pick() or not self.allowed(self.headers.get(TOKEN_HEADER)):
            return
        body = self.read_json()
        if body is None:
            return
        path = urlparse(self.path).path
        st = self.st
        try:
            if path.startswith("/dz/"):
                from ..digitize.server import route_post

                got = self._dz(path)
                if not got:
                    return
                sid, sess, sub = got

                def quit_() -> None:
                    with st.lock:
                        st.digitize.pop(sid, None)
                        st.dz_locks.pop(sid, None)
                        st.dz_mine.discard(sid)

                with st.lock:
                    lock = st.dz_locks.get(sid) or threading.Lock()
                if not route_post(self, sess, sub, body, lock, quit_):
                    self.send_bytes(404, b"not found", "text/plain")
            elif path == "/api/overlay":
                self.send_json(st.overlay(body.get("co"), body.get("panel")))
            elif path == "/api/task":
                self.send_json(st.task(body))
            elif path == "/api/versions/fetch":  # only ever on someone's click
                self.send_json(vs.fetch(st.project(body.get("co"))))
            elif path == "/api/files/open":
                self.send_json(st.open_file(body))
            elif path == "/api/files/write":
                self.send_json(st.space(body.get("space")).write(str(body.get("path") or ""), body.get("text"), body.get("base_sha256")))
            elif path == "/api/state":
                st.state.set(body.get("key"), body.get("value"))
                self.send_json({"ok": True})
            elif path == "/api/settings":
                from . import settings as us

                self.send_json(us.save(st, body))
            elif path == "/api/digitize/start":
                self.send_json(st.start_digitize(body))
            elif path == "/api/app/open":
                self.send_json(self._open(body))
            elif path == "/api/app/answer":
                self.server.app.answer(body)
                self.send_json({"ok": True})
            elif path == "/api/quit":
                self.send_json({"ok": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
            else:
                self.send_bytes(404, b"not found", "text/plain")
        except (BadRequest, FilesError, StateError) as exc:
            self.send_json({"error": str(exc)}, exc.status)
        except Exception as exc:  # a broken panel or run file: say what, keep serving
            self.send_json({"error": f"{type(exc).__name__}: {exc}"}, 500)

    def do_PUT(self) -> None:  # noqa: N802
        """``PUT /api/file?path=P``: densk's save, against ``x-base-version`` (or ``new``)."""
        self.server.wrote()
        try:
            self._put()
        finally:
            self.server.wrote()

    def _put(self) -> None:
        if not self._pick() or not self.allowed(self.headers.get(TOKEN_HEADER)):
            return
        if urlparse(self.path).path != "/api/file":
            self.send_bytes(404, b"not found", "text/plain")
            return
        st = self.st
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > WRITE_MAX:
            self.send_json({"error": "too large"}, 413)
            return
        body = self.rfile.read(n)
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            self.send_json({"error": "text must be UTF-8"}, 400)
            return
        base = self.headers.get("x-base-version")
        if not base:
            self.send_json({"error": "x-base-version is required (the version read, or new)"}, 400)
            return
        try:
            sp, rel = self._tree().split(self.query().get("path", ""))
            if sp.kind == "settings" and sp.writable:
                sp.root.mkdir(parents=True, exist_ok=True)
            out = sp.write(rel, text, None if base == "new" else base)
            self.send_json({"version": out["sha256"]})
        except FilesError as exc:
            if exc.status == 409:
                current = ""
                try:
                    data, _ = sp.read(rel)
                    current = fa.version_of(data)
                except FilesError:
                    pass
                self.send_json({"error": str(exc), "version": current}, 409)
            else:
                self.send_json({"error": str(exc)}, exc.status)

    do_HEAD = do_GET  # noqa: N815


class UiServer(ThreadingHTTPServer):
    """``states``: one project's state, or a workspace: several projects' states and notes-only
    folders (:func:`folder_space`) in the order the tree shows them. The first project is also served
    without a prefix; build each later project's state with ``share_with=`` the first. Each project is
    reached under ``/p/<slug>/``, slug = its name made URL-safe."""

    daemon_threads = True

    def __init__(self, states: "UiState | Space | list[UiState | Space]", port: int = 0, token: str | None = None):
        entries = [states] if isinstance(states, (UiState, Space)) else list(states)
        states = [e for e in entries if isinstance(e, UiState)]
        if not states:
            raise ValueError("no project to serve")
        self.entries = entries
        self.workspace = len(entries) > 1
        self.states: dict[str, UiState] = {}
        for st in states:
            slug = slugify_entry(st.project_name)
            if slug in self.states:
                raise nts.NotesError(f"two projects named {st.project_name!r}: give each its own name: in {CONFIG_NAME}")
            if st.files is not states[0].files:
                raise ValueError("build every project's UiState after the first with share_with=")
            self.states[slug] = st
        self.state = states[0]
        slug_of = {id(st): slug for slug, st in self.states.items()}
        listing = [{"name": st.project_name, "slug": slug} for slug, st in self.states.items()]
        entries_json = [{"kind": "project", "name": e.project_name, "slug": slug_of[id(e)], "title": e.title, "tree": e.tree(own=False).project}
                        if isinstance(e, UiState) else {"kind": "folder", "name": e.label, "slug": None, "tree": fa.slugify(e.label)}
                        for e in entries]
        for slug, st in self.states.items():
            st.slug, st.base, st.projects, st.entries = slug, "" if st is self.state else f"/p/{slug}", listing, entries_json
            st.peers = list(self.states.values())
        self.hub = None
        if self.workspace:
            try:
                self.workspace_tree()
            except ValueError as exc:
                raise nts.NotesError(str(exc)) from None
            first = self.state
            self.hub = fa.Hub(self.workspace_tree, lambda: fa.theme_rev(first.theme.path), lambda: fa.theme_snapshot(first.theme.path),
                              lambda: [st.stamp() for st in states])
        self.token = token or new_token()
        self.flight = SingleFlight()
        self.app = AppLink()
        self.writes = 0  # bumped before and after every POST and PUT (generation())
        self.writes_lock = threading.Lock()
        super().__init__(("127.0.0.1", port), _Handler)
        # the first overview reads every run record; start before anyone waits for it
        threading.Thread(target=self._warm, daemon=True, name="pawtrace-warm").start()

    def _warm(self) -> None:
        for st in list(self.states.values()):
            try:
                bd.collect(st.project("0"))
            except Exception:  # noqa: BLE001 - the page says what's wrong when it's opened
                pass

    def wrote(self) -> None:
        with self.writes_lock:
            self.writes += 1

    def generation(self) -> tuple[int, ...]:
        """Changes on every write through this server and every file change a watcher saw: the shared
        views' key, so a refetch after either builds afresh instead of joining an older build."""
        hubs = [self.hub, *(st.hub for st in self.states.values())]
        return (self.writes, *(h.rev for h in hubs if h is not None))

    def workspace_tree(self) -> fa.WorkspaceTree:
        """Every entry's files side by side (:class:`fileapi.WorkspaceTree`), built fresh like each project's tree.
        pawtrace's own settings and docs come from the first project; in a notes folder named pawtrace,
        the docs (the pawtrace checkout's files) are read-only unless the server may write checkouts."""
        first = self.state
        merged = any(isinstance(e, Space) and fa.slugify(e.label) == fa.SETTINGS_DIR for e in self.entries)
        docs_writable = first.docs_writable and (first.cfg.write_checkout or not merged)
        parts = [e.tree(own=False) if isinstance(e, UiState) else e for e in self.entries]
        return fa.WorkspaceTree(parts, first.settings, first.docs, docs_writable, first.cfg.hide)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/?t={self.token}"
