"""`orchmcp host`: this machine's side for a requester on another one (machines.py), over SSH's stdin and stdout.

It is a Manager like the MCP server's, with a requester that has no pane here. It ends with its connection;
the workers stay, and the next connection of the same requester finds them through the saved state.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time

from . import __version__, workers
from .config import STATE_DIR, load_config
from .herdr import Herdr, HerdrError
from .jobs import Manager, Parent, _log
from .machines import PROTOCOL, UPDATE, JobError

IDLE_EXIT_S = 120  # the other side asks at least every 10 s while it has jobs here
SENT = ("status", "delivered", "news", "unseen", "pane", "session", "result", "question", "error", "trouble", "screen", "branch", "cwd", "ended_as", "agent", "model", "part")


class Host:
    def __init__(self, make=None):
        self.make = make or self._manager
        self.m: Manager | None = None
        self.shown: dict[str, str] = {}  # what this connection has already been told about each job

    def handle(self, msg: dict) -> dict:
        try:
            verb, args = msg["verb"], msg.get("args") or {}
            if verb not in ("hello", "check", "delegate", "poll", "reply", "answer_prompt", "cancel", "close", "result"):
                raise JobError(f"unknown request {verb!r}")
            if verb != "hello" and not self.m:
                raise JobError("say hello first")
            return {"id": msg.get("id"), "ok": getattr(self, verb)(**args)}
        except (JobError, HerdrError, RuntimeError, ValueError, KeyError, TypeError, OSError) as e:
            return {"id": msg.get("id"), "error": str(e) or type(e).__name__}

    # -- requests -------------------------------------------------------------------

    def hello(self, protocol: int, you: str, key: str, agent: str, cwd: str, machine: str, session: str | None = None) -> dict:
        if protocol != PROTOCOL:
            old = "the orchmcp there" if protocol > PROTOCOL else "your own orchmcp"
            raise JobError(f"{old} is too old for the other one; on that machine, run: {UPDATE}")
        if not re.fullmatch(r"[A-Za-z0-9._@-]{1,200}", key) or key.startswith("."):
            raise JobError("bad session key")
        self.you = you
        self.m = self.make(Parent(None, None, None, cwd, agent, name=key, machine=machine), session)
        return {"version": __version__, "agents": workers.available(self.m.cfg),
                "dsh_profiles": workers.dsh_profiles(self.m.cfg), "default": self.m.cfg["worker"]["agent"]}

    def check(self, cwd: str, agent: str | None, role: str, spec: dict, model: str | None, effort: str | None,
              isolate: bool = False) -> dict:
        return self.m.vet(self.you, cwd, agent, role, spec, model, effort, isolate)

    def delegate(self, **spec) -> dict:
        return {"job": self._show(self.m.accept(**spec))}

    def poll(self, ack: list) -> dict:
        with self.m.lock:
            self.m.collected(ack)
            jobs = {}
            for j in self.m.jobs.values():
                before = self.shown.get(j["id"])
                now = self._show(j)
                if self.shown[j["id"]] != before:
                    jobs[j["id"]] = now
            return {"jobs": jobs, "ids": {j["id"]: j["uid"] for j in self.m.jobs.values()}}

    def reply(self, id: str, text: str, answers: list[str] | None, token: str) -> dict:
        job = self.m._get(id)
        if job.get("replied") == token:
            return {"job": self._show(job)}  # it has this one; only our answer got lost
        before, job["replied"] = job.get("replied"), token  # saved with the reply itself
        try:
            v = self.m.reply(id, text, answers)
        except Exception:
            job["replied"] = before
            raise
        return {"job": self._show(self.m.jobs[id]), **{k: v[k] for k in ("recorded_answer", "error") if k in v}}

    def answer_prompt(self, id: str, choice: str) -> dict:
        v = self.m.answer_prompt(id, choice)
        return {"job": self._show(self.m.jobs[id]), "prompt_answer": v["prompt_answer"]}

    def cancel(self, id: str) -> dict:
        self.m.cancel(id)
        return {"job": self._show(self.m.jobs[id])}

    def close(self, id: str, uid: str) -> dict:
        if (self.m.jobs.get(id) or {}).get("uid") != uid:
            return {"job": None}  # it never arrived
        self.m.close([id])
        return {"job": self._show(self.m.jobs[id])}

    def result(self, id: str, part: str) -> dict:
        return self.m.result(id, part)

    def _show(self, job: dict) -> dict:
        out = {k: job.get(k) for k in SENT}
        self.shown[job["id"]] = json.dumps(out, sort_keys=True)
        return out

    # -- process ----------------------------------------------------------------------

    def leave(self, *_) -> None:
        """End, but not between starting a worker and writing that down."""
        def go():
            if self.m:
                self.m.lock.acquire()
            os._exit(0)
        threading.Thread(target=go).start()  # a signal handler may have interrupted the lock's holder

    def _manager(self, parent: Parent, session: str | None) -> Manager:
        os.environ["PATH"] = shell_path()
        self.hold = take_over(parent.key)
        h = Herdr(session=session)
        try:
            h.agents()
        except (HerdrError, OSError, subprocess.TimeoutExpired) as e:
            raise JobError(f"herdr does not answer there ({e}); start it on that machine") from None
        m = Manager(herdr=h, cfg=load_config(), parent=parent)
        threading.Thread(target=m.run_monitor, args=(threading.Event(),), daemon=True).start()
        return m


def shell_path() -> str:
    """PATH as the user's own panes have it: SSH gives a bare one, without the agents."""
    have = os.environ.get("PATH", "")
    try:
        p = subprocess.run([os.environ.get("SHELL") or "/bin/sh", "-ilc", 'printf "\\n%s\\n" "$PATH"'], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, errors="replace", timeout=10, start_new_session=True)
        found = [l for l in p.stdout.splitlines() if l.startswith("/")][-1]
    except (OSError, subprocess.TimeoutExpired, IndexError):
        found = ""
    local = os.path.expanduser("~/.local/bin")
    return os.pathsep.join(dict.fromkeys(d for d in [*found.split(os.pathsep), *have.split(os.pathsep), local] if d))


