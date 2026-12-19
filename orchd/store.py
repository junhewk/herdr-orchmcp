"""Run state on disk: <root>/.orchd/run.json, guarded by a flock; plus a global registry."""

from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import os
import subprocess
import time
import tomllib
from pathlib import Path

DIR = ".orchd"
RUN_FILE = "run.json"

DEFAULT_CONFIG: dict = {
    "worker": {
        # Command typed into each worker pane. e.g. ["dsh-tui", "--profile", "worker"]
        "command": ["dsh-tui"],
        # Agent label herdr reports for the worker (dsh-tui reports itself as "dsh-tui").
        "agent": "dsh-tui",
        # Warn when the worker's screen does not show this model ("" disables the check).
        "expect_model": "qwen4-35b-a3b",
        # Send /new before every task so each task starts with a clean context.
        "fresh_session": True,
        "new_session_command": "/new",
        "ready_timeout_s": 90,
        "per_tab": 4,
    },
    "engine": {
        # Reminders sent when a worker ends its turn without writing its report.
        "nudges": 1,
        # Re-press Enter if a prompt shows no activity after this long.
        "submit_retry_s": 20,
        # A worker whose agent vanished for this long is treated as gone.
        "gone_grace_s": 15,
        # Max characters of a dependency's report copied into a brief.
        "dep_result_chars": 2500,
        # Failed starts/exits of one task before it fails for good (Orca's circuit breaker).
        "max_failed_dispatches": 3,
    },
    "coordinator": {
        # How the coordinator learns about new mail: "prompt" types a one-line wake into its
        # pane when its agent is idle (Orca-style); "notify" shows a herdr notification; "off".
        "wake": "prompt",
    },
    "notify": {"enabled": True},
}


class RunNotFound(RuntimeError):
    pass


# -- config -------------------------------------------------------------------


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "orchd" / "config.toml"


def load_config(overrides: dict | None = None) -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    path = config_path()
    if path.exists():
        with path.open("rb") as f:
            _merge(cfg, tomllib.load(f))
    if overrides:
        _merge(cfg, overrides)
    return cfg


def _merge(dst: dict, src: dict) -> None:
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = v


# -- locating a run -------------------------------------------------------------


def find_root(start: str | os.PathLike | None = None) -> Path:
    env = os.environ.get("ORCHD_RUN")
    if env and start is None:
        p = Path(env).expanduser().resolve()
        if (p / DIR / RUN_FILE).exists():
            return p
    here = Path(start or os.getcwd()).resolve()
    for d in (here, *here.parents):
        if (d / DIR / RUN_FILE).exists():
            # A worker worktree lives at <root>/.orchd/worktrees/<w>; its own .orchd has no run.json,
            # so the walk naturally continues up to the real root.
            return d
    raise RunNotFound(f"no orchd run found from {here} (run `orchd init` first, or set ORCHD_RUN)")


def run_file(root: Path) -> Path:
    return root / DIR / RUN_FILE


def read_run(root: Path) -> dict:
    return json.loads(run_file(root).read_text())


def write_run(root: Path, run: dict) -> None:
    path = run_file(root)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(run, indent=1, ensure_ascii=False))
    os.replace(tmp, path)
    register(root, run)


@contextlib.contextmanager
def locked(root: Path, timeout: float = 30):
    """Hold the run lock; yields the run dict and saves it on clean exit."""
    lock_path = root / DIR / "lock"
    with open(lock_path, "a+") as fh:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"run lock busy: {lock_path}")
                time.sleep(0.1)
        try:
            run = read_run(root)
            before = json.dumps(run, sort_keys=True)
            yield run
            if json.dumps(run, sort_keys=True) != before:
                write_run(root, run)
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# -- git helpers ----------------------------------------------------------------


def git(root: Path, *args: str, check: bool = True) -> str:
    p = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout.strip()


def exclude_from_git(root: Path) -> None:
    """Add .orchd/ to the repository's shared info/exclude (covers every worktree)."""
    try:
        common = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    except (RuntimeError, FileNotFoundError):
        return
    exclude = Path(common) / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines = exclude.read_text().splitlines() if exclude.exists() else []
    if f"/{DIR}/" not in lines and f"{DIR}/" not in lines:
        with exclude.open("a") as f:
            f.write(f"\n{DIR}/\n")


# -- global registry (lets the herdr event hook map a pane to its run) -----------


def registry_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "orchd" / "runs.json"


def load_registry() -> dict:
    try:
        return json.loads(registry_path().read_text())
    except (FileNotFoundError, ValueError):
        return {}


def register(root: Path, run: dict) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    reg = load_registry()
    reg[str(root)] = {
        "name": run.get("name"),
        "updated": time.time(),
        "active": not run.get("finished"),
        # Worker panes plus the coordinator pane: the event hook ticks a run when any of them changes state.
        "panes": [w["pane"] for w in run.get("workers", {}).values() if w.get("state") in ("starting", "idle", "busy")]
        + ([run["coordinator"]["pane"]] if (run.get("coordinator") or {}).get("pane") else []),
    }
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(reg, indent=1))
    os.replace(tmp, path)


def roots_for_pane(pane_id: str) -> list[Path]:
    return [Path(r) for r, e in load_registry().items() if pane_id in e.get("panes", []) and Path(r, DIR, RUN_FILE).exists()]


def latest_root() -> Path | None:
    reg = {r: e for r, e in load_registry().items() if Path(r, DIR, RUN_FILE).exists()}
    if not reg:
        return None
    return Path(max(reg, key=lambda r: reg[r].get("updated", 0)))
