"""Worker agents: how each one is started, followed, prompted and interrupted.

Herdr runs and prompts them all the same way. What differs is where an agent records its session,
which is where the exact final message, the changed files and the end of a turn come from:

- claude    ~/.claude/projects/*/<id>.jsonl, under a session id we choose
- pi        ~/.pi/agent/sessions/*/*_<id>.jsonl, likewise
- codex     ~/.codex/sessions/**/rollout-*.jsonl, found by the job's marker in its first prompt
- agy       ~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript_full.jsonl, found by the marker
- opencode  ~/.local/share/opencode/opencode.db, found by the marker
- hermes    ~/.hermes/state.db, found by the marker (herdr shows it idle while it works)

Any other agent herdr can start (cursor, copilot, ...) writes its report to a file instead.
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

from . import context, prompt
from .compat import tomllib
from .dsh import Turn, _json, _token_count, _touched, profiles
from .herdr import Herdr, HerdrError

# `herdr agent start --kind`, herdr 0.9.5
HERDR_KINDS = ("pi", "claude", "codex", "gemini", "cursor", "devin", "agy", "cline", "omp", "mastracode", "opencode",
               "copilot", "kimi", "kiro", "droid", "amp", "grok", "hermes", "kilo", "qodercli", "qwen", "letta", "maki", "muse")
ALIASES = {"dsh-tui": "dsh", "claude-code": "claude", "claude code": "claude", "antigravity": "agy", "antigravity-cli": "agy"}

ASK = "If blocked on a choice, ask with options. Your final starts with `QUESTION:`."
GIVE_UP = "If unable to do the task, start your final with `FAILED:` and say why."
REPORT = ("Your final message is passed back verbatim. Say what the requester has to know or decide: outcome, changed files, check "
          "results, anything open, and all your role asks for. No preambles or code dumps. If more is worth keeping (reasoning, "
          "evidence, long lists), put it last, below a line `DETAILS:`; that part goes to a file they can look into.")
_DETAILS = re.compile(r"^[ \t#*_]*DETAILS[*_]*:[ \t*_]*$", re.M)
_QUESTION = re.compile(r"^\W*QUESTION\W{0,3}:[\s*_]*", re.I)
_FAILED = re.compile(r"^\W*FAILED\W{0,3}:")
_HANDOVER = re.compile(r"^\W*HANDOVER\W{0,3}:")
HAND_OVER = ("[orchmcp] This session has reached its step limit. Finish the edit you are in, start nothing new. If the task is done, give "
             "your whole final report as the brief asks. Otherwise end now with a message that starts with `HANDOVER:`. A fresh "
             "session goes on in the same folder and sees only the brief and that message, so say: what is done, what remains, "
             "where (`file:line`), what you decided or ruled out and why, and which checks passed or failed. Anything you left running is stopped.")


def gave_up(final: str) -> bool:
    return bool(_FAILED.match(final or ""))


def split_report(final: str) -> tuple[str, str]:
    """What the worker wrote for the requester to read now, and the details it put below. Nothing is cut."""
    m = _DETAILS.search(final or "")
    short = final[:m.start()].strip() if m else ""
    return (short, final[m.end():].strip("\r\n").rstrip()) if short else (final, "")


def hands_over(final: str) -> bool:
    return bool(_HANDOVER.match(final or ""))


def question_in(final: str) -> str | None:
    m = _QUESTION.match(final or "")
    q = final[m.end():].strip() if m else ""
    return q if q and not re.match(r"(none|no|n/a|nothing)\b[^?]*$", q.splitlines()[0], re.I) else None


class StartFailed(RuntimeError):
    pass


class NotReady(RuntimeError):
    """The pane does not show the agent's own input line: whatever was to be typed there is not ours."""


