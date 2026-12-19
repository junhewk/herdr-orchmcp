"""The orchestration engine: Orca's Run / Task / Dispatch / Message / Gate model on top of herdr.

Everything here mutates a run dict in place. Callers hold the run lock (store.locked).
`tick` is idempotent: it can run from the herdr event hook, the board, or `orchd check --wait`.
"""

from __future__ import annotations

import re
import shlex
import shutil
import sys
import time
from pathlib import Path

from . import brief as B
from .herdr import Herdr, HerdrError
from .store import DIR, git

TASK_TERMINAL = ("completed", "failed", "cancelled")
OPEN_DISPATCH = ("queued", "sent", "active", "asked", "escalated", "stalled")
# Messages that wake the coordinator.
WAKE_TYPES = ("worker_done", "question", "escalation", "stalled", "dispatch_failed", "worker_failed", "run_complete")
LIVE_WORKER = ("starting", "idle", "busy")
NAME_RE = re.compile(r"[^a-z0-9_-]+")


class OrchdError(RuntimeError):
    pass


def now() -> float:
    return time.time()


def num(id_: str) -> int:
    m = re.search(r"(\d+)$", id_ or "")
    return int(m.group(1)) if m else 0


def slug(text: str, limit: int = 12) -> str:
    s = NAME_RE.sub("-", (text or "run").lower()).strip("-_") or "run"
    if not s[0].isalpha():
        s = "r" + s
    return s[:limit].rstrip("-_")


def cli_command() -> str:
    """How workers should invoke orchd: the bare name when it is on PATH, else an absolute path."""
    if shutil.which("orchd"):
        return "orchd"
    return shlex.quote(str(Path(sys.argv[0]).resolve()))


# -- run construction -------------------------------------------------------------


def new_run(name: str, objective: str, root: Path, workspace: str | None, coordinator_pane: str | None, wake: str) -> dict:
    return {
        "version": 1,
        "name": slug(name),
        "objective": objective,
        "root": str(root),
        "created": now(),
        "workspace": workspace,
        "coordinator": {"pane": coordinator_pane, "wake": wake, "woken_through": 0, "notified_through": 0},
        "auto": {"enabled": False, "workers": 0, "worktree": "current"},
        "counters": {"T": 0, "D": 0, "M": 0, "G": 0, "w": 0},
        "tasks": {},
        "dispatches": {},
        "workers": {},
        "messages": [],
        "gates": {},
        "complete_at": None,
        "finished": False,
    }


def next_id(run: dict, kind: str) -> str:
    run["counters"][kind] += 1
    return f"{kind}{run['counters'][kind]}"


def add_task(run: dict, title: str, spec: str, deps: list[str], pin: str | None = None) -> str:
    for d in deps:
        if d not in run["tasks"]:
            raise OrchdError(f"unknown dependency {d}")
    if pin and pin not in run["workers"]:
        raise OrchdError(f"unknown worker {pin}")
    tid = next_id(run, "T")
    run["tasks"][tid] = {
        "id": tid,
        "title": title.strip(),
        "spec": spec.strip(),
        "deps": deps,
        "pin": pin,
        "status": "pending",
        "created": now(),
        "dispatches": [],
        "failed_dispatches": 0,
        "note": None,
        "result": None,
    }
    refresh_tasks(run)
    return tid


def add_message(run: dict, type_: str, *, task=None, dispatch=None, worker=None, subject="", body="", options=None, files=None) -> str:
    mid = next_id(run, "M")
    run["messages"].append(
        {
            "id": mid,
            "ts": now(),
            "type": type_,
            "task": task,
            "dispatch": dispatch,
            "worker": worker,
            "subject": subject,
            "body": body,
            "options": options or [],
            "files": files or [],
            "read": False,
            "answered": False,
        }
    )
    return mid


def message(run: dict, mid: str) -> dict:
    for m in run["messages"]:
        if m["id"] == mid:
            return m
    raise OrchdError(f"unknown message {mid}")


