"""MCP server (stdio, JSON-RPC 2.0, one message per line): the requester's view of orchmcp."""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import threading
import time
import traceback
from contextlib import contextmanager

from . import __version__, context, workers
from .config import MAX_WAIT_S
from .jobs import JobError, Manager, Parent, WaitCancelled, _log
from .machines import offers

PROGRESS_S = 30  # how often a waiting call says it is alive, if the client asked for progress

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

INSTRUCTIONS = ("Do the work yourself. Call another agent when the user asks, or for a review by another model (role reviewer) once "
                "a feature is done, or a small, clear job for a local model, with its files and the check that proves it. "
                "delegate returns the report in the same call. Fix what a review finds yourself; no second review unless the "
                "fix is large. If a job comes back wrong, take it over. "
                "Only for independent jobs side by side: wait=false, isolate if they edit the same repo.")

TOOLS = [
    {
        "name": "delegate",
        "description": "Run a task in a worker pane.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string"},
                "context": {"type": "string"},
                "files": {"type": "array", "items": {"type": "string"}},
                "after": {"type": "array", "items": {"type": "string"}},
                "cwd": {"type": "string"},
                "isolate": {"type": "boolean"},
                "diff": {"type": "string"},
                "share_conversation": {"type": "boolean"},
                "name": {"type": "string"},
                "agent": {"type": "string"},
                "role": {"type": "string"},
                "model": {"type": "string", "description": "dsh profile or model."},
                "effort": {"type": "string"},
                "machine": {"type": "string"},
                "wait": {"type": "boolean", "description": "Default true. false: go on meanwhile."},
                "auto_close": {"type": "boolean"},
                "full_tools": {"type": "boolean", "description": "Claude: add MCP, plugins, skills, web, if needed."},
                "reuse": {"type": "string", "description": "'auto' or handle to reuse idle pane"},
            },
            "required": ["task"],
        },
    },
    {
        "name": "wait",
        "description": "Collect reports or questions. Calls after it in the same message may be held until it returns: put it last.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "handles": {"type": "array", "items": {"type": "string"}},
                "all": {"type": "boolean"},
                "timeout_s": {"type": "number", "default": 600, "description": f"max {MAX_WAIT_S}"},
                "close": {"type": "boolean"},
            },
        },
    },
    {
        "name": "reply",
        "description": "Answer questions or follow up.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "handle": {"type": "string"},
                "text": {"type": "string"},
                "answers": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["handle"],
        },
    },
    {
        "name": "answer_prompt",
        "description": "Pass user's explicit choice for blocked prompt. Ask user first. Never choose for them.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "handle": {"type": "string"},
                "choice": {"type": "string"},
            },
            "required": ["handle", "choice"],
        },
        "annotations": {"destructiveHint": True},
    },
    {
        "name": "status",
        "description": "List jobs.",
        "inputSchema": {"type": "object"},
    },
    {
        "name": "result",
        "description": "final: whole last message. turn: steps and messages. screen: the pane as it is now.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "handle": {"type": "string"},
                "part": {"type": "string", "enum": ["final", "turn", "screen"]},
            },
            "required": ["handle"],
        },
    },
    {
        "name": "cancel",
        "description": "Interrupt a job.",
        "inputSchema": {"type": "object", "properties": {"handle": {"type": "string"}}, "required": ["handle"]},
    },
    {
        "name": "close",
        "description": "Close panes. Defaults to collected jobs.",
        "inputSchema": {"type": "object", "properties": {"handles": {"type": "array", "items": {"type": "string"}}}},
    },
]


def tools(m: Manager) -> list[dict]:
    """Describe the configured workers and machines."""
    out = copy.deepcopy(TOOLS)
    p = out[0]["inputSchema"]["properties"]
    agents = [f"Installed: {', '.join(workers.available(m.cfg)) or 'none'}."]
    if default := m.cfg["worker"]["agent"]:
        agents.insert(0, f"Default: {default}.")
    p["agent"]["description"] = " ".join(agents)
    p["role"]["description"] = ", ".join(f"{r} ({v['agent']})" if v.get("agent") else r for r, v in m.cfg["roles"].items())
    if names := workers.dsh_profiles(m.cfg):
        p["model"]["description"] += f" Here: {', '.join(names)}."
    if others := m.machines():
        seen = m.seen_machines()
        p["machine"]["description"] = "Known: " + ", ".join(
            n + (f" ({offers(seen[n])})" if seen.get(n, {}).get("agents") else "") for n in others) + "."
    else:
        del p["machine"]
    return out


