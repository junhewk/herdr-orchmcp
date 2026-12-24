"""Settings: defaults merged with ~/.config/orchmcp/config.toml."""

from __future__ import annotations

import copy
import os
from pathlib import Path

from .compat import tomllib

DEFAULTS: dict = {
    "worker": {
        # Who takes a job when neither the call nor its role names an agent. Empty: the only one installed, or
        # else the requester has to name one.
        "agent": "",
        "lean": True,
        "max_reuses": 3,
        # Fresh sessions one task may go through at `max_steps` before it comes back unfinished.
        "max_sessions": 8,
        # Worker panes open at once. More delegates queue; finished, collected workers are closed to make room.
        "max_live": 4,
        # Where worker panes open: "here", in the requester's own tab as long as there is room, or "tab", in one of their own.
        "place": "here",
        # Panes per herdr tab before another one is opened.
        "per_tab": 4,
        # Give up if the worker's session hasn't appeared after this long.
        "start_timeout_s": 90,
    },
    # Per agent: command, args (always added), read_only_args (added for planner and reviewer), model, effort,
    # data_dir (where it keeps its sessions, if moved). A new name needs `kind`: one of these, or any agent herdr knows.
    # lean_args (added unless the job asks for `full_tools`) and max_steps (then the job goes on in a fresh session)
    # keep sessions small, as every step sends the whole session again. So far only claude's steps are counted.
    "agents": {
        # accept-edits asks before every command; auto runs them in agy's sandbox and only asks about risky ones.
        "agy": {"args": ["--mode", "auto", "--no-server"]},
        # "auto": Claude Code judges each action itself; only risky ones stop for the user.
        "claude": {"args": ["--permission-mode", "auto", "--disallowedTools", "AskUserQuestion,EnterPlanMode,Agent"],
                   "read_only_args": ["--disallowedTools", "Edit,Write,NotebookEdit"],
                   "lean_args": ["--strict-mcp-config", "--disable-slash-commands", "--tools", "Bash,Read,Edit,Write"],
                   "max_steps": 15},
        "codex": {"read_only_args": ["--sandbox", "read-only", "--ask-for-approval", "never"]},
        "dsh": {"command": ["dsh-tui"]},
        "hermes": {"command": ["hermes", "chat"], "args": ["--source", "tool"]},
        "opencode": {"read_only_args": ["--agent", "plan"]},
        "pi": {"read_only_args": ["--exclude-tools", "edit,write"]},
    },
    # Per role: agent, machine, model, effort (empty: the worker's), read_only, share_conversation, result_chars (as
    # [result] chars, for this role), instructions. Add your own the same way.
    "roles": {
        "worker": {},
        "planner": {"read_only": True, "instructions": (
            "Plan the requested work in read-only mode. Give concise numbered steps as `file: change + check`. "
            "Include essential constraints and mark dependencies and parallel steps. Skip prose essays.")},
        "reviewer": {"read_only": True, "share_conversation": False, "instructions": (
            "You are the reviewer. Stay read-only. If no diff is given, run `git status` and `git diff`. "
            "This is the only review of this change, so report everything that matters now, worst first, as "
            "`file:line - what breaks, with the input or step that shows it -> fix`. Leave out style, naming, wishes and what the "
            "change didn't touch. Finding nothing is a good result. Add a one-line check summary. "
            "End with `VERDICT: approve` or, only if something breaks, `VERDICT: changes needed`.")},
    },
    # Other machines, by name: ssh (default: the name), session (herdr's), command (how to start orchmcp there),
    # enabled. Those saved in herdr (`herdr machine add`) are known without an entry here.
    "machines": {},
    "context": {
        # Hand workers a digest of the requester's recent conversation.
        "share_conversation": False,
        # How far back the digest goes. Messages in it are whole.
        "conversation_chars": 1500,
        # Caps on the patch and on each dependency result copied into a brief. 0: none, they are passed on whole.
        "diff_chars": 0,
        "dependency_chars": 0,
    },
    "result": {
        # Cap on the final message `wait` returns. 0: none, it is passed on whole.
        "chars": 0,
    },
    "wake": {
        # Prompt the requester's pane (herdr agent prompt) when results arrive and nobody is waiting.
        "enabled": True,
        # Let results from parallel workers bunch up before waking.
        "delay_s": 3,
    },
}

CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "orchmcp" / "config.toml"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "orchmcp"
MAX_WAIT_S = 1500  # Claude Code gives up on a call after 1800 s without an answer or progress; answer well before that


def load_config(path: str | Path | None = None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    p = Path(path) if path else CONFIG_PATH
    if p.exists():
        with open(p, "rb") as f:
            user = tomllib.load(f)
        for section, values in user.items():
            if not isinstance(values, dict) or section not in cfg:
                continue
            for key, v in values.items():
                if section in ("agents", "roles", "machines") and isinstance(v, dict):
                    cfg[section].setdefault(key, {}).update(v)
                else:
                    cfg[section][key] = v
        old = cfg["worker"].pop("command", None)  # where dsh-tui's was before v0.7
        if old is not None and "command" not in user.get("agents", {}).get("dsh", {}):
            cfg["agents"]["dsh"]["command"] = old
    return cfg
