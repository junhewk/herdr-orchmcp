"""Jobs: one delegated task = one dsh-tui worker session in a visible herdr pane.

A job is started with its brief as the worker's first prompt, followed through the
worker's session log (turns, final answer, questions), continued with prompts injected
into the same session, and closed when its pane is no longer needed. The requester
(Claude Code / Codex over MCP) only ever sees handles, statuses and final messages.
"""

from __future__ import annotations

import json
import os
import shlex
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from . import context, dsh, plugin
from .config import STATE_DIR, load_config
from .herdr import Herdr, HerdrError

LIVE = ("starting", "working", "question", "done", "failed", "cancelled")  # may hold a pane
RUNNING = ("queued", "starting", "working")
REPORTABLE = ("done", "failed", "cancelled", "question")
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
    """The worker side, as Manager needs it. Tests replace this with a fake."""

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
        self.wake_due: float | None = None
        self.woken: str = ""
        self._load()

    # -- requester verbs ----------------------------------------------------------

    def delegate(self, task: str, context_notes: str = "", files: list[str] | None = None,
                 after: list[str] | None = None, cwd: str | None = None, isolate: bool = False,
                 diff: str | None = None, share_conversation: bool | None = None, name: str | None = None) -> dict:
        if not (task or "").strip():
            raise JobError("task is empty")
        with self.lock:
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
                "id": jid, "name": (name or "").strip(), "task": task.strip(), "context": context_notes or "",
                "files": list(files or []), "after": after, "cwd": cwd, "branch": None,
                "diff": diff or None,
                "share_conversation": self.cfg["context"]["share_conversation"] if share_conversation is None else bool(share_conversation),
                "status": "queued", "pane": None, "tab": None, "session": None, "socket": None, "answer_socket": None,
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
                    busy = [j for j in sel if j["status"] in RUNNING]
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
            if st == "question":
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
                recorded = dsh.wait_for(lambda: dsh.question_answer(self._events(job), call),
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
            if st in ("done", "cancelled"):
                if not job["socket"]:
                    raise JobError(f"{jid} has no session to continue")
                started = max(dsh.turns(self._events(job)) or [0])
                self.adapter.inject(job["socket"], text)
                job.update(status="working", target=started + 1, delivered=False, cancel_requested=False,
                           finished=None, started=self.clock())
                self._save()
                return self.view(job)
            if st in ("working", "starting", "queued"):
                raise JobError(f"{jid} is {st}; wait for it (or cancel it) before sending a follow-up")
            raise JobError(f"{jid} is {st}; delegate a new job instead")

    def cancel(self, jid: str) -> dict:
        with self.lock:
            job = self._get(jid)
            if job["status"] == "queued":
                job.update(status="cancelled", finished=self.clock(), error="cancelled before it started")
            elif job["status"] in ("starting", "working", "question"):
                self.adapter.interrupt(job["pane"])
                job["cancel_requested"] = True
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
                j["status"] = "closed"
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
            ts = dsh.turns(self._events(job)) if job["session"] else {}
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
            active = [j for j in self.jobs.values() if j["status"] in ("starting", "working", "question", "done")]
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
                except (HerdrError, OSError, ValueError) as e:
                    job["error"] = f"refresh: {e}"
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
            if dep["status"] in ("failed", "cancelled") or (dep["status"] == "closed" and not dep["result"]):
                job.update(status="failed", error=f"dependency {d} {dep['status']}", finished=self.clock())
                return True
            if dep["status"] not in ("done", "closed"):
                return False
        if self._live_count() >= int(self.cfg["worker"]["max_live"]) and not self._evict():
            return False
        try:
            self._start(job)
        except (HerdrError, OSError, RuntimeError) as e:
            job.update(status="failed", error=f"start: {e}", finished=self.clock())
        return True

    def _start(self, job: dict) -> None:
        brief = self._write_brief(job)
        inline = brief.stat().st_size <= INLINE_BRIEF_MAX
        command, env = self._with_plugin(job, list(self.cfg["worker"]["command"]))
        tab, pane = self._place(job["cwd"], {"ORCHMCP_JOB": job["id"], **env})
        job.update(tab=tab, pane=pane, status="starting", started=self.clock(), brief=str(brief))
        self.h.run(pane, self.adapter.launch_command(command, brief, inline))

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
        if st not in ("starting", "working", "question", "done"):
            return False
        now = self.clock()
        if st == "starting":
            rec = self.adapter.find_session(job["pane"])
            if rec:
                job.update(status="working", session=rec["sessionId"], socket=rec["socketPath"])
                for name in (f"orchmcp-{job['id']}", f"orchmcp-{self.tag}-{job['id']}"):
                    try:
                        self.h.rename(job["pane"], name)
                        break
                    except HerdrError:
                        continue
                return True
            if now - job["started"] > float(self.cfg["worker"]["start_timeout_s"]):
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

        ts = dsh.turns(self._events(job))
        if not ts:
            return False
        latest = ts[max(ts)]
        if latest.question and not latest.ended:
            if st != "question" or (job["question"] or {}).get("call") != latest.question["call"]:
                job.update(status="question", question=latest.question, delivered=False)
                return True
            return False
        if st == "question":
            job.update(status="working", question=None)
            st = "working"
        if st == "working":
            ended = [t for n, t in ts.items() if n >= job["target"] and t.ended]
            if ended:
                t = max(ended, key=lambda t: t.n)
                files = []
                for n in range(job["target"], t.n + 1):
                    for f in (ts[n].files if n in ts else []):
                        if f not in files:
                            files.append(f)
                cancelled = job["cancel_requested"] and t.reason != "completed"
                job.update(
                    status="cancelled" if cancelled else "done",
                    finished=now, delivered=False, cancel_requested=False,
                    result={"turn": t.n, "final": _clean_final(t.final), "reason": t.reason, "model": t.model,
                            "files": [_rel(f, job["cwd"]) for f in files], "tool_calls": sum(ts[n].tool_calls for n in range(job["target"], t.n + 1) if n in ts),
                            "seconds": round(now - (job["started"] or now))},
                )
                return True
            return False
        # done: the user may have continued the session by hand; follow the new turn.
        last = (job["result"] or {}).get("turn") or 0
        if max(ts) > last and not latest.ended:
            job.update(status="working", target=max(ts), delivered=False, started=now, finished=None)
            return True
        return False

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
        parts = [f"{j['id']} " + ("has a question" if j["status"] == "question" else j["status"]) for j in pending]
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

    def _events(self, job: dict) -> list[dict]:
        """The job's events, through its plugin's answer socket when it has one."""
        return self.adapter.events(job["session"], job.get("answer_socket"))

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
        j["status"] = "closed"
        return True

    def _close_pane(self, job: dict) -> None:
        if job["pane"]:
            try:
                self.h.close(job["pane"])
            except HerdrError:
                pass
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
        out = [f"[orchmcp job {job['id']}: delegated to you by a {self.parent.agent} session in {self.parent.cwd}]", "",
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
                        f"Changed files: {', '.join(res.get('files') or []) or 'none recorded'}", final]
        if job["branch"]:
            out += ["", "## Workspace",
                    f"You are in a separate git worktree on branch {job['branch']}. Commit your work there when done."]
        out += ["", "## How to work and report",
                "- Do only this task. Other workers may be editing other parts of this project at the same time.",
                "- Do not commit, push, or switch branches unless the task says to."
                if not job["branch"] else "- Do not push or switch branches.",
                "- If you need a decision from the requester, ask with your ask_user_question tool; the requester answers it."
                " Approval prompts being off in this session only means tool actions are not approved interactively;"
                " it does not stop you from asking questions.",
                "- Verify your work (run tests or the code) where you can.",
                "- End with a short report as your final message: what you did, files changed, how you verified it,"
                " anything left open. Under 10 lines. Your final message is passed back to the requester word for word."]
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
        v = {"id": job["id"], "status": job["status"], "task": task if len(task) <= 60 else task[:59] + "…"}
        if job["name"]:
            v["name"] = job["name"]
        if job["pane"]:
            v["pane"] = job["pane"]
        if job["branch"]:
            v["branch"] = job["branch"]
        if job["after"] and job["status"] == "queued":
            v["after"] = job["after"]
        if job["error"]:
            v["error"] = job["error"]
        res = job["result"]
        if res and job["status"] in ("done", "cancelled", "closed"):
            v.update(turn=res["turn"], reason=res["reason"], model=res["model"], files=res["files"],
                     tool_calls=res["tool_calls"], seconds=res["seconds"])
            if full:
                cap = int(self.cfg["result"]["chars"])
                final = res["final"] or "(the worker ended without a final message)"
                v["final"] = final if len(final) <= cap else final[:cap] + f"\n[… cut at {cap} chars; result(handle) has the rest]"
        if job["status"] == "question" and job["question"]:
            v["questions"] = job["question"]["questions"]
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
        self.woken = data.get("woken", "")


def _clean_final(text: str) -> str:
    """Drop dsh's leading "⏵ doing X" status line; keep the report itself."""
    lines = (text or "").strip().splitlines()
    while lines and (lines[0].lstrip().startswith("⏵") or not lines[0].strip()):
        lines.pop(0)
    return "\n".join(lines).strip() or (text or "").strip()


def _rel(path: str, cwd: str) -> str:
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