# -- formatting: short plain text, because every byte here is a requester token --------


def fmt_job(v: dict) -> str:
    head = f"{v['id']} {v['status']}"
    if v.get("reused"):
        head += " (reused)"
    meta = [" ".join(x for x in (v.get("agent"), v.get("role")) if x)] if v.get("agent") else []
    if v.get("machine"):
        meta.append(f"on {v['machine']}")
    if v.get("name"):
        meta.append(v["name"])
    if "turn" in v:
        meta.append(f"turn {v['turn']}")
        if v.get("reason") and v["reason"] != "completed":
            meta.append(v["reason"])
        meta.append(f"{v['seconds']}s, {v['tool_calls']} calls")
        if v.get("model"):
            meta.append(v["model"])
    if tokens := v.get("tokens"):
        n = tokens["total"]
        meta.append(f"{n / 1000:.1f}k tok" if n >= 1000 else f"{n} tok")
    if v.get("session"):
        meta.append(f"session {v['session']}")
    if v.get("after"):
        meta.append("after " + ",".join(v["after"]))
    if v.get("branch"):
        meta.append(f"branch {v['branch']}")
    lines = [head + (f" ({', '.join(meta)})" if meta else "") + f": {v['task']}"]
    if v.get("files"):
        lines.append("files: " + ", ".join(v["files"]))
    if v.get("error"):
        lines.append("error: " + v["error"])
    if v.get("questions"):
        for i, q in enumerate(v["questions"], 1):
            lines.append(f"Q{i}{' (multi-select)' if q.get('multi_select') else ''}: {q.get('question', '')}")
            for k, o in enumerate(q.get("options") or [], 1):
                d = f" - {o['description']}" if o.get("description") else ""
                lines.append(f"  {k}. {o.get('label', '')}{d}")
        lines.append("Use reply with a label, number, or text.")
    if v.get("screen"):
        pane = v.get("pane")
        if v.get("machine"):
            pane = f"{pane} on {v['machine']}"
        lines += [f"Pane {pane} is at a prompt only the user may answer. Show them the prompt and its options from this screen, "
                  "then pass on their choice with answer_prompt:", v["screen"]]
    if "final" in v:
        lines += ["--- final message ---", v["final"]]
    if v.get("details"):
        lines.append(f"details (search it, don't read it whole): {v['details']}")
    if "recorded_answer" in v:
        lines.append("recorded answer: " + json.dumps(v["recorded_answer"], ensure_ascii=False))
    return "\n".join(lines)


def _fmt_wait(r: dict) -> str:
    if not r["ready"] and not r["pending"]:
        return "No open jobs."
    out = [fmt_job(v) for v in r["ready"]]
    if any(v["status"] == "done" and v.get("role") == "reviewer" for v in r["ready"]):
        out.append(REVIEWED)
    if r["pending"]:
        pending = [f"{v['id']} {v['status']}" + (f" ({v['error']})" if v.get("error") else "") for v in r["pending"]]
        out.append("still open: " + ", ".join(pending))
    return "\n\n".join(out)


REVIEWED = ("next: check each finding and fix what really breaks yourself. Tell the user what you leave. "
            "No second review, unless the fix is large.")


def _timeout(a: dict) -> float:
    t = a.get("timeout_s")
    return min(600.0 if t is None else float(t), MAX_WAIT_S)  # 0 means: only look


def _next(m: Manager) -> str:
    """What the requester should do now. Said here, where it decides."""
    return "next: go on with your own work. " + ("With none left, end your turn; you are woken with results. Don't poll."
                                                if m.wakes() else "With none left, wait without handles: it returns with the first result.")


