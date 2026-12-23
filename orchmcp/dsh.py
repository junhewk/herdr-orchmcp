"""dsh-tui adapter: drive a visible dsh-tui session without reading its screen.

Everything here uses what dsh-tui 0.21 already ships:

- input: the per-session inject socket `~/.dsh-tui/inject/<session>.sock` (NDJSON
  `prompt.append` + `command.execute prompt.submit`), listed with pid and cwd in
  `~/.dsh-tui/inject/servers.json`. Submitted text shows in the TUI like a typed prompt.
  It does not run slash commands, and it can't answer the question dialog.
- output: the session log `~/.dsh/sessions/<cwd-slug>/<session>/session.v4.jsonl.zstd`,
  written per event: turn/start, user/message, assistant/message, tool/call,
  tool/result, turn/end {reason}. The final answer is the last assistant text of a turn.
- questions: an `ask_user_question` tool/call without a tool/result. The dialog takes
  keys: arrows pick an option; text typed on the "Custom answer" row is free text.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

INJECT_DIR = Path.home() / ".dsh-tui" / "inject"
SERVERS_FILE = INJECT_DIR / "servers.json"
SESSIONS_DIR = Path.home() / ".dsh" / "sessions"
PROFILES_DIR = Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh") / "profiles"
TUI_BUNDLE = "@deepseek-harness-tui/dsh-tui"

# Tools whose calls change files; read-only and shell tools are not counted.
WRITE_TOOLS = {"edit", "write", "apply_patch"}


# -- discovery ------------------------------------------------------------------


def profiles() -> list[str]:
    """The dsh profiles that open dsh-tui. A profile is where dsh keeps its default model."""
    out = []
    for p in sorted(PROFILES_DIR.glob("*/package.json")):
        try:
            if TUI_BUNDLE in json.loads(p.read_text())["dsh"]["profile"]["bundles"]:
                out.append(p.parent.name)
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return out


def sessions_for_pids(pids: set[int]) -> list[dict]:
    """Inject records whose host process is one of `pids`, oldest first."""
    try:
        records = json.loads(SERVERS_FILE.read_text())
    except (OSError, ValueError):
        return []
    found = [r for r in records if isinstance(r, dict) and r.get("pid") in pids]
    return sorted(found, key=lambda r: r.get("startedAt", 0))


def find_log(session_id: str) -> Path | None:
    for p in SESSIONS_DIR.glob(f"*/{session_id}/session.v4.jsonl.zstd"):
        return p
    return None


# -- input ----------------------------------------------------------------------


def inject(socket_path: str, text: str, timeout: float = 5) -> None:
    """Submit `text` as the next prompt of the session behind `socket_path`."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(socket_path)
        s.sendall((json.dumps({"type": "prompt.append", "text": text}) + "\n").encode())
        s.sendall((json.dumps({"type": "command.execute", "command": "prompt.submit"}) + "\n").encode())
    finally:
        s.close()


def answer_keys(questions: list[dict], answers: list[str]) -> list[list[tuple[str, str]]]:
    """Key plan per question: ("keys", name) / ("text", s) steps for the dsh-tui question dialog.

    An answer that names an option (label, case-insensitive, or its 1-based number) is picked
    with arrow keys. Anything else goes on the "Custom answer" row below the options, so it is
    not recorded as the highlighted option. Multi-select questions always take free text, with
    the options spelled out: the worker would have to guess what a number meant.
    """
    plans = []
    for q, a in zip(questions, answers):
        options = [str(o.get("label", "")) for o in q.get("options") or []]
        idx = None if q.get("multi_select") else option_index(a, options)
        steps: list[tuple[str, str]] = [("keys", "down")] * (idx if idx is not None else len(options))
        if idx is None:
            steps.append(("text", spelled_out(a, options) if q.get("multi_select") else a))
        steps.append(("keys", "enter"))
        plans.append(steps)
    return plans


def option_index(answer: str, options: list[str]) -> int | None:
    a = answer.strip().lower()
    for i, label in enumerate(options):
        if a == label.strip().lower():
            return i
    if a.isdigit() and 1 <= int(a) <= len(options):
        return int(a) - 1
    return None


def spelled_out(answer: str, options: list[str]) -> str:
    """One or more options, comma-separated, by label or number, as their labels. Anything else stays as it is."""
    one = option_index(answer, options)
    picks = [one] if one is not None else [option_index(part, options) for part in answer.split(",") if part.strip()]
    return ", ".join(options[i] for i in dict.fromkeys(picks)) if picks and None not in picks else answer


# -- output ---------------------------------------------------------------------


class LogReader:
    """Re-reads a session log only when it changed on disk."""

    def __init__(self, path: Path):
        self.path = path
        self._stamp: tuple[float, int] | None = None
        self._events: list[dict] = []

    def events(self) -> list[dict]:
        try:
            st = os.stat(self.path)
        except OSError:
            return self._events
        stamp = (st.st_mtime, st.st_size)
        if stamp != self._stamp:
            self._events = read_events(self.path)
            self._stamp = stamp
        return self._events


