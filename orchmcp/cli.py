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


def render(sessions: list[dict]) -> str:
    if not sessions:
        return "No orchmcp jobs."
    now = time.time()
    lines = []
    for s in sessions:
        par = s["parent"]
        lines.append(f"{par.get('agent', 'agent')} {par.get('pane') or ''} {par.get('cwd', '')}  [{s['key'][:8]}]")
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
            mark = "" if j.get("delivered") or j["status"] not in ("done", "failed", "question", "blocked") else " *"
            lines.append(f"  {j['id']:<4} {j['status'] + mark:<11} {j.get('pane') or '-':<9} {age:>6}  "
                         f"{' '.join(x for x in (j.get('agent', 'dsh'), j.get('role')) if x and x != 'worker'):<16} {j['task'].splitlines()[0][:50]:<50}  {extra}")
        lines.append("")
    lines.append("* = not yet collected by the requester")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="orchmcp", description="Other coding agents as workers in herdr panes, for Claude Code / Codex over MCP.")
    ap.add_argument("--version", action="version", version=f"orchmcp {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("mcp", help="run the MCP server on stdio (what Claude Code / Codex start)")
    sub.add_parser("setup", help="link orchmcp into ~/.local/bin and register it with Claude Code and Codex")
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