def refresh_tasks(run: dict) -> None:
    open_gates = {g["task"]: g["id"] for g in run["gates"].values() if g.get("resolution") is None}
    for t in run["tasks"].values():
        if t["id"] in open_gates and t["status"] in ("pending", "ready"):
            t["status"], t["blocked_reason"] = "blocked", f"gate {open_gates[t['id']]}"
        elif t["status"] == "blocked" and str(t.get("blocked_reason", "")).startswith("gate") and t["id"] not in open_gates:
            t["status"], t["blocked_reason"] = "pending", None
        if t["status"] in ("pending", "ready"):
            deps_done = all(run["tasks"][d]["status"] == "completed" for d in t["deps"])
            t["status"] = "ready" if deps_done else "pending"


def ready_tasks(run: dict) -> list[dict]:
    return sorted((t for t in run["tasks"].values() if t["status"] == "ready"), key=lambda t: num(t["id"]))


def open_dispatch(run: dict, task: dict) -> dict | None:
    for did in reversed(task["dispatches"]):
        d = run["dispatches"][did]
        if d["status"] in OPEN_DISPATCH:
            return d
    return None


def live_workers(run: dict) -> list[dict]:
    return [w for w in run["workers"].values() if w["state"] in LIVE_WORKER]


# -- workers ----------------------------------------------------------------------


def spawn_worker(root: Path, run: dict, h: Herdr, cfg: dict, worktree: str = "current", cwd: str | None = None) -> str:
    wid = next_id(run, "w")
    name = f"{run['name']}-{wid}"[:32]
    branch = None
    if worktree == "new":
        cwd, branch = make_worktree(root, run, wid)
    cwd = cwd or str(root)
    env = {"ORCHD_RUN": str(root)}
    tab, pane = place_pane(run, h, cfg, cwd, env)
    h.run(pane, shlex.join(cfg["worker"]["command"]))
    run["workers"][wid] = {
        "id": wid,
        "name": name,
        "pane": pane,
        "tab": tab,
        "cwd": cwd,
        "branch": branch,
        "state": "starting",
        "started": now(),
        "dispatch": None,
        "used": False,
        "outbox": [],
        "status": None,
        "missing_since": None,
    }
    return wid


def place_pane(run: dict, h: Herdr, cfg: dict, cwd: str, env: dict) -> tuple[str, str]:
    """Put workers in an `orchd <run>` tab, up to per_tab panes in a 2x2 grid, then open another tab."""
    per_tab = max(1, int(cfg["worker"]["per_tab"]))
    by_tab: dict[str, list[dict]] = {}
    for w in sorted(live_workers(run), key=lambda w: num(w["id"])):
        by_tab.setdefault(w["tab"], []).append(w)
    for tab, ws in by_tab.items():
        if len(ws) >= per_tab:
            continue
        k = len(ws)
        if k == 1:
            target, direction = ws[0], "right"
        elif k == 2:
            target, direction = ws[0], "down"
        elif k == 3:
            target, direction = ws[1], "down"
        else:
            target, direction = ws[-1], "down"
        try:
            return tab, h.split(target["pane"], direction, cwd, env)
        except HerdrError:
            continue  # tab or pane closed by hand: fall through to a new tab
    label = f"orchd {run['name']}" + (f" {len(by_tab) + 1}" if by_tab else "")
    return h.tab_create(run.get("workspace"), cwd, label, env)


def make_worktree(root: Path, run: dict, wid: str) -> tuple[str, str]:
    path = root / DIR / "worktrees" / wid
    branch = f"orchd/{run['name']}/{wid}"
    if path.exists():
        return str(path), branch
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        git(root, "worktree", "add", "-b", branch, str(path), "HEAD")
    except RuntimeError:
        git(root, "worktree", "add", str(path), branch)  # branch left over from an earlier run
    return str(path), branch


def worker_ref(run: dict, ref: str) -> dict:
    """Resolve a worker by id (w1), herdr name, pane id, or dispatch id."""
    if ref in run["workers"]:
        return run["workers"][ref]
    if ref in run["dispatches"]:
        return run["workers"][run["dispatches"][ref]["worker"]]
    for w in run["workers"].values():
        if ref in (w["name"], w["pane"]):
            return w
    raise OrchdError(f"unknown worker or dispatch {ref}")


