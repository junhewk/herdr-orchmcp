"""Worker agents: how each one is started, followed, prompted and interrupted.

Herdr runs and prompts them all the same way. What differs is where an agent records its session,
which is where the exact final message, the changed files and the end of a turn come from:

- claude    ~/.claude/projects/*/<id>.jsonl, under a session id we choose
- pi        ~/.pi/agent/sessions/*/*_<id>.jsonl, likewise
- codex     ~/.codex/sessions/**/rollout-*.jsonl, found by the job's marker in its first prompt
- opencode  ~/.local/share/opencode/opencode.db, found by the marker
- hermes    ~/.hermes/state.db, found by the marker (herdr shows it idle while it works)

Any other agent herdr can start (agy, cursor, copilot, ...) writes its report to a file instead.
dsh-tui has its own ways in: dsh.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from . import context
from .compat import tomllib
from .dsh import Turn, _json, _touched, profiles
from .herdr import Herdr, HerdrError

# `herdr agent start --kind`, herdr 0.9.5
HERDR_KINDS = ("pi", "claude", "codex", "gemini", "cursor", "devin", "agy", "cline", "omp", "mastracode", "opencode",
               "copilot", "kimi", "kiro", "droid", "amp", "grok", "hermes", "kilo", "qodercli", "qwen", "letta", "maki", "muse")
ALIASES = {"dsh-tui": "dsh", "claude-code": "claude", "claude code": "claude", "antigravity": "agy", "antigravity-cli": "agy"}

ASK = ("Only if you can't go on without a decision from the requester: end your turn with a final message that starts with"
       " `QUESTION:` and gives the question and the options. The answer arrives as your next message. If you have no"
       " question, don't mention it.")
GIVE_UP = ("If you could not do the task, start your final message with `FAILED:` and say why. Finished work with bad"
           " results (a test that fails, a problem you found) is not a failure: just report it.")
_QUESTION = re.compile(r"^\W*QUESTION\W{0,3}:[\s*_]*", re.I)
_FAILED = re.compile(r"^\W*FAILED\W{0,3}:")


def gave_up(final: str) -> bool:
    return bool(_FAILED.match(final or ""))


def question_in(final: str) -> str | None:
    m = _QUESTION.match(final or "")
    q = final[m.end():].strip() if m else ""
    return q if q and not re.match(r"(none|no|n/a|nothing)\b[^?]*$", q.splitlines()[0], re.I) else None


class StartFailed(RuntimeError):
    pass


class Worker:
    """One kind of agent. `job` is the Manager's record; `state` is herdr's word for the pane, if known."""

    watch_blocked = True   # herdr's `blocked` means a prompt only the user should answer
    native_questions = False
    ask = ASK
    prompt_flag = "--"
    model_flags: tuple[str, ...] | None = None   # "{}" is replaced by the value
    effort_flags: tuple[str, ...] | None = None
    interrupt_keys: tuple[str, ...] = ("esc",)

    def __init__(self, h: Herdr, name: str, spec: dict):
        self.h, self.name, self.spec = h, name, spec
        self._cache: dict[tuple, tuple] = {}

    # -- start --------------------------------------------------------------------

    def command(self, job: dict) -> list[str]:
        out = [*(self.spec.get("command") or [self.name]), *(self.spec.get("args") or [])]
        for what, flags in (("model", self.model_flags), ("effort", self.effort_flags)):
            if job.get(what):
                out += [f.replace("{}", job[what]) for f in flags or ()]
        if job.get("read_only"):
            out += self.spec.get("read_only_args") or []
        return out

    def supports(self, what: str) -> bool:
        return bool({"model": self.model_flags, "effort": self.effort_flags}[what])

    def models(self) -> list[str] | None:
        """The only names `model` can have, or None if just the agent knows."""
        return None

    def prepare(self, job: dict) -> tuple[list[str], dict]:
        """The command, and environment for its pane."""
        return self.command(job), {}

    def start(self, job: dict, command: list[str], brief: Path, inline: bool) -> None:
        prompt = f'"$(cat {shlex.quote(str(brief))})"' if inline else shlex.quote(self.pointer(job, brief))
        self.h.run(job["pane"], f"{shlex.join([*command, self.prompt_flag])} {prompt}")

    def pointer(self, job: dict, brief: Path) -> str:
        return (f"[{marker(job)}] Read the file {brief} first: it holds your task, its context, and how to report back."
                " Then do the task.")

    def report_note(self, job: dict) -> list[str]:
        return []

    # -- follow -------------------------------------------------------------------

    def find(self, job: dict, state: str | None) -> dict | None:
        """{"session", "record"} once the worker's session exists."""
        raise NotImplementedError

    def turns(self, job: dict, state: str | None = None) -> dict[int, Turn]:
        rec = job.get("record")
        if not rec:
            return {}
        stamp = _stamp(rec)
        key = (rec, job["session"])  # one database holds many sessions
        hit = self._cache.get(key)
        if not hit or hit[0] != stamp:
            hit = self._cache[key] = (stamp, self.read(job, rec))
        return hit[1]

    def read(self, job: dict, record: str) -> dict[int, Turn]:
        raise NotImplementedError

    # -- input --------------------------------------------------------------------

    def send(self, job: dict, text: str) -> None:
        self.h.prompt(job["pane"], text)

    def interrupt(self, job: dict) -> None:
        for i, key in enumerate(self.interrupt_keys):
            if i:
                time.sleep(0.4)
            self.h.keys(job["pane"], key)

    def closed(self, job: dict, last: bool) -> None:
        """Its pane was closed; `last` if no other open job works in that folder."""

    def home(self, env: str, default: str) -> Path:
        """The agent's data folder: `data_dir` in its settings, its own variable, or its default."""
        return Path(self.spec.get("data_dir") or os.environ.get(env) or Path.home() / default).expanduser()


