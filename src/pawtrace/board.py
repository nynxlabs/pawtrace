"""The overview: every paper's scores and open tasks at a glance, from every branch of the project.

Used by ``pawtrace overview``, ``pawtrace task list`` and the web overview. Nothing here is stored:
it's worked out from the project's plain files and its git repo, and kept in memory while they
don't change.

**Grouping** is the project's own (``pawtrace.yaml``); no field words here::

    title: my-lab/my-project/     # what headings show; `name` stays the one in addresses
    overview:
      by: apparatus               # what papers run on, in the project's word: the page groups by it
      fold: [ingredient]          # roles listed on one line, not as rows
      papers:                     # in the order to show them; papers not listed come last
        base2016: {name: Base 2016, role: apparatus}
        method2024: {name: Fast method, cite: Method 2024, role: method, runs_on: base2016}
        other2025: {name: Other method, runs_on: base2016, confirmed: false}    # our reading, not the paper's words
        third2020: {name: Third, runs_on: Rig 2010}     # nothing here rebuilds Rig 2010 by itself
        base2009a: {name: Base 2009, with: [base2009b], marks: {paper-only: built}}

``with`` shows several papers as one row. ``marks`` put a short word in a stage that has no score (never
a number: a score comes from records). Without any of this every paper is a row, by its id.

**Scores**, one cell per replication stage:

- ``frozen``: a snapshot (``pawtrace stage freeze``) that a ``pawtrace/<paper>/…`` tag holds and that still
  has the content it was frozen with. Nothing else is ever called frozen.
- ``tagged``: a ``pawtrace/<paper>/<stage>/<name>`` tag set by hand, with no snapshot in it: the tagged
  commit's runs, judged now.
- ``live``: the newest work in a stage with no freeze: its runs, judged now.
- ``word``: work without a score: the project's own mark, else ``facts`` (the ledger has entries from that
  stage), ``open`` (a branch is in that stage) or ``read`` (the spec has items).

**Which snapshot counts** when a stage has several: start from the newest snapshot of the furthest
stage and follow what it builds on (``base``) back. So the scores in a row belong together: "code 16/20"
stands beside the paper-only score it started from, also when someone froze another paper-only pass
later. A stage outside that chain shows its newest. Never the best score: that would reward trying
often. The others are listed with it.

**Which branch counts** for work that isn't frozen: the checkout being shown, when it has the paper in
that stage; else the branch that has run the most of the paper's panels, and among equals the one whose
records changed last (a side branch that touched one panel doesn't speak for the paper).

**Verdicts judged before.** A saved verdict holds until someone runs ``pawtrace check`` again, though the
gates, the files they read or pawtrace may have changed. The overview judges the same run again in
memory (nothing is written) and names the ones that come out differently.
"""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import yaml

from . import claims as cl
from . import people as pp
from . import provenance as pv
from . import replication as rp
from . import tasks as tk
from . import versions as vs
from . import yamlio
from .data import PanelData
from .panel import Panel
from .project import CONFIG_NAME, Project, git_top
from .runs import RunStore, forget_headers
from .shown import shown
from .spec import Paper, hints

TRACES_DIR = "digitization"      # papers/<paper>/digitization/: figures traced with `pawtrace digitize`
LIVE_ENTRY = ("adopted", "testing", "proposed")
_MARK = re.compile(r"^[A-Za-z][A-Za-z -]{0,11}$")