class Worker:
    """One kind of agent. `job` is the Manager's record; `state` is herdr's word for the pane, if known."""

    watch_blocked = True   # herdr's `blocked` means a prompt only the user should answer
    native_questions = False
    ask = ASK
    prompt_flag = "--"
    model_flags: tuple[str, ...] | None = None   # "{}" is replaced by the value
    effort_flags: tuple[str, ...] | None = None
    interrupt_keys: tuple[str, ...] = ("esc",)
    counts_steps = False   # its record tells steps apart, and it takes a message between two of them

    def __init__(self, h: Herdr, name: str, spec: dict, clock=time.time):
        self.h, self.name, self.spec, self.clock = h, name, spec, clock
        self._cache: dict[tuple, tuple] = {}

    # -- start --------------------------------------------------------------------

    def command(self, job: dict, spec: dict | None = None) -> list[str]:
        # an agent of its own name without a command starts the program of its kind, as `installed` looks for it
        spec = self.spec if spec is None else spec
        out = [*(spec.get("command") or [spec.get("kind") or self.name]), *(spec.get("args") or [])]
        for what, flags in (("model", self.model_flags), ("effort", self.effort_flags)):
            if job.get(what):
                out += [f.replace("{}", job[what]) for f in flags or ()]
        if not job.get("full_tools"):
            out += spec.get("lean_args") or []
        if job.get("read_only"):
            out += spec.get("read_only_args") or []
        return out

    def max_steps(self) -> int:
        """Steps after which a session should hand over to a fresh one; 0: no limit."""
        return max(0, int(self.spec.get("max_steps") or 0)) if self.counts_steps else 0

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

    def state(self, job: dict, state: str | None) -> str | None:
        """herdr's word for the pane, with the worker's own say added: some prompts herdr does not recognise."""
        return state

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

    def takes_text(self, job: dict) -> bool:
        """Whether text may be typed into the pane now. Never into a prompt that waits for the user's answer: only
        the user may press Enter on one."""
        return True

    def type(self, job: dict, text: str) -> None:
        """Every text typed into a pane goes through here. The check and the typing are one act: work done between
        them changes the screen — a prompt may have come up in it — so the text is typed only when the pane shows
        the input line right now."""
        if not self.takes_text(job):
            raise NotReady(f"the pane of {job.get('id')} does not show the input line; "
                           "it may be at a prompt that is the user's to answer")
        self.h.prompt(job["pane"], text)

    def send(self, job: dict, text: str) -> None:
        self.type(job, text)

    def interrupt(self, job: dict) -> None:
        for i, key in enumerate(self.interrupt_keys):
            if i:
                time.sleep(0.4)
            self.h.keys(job["pane"], key)

    def closed(self, job: dict, last: bool) -> None:
        """Its pane was closed; `last` if no other open job works in that folder."""

    def home(self, env: str, default: str) -> Path:
        """The agent's data folder: `data_dir` in its settings, its own variable, or its default."""
        return Path(self.spec.get("data_dir") or (os.environ.get(env) if env else None) or Path.home() / default).expanduser()