def call_tool(m: Manager, name: str, a: dict, cancelled: threading.Event | None = None) -> str:
    if name == "delegate":
        wait = a.get("wait") is None or bool(a["wait"])
        t = _timeout({"timeout_s": MAX_WAIT_S, **a}) if wait else None
        auto_close = wait if a.get("auto_close") is None else bool(a["auto_close"])
        v = m.delegate(a.get("task", ""), a.get("context", ""), a.get("files"), a.get("after"), a.get("cwd"),
                       bool(a.get("isolate")), a.get("diff"), a.get("share_conversation"), a.get("name"),
                       a.get("agent"), a.get("role"), a.get("model"), a.get("effort"), a.get("machine"),
                       auto_close=auto_close, reuse=a.get("reuse"), full_tools=bool(a.get("full_tools")))
        if t is not None:
            r = m.wait([v["id"]], all_=True, timeout_s=t, close=auto_close, cancelled=cancelled)
            return _fmt_wait(r) + (f"\n{_next(m)}" if r["pending"] else "")
        return f"{fmt_job(v)}\n{_next(m)}"
    if name == "wait":
        r = m.wait(a.get("handles"), bool(a.get("all")), _timeout(a), close=bool(a.get("close")), cancelled=cancelled)
        return _fmt_wait(r) + (f"\n{_next(m)}" if r["pending"] else "")
    if name == "reply":
        return f"{fmt_job(m.reply(a['handle'], a.get('text', ''), a.get('answers')))}\n{_next(m)}"
    if name == "answer_prompt":
        v = m.answer_prompt(a["handle"], a["choice"])
        return fmt_job(v) + f"\nchosen in its prompt: {v['prompt_answer']}. Call wait."
    if name == "status":
        jobs = m.status()
        if not jobs:
            return "No jobs."
        closed = [v["id"] for v in jobs if v["status"] == "closed"]
        out = [fmt_job({k: x for k, x in v.items() if k != "files"}) for v in jobs if v["status"] != "closed"]
        return "\n".join(out + ([f"closed: {', '.join(closed)}"] if closed else []))
    if name == "result":
        r = m.result(a["handle"], a.get("part") or "final")
        if "screen" in r:
            return r["screen"]
        if "steps" in r:
            return (f"{r['id']} turn {r['turn']}\nsteps:\n" + "\n".join("- " + s for s in r["steps"])
                    + "\nmessages:\n" + "\n---\n".join(r["messages"]))
        return r["final"]
    if name == "cancel":
        return fmt_job(m.cancel(a["handle"]))
    if name == "close":
        r = m.close(a.get("handles"))
        return "\n".join(["closed: " + (", ".join(r["closed"]) or "nothing"), *(f"remote close pending: {x}" for x in r["later"])])
    raise JobError(f"unknown tool {name}")


# -- transport --------------------------------------------------------------------


class Server:
    def __init__(self, manager: Manager, inp=None, out=None, inside_worker: bool = False):
        self.m = manager
        self.inside_worker = inside_worker  # a worker must not start workers of its own
        self.is_agy = False  # set in initialize; agy caches this server's files in one shared folder, so an
        # agy worker must list the same tools/instructions as a main agent or it overwrites theirs (calls stay refused)
        self._agy_primary_sid: str | None = None
        self._agy_managers: dict[str, Manager] = {}
        self._manager_lock = threading.Lock()
        self._serving: threading.Event | None = None
        self.inp = inp or sys.stdin
        self.out = out or sys.stdout
        self.out_lock = threading.Lock()
        self._calls: dict[str | int, threading.Event] = {}  # calls now running; set = the client cancelled it

    def send(self, msg: dict) -> None:
        with self.out_lock:
            self.out.write(json.dumps(msg, ensure_ascii=False, separators=(",", ":")) + "\n")
            self.out.flush()

    def reply(self, mid, result=None, error=None) -> None:
        msg = {"jsonrpc": "2.0", "id": mid}
        if error:
            msg["error"] = error
        else:
            msg["result"] = result
        self.send(msg)

    def handle(self, msg: dict) -> None:
        method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method is None:
            return  # a response to something we never asked
        if method == "initialize":
            want = params.get("protocolVersion")
            info = params.get("clientInfo")
            name = str(info.get("name") or "").lower() if isinstance(info, dict) else ""
            self.is_agy = name == "antigravity-client"
            if "codex" in name:
                self.m.parent.agent = "Codex"
            elif self.is_agy:
                self.m.parent.agent = "agy"
            self.reply(mid, {
                "protocolVersion": want if want in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "orchmcp", "version": __version__},
                "instructions": "Not available inside an orchmcp worker." if self.inside_worker and not self.is_agy else INSTRUCTIONS,
            })
        elif method == "tools/list":
            self.reply(mid, {"tools": [] if self.inside_worker and not self.is_agy else tools(self.m)})
        elif method == "tools/call" and self.inside_worker:
            self.reply(mid, {"content": [{"type": "text", "text": "orchmcp is off inside its own workers; do the work yourself"}], "isError": True})
        elif method == "tools/call":
            if isinstance(mid, (str, int)):  # before the thread starts, so a cancellation right behind it is not missed
                self._calls[mid] = threading.Event()
            threading.Thread(target=self._call, args=(mid, params), daemon=True).start()
        elif method == "notifications/cancelled":
            rid = params.get("requestId")
            if isinstance(rid, (str, int)) and (call := self._calls.get(rid)):
                call.set()
        elif method == "ping":
            self.reply(mid, {})
        elif mid is not None and not method.startswith("notifications/"):
            self.reply(mid, error={"code": -32601, "message": f"method not found: {method}"})

    def _agy_manager(self, sid: str, args: dict) -> Manager:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", sid):
            raise JobError("invalid agy conversation id")
        if self.m.parent.pane:
            self.m.parent.session_id = sid
            return self.m
        with self._manager_lock:
            if mgr := self._agy_managers.get(sid):
                return mgr
            cwd = args.get("cwd") or context.agy_workspace_cwd(sid) or self.m.parent.cwd
            mgr = Manager(herdr=self.m.h, adapter=self.m.adapter, cfg=self.m.cfg,
                          parent=Parent(None, None, sid, cwd, "agy"), state_dir=self.m.state_dir, clock=self.m.clock)
            mgr.resolve_agy_pane()
            self._agy_managers[sid] = mgr
            if self._serving and not self.inside_worker:
                self._start_monitor(mgr, self._serving)
            return mgr

    @contextmanager
    def _progress(self, params: dict, cancelled: threading.Event | None):
        """Report progress while a call waits, so the client does not take the silence for a dead server."""
        meta, args = params.get("_meta"), params.get("arguments") or {}
        token = meta.get("progressToken") if isinstance(meta, dict) else None
        waits = params.get("name") == "wait" or params.get("name") == "delegate" and args.get("wait") is not False
        if not waits or not isinstance(token, (str, int)):
            yield
            return
        done, start = threading.Event(), time.monotonic()

        def tick():
            while not done.wait(PROGRESS_S) and not (cancelled and cancelled.is_set()):
                self.send({"jsonrpc": "2.0", "method": "notifications/progress",
                           "params": {"progressToken": token, "progress": round(time.monotonic() - start, 3)}})

        t = threading.Thread(target=tick, daemon=True)
        t.start()
        try:
            yield
        finally:
            done.set()
            t.join()  # no progress may follow the answer

    def _call(self, mid, params: dict) -> None:
        name, args = params.get("name", ""), params.get("arguments") or {}
        meta = params.get("_meta")
        mgr, sid = self.m, None
        cancelled = self._calls.get(mid)
        if isinstance(meta, dict):
            if self.is_agy:
                keys = ("antigravity.google/root_conversation_id", "antigravity.google/conversation_id")
            else:
                keys = ("threadId",) if self.m.parent.agent == "Codex" else ()
            sid = next((v for key in keys if isinstance(v := meta.get(key), str) and v), None)
        try:
            if sid and self.is_agy:
                mgr = self._agy_manager(sid, args)
            elif sid:
                mgr.parent.session_id = sid  # for Codex, the state path and brief dir stay as constructed
            mgr.caller.session = sid
            with self._progress(params, cancelled):
                text = call_tool(mgr, name, args, cancelled)
            self.reply(mid, {"content": [{"type": "text", "text": text}], "isError": False})
        except WaitCancelled:
            pass  # a cancelled request gets no answer
        except (JobError, KeyError, TypeError, ValueError, RuntimeError, OSError) as e:
            msg = f"missing argument {e}" if isinstance(e, KeyError) else str(e)
            self.reply(mid, {"content": [{"type": "text", "text": msg}], "isError": True})
        except Exception as e:
            _log(f"{name}: {traceback.format_exc()}")
            self.reply(mid, {"content": [{"type": "text", "text": f"orchmcp error: {type(e).__name__}: {e}"}], "isError": True})
        finally:
            mgr.caller.session = None
            self._calls.pop(mid, None)

    def _start_monitor(self, mgr: Manager, stop: threading.Event) -> None:
        threading.Thread(target=mgr.run_monitor, args=(stop,), daemon=True).start()

    def serve(self) -> None:
        stop = threading.Event()
        try:
            with self._manager_lock:
                self._serving = stop
                if not self.inside_worker:
                    for mgr in (self.m, *self._agy_managers.values()):
                        self._start_monitor(mgr, stop)
            for line in self.inp:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
                    continue
                if isinstance(msg, dict):
                    self.handle(msg)
        finally:
            with self._manager_lock:
                self._serving = None
                stop.set()


def main() -> None:
    m = Manager()
    _log(f"mcp start: parent={m.parent.__dict__} jobs={len(m.jobs)}")
    Server(m, inside_worker=bool(os.environ.get("ORCHMCP_JOB"))).serve()
