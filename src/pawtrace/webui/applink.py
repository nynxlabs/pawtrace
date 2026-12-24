"""Commands from outside to the desktop app that shows this server (``docs/api.md`` § The desktop app).

The app keeps one ``GET /api/app/events`` stream open. ``POST /api/app/open`` (``pawtrace open``) puts a
command on it and waits for the app's ``POST /api/app/answer``, so the caller learns what really
opened. With several apps on one server the newest connection gets the command. Everything is in
memory; pages are named by path, never by content.
"""
from __future__ import annotations

import queue
import re
import secrets
import threading
from typing import Any, Callable

from ..localweb import BadRequest

SCHEME = "pawtrace:"
PAGES = ("overview", "paper", "panel", "reviews", "figures", "digitize", "settings")
WINDOWS = ("main", "second", "new")
MAX_PAGES = 50


class AppLink:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.apps: list[queue.Queue[dict[str, Any]]] = []
        self.waiting: dict[str, queue.Queue[dict[str, Any]]] = {}

    def attach(self) -> "queue.Queue[dict[str, Any]]":
        q: queue.Queue[dict[str, Any]] = queue.Queue()
        with self.lock:
            self.apps.append(q)
        return q

    def detach(self, q: "queue.Queue[dict[str, Any]]") -> None:
        with self.lock:
            if q in self.apps:
                self.apps.remove(q)

    def ask(self, command: dict[str, Any], timeout: float = 20.0) -> dict[str, Any]:
        """Send ``command`` to the app and wait for its answer."""
        cid = secrets.token_urlsafe(9)
        reply: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self.lock:
            if not self.apps:
                raise BadRequest("no pawtrace desktop app is connected to this server", 409)
            self.waiting[cid] = reply
            self.apps[-1].put({**command, "id": cid})
        try:
            answer = reply.get(timeout=timeout)
        except queue.Empty:
            raise BadRequest("the pawtrace desktop app didn't answer", 504) from None
        finally:
            with self.lock:
                self.waiting.pop(cid, None)
        if answer.get("error"):
            raise BadRequest(str(answer["error"]), 409)
        return answer.get("result") or {}

    def answer(self, body: dict[str, Any]) -> None:
        with self.lock:
            reply = self.waiting.pop(str(body.get("id")), None)
        if reply is None:
            raise BadRequest("no such command (or it's no longer waiting)", 404)
        reply.put(body)


def open_command(body: dict[str, Any], *, session: Callable[[str], bool], project: Callable[[str], bool],
                 file: Callable[[str], bool]) -> dict[str, Any]:
    """The checked command for ``{pages, window?, show?}``. A page is one of pawtrace's (``digitize/<id>``,
    ``paper/<id>``, ``@<slug>/overview``, with or without ``pawtrace:``) or a file's tree path."""
    pages = body.get("pages")
    if not isinstance(pages, list) or not pages or len(pages) > MAX_PAGES or not all(isinstance(p, str) and p.strip() for p in pages):
        raise BadRequest(f"pages must be a list of 1 to {MAX_PAGES} page or file paths")
    window = body.get("window") or "main"
    if not isinstance(window, str) or not (window in WINDOWS or re.fullmatch(r"\d{1,4}", window)):
        raise BadRequest(f"window must be one of {', '.join(WINDOWS)}, or a window's id from an earlier answer")
    if not isinstance(body.get("show", False), bool):
        raise BadRequest("show must be true or false")
    out = [_page(p.strip(), session, project, file) for p in pages]
    return {"do": "open", "pages": list(dict.fromkeys(out)), "window": window, "show": body.get("show", False)}


def _page(raw: str, session: Callable[[str], bool], project: Callable[[str], bool], file: Callable[[str], bool]) -> str:
    named = raw.startswith(SCHEME)
    route = raw.removeprefix(SCHEME)
    slug, rest = "", route
    if route.startswith("@"):
        slug, _, rest = route[1:].partition("/")
    kind, _, arg = rest.split("?", 1)[0].partition("/")
    if kind in PAGES and len(raw) <= 2000:
        if slug and not project(slug):
            raise BadRequest(f"no project {slug!r} on this server", 404)
        if kind == "digitize" and arg and not session(arg):
            raise BadRequest(f"no open digitize session {arg!r}", 404)
        return SCHEME + route
    if named or slug or not file(raw):
        raise BadRequest(f"no page or file {raw!r}", 404)
    return raw.lstrip("/")
