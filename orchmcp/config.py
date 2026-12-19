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
        # Worker panes open at once. More delegates queue; finished, collected workers are closed to make room.
        "max_live": 4,
        # Panes per herdr tab before a new `orchmcp` tab is opened.
        "per_tab": 4,
        # Give up if the worker's session hasn't appeared after this long.
        "start_timeout_s": 90,
    },
    # Per agent: command, args (always added), read_only_args (added for planner and reviewer), model, effort,
    # data_dir (where it keeps its sessions, if moved). A new name needs `kind`: one of these, or any agent herdr knows.
    "agents": {
        "agy": {"args": ["--mode", "accept-edits"]},
        # "auto": Claude Code judges each action itself; only risky ones stop for the user.
        "claude": {"args": ["--permission-mode", "auto", "--disallowedTools", "AskUserQuestion,EnterPlanMode"],
                   "read_only_args": ["--disallowedTools", "Edit,Write,NotebookEdit"]},
        "codex": {"read_only_args": ["--sandbox", "read-only", "--ask-for-approval", "never"]},
        # plugin: dsh-orchmcp. "auto" uses the one installed in the dsh-tui profile, or else a checkout next to this
        # one; or give a checkout's path, used when none is installed; "" turns it off.
        "dsh": {"command": ["dsh-tui"], "plugin": "auto"},
        "hermes": {"command": ["hermes", "chat"], "args": ["--source", "tool"]},
        "opencode": {"read_only_args": ["--agent", "plan"]},
        "pi": {"read_only_args": ["--exclude-tools", "edit,write"]},
    },
    # Per role: agent, machine, model, effort (empty: the worker's), read_only, share_conversation, result_chars (cap on
    # what `wait` returns), instructions. Add your own the same way. The reviewer does not see the requester's conversation, so that it judges the work and not the story.
    "roles": {
        "worker": {},
        "planner": {"read_only": True, "result_chars": 12000, "instructions": """\
You are the planner. Do not change any files; read whatever you need and work out how the task should be done.
Your final message is the plan, for the requester and the workers who will carry it out:
- The approach in a few sentences, and why, where there was a real choice.
- Numbered steps. Write each so a worker who sees nothing else can do it: goal, files, constraints, how to check it.
  Say which steps depend on others and which can run in parallel without touching the same files.
- Risks, and decisions that are the requester's to make."""},
        "reviewer": {"read_only": True, "share_conversation": False, "result_chars": 12000, "instructions": """\
You are the reviewer. Do not change any files. Review the work named in the task; if no diff is included below, start
with `git status` and `git diff`. Read the surrounding code, and run tests or small checks to confirm what you suspect.
Your final message is the review:
- Findings, worst first: file:line, what goes wrong and when, how to fix it. Only real problems, not taste.
- What you checked and how, and what you could not check.
- Last line: `VERDICT: approve` or `VERDICT: changes needed`."""},
    },
    # Other machines, by name: ssh (default: the name), session (herdr's), command (how to start orchmcp there),
    # enabled. Those saved in herdr (`herdr machine add`) are known without an entry here.
    "machines": {},
    "context": {
        # Hand workers a digest of the requester's recent conversation.
        "share_conversation": True,
        "conversation_chars": 6000,
        "diff_chars": 20000,
        # Cap on each dependency result copied into a brief.
        "dependency_chars": 8000,
    },
    "result": {
        # Cap on the final message `wait` returns; `result` gives the rest.
        "chars": 4000,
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
        for key in ("command", "plugin"):  # where dsh-tui's settings were before v0.7
            old = cfg["worker"].pop(key, None)
            if old is not None and key not in user.get("agents", {}).get("dsh", {}):
                cfg["agents"]["dsh"][key] = old
    return cfg