class Claude(Worker):
    model_flags = ("--model", "{}")
    effort_flags = ("--effort", "{}")
    writes = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}

    def command(self, job):
        return [*super().command(job), "--session-id", job["uid"]]

    def find(self, job, state):
        p = next(self.home("CLAUDE_CONFIG_DIR", ".claude").glob(f"projects/*/{job['uid']}.jsonl"), None)
        return {"session": job["uid"], "record": str(p)} if p else None

    def turns(self, job, state=None):
        # A stop hook can send a finished worker back to work, so while it is busy only Claude's own end mark counts.
        ts = super().turns(job, state)
        if ts and state == "working" and ts[max(ts)].reason == "answered":
            last = Turn(**{**ts[max(ts)].__dict__, "ended": False, "reason": None})
            return {**ts, last.n: last}
        return ts

    def read(self, job, record):
        f = Fold()
        for e in _rows(record):
            if e.get("isSidechain") or e.get("isMeta") or e.get("isCompactSummary"):
                continue
            kind = e.get("type")
            content = (e.get("message") or {}).get("content")
            blocks = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
            text = _join(blocks)
            if kind == "user":
                for b in blocks:
                    if b.get("type") == "tool_result" and b.get("is_error"):
                        f.failed(b.get("tool_use_id"))
                if any(b.get("type") == "tool_result" for b in blocks) and not text:
                    continue
                if text.startswith("[Request interrupted"):
                    f.end("interrupted")
                elif text and not re.match(r"<(system-reminder|command-|local-command|bash-|user-prompt-submit-hook)", text):
                    f.begin(text)
            elif kind == "assistant":
                f.say(text, (e.get("message") or {}).get("model"))
                for b in blocks:
                    if b.get("type") == "tool_use":
                        f.call(b.get("name", ""), b.get("input") or {}, (b.get("input") or {}).get(self.writes.get(b.get("name"), "")), b.get("id"))
                if e.get("isApiErrorMessage"):
                    f.end("error")
                elif text and (e.get("message") or {}).get("stop_reason") not in (None, "tool_use", "pause_turn"):
                    f.end("answered")
            elif kind == "system" and e.get("subtype") == "turn_duration":
                f.end("completed", only_if=("answered",))
        return f.out


