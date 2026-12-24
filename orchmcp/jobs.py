"""Jobs: one delegated task = one worker agent's session in a visible herdr pane.

A job is started with its brief as the worker's first prompt, followed through the
worker's session record (turns, final answer, questions), continued with prompts sent
into the same session, and closed when its pane is no longer needed. The requester
(Claude Code / Codex over MCP) only ever sees handles, statuses and final messages.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import context, dsh, prompt, workers
from .config import STATE_DIR, load_config
from .herdr import Herdr, HerdrError
from .machines import DROP_S, HAND_OVER_S, HAND_OVER_TRIES, UPDATE, JobError, Link, Unreachable, hostname, known, machine_id, pick

LIVE = ("starting", "working", "blocked", "question", "done", "failed", "cancelled")  # may hold a pane
RUNNING = ("queued", "starting", "working", "blocked")
FINISHED = ("done", "failed", "cancelled")
REPORTABLE = (*FINISHED, "question", "blocked")
RESTING = ("failed", "cancelled")  # over, but the user may go on in the pane
FOLLOWED = ("starting", "working", "blocked", "question", "done", *RESTING)
# About a job on another machine: which one and how to reach it, whether it was offered to it and taken, why there is
# no contact, that it must still be closed there. `news` counts reports, so that two alike aren't taken for one.
FAR = {"machine": None, "via": None, "offered": False, "sent": False, "away": None, "tries": 0, "drop": False, "news": 0, "unseen": False}
# A job may go through several short sessions: which one this is (`sid`: its id, if not the job's uid), how often it was
# told to hand over, how many sessions this task has used, and what the earlier ones did.
ONE_SESSION = {"sid": None, "part": 1, "nudged": 0, "parts": 1, "earlier": None, "steps": 0}
MIN_PANE = (70, 16)  # columns and rows a pane keeps when it is split; prompts have to stay readable
BLOCKED_AFTER_S = 3  # a prompt that stays up this long is waiting for the user
CANCEL_SETTLE_S = 8  # an interrupted agent that recorded no end of its turn, and sits idle this long, has stopped
INLINE_BRIEF_MAX = 100_000  # bytes; one argv string may not exceed 128 KiB on Linux


class WaitCancelled(Exception):
    """The client gave up on this `wait`."""


@dataclass
class Parent:
    """The agent that delegates: where it runs and how to reach it."""

    pane: str | None
    workspace: str | None
    session_id: str | None
    cwd: str
    agent: str
    name: str | None = None  # a requester on another machine: its session there,
    machine: str = ""        # and what that machine is called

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
        if self.name:
            return self.name
        if self.session_id:
            return self.session_id
        return f"pane-{self.pane.replace(':', '-')}" if self.pane else f"pid-{os.getppid()}"


class DshAdapter:
    """dsh-tui's side of a job. Tests replace this with a fake."""

    def __init__(self, h: Herdr):
        self.h = h
        self._readers: dict[str, dsh.LogReader] = {}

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

    def events(self, session_id: str) -> list[dict]:
        r = self._readers.get(session_id)
        if r is None:
            path = dsh.find_log(session_id)
            if path is None:
                return []
            r = self._readers[session_id] = dsh.LogReader(path)
        return r.events()

    def inject(self, socket_path: str, text: str) -> None:
        dsh.inject(socket_path, text)

    def answer(self, pane: str, questions: list[dict], answers: list[str]) -> None:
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
    """dsh-tui: it reports its own state and asks questions in a dialog we can answer."""

    watch_blocked = False
    native_questions = True
    ask = "If blocked on a choice, ask via ask_user_question (always allowed even with approvals off)."

    def __init__(self, manager: "Manager", spec: dict):
        super().__init__(manager.h, "dsh", spec)
        self.m = manager

    def supports(self, what):
        return what == "model"

    def models(self):
        return dsh.profiles()

    def command(self, job):
        # The dsh-tui launcher only opens its own profile; dsh opens any.
        own = (["dsh", "--profile", job["model"]] if job.get("model") else
               self.spec.get("command") or self.m.cfg["agents"]["dsh"]["command"])
        return [*own, *(self.spec.get("args") or []),
                *((self.spec.get("read_only_args") or []) if job.get("read_only") else [])]

    def start(self, job, command, brief, inline):
        self.h.run(job["pane"], self.m.adapter.launch_command(command, brief, inline))

    def find(self, job, state):
        rec = self.m.adapter.find_session(job["pane"])
        return {"session": rec["sessionId"], "socket": rec["socketPath"]} if rec else None

    def events(self, job) -> list[dict]:
        return self.m.adapter.events(job["session"]) if job["session"] else []

    def turns(self, job, state=None):
        return dsh.turns(self.events(job))

    def send(self, job, text):
        self.m.adapter.inject(job["socket"], text)

    def interrupt(self, job):
        self.m.adapter.interrupt(job["pane"])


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
        self.tag = hashlib.sha1(self.parent.key.encode()).hexdigest()[:8]  # the start of a key may be the same in two of them
        # What its workers are called in herdr: the folder it works in.
        self.label = re.sub(r"[^a-z0-9]+", "-", Path(self.parent.cwd).name.lower()).strip("-")[:24] or "orchmcp"
        self.jobs: dict[str, dict] = {}
        self.seq = 0
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.waiters = 0
        self._awaited: list[set[str]] = []  # the jobs each open `wait` will report
        self._reusing: set[str] = set()
        self._auto_closing: set[str] = set()
        self._workers: dict[str, workers.Worker] = {}
        self._report_workers: dict[str, workers.Worker] = {}
        self._links: dict[str, Link] = {}
        self.caller = threading.local()  # the session id of the call now running in this thread
        self.live = False  # the monitor runs, so links may keep themselves current
        self.wake_due: float | None = None
        self.woken: str = ""
        self._sweep_at: float | None = None  # when the settings-file sweep last ran
        self._load()

    # -- requester verbs ----------------------------------------------------------

    def delegate(self, task: str, context_notes: str = "", files: list[str] | None = None,
                 after: list[str] | None = None, cwd: str | None = None, isolate: bool = False,
                 diff: str | None = None, share_conversation: bool | None = None, name: str | None = None,
                 agent: str | None = None, role: str | None = None, model: str | None = None,
                 effort: str | None = None, machine: str | None = None, auto_close: bool = False,
                 reuse: str | bool | None = None, full_tools: bool = False) -> dict:
        if not (task or "").strip():
            raise JobError("task is empty")
        r = self._role(role)
        where = self._where(machine or r.get("machine"))
        if where:  # ask first: whether it is reachable, has the agent and has the folder
            own = not agent or _agent(agent) == _agent(r.get("agent"))
            there = self._link(where).call(
                "check", 60, cwd=_there(cwd or self.parent.cwd), agent=agent or r.get("agent"), role=(role or "worker").strip().lower(),
                spec={"read_only": bool(r.get("read_only"))}, model=model or (r.get("model") if own else None),
                effort=effort or (r.get("effort") if own else None), isolate=isolate)
            files = [os.path.relpath(f, self.parent.cwd) if not cwd and f.startswith(self.parent.cwd + os.sep) else _there(f)
                     for f in files or []]
        with self.lock:
            who = there["who"] if where else self._who(agent, role, model, effort)
            after = [a.strip() for a in after or [] if a.strip()]
            for a in after:
                if a not in self.jobs:
                    raise JobError(f"unknown job in after: {a}")
            cwd = there["cwd"] if where else os.path.abspath(os.path.expanduser(cwd or self.parent.cwd))
            if not where and not os.path.isdir(cwd):
                raise JobError(f"cwd does not exist: {cwd}")
            target = self._reuse_target(reuse, who, cwd, where, isolate, after, bool(full_tools)) if reuse else None
            if target is None:
                self.seq += 1
                return self.view(self._new(
                    f"w{self.seq}", str(uuid.uuid4()), who, task, context_notes, files, cwd, isolate, name,
                    after=after, diff=diff or None, machine=where, via=self._link(where).spec if where else None,
                    auto_close=bool(auto_close), full_tools=bool(full_tools), share_conversation=r.get("share_conversation", self.cfg["context"]["share_conversation"])
                    if share_conversation is None else bool(share_conversation)))
            delta = self._delta_brief(target, task, context_notes, files, diff)
            if not where:
                return self._reuse_job(target, task, delta, auto_close)
            # A remote reply takes the link lock before mirroring the job under the manager lock.
            self._reusing.add(target["id"])
        try:
            return self._reuse_job(target, task, delta, auto_close)
        finally:
            with self.lock:
                self._reusing.remove(target["id"])
                self.changed.notify_all()

    def _reuse_target(self, reuse: str | bool, who: dict, cwd: str, where: str | None, isolate: bool,
                      after: list[str], full_tools: bool = False) -> dict | None:
        if not isinstance(reuse, (str, bool)):
            raise JobError("reuse must be 'auto', a job handle, or a boolean")
        explicit = isinstance(reuse, str) and reuse != "auto"
        if who["role"] == "reviewer" or isolate or after:
            if explicit:
                raise JobError("reuse requires a non-reviewer job without isolate or after")
            return None
        candidates = [self._get(reuse)] if explicit else reversed(self.jobs.values())
        dependencies = {dep for job in self.jobs.values() if job["status"] != "closed" for dep in job["after"]}
        limit = int(self.cfg["worker"].get("max_reuses", 3))
        agents = None
        if not where:
            try:
                agents = self.h.agents()
            except (HerdrError, OSError, ValueError):
                agents = None
        for j in candidates:
            if (j["status"] == "done" and j["delivered"] and j["session"] and not j["isolate"]
                    and j.get("reuses", 0) < limit and j["id"] not in dependencies
                    and j["id"] not in self._reusing and j["id"] not in self._auto_closing
                    and (j["cwd"], j["machine"], bool(j.get("full_tools"))) == (cwd, where, full_tools)
                    and not self._is_long(j)
                    and all(j[k] == who[k] for k in ("agent", "role", "model", "effort"))
                    and (where or (j["pane"] and self.h.pane(j["pane"]) is not None
                                   and ((agents or {}).get(j["pane"]) or {}).get("agent_status") not in ("working", "blocked")))):
                return j
        if explicit:
            raise JobError(f"{reuse} is not an eligible worker to reuse")
        return None

    def _reuse_job(self, job: dict, task: str, delta: str, auto_close: bool) -> dict:
        self.reply(job["id"], delta)
        with self.lock:
            job.update(task=task.strip(), reuses=job.get("reuses", 0) + 1, auto_close=bool(auto_close))
            self._save()
            return {**self.view(job), "reused": True}

    def _new(self, jid: str, uid: str, who: dict, task: str, notes: str, files: list | None, cwd: str, isolate: bool,
             name: str | None, **more) -> dict:
        with self.lock:
            job = {
                "id": jid, "uid": uid, **who, "name": (name or "").strip(), "task": task.strip(), "context": notes or "",
                "files": list(files or []), "after": [], "cwd": cwd, "branch": None, "isolate": bool(isolate),
                "diff": None, "share_conversation": False, **FAR,
                "status": "queued", "pane": None, "tab": None, "session": None, "record": None, "socket": None,
                "target": 1, "result": None, "question": None, "delivered": False, "error": None,
                "auto_close": False, "reuses": 0, **ONE_SESSION, "full_tools": False,
                "cancel_requested": False, "created": self.clock(), "started": None, "finished": None,
                "brief": None, "missing_since": None, "asker": getattr(self.caller, "session", None) or self.parent.session_id, **more,
            }
            if isolate and not job["machine"]:
                job["cwd"], job["branch"] = context.make_worktree(cwd, jid, self.tag)
            self.jobs[jid] = job
            self._advance(job)
            self._save()
            self.changed.notify_all()
            return job

    def wait(self, ids: list[str] | None = None, all_: bool = False, timeout_s: float = 600, close: bool = False,
             cancelled: threading.Event | None = None) -> dict:
        deadline = self.clock() + max(0.0, float(timeout_s))
        with self.lock:
            sel = self._select(ids)
            self.waiters += 1
            awaited = {j["id"] for j in sel}
            self._awaited.append(awaited)
            try:
                while True:
                    if cancelled and cancelled.is_set():  # nobody reads the answer: leave the reports for the next wait
                        raise WaitCancelled
                    ready = [j for j in sel if self._reportable(j)]
                    busy = [j for j in sel if j["status"] in RUNNING and j not in ready]
                    if ready and (not all_ or not busy):
                        break
                    if not busy or self._stuck():
                        break
                    left = deadline - self.clock()
                    if left <= 0:
                        break
                    self.changed.wait(min(left, 2.0))
                for j in ready:
                    j["delivered"] = True
                self.woken = ""
                self._save()
                for where in {j["machine"] for j in ready if j["machine"]}:
                    self._kick(where)
                ready_views = [self.view(j, full=True) for j in ready]
                pending_views = [self.view(j) for j in sel if j not in ready and j["status"] != "closed"]
                to_close = [j["id"] for j in ready if j["status"] in FINISHED and (close or j.get("auto_close"))]
                self._auto_closing.update(to_close)
            finally:
                self.waiters -= 1
                self._awaited = [w for w in self._awaited if w is not awaited]  # by identity: two waits may be alike
        if closing := to_close:
            try:
                if to_close := [i for i in to_close if self._settled(i)]:
                    self.close(to_close)
            except (HerdrError, OSError) as e:
                _log(f"close {to_close}: {e}")  # the report matters, not the pane
            finally:
                with self.lock:
                    self._auto_closing.difference_update(closing)
        return {"ready": ready_views, "pending": pending_views}

    def reply(self, jid: str, text: str, answers: list[str] | None = None) -> dict:
        if self._get(jid)["machine"]:
            return self._far(jid, "reply", text=text or "", answers=answers)
        with self.lock:
            job = self._get(jid)
            if job["id"] in self._auto_closing:
                raise JobError(f"{jid} is closing")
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
                recorded = dsh.question_answer(worker.events(job), call)
                late = recorded is not None  # by hand, in the pane: keys would land somewhere else now
                if not late:
                    self.adapter.answer(job["pane"], questions, ans)
                    recorded = dsh.wait_for(lambda: dsh.question_answer(worker.events(job), call), 6, 0.4)
                job.update(status="working", question=None, delivered=False)
                self._save()
                out = self.view(job)
                out["recorded_answer"] = recorded or "(not seen in the session log yet)"
                if late:
                    out["error"] = "already answered in the worker's pane; your answer was not used"
                return out
            gave_up = st == "failed" and not job["error"] and self.h.pane(job["pane"])  # said so itself; may be told how
            if st in ("done", "cancelled") or asked or gave_up:
                if not job["session"]:
                    raise JobError(f"{jid} has no session to continue")
                text = text or "\n".join(answers or [])
                if not text.strip():
                    raise JobError("text is empty")
                if st == "done" and self._is_long(job):
                    # Its session is long already, and each step would send all of it again.
                    job.update(parts=1, earlier=None)
                    self._fresh(job, "## Report so far", (job["result"] or {}).get("final") or "(none)",
                                "", "## Next message from the requester: do this now", text)
                    self._save()
                    return self.view(job)
                started = max(worker.turns(job) or [0])
                if len(text.encode("utf-8", "replace")) > INLINE_BRIEF_MAX:  # too long to type: hand over a file, as _start does
                    self.brief_dir.mkdir(parents=True, exist_ok=True)
                    path = self.brief_dir / f"{jid}-{started + 1}.md"
                    path.write_text(text + "\n")
                    text = f"Read the whole file {path} first: it is the requester's next message to you. Then do what it says."
                try:
                    worker.send(job, text)
                except workers.NotReady:
                    raise JobError(f"nothing was sent: the pane of {jid} ({job['pane']}) does not show "
                                   f"{job.get('agent') or 'dsh'}'s input line. It may be at a prompt that is the user's to answer; "
                                   "the user should look there") from None
                job.update(status="working", target=started + 1, delivered=False, cancel_requested=False, parts=1, earlier=None,
                           nudged=job.get("steps", 0) // (worker.max_steps() or 1), question=None, finished=None, started=self.clock())
                self._save()
                return self.view(job)
            if st == "blocked":
                raise JobError(f"{jid} is stopped at a prompt that is the user's to answer: in its pane {job['pane']}, or by telling you"
                               " what to choose, which you pass on with answer_prompt")
            if st in ("working", "starting", "queued"):
                raise JobError(f"{jid} is {st}; wait for it (or cancel it) before sending a follow-up")
            raise JobError(f"{jid} is {st}; delegate a new job instead")

    def answer_prompt(self, jid: str, choice: str) -> dict:
        """Choose an option in the prompt a blocked job shows. It is the user's choice; the requester only passes it on."""
        if self._get(jid)["machine"]:
            return self._far(jid, "answer_prompt", choice=choice)
        with self.lock:
            job = self._get(jid)
            if job["status"] != "blocked":
                raise JobError(f"{jid} is {job['status']}, not stopped at a prompt")
            pane = job["pane"]
            try:
                screen = self.h.read(pane, "visible")
            except (HerdrError, OSError):
                screen = None
            shown = prompt.excerpt(screen) if screen is not None else "(unreadable)"
            if screen is None or not prompt.same(shown, job["screen"]):  # what the user agreed to is not what is there now
                job["screen"] = shown
                self._save()
                raise JobError(f"nothing was sent: {jid} no longer shows the prompt the user answered. Its screen now:\n{shown}\n"
                               "If that is another prompt, ask the user about it")
            found = prompt.menu(screen)
            if not found:
                raise JobError(f"orchmcp can't make out the options of this prompt; the user has to answer it in pane {pane}")
            options, at = found
            try:
                target = prompt.pick(options, choice)
            except ValueError as e:
                raise JobError(str(e)) from None

            def look():
                try:
                    now_screen = self.h.read(pane, "visible")
                except (HerdrError, OSError):
                    return None
                if not prompt.still(screen, now_screen):
                    return None
                now = prompt.menu(now_screen)
                return now if now and now[0] == options else None
            for _ in range(len(options)):
                if at == target:
                    break
                self.h.keys(pane, "down" if target > at else "up")
                moved = dsh.wait_for(lambda: (look() or (None, at))[1] != at and look(), 2, 0.1)
                if not moved:
                    break
                at = moved[1]
            if at != target:
                raise JobError(f"nothing was chosen: the cursor did not get to {str(options[target])!r}; the user has to answer it in pane {pane}")
            try:
                check = self.h.read(pane, "visible")
            except (HerdrError, OSError):
                check = None
            final = prompt.menu(check) if check is not None else None
            if not final or not prompt.still(screen, check) or final[0] != options or final[1] != target:
                raise JobError(f"nothing was chosen: the prompt changed before Enter; the user has to answer it in pane {pane}")
            self.h.keys(pane, "enter")
            # Not "the menu is gone": an agent that exits leaves it on the screen, above what comes next.
            def gone():
                try:
                    return not prompt.still(screen, self.h.read(pane, "visible"))
                except (HerdrError, OSError):
                    return True  # an unreadable screen counts as gone, as before
            if not dsh.wait_for(gone, 5, 0.1):
                raise JobError(f"the prompt is still there after choosing {str(options[target])!r}; the user should look at pane {pane}")
            self._unblock(job)
            self._save()
            self.changed.notify_all()
            return {**self.view(job), "prompt_answer": str(options[target])}

    def _unblock(self, job: dict) -> None:
        job.update(status=job["was"], screen=None, delivered=job.get("was_delivered", False), blocked_since=None,
                   start_from=self.clock())

    def cancel(self, jid: str) -> dict:
        with self.lock:
            job = self._get(jid)
            far = job["sent"]
            if far:
                pass
            elif job["status"] == "queued" or job["machine"] and job["status"] == "starting":
                job.update(status="cancelled", finished=self.clock(), error="cancelled before it started" if not job["offered"] else
                           f"cancelled while {job['machine']} was taking it; if it started there, it is closed as soon as we can say so")
                if job["machine"]:
                    self._kick(job["machine"])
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
            if not far:
                self._save()
                self.changed.notify_all()
                return self.view(job)
        return self._far(jid, "cancel")

    def close(self, ids: list[str] | None = None) -> dict:
        """Close worker panes. No ids: every collected job that is no longer running."""
        with self.lock:
            if ids:
                sel = [self._get(i) for i in ids]
            else:
                sel = [j for j in self.jobs.values()
                       if j["status"] in FINISHED and j["delivered"]]
            closed, far, later = [], [], []
            for j in sel:
                if j["status"] == "closed":
                    continue
                if j["id"] in self._auto_closing and (j["status"] not in FINISHED or not j["delivered"]):
                    continue
                if j["sent"]:
                    far.append(j)
                    continue
                self._close_pane(j)
                self._closed(j)
                closed.append(j["id"])
                if j["machine"]:
                    self._kick(j["machine"])
            self._save()
            self.changed.notify_all()
        for j in far:
            try:
                self._far(j["id"], "close", uid=j["uid"])
                closed.append(j["id"])
            except (JobError, Unreachable) as e:
                later.append(f"{j['id']}: {e}")
                j["drop"] = True
            with self.lock:
                if j["status"] != "closed":
                    self._closed(j)
                j["delivered"] = True
                self._save()
                self.changed.notify_all()
            self._kick(j["machine"])
        return {"closed": closed, "later": later}

    def _closed(self, job: dict) -> None:
        if job["status"] in RUNNING or job["status"] == "question":
            job.update(error="closed while running", finished=self.clock())
        job.update(status="closed", ended_as=job["status"], delivered=True)

    def status(self) -> list[dict]:
        with self.lock:
            return [self.view(j) for j in self.jobs.values()]

    def result(self, jid: str, part: str = "final") -> dict:
        job = self._get(jid)
        if job["sent"] and part != "final":
            return self._link(job["machine"]).call("result", id=jid, part=part)
        with self.lock:
            if part == "final":
                if not job["result"]:
                    raise JobError(f"{jid} has no result yet ({job['status']})")
                return {"id": jid, "turn": job["result"]["turn"], "final": job["result"]["final"]}
            if part == "screen":
                if not job["pane"]:
                    raise JobError(f"{jid} has no pane")
                return {"id": jid, "screen": prompt.excerpt(self.h.read(job["pane"], "visible"))}
            if part != "turn":
                raise JobError(f"unknown part {part!r}; it is final, turn or screen")
            ts = self._worker(job).turns(job) if job["session"] else {}
            n = (job["result"] or {}).get("turn") or (max(ts) if ts else None)
            t = ts.get(n) if n else None
            if not t:
                raise JobError(f"{jid} has no turn yet")
            return {"id": jid, "turn": n, "prompt": t.prompt, "steps": t.calls, "messages": t.texts}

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
                if job["machine"]:
                    continue  # its link follows it
                try:
                    if self._refresh(job, agents):
                        changed = True
                        if self._reportable(job):
                            job["news"] += 1
                    job["trouble"] = None
                except Exception as e:  # one job's trouble must not stop the others
                    if not job.get("trouble"):
                        _log(f"refresh {job['id']}: {type(e).__name__}: {e}")
                    job["trouble"] = f"{type(e).__name__}: {e}"
            for job in list(self.jobs.values()):
                if job["status"] == "queued" and not job["sent"]:
                    changed |= self._advance(job)
            changed |= self._sweep()
            self._maybe_wake(agents)
            if changed:
                self._save()
                self.changed.notify_all()

    def _sweep(self) -> bool:
        """Once a minute: clean up a settings file left behind when a pane went away without `_close_pane`
        (a start that failed after the pane was made, a pane closed by hand, a failed or cancelled job)."""
        now = self.clock()
        if self._sweep_at is not None and now - self._sweep_at < 60:
            return False
        self._sweep_at = now
        changed = False
        for job in list(self.jobs.values()):
            if job.get("machine") or job["status"] not in ("closed", "failed", "cancelled"):
                continue
            if not job.get("brief") or job.get("swept"):
                continue
            if job.get("pane") and self.h.pane(job["pane"]) is not None:
                continue  # still there: agy may still need its settings file
            if self._worker_closed(job):
                job["swept"] = True
                changed = True
        return changed

    def run_monitor(self, stop: threading.Event, every: float = 1.5) -> None:
        self.live = True
        for where in {j["machine"] for j in self.jobs.values() if j["machine"] and (j["status"] != "closed" or self._is_unwanted(j))}:
            self._kick(where)
        while not stop.wait(every):
            try:
                self.tick()
            except Exception as e:  # never let the monitor die
                _log(f"tick: {type(e).__name__}: {e}")

    # -- jobs on other machines: our side ---------------------------------------------

    def machines(self) -> dict[str, dict]:
        return known(self.cfg, self.h)

    def _where(self, name: str | None) -> str | None:
        return pick(name, self.machines()) if name else None

    def _link(self, name: str) -> Link:
        with self.lock:
            if name not in self._links:
                # What its jobs were started with will do: herdr may not answer, or the machine may have been renamed.
                spec = self.machines().get(name) or next((j["via"] for j in self.jobs.values() if j["machine"] == name and j["via"]), None)
                if not spec:
                    raise JobError(f"{name} is no longer among the known machines")
                self._links[name] = Link(self, name, spec)
            return self._links[name]

    def _kick(self, name: str) -> None:
        if self.live:
            try:
                self._link(name).kick()
            except JobError as e:
                self.out_of_touch(name, str(e))

    def _far(self, jid: str, verb: str, **args) -> dict:
        """Do something to a job on the machine that runs it."""
        job = self._get(jid)
        if not job["sent"]:
            raise JobError(f"{jid} is {job['status']}" + (f" ({job['error']})" if job["error"] else "") + ("; wait for it first" if job["status"] in RUNNING else ""))
        if verb == "reply":
            if job["id"] in self._auto_closing:
                raise JobError(f"{jid} is closing")
            again = job.get("unsure") or {}  # no answer last time: if this is the same reply, let it be recognised there
            token = again["token"] if (again.get("text"), again.get("answers")) == (args["text"], args["answers"]) else uuid.uuid4().hex
            job["unsure"] = {"text": args["text"], "answers": args["answers"], "token": token}
            args["token"] = token
        try:
            r = self._link(job["machine"]).on_job(job, verb, **args)
        except Unreachable as e:
            if verb == "answer_prompt":
                raise Unreachable(f"{e}. Call wait to see whether the prompt is still there") from None
            raise Unreachable(f"{e}. " + ("The reply may have arrived all the same; sending the same one again is safe" if verb == "reply" else "Try again later")) from None
        except JobError as e:
            if str(e).startswith("unknown request"):
                raise JobError(f"the orchmcp on {job['machine']} is too old for this; on that machine, run: {UPDATE}") from None
            raise
        with self.lock:
            if verb == "reply":
                job.update(started=self.clock(), unsure=None)
                self._save()
            v = self.view(job)
        self._kick(job["machine"])
        return {**v, **{k: r[k] for k in ("recorded_answer", "prompt_answer", "error") if k in r}}

    def introduction(self) -> dict:
        key = re.sub(r"[^A-Za-z0-9._-]", "-", self.state_path.stem)  # parent.key may change later, for Codex
        return {"key": f"{key}@{machine_id(self.state_dir)}", "agent": self.parent.agent, "cwd": self.parent.cwd, "machine": hostname()}

    def met(self, name: str, about: dict) -> None:
        """Remember what a machine has, for the tool description of later sessions."""
        path = self.state_dir / "machines.json"
        seen = self.seen_machines()
        if seen.get(name) != about:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({**seen, name: about}, indent=1))

    def seen_machines(self) -> dict:
        try:
            return json.loads((self.state_dir / "machines.json").read_text())
        except (OSError, ValueError):
            return {}

    def _on(self, name: str) -> list[dict]:
        return [j for j in self.jobs.values() if j["machine"] == name and j["status"] != "closed"]

    def pace(self, name: str) -> float | None:
        """Seconds until the next look at this machine; None when nothing is open there."""
        with self.lock:
            if self.unwanted(name):
                return 1.5
            js = [j for j in self._on(name) if j["sent"] or j["status"] == "starting"]
            return None if not js else 1.5 if any(j["status"] in RUNNING for j in js) else 10

    def unsent(self, name: str) -> list[dict]:
        with self.lock:
            return [j for j in self._on(name) if j["status"] == "starting" and not j["sent"]]

    def _is_unwanted(self, job: dict) -> bool:
        taken = job["offered"] and not job["sent"] and job["status"] not in ("queued", "starting")
        return (job["drop"] or taken) and self.clock() - (job["finished"] or 0) < DROP_S

    def unwanted(self, name: str) -> list[dict]:
        with self.lock:
            return [j for j in self.jobs.values() if j["machine"] == name and self._is_unwanted(j)]

    def dropped(self, job: dict) -> None:
        with self.lock:
            job.update(drop=False, offered=False)
            self._save()

    def parcel(self, job: dict) -> dict:
        with self.lock:
            job["offered"] = True
            self._save()
            return {**{k: job[k] for k in ("id", "uid", "task", "files", "cwd", "isolate", "name")}, "notes": job["context"],
                    "full_tools": bool(job.get("full_tools")),
                    "who": {k: job[k] for k in ("agent", "role", "read_only", "model", "effort")}, "given": self._given(job)}

    def accepted(self, job: dict, there: dict) -> None:
        with self.lock:
            if job["status"] == "starting":  # else it was cancelled on the way: `unwanted` has it now
                job["sent"] = True
                self.mirror({job["id"]: there})

    def refused(self, job: dict, why: str) -> None:
        with self.lock:
            if not job["sent"] and job["status"] == "starting":
                job.update(status="failed", error=f"{job['machine']}: {why}", finished=self.clock(), offered=False)
                self._save()
                self.changed.notify_all()

    def mirror(self, there: dict[str, dict]) -> None:
        """Take over what the other machine says about our jobs."""
        with self.lock:
            for jid, r in there.items():
                job = self.jobs.get(jid)
                if not r or not job or not job["sent"] or job["status"] == "closed":
                    continue
                status, news, delivered = job["status"], job["news"], job["delivered"]
                job.update(r)
                if job["news"] == news:  # no new report: if we have collected the last one, it may not know that yet
                    job["delivered"] = delivered or job["delivered"]
                if job["status"] != status:
                    job["finished"] = None if job["status"] in RUNNING else self.clock()
            self._save()
            self.changed.notify_all()

    def in_touch(self, name: str, ids: dict[str, str]) -> None:
        with self.lock:
            for job in self._on(name):
                job.update(away=None, tries=0)
                if job["sent"] and ids.get(job["id"]) != job["uid"]:
                    job.update(status="closed" if job["delivered"] else "failed", ended_as=job["status"], finished=self.clock(),
                               error=f"{name} no longer knows this job")
                    self._save()
                    self.changed.notify_all()

    def out_of_touch(self, name: str, why: str) -> None:
        with self.lock:
            for job in self._on(name):
                if not job["away"]:
                    _log(f"{job['id']} on {name}: {why}")
                job.update(away=why, tries=job["tries"] + 1)
                if (not job["sent"] and not job["offered"] and job["status"] == "starting"
                        and job["tries"] >= HAND_OVER_TRIES and self.clock() - job["started"] > HAND_OVER_S):
                    self.refused(job, f"could not hand it over: {why}")

    def acks(self, name: str) -> list[list]:
        with self.lock:
            return [[j["id"], j["news"]] for j in self._on(name) if j["sent"] and j["delivered"]]

    # -- jobs on other machines: their side (host.py) ---------------------------------

    def vet(self, you: str, cwd: str, agent: str | None, role: str, spec: dict, model: str | None, effort: str | None,
            isolate: bool) -> dict:
        """Can this machine (the requester calls it `you`) take such a job? Says who would, and where."""
        name = _agent(agent or self._default(f"on {you}"))
        self._worker({"agent": name})
        if name in self.cfg["agents"] and not workers.installed(self.cfg, name):
            here = workers.available(self.cfg)
            raise JobError(f"{name}{'' if agent else ', the default there,'} is not installed on {you}; "
                           + (f"name one with `agent`: {', '.join(here)}" if here else "it has none of the agents orchmcp knows"))
        who = self._who(name, role, model, effort, spec)
        full = os.path.expanduser(cwd)
        if not os.path.isabs(full) or not os.path.isdir(full):
            raise JobError(f"{you} has no folder {cwd}; give `cwd`, a folder on {you} (absolute, or from ~)")
        if isolate and not context.git_root(full):
            raise JobError(f"isolate needs a git repository; {cwd} on {you} is not in one")
        return {"cwd": os.path.abspath(full), "who": who}

    def accept(self, id: str, uid: str, who: dict, given: dict, **rest) -> dict:
        with self.lock:
            old = self.jobs.get(id)
            if old and old["uid"] == uid:
                return old  # we have it already; only our answer got lost
            if old and (old["status"] in RUNNING or old["status"] == "question"):
                raise JobError(f"an earlier {id} of this session is still running there")
            if old:
                self._close_pane(old)
            return self._new(id, uid, who, rest["task"], rest["notes"], rest["files"], rest["cwd"], rest["isolate"], rest["name"], given=given,
                             full_tools=bool(rest.get("full_tools")))

    def collected(self, acks: list) -> None:
        with self.lock:
            for jid, news in acks:
                job = self.jobs.get(jid)
                if job and not job["delivered"] and job["news"] == news and self._reportable(job):
                    job["delivered"] = True
                    self._save()

    # -- internals ------------------------------------------------------------------

    def _advance(self, job: dict) -> bool:
        """Start a queued job when its dependencies are done and a pane slot is free."""
        for d in job["after"]:
            if d in self._reusing:
                return False
            dep = self.jobs[d]
            ended = dep.get("ended_as") or dep["status"] if dep["status"] == "closed" else dep["status"]
            if ended in RESTING or (dep["status"] == "closed" and not dep["result"]):
                job.update(status="failed", error=f"dependency {d} {ended}", finished=self.clock())
                return True
            if dep["status"] not in ("done", "closed"):
                return False
        if job["machine"]:
            job.update(status="starting", started=self.clock())
            self._kick(job["machine"])
            return True
        if self._live_count() >= int(self.cfg["worker"]["max_live"]) and not self._evict():
            return False
        try:
            self._start(job)
        except Exception as e:
            if not job.get("pane"):
                try:
                    self._worker(job).closed(job, False)  # a settings file next to the brief may be left behind
                except Exception:
                    pass  # the first error is the one that counts
            job.update(status="failed", error=f"start: {e if str(e) else type(e).__name__}", finished=self.clock())
        return True

    def _start(self, job: dict, brief: Path | None = None) -> None:
        brief = brief or self._write_brief(job)
        inline = brief.stat().st_size <= INLINE_BRIEF_MAX
        worker = self._worker(job)
        job.pop("given", None)
        job["brief"] = str(brief)
        command, env = worker.prepare(job)
        tab, pane = self._place(job["cwd"], {"ORCHMCP_JOB": job["id"], **env})
        try:
            self.h.label(pane, self._title(job, self.label))
        except HerdrError:
            pass  # only a label
        job.update(tab=tab, pane=pane, status="starting", started=self.clock(), brief=str(brief))
        self._save()  # first: if we are stopped here, it must not be started again
        worker.start(job, command, brief, inline)

    def _is_long(self, job: dict) -> bool:
        """Whether its session has used up its steps, so that more work should go to a fresh one."""
        if job["machine"]:
            return False  # the other machine sees to it
        limit = self._worker(job).max_steps()
        return bool(limit) and job.get("steps", 0) >= limit

    def _fresh(self, job: dict, *more: str) -> None:
        """Go on with a job in a new session, in the same folder: it gets the job's brief and `more`, not the old session."""
        part = job.get("part", 1) + 1
        first = Path(job["brief"]).with_name(f"{job['id']}.md")
        where = f"on branch {job['branch']} and in its working tree" if job["branch"] else "in the working tree"
        try:
            start = first.read_text().rstrip()
        except OSError:  # cleaned up by hand
            start = f"[{workers.marker(job)}]\n\n## Task\n{job['task']}\n\n{job['context']}".rstrip()
        first.parent.mkdir(parents=True, exist_ok=True)
        text = [start, "", f"## Session {part}",
                f"Earlier sessions worked on this. What they changed is {where}; look at it with git where you need to. "
                "Don't redo or recheck what is reported as done. Your final report covers the whole job.", "", *more]
        brief = first.with_name(f"{job['id']}-s{part}.md")
        brief.write_text("\n".join(text) + "\n")
        self._close_pane(job)
        job.update(part=part, sid=str(uuid.uuid4()), session=None, record=None, socket=None, pane=None, tab=None, target=1, steps=0,
                   nudged=0, delivered=False, cancel_requested=False, question=None, finished=None, missing_since=None,
                   blocked_since=None, start_from=None, error=None)
        try:
            self._start(job, brief)
        except Exception as e:
            job.update(status="failed", error=f"start of session {part}: {e if str(e) else type(e).__name__}", finished=self.clock())

    def _default(self, where: str) -> str:
        """Who takes a job that names no agent: the user's choice, or the only one there is."""
        here = workers.available(self.cfg)
        if self.cfg["worker"]["agent"] or len(here) == 1:
            return self.cfg["worker"]["agent"] or here[0]
        raise JobError(f"name the agent with `agent`; installed {where}: {', '.join(here)}" if here else
                       f"none of the agents orchmcp knows was found {where}")

    def _role(self, role: str | None) -> dict:
        role = (role or "worker").strip().lower()
        if role not in self.cfg["roles"]:
            raise JobError(f"unknown role {role!r}; known: {', '.join(self.cfg['roles'])}")
        return self.cfg["roles"][role]

    def _who(self, agent: str | None, role: str | None, model: str | None, effort: str | None, r: dict | None = None) -> dict:
        """Which agent takes the job, in what role, on what model: the call, then the role, then the agent's settings."""
        r = self._role(role) if r is None else r  # a requester on another machine brings its own role
        role = (role or "worker").strip().lower()
        name = _agent(agent or r.get("agent") or self._default("here"))
        worker = self._worker({"agent": name})
        if not agent and name not in (here := workers.available(self.cfg)) and here:
            raise JobError(f"{name}, the default for this, is not installed here; name one with `agent`: {', '.join(here)}"
                           " (the user can set another default in ~/.config/orchmcp/config.toml: [worker] agent)")
        own = not agent or name == _agent(r.get("agent"))  # a role's model is for its agent
        out = {"agent": name, "role": role, "read_only": bool(r.get("read_only"))}
        for what, given in (("model", model), ("effort", effort)):
            mine, set_ = r.get(what) if own else "", worker.spec.get(what)
            if what == "effort":
                if isinstance(set_, dict):  # one for each model
                    set_ = set_.get(out["model"])
                if model and model != r.get("model") and set_:
                    mine = ""  # the role's is for the role's model
            v = given or mine or set_ or ""
            if v and str(v).startswith("-"):
                raise JobError(f"{what} must not start with '-': {v!r} would be read as an option")
            if v and not worker.supports(what):
                raise JobError(f"orchmcp can't set the {what} for {name}; set it in {name} itself, or in args under [agents.{name}]")
            names = worker.models() if v and what == "model" else None
            if names is not None and v not in names:
                raise JobError(f"for {name}, `model` is a dsh-tui profile, and there is none named {v!r}; there is: {', '.join(names) or 'none'}")
            out[what] = str(v)
        return out

    def _worker(self, job: dict) -> workers.Worker:
        name = job.get("agent") or "dsh"
        if job.get("reports"):  # started by an older version: its worker follows a report file, not a session record
            if name not in self._report_workers:
                w = workers.make(self.h, name, {**self.cfg["agents"].get(name, {}), "record": False}, self.clock)
                if w is None:
                    raise JobError(f"unknown agent {name!r}; known: {', '.join(dict.fromkeys([*self.cfg['agents'], *workers.HERDR_KINDS]))}")
                self._report_workers[name] = w
            return self._report_workers[name]
        if name not in self._workers:
            spec = self.cfg["agents"].get(name, {})
            w = Dsh(self, spec) if (spec.get("kind") or name) == "dsh" else workers.make(self.h, name, spec, self.clock)
            if w is None:
                raise JobError(f"unknown agent {name!r}; known: {', '.join(dict.fromkeys([*self.cfg['agents'], *workers.HERDR_KINDS]))}")
            self._workers[name] = w
        return self._workers[name]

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
        if st in RUNNING:
            state = worker.state(job, state)  # some agents show a prompt herdr does not call blocked
        if worker.watch_blocked:
            if state == "blocked" and st != "blocked":
                job["blocked_since"] = job.get("blocked_since") or now
                if now - job["blocked_since"] < BLOCKED_AFTER_S:
                    return False
                job.update(status="blocked", was=st, was_delivered=job["delivered"], delivered=False, screen=self._excerpt(job))
                return True
            if state == "blocked":
                return False
            job["blocked_since"] = None
            if st == "blocked":  # answered, or the pane is gone
                self._unblock(job)
                return True
        if st == "starting":
            try:
                rec = worker.find(job, state)
            except workers.StartFailed as e:
                job.update(status="failed", finished=now, error=f"{e}; screen:\n" + self._excerpt(job))
                return True
            if rec:
                job.update(status="working", **rec)
                for label in (self.label, f"{self.label}-{self.tag}"):
                    try:
                        self.h.rename(job["pane"], f"{label}-{job['id']}")
                        if label != self.label:  # another requester in the same folder has the plain name
                            self.h.label(job["pane"], self._title(job, label))
                        break
                    except HerdrError:
                        continue
                return True
            if now - (job.get("start_from") or job["started"]) > float(self.cfg["worker"]["start_timeout_s"]):
                job.update(status="failed", finished=now,
                           error="worker session did not start; screen:\n" + self._excerpt(job))
                return True
            return False

        # A pane that is gone, or a worker that left it, ends the job.
        if job["pane"] not in agents:
            job["missing_since"] = job["missing_since"] or now
            if now - job["missing_since"] < 6:
                return False
            if self.h.pane(job["pane"]) is None:
                job.update(status="closed" if st == "done" else "failed", finished=job["finished"] or now, unseen=st == "done",
                           error=job["error"] if st == "done" else "worker pane was closed")
                self._worker_closed(job)
            elif st != "done":
                job.update(status="failed", finished=now, error="worker exited; screen:\n" + self._excerpt(job))
                self._worker_closed(job)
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
        job["steps"] = sum(t.steps for t in ts.values())
        if st == "working":
            ended = [t for n, t in ts.items() if n >= job["target"] and t.ended]
            if ended:
                t = max(ended, key=lambda t: t.n)
                fine = t.reason in ("completed", "answered")
                if not fine and state == "working" and worker.watch_blocked:
                    return False  # e.g. retrying after an error
                if t.reason == "no report":
                    job.update(status="failed", finished=now, error="went idle without writing its report; screen:\n" + self._excerpt(job))
                    return True
                question = None if worker.native_questions else workers.question_in(t.final)
                gave_up = workers.gave_up(_clean_final(t.final))
                turns = [ts[n] for n in range(job["target"], t.n + 1) if n in ts]
                files = dict.fromkeys(f for turn in turns for f in turn.files)
                result = {"turn": t.n, "final": _clean_final(t.final), "reason": "completed" if fine else t.reason,
                          "model": t.model, "files": [_rel(f, job["cwd"]) for f in files],
                          "tool_calls": sum(turn.tool_calls for turn in turns), "seconds": round(now - (job["started"] or now))}
                in_tok = sum(turn.input_tokens for turn in turns)
                cached_tok = sum(turn.cached_tokens for turn in turns)
                out_tok = sum(turn.output_tokens for turn in turns)
                if in_tok + out_tok > 0:
                    result["tokens"] = {"input": in_tok, "cached": cached_tok, "output": out_tok, "total": in_tok + out_tok}
                result = _add_up(job.get("earlier"), result)
                if fine and workers.hands_over(result["final"]) and worker.max_steps() and not job["cancel_requested"]:
                    if job.get("parts", 1) < int(self.cfg["worker"]["max_sessions"]):
                        job.update(earlier=result, parts=job.get("parts", 1) + 1)
                        self._fresh(job, "## Handover from the session before", result["final"])
                        return True
                    gave_up = True  # it goes round in circles, or is far too big for one job
                    result["reason"] = f"unfinished after {job['parts']} sessions"
                cancelled = job["cancel_requested"] and not fine
                job.update(
                    status="cancelled" if cancelled else "question" if question else "done" if fine and not gave_up else "failed",
                    question={"turn": t.n, "questions": [{"question": question}]} if question else None,
                    finished=now, delivered=False, cancel_requested=False, result=result,
                )
                return True
            limit = worker.max_steps()
            if limit and state == "working" and not job["cancel_requested"] and job["steps"] >= limit * (job.get("nudged", 0) + 1):
                job["nudged"] = job["steps"] // limit  # first: if typing fails, it is told at the next limit, not every second
                worker.type(job, workers.HAND_OVER)
                self._save()
            return False
        return self._resumed(job, ts)

    def _resumed(self, job: dict, ts: dict) -> bool:
        """The user may have continued a finished worker by hand; follow the new turn."""
        last = (job["result"] or {}).get("turn") or 0
        if not ts or max(ts) <= last or ts[max(ts)].ended:
            return False
        job.update(status="working", target=max(ts), delivered=False, started=self.clock(), finished=None, question=None)
        return True

    def resolve_agy_pane(self, agents: dict | None = None) -> bool:
        if self.parent.agent != "agy" or self.parent.pane or self.parent.name:
            return False
        if agents is None:
            try:
                agents = self.h.agents()
            except (HerdrError, OSError):
                return False
        panes = [a for a in agents.values() if a.get("agent") == "agy"]
        match = None
        if sid := self.parent.session_id:
            match = next((a for a in panes if a.get("agent_session") == sid), None)
        if not match:
            cwd = os.path.realpath(os.path.expanduser(self.parent.cwd))
            match = next((a for a in panes if any(
                os.path.realpath(os.path.expanduser(path)) == cwd
                for path in (a.get("cwd"), a.get("foreground_cwd")) if path)), None)
        if not match and len(panes) == 1:
            match = panes[0]
        if not match:
            return False
        self.parent.pane = match["pane_id"]
        self.parent.workspace = match.get("workspace_id") or self.parent.workspace
        return True

    def _maybe_wake(self, agents: dict) -> None:
        if self.parent.agent == "agy" and not self.parent.pane:
            self.resolve_agy_pane(agents)
        if not self.cfg["wake"]["enabled"] or not self.parent.pane:
            self.wake_due = None
            return
        # A `wait` in the background for one job must not keep the others' reports from the requester.
        pending = [j for j in self.jobs.values() if self._reportable(j) and not any(j["id"] in w for w in self._awaited)]
        if not pending:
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
        if self.parent.agent == "agy":  # agy can sit on a permission prompt herdr calls idle; typing there answers it
            try:
                if not prompt.ready(self.h.read(self.parent.pane)):
                    return  # try again next tick
            except (HerdrError, OSError):
                return
        running = sum(1 for j in self.jobs.values() if j["status"] in RUNNING)
        parts = [f"{j['id']} " + ({"question": "has a question", "blocked": "is stopped at a prompt for the user", "closed": "done"}.get(j["status"], j["status"]))
                 + (f" on {j['machine']}" if j["machine"] else "") for j in pending]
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
        return (job["status"] in REPORTABLE or job["unseen"]) and not job["delivered"] and job["id"] not in self._reusing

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
        return sum(1 for j in self.jobs.values() if j["status"] in LIVE and j["pane"] and not j["machine"])

    def wakes(self) -> bool:
        """Whether results reach the requester by themselves once it ends its turn."""
        return bool(self.cfg["wake"]["enabled"] and self.parent.pane)

    def _stuck(self) -> bool:
        """Nothing runs and what is queued can't start, before the requester collects a report or answers a worker."""
        jobs = self.jobs.values()
        queued = [j for j in jobs if j["status"] == "queued"]
        if not queued or any(j["status"] in ("starting", "working") for j in jobs):
            return False
        full = sum(1 for j in jobs if j["status"] in LIVE and j["pane"] and not j["machine"]
                   and not (j["status"] in FINISHED and j["delivered"])) >= int(self.cfg["worker"]["max_live"])
        waits = [any(self.jobs[d]["status"] in ("queued", "blocked", "question") for d in j["after"]) for j in queued]
        return all(w or full and not j["machine"] for j, w in zip(queued, waits))

    def _settled(self, jid: str) -> bool:
        """Whether a finished worker's pane can go: not if the user has already sent it on. herdr's state may lag a little."""
        job = self.jobs[jid]
        for i in range(5):
            if job["machine"] or (self.h.agents().get(job["pane"]) or {}).get("agent_status") != "working":
                return True
            if i < 4:
                time.sleep(0.5)
        return False

    def _evict(self) -> bool:
        """Close the oldest collected, finished worker to free a pane slot."""
        idle = [j for j in self.jobs.values()
                if j["status"] in FINISHED and j["delivered"] and j["pane"] and not j["machine"]]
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
                j is not job and j["cwd"] == job["cwd"] and j["status"] in LIVE and not j["machine"] for j in self.jobs.values()))

    @staticmethod
    def _title(job: dict, label: str) -> str:
        return f"{label} {job['id']}" + (f" · {job['name']}" if job["name"] else "")

    def _beside(self, cwd: str, env: dict, per_tab: int) -> tuple[str, str] | None:
        """A pane in the requester's own tab, where it can see its workers; None if there is no room."""
        try:
            tab = (self.h.pane(self.parent.pane) or {}).get("tab_id")
            sizes = self.h.layout(self.parent.pane) if tab else {}
            mine = [j["pane"] for j in self.jobs.values() if j["status"] in LIVE and j["pane"] in sizes and not j["machine"]]
            if self.parent.pane not in sizes or len(mine) >= per_tab:
                return None
            # The requester gives up space once; after that its workers share theirs.
            split = max(mine or [self.parent.pane], key=lambda p: sizes[p][0] * sizes[p][1])
            width, height = sizes[split]
            if width >= 2 * MIN_PANE[0]:
                return tab, self.h.split(split, "right", cwd, env)
            if height >= 2 * MIN_PANE[1]:
                return tab, self.h.split(split, "down", cwd, env)
        except (HerdrError, OSError, KeyError):
            pass
        return None

    def _place(self, cwd: str, env: dict) -> tuple[str, str]:
        """In the requester's tab, if there is room. Else up to per_tab workers in a tab of their own, then another."""
        if self.parent.agent == "agy" and not self.parent.workspace:
            self.resolve_agy_pane()
        per_tab = max(1, int(self.cfg["worker"]["per_tab"]))
        if self.cfg["worker"].get("place", "here") == "here" and self.parent.pane and (got := self._beside(cwd, env, per_tab)):
            return got
        try:
            home = (self.h.pane(self.parent.pane) or {}).get("tab_id") if self.parent.pane else None
        except HerdrError:
            home = None
        by_tab: dict[str, list[dict]] = {}
        for j in sorted(self.jobs.values(), key=lambda j: int(j["id"][1:])):
            if j["status"] in LIVE and j["pane"] and j["tab"] and j["tab"] != home and not j["machine"]:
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
        label = f"{self.label} workers" + (f" {len(by_tab) + 1}" if by_tab else "")
        return self.h.tab_create(self.parent.workspace, cwd, label, env)

    def _excerpt(self, job: dict) -> str:
        try:
            return prompt.excerpt(self.h.read(job["pane"], "visible"))
        except (HerdrError, OSError):
            return "(unreadable)"

    def _worker_closed(self, job: dict) -> bool:
        """Let a worker clean up after its pane is gone, as _close_pane does; whether it worked."""
        try:
            self._worker(job).closed(job, last=not any(
                j is not job and j["cwd"] == job["cwd"] and j["status"] in LIVE and not j["machine"] for j in self.jobs.values()))
            return True
        except Exception:
            return False

    def _brief_diff(self, job: dict, ref: str) -> list[str]:
        where = job["machine"]
        cwd = self.parent.cwd if where else job["cwd"]
        label = f"Uncommitted changes on {hostname()} (`git diff {ref}`)." if where else f"`git diff {ref}`"
        return ["## Diff", label, "```diff", context.diff(cwd, ref, int(self.cfg["context"]["diff_chars"])), "```"]

    def _delta_brief(self, target: dict, task: str, context_notes: str, files: list[str] | None,
                     diff: str | None) -> str:
        out = ["## Task", task.strip()]
        if notes := (context_notes or "").strip():
            out += ["", "## Context", notes]
        if files:
            out += ["", "## Files", *(f"- {f}" for f in files)]
        if diff:
            out += ["", *self._brief_diff(target, diff)]
        out += ["", workers.REPORT]
        return "\n".join(out)

    def _given(self, job: dict) -> dict:
        """The parts of a brief that only the requester's own machine can write."""
        c, where = self.cfg["context"], job["machine"]
        after = []
        for d in job["after"]:
            dep = self.jobs[d]
            res = dep["result"] or {}
            final = res.get("final") or "(no final message)"
            path = None
            if dep["machine"] == where and not where:  # the details are a file away
                final, path = self._report(dep, final)
            cap = int(c["dependency_chars"])
            if 0 < cap < len(final):
                final = final[:cap] + f"\n[… cut at {cap} chars]"
            final += f"\nDetails: {path}" if path else ""
            after += [f"### {d}: {dep['task'].splitlines()[0][:120]}",
                      *([f"It ran on {dep['machine'] or hostname()}, another machine than yours, so its files may not be here."]
                        if dep["machine"] != where else []),
                      *([f"Its work is on branch {dep['branch']}, in {dep['cwd']}"] if dep["branch"] else []),
                      f"Changed files: {', '.join(res.get('files') or []) or 'none recorded'}", final]
        diff = self._brief_diff(job, job["diff"]) if job["diff"] else []
        talk = context.conversation_digest(job.get("asker") or self.parent.session_id, int(c["conversation_chars"])) if job["share_conversation"] else ""
        return {"role": self.cfg["roles"][job["role"]].get("instructions"), "after": after, "diff": diff, "talk": talk}

    def _write_brief(self, job: dict) -> Path:
        worker, given = self._worker(job), job.get("given") or self._given(job)
        role, on, branch = given["role"], self.parent.machine, job["branch"]
        out = [f"[{workers.marker(job)}]", "", "## Task", job["task"]]
        if job["context"].strip():
            out += ["", "## Context", job["context"].strip()]
        if job["files"]:
            out += ["", "## Files", *context.describe_files(job["cwd"], job["files"])]
        if given["after"]:
            out += ["", "## Prior results", *given["after"]]
        if branch or on:
            out += ["", "## Workspace"]
            if branch:
                out.append("In a separate git worktree.")
            if on:
                out.append(f"Requester on {on} in {self.parent.cwd}. Their copy may differ.")
        if role:
            out += ["", "## Role", role.strip()]
        out += ["", "## Rules",
                f"- cwd: {job['cwd']}. Edit only what the task needs. Other workers may run in parallel.",
                f"- Commit on {branch}. Don't push/switch." if branch else "- Don't commit/push/switch branches.",
                "- " + worker.ask, "- " + workers.GIVE_UP]
        if self.cfg["worker"].get("lean", True):
            out.append("- Read only listed/needed files (targeted ranges/grep). Run only targeted checks.")
            out.append("- " + workers.REPORT)
        out += worker.report_note(job)
        if given["diff"]:
            out += ["", *given["diff"]]
        if given["talk"]:
            out += ["", "## Recent conversation (background only)", given["talk"]]
        self.brief_dir.mkdir(parents=True, exist_ok=True)
        path = self.brief_dir / f"{job['id']}.md"
        path.write_text("\n".join(out) + "\n")
        return path

    def _report(self, job: dict, final: str) -> tuple[str, str | None]:
        """What to read of a report now, and the file with its details, if it has any."""
        short, details = workers.split_report(final)
        if not details:
            return final, None
        path = self.brief_dir / f"{job['id']}-details-{job.get('part', 1)}.{(job['result'] or {}).get('turn', 1)}.md"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(details + "\n")
        except OSError:
            return final, None  # better long than lost
        return short, str(path)

    def view(self, job: dict, full: bool = False) -> dict:
        task = job["task"].splitlines()[0]
        v = {"id": job["id"], "status": job["status"], "task": task if len(task) <= 60 else task[:59] + "…",
             "agent": job.get("agent") or "dsh"}
        if job.get("role") not in (None, "worker"):
            v["role"] = job["role"]
        if job["machine"]:
            v["machine"] = job["machine"]
        if job["name"]:
            v["name"] = job["name"]
        if job["pane"]:
            v["pane"] = job["pane"]
        if job["branch"]:
            v["branch"] = job["branch"]
        if job.get("part", 1) > 1:
            v["session"] = job["part"]
        if job["after"] and job["status"] == "queued":
            v["after"] = job["after"]
        if job["error"] or job.get("trouble") or job["away"]:
            v["error"] = job["error"] or (f"no contact right now, still trying; a worker that had started goes on ({job['away']})" if job["away"]
                                          else f"can't follow it right now: {job['trouble']}")
        res = job["result"]
        if res and (job["status"] in ("done", "cancelled", "closed") or job["status"] == "failed" and not job["error"]):
            v.update(turn=res["turn"], reason=res["reason"], model=res["model"], files=res["files"],
                     tool_calls=res["tool_calls"], seconds=res["seconds"])
            if "tokens" in res:
                v["tokens"] = res["tokens"].copy()
            if full:
                cap = int(self.cfg["roles"].get(job.get("role"), {}).get("result_chars") or self.cfg["result"]["chars"])
                final, path = self._report(job, res["final"] or "(the worker ended without a final message)")
                if path:
                    v["details"] = path
                v["final"] = final[:cap] + f"\n[… cut at {cap} chars; result(handle) has the rest]" if 0 < cap < len(final) else final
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
                         "model": "", "effort": "", "record": None, "auto_close": False, "reuses": 0, **ONE_SESSION, "full_tools": False, **FAR}.items():
                job.setdefault(k, v)
        self.woken = data.get("woken", "")


def _add_up(earlier: dict | None, result: dict) -> dict:
    """The result of a task that took several sessions: the last one's report, and what all of them did."""
    if not earlier:
        return result
    out = {**result, "files": list(dict.fromkeys([*earlier["files"], *result["files"]])),
           **{k: earlier[k] + result[k] for k in ("tool_calls", "seconds")}}
    a, b = earlier.get("tokens"), result.get("tokens")
    if a or b:
        out["tokens"] = {k: (a or {}).get(k, 0) + (b or {}).get(k, 0) for k in ("input", "cached", "output", "total")}
    return out


def _agent(name: str | None) -> str:
    name = (name or "").strip().lower()
    return workers.ALIASES.get(name, name)


def _there(path: str) -> str:
    """A path of this machine as another one would have it: the home folder is elsewhere."""
    home = str(Path.home())
    return "~" + path[len(home):] if path == home or path.startswith(home + os.sep) else path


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
