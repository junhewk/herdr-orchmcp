"""Live board: tasks, workers, inbox. Runs the tick loop while open. curses only (stdlib)."""

from __future__ import annotations

import curses
import json
import os
import textwrap
import time
from pathlib import Path

from . import engine as E
from . import store as S
from .cli import STATUS_MARK, fmt_message, next_hint
from .herdr import HerdrError

HELP = "↑↓ select · ⏎ focus worker · v view · r reply · s send · R retry · x stop · c cancel · g gate · a auto · m mark read · q quit"


def resolve_root(c) -> Path:
    if getattr(c.args, "run", None) or os.environ.get("ORCHD_RUN"):
        return c.root
    try:
        return S.find_root()
    except S.RunNotFound:
        pass
    try:  # opened as a herdr plugin pane: cwd is the plugin dir, so use the focused pane's cwd
        ctx = json.loads(os.environ.get("HERDR_PLUGIN_CONTEXT_JSON") or "{}")
        for key in ("focused_pane_cwd", "workspace_cwd"):
            if ctx.get(key):
                try:
                    return S.find_root(ctx[key])
                except S.RunNotFound:
                    pass
    except ValueError:
        pass
    latest = S.latest_root()
    if latest:
        return latest
    raise S.RunNotFound("no orchd run found; create one with `orchd run-create --objective ...`")


def run_board(c) -> None:
    try:
        c._root = resolve_root(c)
    except S.RunNotFound as e:
        print(e)
        time.sleep(3)
        return
    curses.wrapper(lambda scr: Board(c, scr).loop())


class Board:
    def __init__(self, c, scr):
        self.c, self.scr = c, scr
        self.sel = 0
        self.run: dict = S.read_run(c.root)
        self.flash = ""
        self.last_tick = 0.0
        curses.curs_set(0)
        curses.use_default_colors()
        for i, fg in enumerate((curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_RED, curses.COLOR_CYAN, curses.COLOR_MAGENTA), 1):
            curses.init_pair(i, fg, -1)
        scr.timeout(500)

    # -- data -----------------------------------------------------------------

    def refresh(self, force: bool = False) -> None:
        if not force and time.time() - self.last_tick < 2:
            return
        self.last_tick = time.time()
        try:
            with S.locked(self.c.root, timeout=1) as run:
                try:
                    events = E.tick(self.c.root, run, self.c.h, self.c.cfg)
                    if events:
                        self.flash = "; ".join(events)[-120:]
                except (HerdrError, OSError) as e:
                    self.flash = f"tick: {e}"[:120]
                self.run = json.loads(json.dumps(run))
        except TimeoutError:
            self.run = S.read_run(self.c.root)

    def mutate(self, fn) -> None:
        try:
            with S.locked(self.c.root, timeout=5) as run:
                self.flash = str(fn(run) or "")[:160]
                E.tick(self.c.root, run, self.c.h, self.c.cfg)
        except (E.OrchdError, HerdrError, TimeoutError) as e:
            self.flash = f"error: {e}"[:160]
        self.refresh(force=True)

    def tasks(self) -> list[dict]:
        return sorted(self.run["tasks"].values(), key=lambda t: E.num(t["id"]))

    def selected(self) -> dict | None:
        ts = self.tasks()
        if not ts:
            return None
        self.sel = max(0, min(self.sel, len(ts) - 1))
        return ts[self.sel]

    def task_dispatch(self, t: dict) -> dict | None:
        return E.open_dispatch(self.run, t) or (self.run["dispatches"].get(t["dispatches"][-1]) if t["dispatches"] else None)

    # -- drawing --------------------------------------------------------------

    def put(self, y: int, x: int, text: str, attr: int = 0) -> None:
        h, w = self.scr.getmaxyx()
        if 0 <= y < h and x < w:
            try:
                self.scr.addnstr(y, x, text, max(0, w - x - 1), attr)
            except curses.error:
                pass

    def color(self, status: str) -> int:
        return curses.color_pair({"completed": 1, "dispatched": 4, "ready": 0, "failed": 3, "blocked": 2, "cancelled": 0}.get(status, 0))

    def draw(self) -> None:
        r = self.run
        self.scr.erase()
        h, w = self.scr.getmaxyx()
        unread = [m for m in r["messages"] if not m["read"]]
        auto = f"auto {r['auto']['workers']}" if r["auto"]["enabled"] else "auto off"
        self.put(0, 0, f" orchd {r['name']} · {auto} · {len(unread)} unread · {time.strftime('%H:%M:%S')}", curses.A_BOLD | curses.A_REVERSE)
        self.put(1, 1, f"objective: {r.get('objective') or '-'}")
        y = 3
        self.put(y, 1, "TASKS", curses.A_BOLD)
        y += 1
        for i, t in enumerate(self.tasks()):
            d = self.task_dispatch(t)
            who = f"{d['id']}/{d['worker']}" if d else ""
            extra = []
            if t["deps"]:
                extra.append("after " + ",".join(t["deps"]))
            if d and d["status"] in E.OPEN_DISPATCH and d["status"] not in ("active",):
                extra.append(d["status"])
            if t.get("note"):
                extra.append(t["note"][:40])
            if t.get("result"):
                extra.append(t["result"].get("subject", "")[:50])
            line = f"{STATUS_MARK.get(t['status'], '?')} {t['id']:<4} {t['status']:<10} {who:<8} {t['title'][:38]:<38} {' · '.join(extra)}"
            attr = self.color(t["status"]) | (curses.A_REVERSE if i == self.sel else 0)
            self.put(y, 1, line, attr)
            y += 1
        y += 1
        self.put(y, 1, "WORKERS", curses.A_BOLD)
        y += 1
        for wk in sorted(E.live_workers(r), key=lambda x: E.num(x["id"])):
            self.put(y, 1, f"{wk['id']:<4} {wk['name']:<16} {wk['state']:<8} {str(wk.get('status') or '-'):<8} {wk['pane']:<8} {wk.get('dispatch') or '-'}"
                     + (f"  outbox {len(wk['outbox'])}" if wk["outbox"] else ""))
            y += 1
        gates = [g for g in r["gates"].values() if g["resolution"] is None]
        if gates:
            y += 1
            self.put(y, 1, "GATES", curses.A_BOLD)
            y += 1
            for g in gates:
                self.put(y, 1, f"{g['id']} {g['task']}: {g['question']} [{' | '.join(g['options'])}]", curses.color_pair(2))
                y += 1
        y += 1
        self.put(y, 1, "INBOX", curses.A_BOLD)
        y += 1
        msgs = sorted(r["messages"], key=lambda m: (m["read"], -E.num(m["id"])))
        for m in msgs:
            if y >= h - 3:
                break
            first = fmt_message(m).splitlines()[0]
            self.put(y, 1, ("  " if m["read"] else "● ") + first, 0 if m["read"] else curses.A_BOLD)
            y += 1
        self.put(h - 3, 1, next_hint(r)[: w - 2], curses.color_pair(4))
        self.put(h - 2, 1, self.flash, curses.color_pair(5))
        self.put(h - 1, 0, " " + HELP, curses.A_DIM)
        self.scr.refresh()

    # -- input ----------------------------------------------------------------

    def ask(self, prompt: str) -> str | None:
        """Single-line editor that accepts any Unicode (Korean IME included). Esc cancels."""
        h, w = self.scr.getmaxyx()
        buf = ""
        curses.curs_set(1)
        self.scr.timeout(-1)
        try:
            while True:
                self.put(h - 2, 0, " " * (w - 1))
                shown = (prompt + buf)[-(w - 2):]
                self.put(h - 2, 1, shown, curses.A_BOLD)
                self.scr.move(h - 2, min(w - 2, 1 + len(shown)))
                ch = self.scr.get_wch()
                if ch in ("\n", "\r", curses.KEY_ENTER):
                    return buf.strip()
                if ch == "\x1b":
                    return None
                if ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                    buf = buf[:-1]
                elif isinstance(ch, str) and ch.isprintable():
                    buf += ch
        finally:
            curses.curs_set(0)
            self.scr.timeout(500)

    def view(self, title: str, text: str) -> None:
        self.scr.timeout(-1)
        top = 0
        try:
            while True:
                h, w = self.scr.getmaxyx()
                lines = []
                for raw in text.splitlines() or [""]:
                    lines += textwrap.wrap(raw, max(10, w - 3)) or [""]
                self.scr.erase()
                self.put(0, 0, f" {title}  (↑↓ PgUp PgDn scroll · q close)", curses.A_REVERSE)
                for i, line in enumerate(lines[top: top + h - 2]):
                    self.put(1 + i, 1, line)
                self.scr.refresh()
                ch = self.scr.getch()
                if ch in (ord("q"), 27, ord("v")):
                    return
                if ch in (curses.KEY_DOWN, ord("j")):
                    top = min(max(0, len(lines) - 1), top + 1)
                elif ch in (curses.KEY_UP, ord("k")):
                    top = max(0, top - 1)
                elif ch == curses.KEY_NPAGE:
                    top = min(max(0, len(lines) - 1), top + h - 3)
                elif ch == curses.KEY_PPAGE:
                    top = max(0, top - (h - 3))
        finally:
            self.scr.timeout(500)

    def latest_msg(self, t: dict, types: tuple[str, ...]) -> dict | None:
        ms = [m for m in self.run["messages"] if m.get("task") == t["id"] and m["type"] in types and not m.get("answered")]
        return ms[-1] if ms else None

    def handle(self, ch: int) -> bool:
        t = self.selected()
        if ch in (ord("q"),):
            return False
        if ch in (curses.KEY_DOWN, ord("j")):
            self.sel += 1
        elif ch in (curses.KEY_UP, ord("k")):
            self.sel = max(0, self.sel - 1)
        elif ch == ord("m"):
            def mark_read(run):
                for m in run["messages"]:
                    m["read"] = True
                return "inbox marked read"
            self.mutate(mark_read)
        elif ch == ord("a"):
            def toggle(run):
                if run["auto"]["enabled"]:
                    run["auto"]["enabled"] = False
                    return "auto-dispatch off"
                n = self.ask("auto-dispatch workers: ")
                if not n:
                    return "cancelled"
                run["auto"] = {"enabled": True, "workers": int(n), "worktree": run["auto"].get("worktree", "current")}
                return f"auto-dispatch on ({n})"
            self.mutate(toggle)
        elif t is None:
            return True
        elif ch in (10, 13, curses.KEY_ENTER):
            d = self.task_dispatch(t)
            if d:
                try:
                    self.c.h.focus(self.run["workers"][d["worker"]]["pane"])
                except HerdrError as e:
                    self.flash = str(e)
        elif ch == ord("v"):
            d = self.task_dispatch(t)
            parts = [f"{t['id']} {t['title']} [{t['status']}]", "", t.get("spec") or ""]
            if t.get("result"):
                r = t["result"]
                parts += ["", f"RESULT ({r.get('outcome')}): {r.get('subject')}", r.get("body") or "", "files: " + ", ".join(r.get("files") or [])]
            ms = [m for m in self.run["messages"] if m.get("task") == t["id"]]
            if ms:
                parts += ["", "MESSAGES"] + [fmt_message(m) for m in ms]
            if d:
                try:
                    parts += ["", f"SCREEN of {d['worker']}", self.c.h.read(self.run["workers"][d["worker"]]["pane"], "recent-unwrapped", 60)]
                except HerdrError:
                    pass
            self.view(f"{t['id']}", "\n".join(parts))
        elif ch == ord("r"):
            m = self.latest_msg(t, ("question", "escalation", "stalled"))
            if not m:
                self.flash = f"{t['id']} has no open question, escalation or stall"
            else:
                body = self.ask(f"reply {m['id']} ({m['subject'][:40]}): ")
                if body:
                    self.mutate(lambda run: (E.reply(run, m["id"], body), f"reply to {m['id']} queued")[1])
        elif ch == ord("s"):
            d = self.task_dispatch(t)
            if d:
                body = self.ask(f"message to {d['worker']}: ")
                if body:
                    self.mutate(lambda run: (E.send_mail(run, d["worker"], body), "message queued")[1])
        elif ch == ord("x"):
            d = E.open_dispatch(self.run, t)
            if d and self.ask(f"stop {d['id']}? (y/N) ") == "y":
                self.mutate(lambda run: (E.stop_dispatch(run, self.c.h, run["dispatches"][d["id"]]), f"{d['id']} stopped")[1])
        elif ch == ord("c"):
            if self.ask(f"cancel {t['id']}? (y/N) ") == "y":
                def cancel(run):
                    tt = run["tasks"][t["id"]]
                    d = E.open_dispatch(run, tt)
                    if d:
                        E.stop_dispatch(run, self.c.h, d, "task cancelled")
                    tt["status"] = "cancelled"
                    return f"{t['id']} cancelled"
                self.mutate(cancel)
        elif ch == ord("R"):
            note = self.ask(f"retry {t['id']} — note for the worker (optional): ")
            if note is not None:
                def retry(run):
                    tt = run["tasks"][t["id"]]
                    d = E.open_dispatch(run, tt)
                    if d:
                        E.stop_dispatch(run, self.c.h, d, "retried")
                    tt["status"], tt["retry_note"] = "pending", note or None
                    E.refresh_tasks(run)
                    return f"{t['id']} back to {tt['status']}" + ("" if run["auto"]["enabled"] else " (auto off: start a worker for it)")
                self.mutate(retry)
        elif ch == ord("g"):
            gs = [g for g in self.run["gates"].values() if g["task"] == t["id"] and g["resolution"] is None]
            if gs:
                g = gs[0]
                res = self.ask(f"{g['id']} {g['question']} [{' | '.join(g['options'])}]: ")
                if res:
                    self.mutate(lambda run: (E.resolve_gate(run, g["id"], res), f"{g['id']} → {res}")[1])
            else:
                q = self.ask(f"new gate on {t['id']} — question: ")
                if q:
                    opts = self.ask("options (comma-separated, optional): ") or ""
                    self.mutate(lambda run: f"{E.create_gate(run, t['id'], q, [o.strip() for o in opts.split(',') if o.strip()])} created")
        return True

    def loop(self) -> None:
        self.refresh(force=True)
        while True:
            self.refresh()
            self.draw()
            ch = self.scr.getch()
            if ch != -1 and not self.handle(ch):
                return