def take_over(key: str, wait_s: float = 25):
    """Be the only host for this requester: one left over from a broken connection would overwrite our state."""
    path = STATE_DIR / "sessions" / f"{key}.host"
    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "a+")
    end = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if time.monotonic() > end:
                raise JobError("another connection of this session is still open there") from None
        f.seek(0)
        pid = f.read().strip()
        if pid.isdigit() and re.search(r"orchmcp.* host$", _command(int(pid))):
            try:
                os.kill(int(pid), signal.SIGTERM)
            except OSError:
                pass
        time.sleep(0.2)
    f.truncate(0)
    f.write(str(os.getpid()))
    f.flush()
    return f


def _command(pid: int) -> str:
    p = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True)
    return p.stdout.strip()


def main() -> None:
    host, last = Host(), [time.monotonic(), False]

    def watchdog() -> None:
        while True:
            time.sleep(5)
            if not last[1] and time.monotonic() - last[0] > IDLE_EXIT_S:
                host.leave()  # the connection is dead and SSH has not noticed
                return

    for s in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, host.leave)
    threading.Thread(target=watchdog, daemon=True).start()
    for line in sys.stdin:
        if not line.strip():
            continue
        last[1] = True
        try:
            msg = json.loads(line)
            out = host.handle(msg) if isinstance(msg, dict) else {"id": None, "error": "not a request"}
        except ValueError:
            out = {"id": None, "error": "not JSON"}
        except Exception as e:
            _log(f"host: {type(e).__name__}: {e}")
            out = {"id": msg.get("id"), "error": f"{type(e).__name__}: {e}"}
        try:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()
        except OSError:
            break
        last[:] = [time.monotonic(), False]
    host.leave()
