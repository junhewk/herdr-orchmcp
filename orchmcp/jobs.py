"""Jobs: one delegated task = one worker agent's session in a visible herdr pane.

A job is started with its brief as the worker's first prompt, followed through the
worker's session record (turns, final answer, questions), continued with prompts sent
into the same session, and closed when its pane is no longer needed. The requester
(Claude Code / Codex over MCP) only ever sees handles, statuses and final messages.
"""

from __future__ import annotations

import json
import os
import shlex
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import context, dsh, plugin, workers
from .config import STATE_DIR, load_config
from .herdr import Herdr, HerdrError

LIVE = ("starting", "working", "blocked", "question", "done", "failed", "cancelled")  # may hold a pane
RUNNING = ("queued", "starting", "working", "blocked")
REPORTABLE = ("done", "failed", "cancelled", "question", "blocked")
RESTING = ("failed", "cancelled")  # over, but the user may go on in the pane
FOLLOWED = ("starting", "working", "blocked", "question", "done", *RESTING)
BLOCKED_AFTER_S = 3  # a prompt that stays up this long is waiting for the user
CANCEL_SETTLE_S = 8  # an interrupted agent that recorded no end of its turn, and sits idle this long, has stopped
INLINE_BRIEF_MAX = 100_000  # bytes; one argv string may not exceed 128 KiB on Linux


@dataclass
class Parent:
    """The agent that delegates: where it runs and how to reach it."""

    pane: str | None
    workspace: str | None
    session_id: str | None
    cwd: str
    agent: str

    @classmethod
    def from_env(cls) -> "Parent":
        env = os.environ
        if env.get("CLAUDE_CODE_SESSION_ID") or env.get("CLAUDECODE"):
            agent = "Claude Code"
        elif any(k.startswith("CODEX") for k in env):
            agent = "Codex"
        else:
            agent = "agent"
        return cls(
            pane=env.get("HERDR_PANE_ID"),
            workspace=env.get("HERDR_WORKSPACE_ID"),
            session_id=env.get("CLAUDE_CODE_SESSION_ID") or env.get("CODEX_SESSION_ID"),
            cwd=os.getcwd(),
            agent=agent,
        )

    @property
    def key(self) -> str:
        if self.session_id:
            return self.session_id
        return f"pane-{self.pane.replace(':', '-')}" if self.pane else f"pid-{os.getppid()}"


class DshAdapter:
    """dsh-tui's side of a job. Tests replace this with a fake."""

    def __init__(self, h: Herdr):
        self.h = h
        self._readers: dict[str, dsh.LogReader] = {}
        self._streams: dict[str, list] = {}  # session -> [events so far, next `after`], from its plugin
        self._log_only: set[str] = set()     # sessions whose plugin socket failed for good

    def launch_command(self, command: list[str], brief: Path, inline: bool) -> str:
        base = shlex.join([*command, "--"])
        if inline:
            return f'{base} "$(cat {shlex.quote(str(brief))})"'
        return base + " " + shlex.quote(
            f"Read the file {brief} first: it holds your task, its context, and how to report back. Then do the task."
        )

    def find_session(self, pane: str) -> dict | None:
        recs = dsh.sessions_for_pids(self.h.pids(pane))
        return recs[-1] if recs else None

    def events(self, session_id: str, sock: str | None = None) -> list[dict]:
        """The worker's turns so far: through its plugin's socket when it has one, the session log otherwise."""
        if not sock or session_id in self._log_only:
            return self._log_events(session_id)
        state = self._streams.setdefault(session_id, [[], 0])
        try:
            new, after = plugin.events(sock, session_id, state[1])
        except plugin.NoSession:
            return self._log_events(session_id)  # not live in the plugin yet: try its socket again next time
        except plugin.Unavailable as e:
            self._log_only.add(session_id)
            _log(f"events of {session_id} from the session log, not the plugin: {e}")
            return self._log_events(session_id)
        state[0].extend(new)
        state[1] = after
        return state[0]

    def _log_events(self, session_id: str) -> list[dict]:
        r = self._readers.get(session_id)
        if r is None:
            path = dsh.find_log(session_id)
            if path is None:
                return []
            r = self._readers[session_id] = dsh.LogReader(path)
        return r.events()

    def inject(self, socket_path: str, text: str) -> None:
        dsh.inject(socket_path, text)

    def answer(self, pane: str, questions: list[dict], answers: list[str], sock: str | None = None) -> None:
        if sock:
            try:
                return plugin.answer(sock, questions, answers)
            except plugin.Unavailable as e:
                _log(f"answering {pane} with keys, not the plugin: {e}")
        for i, plan in enumerate(dsh.answer_keys(questions, answers)):
            if i:
                time.sleep(0.8)
            for kind, value in plan:
                if kind == "text":
                    self.h.text(pane, value)
                else:
                    self.h.keys(pane, value)
                time.sleep(0.12)

    def interrupt(self, pane: str) -> None:
        self.h.keys(pane, "esc")