class Codex(Worker):
    model_flags = ("-m", "{}")
    effort_flags = ("-c", 'model_reasoning_effort="{}"')

    def command(self, job):
        out = super().command(job)
        # Codex hides the pane's environment from MCP servers; tell its orchmcp that it is inside a worker.
        try:
            cfg = tomllib.loads((self.home("CODEX_HOME", ".codex") / "config.toml").read_text())
            if "orchmcp" in (cfg.get("mcp_servers") or {}):
                out += ["-c", f'mcp_servers.orchmcp.env.ORCHMCP_JOB="{job["id"]}"']
        except (OSError, ValueError, TypeError):
            pass
        return out

    def find(self, job, state):
        for p in sorted(self.home("CODEX_HOME", ".codex").glob("sessions/*/*/*/rollout-*.jsonl"), reverse=True)[:40]:
            try:
                if p.stat().st_mtime < job["started"] - 5:
                    continue
                with p.open(errors="replace") as fh:
                    if any('"UserMessage"' in line and marker(job) in line for line in fh):
                        return {"session": p.stem[-36:], "record": str(p)}
            except OSError:
                continue
        return None

    def read(self, job, record):
        f, error = Fold(), ""
        for e in _rows(record):
            p = e.get("payload")
            if not isinstance(p, dict):
                continue
            if e.get("type") == "turn_context":
                f.say("", p.get("model"))
            if e.get("type") != "event_msg":
                continue
            kind, item = p.get("type"), p.get("item") or {}
            if kind == "task_started":
                f.begin("")
                error = ""
            elif kind == "item_completed" and item.get("type") == "UserMessage":
                if f.cur and not f.cur.prompt:
                    f.cur.prompt = _join(item.get("content"))
            elif kind == "item_completed" and item.get("type") == "AgentMessage":
                f.say(_join(item.get("content")))
            elif kind == "item_completed" and item.get("type") == "FileChange":
                done = item.get("status") in (None, "completed")
                for path in item.get("changes") or {}:
                    f.call("edit" if done else "failed edit", {"file_path": path}, path if done else None)
            elif kind == "item_completed" and item.get("type") == "CommandExecution":
                f.call("shell", {"command": (item.get("command") or [""])[-1]})
            elif kind == "item_completed" and item.get("type") != "Reasoning":
                f.call(str(item.get("type")), {})
            elif kind == "error":
                error = str(p.get("message") or "error")
            elif kind == "task_complete":
                f.say(p.get("last_agent_message") or "", again=False)
                if error and not p.get("last_agent_message"):
                    f.say(error)
                f.end("error" if error and not p.get("last_agent_message") else "completed")
            elif kind == "turn_aborted":
                f.end(p.get("reason") or "interrupted")
        return f.out


class Pi(Worker):
    model_flags = ("--model", "{}")
    effort_flags = ("--thinking", "{}")
    ends = {"stop": "completed", "length": "length", "error": "error", "aborted": "interrupted"}

    def command(self, job):
        return [*super().command(job), "--session-id", job["uid"]]

    def find(self, job, state):
        p = next(self.home("PI_CODING_AGENT_DIR", ".pi/agent").glob(f"sessions/*/*_{job['uid']}.jsonl"), None)
        return {"session": job["uid"], "record": str(p)} if p else None

    def read(self, job, record):
        f = Fold()
        for e in _rows(record):
            m = e.get("message") or {}
            if e.get("type") != "message":
                continue
            if m.get("role") == "user":
                f.begin(_join(m.get("content")))
            elif m.get("role") == "assistant":
                f.say(_join(m.get("content")) or m.get("errorMessage") or "", m.get("model"))
                for b in m.get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "toolCall":
                        args = _json(b.get("arguments"))
                        f.call(b.get("name", ""), args, args.get("path") if b.get("name") in ("edit", "write") else None, b.get("id"))
                if m.get("stopReason") in self.ends:
                    f.end(self.ends[m["stopReason"]])
            elif m.get("role") == "toolResult" and m.get("isError"):
                f.failed(m.get("toolCallId"))
        return f.out