def agent_ok(a: dict | None, cfg: dict) -> bool:
    return bool(a) and a.get("agent") == cfg["worker"]["agent"]


def is_ready_for_input(a: dict | None) -> bool:
    return bool(a) and a.get("agent_status") in ("idle", "done")


# -- dispatches -------------------------------------------------------------------


def create_dispatch(run: dict, task_id: str, worker_id: str, retry_note: str | None = None) -> str:
    t = run["tasks"].get(task_id)
    if not t:
        raise OrchdError(f"unknown task {task_id}")
    if t["status"] in ("completed", "cancelled"):
        raise OrchdError(f"{task_id} is {t['status']}")
    if open_dispatch(run, t):
        raise OrchdError(f"{task_id} already has an open dispatch {open_dispatch(run, t)['id']}; stop it first")
    w = run["workers"][worker_id]
    if w["state"] not in LIVE_WORKER:
        raise OrchdError(f"worker {worker_id} is {w['state']}")
    if w.get("dispatch"):
        raise OrchdError(f"worker {worker_id} is busy with {w['dispatch']}")
    did = next_id(run, "D")
    run["dispatches"][did] = {
        "id": did,
        "task": task_id,
        "worker": worker_id,
        "status": "queued",
        "created": now(),
        "brief": None,
        "seq0": 0,
        "nudges": 0,
        "resubmits": 0,
        "seen_working": False,
        "submitted": None,
        "ended": None,
        "stop_reason": None,
        "summary": None,
    }
    t["dispatches"].append(did)
    t["status"] = "dispatched"
    if retry_note:
        t["retry_note"] = retry_note
    w["dispatch"] = did
    return did


def send_dispatch(run: dict, h: Herdr, cfg: dict, d: dict, w: dict, seq: int) -> None:
    t = run["tasks"][d["task"]]
    cli = cli_command()
    path = Path(w["cwd"]) / DIR / "dispatches" / f"{d['id']}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(B.render_brief(run, t, d, w, cli, cfg["engine"]["dep_result_chars"]))
    if cfg["worker"]["fresh_session"] and w.get("used"):
        h.submit(w["pane"], cfg["worker"]["new_session_command"])
        time.sleep(1.5)
        a = h.agents().get(w["pane"]) or {}
        seq = int(a.get("completion_seq") or seq)
    h.submit(w["pane"], B.dispatch_prompt(d, t, str(path), cli))
    d.update(status="sent", brief=str(path), seq0=seq, submitted=now(), seen_working=False)
    w["used"] = True
    w["state"] = "busy"


def settle(run: dict, d: dict, status: str, *, reason: str | None = None, summary: str | None = None) -> None:
    d["status"] = status
    d["ended"] = now()
    d["stop_reason"] = reason
    if summary:
        d["summary"] = summary
    w = run["workers"].get(d["worker"])
    if w and w.get("dispatch") == d["id"]:
        w["dispatch"] = None
        if w["state"] == "busy":
            w["state"] = "idle"


def fail_dispatch(run: dict, cfg: dict, d: dict, reason: str, detail: str = "") -> None:
    """The worker exited or never started: Orca returns the Task to ready until the breaker trips."""
    settle(run, d, "failed", reason=reason, summary=detail or reason)
    t = run["tasks"][d["task"]]
    t["failed_dispatches"] += 1
    limit = int(cfg["engine"]["max_failed_dispatches"])
    if t["failed_dispatches"] >= limit:
        t["status"] = "failed"
        t["result"] = {"outcome": "failed", "subject": f"circuit breaker: {limit} failed dispatches", "body": detail, "files": []}
    else:
        t["status"] = "pending"
    add_message(
        run, "dispatch_failed", task=t["id"], dispatch=d["id"], worker=d["worker"],
        subject=f"{d['id']} failed ({reason})" + (" — task failed (breaker)" if t["status"] == "failed" else " — task back to ready"),
        body=detail,
    )


def worker_report(run: dict, dispatch_id: str, caller_pane: str | None) -> tuple[dict, dict, dict]:
    """Validate a worker-side call: the dispatch must exist, be open, and (inside herdr) belong to the caller."""
    d = run["dispatches"].get(dispatch_id)
    if not d:
        raise OrchdError(f"unknown dispatch {dispatch_id}; use the dispatch ID from your brief")
    w = run["workers"][d["worker"]]
    if caller_pane and w["pane"] != caller_pane:
        raise OrchdError(f"dispatch {dispatch_id} belongs to worker {w['name']} ({w['pane']}), not this pane ({caller_pane})")
    if d["status"] not in OPEN_DISPATCH:
        raise OrchdError(f"dispatch {dispatch_id} is already settled ({d['status']}); stop and return to the idle prompt")
    return d, run["tasks"][d["task"]], w


def worker_done(run: dict, d: dict, t: dict, outcome: str, subject: str, body: str, files: list[str]) -> str:
    if outcome not in ("succeeded", "failed"):
        raise OrchdError("--outcome must be succeeded or failed")
    settle(run, d, outcome, summary=f"{subject}\n{body}".strip())
    t["status"] = "completed" if outcome == "succeeded" else "failed"
    t["result"] = {"outcome": outcome, "subject": subject, "body": body, "files": files, "dispatch": d["id"]}
    refresh_tasks(run)
    return add_message(run, "worker_done", task=t["id"], dispatch=d["id"], worker=d["worker"], subject=subject, body=body, files=files)


def stop_dispatch(run: dict, h: Herdr, d: dict, reason: str = "stopped by coordinator") -> None:
    w = run["workers"].get(d["worker"])
    if w and w["state"] in LIVE_WORKER and d["status"] in ("sent", "active"):
        try:
            h.keys(w["pane"], "esc")  # interrupt the current turn; the pane stays usable
        except HerdrError:
            pass
    settle(run, d, "stopped", reason=reason)
    t = run["tasks"][d["task"]]
    if t["status"] in ("dispatched", "blocked"):
        t["status"], t["blocked_reason"] = "pending", None
    refresh_tasks(run)


# -- the tick -----------------------------------------------------------------------


def tick(root: Path, run: dict, h: Herdr, cfg: dict) -> list[str]:
    """Advance the run one step. Returns a short list of things that happened (for logs and the board)."""
    events: list[str] = []
    agents = h.agents()
    _update_workers(run, h, cfg, agents, events)
    _update_dispatches(run, h, cfg, agents, events)
    refresh_tasks(run)
    _deliver_outbox(run, h, agents, events)
    if run["auto"]["enabled"]:
        _auto_assign(root, run, h, cfg, agents, events)
    _send_queued(run, h, cfg, agents, events)
    _check_complete(run, events)
    _wake(run, h, cfg, agents, events)
    return events


def _tail(h: Herdr, pane: str, lines: int = 14) -> str:
    # dsh-tui draws on the alternate screen, which never reaches host scrollback: read what is visible.
    try:
        text = h.read(pane, "visible")
    except HerdrError:
        return ""
    rows = [r.rstrip() for r in text.splitlines() if r.strip()]
    return "\n".join(rows[-lines:])


def _update_workers(run, h, cfg, agents, events):
    grace = float(cfg["engine"]["gone_grace_s"])
    for w in live_workers(run):
        a = agents.get(w["pane"])
        w["status"] = a.get("agent_status") if a else None
        if w["state"] == "starting":
            if agent_ok(a, cfg) and is_ready_for_input(a):
                try:
                    h.rename(w["pane"], w["name"])
                except HerdrError:
                    pass
                w["state"] = "busy" if w.get("dispatch") else "idle"
                w["ready_at"] = now()
                events.append(f"{w['id']} ready")
            elif now() - w["started"] > float(cfg["worker"]["ready_timeout_s"]) or h.pane(w["pane"]) is None:
                w["state"] = "gone"
                add_message(run, "worker_failed", worker=w["id"], subject=f"{w['name']} did not start", body=_tail(h, w["pane"]))
                events.append(f"{w['id']} failed to start")
            continue
        if agent_ok(a, cfg):
            w["missing_since"] = None
            _check_model(run, h, cfg, w)
            continue
        w["missing_since"] = w.get("missing_since") or now()
        if now() - w["missing_since"] > grace:
            w["state"] = "gone"
            events.append(f"{w['id']} gone")
            if not w.get("dispatch"):
                add_message(run, "worker_failed", worker=w["id"], subject=f"{w['name']} exited", body=_tail(h, w["pane"]))


