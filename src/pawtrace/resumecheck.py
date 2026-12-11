"""``pawtrace resume-check``: does a run that was killed and resumed from its checkpoint give the
same result as one that ran straight through?

Three child processes, each calling the panel the way ``pawtrace run`` does, with its own
checkpoint store (``PAWTRACE_CHECKPOINTS``):

1. **straight**: the run from start to end (it saves checkpoints as usual, never resumes);
2. **killed**: the same run from scratch in a second store, SIGKILLed (its whole process group)
   ``kill_delay_s`` after its ``kill_after_saves``-th checkpoint is committed, so it dies part
   way between checkpoints, as a stopped job or a machine restart would leave it;
3. **resumed**: a new process on the killed run's store, which must resume from a checkpoint.

Then every series of the two results is compared: identical, or within ``rtol``/``atol`` when
given. A panel that writes outside the checkpoint store (its own result files) must be pointed at
a per-lineage folder, or the resumed run would find the straight run's output: write
``{scratch}`` in a ``--set`` value and each lineage gets its own folder there.

The report goes to ``runs/<paper>/<panel>/resume-checks/<stamp>-<id>-s<seed>/report.json``.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from . import checkpoint as ckpt


def compare(a: dict[str, Any], b: dict[str, Any], *, rtol: float = 0.0, atol: float = 0.0) -> dict[str, Any]:
    """Compare two PanelData JSON objects series by series (x exactly; y and yerr exactly or within tolerance)."""
    sa, sb = a.get("series") or {}, b.get("series") or {}
    rows: dict[str, Any] = {}
    identical = within = set(sa) == set(sb)
    for name in sorted(set(sa) | set(sb)):
        if name not in sa or name not in sb:
            rows[name] = {"missing_in": "straight" if name not in sa else "resumed"}
            continue
        row: dict[str, Any] = {"x_equal": sa[name].get("x") == sb[name].get("x")}
        same = row["x_equal"]
        close = row["x_equal"]
        for part in ("y", "yerr"):
            ya, yb = sa[name].get(part), sb[name].get(part)
            if ya is None and yb is None:
                continue
            if ya is None or yb is None:
                row[part] = {"missing": True}
                same = close = False
                continue
            xa = np.asarray(ya, dtype=float).ravel()
            xb = np.asarray(yb, dtype=float).ravel()
            if xa.shape != xb.shape:
                row[part] = {"shape": [list(xa.shape), list(xb.shape)]}
                same = close = False
                continue
            eq = bool(np.array_equal(xa, xb, equal_nan=True))
            ok = bool(np.allclose(xa, xb, rtol=rtol, atol=atol, equal_nan=True))
            with np.errstate(invalid="ignore"):
                d = np.abs(xa - xb)
                d = d[np.isfinite(d)]
            row[part] = {"identical": eq, "within_tolerance": ok, "n": int(xa.size),
                         "max_abs_diff": float(d.max()) if d.size else 0.0}
            same &= eq
            close &= ok
        row["identical"], row["within_tolerance"] = same, close
        identical &= same
        within &= close
        rows[name] = row
    return {"identical": bool(identical), "within_tolerance": bool(within), "rtol": rtol, "atol": atol, "series": rows}


def _child_cmd(project: Path, panel_id: str, config: str | None, seed: int, overrides: dict, out: Path) -> list[str]:
    cmd = [sys.executable, "-m", "pawtrace.resumecheck", "--project", str(project), "--panel", panel_id,
           "--seed", str(seed), "--overrides", json.dumps(overrides), "--out", str(out)]
    return cmd + (["--config", config] if config else [])


def _env(store: Path, session: str, keep: bool = False) -> dict[str, str]:
    env = dict(os.environ)
    env.pop(ckpt.ENV_FRESH, None)
    env.pop(ckpt.ENV_KEEP, None)
    if keep:
        env[ckpt.ENV_KEEP] = "1"
    env[ckpt.ENV_DIR] = str(store)
    env[ckpt.ENV_SESSION] = session
    return env


def _kill_group(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait()


def _run_to_end(cmd: list[str], env: dict, log: Path, timeout_s: float | None) -> float:
    t0 = time.monotonic()
    with log.open("w") as fh:
        proc = subprocess.Popen(cmd, env=env, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_group(proc)
            raise RuntimeError(f"child ran past --timeout-s {timeout_s:g}; killed; log {log}") from None
        except BaseException:
            _kill_group(proc)
            raise
    if code:
        tail = "\n".join(log.read_text(errors="replace").splitlines()[-15:])
        raise RuntimeError(f"child failed (exit {code}); log {log}:\n{tail}")
    return time.monotonic() - t0


def _run_and_kill(cmd: list[str], env: dict, log: Path, store: Path, session: str, after_saves: int,
                  delay_s: float, timeout_s: float | None, poll_s: float = 0.2) -> dict[str, Any]:
    t0 = time.monotonic()
    journal = ckpt.Checkpoints(store, session=session)
    with log.open("w") as fh:
        proc = subprocess.Popen(cmd, env=env, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            while True:
                saves = [e for e in journal.events(session) if e["event"] == "save"]
                if len(saves) >= after_saves:
                    break
                if proc.poll() is not None:
                    raise RuntimeError(
                        f"the run ended (exit {proc.returncode}) after {len(saves)} checkpoint(s), before the "
                        f"{after_saves} to kill it after: make the run longer or its checkpoints more frequent; log {log}")
                if timeout_s is not None and time.monotonic() - t0 > timeout_s:
                    raise TimeoutError(f"no {after_saves} checkpoint(s) in {timeout_s:g} s; log {log}")
                time.sleep(poll_s)
            time.sleep(delay_s)
            if proc.poll() is not None:
                raise RuntimeError(f"the run ended (exit {proc.returncode}) within the {delay_s:g} s kill delay; log {log}")
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        except BaseException:
            _kill_group(proc)
            raise
    saves = [e for e in journal.events(session) if e["event"] == "save"]
    return {"after_saves": after_saves, "delay_s": delay_s, "saves_before_kill": len(saves),
            "last_saves": [{k: e.get(k) for k in ("lane", "id", "step", "bytes", "save_s")} for e in saves[-5:]],
            "killed_after_s": round(time.monotonic() - t0, 3), "signal": "SIGKILL"}


def _subst(overrides: dict[str, Any], scratch: Path) -> dict[str, Any]:
    def sub(v: Any) -> Any:
        if isinstance(v, str):
            return v.replace("{scratch}", str(scratch))
        if isinstance(v, list):
            return [sub(x) for x in v]
        if isinstance(v, dict):
            return {k: sub(x) for k, x in v.items()}
        return v
    return {k: sub(v) for k, v in overrides.items()}


def resume_check(project: Any, panel: Any, *, config_name: str | None, seed: int, overrides: dict[str, Any],
                 kill_after_saves: int = 1, kill_delay_s: float = 0.0, rtol: float = 0.0, atol: float = 0.0,
                 timeout_s: float | None = None, keep: bool = False, out_root: Path | None = None) -> dict[str, Any]:
    from .runs import RunStore  # noqa: PLC0415

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    base = Path(out_root) if out_root else RunStore(project.runs_dir).dir_for(panel.id) / "resume-checks" / f"{stamp}-s{seed}"
    base.mkdir(parents=True, exist_ok=True)
    lin = {name: base / name for name in ("straight", "resumed")}
    for d in lin.values():
        (d / "scratch").mkdir(parents=True, exist_ok=True)
    cmd = {name: _child_cmd(project.root, panel.id, config_name, seed, _subst(overrides, d / "scratch"), d / "data.json")
           for name, d in lin.items()}
    report: dict[str, Any] = {"panel": panel.id, "seed": seed, "config_name": config_name, "overrides": overrides,
                              "dir": str(base), "started_at": datetime.now(timezone.utc).isoformat()}
    t_straight = _run_to_end(cmd["straight"], _env(lin["straight"] / "checkpoints", "straight", keep),
                             lin["straight"] / "straight.log", timeout_s)
    report["straight_s"] = round(t_straight, 3)
    store = lin["resumed"] / "checkpoints"
    report["kill"] = _run_and_kill(cmd["resumed"], _env(store, "killed", keep), lin["resumed"] / "killed.log", store,
                                   "killed", kill_after_saves, kill_delay_s, timeout_s)
    t_res = _run_to_end(cmd["resumed"], _env(store, "resumed", keep), lin["resumed"] / "resumed.log", timeout_s)
    report["resumed_s"] = round(t_res, 3)
    resumes = [e for e in ckpt.Checkpoints(store, session="resumed").events("resumed") if e["event"] == "resume"]
    report["resumed_from"] = [{k: e.get(k) for k in ("lane", "id", "step", "made_at")} for e in resumes]
    a = json.loads((lin["straight"] / "data.json").read_text())
    b = json.loads((lin["resumed"] / "data.json").read_text())
    report["compare"] = compare(a, b, rtol=rtol, atol=atol)
    report["resumed"] = bool(resumes)
    exact = rtol == 0 and atol == 0
    report["passed"] = bool(resumes) and (report["compare"]["identical"] if exact else report["compare"]["within_tolerance"])
    if not resumes:
        report["problem"] = "the second process didn't resume from a checkpoint (it started over), so nothing was tested"
    ckpt.write_json(base / "report.json", report)
    if not keep:
        import shutil  # noqa: PLC0415
        for d in lin.values():
            shutil.rmtree(d / "checkpoints", ignore_errors=True)
            shutil.rmtree(d / "scratch", ignore_errors=True)
    return report


def _child(argv: list[str] | None = None) -> int:
    """One lineage's process: call the panel, write its PanelData JSON."""
    import argparse  # noqa: PLC0415

    from .panel import Panel  # noqa: PLC0415
    from .project import Project  # noqa: PLC0415

    ap = argparse.ArgumentParser(prog="python -m pawtrace.resumecheck")
    ap.add_argument("--project", required=True)
    ap.add_argument("--panel", required=True)
    ap.add_argument("--config")
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--overrides", default="{}")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    proj = Project.find(a.project)
    panel = Panel.load(proj, a.panel)
    data, _ = panel.run(a.config, a.seed, json.loads(a.overrides))
    ckpt.write_json(Path(a.out), data.to_json())
    return 0


if __name__ == "__main__":
    raise SystemExit(_child())