class Dsh(workers.Worker):
    """dsh-tui, the default worker: it reports its own state and asks questions in a dialog we can answer."""

    watch_blocked = False
    native_questions = True
    ask = ("If you need a decision from the requester, ask with your ask_user_question tool; the requester answers it."
           " Approval prompts being off in this session only means tool actions are not approved interactively;"
           " it does not stop you from asking questions.")

    def __init__(self, manager: "Manager", spec: dict):
        super().__init__(manager.h, "dsh", spec)
        self.m = manager

    def command(self, job):
        return [*(self.spec.get("command") or self.m.cfg["worker"]["command"]), *(self.spec.get("args") or []),
                *((self.spec.get("read_only_args") or []) if job.get("read_only") else [])]

    def prepare(self, job):
        return self.m._with_plugin(job, self.command(job))

    def start(self, job, command, brief, inline):
        self.h.run(job["pane"], self.m.adapter.launch_command(command, brief, inline))

    def find(self, job, state):
        rec = self.m.adapter.find_session(job["pane"])
        return {"session": rec["sessionId"], "socket": rec["socketPath"]} if rec else None

    def events(self, job) -> list[dict]:
        """The job's events, through its plugin's answer socket when it has one."""
        return self.m.adapter.events(job["session"], job.get("answer_socket")) if job["session"] else []

    def turns(self, job, state=None):
        return dsh.turns(self.events(job))

    def send(self, job, text):
        self.m.adapter.inject(job["socket"], text)

    def interrupt(self, job):
        self.m.adapter.interrupt(job["pane"])


class JobError(ValueError):
    pass