class OpenCode(Worker):
    prompt_flag = "--prompt"
    model_flags = ("--model", "{}")
    interrupt_keys = ("esc", "esc")

    def db(self) -> Path:
        base = self.spec.get("data_dir") or Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "opencode"
        return Path(base).expanduser() / "opencode.db"

    def find(self, job, state):
        row = _query(self.db(), "select p.session_id from part p join session s on s.id = p.session_id where s.parent_id is null"
                     " and p.time_created >= ? and instr(p.data, ?) order by p.time_created limit 1",
                     ((job["started"] - 5) * 1000, marker(job)))
        return {"session": row[0][0], "record": str(self.db())} if row else None

    def read(self, job, record):
        f, parts = Fold(), {}
        for mid, data in _query(record, "select message_id, data from part where session_id = ? order by id", (job["session"],)):
            parts.setdefault(mid, []).append(_json(data))
        for mid, data in _query(record, "select id, data from message where session_id = ? order by time_created, id", (job["session"],)):
            m, ps = _json(data), parts.get(mid, [])
            text = _join(p for p in ps if not p.get("synthetic"))
            if m.get("role") == "user":
                f.begin(text)
                continue
            f.say(text, m.get("modelID"))
            for p in ps:
                if p.get("type") == "tool":
                    args = _json((p.get("state") or {}).get("input"))
                    if (p.get("state") or {}).get("status") == "error":
                        f.call(p.get("tool", ""), args)
                        continue
                    f.call(p.get("tool", ""), args, args.get("filePath") if p.get("tool") in ("edit", "write") else
                           _touched("apply_patch", {"input": args.get("patchText", "")}) if p.get("tool") == "apply_patch" else None)
            err = m.get("error") or {}
            if err:
                aborted = err.get("name") == "MessageAbortedError"
                if not aborted:
                    f.say(str((err.get("data") or {}).get("message") or err.get("name")))
                f.end("interrupted" if aborted else "error")
            elif m.get("finish") not in (None, "tool-calls") and (m.get("time") or {}).get("completed"):
                f.end("completed" if m["finish"] == "stop" else m["finish"])
        return f.out


class Hermes(Worker):
    prompt_flag = "-q"
    model_flags = ("-m", "{}")
    effort_flags = ("--reasoning", "{}")
    interrupt_keys = ("ctrl+c",)

    def db(self) -> Path:
        return self.home("HERMES_HOME", ".hermes") / "state.db"

    def find(self, job, state):
        row = _query(self.db(), "select session_id from messages where role = 'user' and timestamp >= ? and instr(content, ?)"
                     " order by id limit 1", (job["started"] - 5, marker(job)))
        return {"session": row[0][0], "record": str(self.db())} if row else None

    def read(self, job, record):
        f = Fold()
        model = _query(record, "select model from sessions where id = ?", (job["session"],))
        for role, content, calls, finish, call_id in _query(
                record, "select role, content, tool_calls, finish_reason, tool_call_id from messages where session_id = ?"
                " and (active = 1 or compacted = 1) and _compressed_summary = 0 order by id",  # compaction copies the rows it keeps
                (job["session"],)):
            if role == "tool" and _json(content).get("error"):
                f.failed(call_id)
            elif role == "user":
                f.begin(content or "")
            elif role == "assistant":
                f.say(content or "", model[0][0] if model else "")
                try:
                    calls = json.loads(calls or "[]")
                except ValueError:
                    calls = []
                for c in calls:
                    name, args = (c.get("function") or {}).get("name", ""), _json((c.get("function") or {}).get("arguments"))
                    f.call(name, args, args.get("path") if name in ("write_file", "patch") else None, c.get("id"))
                if finish and finish != "tool_calls":
                    f.end("completed" if finish == "stop" else finish)
        return f.out


