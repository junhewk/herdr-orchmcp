"""The companion dsh plugin (dsh-orchmcp): answer a worker's questions and follow its
turns over a socket.

Optional. Installed in the dsh-tui profile, it is loaded by every dsh-tui but only acts in our
workers. Otherwise, when a checkout is found, workers start with `dsh-tui --patch <overlay>`,
which loads it for that worker only. Either way each worker gets its own socket path in
ORCHMCP_SOCKET. Without the plugin, answers are typed into the dialog (dsh.answer_keys).
"""

from __future__ import annotations

import json
import os
import socket
from pathlib import Path

PROTOCOL = 1
SOCKET_ENV = "ORCHMCP_SOCKET"
LAUNCHERS = {"dsh-tui", "dst"}
SIBLING = Path(__file__).resolve().parents[2] / "dsh-orchmcp"
PROFILE = Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh") / "profiles" / "dsh-tui" / "package.json"


class Unavailable(Exception):
    """No usable plugin in this worker, and nothing was answered: typing the answer is safe."""


class NoSession(Unavailable):
    """The plugin is there, but this session is not live in it right now."""


class Refused(Exception):
    """The plugin did not take the answer, or may have: typing it could land somewhere else."""


def installed() -> bool:
    """Whether dsh-tui loads the plugin by itself; an overlay would then load it twice."""
    try:
        return "dsh-orchmcp" in json.loads(PROFILE.read_text())["dsh"]["profile"]["bundles"]
    except (OSError, ValueError, KeyError, TypeError):
        return False


def find(setting: str) -> Path | None:
    """The plugin's entry file. `auto`: a dsh-orchmcp checkout next to this one; empty: off."""
    if not setting:
        return None
    root = SIBLING if setting == "auto" else Path(setting).expanduser()
    entry = root / "index.js" if root.is_dir() else root
    return entry.resolve() if entry.is_file() else None


def with_overlay(command: list[str], overlay: Path) -> list[str] | None:
    """`command` with the overlay as dsh-tui's first option, where its launcher looks for it."""
    for i, arg in enumerate(command):
        if os.path.basename(arg) in LAUNCHERS:
            return [*command[:i + 1], "--patch", str(overlay), *command[i + 1:]]
    return None


def write_overlay(path: Path, entry: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(f"- insert:\n    - id: orchmcp\n      name: {json.dumps(str(entry))}\n")
    os.replace(tmp, path)
    return path


def new_socket(path: Path) -> Path:
    """A free socket path. A worker whose pane was closed never removes its own."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.unlink(missing_ok=True)
    return path


def to_answer(question: dict, text: str) -> dict:
    """What the requester wrote, as selected options or free text.

    Options go by label (any case) or 1-based number. A multi-select question also takes
    several, separated by commas; if any part is not an option, it is all free text.
    """
    labels = [str(o.get("label", "")) for o in question.get("options") or []]
    one = option_index(text, labels)
    if one is not None:
        return {"selected": [labels[one]]}
    if question.get("multi_select"):
        picks = [option_index(part, labels) for part in text.split(",") if part.strip()]
        if picks and None not in picks:
            return {"selected": [labels[i] for i in dict.fromkeys(picks)]}
    return {"selected": [], "custom": text}


def option_index(answer: str, options: list[str]) -> int | None:
    a = answer.strip().lower()
    for i, label in enumerate(options):
        if a == label.strip().lower():
            return i
    if a.isdigit() and 1 <= int(a) <= len(options):
        return int(a) - 1
    return None


def _request(path: str, msg: dict, timeout: float) -> dict:
    """One NDJSON message over the plugin's socket; the reply object, or why there is none."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    with s:
        try:
            s.connect(path)
        except OSError as e:
            raise Unavailable(str(e)) from e
        try:
            s.sendall((json.dumps(msg) + "\n").encode())
            with s.makefile("r", encoding="utf-8") as f:
                reply = json.loads(f.readline())
        except (OSError, ValueError) as e:
            raise Refused(f"no reply from the worker's plugin ({e})") from e
    if not isinstance(reply, dict):
        raise Refused("the worker's plugin did not reply with a JSON object")
    return reply


def answer(path: str, questions: list[dict], answers: list[str], timeout: float = 5) -> None:
    msg = {
        "v": PROTOCOL, "op": "answer",
        "questions": [{"id": q.get("id"), "question": q.get("question")} for q in questions],
        "answers": [to_answer(q, a) for q, a in zip(questions, answers)],
    }
    reply = _request(path, msg, timeout)
    if reply.get("ok"):
        return
    if reply.get("code") in ("version", "unsupported"):
        raise Unavailable(reply.get("error", ""))
    raise Refused(reply.get("error", "refused"))


def events(path: str, session: str, after: int, timeout: float = 2) -> tuple[list[dict], int]:
    """(events since `after`, the `after` to send next time), from the worker's plugin."""
    msg = {"v": PROTOCOL, "op": "events", "session": session, "after": after}
    try:
        reply = _request(path, msg, timeout)
    except Refused as e:
        raise Unavailable(str(e)) from e
    if not reply.get("ok"):
        if reply.get("code") == "no-session":
            raise NoSession(reply.get("error", ""))
        raise Unavailable(reply.get("error") or f"refused with code {reply.get('code')!r}")
    ev, nxt = reply.get("events"), reply.get("next")
    if not isinstance(ev, list) or not isinstance(nxt, int):
        raise Unavailable("the worker's plugin replied with a malformed events payload")
    return ev, nxt