def _check_model(run, h, cfg, w):
    """Warn once if the worker's screen never shows the expected model (the TUI draws after it reports idle)."""
    model = cfg["worker"].get("expect_model")
    if not model or w.get("model_checked"):
        return
    screen = _tail(h, w["pane"], 80)
    if model in screen:
        w["model_checked"] = True
    elif now() - (w.get("ready_at") or w["started"]) > 30:
        w["model_checked"] = True
        add_message(run, "warning", worker=w["id"], subject=f"{w['name']}: model {model} not shown on screen", body=_tail(h, w["pane"], 4))


def _update_dispatches(run, h, cfg, agents, events):
    cli = cli_command()
    for d in [d for d in run["dispatches"].values() if d["status"] in OPEN_DISPATCH]:
        w = run["workers"][d["worker"]]
        if w["state"] == "gone":
            fail_dispatch(run, cfg, d, "exited" if d["status"] != "queued" else "start failed", _tail(h, w["pane"]))
            events.append(f"{d['id']} failed: worker gone")
            continue
        if d["status"] == "queued":
            continue
        a = agents.get(w["pane"])
        if not agent_ok(a, cfg):
            continue
        st, seq = a.get("agent_status"), int(a.get("completion_seq") or 0)
        if st == "working":
            d["seen_working"] = True
            if d["status"] == "sent":
                d["status"] = "active"
        elif st == "blocked":
            if not d.get("blocked_msg"):
                d["blocked_msg"] = add_message(
                    run, "escalation", task=d["task"], dispatch=d["id"], worker=w["id"],
                    subject=f"{w['name']} stopped at a local prompt (focus its pane to answer, or reply)",
                    body=_tail(h, w["pane"]),
                )
                events.append(f"{d['id']} blocked at a local prompt")
        elif st in ("idle", "done"):
            d["blocked_msg"] = None
            if seq > d["seq0"]:
                d["seq0"] = seq
                if d["status"] in ("sent", "active"):
                    if d["nudges"] < int(cfg["engine"]["nudges"]):
                        h.submit(w["pane"], B.nudge_prompt(d, cli))
                        d["nudges"] += 1
                        d["submitted"], d["seen_working"] = now(), False
                        events.append(f"{d['id']} nudged")
                    else:
                        d["status"] = "stalled"
                        add_message(
                            run, "stalled", task=d["task"], dispatch=d["id"], worker=w["id"],
                            subject=f"{d['id']} ended its turn without orchd done (after {d['nudges']} reminder(s))",
                            body=_tail(h, w["pane"]),
                        )
                        events.append(f"{d['id']} stalled")
            elif d["status"] == "sent" and not d["seen_working"] and now() - (d["submitted"] or 0) > float(cfg["engine"]["submit_retry_s"]):
                if d["resubmits"] < 1:
                    h.keys(w["pane"], "enter")
                    d["resubmits"] += 1
                    d["submitted"] = now()
                    events.append(f"{d['id']} re-pressed Enter")
                else:
                    d["status"] = "stalled"
                    add_message(run, "stalled", task=d["task"], dispatch=d["id"], worker=w["id"],
                                subject=f"{d['id']}: worker never started the prompt", body=_tail(h, w["pane"]))