class Manager:
    def __init__(self, herdr: Herdr | None = None, adapter=None, cfg: dict | None = None,
                 parent: Parent | None = None, state_dir: Path | None = None, clock=time.time):
        self.h = herdr or Herdr()
        self.adapter = adapter or DshAdapter(self.h)
        self.cfg = cfg or load_config()
        self.parent = parent or Parent.from_env()
        self.clock = clock
        self.state_dir = Path(state_dir or STATE_DIR)
        self.state_path = self.state_dir / "sessions" / f"{self.parent.key}.json"
        self.brief_dir = self.state_dir / "briefs" / self.parent.key
        self.tag = self.parent.key[:8]
        self.jobs: dict[str, dict] = {}
        self.seq = 0
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.waiters = 0
        self._workers: dict[str, workers.Worker] = {}
        self.wake_due: float | None = None
        self.woken: str = ""
        self._load()

    # -- requester verbs ----------------------------------------------------------

    def delegate(self, task: str, context_notes: str = "", files: list[str] | None = None,
                 after: list[str] | None = None, cwd: str | None = None, isolate: bool = False,
                 diff: str | None = None, share_conversation: bool | None = None, name: str | None = None,
                 agent: str | None = None, role: str | None = None, model: str | None = None,
                 effort: str | None = None) -> dict:
        if not (task or "").strip():
            raise JobError("task is empty")
        with self.lock:
            who = self._who(agent, role, model, effort)
            after = [a.strip() for a in after or [] if a.strip()]
            for a in after:
                if a not in self.jobs:
                    raise JobError(f"unknown job in after: {a}")
            cwd = os.path.abspath(os.path.expanduser(cwd or self.parent.cwd))
            if not os.path.isdir(cwd):
                raise JobError(f"cwd does not exist: {cwd}")
            self.seq += 1
            jid = f"w{self.seq}"
            job = {
                "id": jid, "uid": str(uuid.uuid4()), **who, "name": (name or "").strip(), "task": task.strip(), "context": context_notes or "",
                "files": list(files or []), "after": after, "cwd": cwd, "branch": None,
                "diff": diff or None,
                "share_conversation": self.cfg["roles"][who["role"]].get("share_conversation", self.cfg["context"]["share_conversation"])
                if share_conversation is None else bool(share_conversation),
                "status": "queued", "pane": None, "tab": None, "session": None, "record": None, "socket": None, "answer_socket": None,
                "target": 1, "result": None, "question": None, "delivered": False, "error": None,
                "cancel_requested": False, "created": self.clock(), "started": None, "finished": None,
                "brief": None, "missing_since": None,
            }
            if isolate:
                job["cwd"], job["branch"] = context.make_worktree(cwd, jid, self.tag)
            self.jobs[jid] = job
            self._advance(job)
            self._save()
            self.changed.notify_all()
            return self.view(job)

    def wait(self, ids: list[str] | None = None, all_: bool = False, timeout_s: float = 240) -> dict:
        deadline = self.clock() + max(0.0, float(timeout_s))
        with self.lock:
            sel = self._select(ids)
            self.waiters += 1
            try:
                while True:
                    ready = [j for j in sel if self._reportable(j)]
                    busy = [j for j in sel if j["status"] in RUNNING and j not in ready]
                    if ready and (not all_ or not busy):
                        break
                    if not busy:
                        break
                    left = deadline - self.clock()
                    if left <= 0:
                        break
                    self.changed.wait(min(left, 2.0))
                for j in ready:
                    j["delivered"] = True
                self.woken = ""
                self._save()
                return {
                    "ready": [self.view(j, full=True) for j in ready],
                    "pending": [self.view(j) for j in sel if j not in ready and j["status"] not in ("closed",)],
                }
            finally:
                self.waiters -= 1

    def reply(self, jid: str, text: str, answers: list[str] | None = None) -> dict:
        with self.lock:
            job = self._get(jid)
            st = job["status"]
            worker = self._worker(job)
            asked = st == "question" and not (job["question"] or {}).get("call")  # ended its turn to ask
            if st == "question" and not asked:
                questions = (job["question"] or {}).get("questions") or []
                ans = list(answers or [])
                if not ans:
                    if len(questions) > 1:
                        raise JobError(f"{jid} asked {len(questions)} questions; pass one answer per question in `answers`")
                    ans = [text]
                if len(ans) != len(questions):
                    raise JobError(f"{jid} asked {len(questions)} question(s); got {len(ans)} answer(s)")
                call = job["question"]["call"]
                refused = None
                try:
                    self.adapter.answer(job["pane"], questions, ans, job.get("answer_socket"))
                except plugin.Refused as e:
                    refused = e
                recorded = dsh.wait_for(lambda: dsh.question_answer(worker.events(job), call),
                                        1 if refused else 6, 0.4)
                if refused and not recorded:
                    raise JobError(f"{jid} did not take the answer: {refused}. Call wait to see where it is now")
                job.update(status="working", question=None, delivered=False)
                self._save()
                out = self.view(job)
                out["recorded_answer"] = recorded or "(not seen in the session log yet)"
                if refused:
                    out["error"] = "already answered in the worker's pane; your answer was not used"
                return out
            gave_up = st == "failed" and not job["error"] and self.h.pane(job["pane"])  # said so itself; may be told how
            if st in ("done", "cancelled") or asked or gave_up:
                if not job["session"]:
                    raise JobError(f"{jid} has no session to continue")
                text = text or "\n".join(answers or [])
                if not text.strip():
                    raise JobError("text is empty")
                started = max(worker.turns(job) or [0])
                worker.send(job, text)
                job.update(status="working", target=started + 1, delivered=False, cancel_requested=False,
                           question=None, finished=None, started=self.clock())
                self._save()
                return self.view(job)
            if st == "blocked":
                raise JobError(f"{jid} is stopped at a prompt in its pane {job['pane']} that only the user should answer there")
            if st in ("working", "starting", "queued"):
                raise JobError(f"{jid} is {st}; wait for it (or cancel it) before sending a follow-up")
            raise JobError(f"{jid} is {st}; delegate a new job instead")

    def cancel(self, jid: str) -> dict:
        with self.lock:
            job = self._get(jid)
            if job["status"] == "queued":
                job.update(status="cancelled", finished=self.clock(), error="cancelled before it started")
            elif job["status"] == "question" and not (job["question"] or {}).get("call"):
                job.update(status="cancelled", question=None, finished=self.clock())  # its turn is over already
            elif "starting" in (job["status"], job["status"] == "blocked" and job["was"]):
                self._close_pane(job)  # an interrupt could come too early to count
                job.update(status="cancelled", finished=self.clock(), error="cancelled before it began; its pane was closed")
            elif job["status"] in ("working", "blocked", "question"):
                self._worker(job).interrupt(job)
                job.update(cancel_requested=True, cancel_at=self.clock())
            else:
                raise JobError(f"{jid} is {job['status']}; nothing to cancel")
            self._save()
            self.changed.notify_all()
            return self.view(job)

    def close(self, ids: list[str] | None = None) -> dict:
        """Close worker panes. No ids: every collected job that is no longer running."""
        with self.lock:
            if ids:
                sel = [self._get(i) for i in ids]
            else:
                sel = [j for j in self.jobs.values()
                       if j["status"] in ("done", "failed", "cancelled") and j["delivered"]]
            closed = []
            for j in sel:
                if j["status"] == "closed":
                    continue
                self._close_pane(j)
                if j["status"] in RUNNING or j["status"] == "question":
                    j.update(error="closed while running", finished=self.clock())
                j.update(status="closed", ended_as=j["status"])
                closed.append(j["id"])
            self._save()
            self.changed.notify_all()
            return {"closed": closed}

    def status(self) -> list[dict]:
        with self.lock:
            return [self.view(j) for j in self.jobs.values()]

    def result(self, jid: str, part: str = "final") -> dict:
        with self.lock:
            job = self._get(jid)
            if part == "screen":
                if not job["pane"]:
                    raise JobError(f"{jid} has no pane")
                lines = [l for l in self.h.read(job["pane"], "visible").splitlines() if l.strip()]
                return {"id": jid, "screen": "\n".join(lines[-60:])}
            ts = self._worker(job).turns(job) if job["session"] else {}
            if part == "turn":
                n = (job["result"] or {}).get("turn") or (max(ts) if ts else None)
                t = ts.get(n) if n else None
                if not t:
                    raise JobError(f"{jid} has no turn yet")
                return {"id": jid, "turn": n, "prompt": t.prompt[:2000], "steps": t.calls, "messages": t.texts}
            if not job["result"]:
                raise JobError(f"{jid} has no result yet ({job['status']})")
            return {"id": jid, "turn": job["result"]["turn"], "final": job["result"]["final"]}

    # -- monitor --------------------------------------------------------------------

    def tick(self) -> None:
        with self.lock:
            active = [j for j in self.jobs.values() if j["status"] in FOLLOWED]
            if not active and not any(j["status"] == "queued" for j in self.jobs.values()) and self.wake_due is None:
                return
            try:
                agents = self.h.agents()
            except (HerdrError, OSError, ValueError):
                return
            changed = False
            for job in list(self.jobs.values()):
                try:
                    changed |= self._refresh(job, agents)
                    job["trouble"] = None
                except Exception as e:  # one job's trouble must not stop the others
                    if not job.get("trouble"):
                        _log(f"refresh {job['id']}: {type(e).__name__}: {e}")
                    job["trouble"] = f"{type(e).__name__}: {e}"
            for job in list(self.jobs.values()):
                if job["status"] == "queued":
                    changed |= self._advance(job)
            self._maybe_wake(agents)
            if changed:
                self._save()
                self.changed.notify_all()

    def run_monitor(self, stop: threading.Event, every: float = 1.5) -> None:
        while not stop.wait(every):
            try:
                self.tick()
            except Exception as e:  # never let the monitor die
                _log(f"tick: {type(e).__name__}: {e}")

    # -- internals ------------------------------------------------------------------

    def _advance(self, job: dict) -> bool:
        """Start a queued job when its dependencies are done and a pane slot is free."""
        for d in job["after"]:
            dep = self.jobs[d]
            ended = dep.get("ended_as") or dep["status"] if dep["status"] == "closed" else dep["status"]
            if ended in RESTING or (dep["status"] == "closed" and not dep["result"]):
                job.update(status="failed", error=f"dependency {d} {ended}", finished=self.clock())
                return True
            if dep["status"] not in ("done", "closed"):
                return False
        if self._live_count() >= int(self.cfg["worker"]["max_live"]) and not self._evict():
            return False
        try:
            self._start(job)
        except Exception as e:
            job.update(status="failed", error=f"start: {e if str(e) else type(e).__name__}", finished=self.clock())
        return True

    def _start(self, job: dict) -> None:
        brief = self._write_brief(job)
        inline = brief.stat().st_size <= INLINE_BRIEF_MAX
        worker = self._worker(job)
        command, env = worker.prepare(job)
        tab, pane = self._place(job["cwd"], {"ORCHMCP_JOB": job["id"], **env})
        job.update(tab=tab, pane=pane, status="starting", started=self.clock(), brief=str(brief))
        worker.start(job, command, brief, inline)

    def _who(self, agent: str | None, role: str | None, model: str | None, effort: str | None) -> dict:
        """Which agent takes the job, in what role, on what model: the call, then the role, then the agent's settings."""
        role = (role or "worker").strip().lower()
        if role not in self.cfg["roles"]:
            raise JobError(f"unknown role {role!r}; known: {', '.join(self.cfg['roles'])}")
        r = self.cfg["roles"][role]
        name = (agent or r.get("agent") or self.cfg["worker"]["agent"]).strip().lower()
        name = workers.ALIASES.get(name, name)
        worker = self._worker({"agent": name})
        if not agent and name not in (here := workers.available(self.cfg)) and here:
            raise JobError(f"{name}, the default for this, is not installed here; name one with `agent`: {', '.join(here)}"
                           " (the user can set another default in ~/.config/orchmcp/config.toml: [worker] agent)")
        own = not agent or name == workers.ALIASES.get(r.get("agent") or "", r.get("agent"))  # a role's model is for its agent
        out = {"agent": name, "role": role, "read_only": bool(r.get("read_only"))}
        for what, given in (("model", model), ("effort", effort)):
            v = given or (r.get(what) if own else "") or worker.spec.get(what) or ""
            if v and not worker.supports(what):
                raise JobError(f"orchmcp can't set the {what} for {name}; set it in {name} itself, or in args under [agents.{name}]")
            out[what] = str(v)
        return out

    def _worker(self, job: dict) -> workers.Worker:
        name = job.get("agent") or "dsh"
        if name not in self._workers:
            spec = self.cfg["agents"].get(name, {})
            w = Dsh(self, spec) if (spec.get("kind") or name) == "dsh" else workers.make(self.h, name, spec, self.clock)
            if w is None:
                raise JobError(f"unknown agent {name!r}; known: {', '.join(dict.fromkeys([*self.cfg['agents'], *workers.HERDR_KINDS]))}")
            self._workers[name] = w
        return self._workers[name]

    def _with_plugin(self, job: dict, command: list[str]) -> tuple[list[str], dict]:
        """Load dsh-orchmcp into this worker, if there is one, and give it a socket to answer on."""
        setting = self.cfg["worker"]["plugin"]
        if not (setting and plugin.installed()):
            entry = plugin.find(setting)
            overlay = self.state_dir / "dsh-orchmcp.yml"
            patched = plugin.with_overlay(command, overlay) if entry else None
            if not patched:
                return command, {}
            plugin.write_overlay(overlay, entry)
            command = patched
        sock = plugin.new_socket(self.state_dir / "sockets" / f"{self.tag}-{job['id']}.sock")
        job["answer_socket"] = str(sock)
        return command, {plugin.SOCKET_ENV: str(sock)}

    def _refresh(self, job: dict, agents: dict) -> bool:
        st = job["status"]
        if st not in FOLLOWED:
            return False
        now = self.clock()
        worker = self._worker(job)
        if st in RESTING:
            if job["error"] or not job["session"] or job["pane"] not in agents:
                return False
            return self._resumed(job, worker.turns(job))
        state = (agents.get(job["pane"]) or {}).get("agent_status")
        if worker.watch_blocked:
            if state == "blocked" and st != "blocked":
                job["blocked_since"] = job.get("blocked_since") or now
                if now - job["blocked_since"] < BLOCKED_AFTER_S:
                    return False
                job.update(status="blocked", was=st, was_delivered=job["delivered"], delivered=False, screen=self._screen_tail(job, 15))
                return True
            if state == "blocked":
                return False
            job["blocked_since"] = None
            if st == "blocked":  # answered, or the pane is gone
                st = job["was"]
                job.update(status=st, screen=None, delivered=job.get("was_delivered", False), start_from=now)
                return True
        if st == "starting":
            try:
                rec = worker.find(job, state)
            except workers.StartFailed as e:
                job.update(status="failed", finished=now, error=f"{e}; screen:\n" + self._screen_tail(job))
                return True
            if rec:
                job.update(status="working", **rec)
                for name in (f"orchmcp-{job['id']}", f"orchmcp-{self.tag}-{job['id']}"):
                    try:
                        self.h.rename(job["pane"], name)
                        break
                    except HerdrError:
                        continue
                return True
            if now - (job.get("start_from") or job["started"]) > float(self.cfg["worker"]["start_timeout_s"]):
                job.update(status="failed", finished=now,
                           error="worker session did not start; screen:\n" + self._screen_tail(job))
                return True
            return False

        # A pane that is gone, or a worker that left it, ends the job.
        if job["pane"] not in agents:
            job["missing_since"] = job["missing_since"] or now
            if now - job["missing_since"] < 6:
                return False
            if self.h.pane(job["pane"]) is None:
                job.update(status="closed" if st == "done" else "failed", finished=job["finished"] or now,
                           error=job["error"] if st == "done" else "worker pane was closed")
            elif st != "done":
                job.update(status="failed", finished=now, error="worker exited; screen:\n" + self._screen_tail(job))
            else:
                return False
            return True
        job["missing_since"] = None

        ts = worker.turns(job, state)
        if job["cancel_requested"] and state in ("idle", "done") and now - (job.get("cancel_at") or now) > CANCEL_SETTLE_S:
            t = ts[max(ts)] if ts and max(ts) >= job["target"] else dsh.Turn(job["target"])
            if not t.ended:
                ts = {**ts, t.n: dsh.Turn(**{**t.__dict__, "ended": True, "reason": "interrupted"})}
        if not ts:
            return False
        latest = ts[max(ts)]
        asked = st == "question" and not (job["question"] or {}).get("call")
        if latest.question and not latest.ended and worker.native_questions:
            if st != "question" or (job["question"] or {}).get("call") != latest.question["call"]:
                job.update(status="question", question=latest.question, delivered=False)
                return True
            return False
        if st == "question" and not asked:
            job.update(status="working", question=None)
            st = "working"
        if st == "working":
            ended = [t for n, t in ts.items() if n >= job["target"] and t.ended]
            if ended:
                t = max(ended, key=lambda t: t.n)
                fine = t.reason in ("completed", "answered")
                if not fine and state == "working" and worker.watch_blocked:
                    return False  # e.g. retrying after an error
                if t.reason == "no report":
                    job.update(status="failed", finished=now, error="went idle without writing its report; screen:\n" + self._screen_tail(job))
                    return True
                question = None if worker.native_questions else workers.question_in(t.final)
                gave_up = workers.gave_up(_clean_final(t.final))
                files = []
                for n in range(job["target"], t.n + 1):
                    for f in (ts[n].files if n in ts else []):
                        if f not in files:
                            files.append(f)
                cancelled = job["cancel_requested"] and not fine
                job.update(
                    status="cancelled" if cancelled else "question" if question else "done" if fine and not gave_up else "failed",
                    question={"turn": t.n, "questions": [{"question": question}]} if question else None,
                    finished=now, delivered=False, cancel_requested=False,
                    result={"turn": t.n, "final": _clean_final(t.final), "reason": "completed" if fine else t.reason, "model": t.model,
                            "files": [_rel(f, job["cwd"]) for f in files], "tool_calls": sum(ts[n].tool_calls for n in range(job["target"], t.n + 1) if n in ts),
                            "seconds": round(now - (job["started"] or now))},
                )
                return True
            return False
        return self._resumed(job, ts)

    def _resumed(self, job: dict, ts: dict) -> bool:
        """The user may have continued a finished worker by hand; follow the new turn."""
        last = (job["result"] or {}).get("turn") or 0
        if not ts or max(ts) <= last or ts[max(ts)].ended:
            return False
        job.update(status="working", target=max(ts), delivered=False, started=self.clock(), finished=None, question=None)
        return True

    def _maybe_wake(self, agents: dict) -> None:
        if not self.cfg["wake"]["enabled"] or not self.parent.pane:
            self.wake_due = None
            return
        pending = [j for j in self.jobs.values() if self._reportable(j)]
        if not pending or self.waiters:
            self.wake_due = None
            return
        sig = ",".join(f"{j['id']}:{j['status']}:{(j['result'] or {}).get('turn', '')}" for j in pending)
        if sig == self.woken:
            return
        now = self.clock()
        if self.wake_due is None:
            self.wake_due = now + float(self.cfg["wake"]["delay_s"])
            return
        if now < self.wake_due:
            return
        parent = agents.get(self.parent.pane)
        if parent and parent.get("agent_status") in ("working", "blocked"):
            return  # try again once it settles
        running = sum(1 for j in self.jobs.values() if j["status"] in RUNNING)
        parts = [f"{j['id']} " + ({"question": "has a question", "blocked": "is stopped at a prompt only the user should answer, in its pane"}.get(j["status"], j["status"])) for j in pending]
        text = (f"[orchmcp] {', '.join(parts)}" + (f" ({running} still running)" if running else "")
                + ". Call the orchmcp wait tool to collect.")
        try:
            if parent is None:
                raise HerdrError("no_agent", "requester pane is not a known agent")
            self.h.prompt(self.parent.pane, text)
        except HerdrError:
            try:
                self.h.notify("orchmcp", text)
            except HerdrError:
                pass
        self.woken = sig
        self.wake_due = None

    def _reportable(self, job: dict) -> bool:
        return job["status"] in REPORTABLE and not job["delivered"]

    def _select(self, ids: list[str] | None) -> list[dict]:
        if ids:
            return [self._get(i) for i in ids]
        return [j for j in self.jobs.values() if j["status"] in RUNNING or self._reportable(j)]

    def _get(self, jid: str) -> dict:
        job = self.jobs.get((jid or "").strip())
        if not job:
            raise JobError(f"unknown job {jid!r}; known: {', '.join(self.jobs) or 'none'}")
        return job

    def _live_count(self) -> int:
        return sum(1 for j in self.jobs.values() if j["status"] in LIVE and j["pane"])

    def _evict(self) -> bool:
        """Close the oldest collected, finished worker to free a pane slot."""
        idle = [j for j in self.jobs.values()
                if j["status"] in ("done", "failed", "cancelled") and j["delivered"] and j["pane"]]
        if not idle:
            return False
        j = min(idle, key=lambda j: j["finished"] or 0)
        self._close_pane(j)
        j.update(status="closed", ended_as=j["status"])
        return True

    def _close_pane(self, job: dict) -> None:
        if job["pane"]:
            try:
                self.h.close(job["pane"])
            except HerdrError:
                pass
        if job["pane"]:
            self._worker(job).closed(job, last=not any(
                j is not job and j["cwd"] == job["cwd"] and j["status"] in LIVE for j in self.jobs.values()))
        if job.get("answer_socket"):  # closing the pane kills dsh before it can clean up
            Path(job["answer_socket"]).unlink(missing_ok=True)

    def _place(self, cwd: str, env: dict) -> tuple[str, str]:
        """Up to per_tab workers per `orchmcp` tab in a 2x2 grid, then another tab."""
        per_tab = max(1, int(self.cfg["worker"]["per_tab"]))
        by_tab: dict[str, list[dict]] = {}
        for j in sorted(self.jobs.values(), key=lambda j: int(j["id"][1:])):
            if j["status"] in LIVE and j["pane"] and j["tab"]:
                by_tab.setdefault(j["tab"], []).append(j)
        for tab, js in by_tab.items():
            k = len(js)
            if k >= per_tab:
                continue
            if k == 1:
                target, direction = js[0], "right"
            elif k == 2:
                target, direction = js[0], "down"
            else:
                target, direction = js[1], "down"
            try:
                return tab, self.h.split(target["pane"], direction, cwd, env)
            except HerdrError:
                continue
        label = "orchmcp" + (f" {len(by_tab) + 1}" if by_tab else "")
        return self.h.tab_create(self.parent.workspace, cwd, label, env)

    def _screen_tail(self, job: dict, n: int = 12) -> str:
        try:
            lines = [l for l in self.h.read(job["pane"], "visible").splitlines() if l.strip()]
            return "\n".join(lines[-n:])
        except (HerdrError, OSError):
            return "(unreadable)"

    def _write_brief(self, job: dict) -> Path:
        c = self.cfg["context"]
        worker, role = self._worker(job), self.cfg["roles"][job["role"]].get("instructions")
        out = [f"[{workers.marker(job)}: delegated to you by a {self.parent.agent} session in {self.parent.cwd}]", "",
               "## Task", job["task"]]
        if job["context"].strip():
            out += ["", "## Context from the requester", job["context"].strip()]
        if job["files"]:
            out += ["", "## Files to look at", *context.describe_files(job["cwd"], job["files"])]
        if job["after"]:
            out += ["", "## Results of earlier jobs this task builds on"]
            for d in job["after"]:
                dep = self.jobs[d]
                res = dep["result"] or {}
                final = res.get("final") or "(no final message)"
                cap = int(c["dependency_chars"])
                if len(final) > cap:
                    final = final[:cap] + " […]"
                out += [f"### {d}: {dep['task'].splitlines()[0][:120]}",
                        *([f"Its work is on branch {dep['branch']}, in {dep['cwd']}"] if dep["branch"] else []),
                        f"Changed files: {', '.join(res.get('files') or []) or 'none recorded'}", final]
        if job["branch"]:
            out += ["", "## Workspace",
                    f"You are in a separate git worktree on branch {job['branch']}. Commit your work there when done."]
        if role:
            out += ["", "## Your role", role.strip()]
        out += ["", "## How to work and report",
                f"- Work in {job['cwd']}; paths in the task are relative to it.",
                "- Do only this task. Other workers may be editing other parts of this project at the same time.",
                "- Do not commit, push, or switch branches unless the task says to."
                if not job["branch"] else "- Do not push or switch branches.",
                "- " + worker.ask, "- " + workers.GIVE_UP]
        if not role:
            out += ["- Verify your work (run tests or the code) where you can.",
                    "- End with a short report as your final message: what you did, files changed, how you verified it,"
                    " anything left open. Under 10 lines."]
        out += ["- Your final message is passed back to the requester word for word.", *worker.report_note(job)]
        if job["diff"]:
            out += ["", f"## Current uncommitted changes (git diff {job['diff']})", "```diff",
                    context.diff(job["cwd"], job["diff"], int(c["diff_chars"])), "```"]
        if job["share_conversation"]:
            digest = context.conversation_digest(self.parent.session_id, int(c["conversation_chars"]))
            if digest:
                out += ["", "## Recent requester conversation (background only; the Task above is what to do)", digest]
        out += ["", f"Now do the task under ## Task."]
        self.brief_dir.mkdir(parents=True, exist_ok=True)
        path = self.brief_dir / f"{job['id']}.md"
        path.write_text("\n".join(out) + "\n")
        return path

    def view(self, job: dict, full: bool = False) -> dict:
        task = job["task"].splitlines()[0]
        v = {"id": job["id"], "status": job["status"], "task": task if len(task) <= 60 else task[:59] + "…",
             "agent": job.get("agent") or "dsh"}
        if job.get("role") not in (None, "worker"):
            v["role"] = job["role"]
        if job["name"]:
            v["name"] = job["name"]
        if job["pane"]:
            v["pane"] = job["pane"]
        if job["branch"]:
            v["branch"] = job["branch"]
        if job["after"] and job["status"] == "queued":
            v["after"] = job["after"]
        if job["error"] or job.get("trouble"):
            v["error"] = job["error"] or f"can't follow it right now: {job['trouble']}"
        res = job["result"]
        if res and (job["status"] in ("done", "cancelled", "closed") or job["status"] == "failed" and not job["error"]):
            v.update(turn=res["turn"], reason=res["reason"], model=res["model"], files=res["files"],
                     tool_calls=res["tool_calls"], seconds=res["seconds"])
            if full:
                cap = int(self.cfg["roles"].get(job.get("role"), {}).get("result_chars") or self.cfg["result"]["chars"])
                final = res["final"] or "(the worker ended without a final message)"
                v["final"] = final if len(final) <= cap else final[:cap] + f"\n[… cut at {cap} chars; result(handle) has the rest]"
        if job["status"] == "question" and job["question"]:
            v["questions"] = job["question"]["questions"]
        if job["status"] == "blocked":
            v["screen"] = job.get("screen") or ""
        return v

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        data = {"parent": self.parent.__dict__, "seq": self.seq, "woken": self.woken, "jobs": self.jobs,
                "updated": self.clock()}
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        os.replace(tmp, self.state_path)

    def _load(self) -> None:
        try:
            data = json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return
        self.seq = int(data.get("seq", 0))
        self.jobs = data.get("jobs") or {}
        for job in self.jobs.values():  # saved by a version that only knew dsh
            for k, v in {"uid": str(uuid.uuid4()), "agent": "dsh", "role": "worker", "read_only": False,
                         "model": "", "effort": "", "record": None}.items():
                job.setdefault(k, v)
        self.woken = data.get("woken", "")


def _clean_final(text: str) -> str:
    """Drop dsh's leading "⏵ doing X" status line; keep the report itself."""
    lines = (text or "").strip().splitlines()
    while lines and (lines[0].lstrip().startswith("⏵") or not lines[0].strip()):
        lines.pop(0)
    return "\n".join(lines).strip() or (text or "").strip()


def _rel(path: str, cwd: str) -> str:
    if not os.path.isabs(path):
        return path
    try:
        r = os.path.relpath(path, cwd)
    except ValueError:
        return path
    return path if r.startswith("..") else r


def _log(msg: str) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(STATE_DIR / "mcp.log", "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass
