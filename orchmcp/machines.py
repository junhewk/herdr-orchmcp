"""Other machines. Each runs its own orchmcp (`orchmcp host`, host.py) and we talk to it over SSH.

The worker, its pane, its files and its session record are all over there, and so is the orchmcp that
follows it. Here a job is only a copy, kept current by a thread per machine (Link). If the connection
drops, the workers carry on; the next connection picks the same jobs up again.
"""

from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import threading
import time
import uuid
from collections import deque
from pathlib import Path

PROTOCOL = 1  # raise it when an older `orchmcp host` could misunderstand us
SSH = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
       "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3", "--"]
COMMAND = 'sh -c \'exec "$HOME/.local/bin/orchmcp" host\''
INSTALL = "herdr plugin install junhewk/herdr-orchmcp --yes"
UPDATE = "herdr plugin update orchmcp"
HERE = ("", "here", "local", "localhost")
BACKOFF = (2, 5, 10, 30)
HAND_OVER_S, HAND_OVER_TRIES = 120, 6  # give up on a job that could not even be offered by then: both, as laptops sleep
DROP_S = 86400  # stop trying to close a worker there after this long


class JobError(ValueError):
    """The request can't be done; the message says why."""


class Unreachable(RuntimeError):
    """The other machine could not be asked."""


def hostname() -> str:
    return socket.gethostname().split(".")[0]


def machine_id(state_dir: Path) -> str:
    """A name for this machine that stays the same; macOS changes its hostname with the network."""
    p = Path(state_dir) / "machine-id"
    try:
        return p.read_text().strip() or _new_id(p)
    except OSError:
        return _new_id(p)


def _new_id(p: Path) -> str:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(uuid.uuid4().hex[:8] + "\n")
    return p.read_text().strip()


def known(cfg: dict, h) -> dict[str, dict]:
    """The machines saved in herdr, plus [machines.<name>] in the settings: name -> {ssh, session, command}."""
    out: dict[str, dict] = {}
    for r in h.machines():
        if r.get("enabled", True) and r.get("label") and r.get("target"):
            out[r["label"]] = {"ssh": r["target"], "session": r.get("session")}
    for name, spec in cfg["machines"].items():
        out.setdefault(name, {"ssh": name}).update(spec)
        if spec.get("enabled") is False:
            del out[name]
    return out


def pick(name: str | None, machines: dict[str, dict]) -> str | None:
    """The machine meant by `name`; None is this one."""
    want = (name or "").strip().lower()
    for m, spec in machines.items():
        if want and want in (m.lower(), spec["ssh"].split("@")[-1].lower()):
            return m
    if want in HERE or want == hostname().lower():
        return None
    raise JobError(f"unknown machine {name!r}; known: {', '.join(machines) or 'none'}. The user can add one with"
                   " `herdr machine add <ssh name>`")


class Conn:
    """One `orchmcp host` at the other end of a pipe: a JSON line for each request, one for each answer."""

    def __init__(self, argv: list[str]):
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, encoding="utf-8", errors="replace", bufsize=1)
        self.n = 0
        self.lines: queue.Queue = queue.Queue()
        self.err: deque = deque(maxlen=20)
        self._threads = [threading.Thread(target=f, daemon=True) for f in (self._read, self._read_err)]
        for t in self._threads:
            t.start()

    def _read(self) -> None:
        for line in self.p.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def _read_err(self) -> None:
        for line in self.p.stderr:
            if line.strip():
                self.err.append(line.strip())

    def alive(self) -> bool:
        return self.p.poll() is None

    def ask(self, verb: str, args: dict, timeout: float) -> dict:
        self.n += 1
        try:
            self.p.stdin.write(json.dumps({"id": self.n, "verb": verb, "args": args}) + "\n")
            self.p.stdin.flush()
        except (OSError, ValueError):
            pass  # it has ended; the reader says how
        end = time.monotonic() + timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0.01, end - time.monotonic()))
            except queue.Empty:
                raise Unreachable(f"no answer within {timeout:.0f} s") from None
            if line is None:
                raise Unreachable(self._why())
            try:
                msg = json.loads(line)
            except ValueError:
                continue  # a login message
            if isinstance(msg, dict) and msg.get("id") == self.n:
                return msg

    def _why(self) -> str:
        try:
            code = self.p.wait(5)
        except subprocess.TimeoutExpired:
            code = None
        self._threads[1].join(2)
        said = " / ".join(list(self.err)[-3:])[:400]
        if code == 255:
            return f"SSH failed: {said or 'no reason given'}"
        if code in (126, 127):
            return f"orchmcp is not installed there; run this on it: {INSTALL}"
        if "invalid choice" in said:
            return f"the orchmcp there is too old for this; run this on it: {UPDATE}"
        return f"the connection ended ({said or f'exit {code}'})"

    def close(self) -> None:
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(2)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        for t, f in zip(self._threads, (self.p.stdout, self.p.stderr)):
            t.join(1)
            if not t.is_alive():  # else something it started still holds the pipe
                f.close()


