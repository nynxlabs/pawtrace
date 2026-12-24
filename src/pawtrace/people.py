"""Contact cards: how to reach the people who have tasks. One small file each, ``people/<name>.yaml``::

    name: Ada Smith          # as it stands on tasks
    github: adasmith         # every field below is optional
    discord: ada_s           # the username, to copy
    discord_id: "123456789012345678"   # the numeric id: only this can link to a Discord profile
    links:
      - {label: Website, url: https://example.org}

Each person writes their own (``pawtrace people set``), and nobody needs one: a task shows its owner
either way. Cards sit in the project's data, so **whoever can read the repo can read them**; a public
repo makes them public. There's no field for an email or a phone number, on purpose. Only plain https
links are kept; anything else in a file is dropped and named under ``problems``.
"""
from __future__ import annotations

import os
import re
import secrets
from pathlib import Path
from typing import Any

import yaml

from . import yamlio
from .project import Project
from .tasks import TaskError, https, person, same

GITHUB = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
DISCORD_ID = re.compile(r"^[0-9]{15,20}$")
MAX_LINKS = 8


def people_dir(project: Project) -> Path:
    return project.path((project.cfg.get("paths") or {}).get("people") or "people")


def _text(v: Any, limit: int) -> str | None:
    s = " ".join(str(v if v is not None else "").split())
    return s if s and len(s) <= limit and s.isprintable() else None


def card(raw: Any, stem: str) -> dict[str, Any] | None:
    """A card with only what's safe to show, or None when it names nobody. ``links`` are ready to open."""
    if not isinstance(raw, dict) or not (name := _text(raw.get("name"), 60)):
        return None
    problems: list[str] = []

    def keep(key: str, ok: bool) -> str | None:
        v = raw.get(key)
        if v in (None, ""):
            return None
        if not ok:
            problems.append(f"{stem}.yaml: {key} isn't usable")
            return None
        return str(v)

    github = keep("github", bool(GITHUB.match(str(raw.get("github")))))
    discord = keep("discord", _text(raw.get("discord"), 40) == raw.get("discord"))
    discord_id = keep("discord_id", bool(DISCORD_ID.match(str(raw.get("discord_id")))))
    links = []
    listed = raw.get("links") or []
    for row in listed[:MAX_LINKS] if isinstance(listed, list) else []:
        url, label = (https(row.get("url")), _text(row.get("label"), 40)) if isinstance(row, dict) else (None, None)
        if url:
            links.append({"label": label or url.removeprefix("https://"), "url": url})
        else:
            problems.append(f"{stem}.yaml: a link isn't a plain https:// address")
    return {"name": name, "github": github, "github_url": f"https://github.com/{github}" if github else None, "discord": discord,
            "discord_url": f"https://discord.com/users/{discord_id}" if discord_id else None, "links": links, "problems": problems}


def cards(project: Project) -> list[dict[str, Any]]:
    out = []
    try:
        files = sorted(people_dir(project).glob("*.yaml"))
    except OSError:
        return out
    for f in files:
        try:
            c = card(yamlio.safe_load(f.read_text()), f.stem)
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            c = None
        out.append(c or {"name": None, "problems": [f"{f.name}: can't be read, or has no name"]})
    return out


def write(project: Project, name: str, *, github: str | None = None, discord: str | None = None, discord_id: str | None = None,
          links: list[str] | None = None) -> tuple[Path, dict[str, Any]]:
    """Create or change ``name``'s own card. A field left out stays; an empty one goes away. ``links``:
    ``Label=https://…`` each, replacing the ones there."""
    name = person(name)
    folder = people_dir(project)
    old: dict[str, Any] = {"name": name}
    path = folder / f"{re.sub(r'[^a-z0-9]+', '-', name.casefold()).strip('-') or 'person-' + secrets.token_hex(2)}.yaml"
    for f in folder.glob("*.yaml") if folder.is_dir() else ():
        try:
            got = yamlio.safe_load(f.read_text())
        except (OSError, UnicodeDecodeError, yaml.YAMLError):  # someone else's, and listed as a problem
            continue
        if isinstance(got, dict) and same(got.get("name"), name):
            path, old = f, got
            break
    else:
        if path.exists():
            raise TaskError(f"{path.name} is someone else's card; rename one of the two files")
    for k, v in (("github", github), ("discord", discord), ("discord_id", discord_id)):
        if v is not None:
            old[k] = v.strip().removeprefix("@")
    if links is not None:
        rows = [x.partition("=") for x in links if x]
        old["links"] = [{"label": a.strip(), "url": b.strip()} for a, _, b in rows]
    body = {k: v for k, v in old.items() if v not in ("", None, [])}
    shown = card(body, path.stem)
    if shown is None or shown["problems"]:
        raise TaskError("; ".join(shown["problems"]) if shown else "a card needs a name")
    folder.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(yaml.safe_dump(body, sort_keys=False, allow_unicode=True))
    os.replace(tmp, path)
    return path, shown
