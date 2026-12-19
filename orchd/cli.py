"""orchd command line. Coordinator verbs follow Orca's names; worker verbs are short."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import engine as E
from . import store as S
from .herdr import Herdr, HerdrError

STATUS_MARK = {
    "pending": "·", "ready": "○", "dispatched": "●", "completed": "✔", "failed": "✘", "blocked": "‖", "cancelled": "–",
}


def die(msg: str, code: int = 1) -> None:
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


def split_list(v: str | None) -> list[str]:
    return [x.strip() for x in (v or "").split(",") if x.strip()]


def read_text_arg(value: str | None, file: str | None) -> str:
    if file:
        return Path(file).read_text()
    if value == "-":
        return sys.stdin.read()
    return value or ""


class Ctx:
    def __init__(self, args):
        self.args = args
        self.cfg = S.load_config()
        self.h = Herdr()
        self._root = None

    @property
    def root(self) -> Path:
        if self._root is None:
            try:
                self._root = S.find_root(getattr(self.args, "run", None))
            except S.RunNotFound as e:
                die(str(e))
        return self._root

    def tick(self, run: dict, quiet: bool = True) -> list[str]:
        try:
            return E.tick(self.root, run, self.h, self.cfg)
        except (HerdrError, OSError) as e:
            if not quiet:
                print(f"warning: tick failed: {e}", file=sys.stderr)
            return []


# -- formatting -----------------------------------------------------------------------


def ago(ts: float | None) -> str:
    if not ts:
        return ""
    s = int(time.time() - ts)
    return f"{s}s" if s < 90 else f"{s // 60}m" if s < 5400 else f"{s // 3600}h"


def fmt_tasks(run: dict, ready_only: bool = False) -> str:
    rows = []
    for t in sorted(run["tasks"].values(), key=lambda t: E.num(t["id"])):
        if ready_only and t["status"] != "ready":
            continue
        d = E.open_dispatch(run, t) or (run["dispatches"].get(t["dispatches"][-1]) if t["dispatches"] else None)
        who = f"{d['id']}/{d['worker']}" if d else ""
        extra = []
        if t["deps"]:
            extra.append("after " + ",".join(t["deps"]))
        if t.get("blocked_reason") and t["status"] == "blocked":
            extra.append(t["blocked_reason"])
        if d and d["status"] in E.OPEN_DISPATCH and d["status"] != "active":
            extra.append(d["status"])
        if t.get("note"):
            extra.append(f"note: {t['note'][:60]}")
        if t.get("result") and t["status"] in ("completed", "failed"):
            extra.append(t["result"].get("subject", "")[:60])
        rows.append(f"  {STATUS_MARK.get(t['status'], '?')} {t['id']:<4} {t['status']:<10} {who:<9} {t['title'][:44]:<44} {' · '.join(extra)}")
    return "\n".join(rows) if rows else "  (no tasks)"


def fmt_workers(run: dict) -> str:
    rows = []
    for w in sorted(run["workers"].values(), key=lambda w: E.num(w["id"])):
        if w["state"] in ("released",):
            continue
        where = "" if w["cwd"] == run["root"] else f" {w.get('branch') or w['cwd']}"
        rows.append(f"  {w['id']:<4} {w['name']:<16} {w['state']:<8} {str(w.get('status') or '-'):<8} {w['pane']:<8} {w.get('dispatch') or '-':<5}{where}")
    return "\n".join(rows) if rows else "  (no workers)"


def fmt_message(m: dict) -> str:
    head = f"{m['id']:<4} {m['type']:<14}"
    ref = "/".join(x for x in (m.get("task"), m.get("dispatch")) if x)
    if ref:
        head += f" {ref}"
    if m.get("worker"):
        head += f" {m['worker']}"
    lines = [head + f"  {m.get('subject') or ''}".rstrip()]
    if m.get("options"):
        lines.append(f"     options: {' | '.join(m['options'])}")
    for line in (m.get("body") or "").splitlines():
        lines.append(f"     {line}")
    if m.get("files"):
        lines.append(f"     files: {', '.join(m['files'])}")
    if m["type"] == "question" and not m.get("answered"):
        lines.append(f"     → orchd reply {m['id']} --body '<answer>'")
    elif m["type"] in ("escalation", "stalled") and not m.get("answered"):
        lines.append(f"     → orchd reply {m['id']} --body '<guidance>'   or   orchd worker-stop {m.get('dispatch')}")
    elif m["type"] == "dispatch_failed":
        lines.append(f"     → orchd worker-start --task {m.get('task')} --retry-of {m.get('dispatch')}")
    return "\n".join(lines)


def next_hint(run: dict) -> str:
    ready = [t["id"] for t in E.ready_tasks(run) if not E.open_dispatch(run, t)]
    running = [d["id"] for d in run["dispatches"].values() if d["status"] in E.OPEN_DISPATCH]
    gates = [g["id"] for g in run["gates"].values() if g["resolution"] is None]
    parts = []
    if running:
        parts.append(f"{len(running)} dispatch(es) open ({', '.join(running)})")
    if ready:
        if run["auto"]["enabled"]:
            parts.append(f"ready {', '.join(ready)} (auto-dispatch will start them)")
        else:
            parts.append(f"ready {', '.join(ready)} → orchd worker-start --task {ready[0]}")
    if gates:
        parts.append(f"open gates {', '.join(gates)} → orchd gate-resolve <id> --resolution <answer>")
    if not parts:
        return "Next: nothing running. Add tasks, or release workers with `orchd worker-release --idle`."
    return "Next: " + "; ".join(parts) + (". Then end your turn; orchd wakes you on new mail." if running else ".")


def fmt_status(run: dict) -> str:
    auto = f"auto {run['auto']['workers']} worker(s)" if run["auto"]["enabled"] else "auto off"
    unread = sum(1 for m in run["messages"] if not m["read"])
    out = [
        f"run {run['name']} · {auto} · {unread} unread · {run['root']}",
        f"objective: {run.get('objective') or '-'}",
        "TASKS",
        fmt_tasks(run),
        "WORKERS",
        fmt_workers(run),
    ]
    gates = [g for g in run["gates"].values() if g["resolution"] is None]
    if gates:
        out.append("GATES")
        out += [f"  {g['id']} {g['task']}: {g['question']} [{' | '.join(g['options'])}]" for g in gates]
    out.append(next_hint(run))
    return "\n".join(out)


# -- coordinator verbs ------------------------------------------------------------------


def cmd_run_create(c: Ctx):
    a = c.args
    root = Path(a.root or os.getcwd()).resolve()
    f = S.run_file(root)
    if f.exists() and not a.replace:
        old = S.read_run(root)
        die(f"run {old['name']} already exists in {root}; pass --replace to archive it and start a new one")
    (root / S.DIR).mkdir(exist_ok=True)
    if f.exists():
        old = S.read_run(root)
        arch = root / S.DIR / "archive"
        arch.mkdir(exist_ok=True)
        f.rename(arch / f"{old['name']}-{int(old['created'])}.json")
    S.exclude_from_git(root)
    pane = None if a.no_wake else (a.coordinator or os.environ.get("HERDR_PANE_ID"))
    wake = "off" if a.no_wake else (a.wake or c.cfg["coordinator"]["wake"])
    run = E.new_run(a.name or root.name, a.objective, root, os.environ.get("HERDR_WORKSPACE_ID"), pane, wake)
    if a.workers:
        run["auto"] = {"enabled": True, "workers": a.workers, "worktree": a.worktree}
    S.write_run(root, run)
    print(f"run {run['name']} created in {root}")
    print(f"coordinator: {pane or '-'} (wake: {wake}) · " + (f"auto-dispatch to up to {a.workers} worker(s)" if a.workers else "auto-dispatch off"))
    print("Next: orchd task-create --title '<title>' --spec '<spec>' [--deps T1,T2]")


def cmd_task_create(c: Ctx):
    a = c.args
    spec = read_text_arg(a.spec, a.spec_file)
    title = a.title or (spec.strip().splitlines() or [""])[0][:80]
    if not title:
        die("give --title or a --spec")
    with S.locked(c.root) as run:
        try:
            tid = E.add_task(run, title, spec, split_list(a.deps), a.to)
        except E.OrchdError as e:
            die(str(e))
        c.tick(run)
        t = run["tasks"][tid]
        print(f"{tid} {t['status']}" + (f" (after {', '.join(t['deps'])})" if t["deps"] else "") + f": {title}")


def cmd_task_list(c: Ctx):
    with S.locked(c.root) as run:
        if not c.args.no_tick:
            c.tick(run)
        if c.args.json:
            print(json.dumps(sorted(run["tasks"].values(), key=lambda t: E.num(t["id"])), indent=1, ensure_ascii=False))
        else:
            print(fmt_tasks(run, c.args.ready))


def cmd_task_update(c: Ctx):
    a = c.args
    with S.locked(c.root) as run:
        t = run["tasks"].get(a.id) or die(f"unknown task {a.id}")
        if a.title:
            t["title"] = a.title
        if a.spec or a.spec_file:
            t["spec"] = read_text_arg(a.spec, a.spec_file)
        if a.note is not None:
            t["note"] = a.note[:500]
        if a.status:
            d = E.open_dispatch(run, t)
            if a.status in ("cancelled", "completed", "failed") and d:
                E.stop_dispatch(run, c.h, d, f"task set to {a.status}")
            t["status"] = a.status
            t["blocked_reason"] = a.result if a.status == "blocked" else None
            if a.status in ("completed", "failed") and a.result:
                t["result"] = {"outcome": "succeeded" if a.status == "completed" else "failed", "subject": a.result, "body": "", "files": []}
        E.refresh_tasks(run)
        c.tick(run)
        print(f"{t['id']} {t['status']}")


def _wait_sent(c: Ctx, did: str, timeout: float) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with S.locked(c.root) as run:
            c.tick(run)
            d = run["dispatches"][did]
            if d["status"] != "queued":
                w = run["workers"][d["worker"]]
                print(f"{did} {d['status']} → {w['name']} ({w['pane']}) · task {d['task']}")
                return
        time.sleep(2)
    print(f"{did} still queued after {int(timeout)}s (worker not ready yet; orchd keeps trying)")


def cmd_worker_start(c: Ctx):
    a = c.args
    did = None
    with S.locked(c.root) as run:
        task_id = a.task
        cwd = None
        if a.retry_of:
            old = run["dispatches"].get(a.retry_of) or die(f"unknown dispatch {a.retry_of}")
            if old["status"] in E.OPEN_DISPATCH:
                die(f"{a.retry_of} is still {old['status']}; run `orchd worker-stop {a.retry_of}` first")
            task_id = task_id or old["task"]
            if a.worktree is None:
                cwd = run["workers"][old["worker"]]["cwd"]  # Orca: a retry reuses the failed worker's workspace
            if run["tasks"][task_id]["status"] == "failed" and not a.force:
                die(f"{task_id} failed (circuit breaker or worker report); pass --force to reopen it")
            run["tasks"][task_id]["status"] = "pending"
            E.refresh_tasks(run)
        if task_id:
            t = run["tasks"].get(task_id) or die(f"unknown task {task_id}")
            if t["status"] not in ("ready", "pending") and not a.force:
                die(f"{task_id} is {t['status']}" + (" (dependencies not completed)" if t["status"] == "pending" else ""))
            if t["status"] == "pending" and not a.force:
                die(f"{task_id} is waiting on {', '.join(t['deps'])}")
        wids = []
        for _ in range(a.count):
            try:
                wids.append(E.spawn_worker(c.root, run, c.h, c.cfg, a.worktree or "current", cwd))
            except (HerdrError, RuntimeError) as e:
                die(f"could not start a worker: {e}")
        if task_id:
            try:
                did = E.create_dispatch(run, task_id, wids[0], a.note)
            except E.OrchdError as e:
                die(str(e))
        for wid in wids:
            w = run["workers"][wid]
            print(f"{wid} starting as {w['name']} in {w['pane']} ({w['cwd']})")
        c.tick(run)
    if did:
        if a.no_wait:
            print(f"{did} queued for task {task_id}")
        else:
            _wait_sent(c, did, float(c.cfg["worker"]["ready_timeout_s"]) + 10)


def cmd_dispatch(c: Ctx):
    a = c.args
    with S.locked(c.root) as run:
        try:
            w = E.worker_ref(run, a.to)
            t = run["tasks"].get(a.task) or die(f"unknown task {a.task}")
            if t["status"] == "pending" and not a.force:
                die(f"{a.task} is waiting on {', '.join(t['deps'])}")
            did = E.create_dispatch(run, a.task, w["id"], a.note)
        except E.OrchdError as e:
            die(str(e))
        c.tick(run)
        print(f"{did} {run['dispatches'][did]['status']} → {w['name']} · task {a.task}")


def cmd_auto(c: Ctx):
    a = c.args
    with S.locked(c.root) as run:
        if a.mode == "on":
            run["auto"] = {"enabled": True, "workers": a.workers or max(1, run["auto"].get("workers") or 1), "worktree": a.worktree or run["auto"].get("worktree", "current")}
        else:
            run["auto"]["enabled"] = False
        c.tick(run)
        print(f"auto-dispatch {'on, up to %d worker(s)' % run['auto']['workers'] if run['auto']['enabled'] else 'off'}")


def cmd_worker_list(c: Ctx):
    with S.locked(c.root) as run:
        c.tick(run)
        print(json.dumps(run["workers"], indent=1) if c.args.json else fmt_workers(run))


def cmd_worker_show(c: Ctx):
    with S.locked(c.root) as run:
        try:
            w = E.worker_ref(run, c.args.ref)
        except E.OrchdError as e:
            die(str(e))
        d = run["dispatches"].get(c.args.ref) or run["dispatches"].get(w.get("dispatch") or "")
        print(json.dumps({"worker": w, "dispatch": d}, indent=1, ensure_ascii=False))


def cmd_worker_read(c: Ctx):
    with S.locked(c.root) as run:
        try:
            w = E.worker_ref(run, c.args.ref)
        except E.OrchdError as e:
            die(str(e))
    print(c.h.read(w["pane"], "recent-unwrapped", c.args.lines))


def cmd_worker_stop(c: Ctx):
    with S.locked(c.root) as run:
        d = run["dispatches"].get(c.args.ref)
        if not d:
            try:
                w = E.worker_ref(run, c.args.ref)
            except E.OrchdError as e:
                die(str(e))
            d = run["dispatches"].get(w.get("dispatch") or "")
        if not d or d["status"] not in E.OPEN_DISPATCH:
            die(f"no open dispatch for {c.args.ref}")
        E.stop_dispatch(run, c.h, d)
        c.tick(run)
        print(f"{d['id']} stopped; task {d['task']} is {run['tasks'][d['task']]['status']}")


def cmd_worker_release(c: Ctx):
    a = c.args
    with S.locked(c.root) as run:
        if a.all or a.idle:
            targets = [w for w in E.live_workers(run) if a.all or not w.get("dispatch")]
        elif a.ref:
            try:
                targets = [E.worker_ref(run, a.ref)]
            except E.OrchdError as e:
                die(str(e))
        else:
            die("name a worker, or pass --idle or --all")
        for w in targets:
            d = run["dispatches"].get(w.get("dispatch") or "")
            if d and d["status"] in E.OPEN_DISPATCH:
                if not a.force:
                    print(f"{w['id']} skipped: dispatch {d['id']} is {d['status']} (use --force)")
                    continue
                E.stop_dispatch(run, c.h, d, "worker released")
            try:
                c.h.close(w["pane"])
            except HerdrError:
                pass
            w["state"] = "released"
            note = f" (branch {w['branch']} kept in {w['cwd']})" if w.get("branch") else ""
            print(f"{w['id']} released{note}")
        if a.all and run["auto"]["enabled"]:
            run["auto"]["enabled"] = False
            print("auto-dispatch turned off")


def cmd_check(c: Ctx):
    a = c.args
    deadline = time.time() + (a.timeout if a.timeout else 10**9)
    while True:
        with S.locked(c.root) as run:
            c.tick(run, quiet=False)
            msgs = run["messages"] if a.all else [m for m in run["messages"] if not m["read"]]
            wake = [m for m in msgs if m["type"] in E.WAKE_TYPES]
            timed_out = time.time() >= deadline
            if not a.wait or wake or timed_out:
                if c.args.json:
                    print(json.dumps(msgs, indent=1, ensure_ascii=False))
                elif msgs:
                    print("\n".join(fmt_message(m) for m in msgs))
                else:
                    print("No messages." + (" (timed out)" if a.wait and timed_out else ""))
                if not (a.peek or a.all):
                    for m in msgs:
                        m["read"] = True
                if not c.args.json:
                    print(next_hint(run))
                return
        time.sleep(2)


def cmd_reply(c: Ctx):
    body = read_text_arg(c.args.body, c.args.body_file)
    with S.locked(c.root) as run:
        try:
            w = E.reply(run, c.args.id, body)
        except E.OrchdError as e:
            die(str(e))
        c.tick(run)
        state = "delivered" if not w["outbox"] else "queued until the worker is idle"
        print(f"reply to {c.args.id} {state} ({w['name']})")


def cmd_send(c: Ctx):
    body = read_text_arg(c.args.body, c.args.body_file)
    with S.locked(c.root) as run:
        try:
            ids = E.send_mail(run, c.args.to, body)
        except E.OrchdError as e:
            die(str(e))
        c.tick(run)
        print(f"queued for {', '.join(ids) or 'nobody'}; delivered as each worker becomes idle")


def cmd_gate_create(c: Ctx):
    with S.locked(c.root) as run:
        try:
            gid = E.create_gate(run, c.args.task, c.args.question, split_list(c.args.options))
        except E.OrchdError as e:
            die(str(e))
        print(f"{gid} blocks {c.args.task} until `orchd gate-resolve {gid} --resolution <answer>`")


def cmd_gate_resolve(c: Ctx):
    with S.locked(c.root) as run:
        try:
            E.resolve_gate(run, c.args.id, c.args.resolution)
        except E.OrchdError as e:
            die(str(e))
        c.tick(run)
        g = run["gates"][c.args.id]
        print(f"{g['id']} resolved: {g['resolution']} · task {g['task']} is {run['tasks'][g['task']]['status']}")


def cmd_status(c: Ctx):
    with S.locked(c.root) as run:
        if not c.args.no_tick:
            c.tick(run)
        print(json.dumps(run, indent=1, ensure_ascii=False) if c.args.json else fmt_status(run))


def cmd_focus(c: Ctx):
    with S.locked(c.root) as run:
        try:
            w = E.worker_ref(run, c.args.ref)
        except E.OrchdError as e:
            die(str(e))
    c.h.focus(w["pane"])


def cmd_tick(c: Ctx):
    with S.locked(c.root) as run:
        for e in c.tick(run, quiet=False):
            print(e)


def cmd_hook(c: Ctx):
    """herdr plugin event hook: advance every run that owns the pane whose agent status changed."""
    try:
        ev = json.loads(os.environ.get("HERDR_PLUGIN_EVENT_JSON") or "{}")
    except ValueError:
        return
    pane = (ev.get("data") or {}).get("pane_id")
    if not pane:
        return
    for root in S.roots_for_pane(pane):
        try:
            with S.locked(root, timeout=20) as run:
                c._root = root
                c.tick(run)
        except Exception as e:  # a hook must never spam the user; leave a trace instead
            log = S.registry_path().parent / "hook.log"
            with log.open("a") as f:
                f.write(f"{time.strftime('%F %T')} {root} {pane}: {e!r}\n")


def cmd_board(c: Ctx):
    from .board import run_board

    run_board(c)


# -- worker verbs ------------------------------------------------------------------------


def _worker_call(c: Ctx, fn):
    caller = os.environ.get("HERDR_PANE_ID")
    with S.locked(c.root) as run:
        did = c.args.dispatch
        if not did and caller:
            mine = [w for w in E.live_workers(run) if w["pane"] == caller and w.get("dispatch")]
            did = mine[0]["dispatch"] if mine else None
        if not did:
            die("missing --dispatch <ID> (it is in your brief)")
        try:
            d, t, w = E.worker_report(run, did, caller)
            out = fn(run, d, t, w)
        except E.OrchdError as e:
            die(str(e))
        c.tick(run)
        print(out)


def cmd_done(c: Ctx):
    a = c.args
    body = read_text_arg(a.body, a.body_file).strip()
    subject = (a.subject or (body.splitlines() or ["done"])[0])[:120]

    def fn(run, d, t, w):
        E.worker_done(run, d, t, a.outcome, subject, body, split_list(a.files))
        return (f"orchd: recorded worker_done for {d['id']} ({t['id']} {t['status']}). "
                "You are finished: stop now and return to the idle prompt. Do not start other work.")

    _worker_call(c, fn)


def cmd_ask(c: Ctx):
    a = c.args

    def fn(run, d, t, w):
        mid = E.ask(run, d, t, w, a.question, split_list(a.options))
        return f"orchd: question {mid} sent to the coordinator. End your turn now; the answer arrives as your next prompt."

    _worker_call(c, fn)


def cmd_escalate(c: Ctx):
    a = c.args
    body = read_text_arg(a.body, a.body_file)

    def fn(run, d, t, w):
        mid = E.escalate(run, d, t, w, a.subject, body)
        return f"orchd: escalation {mid} sent to the coordinator. End your turn now and wait for its reply."

    _worker_call(c, fn)


def cmd_note(c: Ctx):
    def fn(run, d, t, w):
        t["note"] = " ".join(c.args.text)[:500]
        return "orchd: note recorded. Continue the task."

    _worker_call(c, fn)


# -- parser -------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="orchd", description="Orca-style orchestration for dsh-tui workers in herdr panes.")
    p.add_argument("--run", help="run root directory (default: ORCHD_RUN, or search up from the cwd)")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="<command>")

    def add(name, fn, help_, aliases=()):
        sp = sub.add_parser(name, help=help_, aliases=list(aliases))
        sp.set_defaults(fn=fn)
        return sp

    sp = add("run-create", cmd_run_create, "create a run (objective + inbox) in this directory", ["init"])
    sp.add_argument("--objective", "-o", required=True)
    sp.add_argument("--name")
    sp.add_argument("--root")
    sp.add_argument("--workers", type=int, default=0, help="turn on auto-dispatch with up to N workers")
    sp.add_argument("--worktree", choices=["current", "new"], default="current", help="auto workers: share this checkout or get their own worktree")
    sp.add_argument("--wake", choices=["prompt", "notify", "off"])
    sp.add_argument("--coordinator", help="pane to wake (default: this pane)")
    sp.add_argument("--no-wake", action="store_true")
    sp.add_argument("--replace", action="store_true", help="archive an existing run here")

    sp = add("task-create", cmd_task_create, "add a task", ["add"])
    sp.add_argument("--title", "-t")
    sp.add_argument("--spec", "-s", help="task spec text, or - for stdin")
    sp.add_argument("--spec-file")
    sp.add_argument("--deps", help="comma-separated task IDs that must complete first")
    sp.add_argument("--to", help="pin the task to a worker (auto-dispatch)")

    sp = add("task-list", cmd_task_list, "list tasks", ["tasks"])
    sp.add_argument("--ready", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--no-tick", action="store_true")

    sp = add("task-update", cmd_task_update, "edit a task or force its status")
    sp.add_argument("id")
    sp.add_argument("--status", choices=["pending", "ready", "blocked", "cancelled", "completed", "failed"])
    sp.add_argument("--result", help="reason (blocked) or summary (completed/failed)")
    sp.add_argument("--note")
    sp.add_argument("--title")
    sp.add_argument("--spec")
    sp.add_argument("--spec-file")

    sp = add("worker-start", cmd_worker_start, "start dsh-tui worker(s) in herdr panes, optionally dispatching a task")
    sp.add_argument("--task")
    sp.add_argument("--worktree", choices=["current", "new"])
    sp.add_argument("--retry-of", help="retry the task of this settled dispatch in the same workspace")
    sp.add_argument("--note", help="extra guidance for this attempt")
    sp.add_argument("--count", type=int, default=1)
    sp.add_argument("--force", action="store_true")
    sp.add_argument("--no-wait", action="store_true", help="return before the worker is ready")

    sp = add("dispatch", cmd_dispatch, "send a task to an existing idle worker")
    sp.add_argument("--task", required=True)
    sp.add_argument("--to", required=True)
    sp.add_argument("--note")
    sp.add_argument("--force", action="store_true")

    sp = add("auto", cmd_auto, "turn auto-dispatch of ready tasks on or off")
    sp.add_argument("mode", choices=["on", "off"])
    sp.add_argument("--workers", type=int)
    sp.add_argument("--worktree", choices=["current", "new"])

    sp = add("worker-list", cmd_worker_list, "list workers", ["workers"])
    sp.add_argument("--json", action="store_true")
    sp = add("worker-show", cmd_worker_show, "show a worker and its dispatch as JSON")
    sp.add_argument("ref")
    sp = add("worker-read", cmd_worker_read, "print a worker's recent screen")
    sp.add_argument("ref")
    sp.add_argument("--lines", type=int, default=80)
    sp = add("worker-stop", cmd_worker_stop, "interrupt a dispatch and return its task to ready")
    sp.add_argument("ref")
    sp = add("worker-release", cmd_worker_release, "close worker panes")
    sp.add_argument("ref", nargs="?")
    sp.add_argument("--idle", action="store_true")
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--force", action="store_true")
    sp = add("focus", cmd_focus, "focus a worker's pane in herdr")
    sp.add_argument("ref")

    sp = add("check", cmd_check, "read the coordinator inbox (marks messages read)")
    sp.add_argument("--wait", action="store_true", help="block until a worker reports, asks, fails, or the run settles")
    sp.add_argument("--timeout", type=float, help="seconds, with --wait")
    sp.add_argument("--peek", action="store_true", help="do not mark read")
    sp.add_argument("--all", action="store_true", help="include read messages")
    sp.add_argument("--json", action="store_true")

    sp = add("reply", cmd_reply, "answer a worker's question / escalation / stall")
    sp.add_argument("id")
    sp.add_argument("--body", "-b")
    sp.add_argument("--body-file")
    sp = add("send", cmd_send, "message workers: w1, D3, @all, @idle")
    sp.add_argument("--to", required=True)
    sp.add_argument("--body", "-b")
    sp.add_argument("--body-file")

    sp = add("gate-create", cmd_gate_create, "block a task until the coordinator decides")
    sp.add_argument("--task", required=True)
    sp.add_argument("--question", required=True)
    sp.add_argument("--options", help="comma-separated")
    sp = add("gate-resolve", cmd_gate_resolve, "record a gate decision")
    sp.add_argument("id")
    sp.add_argument("--resolution", required=True)

    sp = add("status", cmd_status, "overview of the run")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--no-tick", action="store_true")
    add("board", cmd_board, "live TUI board (also a herdr plugin pane)")
    add("tick", cmd_tick, "advance the run once")
    add("hook", cmd_hook, "herdr event hook entry point (internal)")

    # worker side
    sp = add("done", cmd_done, "[worker] report the dispatch finished (exactly once)")
    sp.add_argument("--dispatch", "-d")
    sp.add_argument("--outcome", choices=["succeeded", "failed"], default="succeeded")
    sp.add_argument("--subject")
    sp.add_argument("--body", "-b")
    sp.add_argument("--body-file")
    sp.add_argument("--files", help="comma-separated changed files")
    sp.add_argument("--task-id", help=argparse.SUPPRESS)
    sp = add("ask", cmd_ask, "[worker] ask the coordinator, then end your turn")
    sp.add_argument("--dispatch", "-d")
    sp.add_argument("--question", "-q", required=True)
    sp.add_argument("--options")
    sp = add("escalate", cmd_escalate, "[worker] report a blocker, then end your turn")
    sp.add_argument("--dispatch", "-d")
    sp.add_argument("--subject", required=True)
    sp.add_argument("--body", "-b")
    sp.add_argument("--body-file")
    sp = add("note", cmd_note, "[worker] passive progress note")
    sp.add_argument("--dispatch", "-d")
    sp.add_argument("text", nargs="+")
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    c = Ctx(args)
    try:
        args.fn(c)
    except TimeoutError as e:
        die(str(e))
    except HerdrError as e:
        die(f"herdr: {e}")