class Reporter(Worker):
    """Any other agent herdr can start. Its report comes back through a file; changed files are not known."""

    NO_REPORT_S = 45  # idle without a report and nothing moving on its screen for this long: something went wrong
    START_TRIES = 4

    def __init__(self, h, name, spec, kind: str, clock=time.time):
        super().__init__(h, name, spec)
        self.kind, self.clock = kind, clock
        self._starting: dict[str, object] = {}
        if kind == "agy":
            self.model_flags, self.effort_flags = ("--model", "{}"), ("--effort", "{}")

    def command(self, job):
        return super().command(job)[len(self.spec.get("command") or [self.name]):]  # herdr knows the executable

    def start(self, job, command, brief, inline):
        job["reports"] = {"turn": 1, "done": [], "prompted": False, "quiet": None, "brief": str(brief), "args": command, "tries": 0}

    def find(self, job, state):
        r = job["reports"]
        p = self._starting.get(job["id"])
        if state in ("idle", "done") and (p is None or p.poll() is not None):  # herdr is done making sure it is ready
            self._starting.pop(job["id"], None)
            r.update(prompted=True, quiet=None)
            self.h.prompt(job["pane"], self.pointer(job, Path(r["brief"])))
            return {"session": job["uid"], "record": None}
        if state is None and (p is None or p.poll() is not None):  # the new pane's shell may not be ready at first
            if r["tries"] >= self.START_TRIES:
                raise StartFailed(f"herdr could not start {self.kind}")
            r["tries"] += 1
            self._starting[job["id"]] = self.h.start_agent(job["pane"], f"orchmcp-{job['uid'][:8]}", self.kind, r["args"])
        return None

    def path(self, job: dict, turn: int) -> Path:
        return Path(job["cwd"]) / ".orchmcp" / "reports" / f"{job['uid'][:8]}-{turn}.md"

    def report_note(self, job):
        return self._note(job, 1)

    def _note(self, job: dict, turn: int) -> list[str]:
        p = self.path(job, turn)
        p.parent.mkdir(parents=True, exist_ok=True)
        if root := context.git_root(job["cwd"]):
            context.exclude_from_git(root)
        return [f"- Write that final message to the file {p} as the very last thing you do. That file is how the requester"
                " gets it; writing it is always allowed, and it tells the requester that you are finished."]

    def send(self, job, text):
        r = job["reports"]
        if r["turn"] not in [d[0] for d in r["done"]]:  # cancelled; a late report must not count for the next turn
            r["done"].append([r["turn"], "", "interrupted"])
            self.path(job, r["turn"]).unlink(missing_ok=True)
        self.h.prompt(job["pane"], text + "\n\n" + self._note(job, r["turn"] + 1)[0][2:])
        r.update(turn=r["turn"] + 1, quiet=None)

    def turns(self, job, state=None):
        r = job["reports"]
        if state in ("idle", "done") and r["turn"] not in [d[0] for d in r["done"]]:
            p = self.path(job, r["turn"])
            try:
                text = p.read_text(errors="replace").strip()
            except OSError:
                text = ""
            if text:
                r["done"].append([r["turn"], text, "completed"])
                p.unlink(missing_ok=True)
            else:  # herdr can take a working agent for an idle one, so look at the screen too
                screen = hashlib.sha1(self.h.read(job["pane"]).encode()).hexdigest()
                if r["quiet"] is None or r["quiet"][0] != screen:
                    r["quiet"] = [screen, self.clock()]
                elif self.clock() - r["quiet"][1] > self.NO_REPORT_S:
                    r["done"].append([r["turn"], "", "no report"])
        elif state:
            r["quiet"] = None
        out = {n: Turn(n, final=text, ended=True, reason=why, texts=[text]) for n, text, why in r["done"]}
        out.setdefault(r["turn"], Turn(r["turn"]))
        return out

    def closed(self, job, last):
        d = self.path(job, 0).parent
        for p in d.glob(f"{job['uid'][:8]}-*.md"):
            p.unlink(missing_ok=True)
        for p in (d, d.parent) if last else ():
            try:
                p.rmdir()  # only if nothing else is in it
            except OSError:
                break


