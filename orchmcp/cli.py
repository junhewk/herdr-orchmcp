"""Command line: `orchmcp mcp` for agents; `orchmcp status` / `orchmcp watch` for people."""

from __future__ import annotations

import argparse
import json
import sys
import time

from . import __version__
from .config import STATE_DIR


def load_sessions(all_: bool = False) -> list[dict]:
    out = []
    for p in sorted((STATE_DIR / "sessions").glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        jobs = list((data.get("jobs") or {}).values())
        if not all_ and not any(j["status"] != "closed" for j in jobs):
            continue
        out.append({"key": p.stem, "parent": data.get("parent") or {}, "jobs": jobs, "updated": data.get("updated", 0)})
    return out


def _fmt_tokens(tok: dict | None) -> str:
    total = (tok or {}).get("total") or 0
    if total <= 0:
        return ""
    if total < 1000:
        return str(total)
    return f"{total / 1000:.1f}".removesuffix(".0") + "k"


def render(sessions: list[dict]) -> str:
    if not sessions:
        return "No orchmcp jobs."
    now = time.time()
    lines = []
    for s in sessions:
        par = s["parent"]
        lines.append(f"{par.get('agent', 'agent')} {par.get('pane') or ''} {par.get('cwd', '')}{' on ' + par['machine'] if par.get('machine') else ''}  [{s['key'][:8]}]")
        total_tokens = cached_tokens = 0
        for j in sorted(s["jobs"], key=lambda j: int(j["id"][1:])):
            res = j.get("result") or {}
            age = ""
            if j["status"] in ("starting", "working", "question", "blocked") and j.get("started"):
                age = f"{int(now - j['started'])}s"
            elif res:
                age = f"{res.get('seconds', 0)}s"
            extra = res.get("final", "").strip().splitlines()[-1][:70] if j["status"] in ("done", "failed") and res.get("final") else ""
            if j["status"] == "question":
                qs = (j.get("question") or {}).get("questions") or [{}]
                extra = "? " + str(qs[0].get("question", ""))[:70]
            if j["status"] == "blocked":
                extra = "! answer the prompt in its pane"
            if j.get("error") and j["status"] in ("failed", "cancelled"):
                extra = j["error"].splitlines()[0][:70]
            tokens = res.get("tokens")
            if count := _fmt_tokens(tokens):
                total_tokens += tokens["total"]
                cached_tokens += tokens.get("cached") or 0
                extra = f"{extra}  {count} tok" if extra else f"{count} tok"
            mark = "" if j.get("delivered") or j["status"] not in ("done", "failed", "question", "blocked") else " *"
            lines.append(f"  {j['id']:<4} {j['status'] + mark:<11} {j.get('pane') or '-':<9} {age:>6}  "
                         f"{' '.join(x for x in (j.get('agent', 'dsh'), j.get('role')) if x and x != 'worker') + ('@' + j['machine'] if j.get('machine') else ''):<16} {j['task'].splitlines()[0][:50]:<50}  {extra}")
        if total := _fmt_tokens({"total": total_tokens}):
            cached = _fmt_tokens({"total": cached_tokens})
            lines.append(f"  total: {total} tok" + (f" (cached: {cached})" if cached else ""))
        lines.append("")
    lines.append("* = not yet collected by the requester")
    return "\n".join(lines)


def show_machines() -> int:
    from .config import load_config
    from .herdr import Herdr
    from .machines import known, offers, survey
    machines = known(load_config(), Herdr())
    if not machines:
        print("No other machines. Add one with: herdr machine add <ssh name>")
        return 0
    found = survey(machines, STATE_DIR)
    for name, r in found.items():
        print(f"{name}: " + (f"PROBLEM: {r['problem']}" if "problem" in r else
                             f"ready; orchmcp {r['version']}; agents: {offers(r) or 'none found'}" + (f"; default: {r['default']}" if r["default"] else "")))
    return 1 if any("problem" in r for r in found.values()) else 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="orchmcp", description="Other coding agents as workers in herdr panes, for agy, Claude Code / Codex over MCP.")
    ap.add_argument("--version", action="version", version=f"orchmcp {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("mcp", help="run the MCP server on stdio (what agy, Claude Code / Codex start)")
    sub.add_parser("setup", help="link orchmcp into ~/.local/bin and register it with agy, Claude Code and Codex")
    sub.add_parser("machines", help="check the other machines it can use")
    sub.add_parser("host", help="serve a requester on another machine (what its orchmcp starts here over SSH)")
    st = sub.add_parser("status", help="jobs of every requester session")
    st.add_argument("--all", action="store_true", help="include sessions whose jobs are all closed")
    st.add_argument("--json", action="store_true")
    w = sub.add_parser("watch", help="live job list (the herdr plugin pane)")
    w.add_argument("--every", type=float, default=2.0)
    args = ap.parse_args(argv)

    if args.cmd == "mcp":
        from .mcp import main as serve
        serve()
    elif args.cmd == "setup":
        from .setup import main as setup
        sys.exit(setup())
    elif args.cmd == "host":
        from .host import main as host
        host()
    elif args.cmd == "machines":
        sys.exit(show_machines())
    elif args.cmd == "status":
        s = load_sessions(args.all)
        print(json.dumps(s, indent=1) if args.json else render(s))
    elif args.cmd == "watch":
        try:
            while True:
                sys.stdout.write("\x1b[H\x1b[2J" + time.strftime("orchmcp  %H:%M:%S\n\n") + render(load_sessions()) + "\n")
                sys.stdout.flush()
                time.sleep(args.every)
        except KeyboardInterrupt:
            pass