class Link:
    """One other machine, for one requester session."""

    def __init__(self, manager, name: str, spec: dict, connect=None):
        self.m, self.name, self.spec = manager, name, spec
        self.connect = connect or (lambda: Conn([*SSH, spec["ssh"], spec.get("command") or COMMAND]))
        self.lock = threading.Lock()  # one request at a time: an old answer must never overwrite a newer one.
        self.conn = None              # Take it before the manager's lock, never while holding that.
        self.about: dict = {}
        self.kicked = threading.Event()
        self.thread: threading.Thread | None = None
        self.fails = 0

    # -- requests -------------------------------------------------------------------

    def call(self, verb: str, timeout: float = 30, **args) -> dict:
        with self.lock:
            return self._call(verb, timeout, **args)

    def on_job(self, job: dict, verb: str, timeout: float = 60, **args) -> dict:
        """A request about one job; its answer also updates our copy."""
        with self.lock:
            r = self._call(verb, timeout, id=job["id"], **args)
            self.m.mirror({job["id"]: r["job"]})
            return r

    def _call(self, verb: str, timeout: float, **args) -> dict:
        self._ready()
        return self._ask(verb, args, timeout)

    def _ready(self) -> None:
        if self.conn and not self.conn.alive():
            self._drop()
        if not self.conn:
            self._open()

    def _ask(self, verb: str, args: dict, timeout: float) -> dict:
        try:
            msg = self.conn.ask(verb, args, timeout)
        except Unreachable as e:
            self._drop()
            raise Unreachable(f"{self.name}: {e}") from None
        if "error" in msg:
            raise JobError(msg["error"])
        return msg["ok"]

    def _open(self) -> None:
        try:
            self.conn = self.connect()
        except OSError as e:
            raise Unreachable(f"{self.name}: can't run ssh: {e}") from None
        try:
            self.about = self._ask("hello", {"protocol": PROTOCOL, "you": self.name, "session": self.spec.get("session"),
                                             **self.m.introduction()}, 45)
        except JobError as e:
            self._drop()
            raise Unreachable(f"{self.name}: {e}") from None
        self.m.met(self.name, self.about)

    def _drop(self) -> None:
        conn, self.conn = self.conn, None
        if conn:
            conn.close()

    # -- keeping our copies current ---------------------------------------------------

    def sync(self) -> None:
        """Hand over new jobs, tell which results were collected, and fetch what changed."""
        with self.lock:
            self._ready()
            for job in self.m.unsent(self.name):
                parcel = self.m.parcel(job)  # from here on it may be running there, whatever we hear
                try:
                    r = self._call("delegate", 90, **parcel)
                except JobError as e:
                    self.m.refused(job, str(e))
                    continue
                self.m.accepted(job, r["job"])
            for job in self.m.unwanted(self.name):  # cancelled or closed here while we could not say so there
                self._call("close", 30, id=job["id"], uid=job["uid"])
                self.m.dropped(job)
            r = self._call("poll", 30, ack=self.m.acks(self.name))
            self.m.mirror(r["jobs"])
            self.m.in_touch(self.name, r["ids"])

    def kick(self) -> None:
        """Sync now. The thread starts with the first job and then stays."""
        self.kicked.set()
        if not self.thread:
            self.thread = threading.Thread(target=self._run, daemon=True)
            self.thread.start()

    def _run(self) -> None:
        while True:
            self.kicked.clear()
            pace = self.m.pace(self.name)
            if pace is None:  # nothing open there
                with self.lock:
                    self._drop()
                self.kicked.wait()
                continue
            try:
                self.sync()
                self.fails = 0
            except Exception as e:  # unreachable, or a bug; either way the other machines must go on
                pace = BACKOFF[min(self.fails, len(BACKOFF) - 1)]
                self.fails += 1
                self.m.out_of_touch(self.name, str(e) if isinstance(e, (Unreachable, JobError)) else f"{type(e).__name__}: {e}")
            self.kicked.wait(pace)


class _Visitor:
    """Stands in for a Manager that only wants to say hello."""

    def __init__(self, state_dir: Path):
        self.state_dir = state_dir

    def introduction(self) -> dict:
        return {"key": f"check@{machine_id(self.state_dir)}", "agent": "orchmcp", "cwd": os.getcwd(), "machine": hostname()}

    def met(self, name: str, about: dict) -> None:
        pass


def offers(about: dict) -> str:
    """A machine's agents, and its dsh profiles if it has several, from its answer to hello."""
    more = about.get("dsh_profiles")  # not sent before v0.7.1
    return ", ".join(about.get("agents") or []) + (f"; dsh models: {', '.join(more)}" if more else "")


def survey(machines: dict[str, dict], state_dir: Path) -> dict[str, dict]:
    """Each machine's answer to hello, or {"problem": ...}."""
    out: dict[str, dict] = {}

    def ask(name: str, spec: dict) -> None:
        link = Link(_Visitor(state_dir), name, spec)
        try:
            link.call("poll", ack=[])
            out[name] = link.about
        except (Unreachable, JobError) as e:
            out[name] = {"problem": str(e).split(": ", 1)[-1]}
        finally:
            link._drop()

    threads = [threading.Thread(target=ask, args=i) for i in machines.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return {n: out[n] for n in machines if n in out}
