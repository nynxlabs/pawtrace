"""``pawtrace open``: tabs in the running desktop app, from a terminal or a script."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from ..localweb import LOOPBACK_HOSTS, TOKEN_HEADER


class OpenError(ValueError):
    pass


def server_of(url_file: str | None) -> tuple[str, int, str]:
    """(host, port, token) from ``--url-file``, else ``$PAWTRACE_URL``; loopback only."""
    if url_file:
        try:
            raw = Path(url_file).expanduser().read_text().strip()
        except OSError as exc:
            raise OpenError(f"--url-file: {exc}") from None
        if raw.startswith("{"):  # the desktop app's session file
            try:
                raw = str(json.loads(raw).get("url"))
            except ValueError:
                raise OpenError("--url-file: not a server URL") from None
    else:
        raw = os.environ.get("PAWTRACE_URL", "")
    if not raw:
        raise OpenError("which server? pass --url-file (what `pawtrace serve --url-file` wrote) or set PAWTRACE_URL")
    u = urlparse(raw)
    token = (parse_qs(u.query).get("t") or [""])[0]
    if u.scheme != "http" or u.hostname not in LOOPBACK_HOSTS or not u.port or not token:
        raise OpenError("not a loopback pawtrace URL with its ?t= token")
    return u.hostname, u.port, token


def run(args: Any, emit: Any) -> int:
    host, port, token = server_of(args.url_file)
    conn = http.client.HTTPConnection(host, port, timeout=30)
    try:
        conn.request("POST", "/api/app/open", json.dumps({"pages": args.page, "window": args.window, "show": args.show}),
                     {"Content-Type": "application/json", TOKEN_HEADER: token})
        res = conn.getresponse()
        data = res.read()
    except OSError as exc:
        raise OpenError(f"the pawtrace server isn't answering: {exc}") from None
    finally:
        conn.close()
    try:
        body = json.loads(data)
    except ValueError:
        body = {}
    if res.status != 200:
        raise OpenError(body.get("error") or f"HTTP {res.status}")
    lines = [f"opened {p} (window {body['window']})" for p in body.get("opened", [])]
    lines += [f"already open: {a['page']} (window {a['window']})" for a in body.get("already", [])]
    emit(body, "\n".join(lines))
    return 0
