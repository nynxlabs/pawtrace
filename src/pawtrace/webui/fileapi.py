"""densk's file API, so a front end built on densk-core (``createHttpHost()``) runs on pawtrace serve.

One file tree over every space (:mod:`pawtrace.webui.files`), two folders at the top:

- ``pawtrace/`` holds pawtrace's own docs when the server shows them (``README.md``,
  ``docs/*.md``, ``playbooks/*.md``; :func:`pawtrace_docs`) and ``settings.yaml``, the user config
  (``ui.yaml``) when the server has one (the front end shows its Settings page there instead and
  opens the file from it);
- ``<project>/`` (the project's name) holds each notes folder and each checkout, named by its
  label and addressed by a slug: ``<project>/<slug>/<path in the space>``.

- ``GET /api/tree`` → ``[{name, path, dir?}]``
- ``GET /api/file?path=P`` → the bytes. Text files get ``x-version`` (their sha256) and
  ``x-densk-writable``; a single ``Range`` is honoured (206 / 416) for pdf.js.
- ``PUT /api/file?path=P`` with ``x-base-version`` (or ``new``) → ``{version}``, or 409
  ``{version}`` when the file changed since it was read. Writes go through
  :meth:`Space.write` (compare-and-swap, atomic, symlinks written at their target, generated
  files and read-only spaces refused).
- ``GET /api/events`` → server-sent events: ``change`` ``{paths, tree, all?}`` from a polling
  watcher, ``theme`` snapshots when the theme file changes.
- ``GET /api/find?q=&limit=`` → ``[{path}]``; ``GET /api/theme`` → the theme snapshot.

Everything stays inside the spaces: paths resolve through :meth:`Space.resolve`.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import threading
from pathlib import Path
from typing import Any

from .files import FilesError, Space, hidden_name, kind_of

TREE_MAX = 20000
TEXT_KINDS = ("markdown", "code", "data", "text")
SKIP = {"node_modules", "__pycache__"}
# A folder in Tree.files(dirs=True): no mtime or size worth comparing, only there or not.
DIR_MARK = (0, -1)
POLL_S = 1.5


def slugify(label: str) -> str:
    s = re.sub(r"^(feature|fix|refs/heads)/", "", label)
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-.") or "space"
    return s


SETTINGS_DIR = "pawtrace"
SETTINGS_PATH = f"{SETTINGS_DIR}/settings.yaml"


def pawtrace_docs() -> tuple[dict[str, Path], bool]:
    """pawtrace's own docs as ``{path under pawtrace/: file}``, and whether they're a source checkout.

    The playbooks ship in the package; ``README.md`` and ``docs/*.md`` only exist in a source
    checkout (the repo around ``src/pawtrace``), which is also the only place they're editable."""
    pkg = Path(__file__).resolve().parents[1]
    repo = pkg.parents[1]
    source = (repo / "pyproject.toml").is_file() and (repo / "src" / "pawtrace") == pkg
    out: dict[str, Path] = {}
    if source:
        if (repo / "README.md").is_file():
            out["README.md"] = repo / "README.md"
        for f in sorted((repo / "docs").glob("*.md")):
            out[f"docs/{f.name}"] = f
    for f in sorted((pkg / "playbooks").glob("*.md")):
        out[f"playbooks/{f.name}"] = f
    return out, source


def _doc_nodes(docs: dict[str, Path]) -> list[dict[str, Any]]:
    """The docs as tree nodes, nested by folder: at each level files first, then each folder
    (docs/, playbooks/; repo/docs/ … in a workspace)."""
    def level(prefix: str, rels: list[str]) -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        dirs: dict[str, list[str]] = {}
        for rel in rels:
            head, sep, rest = rel.partition("/")
            if sep:
                dirs.setdefault(head, []).append(rest)
            else:
                files.append({"name": rel, "path": f"{prefix}/{rel}"})
        return files + [{"name": d, "path": f"{prefix}/{d}", "dir": level(f"{prefix}/{d}", kids)} for d, kids in dirs.items()]

    return level(SETTINGS_DIR, list(docs))


def _space_files(base: Path, prefix: str, hide: tuple[str, ...], dirs: bool, out: dict[str, tuple[int, int]]) -> bool:
    """Add every shown file under ``base`` to ``out`` as ``prefix/<rel>`` (and folders as ``DIR_MARK``
    with ``dirs``); False once ``out`` is past the cap."""
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if not hidden_name(d, hide) and d not in SKIP]
        if dirs:
            for d in dirnames:
                out[f"{prefix}/{(Path(dirpath) / d).relative_to(base).as_posix()}"] = DIR_MARK
        for name in filenames:
            if hidden_name(name, hide):
                continue
            p = Path(dirpath) / name
            try:
                st = p.stat()
            except OSError:
                continue
            out[f"{prefix}/{p.relative_to(base).as_posix()}"] = (st.st_mtime_ns, st.st_size)
            if len(out) > TREE_MAX * 4:
                return False
    return True


class Tree:
    """Tree paths ↔ spaces. Built from the server's current spaces on each call (they're few)."""

    def __init__(self, spaces: list[Space], project: str = "project", settings: Space | None = None,
                 docs: dict[str, Path] | None = None, docs_writable: bool = False,
                 hide: tuple[str, ...] | list[str] = ()):
        self.hide = tuple(hide)  # ui.yaml's hide: name globs the tree and find skip
        self.label = project
        self.docs = docs or {}  # path under pawtrace/ → file (pawtrace_docs)
        self.docs_writable = docs_writable
        self.project = slugify(project)
        if self.project == SETTINGS_DIR:
            self.project = f"{SETTINGS_DIR}-project"
        self.settings = settings  # root = the config folder, label = the config file: only that file is served
        ordered = [s for s in spaces if s.alias is None]  # in the server's order
        self.by_slug: dict[str, Space] = {}
        self.slug_of: dict[str, str] = {}
        for sp in ordered:
            base = slugify(sp.label)
            slug, n = base, 2
            while slug in self.by_slug:
                slug, n = f"{base}-{n}", n + 1
            self.by_slug[slug] = sp
            self.slug_of[sp.id] = f"{self.project}/{slug}"
        for sp in spaces:  # a hidden space's files have the tree paths of the space shown for its folder
            if sp.alias is not None and sp.alias in self.slug_of:
                self.slug_of[sp.id] = self.slug_of[sp.alias]

    def split(self, path: str) -> tuple[Space, str]:
        path = str(path or "").strip().lstrip("/")
        if path == SETTINGS_PATH and self.settings is not None:
            return self.settings, self.settings.label
        head, _, rest = path.partition("/")
        if head == SETTINGS_DIR and rest in self.docs:
            f = self.docs[rest]  # one file per space: nothing else in its folder is reachable
            return Space(f"doc:{rest}", "docs", f.parent, f.name, self.docs_writable), f.name
        slug, _, rel = rest.partition("/")
        sp = self.by_slug.get(slug) if head == self.project else None
        if sp is None:
            raise FilesError("not found", 404)
        return sp, rel

    def path_of(self, space_id: str, rel: str) -> str | None:
        slug = self.slug_of.get(space_id)
        return f"{slug}/{rel}" if slug else None

    def nodes(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        own = _doc_nodes(self.docs)
        if self.settings is not None:
            own.append({"name": "settings.yaml", "path": SETTINGS_PATH})
        if own:
            out.append({"name": SETTINGS_DIR, "path": SETTINGS_DIR, "dir": own})
        spaces = []
        for slug, sp in self.by_slug.items():
            count = [0]
            path = f"{self.project}/{slug}"
            spaces.append({"name": sp.label, "path": path, "dir": _walk(sp.root.resolve(), sp.root.resolve(), path, count, self.hide)})
        out.append({"name": self.label, "path": self.project, "dir": spaces})
        return out

    def files(self, dirs: bool = False) -> dict[str, tuple[int, int]]:
        """Every file the tree shows: tree path → (mtime_ns, size). ``dirs=True`` (the change
        watcher) adds every folder the tree shows as ``DIR_MARK``, so a folder appearing or going
        away is a tree change even when no shown file did (an empty folder, or one holding only
        hidden things like ``__pycache__``)."""
        out: dict[str, tuple[int, int]] = {}
        if self.settings is not None:
            try:
                st = (self.settings.root / self.settings.label).stat()
                out[SETTINGS_PATH] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
        for rel, f in self.docs.items():
            try:
                st = f.stat()
                out[f"{SETTINGS_DIR}/{rel}"] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
        for slug, sp in self.by_slug.items():
            if not _space_files(sp.root.resolve(), f"{self.project}/{slug}", self.hide, dirs, out):
                break
        return out


class WorkspaceTree:
    """Several projects and notes folders in one tree, side by side in the order ``pawtrace serve``
    was given them: each project's folder as its own :class:`Tree` shows it (``<project>/<slug>/…``),
    each notes-only folder as one top folder (``<name>/…``), and pawtrace's own folder
    (``settings.yaml`` and the docs). A notes-only folder named ``pawtrace`` *is* pawtrace's own
    folder: its files sit at ``pawtrace/`` beside ``settings.yaml``, pawtrace's docs move to
    ``pawtrace/repo/``, and the folder takes that place in the order. Otherwise pawtrace's own folder
    comes first, as in a one-project tree. Same interface as :class:`Tree` for the file routes."""

    def __init__(self, entries: list["Tree | Space"], settings: Space | None = None, docs: dict[str, Path] | None = None,
                 docs_writable: bool = False, hide: tuple[str, ...] | list[str] = ()):
        self.hide = tuple(hide)
        self.settings = settings
        self.docs_writable = docs_writable
        self.own: Space | None = None  # the notes folder that is pawtrace's own folder
        self.parts: list[tuple[str, "Tree | Space | None"]] = []  # (top folder, part); None = pawtrace's own
        for e in entries:
            head = e.project if isinstance(e, Tree) else slugify(e.label)
            if any(h == head for h, _ in self.parts) or (head == SETTINGS_DIR and self.own is not None):
                raise ValueError(f"two entries named {head!r} in one tree: rename one (a project's name: in pawtrace.yaml, a folder's name)")
            if isinstance(e, Space) and head == SETTINGS_DIR:
                self.own = e
                self.parts.append((SETTINGS_DIR, None))
            else:
                self.parts.append((head, e))
        if self.own is None:
            self.parts.insert(0, (SETTINGS_DIR, None))
        raw = docs or {}
        self.docs = {f"repo/{k}": v for k, v in raw.items()} if self.own is not None else dict(raw)
        self.by_head = dict(self.parts)

    def split(self, path: str) -> tuple[Space, str]:
        path = str(path or "").strip().lstrip("/")
        head, _, rest = path.partition("/")
        if head == SETTINGS_DIR:
            if path == SETTINGS_PATH and self.settings is not None:
                return self.settings, self.settings.label
            if rest in self.docs:
                f = self.docs[rest]
                return Space(f"doc:{rest}", "docs", f.parent, f.name, self.docs_writable), f.name
            if self.own is not None:
                return self.own, rest
            raise FilesError("not found", 404)
        part = self.by_head.get(head)
        if isinstance(part, Tree):
            return part.split(path)
        if isinstance(part, Space):
            return part, rest
        raise FilesError("not found", 404)

    def nodes(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for head, part in self.parts:
            if part is None:
                own: list[dict[str, Any]] = []
                if self.settings is not None:
                    own.append({"name": "settings.yaml", "path": SETTINGS_PATH})
                if self.own is not None:
                    base = self.own.root.resolve()
                    taken = {SETTINGS_PATH, *(f"{SETTINGS_DIR}/{k.split('/', 1)[0]}" for k in self.docs)}  # settings.yaml, repo/
                    own += [n for n in _walk(base, base, SETTINGS_DIR, [0], self.hide) if n["path"] not in taken]
                own += _doc_nodes(self.docs)
                if own:
                    out.append({"name": SETTINGS_DIR, "path": SETTINGS_DIR, "dir": own})
            elif isinstance(part, Tree):
                out += part.nodes()
            else:
                base = part.root.resolve()
                out.append({"name": part.label, "path": head, "dir": _walk(base, base, head, [0], self.hide)})
        return out

    def files(self, dirs: bool = False) -> dict[str, tuple[int, int]]:
        out: dict[str, tuple[int, int]] = {}
        if self.settings is not None:
            try:
                st = (self.settings.root / self.settings.label).stat()
                out[SETTINGS_PATH] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
        for rel, f in self.docs.items():
            try:
                st = f.stat()
                out[f"{SETTINGS_DIR}/{rel}"] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
        for head, part in self.parts:
            if part is None and self.own is not None:
                ok = _space_files(self.own.root.resolve(), SETTINGS_DIR, self.hide, dirs, out)
            elif isinstance(part, Tree):
                out.update(part.files(dirs))
                ok = len(out) <= TREE_MAX * 4
            elif isinstance(part, Space):
                ok = _space_files(part.root.resolve(), head, self.hide, dirs, out)
            else:
                continue
            if not ok:
                break
        return out


def _walk(base: Path, d: Path, prefix: str, count: list[int], hide: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    try:
        entries = sorted(d.iterdir(), key=lambda c: (not c.is_dir(), c.name.lower()))
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for child in entries:
        if hidden_name(child.name, hide) or child.name in SKIP or count[0] >= TREE_MAX:
            continue
        try:
            rp = child.resolve()
        except OSError:
            continue
        if rp != base and base not in rp.parents:
            continue  # a symlink that leaves the space
        count[0] += 1
        path = f"{prefix}/{child.relative_to(base).as_posix()}"
        if child.is_dir():
            out.append({"name": child.name, "path": path, "dir": _walk(base, child, prefix, count, hide)})
        else:
            out.append({"name": child.name, "path": path})
    return out


def version_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_range(header: str | None, size: int) -> tuple[int, int] | None | str:
    """``bytes=a-b`` → (start, end inclusive); None = no range; "bad" = unsatisfiable."""
    if not header:
        return None
    m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", header)
    if not m or (not m.group(1) and not m.group(2)):
        return "bad"
    if m.group(1):
        start = int(m.group(1))
        end = int(m.group(2)) if m.group(2) else size - 1
    else:  # suffix: the last N bytes
        n = int(m.group(2))
        if n == 0:
            return "bad"
        start, end = max(0, size - n), size - 1
    if start >= size or start > end:
        return "bad"
    return start, min(end, size - 1)


def find(tree: Tree, query: str, limit: int = 50) -> list[dict[str, str]]:
    q = query.strip().lower()
    if not q:
        return []
    words = q.split()
    scored = []
    for path in tree.files():  # hidden names already left out: hidden from the tree, so from find too
        low = path.lower()
        name = low.rsplit("/", 1)[-1]
        if not all(w in low for w in words):
            continue
        score = (0 if name.startswith(words[0]) else 1 if all(w in name for w in words) else 2, len(path))
        scored.append((score, path))
    scored.sort()
    return [{"path": p} for _, p in scored[:limit]]


# ---------------------------------------------------------------------------
# Live changes: one polling watcher, any number of event-stream clients
# ---------------------------------------------------------------------------


class Hub:
    """Polls the tree and the theme file, and tells every listening page. ``extra_fn``: a value that changes
    with what the pages show beyond the tree (:func:`pawtrace.board.stamp`: runs, branches, other worktrees)."""

    def __init__(self, tree_fn, theme_rev_fn, theme_snapshot_fn, extra_fn=lambda: None):
        self.tree_fn = tree_fn
        self.extra_fn = extra_fn
        self.theme_rev_fn = theme_rev_fn
        self.theme_snapshot_fn = theme_snapshot_fn
        self.clients: set[queue.Queue] = set()
        self.rev = 0  # bumped by every publish: views built before it may be out of date
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self.stop = threading.Event()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=256)
        with self.lock:
            self.clients.add(q)
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, daemon=True, name="pawtrace-watch")
                self.thread.start()
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            self.clients.discard(q)

    def publish(self, event: str, data: Any) -> None:
        with self.lock:
            self.rev += 1
            clients = list(self.clients)
        for q in clients:
            try:
                q.put_nowait((event, data))
            except queue.Full:  # a stuck client: tell it to recheck everything instead
                try:
                    while True:
                        q.get_nowait()
                except queue.Empty:
                    pass
                q.put_nowait(("change", {"paths": [], "tree": True, "all": True}))

    def _extra(self, last: Any) -> Any:
        try:
            return self.extra_fn()
        except Exception:  # noqa: BLE001 - a config being edited: look again next time
            return last

    def _run(self) -> None:
        last = self.tree_fn().files(dirs=True)
        rev = self.theme_rev_fn()
        extra = self._extra(None)
        while not self.stop.wait(POLL_S):
            try:
                now = self.tree_fn().files(dirs=True)
            except Exception:
                continue
            added = now.keys() - last.keys()
            removed = last.keys() - now.keys()
            changed = [p for p in now.keys() & last.keys() if now[p] != last[p]]
            if added or removed or changed:
                self.publish("change", {"paths": sorted([*changed, *added, *removed]), "tree": bool(added or removed)})
            last = now
            x = self._extra(extra)
            if x != extra and not (added or removed or changed):
                self.publish("change", {"paths": [], "tree": False})
            extra = x
            r = self.theme_rev_fn()
            if r != rev:
                rev = r
                self.publish("theme", self.theme_snapshot_fn())


def theme_snapshot(theme_path: Path | None) -> dict[str, Any]:
    """densk-core's theme snapshot from a theme file (docs/api.md § Theme file); ``{available: false}`` without one."""
    if not theme_path:
        return {"available": False}
    try:
        raw = json.loads(Path(theme_path).read_text())
        mtime = Path(theme_path).stat().st_mtime_ns
    except (OSError, ValueError):
        return {"available": False}
    if not isinstance(raw, dict) or not isinstance(raw.get("colors"), dict):
        return {"available": False}
    out: dict[str, Any] = {
        "available": True,
        "rev": str(raw.get("updatedAt") or mtime),
        "theme": {"id": raw.get("id") or "external", "colors": raw["colors"], "syntax": raw.get("syntax")},
    }
    for key in ("text", "layout", "tabs", "window", "oled"):
        if isinstance(raw.get(key), dict):
            out[key] = raw[key]
    return out


def theme_rev(theme_path: Path | None) -> str:
    if not theme_path:
        return "none"
    try:
        return str(Path(theme_path).stat().st_mtime_ns)
    except OSError:
        return "missing"


def text_kind(path: Path) -> bool:
    return kind_of(path) in TEXT_KINDS


__all__ = ["Tree", "Hub", "find", "parse_range", "theme_snapshot", "theme_rev", "version_of", "text_kind"]
