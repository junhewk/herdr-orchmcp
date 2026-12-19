"""Settings: defaults merged with ~/.config/orchmcp/config.toml."""

from __future__ import annotations

import copy
import os
import tomllib
from pathlib import Path

DEFAULTS: dict = {
    "worker": {
        # Worker launch command; orchmcp appends `-- <prompt>`.
        "command": ["dsh-tui"],
        # The dsh-orchmcp plugin: "auto" uses the one installed in the dsh-tui profile, or else a checkout
        # next to this one; or give a checkout's path, used when none is installed; "" turns it off.
        "plugin": "auto",
        # Worker panes open at once. More delegates queue; finished, collected workers are closed to make room.
        "max_live": 4,
        # Panes per herdr tab before a new `orchmcp` tab is opened.
        "per_tab": 4,
        # Give up if the worker's session hasn't appeared after this long.
        "start_timeout_s": 90,
    },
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
            if isinstance(values, dict) and section in cfg:
                cfg[section].update(values)
    return cfg