class Claude(Worker):
    model_flags = ("--model", "{}")
    effort_flags = ("--effort", "{}")
    counts_steps = True
    writes = {"Edit": "file_path", "Write": "file_path", "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}

    def command(self, job):
        return [*super().command(job), "--session-id", job.get("sid") or job["uid"]]

    def find(self, job, state):
        sid = job.get("sid") or job["uid"]  # a job that went on in a fresh session has another than its first
        p = next(self.home("CLAUDE_CONFIG_DIR", ".claude").glob(f"projects/*/{sid}.jsonl"), None)
        return {"session": sid, "record": str(p)} if p else None

    def report_note(self, job):
        n = self.max_steps()
        return [f"- Sessions are kept to about {n} steps: make independent tool calls together in one step. "
                "Told to hand over, do so at once."] if n else []

    def turns(self, job, state=None):
        # A stop hook can send a finished worker back to work, so while it is busy only Claude's own end mark counts.
        ts = super().turns(job, state)
        if ts and state == "working" and ts[max(ts)].reason == "answered":
            last = Turn(**{**ts[max(ts)].__dict__, "ended": False, "reason": None})
            return {**ts, last.n: last}
        return ts

    def read(self, job, record):
        f, counted = Fold(), {}
        for e in _rows(record):
            if e.get("isSidechain") or e.get("isMeta") or e.get("isCompactSummary"):
                continue
            kind = e.get("type")
            message = e.get("message") or {}
            content = message.get("content")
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
                f.say(text, message.get("model"))
                usage = message.get("usage")
                if isinstance(usage, dict):
                    # A message is written as one row per block, each with the usage so far: count it once, as it ends up.
                    # Claude's input_tokens leaves out what the cache read or wrote; orchmcp's input is all of it.
                    read = _token_count(usage, "cache_read_input_tokens")
                    now = (_token_count(usage, "input_tokens") + read + _token_count(usage, "cache_creation_input_tokens"),
                           read, _token_count(usage, "output_tokens"))
                    before = counted.get(message.get("id"))
                    if message.get("id"):
                        counted[message["id"]] = now
                    f.usage(*(a - b for a, b in zip(now, before or (0, 0, 0))))
                    if before is None:
                        f.step()
                for b in blocks:
                    if b.get("type") == "tool_use":
                        f.call(b.get("name", ""), b.get("input") or {}, (b.get("input") or {}).get(self.writes.get(b.get("name"), "")), b.get("id"))
                if e.get("isApiErrorMessage"):
                    f.end("error")
                elif text and message.get("stop_reason") not in (None, "tool_use", "pause_turn"):
                    f.end("answered")
            elif kind == "system" and e.get("subtype") == "turn_duration":
                f.end("completed", only_if=("answered",))
        return f.out


class Codex(Worker):
    model_flags = ("-m", "{}")
    effort_flags = ("-c", 'model_reasoning_effort="{}"')

    def command(self, job):
        out = super().command(job)
        # Codex hides the pane's environment from MCP servers. Pass the worker ID as a fallback.
        try:
            cfg = tomllib.loads((self.home("CODEX_HOME", ".codex") / "config.toml").read_text())
            servers = cfg.get("mcp_servers")
            if isinstance(servers, dict) and "orchmcp" in servers:
                out += ["-c", "mcp_servers.orchmcp.enabled=false",
                        "-c", f'mcp_servers.orchmcp.env.ORCHMCP_JOB="{job["id"]}"']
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
        token_fields = ("input_tokens", "cached_input_tokens", "output_tokens")
        totals = (0, 0, 0)
        reported_totals = None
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
            elif kind == "token_count":
                info = p.get("info")
                if not isinstance(info, dict):
                    continue
                last, total = info.get("last_token_usage"), info.get("total_token_usage")
                delta = tuple(_token_count(last, key) for key in token_fields) if isinstance(last, dict) and last else None
                if isinstance(total, dict) and total:
                    latest = tuple(_token_count(total, key) for key in token_fields)
                    if latest == reported_totals:
                        continue  # rate-limit updates can repeat the last usage snapshot
                    reported_totals = latest
                    if latest == totals:
                        continue  # a last-only event already accounted for this usage
                    if delta is None:
                        delta = tuple(max(0, new - old) for new, old in zip(latest, totals))
                    totals = latest
                elif delta is not None:
                    totals = tuple(old + count for old, count in zip(totals, delta))
                if delta is not None:
                    f.usage(*delta)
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


class _AgyWays:
    """agy's safeguards, shared by Agy and by a Reporter of kind "agy": worker deny rules, the
    screen looked at for a prompt herdr does not call blocked, and whether text may be typed into the pane now."""

    def agy_command(self, job, *, herdr: bool = False):
        """Launch an agy worker with its permission overrides in a private file next to the brief."""
        read_only, brief = bool(job.get("read_only")), job.get("brief")
        if not brief:
            if read_only:
                raise StartFailed(f"agy read-only jobs keep their settings file next to the brief; "
                                  f"job {job.get('id')} has none")
            out = Worker.command(self, job)
            return out[len(self.spec.get("command") or [self.name]):] if herdr else out
        merge_settings = read_only or self.spec.get("worker_settings", True) is not False
        cleaned, given = self._clean_agy_spec(read_only, merge_settings)
        out = Worker.command(self, job, cleaned)
        if herdr:
            out = out[len(cleaned["command"]):]
        if not merge_settings:
            return out
        saved = _agy_json(str(self.home("", ".gemini/antigravity-cli") / "settings.json"))
        objs = [_agy_obj(value, job) for value in given]
        merged = {}
        for o in objs:
            merged.update(o)  # the later one wins for everything but the permissions
        merged.pop("permissions", None)
        perms, deny, ask = {}, None, None
        for source in (saved, *objs):
            p = _agy_perms(source.get("permissions"))
            deny, ask = _agy_rules(deny, p.get("deny")), _agy_rules(ask, p.get("ask"))
            for key, value in p.items():
                if key not in ("deny", "ask"):
                    perms[key] = value  # the later one wins
        worker_denies = ["mcp(orchmcp/*)", "ask_question(*)", "invoke_subagent(*)", "run_workflow(*)", "swarm(*)"]
        if read_only:
            worker_denies.insert(0, "write_file(*)")
        perms["deny"] = _agy_rules(deny, worker_denies)
        if ask:
            perms["ask"] = ask
        settings = json.dumps({**merged, "permissions": perms})
        p = Path(brief).with_suffix(".settings.json")
        p.unlink(missing_ok=True)  # an old file of that name from an earlier start: O_EXCL would refuse it
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # 0600 from the start, it is never changed
        except OSError as e:
            raise StartFailed(f"agy --settings: cannot create {p}: {e}") from None
        with os.fdopen(fd, "w") as f:
            f.write(settings)
        return out + ["--settings", str(p)]

    def _clean_agy_spec(self, read_only: bool, merge_settings: bool):
        """Set the server mode and collect any settings to merge in command-line order."""
        cleaned = dict(self.spec)
        given = []
        server = False
        keys = ("command", "args", "read_only_args") if read_only else ("command", "args")
        for key in keys:
            values = self.spec.get(key) or []
            if key == "command":
                exe, values = values[:1] or [self.spec.get("kind") or self.name], values[1:]
            else:
                exe = []
            keep, i = [], 0
            while i < len(values):
                arg = values[i]
                if arg == "--settings":
                    if not merge_settings:
                        keep.extend(values[i:i + 2])
                    elif i + 1 >= len(values):
                        raise StartFailed("agy --settings without a value")
                    else:
                        given.append(values[i + 1])
                    i += 2
                    continue
                if merge_settings and arg.startswith("--settings="):
                    given.append(arg[len("--settings="):])
                elif arg == "--server" and key != "read_only_args":
                    server = True
                elif arg not in ("--no-server", "--server"):
                    keep.append(arg)
                i += 1
            cleaned[key] = exe + keep
        cleaned["args"].append("--server" if server else "--no-server")
        return cleaned, given

    def agy_state(self, job, state):
        # herdr's own rules miss agy's prompts when the text is wrapped, and call the pane idle; a menu on the
        # screen is a prompt that waits for the user.
        if state not in ("idle", "done", "unknown"):
            return state
        try:
            screen = self.h.read(job["pane"])
        except (HerdrError, OSError):
            return state  # a screen we cannot read
        return "blocked" if prompt.waiting(screen) else state

    def agy_takes_text(self, job):
        """Text may be typed only on agy's own prompt line; a menu, a trust prompt or an unreadable pane: no."""
        try:
            return prompt.ready(self.h.read(job["pane"]))
        except (HerdrError, OSError):
            return False

    def agy_closed(self, job):
        """Remove the merged settings file if the command wrote one."""
        if job.get("brief"):
            Path(job["brief"]).with_suffix(".settings.json").unlink(missing_ok=True)


class Agy(_AgyWays, Worker):
    """Antigravity CLI. It can end its turn while a command still runs in the background, and go on by itself
    when the command finishes; until it has answered that, its job is not over."""

    prompt_flag = "--prompt-interactive"
    model_flags = ("--model", "{}")
    effort_flags = ("--effort", "{}")
    BACKGROUND_S = 600  # a background command left running (a dev server) must not hold the job for longer

    def __init__(self, h, name, spec, clock=time.time):
        super().__init__(h, name, spec, clock)
        self._bg: dict[str, tuple] = {}  # session -> (a background task is open or unanswered, when `read` saw it)

    def command(self, job):
        return self.agy_command(job)

    def find(self, job, state):
        """Our conversation, by the job's marker in the first row of its transcript."""
        fresh = []
        for p in self.home("", ".gemini/antigravity-cli").glob("brain/*/.system_generated/logs/transcript_full.jsonl"):
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if mtime >= job["started"] - 5:  # not a conversation older than the job
                fresh.append((mtime, p))
        for _, p in sorted(fresh, reverse=True)[:40]:
            try:
                with p.open(errors="replace") as fh:
                    row = json.loads(fh.readline())
            except (OSError, ValueError):
                continue  # a half-written line, or nothing parseable there yet
            if not isinstance(row, dict):  # valid JSON, but not a row we know
                continue
            if (row.get("type"), row.get("source")) != ("USER_INPUT", "USER_EXPLICIT"):
                continue
            if context.agy_request(row.get("content") or "").startswith(f"[{marker(job)}"):
                return {"session": p.parent.parent.parent.name, "record": str(p)}
        return None

    def read(self, job, record):
        f, calls = Fold(), []  # agy gives its tool calls no id: (step, call) stands in until the result comes
        running, since = set(), False  # background commands: still running, or finished with agy not yet answering
        for row in _rows(record):
            typ, source, status = row.get("type"), row.get("source"), row.get("status")
            content = row.get("content") or ""
            if typ == "USER_INPUT" and source == "USER_EXPLICIT":
                if (running or since) and f.cur and f.cur.reason == "answered":
                    f.cur.ended, f.cur.reason = False, None  # the user typed on while the command was open: that interim answer is not the end
                f.begin(context.agy_request(content))
                calls.clear()
                running, since = set(), False  # a new turn: a command left over from an earlier one must not hold it
            elif typ == "PLANNER_RESPONSE":
                response = content or (row.get("error") if status == "ERROR" else None)
                f.say(str(response or ""), row.get("model"))
                f.usage(_token_count(row, "input_tokens"), _token_count(row, "cache_read_tokens"),
                        _token_count(row, "output_tokens"))
                calls.clear()
                tool_calls = row.get("tool_calls") or []
                if not tool_calls and row.get("name") == "ask_question":
                    tool_calls = [row]
                for i, c in enumerate(tool_calls):
                    name, args = str(c.get("name") or ""), c.get("args") or {}
                    cid = (row.get("step_index"), i)
                    calls.append(cid)
                    f.call(name, args, args.get("Path") if name in ("edit_file", "write_file") else None, cid)
                    if name == "ask_question" and f.cur and (questions := args.get("questions")):
                        f.cur.question = {"call": cid, "questions": questions}
                if content.strip():
                    since = False  # agy answered what the background command finished with
                if status == "CANCELED":
                    f.end("interrupted")
                elif status == "ERROR":
                    f.end("error", only_if=("answered",))
                elif status in (None, "DONE") and not tool_calls:
                    f.end("answered")
            elif typ == "ERROR_MESSAGE":
                f.say(row.get("error") or content)
                f.end("error")
            elif source == "MODEL" or typ == "TOOL_RESULT":  # results follow the order of the calls
                if calls:
                    cid = calls.pop(0)
                    if f.cur and f.cur.question and f.cur.question["call"] == cid:
                        f.cur.question = None
                    if status in ("ERROR", "CANCELED"):
                        f.failed(cid)  # that edit did not happen after all
                        if status == "CANCELED":
                            f.end("interrupted")
                if status == "RUNNING" and (m := _TASK_ID.search(content)):
                    running.add(m.group(1))
                err = row.get("error") or ""
                if status == "ERROR" and "user denied permission" in err:  # the user said no to this command
                    what = _DENIED.search(err)  # a deny rule does not say this: there agy goes on
                    f.say(f"The user declined this: {what.group(1).strip()}" if what else "The user declined this.")
                    f.end("interrupted")  # agy ends its turn on the spot; nothing follows in the transcript
            elif typ == "SYSTEM_MESSAGE":
                for task, verb in _TASK_DONE.findall(content):  # one row can hold several task results
                    running.discard(task)
                    if verb == "finished":
                        since = True  # agy will answer it again; until then the turn is not over
        self._bg[job["session"]] = (bool(running) or since, self.clock())
        return f.out

    def turns(self, job, state=None):
        # While herdr shows agy done, a background command may still be running; the turn is over only once agy
        # has answered it (or nothing has happened for BACKGROUND_S).
        ts = super().turns(job, state)
        if not ts:
            return ts
        n = max(ts)
        if ts[n].reason == "answered" and (state == "working" or self._bg_wait(job)):
            return {**ts, n: Turn(**{**ts[n].__dict__, "ended": False, "reason": None})}
        return ts

    def state(self, job, state):
        return self.agy_state(job, state)

    def takes_text(self, job):
        return self.agy_takes_text(job)

    def closed(self, job, last):
        self.agy_closed(job)

    def _bg_wait(self, job):
        open_bg, seen = self._bg.get(job["session"]) or (False, 0.0)
        return open_bg and self.clock() - seen < self.BACKGROUND_S  # `seen`: when `read` last saw the transcript change

    def report_note(self, job):
        return ["- Work directly and finish or stop background commands before replying."]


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
                usage = m.get("usage")
                if isinstance(usage, dict):
                    f.usage(_token_count(usage, "input", "inputTokens", "input_tokens"),
                            _token_count(usage, "cacheRead", "cache_read_input_tokens"),
                            _token_count(usage, "output", "outputTokens", "output_tokens"))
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
            tokens = m.get("tokens")
            if isinstance(tokens, dict):
                f.usage(_token_count(tokens, "input"), _token_count(tokens.get("cache"), "read"),
                        _token_count(tokens, "output"))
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


class Reporter(_AgyWays, Worker):
    """Any other agent herdr can start. Its report comes back through a file; changed files are not known."""

    NO_REPORT_S = 45  # idle without a report and nothing moving on its screen for this long: something went wrong
    START_TRIES = 4

    def __init__(self, h, name, spec, kind: str, clock=time.time):
        super().__init__(h, name, spec, clock)
        self.kind = kind
        self._starting: dict[str, object] = {}
        if kind == "agy":
            self.model_flags, self.effort_flags = ("--model", "{}"), ("--effort", "{}")

    def command(self, job):
        if self.kind == "agy":
            return self.agy_command(job, herdr=True)
        return super().command(job)[len(self.spec.get("command") or [self.name]):]  # herdr knows the executable

    def start(self, job, command, brief, inline):
        job["reports"] = {"turn": 1, "done": [], "prompted": False, "quiet": None, "brief": str(brief), "args": command, "tries": 0}

    def find(self, job, state):
        r = job["reports"]
        p = self._starting.get(job["id"])
        if state in ("idle", "done") and (p is None or p.poll() is not None):  # herdr is done making sure it is ready
            try:
                self.type(job, self.pointer(job, Path(r["brief"])))
            except NotReady:  # a prompt on the screen waits for the user; try again at the next tick
                return None
            self._starting.pop(job["id"], None)
            r.update(prompted=True, quiet=None)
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
        if self.kind == "agy" and job.get("read_only"):  # the deny rules switch the edit tools off
            return [f"- Write that final message to the file {p} with a shell command as the very last thing you do:"
                    " the edit tools are off in this session, so they cannot write it. That file is how the requester"
                    " gets it; writing it is always allowed, and it tells the requester that you are finished."]
        return [f"- Write that final message to the file {p} as the very last thing you do. That file is how the requester"
                " gets it; writing it is always allowed, and it tells the requester that you are finished."]

    def send(self, job, text):
        r = job["reports"]
        note = self._note(job, r["turn"] + 1)[0][2:]  # the note touches files and git: built before anything is changed
        self.type(job, text + "\n\n" + note)  # a refusal here leaves the job's reports and the old report alone
        if r["turn"] not in [d[0] for d in r["done"]]:  # cancelled; a late report must not count for the next turn
            r["done"].append([r["turn"], "", "interrupted"])
            self.path(job, r["turn"]).unlink(missing_ok=True)
        r.update(turn=r["turn"] + 1, quiet=None)

    def state(self, job, state):
        return self.agy_state(job, state) if self.kind == "agy" else state

    def takes_text(self, job):
        return self.agy_takes_text(job) if self.kind == "agy" else True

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
        if self.kind == "agy":
            self.agy_closed(job)
        d = self.path(job, 0).parent
        for p in d.glob(f"{job['uid'][:8]}-*.md"):
            p.unlink(missing_ok=True)
        for p in (d, d.parent) if last else ():
            try:
                p.rmdir()  # only if nothing else is in it
            except OSError:
                break


KINDS = {"claude": Claude, "codex": Codex, "agy": Agy, "pi": Pi, "opencode": OpenCode, "hermes": Hermes}


def make(h: Herdr, name: str, spec: dict, clock=time.time) -> Worker | None:
    kind = spec.get("kind") or name
    if kind in KINDS and spec.get("record", True):
        return KINDS[kind](h, name, spec, clock)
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

    def usage(self, input_tokens: int = 0, cached_tokens: int = 0, output_tokens: int = 0) -> None:
        if self.cur:
            self.cur.input_tokens += input_tokens
            self.cur.cached_tokens += cached_tokens
            self.cur.output_tokens += output_tokens

    def step(self) -> None:
        if self.cur:
            self.cur.steps += 1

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
        what = next((str(args[k]) for k in ("description", "file_path", "filePath", "path", "Path", "command", "CommandLine",
                                             "pattern", "url", "toolSummary") if args.get(k)), "")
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


_TASK_ID = re.compile(r"task id: (\S+)")  # agy's background commands
_TASK_DONE = re.compile(r'Task id "([^"]+)" (finished|was canceled)')
_DENIED = re.compile(r"user denied permission to run command:\n(.+)")  # what the user said no to


def _agy_perms(value) -> dict:
    """The permissions of a settings object; of the wrong type: none."""
    return value if isinstance(value, dict) else {}


def _agy_rules(*lists) -> list:
    """The rules of several lists, in the order given, without duplicates."""
    out = []
    for rules in lists:
        for rule in rules if isinstance(rules, (list, tuple)) else []:
            if rule not in out:
                out.append(rule)
    return out


def _agy_obj(value: str, job: dict) -> dict:
    """The user's own `--settings` value as a dict: JSON itself, or the file it names — a relative path is relative
    to the job's folder, where agy runs, and "~" is expanded. Broken, unreadable or not a JSON object: StartFailed;
    never go on without the user's settings."""
    if value.lstrip().startswith("{"):
        try:
            v = json.loads(value)
        except ValueError as e:
            raise StartFailed(f"agy --settings: broken JSON: {e}") from None
    else:
        p = Path(value).expanduser()
        if not p.is_absolute():
            p = Path(job["cwd"]) / p
        try:
            v = json.loads(p.read_text())
        except OSError as e:
            raise StartFailed(f"agy --settings: cannot read {p}: {e}") from None
        except ValueError as e:
            raise StartFailed(f"agy --settings: {p} is broken JSON: {e}") from None
    if not isinstance(v, dict):
        raise StartFailed(f"agy --settings: not a JSON object: {value[:60]}")
    return v


def _agy_json(value: str) -> dict:
    """The saved settings.json: a missing or empty file means no rules. A file that exists and cannot be read, or
    is not a JSON object: StartFailed — the user's deny rules would otherwise be lost silently."""
    try:
        text = Path(value).read_text()
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise StartFailed(f"agy settings {value}: cannot read it: {e}") from None
    if not text.strip():
        return {}
    try:
        v = json.loads(text)
    except ValueError as e:
        raise StartFailed(f"agy settings {value}: broken JSON: {e}") from None
    if not isinstance(v, dict):
        raise StartFailed(f"agy settings {value}: not a JSON object")
    return v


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