def _deliver_outbox(run, h, agents, events):
    for w in live_workers(run):
        if not w["outbox"] or w["state"] == "starting" or not is_ready_for_input(agents.get(w["pane"])):
            continue
        text = w["outbox"].pop(0)
        seq = int(agents[w["pane"]].get("completion_seq") or 0)
        h.submit(w["pane"], text)
        d = run["dispatches"].get(w.get("dispatch") or "")
        if d and d["status"] in OPEN_DISPATCH:
            # A reply restarts the turn: expect activity and a report again.
            d.update(seq0=seq, submitted=now(), seen_working=False, nudges=0, resubmits=0)
            if d["status"] in ("asked", "escalated", "stalled", "sent"):
                d["status"] = "sent"
        events.append(f"mail delivered to {w['id']}")


def _auto_assign(root, run, h, cfg, agents, events):
    want = int(run["auto"].get("workers") or 0)
    for t in ready_tasks(run):
        if open_dispatch(run, t):
            continue
        free = [
            w for w in live_workers(run)
            if not w.get("dispatch") and not w["outbox"] and w["state"] in ("idle", "starting")
        ]
        if t.get("pin"):
            free = [w for w in free if w["id"] == t["pin"]]
        if not free and not t.get("pin") and len(live_workers(run)) < want:
            wid = spawn_worker(root, run, h, cfg, run["auto"].get("worktree", "current"))
            events.append(f"spawned {wid}")
            free = [run["workers"][wid]]
        if free:
            w = sorted(free, key=lambda w: (w["state"] != "idle", num(w["id"])))[0]
            did = create_dispatch(run, t["id"], w["id"])
            events.append(f"{did}: {t['id']} -> {w['id']}")


def _send_queued(run, h, cfg, agents, events):
    for d in sorted((d for d in run["dispatches"].values() if d["status"] == "queued"), key=lambda d: num(d["id"])):
        w = run["workers"][d["worker"]]
        a = agents.get(w["pane"])
        if w["state"] == "starting" or not agent_ok(a, cfg) or not is_ready_for_input(a) or w["outbox"]:
            continue
        send_dispatch(run, h, cfg, d, w, int(a.get("completion_seq") or 0))
        events.append(f"{d['id']} sent to {w['id']}")


def _check_complete(run, events):
    tasks = list(run["tasks"].values())
    if not tasks:
        return
    if any(d["status"] in OPEN_DISPATCH for d in run["dispatches"].values()):
        return
    if any(t["status"] in ("ready", "dispatched") for t in tasks):
        return
    stamp = ",".join(f"{t['id']}:{t['status']}" for t in tasks)
    if run.get("complete_at") == stamp:
        return
    run["complete_at"] = stamp
    counts: dict[str, int] = {}
    for t in tasks:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    summary = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
    stuck = [t["id"] for t in tasks if t["status"] in ("pending", "blocked")]
    add_message(run, "run_complete", subject=f"run {run['name']} settled: {summary}",
                body=("Waiting on failed/blocked work: " + ", ".join(stuck)) if stuck else "")
    events.append("run settled")


def _wake(run, h, cfg, agents, events):
    c = run["coordinator"]
    pending = [m for m in run["messages"] if m["type"] in WAKE_TYPES and not m["read"] and num(m["id"]) > c.get("woken_through", 0)]
    if pending:
        mode = c.get("wake") or cfg["coordinator"]["wake"]
        types = sorted({m["type"] for m in pending})
        a = agents.get(c.get("pane") or "")
        if mode == "prompt" and c.get("pane") and a:
            if is_ready_for_input(a):
                h.submit(c["pane"], f"orchd: {len(pending)} new message(s) in run {run['name']} ({', '.join(types)}). "
                         f"Run `orchd --run {shlex.quote(run['root'])} check` and handle every message.")
                c["woken_through"] = max(num(m["id"]) for m in pending)
                events.append("woke coordinator")
        else:  # "notify", "off", or no agent in the coordinator pane: notifications below cover it
            c["woken_through"] = max(num(m["id"]) for m in pending)
    if cfg["notify"]["enabled"]:
        fresh = [m for m in run["messages"] if m["type"] in WAKE_TYPES and num(m["id"]) > c.get("notified_through", 0)]
        if fresh:
            c["notified_through"] = max(num(m["id"]) for m in fresh)
            urgent = [m for m in fresh if m["type"] in ("question", "escalation", "stalled", "dispatch_failed", "worker_failed")]
            done = [m for m in fresh if m["type"] == "run_complete"]
            try:
                if urgent:
                    m = urgent[-1]
                    h.notify(f"orchd {run['name']}: {m['type']} {m.get('task') or ''}".strip(), m["subject"], "request")
                elif done:
                    h.notify(f"orchd {run['name']}: settled", done[-1]["subject"], "done")
            except HerdrError:
                pass


