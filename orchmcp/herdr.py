"""Thin wrapper over the `herdr` CLI. Every call is one subprocess; results are JSON."""

from __future__ import annotations

import json
import os
import subprocess


class HerdrError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class Herdr:
    def __init__(self, bin_path: str | None = None, session: str | None = None):
        self.bin = bin_path or os.environ.get("HERDR_BIN_PATH") or "herdr"
        self.base = [self.bin, *(["--session", session] if session and session != "default" else [])]

    # -- plumbing -----------------------------------------------------------

    def _run(self, args: list[str], timeout: float = 30) -> subprocess.CompletedProcess:
        return subprocess.run([*self.base, *args], capture_output=True, text=True, timeout=timeout)

    def _json(self, args: list[str], timeout: float = 30) -> dict:
        try:
            p = self._run(args, timeout)
        except subprocess.TimeoutExpired:
            raise HerdrError("timeout", f"herdr {' '.join(args[:2])} gave no answer in {timeout:.0f} s") from None
        if p.returncode != 0:
            raise _error(p)
        out = p.stdout.strip()
        if not out:
            return {}
        try:
            return json.loads(out).get("result", {})
        except ValueError:
            return {"text": out}

    # -- queries ------------------------------------------------------------

    def agents(self) -> dict[str, dict]:
        """Live agents keyed by pane id."""
        res = self._json(["agent", "list"])
        return {a["pane_id"]: a for a in res.get("agents", [])}

    def machines(self) -> list[dict]:
        """The machines saved with `herdr machine add`: label, target, session, enabled."""
        try:
            rows = json.loads(self._run(["machine", "list", "--json"], 5).stdout)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return []
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    def pane(self, pane_id: str) -> dict | None:
        try:
            return self._json(["pane", "get", pane_id]).get("pane")
        except HerdrError as e:
            if "not_found" in e.code or "not found" in e.message:
                return None
            raise

    def pids(self, pane_id: str) -> set[int]:
        """Process ids in the pane's foreground process group."""
        res = self._json(["pane", "process-info", "--pane", pane_id])
        return {p["pid"] for p in res.get("process_info", {}).get("foreground_processes", [])}

    def read(self, pane_id: str, source: str = "visible", lines: int | None = None) -> str:
        args = ["pane", "read", pane_id, "--source", source]
        if lines:
            args += ["--lines", str(lines)]
        p = self._run(args)
        if p.returncode != 0:
            raise _error(p)
        return p.stdout

    # -- layout -------------------------------------------------------------

    def layout(self, pane_id: str) -> dict[str, tuple[int, int]]:
        """Width and height of every pane in that pane's tab."""
        res = self._json(["pane", "layout", "--pane", pane_id])
        return {p["pane_id"]: (p["rect"]["width"], p["rect"]["height"]) for p in res.get("layout", {}).get("panes", [])}

    def tab_create(self, workspace: str | None, cwd: str, label: str, env: dict | None = None) -> tuple[str, str]:
        args = ["tab", "create", "--cwd", cwd, "--label", label, "--no-focus", *_env_args(env)]
        if workspace:
            args += ["--workspace", workspace]
        res = self._json(args)
        return res["tab"]["tab_id"], res["root_pane"]["pane_id"]

    def split(self, pane_id: str, direction: str, cwd: str, env: dict | None = None) -> str:
        res = self._json(["pane", "split", pane_id, "--direction", direction, "--cwd", cwd, "--no-focus", *_env_args(env)])
        return res["pane"]["pane_id"]

    def close(self, pane_id: str) -> None:
        self._json(["pane", "close", pane_id])

    # -- input --------------------------------------------------------------

    def run(self, pane_id: str, command: str) -> None:
        self._json(["pane", "run", pane_id, command])

    def submit(self, pane_id: str, text: str) -> None:
        """Type one line into the pane and press Enter."""
        self._json(["pane", "send-text", pane_id, text])
        self._json(["pane", "send-keys", pane_id, "enter"])

    def text(self, pane_id: str, text: str) -> None:
        self._json(["pane", "send-text", pane_id, text])

    def keys(self, pane_id: str, *keys: str) -> None:
        self._json(["pane", "send-keys", pane_id, *keys])

    def prompt(self, pane_id: str, text: str) -> None:
        """Submit a prompt to a built-in agent (claude, codex, ...); herdr refuses self-reported ones."""
        self._json(["agent", "prompt", pane_id, text])

    # -- agents & ui --------------------------------------------------------

    def start_agent(self, pane_id: str, name: str, kind: str, args: list[str]) -> subprocess.Popen:
        """Start one of herdr's known agents in a shell pane. Returns at once; herdr waits until it is ready."""
        return subprocess.Popen([*self.base, "agent", "start", name, "--kind", kind, "--pane", pane_id, "--", *args],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def rename(self, pane_id: str, name: str) -> None:
        self._json(["agent", "rename", pane_id, name])

    def label(self, pane_id: str, text: str) -> None:
        self._json(["pane", "rename", pane_id, text])

    def focus(self, pane_id: str) -> None:
        self._json(["agent", "focus", pane_id])

    def notify(self, title: str, body: str = "", sound: str = "none") -> None:
        args = ["notification", "show", title[:80], "--sound", sound]
        if body:
            args += ["--body", body[:200]]
        self._json(args)


def _env_args(env: dict | None) -> list[str]:
    out: list[str] = []
    for k, v in (env or {}).items():
        out += ["--env", f"{k}={v}"]
    return out


def _error(p: subprocess.CompletedProcess) -> HerdrError:
    for stream in (p.stderr, p.stdout):
        try:
            err = json.loads(stream)["error"]
            return HerdrError(str(err.get("code", "error")), str(err.get("message", "")))
        except (ValueError, KeyError, TypeError):
            continue
    return HerdrError("cli", (p.stderr or p.stdout).strip() or f"exit {p.returncode}")