def read_events(path: Path) -> list[dict]:
    # The writer may be mid-frame: take every complete line zstd gives us and ignore its exit code.
    p = subprocess.run(["zstd", "-dcq", str(path)], capture_output=True, timeout=30)
    out = []
    for line in p.stdout.decode("utf-8", "replace").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


@dataclass
class Turn:
    n: int
    prompt: str = ""
    final: str = ""
    ended: bool = False
    reason: str | None = None
    model: str = ""
    tool_calls: int = 0
    files: list[str] = field(default_factory=list)
    question: dict | None = None
    texts: list[str] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    started_at: float | None = None
    ended_at: float | None = None
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    steps: int = 0  # requests to the model, if the record tells them apart

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


def turns(events: list[dict]) -> dict[int, Turn]:
    """Fold session events into turns."""
    out: dict[int, Turn] = {}
    pending: dict[str, tuple[int, dict]] = {}  # ask_user_question calls without a result

    def turn(n) -> Turn:
        return out.setdefault(int(n), Turn(int(n)))

    current: Turn | None = None
    for e in events:
        kind = e.get("type")
        d = e.get("data") or {}
        if kind == "turn/start":
            current = turn(d.get("turn", 0))
            current.started_at = e.get("time")
        elif kind == "user/message":
            if current and (d.get("source") or {}).get("kind") == "user" and not current.prompt:
                current.prompt = _text(d.get("content"))
        elif kind in ("assistant/message", "turn/end"):
            t = turn(d.get("turn", current.n if current else 0))
            msg = d.get("message")
            if not isinstance(msg, dict):
                msg = {}
            if kind == "turn/end":
                t.ended = True
                t.reason = (d.get("reason") or {}).get("kind")
                t.ended_at = e.get("time")
            else:
                text = _text(msg.get("content"))
                if text:
                    t.final = text
                    t.texts.append(text)
                t.model = (msg.get("source") or {}).get("model") or t.model
            usage = d.get("usage") or msg.get("usage") or e.get("usage")
            t.input_tokens += _token_count(usage, "input_tokens", "inputTokens")
            t.cached_tokens += _token_count(usage, "cached_tokens", "cache_read_input_tokens", "cachedInputTokens")
            t.output_tokens += _token_count(usage, "output_tokens", "outputTokens")
        elif kind == "tool/call":
            t = turn(d.get("turn", current.n if current else 0))
            t.tool_calls += 1
            name = d.get("name", "")
            args = _json(d.get("arguments"))
            t.calls.append(_call_summary(name, args))
            if name in WRITE_TOOLS:
                for f in _touched(name, args):
                    if f not in t.files:
                        t.files.append(f)
            elif name == "ask_user_question":
                pending[d.get("callId", "")] = (t.n, args)
        elif kind == "tool/result":
            msg = d.get("message") or {}
            pending.pop(msg.get("toolCallId") or (msg.get("source") or {}).get("callId") or "", None)
    for call_id, (n, args) in pending.items():
        out[n].question = {"call": call_id, "questions": args.get("questions") or []}
    return out


def question_answer(events: list[dict], call_id: str) -> dict | None:
    """The recorded answer to one ask_user_question call, if any."""
    for e in reversed(events):
        if e.get("type") != "tool/result":
            continue
        msg = (e.get("data") or {}).get("message") or {}
        if msg.get("toolCallId") == call_id:
            return _json(_text(msg.get("content"))) or {"raw": _text(msg.get("content"))}
    return None


def _text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    parts = [b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(p for p in parts if p).strip()


def _token_count(usage, *keys: str) -> int:
    if isinstance(usage, dict):
        for key in keys:
            value = usage.get(key)
            if type(value) is int:
                return value
    return 0


def _json(s) -> dict:
    if isinstance(s, dict):
        return s
    try:
        v = json.loads(s or "{}")
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def _touched(name: str, args: dict) -> list[str]:
    if name in ("edit", "write"):
        return [args["file_path"]] if args.get("file_path") else []
    files = []
    for line in str(args.get("input", "")).splitlines():
        for tag in ("*** Add File:", "*** Update File:", "*** Delete File:", "*** Move to:"):
            if line.startswith(tag):
                files.append(line[len(tag):].strip())
    return files


def _call_summary(name: str, args: dict) -> str:
    for key in ("description", "file_path", "command", "pattern", "url", "name"):
        if args.get(key):
            return f"{name}: {str(args[key]).splitlines()[0][:100]}"
    return name


def wait_for(predicate, timeout: float, step: float = 0.5):
    end = time.time() + timeout
    while time.time() < end:
        v = predicate()
        if v:
            return v
        time.sleep(step)
    return None