# -- coordinator and worker verbs -----------------------------------------------------


def reply(run: dict, mid: str, body: str) -> dict:
    m = message(run, mid)
    if m["type"] not in ("question", "escalation", "stalled") or not m.get("dispatch"):
        raise OrchdError(f"{mid} is a {m['type']} message; reply works on question, escalation and stalled")
    d = run["dispatches"][m["dispatch"]]
    if d["status"] not in OPEN_DISPATCH:
        raise OrchdError(f"dispatch {d['id']} is already {d['status']}")
    w = run["workers"][d["worker"]]
    if w["state"] not in LIVE_WORKER:
        raise OrchdError(f"worker {w['id']} is {w['state']}")
    cli = cli_command()
    text = B.answer_prompt(m, body, cli) if m["type"] == "question" else B.mail_prompt(body, d, cli)
    w["outbox"].append(text)
    m["answered"] = True
    m["read"] = True
    m["answer"] = body
    t = run["tasks"][d["task"]]
    if t["status"] == "blocked" and not str(t.get("blocked_reason", "")).startswith("gate"):
        t["status"], t["blocked_reason"] = "dispatched", None
    return w


def send_mail(run: dict, to: str, body: str) -> list[str]:
    """Queue a message for workers: w1 / name / pane / D3 / @all / @idle. Delivered when the worker is idle."""
    if to == "@all":
        targets = live_workers(run)
    elif to == "@idle":
        targets = [w for w in live_workers(run) if not w.get("dispatch")]
    else:
        targets = [worker_ref(run, to)]
    cli = cli_command()
    for w in targets:
        d = run["dispatches"].get(w.get("dispatch") or "")
        w["outbox"].append(B.mail_prompt(body, d if d and d["status"] in OPEN_DISPATCH else None, cli))
    return [w["id"] for w in targets]


def ask(run: dict, d: dict, t: dict, w: dict, question: str, options: list[str]) -> str:
    d["status"] = "asked"
    return add_message(run, "question", task=t["id"], dispatch=d["id"], worker=w["id"], subject=question, options=options)


def escalate(run: dict, d: dict, t: dict, w: dict, subject: str, body: str) -> str:
    d["status"] = "escalated"
    t["status"], t["blocked_reason"] = "blocked", f"escalation from {d['id']}"
    return add_message(run, "escalation", task=t["id"], dispatch=d["id"], worker=w["id"], subject=subject, body=body)


def create_gate(run: dict, task_id: str, question: str, options: list[str]) -> str:
    t = run["tasks"].get(task_id)
    if not t:
        raise OrchdError(f"unknown task {task_id}")
    if t["status"] in TASK_TERMINAL or t["status"] == "dispatched":
        raise OrchdError(f"{task_id} is {t['status']}; gates block tasks before they are dispatched")
    gid = next_id(run, "G")
    run["gates"][gid] = {"id": gid, "task": task_id, "question": question, "options": options, "resolution": None, "created": now()}
    refresh_tasks(run)
    return gid


def resolve_gate(run: dict, gid: str, resolution: str) -> None:
    g = run["gates"].get(gid)
    if not g:
        raise OrchdError(f"unknown gate {gid}")
    if g["resolution"] is not None:
        if g["resolution"] == resolution:
            return
        raise OrchdError(f"answer_conflict: {gid} was already resolved as {g['resolution']!r}")
    if g["options"] and resolution not in g["options"]:
        raise OrchdError(f"{gid} options are {', '.join(g['options'])}")
    g["resolution"], g["resolved"] = resolution, now()
    refresh_tasks(run)