class _Cache:
    """The newest ``size`` results by key. A key names everything the result was made from, so a hit is never old."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.lock = threading.Lock()
        self.data: OrderedDict[Any, Any] = OrderedDict()

    def get(self, key: Any, make: Callable[[], Any]) -> Any:
        with self.lock:
            if key in self.data:
                self.data.move_to_end(key)
                return self.data[key]
        value = make()
        with self.lock:
            self.data[key] = value
            while len(self.data) > self.size:
                self.data.popitem(last=False)
        return value


_COMMITS = _Cache(2048)   # (repo, folders, commit, paper or None) -> what papers it holds
_BLOBS = _Cache(8192)     # (repo, blob) -> its parsed text, or a task
_LOGS = _Cache(64)        # (repo, folders, refs) -> when each paper last changed
_PAPERS = _Cache(1024)    # one paper's worked-out facts, by the state of its files
_BOARDS = _Cache(16)      # a whole overview, by stamp()


# -- the repo: every branch and tag, read without checking anything out --------------------


def _entries(raw: bytes, width: int) -> dict[str, tuple[bool, str]]:
    """A git tree object: ``{name: (it's a folder, id)}``."""
    out, i = {}, 0
    while i < len(raw):
        end = raw.index(b"\0", i)
        mode, _, name = raw[i:end].partition(b" ")
        i = end + 1 + width
        out[name.decode(errors="replace")] = (mode == b"40000", raw[end + 1:i].hex())
    return out


@dataclass(frozen=True)
class Ref:
    label: str            # the branch as people say it (origin/x for a remote one)
    commit: str
    path: Path | None = None  # the project folder in the worktree it's checked out in


@dataclass
class Repo:
    top: Path
    papers: str           # the papers and runs folders, from the top of the repo
    runs: str             # "" when run records are kept outside the repo
    prefix: str           # the project folder, "" when it's the top
    refs: list[Ref] = field(default_factory=list)
    tags: list[tuple[str, str]] = field(default_factory=list)  # (name, commit)
    remote: list[tuple[str, str]] = field(default_factory=list)  # every remote branch (remote/branch, commit), also those a local one stands for
    state: str = ""       # every ref and what it points at

    def paths(self, paper: str = "") -> list[str]:
        """The folders in the repo that hold records (one paper's)."""
        return [f"{d}/{paper}".rstrip("/") for d in (self.papers, self.runs) if d]

    def git(self, *args: str, data: bytes | None = None) -> bytes:
        r = subprocess.run(["git", "-C", str(self.top), *args], input=data, capture_output=True, timeout=120)
        return r.stdout if r.returncode == 0 else b""

    def objects(self, names: list[str]) -> dict[str, tuple[str, str, bytes]]:
        """``{name: (id, type, content)}`` for the objects that exist, all in one git process."""
        out: dict[str, tuple[str, str, bytes]] = {}
        names = [n for n in names if "\n" not in n]  # one name a line
        if not names:
            return out
        buf = io.BytesIO(self.git("cat-file", "--batch", data=("\n".join(names) + "\n").encode()))
        for name in names:
            head = buf.readline().split()
            if len(head) == 3 and head[2].isdigit():  # else: missing
                out[name] = (head[0].decode(), head[1].decode(), buf.read(int(head[2])))
                buf.read(1)
        return out

    def tree(self, commit: str, paper: str | None = None) -> dict[str, dict[str, Any]]:
        """``{paper: {"key": what its files are, "files": {path in the paper's folder: blob}, "ran": how many of
        its panels have run records}}`` at a commit; ``paper``: only that one."""
        return self.trees([commit], paper)[commit]

    def trees(self, commits: Iterable[str], paper: str | None = None) -> dict[str, dict[str, dict[str, Any]]]:
        """:meth:`tree` for many commits, in three git processes however many there are."""
        def key(c: str) -> tuple[Any, ...]:
            return (self.top, self.papers, self.runs, c, paper)

        commits = list(dict.fromkeys(commits))
        with _COMMITS.lock:
            kept = {c: _COMMITS.data[key(c)] for c in commits if key(c) in _COMMITS.data}
        new = [c for c in commits if c not in kept]
        at = f"/{paper}" if paper else ""
        first = self.objects([f"{c}:{d}{at}" for c in new for d in (self.papers, self.runs) if d])

        def listing(obj: tuple[str, str, bytes] | None) -> dict[str, tuple[bool, str]]:
            return _entries(obj[2], len(obj[0]) // 2) if obj and obj[1] == "tree" else {}

        def per_paper(c: str, folder: str) -> dict[str, str]:  # {paper: its folder's tree}
            obj = first.get(f"{c}:{folder}{at}") if folder else None
            if paper:
                return {paper: obj[0]} if obj and obj[1] == "tree" else {}
            return {name: sha for name, (is_dir, sha) in listing(obj).items() if is_dir}

        papers = {c: per_paper(c, self.papers) for c in new}
        runs = {c: per_paper(c, self.runs) for c in new}
        ids = {t for d in (*papers.values(), *runs.values()) for t in d.values()}
        have = {v[0]: v for v in first.values()}
        have |= self.objects(sorted(ids - have.keys()))
        folders = {t: listing(have.get(t)) for t in ids}
        inner = (rp.STAGES_DIR, tk.TASKS_DIR, "panels")
        deep = self.objects(sorted({folders[t][n][1] for d in papers.values() for t in d.values() for n in inner if n in folders[t] and folders[t][n][0]}))

        def one(paper_tree: str, runs_tree: str | None) -> dict[str, Any]:
            top = folders[paper_tree]
            files = {n: top[n][1] for n in ("spec.yaml", "ledger.yaml") if n in top and not top[n][0]}
            inside = {n: listing(deep.get(top[n][1])) for n in inner if n in top}
            for n in (rp.STAGES_DIR, tk.TASKS_DIR):
                files |= {f"{n}/{f}": sha for f, (is_dir, sha) in inside.get(n, {}).items() if f.endswith(".yaml") and not is_dir}
            panels = {f.removesuffix(".yaml") for f in inside.get("panels", {})}
            return {"files": files, "key": rp._hash([sorted((n, x[1]) for n, x in top.items() if n != tk.TASKS_DIR), runs_tree]),
                    "ran": len(panels & folders.get(runs_tree or "", {}).keys())}

        made = {c: {name: one(t, runs[c].get(name)) for name, t in papers[c].items()} for c in new}
        return {c: kept[c] if c in kept else _COMMITS.get(key(c), lambda c=c: made[c]) for c in commits}

    def load(self, blobs: Iterable[str]) -> None:
        """Read these blobs in one git call, so :meth:`text` finds them."""
        got = self.objects([b for b in dict.fromkeys(blobs) if (self.top, b) not in _BLOBS.data])
        for sha, (_, _, body) in got.items():
            _BLOBS.get((self.top, sha), lambda body=body: body.decode(errors="replace"))

    def text(self, blob: str) -> str:
        return _BLOBS.get((self.top, blob), lambda: self.git("cat-file", "blob", blob).decode(errors="replace"))

    def tasks(self, paper: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """The tasks in one paper's entry of :meth:`tree`."""
        return {stem: _BLOBS.get((self.top, blob, "task", stem), lambda blob=blob, stem=stem: tk.parse(self.text(blob), stem))
                for stem, blob in ((Path(f).stem, b) for f, b in paper["files"].items() if f.startswith(f"{tk.TASKS_DIR}/"))}

    def yaml(self, blob: str) -> dict[str, Any]:
        def parse() -> dict[str, Any]:
            try:
                obj = yamlio.safe_load(self.text(blob))
            except yaml.YAMLError:
                return {}
            return obj if isinstance(obj, dict) else {}

        return _BLOBS.get((self.top, blob, "yaml"), parse)


def _worktrees(top: Path, prefix: str) -> dict[str, tuple[Path, str | None]]:
    """``{commit: …}`` isn't enough (two can share one): ``{worktree path: (project folder, branch ref)}``."""
    r = subprocess.run(["git", "-C", str(top), "worktree", "list", "--porcelain"], capture_output=True, text=True, timeout=20)
    out: dict[str, tuple[Path, str | None]] = {}
    path = None
    for line in r.stdout.splitlines() if r.returncode == 0 else []:
        if line.startswith("worktree "):
            path = line[9:]
            out[path] = (Path(path) / prefix, None)
        elif line.startswith("branch ") and path:
            out[path] = (Path(path) / prefix, line[7:])
    return {k: v for k, v in out.items() if (v[0] / CONFIG_NAME).is_file()}


def open_repo(project: Project) -> Repo | None:
    """The project's git repo with its branches and pawtrace tags; None outside git."""
    top = git_top(project.root)
    if top is None:
        return None
    papers, runs = (d.resolve().relative_to(top).as_posix() if d.resolve().is_relative_to(top) else None for d in (project.papers_dir, project.runs_dir))
    if papers is None:
        return None
    prefix = project.root.relative_to(top).as_posix()
    repo = Repo(top, papers, runs or "", "" if prefix == "." else prefix)
    out = repo.git("for-each-ref", "--format=%(refname) %(objectname) %(*objectname) %(symref)",
                   "refs/heads", "refs/remotes", f"refs/tags/{rp.TAG_PREFIX}").decode()
    trees = _worktrees(top, repo.prefix)
    by_ref = {ref: p for p, ref in trees.values() if ref}
    seen: set[str] = set()
    for line in out.splitlines():
        name, commit, peeled, sym = (line.split(" ") + ["", ""])[:4]
        if sym:
            continue
        if name.startswith("refs/remotes/"):
            repo.remote.append((name[len("refs/remotes/"):], commit))
        if name.startswith("refs/tags/"):
            repo.tags.append((name[len("refs/tags/"):], peeled or commit))
        elif name.startswith("refs/heads/") or commit not in seen:  # a pushed branch is there once
            repo.refs.append(Ref(name.split("/", 2)[2], commit, by_ref.get(name)))
            seen.add(commit)
    repo.state = rp._hash([out, sorted((str(k), str(v)) for k, v in trees.items())])
    return repo


class Shared:
    """What the shared repo's branches held when last fetched, to tell what exists only in this copy."""

    def __init__(self, repo: Repo, remote: str, paper: str | None = None) -> None:
        self.repo = repo
        self.where = f"refs/remotes/{remote}/"
        self.tasks: set[tuple[str, str, int, str]] = set()
        self.records: set[tuple[str, str]] = set()
        for t in repo.trees([c for name, c in repo.remote if name.startswith(f"{remote}/")], paper).values():
            for pid, p in t.items():
                self.records.add((pid, p["key"]))
                for tid, task in repo.tasks(p).items():
                    self.tasks.add(self._task(pid, task))

    @staticmethod
    def _task(paper: str, t: dict[str, Any]) -> tuple[str, str, int, str]:
        return paper, t["id"], t["rev"], rp._hash([t.get(k) for k in tk.FIELDS if not (k == "text" and t.get("auto"))])

    def has_task(self, paper: str, t: dict[str, Any]) -> bool:
        return self._task(paper, t) in self.tasks

    def has_commit(self, commit: str) -> bool:
        return bool(self.repo.git("for-each-ref", "--count=1", f"--contains={commit}", self.where).strip())


def changes(repo: Repo) -> dict[str, dict[str, Any]]:
    """Per paper, the newest commit on any branch that changed its records (spec, ledger, panels, stages,
    runs; notes in markdown and task files don't count), per task file its newest commit, and where to
    read each traced figure as last committed."""
    def read() -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        raw = repo.git("log", "--branches", "--remotes", "--no-renames", "--format=%x01%at%x02%H%x02%s", "--name-only", "-z",
                       "--", *repo.paths()).decode(errors="replace")
        for block in raw.split("\x01")[1:]:
            head, *files = block.replace("\n", "\0").split("\0")
            at, sha, subject = head.split("\x02", 2)
            for f in files:
                base = next((b for b in repo.paths() if f.startswith(b + "/")), None)
                if base is None:
                    continue
                paper, _, rel = f[len(base) + 1:].partition("/")
                row = out.setdefault(paper, {"at": 0, "tasks": {}, "traces": {}})
                if base == repo.papers and rel.startswith(f"{TRACES_DIR}/") and rel.endswith(".json"):
                    if int(at) > row["traces"].get(rel, (0, ""))[0]:
                        row["traces"][rel] = (int(at), f"{sha}:{f}")
                if base == repo.papers and rel.startswith(f"{tk.TASKS_DIR}/"):
                    tid = Path(rel).stem
                    row["tasks"][tid] = max(row["tasks"].get(tid, 0), int(at))
                elif not rel.endswith(".md") and int(at) > row["at"]:
                    row.update({"at": int(at), "commit": sha[:10], "subject": subject})
        return out

    return _LOGS.get((repo.top, repo.papers, repo.runs, repo.state), read)


def _last_touched(repo: Repo, ref: Ref, paper: str) -> int:
    out = repo.git("log", "-1", "--format=%at", ref.commit, "--", *repo.paths(paper),
                   f":(exclude){repo.papers}/{paper}/{tk.TASKS_DIR}")
    return int(out) if out.strip() else 0


def newest_ref(repo: Repo, paper: str, refs: list[Ref], only: str | None = None) -> Ref | None:
    """The branch that speaks for the paper: most panels run, then changed last, then a checked-out one.
    ``only``: the paper the trees were read for, when that was one."""
    ran = {r: t[r.commit].get(paper, {}).get("ran", 0) for t in [repo.trees([r.commit for r in refs], only)] for r in refs}
    best = [r for r in refs if ran[r] == max(ran.values())]
    if len(best) < 2:
        return best[0] if best else None

    def pick() -> Ref:
        with ThreadPoolExecutor(8) as pool:
            at = dict(zip(best, pool.map(lambda r: _last_touched(repo, r, paper), best)))
        return max(best, key=lambda r: (at[r], r.path is not None, "/" not in r.label))

    return _LOGS.get((repo.top, repo.papers, repo.runs, paper, tuple((r.label, r.commit) for r in best)), pick)


def _at_commit(repo: Repo, project: Project, commit: str, paper: str, use: Callable[[Project], Any]) -> Any:
    """``use(project)`` on a throwaway copy of one paper's files as they are at ``commit``."""
    pre = f"{repo.prefix}/" if repo.prefix else ""
    want = [f"{pre}{CONFIG_NAME}", *repo.paths(paper)]
    found = repo.git("cat-file", "--batch-check", data="".join(f"{commit}:{w}\n" for w in want).encode()).decode().splitlines()
    have = [w for w, row in zip(want, found) if not row.endswith(" missing")]
    data = repo.git("archive", "--format=tar", commit, "--", *have)
    with tempfile.TemporaryDirectory(prefix="pawtrace-board-") as tmp:
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            tar.extractall(tmp, filter="data")
        root = Path(tmp) / repo.prefix
        cfg = yamlio.safe_load((root / CONFIG_NAME).read_text()) if (root / CONFIG_NAME).is_file() else project.cfg
        try:
            copy = Project(root, cfg or {})
            copy.copy_of = (repo.top, commit, repo.prefix)
            return use(copy)
        finally:
            forget_headers(Path(tmp))


# -- one paper ------------------------------------------------------------------------------


def _disk_key(project: Project, paper: str) -> str:
    """Changes when the paper's files in this checkout do (task files aside). A run record is always
    written as a new file, so its folder's time says enough."""
    out: list[Any] = []
    base = project.paper_dir(paper)
    for d, dirs, files in ((Path(a), b, c) for a, b, c in os.walk(base)):
        dirs[:] = sorted(x for x in dirs if x not in ("source", "figures", tk.TASKS_DIR) and not x.startswith("."))
        for f in sorted(files):
            if f.endswith(".md"):
                continue
            try:
                st = (d / f).stat()
            except OSError:
                continue
            out.append((str((d / f).relative_to(base)), st.st_mtime_ns, st.st_size, st.st_ino))
    runs = project.runs_dir / paper
    if runs.is_dir():
        out += sorted((p.name, p.stat().st_mtime_ns) for p in runs.iterdir() if p.is_dir())
    return rp._hash([str(project.root), project.config_path.stat().st_mtime_ns if project.config_path.exists() else 0, out])


def judge_again(project: Project, paper: str) -> list[dict[str, Any]]:
    """The paper's saved verdicts that no longer hold: the verdict each panel is shown by against the same
    run judged now (a mean always is). ``changed``: the result differs; without it only the gates or a reference changed since."""
    store, out = RunStore(project.runs_dir), []
    for pid in project.panel_ids(paper):
        sel = shown(project, pid, store)
        rec, saved = sel.run, sel.report
        if not rec or not saved or sel.mean or sel.carried:
            continue
        try:
            panel = Panel.load(project, pid)
            data = store.load(pid, rec["id"])["data"]
            now = panel.check(PanelData.from_json(data)).to_json()
        except Exception:  # noqa: BLE001 - a broken panel or file shows in lint
            continue
        edited = (rec["checks"][-1].get("gates_hash") or now.get("gates_hash")) != now.get("gates_hash")
        verdicts = [{g: bool(v.get("pass")) for g, v in (r.get("gates") or {}).items()} for r in (saved, now)]
        changed = verdicts[0] != verdicts[1]
        if changed or edited or sel.references_changed:
            out.append({"panel": pid, "run": rec["id"], "changed": changed,
                        "saved": [saved.get("n_passed"), saved.get("n_required")], "now": [now["n_passed"], now["n_required"]],
                        "why": "its gates were edited since" if edited
                        else f"reference {', '.join(sel.references_changed)} changed since" if sel.references_changed else "pawtrace, or a file its gates read, changed since"})
    return out


def out_of_date(project: Project, paper: str) -> dict[str, dict[str, Any]]:
    """:func:`judge_again` by panel, kept while the paper's files don't change."""
    rows = _PAPERS.get(("verdicts", paper, _disk_key(project, paper)), lambda: judge_again(project, paper))
    return {r["panel"]: r for r in rows}


def _facts(project: Project, paper: str, kinds: Iterable[str] = tk.AUTO_KINDS) -> dict[str, Any]:
    """What the paper's files in one place say is still open; ``kinds``: only what those computed tasks need."""
    from .digitize.guide import waiting_compare

    s = Paper(paper, project.paper_dir(paper)).summary()
    items = pv.collect(project, [paper])[0] if "plots" in kinds else []
    plots = [{"panel": it.panel, "name": it.name, "path": it.path} for it in pv.group_gates(items) if it.state == "pending"]
    return {"items": s["items"], "candidates": s["candidates"], "open_items": s["open_items"], "plots": plots,
            "compare": [{"panel": c["panel"], "name": c["figure"]} for c in waiting_compare(project, [paper])] if "compare" in kinds else [],
            "verdicts": judge_again(project, paper) if "recheck" in kinds else []}


NO_FACTS = {"items": 0, "candidates": 0, "open_items": [], "plots": [], "compare": [], "verdicts": []}


def _held_out(sc: dict[str, Any]) -> dict[str, Any]:
    """The panels outside the score that wait for a person's check of their figure values, when there are any."""
    return {"held": {"panels": sc["held_panels"], "gates": sc["held_gates"]}} if sc.get("held_panels") else {}


def _score(project: Project, paper: str, stage: str) -> dict[str, Any] | None:
    """The stage's runs in ``project``, judged now; None when nothing has run in it."""
    try:
        cur = rp.current(project, paper) or {}
        sc = rp.score(project, paper, stage, legacy=cur.get("base") is None)["score"]
    except (rp.StageError, ValueError, OSError, KeyError):  # shows in lint
        return None
    return {"passed": sc["gates_passed"], "required": sc["gates_required"], "run": sc["panels_run"], "panels": sc["panels"], **_held_out(sc)} \
        if sc["gates_required"] and sc["panels_run"] and not sc.get("unreadable") else None


@dataclass
class _View:
    """What one paper looks like from the checkout being shown."""

    project: Project
    repo: Repo | None
    paper: str
    here: str                       # this checkout's label
    refs: list[Ref]                 # the branches that hold the paper, this checkout's own left out
    blind: bool = False
    shared: Shared | None = None    # None: no shared repo to compare with, so nothing is marked
    only: bool = False              # the branches were read for this paper alone
    dirty: bool = False             # this checkout has changes to the paper's records that aren't committed

    def is_shared(self, ref: Ref | None) -> bool | None:
        """Whether the paper's records as they are on ``ref`` (None: here) are on a shared branch."""
        if self.shared is None or self.repo is None:
            return None
        commit = ref.commit if ref else self.repo.git("rev-parse", "HEAD").decode().strip()
        key = self.repo.tree(commit).get(self.paper, {}).get("key") if commit else None
        return not (ref is None and self.dirty) and (self.paper, key) in self.shared.records

    def files(self, ref: Ref) -> dict[str, str]:
        return self.repo.tree(ref.commit, self.paper if self.only else None).get(self.paper, {}).get("files", {}) if self.repo else {}

    def on(self, ref: Ref | None, what: str, use: Callable[[Project], Any]) -> Any:
        """``use(project)`` for this checkout (None), another worktree, or a branch's last commit."""
        if ref is None or ref.path is not None:
            proj = self.project if ref is None else Project.load(ref.path / CONFIG_NAME)
            return _PAPERS.get((what, self.paper, _disk_key(proj, self.paper)), lambda: use(proj))
        assert self.repo is not None
        return self.at(ref.commit, what, use)

    def at(self, commit: str, what: str, use: Callable[[Project], Any]) -> Any:
        repo = self.repo
        key = repo.tree(commit, self.paper if self.only else None).get(self.paper, {}).get("key")
        return _PAPERS.get((what, self.paper, repo.top, key), lambda: _at_commit(repo, self.project, commit, self.paper, use))


def _snapshots(v: _View) -> tuple[list[dict[str, Any]], list[str]]:
    """The paper's frozen snapshots on any branch, oldest first, and what's wrong with the others."""
    problems: list[str] = []
    here = {rp.snap_id(s): s for s in rp.snapshots(v.project, v.paper)}
    if v.repo is None:
        return [], ["snapshots need the project in git to count as frozen"] if here else []
    held: dict[str, dict[str, Any]] = {}
    for tag, commit in v.repo.tags:
        if tag.split("/")[1] != v.paper:
            continue
        for rel, blob in v.repo.tree(commit).get(v.paper, {}).get("files", {}).items():
            if rp._SNAP_FILE.match(Path(rel).name):
                rec = v.repo.yaml(blob)
                sid = rp.snap_id(rec)
                if rec.get("hash") == rp.record_hash(rec):
                    # later tags hold it too; its own says who froze it and when it was shared
                    if sid not in held or rec.get("tag") == tag:
                        held[sid] = {**rec, "_tag": tag, "_commit": commit}
                else:
                    problems.append(f"snapshot {sid} isn't what was frozen")
    loose = {sid for sid in here if sid not in held}
    problems += [f"snapshot {sid} has no tag here, so it isn't counted as frozen" for sid in sorted(loose)]
    snaps = sorted(held.values(), key=rp._order)
    if v.blind:
        snaps = [s for s in snaps if not rp._is_later(s)]
    return snaps, sorted(set(problems))


def counted(snaps: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """The one snapshot per stage that counts: the furthest stage's newest, and what it builds on, back
    to the start; a stage outside that chain, its newest. ``snaps``: oldest stage and freeze first."""
    out: dict[str, dict[str, Any]] = {}
    by_id = {rp.snap_id(s): s for s in snaps}
    s = snaps[-1] if snaps else None
    while s is not None and s.get("stage") not in out:
        out[str(s["stage"])] = s
        s = by_id.get(str(s.get("base") or ""))
    for s in snaps:
        if s["stage"] not in out or (rp.snap_id(out[s["stage"]]) not in _chain(snaps)):
            out[str(s["stage"])] = s
    return out


def _chain(snaps: list[dict[str, Any]]) -> set[str]:
    by_id, ids = {rp.snap_id(s): s for s in snaps}, set()
    s = snaps[-1] if snaps else None
    while s is not None and rp.snap_id(s) not in ids:
        ids.add(rp.snap_id(s))
        s = by_id.get(str(s.get("base") or ""))
    return ids


def _snap_score(s: dict[str, Any]) -> dict[str, Any] | None:
    sc = s.get("score") or {}
    return {"passed": sc.get("gates_passed", 0), "required": sc.get("gates_required", 0), "run": sc.get("panels_run", 0),
            "panels": sc.get("panels", 0), **_held_out(sc)} if sc.get("gates_required") or sc.get("held_panels") else None


def _stage_on(v: _View, ref: Ref | None) -> str | None:
    try:
        if ref is None:
            cur = rp.current(v.project, v.paper)
        else:
            blob = v.files(ref).get(f"{rp.STAGES_DIR}/{rp.CURRENT}")
            cur = v.repo.yaml(blob) if blob else None
        return str(cur["stage"]) if cur and cur.get("stage") else None
    except (rp.StageError, OSError, yaml.YAMLError):
        return None


def _entry_stage(e: dict[str, Any]) -> str | None:
    if e.get("stage"):
        return str(e["stage"])
    if e.get("source") == rp.SIMILAR or hints(e):
        return rp.SIMILAR
    return {"authors-code": rp.CODE, "author": "authors"}.get(str(e.get("source")))


def _cells(v: _View, home: Ref | None, facts: dict[str, Any], marks: dict[str, str]) -> tuple[dict[str, Any], list[str]]:
    snaps, problems = _snapshots(v)
    use = counted(snaps)
    where: list[Ref | None] = [None, *v.refs] if v.paper in v.project.papers() else list(v.refs)
    stages = {r: _stage_on(v, r) for r in where}
    entry_stages: set[str | None] = set()
    for r in where:
        if r is None:
            entry_stages |= {_entry_stage(e) for e in Paper(v.paper, v.project.paper_dir(v.paper)).entries}
        elif blob := v.files(r).get("ledger.yaml"):
            entry_stages |= {_entry_stage(e) for e in v.repo.yaml(blob).get("entries") or [] if isinstance(e, dict)}
    out: dict[str, Any] = {}
    for stage in rp.STAGE_ORDER:
        if v.blind and stage not in (rp.PAPER_ONLY, rp.SIMILAR):
            out[stage] = None
            continue
        if stage in use:
            s = use[stage]
            out[stage] = {"kind": "frozen", "label": rp.snap_label(s), "name": s.get("name"), "score": _snap_score(s), "tag": s["_tag"],
                          "at": s.get("frozen_at"), "shared": v.shared.has_commit(s["_commit"]) if v.shared else None, "others": [{"label": rp.snap_label(o), "score": _snap_score(o), "at": o.get("frozen_at")}
                                                              for o in snaps if o.get("stage") == stage and o is not s]}
            continue
        hand = [(t, c) for t, c in v.repo.tags if t.split("/")[1:3] == [v.paper, stage] and len(t.split("/")) == 4] if v.repo else []
        if hand:
            tag, commit = hand[-1]
            sc = v.at(commit, f"score:{stage}", lambda p, stage=stage: _score(p, v.paper, stage))
            if sc:
                out[stage] = {"kind": "tagged", "label": tag.split("/", 2)[2], "score": sc, "tag": tag, "shared": v.shared.has_commit(commit) if v.shared else None}
                continue
        on = [r for r in where if stages[r] == stage or (stage == rp.PAPER_ONLY and stages[r] is None)]
        ref = None if None in on else home if home in on else newest_ref(v.repo, v.paper, on) if on and v.repo else None
        sc = v.on(ref, f"score:{stage}", lambda p, stage=stage: _score(p, v.paper, stage)) if on else None
        if sc:
            out[stage] = {"kind": "live", "label": f"{stage}, not frozen", "score": sc, "branch": ref.label if ref else v.here, "shared": v.is_shared(ref)}
            continue
        word = marks.get(stage) or ("facts" if stage in entry_stages else "open" if stage in stages.values() and stage != rp.PAPER_ONLY
                                    else "read" if stage == rp.PAPER_ONLY and facts["items"] else None)
        out[stage] = {"kind": "word", "word": word, "marked": stage in marks} if word else None
    return out, problems


def _filled_elsewhere(v: _View) -> set[str]:
    """Items some branch's ledger fills: a gap closed on a branch isn't still to do."""
    out: set[str] = set()
    blobs = [b for r in v.refs if (b := v.files(r).get("ledger.yaml"))]
    if v.repo:
        v.repo.load(blobs)
    for blob in dict.fromkeys(blobs):
        if blob:
            out |= {str(e.get("item")) for e in v.repo.yaml(blob).get("entries") or [] if isinstance(e, dict) and e.get("status") in LIVE_ENTRY}
    return out


def _n(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _computed(facts: dict[str, Any], filled: set[str]) -> dict[str, dict[str, Any]]:
    """The tasks the records themselves say are open."""
    gaps = [i for i in facts["open_items"] if str(i) not in filled]
    moved = [x for x in facts["verdicts"] if x["changed"]]
    rows = {
        "plots": (len(facts["plots"]), _n(len(facts["plots"]), "plot to trace or check", "plots to trace or check"),
                  [f"{p['panel'].split('/', 1)[1]}: {p['name']}" for p in facts["plots"]]),
        "compare": (len(facts["compare"]), _n(len(facts["compare"]), "traced plot to compare with its gates", "traced plots to compare with their gates"),
                    [f"{p['panel'].split('/', 1)[1]}: {p['name']}" for p in facts["compare"]]),
        "gaps": (len(gaps), _n(len(gaps), "gap to fill", "gaps to fill"), [str(g) for g in gaps]),
        "candidates": (facts["candidates"], _n(facts["candidates"], "extracted item to check against the paper", "extracted items to check against the paper"), []),
        "recheck": (len(moved), _n(len(moved), "saved verdict to check again", "saved verdicts to check again"),
                    [f"{x['panel'].split('/', 1)[1]}: saved {x['saved'][0]}/{x['saved'][1]}, the same run now {x['now'][0]}/{x['now'][1]} ({x['why']})" for x in moved]),
    }
    return {f"{tk.AUTO}{k}": {"id": f"{tk.AUTO}{k}", "auto": k, "text": text, "n": n, "list": what, "owner": None, "status": "open",
                              "rev": 0, "history": [], "at": None, "updated": None, "by": None}
            for k, (n, text, what) in rows.items() if n}


# -- the project's own grouping -----------------------------------------------------------------


def grouping(project: Project) -> dict[str, Any]:
    """``overview:`` of pawtrace.yaml, checked: ``{by, fold, papers: {id: {...}}, problems}``."""
    raw = project.cfg.get("overview")
    problems: list[str] = []
    if raw is not None and not isinstance(raw, dict):
        problems.append("overview: should be a mapping")
    raw = raw if isinstance(raw, dict) else {}
    fold = raw.get("fold") or []
    papers: dict[str, dict[str, Any]] = {}
    listed = raw.get("papers") or {}
    if not isinstance(listed, dict):
        problems.append("overview.papers: should be a mapping from paper id to its name, role and runs_on")
        listed = {}
    for pid, e in listed.items():
        e = {} if e is None else e
        if not isinstance(e, dict):
            problems.append(f"overview.papers.{pid}: should be a mapping")
            continue
        on = e.get("runs_on")
        if on is not None and not isinstance(on, str):
            problems.append(f"overview.papers.{pid}.runs_on: one paper's id, or a name")
            on = None
        marks = {}
        for stage, word in (e.get("marks") or {}).items() if isinstance(e.get("marks") or {}, dict) else ():
            if stage in rp.STAGE_ORDER and _MARK.match(str(word)):
                marks[stage] = str(word)
            else:
                problems.append(f"overview.papers.{pid}.marks.{stage}: a stage and a short word (no numbers: scores come from records)")
        papers[str(pid)] = {"name": str(e.get("name") or pid), "cite": str(e["cite"]) if e.get("cite") else None,
                            "role": str(e["role"]) if e.get("role") else None,
                            "runs_on": on or None,
                            "confirmed": e.get("confirmed") is not False, "with": [str(x) for x in e.get("with") or []], "marks": marks}
    return {"by": str(raw["by"]) if raw.get("by") else None, "fold": [str(x) for x in (fold if isinstance(fold, list) else [fold])],
            "papers": papers, "problems": problems}


def _groups(cfg: dict[str, Any], papers: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Papers under what they run on, in the config's order: ``(groups, folded roles)``."""
    folded: dict[str, list[str]] = {}
    groups: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
    hosts = {p["runs_on"] for p in papers.values() if p["runs_on"]}
    for pid, p in papers.items():
        if p["role"] in cfg["fold"] and pid not in hosts:
            folded.setdefault(p["role"], []).append(pid)
            continue
        host = p["runs_on"] or (pid if pid in hosts or pid in cfg["papers"] else "")
        g = groups.setdefault(host, {"id": host, "paper": host if host in papers else None,
                                     "name": papers[host]["name"] if host in papers else host, "papers": []})
        if pid != host:
            g["papers"].append(pid)
    rest = groups.pop("", None)
    return [*groups.values(), *([{**rest, "name": ""}] if rest else [])], [{"role": r, "papers": ids} for r, ids in folded.items()]


# -- the whole overview ---------------------------------------------------------------------------


def _task_copies(project: Project, repo: Repo | None, here: str, paper: str | None = None) -> list[tuple[str, dict[str, dict[str, dict[str, Any]]]]]:
    """Every checkout's and branch's task files: ``[(label, {paper: {id: task}})]``, this checkout first.
    ``paper``: only that one's."""
    def disk(papers_dir: Path) -> dict[str, dict[str, dict[str, Any]]]:
        folders = [papers_dir / paper / tk.TASKS_DIR] if paper else sorted(papers_dir.glob(f"*/{tk.TASKS_DIR}"))
        return {d.parent.name: tk.read_dir(d) for d in folders if d.is_dir()}

    out = [(here, disk(project.papers_dir))]
    if repo is None:
        return out
    trees = repo.trees([r.commit for r in repo.refs], paper)
    repo.load(b for t in trees.values() for p in t.values() for f, b in p["files"].items() if f.startswith(f"{tk.TASKS_DIR}/"))
    rel = project.papers_dir.relative_to(project.root) if project.papers_dir.is_relative_to(project.root) else None
    for ref in repo.refs:
        if ref.path is not None and rel is not None and ref.path.resolve() != project.root:
            out.append((ref.label, disk(ref.path / rel)))
        out.append((ref.label, {pid: found for pid, p in trees[ref.commit].items() if (found := repo.tasks(p))}))
    return out


def _here(project: Project, repo: Repo | None) -> str:
    root = project.root
    return next((r.label for r in repo.refs if r.path is not None and r.path.resolve() == root), root.name) if repo else root.name


def _blind(project: Project, paper: str) -> bool:
    try:
        cur = rp.current(project, paper)
        return bool(cur and rp._in_blind_pass(project, paper, cur))
    except (rp.StageError, ValueError, OSError):
        return False


def _ago(iso: Any) -> float:
    try:
        t = datetime.fromisoformat(str(iso))
        return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return 0.0


def _merged(copies: list[tuple[str, dict[str, Any]]], paper: str) -> dict[str, dict[str, Any]]:
    return tk.newest((label, t[paper]) for label, t in copies if paper in t)


# What a computed task's file says about it: who has it, and what they added.
_KEPT = ("owner", "detail", "blocks", "waits_on", "link", "agent", "rev", "at", "updated", "by", "history", "branch")


def _paper_tasks(v: _View, copies: list[tuple[str, dict[str, Any]]], facts: dict[str, Any], log: dict[str, Any]) -> list[dict[str, Any]]:
    kept = _merged(copies[:1] if v.blind else copies, v.paper)
    auto = _computed(facts, _filled_elsewhere(v) if facts["open_items"] and not v.blind else set())
    for tid, t in kept.items():
        if tid in auto and not t.get("broken"):
            auto[tid] = {**auto[tid], **{k: t.get(k) for k in _KEPT}}
    hand = [t for t in kept.values() if t.get("broken") or not t.get("auto")]
    for t in hand:
        # written (or last changed) before the records moved; a commit of the task itself counts as a look at it
        seen = max(_ago(t.get("updated") or t.get("at")), log.get("tasks", {}).get(t["id"], 0))
        if t["status"] == "open" and not t.get("broken") and log.get("at", 0) > seen:
            t["maybe_old"] = {"at": datetime.fromtimestamp(log["at"], timezone.utc).isoformat(timespec="seconds"),
                              "commit": log["commit"], "subject": log["subject"]}
    if v.shared:
        for t in [*hand, *auto.values()]:
            if t["rev"] and not t.get("broken"):  # a computed task nobody took has no file to share
                t["shared"] = v.shared.has_task(v.paper, t)
    return tk.rank([*auto.values(), *hand])


def _dirty(repo: Repo, project: Project) -> dict[str, float]:
    """When records changed in this checkout without a commit yet, by paper."""
    out: dict[str, float] = {}
    r = subprocess.run(["git", "-C", str(repo.top), "--no-optional-locks", "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--", *repo.paths()],
                       capture_output=True, text=True, timeout=60)
    for row in r.stdout.split("\0"):
        f = row[3:]
        base = next((b for b in repo.paths() if f.startswith(b + "/")), None)
        if base is None or f.endswith(".md"):
            continue
        paper, _, rel = f[len(base) + 1:].partition("/")
        if rel.startswith(f"{tk.TASKS_DIR}/"):
            continue
        try:
            out[paper] = max(out.get(paper, 0), (repo.top / f).stat().st_mtime)
        except OSError:  # deleted
            pass
    return out


def stamp(project: Project) -> str:
    """Changes when anything the overview shows does: this checkout's records, every branch and tag, the
    other worktrees' tasks, claims. Cheap enough to ask for every second or two."""
    out: list[Any] = []

    def add(p: Path) -> None:
        try:
            st = p.stat()
            out.append((str(p), st.st_mtime_ns, st.st_size))
        except OSError:
            pass

    add(project.config_path)
    for f in pp.people_dir(project).glob("*.yaml"):
        add(f)
    out += [(p, _disk_key(project, p)) for p in _paper_folders(project)]
    common, worktrees = _git_places(project)
    folders = {project.papers_dir}
    if common is not None:
        for f in ("packed-refs", "HEAD", "FETCH_HEAD"):
            add(common / f)
        for d, _, files in ((Path(a), b, c) for a, b, c in os.walk(common / "refs")):
            add(d)
            for f in files:
                add(d / f)
        rel = project.papers_dir.relative_to(project.root) if project.papers_dir.is_relative_to(project.root) else None
        folders |= {w / rel for w in worktrees} if rel else set()
    for papers in sorted(folders):
        for d in papers.glob(f"*/{tk.TASKS_DIR}"):
            add(d)
            for f in d.glob("*.yaml"):
                add(f)
        if papers != project.papers_dir:  # a paper may be shown from there: its spec, ledger and panels
            for f in (*papers.glob("*/*.yaml"), *papers.glob("*/panels/*.yaml"), *papers.glob("*/stages/*.yaml"), *papers.glob(f"*/{TRACES_DIR}"), *papers.glob(f"*/{TRACES_DIR}/**/*.json")):
                add(f)
            if project.runs_dir.is_relative_to(project.root):  # its runs too: a record is a new file in its panel's folder
                for f in (papers.parents[len(rel.parts) - 1] / project.runs_dir.relative_to(project.root)).glob("*/*"):
                    add(f)
    for f in cl.claims_dir(project).glob("*/*.yaml") if common is not None or (project.root / ".pawtrace-claims").is_dir() else ():
        add(f)
    return rp._hash(out)


def _paper_folders(project: Project) -> list[str]:
    try:
        return sorted(p.name for p in project.papers_dir.iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        return []


_PLACES = _Cache(64)


def _git_places(project: Project) -> tuple[Path | None, list[Path]]:
    """(the repo's shared git folder, the project's folder in each worktree), asked of git again only when
    a worktree comes or goes."""
    def common() -> Path | None:
        if git_top(project.root) is None:
            return None
        r = subprocess.run(["git", "-C", str(project.root), "rev-parse", "--path-format=absolute", "--git-common-dir"], capture_output=True, text=True, timeout=20)
        return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None

    dot = next((d / ".git" for d in (project.root, *project.root.parents) if (d / ".git").exists()), None)
    where = _PLACES.get(("common", project.root, dot), common)
    if where is None:
        return None, []
    try:
        seen = (where / "worktrees").stat().st_mtime_ns
    except OSError:
        seen = 0

    def trees() -> list[Path]:
        top = git_top(project.root)
        pre = project.root.relative_to(top).as_posix() if top else "."
        return [p for p, _ in _worktrees(top, "" if pre == "." else pre).values()] if top else []

    return where, _PLACES.get(("trees", project.root, seen), trees)


def collect(project: Project, me: str | None = None) -> dict[str, Any]:
    """Everything the overview shows, for ``me`` (whose tasks are "you")."""
    key = stamp(project)
    out = _BOARDS.get((project.root, key), lambda: _collect(project))
    papers = {pid: {**p, "tasks": tk.for_viewer(p["tasks"], me)} for pid, p in out["papers"].items()}
    # who has a panel claimed runs out by the clock, not by a file change
    live: dict[str, list[dict[str, Any]]] = {}
    for c in cl.list_claims(project) if project.modules().get("panel-claims") else ():
        if c["state"] == "live":
            live.setdefault(c["panel"].split("/", 1)[0], []).append({k: c.get(k) for k in ("panel", "by", "task", "claimed_at")})
    for pid, p in papers.items():
        p["claims"] = [c for x in (pid, *p["with"]) for c in live.get(x, [])]
    since = datetime.now(timezone.utc) - timedelta(days=RECENT_DAYS)
    return {**out, "me": me, "papers": papers, "recent": [r for r in out["recent"] if datetime.fromisoformat(r["at"]) >= since]}


@dataclass
class _Read:
    """What an overview or a task list starts from: the branches, the papers in order, the task files."""

    project: Project
    repo: Repo | None
    here: str
    mine: list[str]                 # the papers in this checkout
    held: dict[str, list[Ref]]      # the other branches that hold each paper
    order: list[tuple[str, dict[str, Any]]]  # (paper, its grouping), one per row
    everything: list[str]
    copies: list[tuple[str, dict[str, Any]]]
    log: dict[str, Any]
    shared: Shared | None
    dirty: dict[str, float]
    cfg: dict[str, Any]
    only: bool

    def views(self, pid: str, conf: dict[str, Any]) -> Iterable[tuple[_View, Ref | None]]:
        """Each paper of a row, and the branch that speaks for it (None: this checkout)."""
        for one in (pid, *(x for x in conf["with"] if x in self.everything)):
            blind = one in self.mine and _blind(self.project, one)
            refs = [] if blind else self.held.get(one, [])
            v = _View(self.project, self.repo, one, self.here, refs, blind, self.shared, self.only, one in self.dirty)
            yield v, None if one in self.mine else newest_ref(self.repo, one, refs, one if self.only else None)

    def tasks(self, v: _View, facts: dict[str, Any]) -> list[dict[str, Any]]:
        return [{**t, "paper": v.paper} for t in _paper_tasks(v, self.copies, facts, {} if v.blind else self.log.get(v.paper, {}))]


PLAIN = {"cite": None, "role": None, "runs_on": None, "confirmed": True, "with": [], "marks": {}}


def _held(project: Project, repo: Repo, paper: str | None = None) -> dict[str, list[Ref]]:
    """The branches that hold each paper, this checkout's own aside: its files on disk speak for it."""
    out: dict[str, list[Ref]] = {}
    refs = [r for r in repo.refs if r.path is None or r.path.resolve() != project.root]
    trees = repo.trees([r.commit for r in refs], paper)
    for r in refs:
        for pid, t in trees[r.commit].items():
            if "spec.yaml" in t["files"]:
                out.setdefault(pid, []).append(r)
    return out


def _read(project: Project, paper: str | None = None) -> _Read:
    """``paper``: read the branches for that one alone."""
    with ThreadPoolExecutor(4) as pool:  # three git questions that don't wait for each other
        repo = open_repo(project)
        jobs = (pool.submit(changes, repo), pool.submit(_dirty, repo, project), pool.submit(vs.shared_here, project, repo.top)) if repo else None
        here = _here(project, repo)
        copies = _task_copies(project, repo, here, paper)
        held = _held(project, repo, paper) if repo else {}
        log, dirty, remote = (j.result() for j in jobs) if jobs else ({}, {}, None)
    mine = [p for p in project.papers() if paper in (None, p)]
    for pid, at in dirty.items():
        row = log.get(pid) or {"at": 0, "tasks": {}}
        if at > row["at"]:
            log = {**log, pid: {**row, "at": at, "commit": None, "subject": f"not committed yet, in {here}"}}
    cfg = grouping(project)
    everything = [*mine, *sorted(set(held) - set(mine))]
    if paper is None:
        joined = {x for p in cfg["papers"].values() for x in p["with"]}
        rows = [p for p in cfg["papers"] if p in everything] + [p for p in everything if p not in cfg["papers"] and p not in joined]
        order = [(p, cfg["papers"].get(p) or {"name": p, **PLAIN}) for p in rows]
    else:
        order = [(p, {"name": p, **PLAIN}) for p in everything]
    return _Read(project, repo, here, mine, held, order, everything, copies, log,
                 Shared(repo, remote, paper) if repo and remote else None, dirty, cfg, paper is not None)


# -- done recently ---------------------------------------------------------------------------------------

RECENT_DAYS = 30
RECENT_MAX = 60
TOGETHER = 3600   # seconds between two things one person did on a paper that make them one line


def _trace_events(doc: Any, name: str) -> list[dict[str, Any]]:
    """Who traced a figure and who checked it, as its file says (:func:`pawtrace.provenance.file_record`).
    What an agent read off a figure isn't a trace; it counts once a person has checked it."""
    meta = doc.get("meta") if isinstance(doc, dict) else None
    made, seen = ((meta or {}).get(k) for k in ("digitization", "review")) if isinstance(meta, dict) else (None, None)
    out = []
    # saving a check writes the checker in as the maker too, so a figure with one only says who checked it
    if not isinstance(seen, dict) and isinstance(made, dict) and made.get("by") == "human" and made.get("date"):
        out.append({"at": str(made["date"]), "who": made.get("name"), "verb": "traced", "what": name})
    if isinstance(seen, dict) and seen.get("complete", True) and seen.get("reviewed_by") == "human" and seen.get("date"):
        out.append({"at": str(seen["date"]), "who": seen.get("name"), "verb": "checked", "what": name})
    return out


def _traces(rd: "_Read", papers_dirs: list[Path]) -> dict[str, list[dict[str, Any]]]:
    """Each paper's traced and checked figures: this checkout's files, the other worktrees', and what was last
    committed on any branch."""
    out: dict[str, list[dict[str, Any]]] = {}

    def read(text: str, name: str) -> list[dict[str, Any]]:
        try:
            return _trace_events(json.loads(text), name)
        except ValueError:
            return []

    blind = {p for p in rd.mine if _blind(rd.project, p)}
    for i, folder in enumerate(papers_dirs):
        for f in folder.glob(f"*/{TRACES_DIR}/**/*.json"):
            paper, name = f.relative_to(folder).parts[0], f.relative_to(folder / f.relative_to(folder).parts[0] / TRACES_DIR).with_suffix("").as_posix()
            if i and paper in blind:
                continue
            try:
                st = f.stat()
                found = _BLOBS.get(("trace", f, st.st_mtime_ns, st.st_size, st.st_ino), lambda f=f, name=name: read(f.read_text(encoding="utf-8"), name))
            except (OSError, UnicodeDecodeError):
                continue
            out.setdefault(paper, []).extend(found)
    if rd.repo is not None:
        where = {at: (paper, rel) for paper, row in rd.log.items() if paper not in blind for rel, (_, at) in row.get("traces", {}).items()}
        new = [at for at in where if (rd.repo.top, "trace", at) not in _BLOBS.data]
        got = rd.repo.objects(new)
        for at, (paper, rel) in where.items():
            name = rel.removeprefix(f"{TRACES_DIR}/").removesuffix(".json")
            out.setdefault(paper, []).extend(_BLOBS.get((rd.repo.top, "trace", at),
                                                        lambda at=at, name=name: read(got[at][2].decode(errors="replace"), name) if at in got else []))
    return out


def _task_events(tasks: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Tasks finished, and taken by whoever still has them, from what each change to them replaced."""
    out = []
    for t in tasks:
        if t.get("broken"):
            continue
        text = t.get("text") or KIND_WORDS.get(str(t.get("auto")), str(t.get("auto")))
        for verb, was in (("finished", {"status": "open"}), ("took", {"owner": None})):
            if (t["status"] == "done") != (verb == "finished") or (verb == "took" and not t.get("owner")):
                continue
            rows = [h for h in t["history"] if isinstance(h.get("was"), dict) and all(k in h["was"] and h["was"][k] == x for k, x in was.items())]
            if rows and rows[-1].get("at"):
                by, agent = rows[-1].get("by"), rows[-1].get("agent")
                if verb == "took" and not tk.same(by, t["owner"]):  # written under the agent's own name
                    by, agent = t["owner"], agent or by
                out.append({"at": str(rows[-1]["at"]), "who": by, "agent": agent, "verb": verb, "what": text})
    return out


KIND_WORDS = {"plots": "plots to trace or check", "compare": "traced plots to compare", "gaps": "gaps to fill",
              "candidates": "extracted items to check", "recheck": "saved verdicts to check again"}


def _freeze_events(snaps: list[dict[str, Any]], names: dict[str, str]) -> list[dict[str, Any]]:
    """Each freeze with its score, and the score of the freeze before it in the same stage. Both were recorded
    when they were frozen, so nothing is judged again. ``names``: who git says made each tag; the snapshot's
    ``actor`` is the agent that froze it, when it says."""
    out: list[dict[str, Any]] = []
    last: dict[str, dict[str, Any]] = {}
    for s in sorted(snaps, key=lambda s: str(s.get("frozen_at") or "")):
        now, was = _snap_score(s), last.get(rp.stage_label(s))
        last[rp.stage_label(s)] = now
        if s.get("frozen_at"):
            out.append({"at": str(s["frozen_at"]), "who": names.get(s["_tag"]), "agent": s.get("actor"), "verb": "froze", "what": rp.snap_label(s),
                        "score": now, "was": was if was and now and (was["passed"], was["required"], bool(was["run"])) != (now["passed"], now["required"], bool(now["run"])) else None})
    return out


def _together(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Newest first, one line for what one person did on one paper with no long pause: ``{at, paper, who, agent,
    done: [{verb, what, score?, was?}]}``. The same thing seen on two branches counts once."""
    lines: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for e in sorted(events, key=lambda e: _ago(e["at"]), reverse=True):
        at = _ago(e["at"])
        same = (e["paper"], e["verb"], e["what"], at)
        if not at or same in seen:
            continue
        seen.add(same)
        item = {k: e[k] for k in ("verb", "what", "score", "was") if e.get(k) is not None}
        line = next((x for x in lines if (x["paper"], x["who"], x["agent"]) == (e["paper"], e.get("who"), e.get("agent")) and x["_from"] - at <= TOGETHER), None)
        if line:
            line["done"].append(item)
            line["_from"] = at
        else:
            lines.append({"at": datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds"), "paper": e["paper"], "who": e.get("who"),
                          "agent": e.get("agent"), "done": [item], "_from": at})
    return [{k: v for k, v in x.items() if k != "_from"} for x in lines[:RECENT_MAX]]


def _recent(rd: "_Read") -> list[dict[str, Any]]:
    """What got done lately, from what's on disk: finished and taken tasks, freezes, figures traced or checked."""
    events: list[dict[str, Any]] = []
    names: dict[str, str] = {}
    folders = [rd.project.papers_dir]
    if rd.repo is not None:
        # an annotated tag says who tagged, a plain one only who made its commit
        for row in rd.repo.git("for-each-ref", "--format=%(refname:strip=2)%00%(taggername)%00%(authorname)", f"refs/tags/{rp.TAG_PREFIX}").decode(errors="replace").splitlines():
            tag, tagger, author = (row.split("\0") + ["", ""])[:3]
            names[tag] = tagger or author
        if rd.project.papers_dir.is_relative_to(rd.project.root):
            rel = rd.project.papers_dir.relative_to(rd.project.root)
            folders += [r.path / rel for r in rd.repo.refs if r.path is not None and r.path.resolve() != rd.project.root]
    logins = {str(c["github"]).casefold(): c["name"] for c in pp.cards(rd.project) if c.get("github")}  # git often knows only the login
    names = {t: logins.get(n.casefold(), n) for t, n in names.items()}
    traces = {}
    for paper, found in _traces(rd, folders).items():  # saved again, or an older copy on a branch: the newest counts
        last = {(e["verb"], e["what"]): e for e in sorted(found, key=lambda e: _ago(e["at"]))}
        traces[paper] = list(last.values())
    for pid, conf in rd.order:
        for v, _home in rd.views(pid, conf):
            kept = _merged(rd.copies[:1] if v.blind else rd.copies, v.paper)
            for e in (*_task_events(kept.values()), *_freeze_events(_snapshots(v)[0], names), *traces.get(v.paper, [])):
                events.append({**e, "paper": pid})
    return _together(events)


def _collect(project: Project) -> dict[str, Any]:
    rd = _read(project)
    if rd.repo is not None:  # the scores read every tag's snapshots and every branch's stages too
        trees = rd.repo.trees({r.commit for r in rd.repo.refs} | {c for _, c in rd.repo.tags})
        rd.repo.load(b for t in trees.values() for p in t.values() for b in p["files"].values())
    problems = [*rd.cfg["problems"], *(f"overview.papers.{p}: no such paper on any branch" for p in rd.cfg["papers"] if p not in rd.everything)]
    people = pp.cards(project)
    problems += [x for c in people for x in c["problems"]]
    papers: dict[str, dict[str, Any]] = {}
    for pid, conf in rd.order:
        row: dict[str, Any] | None = None
        for v, home in rd.views(pid, conf):
            one = v.paper
            try:
                facts = v.on(home, "facts", lambda p, one=one: _facts(p, one))
                cells, wrong = _cells(v, home, facts, conf["marks"])
                broken = None
            except Exception as exc:  # noqa: BLE001 - one broken paper mustn't take the page down
                facts, cells, wrong, broken = NO_FACTS, {s: None for s in rp.STAGE_ORDER}, [], f"{type(exc).__name__}: {exc}"
            part = {"cells": cells, "tasks": rd.tasks(v, facts), "verdicts": facts["verdicts"],
                    "problems": [*wrong, *([broken] if broken else [])], "branch": home.label if home else None}
            if row is None:
                title = str((Paper(one, project.paper_dir(one)).spec.get("paper") or {}).get("title") or "") if one in rd.mine and not broken else ""
                row = {"id": pid, "title": title, **conf, **part, "blind": v.blind}
            else:
                row["cells"] = {s: row["cells"][s] or c for s, c in cells.items()}
                row.update({k: [*row[k], *part[k]] for k in ("verdicts", "problems")})
                row["tasks"] = tk.rank([*row["tasks"], *part["tasks"]])
        papers[pid] = row
    groups, folded = _groups(rd.cfg, papers)
    return {"project": project.name, "title": project.title, "by": rd.cfg["by"], "stages": list(rp.STAGE_ORDER), "here": rd.here,
            "papers": {pid: {k: v for k, v in p.items() if k != "runs_on"} for pid, p in papers.items()}, "groups": groups, "folded": folded, "problems": problems,
            "recent": _recent(rd),
            "people": [{k: v for k, v in c.items() if k != "problems"} for c in people if c["name"]]}


# -- tasks alone: no scores, and one paper's files when one paper is asked about ----------------------


def all_tasks(project: Project, me: str | None = None, paper: str | None = None) -> list[dict[str, Any]]:
    """Every paper's tasks (or one's), in the overview's order. Nothing is scored for it."""
    rd = _read(project, paper)
    if paper is not None and not rd.everything:
        raise tk.TaskError(f"no paper {paper!r}")
    out = []
    for pid, conf in rd.order:
        rows = []
        for v, home in rd.views(pid, conf):
            try:
                facts = v.on(home, "facts", lambda p, one=v.paper: _facts(p, one))
            except Exception:  # noqa: BLE001 - a broken paper shows on the overview; its written tasks still list
                facts = NO_FACTS
            rows += rd.tasks(v, facts)
        out += tk.rank(rows)
    return tk.for_viewer(out, me)


def _computed_task(project: Project, repo: Repo | None, here: str, paper: str, kind: str) -> dict[str, dict[str, Any]]:
    """One paper's computed task of one kind, if its records say there's anything to do."""
    blind = paper in project.papers() and _blind(project, paper)
    refs = _held(project, repo, paper).get(paper, []) if repo and not blind else []
    home = None if paper in project.papers() else newest_ref(repo, paper, refs, paper) if repo else None
    if home is None and paper not in project.papers():
        return {}
    v = _View(project, repo, paper, here, refs, blind, only=True)
    try:
        facts = v.on(home, f"facts:{kind}", lambda p: _facts(p, paper, (kind,)))
    except Exception as exc:  # noqa: BLE001 - refused like any other change, with what's wrong
        raise tk.TaskError(f"{paper}'s records can't be read ({type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}); see `pawtrace lint {paper}`") from exc
    found = _computed(facts, _filled_elsewhere(v) if kind == "gaps" and facts["open_items"] and not blind else set())
    return {tid: t for tid, t in found.items() if t["auto"] == kind}


def paper_tasks(project: Project, paper: str, kind: str | None = None) -> Callable[[], dict[str, dict[str, Any]]]:
    """``read`` for :func:`pawtrace.tasks.change`: the paper's task files as they are now on every branch, and
    with ``kind`` that computed task."""
    def read() -> dict[str, dict[str, Any]]:
        repo = open_repo(project)
        if paper not in project.papers() and (Path(paper).name != paper or not (repo and _held(project, repo, paper))):
            return {}  # the name may come from a request: only a paper's own folder is read or written
        here = _here(project, repo)
        blind = paper in project.papers() and _blind(project, paper)
        copies = _task_copies(project, repo, here, paper)
        tasks = _merged(copies[:1] if blind else copies, paper)
        if kind and not tasks.get(f"{tk.AUTO}{kind}", {}).get("broken"):
            kept = tasks.pop(f"{tk.AUTO}{kind}", {})  # who has it; whether there's anything to do is up to the records
            for tid, t in _computed_task(project, repo, here, paper, kind).items():
                tasks[tid] = {**t, **{k: x for k, x in kept.items() if k in _KEPT}}
        return tasks

    return read


def known_papers(project: Project) -> set[str]:
    """Every paper with a spec, on any branch."""
    repo = open_repo(project)
    return {*project.papers(), *(_held(project, repo) if repo else ())}


def resolve(project: Project, ref: str, paper: str | None = None) -> tuple[str, str]:
    """``(paper, task id)`` from ``<paper>/<id>``, an id, or the start of one, when only one fits.
    Computed tasks go by their kind too: ``<paper>/plots``."""
    head, sep, tail = ref.partition("/")
    paper, want = (head, tail) if sep else (paper, ref)
    if paper is not None and paper in project.papers():
        # named in full: changing it reads its newest copy anyway
        if want.removeprefix(tk.AUTO) in tk.AUTO_KINDS:
            return paper, f"{tk.AUTO}{want.removeprefix(tk.AUTO)}"
        if tk._ID.match(want) and not want.startswith(tk.AUTO) and (tk.tasks_dir(project, paper) / f"{want}.yaml").is_file():
            return paper, want
    if want and any(f"{tk.AUTO}{k}".startswith(want) or k == want for k in tk.AUTO_KINDS):
        rows = [(t["paper"], t["id"], t.get("auto")) for t in all_tasks(project, paper=paper)]
    else:
        repo = open_repo(project)
        papers = [p for p in {*project.papers(), *(_held(project, repo, paper) if repo else ())} if paper in (None, p)]
        copies = _task_copies(project, repo, _here(project, repo), paper)
        rows = [(p, t["id"], None) for p in sorted(papers)
                for t in _merged(copies[:1] if p in project.papers() and _blind(project, p) else copies, p).values() if t.get("broken") or not t.get("auto")]
    exact = [r for r in rows if want in (r[1], r[2])]
    hits = exact or [r for r in rows if want and r[1].startswith(want)]
    if len(hits) != 1:
        raise tk.TaskError(f"no task {ref!r} (`pawtrace task list`)" if not hits
                           else f"{ref!r} fits several: {', '.join(f'{p}/{t}' for p, t, _ in hits[:6])}")
    return hits[0][:2]


def edit(project: Project, paper: str, tid: str, action: str, **kw: Any) -> dict[str, Any]:
    """:func:`pawtrace.tasks.change` on the newest copy of a task, whichever branch it's on."""
    kind = tid.removeprefix(tk.AUTO) if tid.startswith(tk.AUTO) else None
    return tk.change(project, paper, tid, paper_tasks(project, paper, kind if kind in tk.AUTO_KINDS else None), action, **kw)


# -- as text --------------------------------------------------------------------------------------


def cell_text(c: dict[str, Any] | None) -> str:
    """``18/20`` frozen, ``~4/6`` not frozen, a word, or a dash."""
    if not c:
        return "-"
    if c["kind"] == "word":
        return c["word"]
    sc = c.get("score")
    held = f" +{sc['held']['gates']} held" if sc and sc.get("held") else ""
    return ("" if c["kind"] == "frozen" else "~") + (f"{sc['passed']}/{sc['required']}" if sc and sc["run"] else "no run") + held


def task_line(t: dict[str, Any], paper: bool = True) -> str:
    who = t["owner"] if t["who"] == "other" else t["who"]
    notes = [t.get("detail"), f"blocks {t['blocks']}" if t.get("blocks") else None, f"after {t['waits_on']}" if t.get("waits_on") and t["who"] not in (tk.AUTHORS, tk.JOB) else None,
             t.get("link"), f"untouched since {t['updated'][:10]}" if t.get("quiet") else None,
             "not shared yet" if t.get("shared") is False else None,
             "records changed since" if t.get("maybe_old") else None,
             f"changed apart on {', '.join(a['branch'] for a in t['also'])}" if t.get("also") else None]
    return f"  [{'x' if t['status'] == 'done' else ' '}] {(t['paper'] + '/') if paper else ''}{t['id']}  ({who})  {t['text']}" \
        + "".join(f" · {n}" for n in notes if n)


def render(data: dict[str, Any]) -> str:
    """The overview for a terminal: every paper's scores (``~``: not frozen) and open tasks."""
    lines = [data["title"], ""]
    wide = max((len(p["name"]) + len(p["cite"] or "") + 5 for p in data["papers"].values()), default=10)
    cols = max([14, *(len(cell_text(c)) + 2 for p in data["papers"].values() for c in p["cells"].values())])
    lines.append(" " * (wide + 2) + "".join(f"{s:<{cols}}" for s in data["stages"]))

    def row(pid: str, pad: str) -> None:
        p = data["papers"][pid]
        name = pad + p["name"] + (f" · {p['cite']}" if p["cite"] else "")
        lines.append(f"{name:<{wide + 2}}" + "".join(f"{cell_text(p['cells'][s]):<{cols}}" for s in data["stages"]))
        lines.extend("  " + task_line(t) for t in p["tasks"] if t["status"] == "open")

    for g in data["groups"]:
        if g["paper"]:
            row(g["paper"], "")
        elif g["name"]:
            lines.append(g["name"])
        for pid in g["papers"]:
            row(pid, "  " if g["name"] else "")
    for f in data["folded"]:
        lines.append(f"{f['role']}: " + ", ".join(data["papers"][x]["name"] for x in f["papers"]))
    lines += [f"! {x}" for x in data["problems"]]
    return "\n".join(lines)