KINDS = {"claude": Claude, "codex": Codex, "pi": Pi, "opencode": OpenCode, "hermes": Hermes}


def make(h: Herdr, name: str, spec: dict, clock=time.time) -> Worker | None:
    kind = spec.get("kind") or name
    if kind in KINDS and spec.get("record", True):
        return KINDS[kind](h, name, spec)
    return Reporter(h, name, spec, kind, clock) if kind in HERDR_KINDS else None


def available(cfg: dict) -> list[str]:
    """Agents whose command is on PATH, for the tool description."""
    return [name for name in cfg["agents"] if installed(cfg, name)]


def dsh_profiles(cfg: dict) -> list[str]:
    """What `model` can be for dsh, if there is a choice."""
    found = profiles() if "dsh" in available(cfg) else []
    return found if len(found) > 1 else []


def installed(cfg: dict, name: str) -> bool:
    spec = cfg["agents"][name]
    cmd = spec.get("command") or (cfg["agents"]["dsh"]["command"] if spec.get("kind") == "dsh" else [spec.get("kind") or name])
    return bool(cmd and shutil.which(os.path.expanduser(cmd[0])))


def marker(job: dict) -> str:
    return f"orchmcp job {job['id']} {job['uid']}"


# -- reading session records --------------------------------------------------------


class Fold:
    """Builds turns from a record read in order."""

    def __init__(self):
        self.out: dict[int, Turn] = {}
        self.cur: Turn | None = None
        self._added: dict = {}  # call id -> files first named by that call

    def begin(self, prompt: str) -> None:
        self.cur = self.out[len(self.out) + 1] = Turn(len(self.out) + 1, prompt=prompt)

    def say(self, text: str, model: str | None = None, again: bool = True) -> None:
        if not self.cur:
            return
        if text.strip():
            self.cur.final = text.strip()
            if again or self.cur.texts[-1:] != [text.strip()]:
                self.cur.texts.append(text.strip())
        if model and not model.startswith("<"):
            self.cur.model = model
        if again and (text or model):  # more output: whatever looked like the end was not
            self.cur.ended, self.cur.reason = False, None

    def call(self, name: str, args: dict, files=None, call_id=None) -> None:
        if not self.cur:
            return
        self.cur.ended, self.cur.reason = False, None
        self.cur.tool_calls += 1
        what = next((str(args[k]) for k in ("description", "file_path", "filePath", "path", "command", "pattern", "url") if args.get(k)), "")
        self.cur.calls.append(f"{name}: {what.splitlines()[0][:100]}" if what.strip() else name)
        for f in [files] if isinstance(files, str) else files or []:
            if f and f not in self.cur.files:
                self.cur.files.append(f)
                self._added.setdefault(call_id, []).append((self.cur, f))

    def failed(self, call_id) -> None:
        """That call changed nothing after all."""
        for turn, f in self._added.pop(call_id, []) if call_id else []:
            if f in turn.files:
                turn.files.remove(f)

    def end(self, reason: str, only_if: tuple = ()) -> None:
        if self.cur and (not self.cur.ended or self.cur.reason in only_if):
            self.cur.ended, self.cur.reason = True, reason


def _rows(path: str) -> list[dict]:
    out = []
    try:
        with open(path, errors="replace") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue  # the line being written right now
                if isinstance(e, dict):
                    out.append(e)
    except OSError:
        pass
    return out


def _query(db, sql: str, args: tuple) -> list[tuple]:
    try:
        with closing(sqlite3.connect(Path(db).absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as c:
            return c.execute(sql, args).fetchall()
    except sqlite3.Error as e:
        if not Path(db).exists():
            return []
        raise OSError(f"{db}: {e}") from e


def _stamp(path: str) -> tuple:
    out = []
    for p in (path, path + "-wal"):
        try:
            st = os.stat(p)
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _join(blocks) -> str:
    return "\n".join(b["text"] for b in blocks or [] if isinstance(b, dict) and str(b.get("type", "")).lower() == "text"
                     and isinstance(b.get("text"), str) and b["text"].strip()).strip()
