"""Workers other than dsh-tui: session records in each agent's real format, roles, questions and blocked prompts."""

import io
import json
import re
import shlex
import sqlite3
import sys
import os
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchmcp import mcp, prompt, workers  # noqa: E402
from orchmcp.config import load_config  # noqa: E402
from orchmcp.herdr import HerdrError  # noqa: E402
from orchmcp.jobs import JobError  # noqa: E402
from tests.test_jobs import Base, turn  # noqa: E402


AGY_WORKER_DENIES = ["mcp(orchmcp/*)", "ask_question(*)", "invoke_subagent(*)", "run_workflow(*)", "swarm(*)"]
AGY_READ_ONLY_DENIES = ["write_file(*)", *AGY_WORKER_DENIES]


def lines(path: Path, rows: list, mode="a"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode) as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)


# The agy screens of probe runs, with the names in them replaced by made-up ones of the same width: idle,
# a draft in the input, busy, and the command prompt on narrow panes. The tests never read the samples folder.
AGY_IDLE_NARROW = (  # the idle screen of a 21-column pane: the input box closed, "? for shortcuts" below
    "\n".join((
        'agy --settings \'{"tru',
        'stedWorkspaces":["/tm',
        'p/acme-100000/s/14349',
        '3665252/scratchpad/li',
        'veD"]}\' --mode accept',
        '-edits',
        'u1@testbox.local:/tmp',
        '/acme-100000/s/143493',
        '665252/scratchpad/liv',
        "eD$ agy --settings '{",
        '"trustedWorkspaces":[',
        '"/tmp/acme-100000/s/1',
        '43493665252/scratchpa',
        'd/liveD"]}\' --mode ac',
        'cept-edits',
        '',
        '      ▄▀▀▄',
        '     ▀▀▀▀▀▀',
        '    ▀▀▀▀▀▀▀▀',
        '   ▄▀▀    ▀▀▄',
        '  ▄▀▀      ▀▀▄',
        '',
        '  Antigravity CLI 1.6',
        '  user.name1@sample.i',
        '  /tmp/acme-100000/s/',
        '',
        '─────────────────────',
        '> Accept-edits mo...',
        '─────────────────────',
        '? for shortcuts',
    )))

AGY_IDLE_HALF = (  # the idle screen of a wide pane
    "\n".join((
        'agy --settings \'{"trustedWorkspaces":["/tmp/acme-100000/s/123456789012/scratchpad/liveD"]}\' --m',
        'ode auto',
        'u1@testbox.local:/tmp/acme-100000/s/123456789012/scratchpad/liveD$ agy --settings \'{"trustedWor',
        'kspaces":["/tmp/acme-100000/s/123456789012/scratchpad/liveD"]}\' --mode auto',
        '',
        '      ▄▀▀▄        Antigravity CLI 1.6.1',
        '     ▀▀▀▀▀▀       user.name1@sample.io',
        '    ▀▀▀▀▀▀▀▀      /tmp/acme-100000/s/123456789012/scratchpad/liveD',
        '   ▄▀▀    ▀▀▄',
        '  ▄▀▀      ▀▀▄',
        '',
        '───────────────────────────────────────────────────────────────────────────────────────────────',
        '>',
        '───────────────────────────────────────────────────────────────────────────────────────────────',
        '? for shortcuts',
    )))

AGY_DRAFT_NARROW = (  # a draft the user has not sent, wrapped in the input box
    "\n".join((
        'agy --settings \'{"tru',
        'stedWorkspaces":["/tm',
        'p/acme-100000/s/14349',
        '3665252/scratchpad/li',
        'veD"]}\' --mode accept',
        '-edits',
        'u1@testbox.local:/tmp',
        '/acme-100000/s/143493',
        '665252/scratchpad/liv',
        "eD$ agy --settings '{",
        '"trustedWorkspaces":[',
        '"/tmp/acme-100000/s/1',
        '43493665252/scratchpa',
        'd/liveD"]}\' --mode ac',
        'cept-edits',
        '',
        '      ▄▀▀▄',
        '     ▀▀▀▀▀▀',
        '    ▀▀▀▀▀▀▀▀',
        '   ▄▀▀    ▀▀▄',
        '  ▄▀▀      ▀▀▄',
        '',
        '  Antigravity CLI 1.6',
        '  user.name1@sample.i',
        '  /tmp/acme-100000/s/',
        '',
        '─────────────────────',
        '> a draft the user',
        '  has not sent that',
        '  is long enough to',
        '  wrap',
        '─────────────────────',
        '         accept-edits',
    )))

AGY_DRAFT_HALF = (  # the same draft on a wide pane
    "\n".join((
        'agy --settings \'{"trustedWorkspaces":["/tmp/acme-100000/s/123456789012/scratchpad/liveD"]}\' --m',
        'ode auto',
        'u1@testbox.local:/tmp/acme-100000/s/123456789012/scratchpad/liveD$ agy --settings \'{"trustedWor',
        'kspaces":["/tmp/acme-100000/s/123456789012/scratchpad/liveD"]}\' --mode auto',
        '',
        '      ▄▀▀▄        Antigravity CLI 1.6.1',
        '     ▀▀▀▀▀▀       user.name1@sample.io',
        '    ▀▀▀▀▀▀▀▀      /tmp/acme-100000/s/123456789012/scratchpad/liveD',
        '   ▄▀▀    ▀▀▄',
        '  ▄▀▀      ▀▀▄',
        '',
        '───────────────────────────────────────────────────────────────────────────────────────────────',
        '> a draft the user has not sent',
        '───────────────────────────────────────────────────────────────────────────────────────────────',
    )))

AGY_BUSY_NARROW = (  # agy at work: the sent prompt in the box, its output, and no footer
    "\n".join((
        'agy --settings \'{"tru',
        'stedWorkspaces":["/tm',
        'p/acme-100000/s/14349',
        '3665252/scratchpad/li',
        'veD"]}\' --mode auto -',
        "-prompt-interactive '",
        'PROBE-BUSY Run in the',
        ' shell in the foregro',
        "und: sleep 25'",
        'u1@testbox.local:/tmp',
        '/acme-100000/s/143493',
        '665252/scratchpad/liv',
        "eD$ agy --settings '{",
        '"trustedWorkspaces":[',
        '"/tmp/acme-100000/s/1',
        '43493665252/scratchpa',
        'd/liveD"]}\' --mode au',
        'to --prompt-interacti',
        "ve 'PROBE-BUSY Run in",
        ' the shell in the for',
        "eground: sleep 25'",
        '',
        '      ▄▀▀▄',
        '     ▀▀▀▀▀▀',
        '    ▀▀▀▀▀▀▀▀',
        '   ▄▀▀    ▀▀▄',
        '  ▄▀▀      ▀▀▄',
        '',
        '  Antigravity CLI 1.6',
        '  user.name1@sample.i',
        '  Gemini Neon (High)',
        '  /tmp/acme-100000/s/',
        '',
        '──────────────────',
        '> PROBE-BUSY Run in',
        '  the shell in the',
        '  foreground: sleep',
        '  25',
        '',
        '○ Thought for 5.7s',
        '○ Running (ctrl+o to',
        'expand)',
        '⣽  Running command...',
        '─────────────────────',
        '> Auto mode: edit...',
        '─────────────────────',
        'esc to cancel',
    )))

AGY_COMMAND_NARROW = (  # the command prompt on a narrow pane: its own ─ line, the menu and the footer below
    "\n".join((
        'agy --settings \'{"trustedWorkspaces":["/tmp/c',
        'laude-1000/s/123456789012/scratchpad/liveD"]}',
        "' --mode accept-edits --prompt-interactive 'P",
        'ROBE-NARROW Run exactly this in the shell, on',
        "ce: touch made-a.txt > /dev/null'",
        'u1@testbox.local:/tmp/acme-100000/s/143493665',
        '252/scratchpad/liveD$ agy --settings \'{"trust',
        'edWorkspaces":["/tmp/acme-100000/s/1434936652',
        '52/scratchpad/liveD"]}\' --mode accept-edits -',
        "-prompt-interactive 'PROBE-NARROW Run exactly",
        ' this in the shell, once: touch made-a.txt >',
        "/dev/null'",
        '',
        '      ▄▀▀▄',
        '     ▀▀▀▀▀▀',
        '    ▀▀▀▀▀▀▀▀',
        '   ▄▀▀    ▀▀▄',
        '  ▄▀▀      ▀▀▄',
        '',
        '  Antigravity CLI 1.6.1',
        '  user.name1@sample.io (Some Plan Name)',
        '  Gemini Neon (High)',
        '  /tmp/acme-100000/s/123456789012/scratchpad/',
        '',
        '──────────────────────────────────────────',
        '> PROBE-NARROW Run exactly this in the',
        '  shell, once: touch made-a.txt > /dev/null',
        '',
        '● Ran (touch made-a...) (ctrl+o to expand)',
        '',
        'Command',
        '─────────────────────────────────────────────',
        '',
        'Requesting permission for:',
        '   touch made-a.txt > /dev/null',
        '',
        'Run this command?',
        '> 1. Yes, run command',
        '  2. Yes, and always allow in this',
        'conversation for commands that start with',
        "'touch'",
        '  3. Yes, and always allow for commands that',
        "start with 'touch' (Persist to",
        'settings.json)',
        '  4. No, cancel',
        '',
        '  ↑/↓ Navigate · tab Amend · ctrl+g edit/expa',
        'esc to cancel',
    )))

AGY_WIDE_DIVIDER = (  # the divider sample: a long ─── line inside the command, wrapped to column 0
    "\n".join((
        '  cat >',
        '  /tmp/acme-100000/s/123456789012/scratchpad/divider',
        '  -out.md',
        "  <<'EOF'",
        '  Title',
        '  ─────────────────────────',
        '  ──────────────────────────────────────────────────',
        '  ──────────────────────────────────────────────────',
        '  ──────────────────────────────',
        '  Text',
        '  EOF',
        '',
        '○ Thought for 4.8s (Command execution requires t...)',
        '● Ran (cat > /tmp/claude-10...) (ctrl+o to expand)',
        '',
        'Command',
        '─────────────────────────────────────────────────────',
        '',
        'Requesting permission for:',
        '   cat >',
        '/tmp/acme-100000/s/123456789012/scratchpad/divi',
        'der-out.md',
        "<<'EOF'",
        '   Title',
        '   ─────────────────────────',
        '',
        '───────────────────────────────────────────────',
        '───────────────────────────────────────────────',
        '────────────────────────────────────',
        '   ⋯ (2 lines hidden)',
        '',
        'Run this command?',
        '> 1. Yes, run command',
        '  2. Yes, and always allow in this conversation for',
        "commands that start with 'cat'",
        '  3. Yes, and always allow for commands that start',
        "with 'cat' (Persist to settings.json)",
        '  4. No, cancel',
        '',
        '  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand comma',
        'esc to cancel       accept-edits · Gemini Neon · high',
    )))

CLAUDE_DIVIDER = (  # the same file, in Claude Code's prompt
    "\n".join((
        '  ──────────────────────────────',
        '  Text',
        '  EOF',
        '',
        '  Writing a short divider sample file to the',
        '  scratchpad',
        '  ⎿  $ cat > /tmp/acme-100000/s/123456789012/scratchp',
        '     ad/divider-out.md <<\'EOF\'',
        '     Title',
        '     ─────────────────────────',
        '     ────────────────────────────────────────────────',
        '     ────────────────────────────────────────────────',
        '     ──────────────────────────────────',
        '     Text…',
        '',
        '─────────────────────────────────────────────────────',
        ' Bash command',
        ' Write a short divider sample file to the scratchpad',
        '',
        '╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌',
        ' │ cat > /tmp/acme-100000/s/123456789012/scratchpad/',
        ' │ divider-out.md <<\'EOF\'',
        ' │ Title',
        ' │ ─────────────────────────',
        ' │ ─────────────────────────────────────────────────',
        ' │ ─────────────────────────────────────────────────',
        ' │ ────────────────────────────────',
        ' │ Text',
        ' │ EOF',
        '╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌╌',
        '',
        ' Do you want to proceed?',
        ' ❯ 1. Yes',
        '   2. Yes, and always allow access to',
        '      /tmp/acme-100000/s/123456789012/scratchpad',
        '      from this project',
        '   3. Yes, and switch to auto mode · auto mode',
        '      handles these prompts for you',
        '   4. No',
        '',
        ' tab to amend · esc to cancel',
    )))


class Agents(Base):
    """Each agent gets an empty data folder of its own; the helpers write what the real one writes."""

    def setUp(self):
        super().setUp()
        self.data = self.dir / "data"
        for a in ("claude", "codex", "agy", "pi", "opencode", "hermes"):
            (self.data / a).mkdir(parents=True)
            self.cfg["agents"][a]["data_dir"] = str(self.data / a)

    def start(self, agent, **kw):
        jid, pane = self.run_job(agent=agent, **kw)
        job = self.m.jobs[jid]
        self.state(pane, "working")
        if agent == "agy":
            self.h.screen = AGY_IDLE_HALF  # agy is up and shows its input line; a test sets another screen itself
        return job, [c for c in self.h.calls if c[0] == "run"][-1][2] if any(c[0] == "run" for c in self.h.calls) else ""

    def state(self, pane, status):
        self.h.agent_state[pane] = {"pane_id": pane, "agent": "x", "agent_status": status}

    def got(self, job):
        self.m.tick()
        r = self.m.wait([job["id"]], timeout_s=0)["ready"]
        return r[0] if r else None

    def assert_tokens(self, parsed, input_tokens, cached_tokens, output_tokens):
        self.assertEqual((parsed.input_tokens, parsed.cached_tokens, parsed.output_tokens, parsed.total_tokens),
                         (input_tokens, cached_tokens, output_tokens, input_tokens + output_tokens))

    def check_three_turns(self, job, final="RESULT 1", model="m1", files=("hello.txt",)):
        v = self.got(job) or self.got(job)
        self.assertEqual((v["status"], v["final"], v["model"], v["files"], v["turn"], v["reason"]),
                         ("done", final, model, list(files), 1, "completed"))
        self.m.reply(job["id"], "second")
        self.assertEqual(self.h.calls[-1], ("prompt", job["pane"], "second"))
        self.assertIsNone(self.got(job))


class Claude(Agents):
    def user(self, content, **kw):
        return {"type": "user", "message": {"role": "user", "content": content}, **kw}

    def say(self, stop, *blocks, **message):
        return {"type": "assistant", "message": {"model": "m1", "stop_reason": stop, "content": list(blocks), **message}}

    def test_reads_usage_from_each_assistant_message_in_its_turn(self):
        log = self.dir / "claude.jsonl"
        lines(log, [self.user("First task"),
                    self.say("tool_use", {"type": "tool_use", "name": "Read", "input": {"file_path": "greet.py"}},
                             usage={"input_tokens": 100, "cache_read_input_tokens": 35, "output_tokens": 9}),
                    {**self.say("end_turn", {"type": "text", "text": "Subagent"},
                                usage={"input_tokens": 900, "output_tokens": 90}), "isSidechain": True},
                    self.say("end_turn", {"type": "text", "text": "First result"},
                             usage={"input_tokens": 160, "cache_read_input_tokens": 60, "output_tokens": 16}),
                    self.user("Follow-up"),
                    self.say("end_turn", {"type": "text", "text": "Second result"},
                             usage={"input_tokens": 12, "output_tokens": 4})])
        parsed = self.m._worker({"agent": "claude"}).read({}, log)
        self.assertEqual([t.final for t in parsed.values()], ["First result", "Second result"])
        self.assert_tokens(parsed[1], 355, 95, 25)  # what came from the cache is part of the input
        self.assert_tokens(parsed[2], 12, 0, 4)
        self.assertEqual([t.steps for t in parsed.values()], [2, 1])

    def test_a_message_in_several_rows_is_one_step_and_counted_once(self):
        log = self.dir / "claude.jsonl"
        part = lambda out, block: self.say("tool_use", block, id="msg_1", usage={
            "input_tokens": 2, "cache_read_input_tokens": 50, "cache_creation_input_tokens": 8, "output_tokens": out})
        lines(log, [self.user("Task"), part(1, {"type": "text", "text": "I will"}),
                    part(30, {"type": "tool_use", "name": "Bash", "input": {"command": "ls"}})])
        parsed = self.m._worker({"agent": "claude"}).read({}, log)
        self.assert_tokens(parsed[1], 60, 50, 30)
        self.assertEqual(parsed[1].steps, 1)

    # -- short sessions

    def log(self, job):
        return self.data / "claude/projects/-repo" / f"{job['sid'] or job['uid']}.jsonl"

    def work(self, job, n, prompt="task", **use):
        """The session does n steps of its turn."""
        use = {"name": "Bash", "input": {"command": "ls"}, **use}
        lines(self.log(job), [*([self.user(prompt)] if prompt else []),
                              *(self.say("tool_use", {"type": "tool_use", **use}, id=f"m{os.urandom(4).hex()}",
                                         usage={"input_tokens": 10, "output_tokens": 1}) for _ in range(n))])
        self.state(job["pane"], "working")
        self.m.tick()
        self.m.tick()

    def finish(self, job, text):
        lines(self.log(job), [self.say("end_turn", {"type": "text", "text": text}), {"type": "system", "subtype": "turn_duration"}])
        self.state(job["pane"], "idle")
        self.m.tick()

    def told(self, job):
        return [c for c in self.h.calls if c[0] == "prompt" and c[2] == workers.HAND_OVER]

    def test_a_long_session_hands_over_to_a_fresh_one(self):
        self.cfg["agents"]["claude"]["max_steps"] = 3
        job, _ = self.start("claude")
        old, uid = job["pane"], job["uid"]
        self.work(job, 2, name="Write", input={"file_path": f"{self.cwd}/a.py"})
        self.assertEqual(self.told(job), [])
        self.work(job, 1, prompt=None)
        self.m.tick()
        self.assertEqual(self.told(job), [("prompt", old, workers.HAND_OVER)])  # once, not every tick
        self.finish(job, "HANDOVER: a.py is done, b.py:12 remains")
        self.assertEqual((job["status"], job["part"], job["uid"]), ("starting", 2, uid))
        self.assertNotIn(job["sid"], (None, uid))
        self.assertIsNone(self.h.pane(old))
        self.assertIn(f"--session-id {job['sid']}", [c for c in self.h.calls if c[0] == "run"][-1][2])
        brief = (self.m.brief_dir / f"{job['id']}-s2.md").read_text()
        self.assertTrue(brief.startswith((self.m.brief_dir / f"{job['id']}.md").read_text().rstrip()))
        self.assertTrue(brief.endswith("HANDOVER: a.py is done, b.py:12 remains\n"))
        self.assertEqual(self.m.wait([job["id"]], timeout_s=0)["ready"], [])  # the requester isn't bothered with it
        self.work(job, 1, name="Write", input={"file_path": f"{self.cwd}/b.py"})
        self.finish(job, "RESULT")
        v = self.m.wait([job["id"]], timeout_s=0)["ready"][0]
        self.assertEqual((v["status"], v["final"], v["files"], v["tool_calls"], v["session"]), ("done", "RESULT", ["a.py", "b.py"], 4, 2))
        self.assertEqual(v["tokens"], {"input": 40, "cached": 0, "output": 4, "total": 44})

    def test_no_limit_no_handover(self):
        self.cfg["agents"]["claude"]["max_steps"] = 0
        job, _ = self.start("claude")
        self.work(job, 40)
        self.assertEqual(self.told(job), [])
        self.finish(job, "HANDOVER: is just a word here")
        self.assertEqual(job["status"], "done")

    def test_a_worker_that_is_done_when_told_is_done(self):
        self.cfg["agents"]["claude"]["max_steps"] = 2
        job, _ = self.start("claude")
        self.work(job, 2)
        self.finish(job, "RESULT")
        self.assertEqual((job["status"], job["part"]), ("done", 1))

    def test_a_task_that_never_ends_comes_back(self):
        self.cfg["agents"]["claude"]["max_steps"] = 1
        self.cfg["worker"]["max_sessions"] = 2
        job, _ = self.start("claude")
        self.work(job, 1)
        self.finish(job, "HANDOVER: one")
        self.work(job, 1)
        self.finish(job, "HANDOVER: two")
        v = self.m.wait([job["id"]], timeout_s=0)["ready"][0]
        self.assertEqual((v["status"], v["final"], v["reason"]), ("failed", "HANDOVER: two", "unfinished after 2 sessions"))

    def test_a_cancelled_worker_does_not_hand_over(self):
        self.cfg["agents"]["claude"]["max_steps"] = 1
        job, _ = self.start("claude")
        self.work(job, 1)
        self.m.cancel(job["id"])
        self.finish(job, "HANDOVER: one")
        self.assertEqual(job["part"], 1)
        self.assertNotEqual(job["status"], "starting")

    def test_a_follow_up_to_a_long_session_starts_a_fresh_one(self):
        self.cfg["agents"]["claude"]["max_steps"] = 2
        job, _ = self.start("claude")
        self.work(job, 2)
        self.finish(job, "RESULT 1")
        self.m.wait([job["id"]], timeout_s=0)
        self.assertEqual(self.m.delegate("another", agent="claude", reuse="auto")["id"], "w2")  # too long to be reused
        v = self.m.reply(job["id"], "a.py:3 is wrong")
        self.assertEqual((v["status"], v["session"]), ("starting", 2))
        brief = (self.m.brief_dir / f"{job['id']}-s2.md").read_text()
        self.assertIn("## Report so far\nRESULT 1\n", brief)
        self.assertTrue(brief.endswith("do this now\na.py:3 is wrong\n"))
        self.work(job, 1)
        self.finish(job, "RESULT 2")
        self.assertEqual(self.m.wait([job["id"]], timeout_s=0)["ready"][0]["final"], "RESULT 2")
        self.m.reply(job["id"], "thanks, and b.py?")  # short: it goes on, and knows what it knew
        self.assertEqual(self.h.calls[-1], ("prompt", job["pane"], "thanks, and b.py?"))

    # -- reports

    def test_details_go_to_a_file_and_nothing_is_cut(self):
        job, _ = self.start("claude")
        self.work(job, 1)
        final = "Fixed a.py:3. Tests pass.\n\n**DETAILS:**\n" + "a long list\n" * 400
        self.finish(job, final)
        text = mcp.call_tool(self.m, "wait", {"timeout_s": 0})
        self.assertIn("Fixed a.py:3. Tests pass.", text)
        self.assertNotIn("a long list", text)
        path = Path(re.search(r"whole\): (\S+)", text)[1])
        self.assertEqual(path.read_text(), "a long list\n" * 400)
        self.assertEqual(self.m.result(job["id"])["final"], final.strip())
        later = Path(self.m.jobs[self.m.delegate("next", agent="claude", after=[job["id"]])["id"]]["brief"]).read_text()
        self.assertIn(f"Tests pass.\nDetails: {path}", later)
        self.assertNotIn("a long list", later)

    def test_a_report_without_a_short_part_is_passed_on_whole(self):
        for final in ("one\ntwo", "DETAILS:\nall of it", "see DETAILS: below", "short\nDETAILS:", "the\nDETAILS\nare"):
            self.assertEqual(workers.split_report(final)[1], "", final)

    def test_details_keep_their_indentation(self):
        self.assertEqual(workers.split_report("ok\n\nDETAILS:\n    a\n  b\n"), ("ok", "    a\n  b"))

    def test_a_cap_on_dependencies_keeps_the_way_to_the_details(self):
        self.cfg["context"]["dependency_chars"] = 20
        job, _ = self.start("claude")
        self.work(job, 1)
        self.finish(job, "x" * 40 + "\nDETAILS:\nall of it")
        brief = Path(self.m.jobs[self.m.delegate("next", agent="claude", after=[job["id"]])["id"]]["brief"]).read_text()
        self.assertRegex(brief, r"x{20}\n\[… cut at 20 chars\]\nDetails: \S+details\S+md")

    def test_effort_by_model(self):
        self.cfg["agents"]["codex"]["effort"] = {"astra": "high", "sol": "max"}
        who = lambda *a: self.m._who("codex", *a)["effort"]
        self.assertEqual([who(None, "astra", None), who(None, "sol", None), who(None, "other", None), who(None, None, None)],
                         ["high", "max", "", ""])
        self.assertEqual(who(None, "sol", "low"), "low")  # the call's own
        self.cfg["roles"]["reviewer"].update(agent="codex", model="astra", effort="xhigh")
        self.assertEqual(who("reviewer", None, None), "xhigh")
        self.assertEqual(who("reviewer", "sol", None), "max")  # xhigh was for astra

    def test_status_is_short(self):
        for name in ("one", "two"):
            job, _ = self.start("claude", name=name)
            self.work(job, 1, name="Write", input={"file_path": f"{self.cwd}/{name}.py"})
            self.finish(job, "RESULT")
        self.m.wait(["w1"], timeout_s=0)
        self.m.close(["w1"])
        text = mcp.call_tool(self.m, "status", {})
        self.assertTrue(text.startswith("w2 done"))
        self.assertTrue(text.endswith("\nclosed: w1"))
        self.assertNotIn("two.py", text)

    def test_a_fresh_session_without_the_old_brief_gets_the_task(self):
        self.cfg["agents"]["claude"]["max_steps"] = 1
        job, _ = self.start("claude")
        self.work(job, 1)
        (self.m.brief_dir / f"{job['id']}.md").unlink()
        self.finish(job, "HANDOVER: one")
        self.assertEqual(job["status"], "starting")
        self.assertIn(f"## Task\n{job['task']}", (self.m.brief_dir / f"{job['id']}-s2.md").read_text())

    def test_lean_unless_the_job_needs_all_tools(self):
        _, cmd = self.start("claude")
        self.assertIn("--strict-mcp-config --disable-slash-commands --tools Bash,Read,Edit,Write ", cmd)
        _, cmd = self.start("claude", full_tools=True)
        self.assertNotIn("--strict-mcp-config", cmd)
        self.assertNotIn("--tools", cmd)

    def test_turns(self):
        job, cmd = self.start("claude", model="haiku", effort="low")
        for s in ("--session-id " + job["uid"], "--model haiku", "--effort low", "--permission-mode auto", ' -- "$(cat '):
            self.assertIn(s, cmd)
        log = self.data / "claude/projects/-repo" / f"{job['uid']}.jsonl"
        self.m.tick()
        self.assertEqual(job["status"], "starting")
        lines(log, [self.user("[orchmcp job] task"), {"type": "mode", "mode": "x"},
                    self.say("tool_use", {"type": "thinking", "thinking": ""}),
                    self.say("tool_use", {"type": "tool_use", "name": "Write", "input": {"file_path": f"{self.cwd}/hello.txt"}}),
                    self.user([{"type": "tool_result", "content": "ok"}]),
                    self.say("tool_use", {"type": "tool_use", "id": "t2", "name": "Write", "input": {"file_path": "/etc/denied"}}),
                    self.user([{"type": "tool_result", "tool_use_id": "t2", "is_error": True, "content": "denied"}]),
                    {**self.say("end_turn", {"type": "text", "text": "subagent"}), "isSidechain": True},
                    self.say("end_turn", {"type": "thinking", "thinking": ""})])
        self.assertIsNone(self.got(job))
        self.assertIsNone(self.got(job))  # end_turn on a thinking block is not the answer yet
        lines(log, [self.say("end_turn", {"type": "text", "text": "RESULT 1"})])
        self.assertIsNone(self.got(job))  # still busy: a stop hook may send it on
        lines(log, [{"type": "system", "subtype": "turn_duration"}])
        self.check_three_turns(job)
        lines(log, [self.user("second"), self.say("tool_use", {"type": "tool_use", "name": "Bash", "input": {"command": "sleep 9"}})])
        self.m.cancel(job["id"])
        self.assertEqual(self.h.calls[-1], ("keys", job["pane"], "esc"))
        lines(log, [self.user([{"type": "tool_result", "content": "rejected"}]),
                    self.user([{"type": "text", "text": "[Request interrupted by user for tool use]"}])])
        self.state(job["pane"], "idle")
        self.assertEqual(self.got(job)["status"], "cancelled")


class Codex(Agents):
    def ev(self, kind, **p):
        return {"type": "event_msg", "payload": {"type": kind, **p}}

    def item(self, kind, **p):
        return self.ev("item_completed", item={"type": kind, **p})

    def test_reads_token_deltas_and_ignores_repeated_total_usage(self):
        def usage(input_tokens, cached_input_tokens, output_tokens):
            return {"input_tokens": input_tokens, "cached_input_tokens": cached_input_tokens,
                    "output_tokens": output_tokens}

        log = self.dir / "codex.jsonl"
        first = self.ev("token_count", info={"last_token_usage": usage(100, 20, 10),
                                             "total_token_usage": usage(100, 20, 10)})
        cumulative = self.ev("token_count", info={"total_token_usage": usage(160, 32, 19)})
        lines(log, [self.ev("task_started"), self.ev("token_count", info=None), first, first, cumulative,
                    self.ev("task_complete", last_agent_message="First result"),
                    self.ev("task_started"), cumulative,
                    self.ev("token_count", info={"total_token_usage": usage(200, 37, 25)}),
                    self.ev("token_count", info={"last_token_usage": usage(15, 3, 2)}),
                    self.ev("token_count", info={"total_token_usage": usage(215, 40, 27)}),
                    self.ev("task_complete", last_agent_message="Second result")])
        parsed = self.m._worker({"agent": "codex"}).read({}, log)
        self.assertEqual([t.final for t in parsed.values()], ["First result", "Second result"])
        self.assert_tokens(parsed[1], 160, 32, 19)
        self.assert_tokens(parsed[2], 55, 8, 8)

    def test_turns(self):
        (self.data / "codex/config.toml").write_text('[mcp_servers.orchmcp]\ncommand = "x"\n')
        job, cmd = self.start("codex", model="gpt-6.2-sol", effort="max")
        args = shlex.split(cmd)
        self.assertEqual(args[:3], ["codex", "-m", "gpt-6.2-sol"])
        overrides = [args[i + 1] for i, arg in enumerate(args) if arg == "-c"]
        self.assertEqual(overrides, ['model_reasoning_effort="max"', "mcp_servers.orchmcp.enabled=false",
                                     f'mcp_servers.orchmcp.env.ORCHMCP_JOB="{job["id"]}"'])
        day = self.data / "codex/sessions/2026/12/19"
        lines(day / f"rollout-2026-12-19T15-00-00-{'0' * 36}.jsonl", [self.item("UserMessage", content=[{"type": "text", "text": "other"}])])
        log = day / f"rollout-2026-12-19T15-05-18-{'1' * 36}.jsonl"
        job["started"] = 0
        lines(log, [self.ev("task_started"), {"type": "turn_context", "payload": {"model": "m1"}},
                    self.item("UserMessage", content=[{"type": "text", "text": f"[{workers.marker(job)}: ...]"}]),
                    self.item("AgentMessage", content=[{"type": "Text", "text": "I'll do it"}]),
                    self.item("FileChange", changes={f"{self.cwd}/hello.txt": {"type": "add"}}),
                    self.item("CommandExecution", command=["/bin/bash", "-lc", "wc -l hello.txt"])])
        self.assertIsNone(self.got(job))
        self.assertEqual(job["session"], "1" * 36)
        lines(log, [self.item("AgentMessage", content=[{"type": "Text", "text": "RESULT 1"}]),
                    self.ev("task_complete", last_agent_message="RESULT 1")])
        self.check_three_turns(job)
        self.assertEqual(self.m.result(job["id"], "turn")["steps"], ["edit: " + f"{self.cwd}/hello.txt", "shell: wc -l hello.txt"])
        lines(log, [self.ev("task_started"), self.ev("error", message="usage limit reached"), self.ev("task_complete", last_agent_message=None)])
        self.state(job["pane"], "idle")
        v = self.got(job)
        self.assertEqual((v["status"], v["reason"], v["final"]), ("failed", "error", "usage limit reached"))
        lines(log, [self.ev("task_started")])  # the user goes on by hand
        self.m.tick()
        self.assertEqual((job["status"], job["target"]), ("working", 3))


class AgyAgent(Agents):
    """Antigravity CLI: one transcript_full.jsonl per conversation, under its brain folder."""

    AGY_COMMAND = (
        "● Ran (python3 -c \"import calc; print(calc.add(2,3))\") (ctrl+o to expand)\n\nCommand\n" + "─" * 95 + "\n"
        "\nRequesting permission for:\n   python3 -c \"import calc; print(calc.add(2,3))\"\n\nRun this command?\n"
        "> 1. Yes, run command\n"
        "  2. Yes, and always allow in this conversation for commands that start with 'python3 -c\n"
        "\"import calc; print(calc.add(2,3))'\"\n"
        "  3. Yes, and always allow for commands that start with 'python3 -c \"import calc;\n"
        "print(calc.add(2,3))'\" (Persist to settings.json)\n"
        "  4. No, cancel\n\n"
        "  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command\n"
        "esc to cancel                  accept-edits · Gemini Neon · high · ⚑ 1 needs you · alt+[ agents\n")
    AGY_MCP = (
        "MCP\n" + "─" * 95 + "\n\norchprobe/nap\n\nAllow calling this tool?\n"
        "> 1. Yes, allow tool call\n"
        "  2. Yes, and always allow tool 'orchprobe/nap' in this conversation\n"
        "  3. Yes, and always allow tool 'orchprobe/nap' (Persist to settings.json)\n"
        "  4. No, deny tool call\n"
        "  5. No, and always deny tool 'orchprobe/nap' in this conversation\n"
        "  6. No, and always deny tool 'orchprobe/nap' (Persist to settings.json)\n\n"
        "  ↑/↓ Navigate · tab Amend\n"
        "esc to cancel                  accept-edits · Gemini Neon · high · ⚑ 1 needs you · alt+[ agents\n")
    AGY_TRUST = (
        "Accessing workspace:\n\n/tmp/acme-100000/s/123456789012/scratchpad/probe\n\nDo you trust the contents of this project?\n\n"
        "Antigravity CLI requires permission to read, edit, and execute files here.\n\n"
        "  Yes, I trust this folder\n> No, exit\n\n  ↑/↓ Navigate · enter Confirm\n"
        + " " * 62 + "accept-edits · Gemini Neon · high\n")
    AGY_TRUST_NARROW = (  # the same prompt on a 24-column screen: the option text wraps back to column 0
        "Do you trust the\ncontents of this\nproject?\nAntigravity CLI requires\npermission to read,\n"
        "edit, and execute files\nhere.\n\n> Yes, I trust this\nfolder\n  No, exit\n\n  ↑/↓ Navigate\n  enter Confirm\n")

    def row(self, step, typ, source="MODEL", status="DONE", **kw):
        return {"step_index": step, "source": source, "type": typ, "status": status,
                "created_at": "2026-12-20T07:52:45Z", **kw}

    def ask(self, job, text="do it"):
        return self.row(0, "USER_INPUT", "USER_EXPLICIT",
                        content=f"<USER_REQUEST>\n[{workers.marker(job)}] {text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>")

    def transcript(self, job, session="conv-1"):
        return self.data / "agy" / "brain" / session / ".system_generated" / "logs" / "transcript_full.jsonl"

    def settings_of(self, cmd):
        parts = shlex.split(cmd)  # the settings are never on the command line: only the path of their file is
        return json.loads(Path(parts[parts.index("--settings") + 1]).read_text())

    def merged(self, cmd):
        """The settings a read-only agy command passes: the merged ones, in the file next to the brief."""
        return json.loads(Path(cmd[cmd.index("--settings") + 1]).read_text())

    def test_reads_usage_from_planner_steps_in_each_turn(self):
        job = {"session": "conv-1"}
        log = self.transcript(job)
        lines(log, [self.row(0, "USER_INPUT", "USER_EXPLICIT", content="First task"),
                    self.row(1, "PLANNER_RESPONSE", input_tokens=100, cache_read_tokens=30, output_tokens=7,
                             tool_calls=[{"name": "read_file", "args": {"Path": "greet.py"}}]),
                    self.row(2, "GENERIC", content="Read greet.py", input_tokens=999),
                    self.row(3, "PLANNER_RESPONSE", content="First result", input_tokens=180,
                             cache_read_tokens=80, output_tokens=13),
                    self.row(4, "USER_INPUT", "USER_EXPLICIT", content="Follow-up"),
                    self.row(5, "PLANNER_RESPONSE", content="Second result", input_tokens=5, output_tokens=3)])
        parsed = self.m._worker({"agent": "agy"}).read(job, log)
        self.assertEqual([t.final for t in parsed.values()], ["First result", "Second result"])
        self.assert_tokens(parsed[1], 280, 110, 20)
        self.assert_tokens(parsed[2], 5, 0, 3)

    def test_running_planner_response_does_not_end_the_turn(self):
        job, _ = self.start("agy")
        log = self.transcript(job)
        lines(log, [self.ask(job), self.row(1, "PLANNER_RESPONSE", status="RUNNING", content="Partial text")])
        self.state(job["pane"], "idle")
        self.assertIsNone(self.got(job))  # locate the session
        worker = self.m._worker(job)
        parsed = worker.read(job, log)[1]
        self.assertEqual((parsed.final, parsed.ended, parsed.reason), ("Partial text", False, None))
        self.assertIsNone(self.got(job))
        self.assertEqual(job["status"], "working")
        lines(log, [self.row(1, "PLANNER_RESPONSE", status="DONE", content="Complete result")])
        v = self.got(job)
        self.assertEqual((v["status"], v["final"]), ("done", "Complete result"))

    def test_error_status_on_planner_response_ends_the_turn(self):
        job, _ = self.start("agy")
        log = self.transcript(job)
        lines(log, [self.ask(job), self.row(1, "PLANNER_RESPONSE", status="ERROR", error="Gateway unavailable")])
        self.state(job["pane"], "idle")
        self.assertIsNone(self.got(job))
        parsed = self.m._worker(job).read(job, log)[1]
        self.assertEqual((parsed.ended, parsed.reason, parsed.final), (True, "error", "Gateway unavailable"))
        v = self.got(job)
        self.assertEqual((v["status"], v["reason"], v["final"]), ("failed", "error", "Gateway unavailable"))

    def test_detects_ask_question_until_the_tool_result_arrives(self):
        job = {"session": "conv-1"}
        log = self.transcript(job)
        worker = self.m._worker({"agent": "agy"})
        questions = [{"question": "Which format?", "options": [{"label": "Text"}, {"label": "JSON"}]}]
        ask = {"name": "ask_question", "args": {"questions": questions}}
        for fields, question_call in (({"tool_calls": [{"name": "read_file", "args": {}}, ask]}, 1), (ask, 0)):
            with self.subTest(fields=fields):
                lines(log, [self.row(0, "USER_INPUT", "USER_EXPLICIT", content="Export the report"),
                            self.row(1, "PLANNER_RESPONSE", status="RUNNING", **fields)], mode="w")
                if question_call:
                    lines(log, [self.row(2, "TOOL_RESULT", content="Read the report")])
                parsed = worker.read(job, log)[1]
                self.assertFalse(parsed.ended)
                self.assertEqual(parsed.question, {"call": (1, question_call), "questions": questions})
                lines(log, [self.row(3, "TOOL_RESULT", "USER_EXPLICIT", content="JSON")])
                self.assertIsNone(worker.read(job, log)[1].question)

    def test_turns(self):
        job, cmd = self.start("agy", model="gemini-4-neon-high", effort="high")
        args = shlex.split(cmd)
        self.assertEqual(args[:8], ["agy", "--mode", "auto", "--no-server", "--model", "gemini-4-neon-high",
                                    "--effort", "high"])
        self.assertIn("--prompt-interactive", args)
        self.assertNotIn("--server", args)
        self.assertEqual(self.settings_of(cmd), {"permissions": {"deny": AGY_WORKER_DENIES}})
        log = self.transcript(job)
        lines(log, [self.ask(job)])
        # other conversations: one with another job's marker, one whose first row is not ours at all
        lines(self.transcript(job, "conv-0"), [self.row(0, "USER_INPUT", "USER_EXPLICIT", content="[orchmcp job w2 other] x")])
        lines(self.transcript(job, "conv-2"), [self.row(0, "PLANNER_RESPONSE"), self.ask(job)])
        self.m.tick()
        self.assertEqual((job["session"], job["record"]), ("conv-1", str(log)))
        lines(log, [self.row(1, "PLANNER_RESPONSE", model="m1", tool_calls=[
                        {"name": "edit_file", "args": {"Path": f"{self.cwd}/hello.txt", "Target": "a", "Replacement": "b"}}]),
                    self.row(2, "GENERIC", content="Made 1 replacement in hello.txt"),
                    self.row(3, "PLANNER_RESPONSE", model="m1", content="RESULT 1")])
        self.m.tick()
        self.state(job["pane"], "done")  # herdr says done when agy ends its turn
        self.check_three_turns(job)
        lines(log, [self.row(4, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>\nsecond\n</USER_REQUEST>"),
                    self.row(5, "PLANNER_RESPONSE", model="m1", tool_calls=[
                        {"name": "run_command", "args": {"CommandLine": "for i in $(seq 9); do sleep 3; done", "toolSummary": "tick"}}])])
        self.m.cancel(job["id"])
        self.assertEqual(self.h.calls[-1], ("keys", job["pane"], "esc"))
        lines(log, [self.row(6, "GENERIC", status="CANCELED", content="Step was canceled")])
        self.state(job["pane"], "idle")
        self.clock.t += 10
        self.assertEqual(self.got(job)["status"], "cancelled")

    def test_denied_edit_is_not_listed_as_changed(self):
        job, _ = self.start("agy")
        lines(self.transcript(job), [
            self.ask(job),
            self.row(1, "PLANNER_RESPONSE", model="m1", tool_calls=[
                {"name": "edit_file", "args": {"Path": f"{self.cwd}/hello.txt", "Target": "a", "Replacement": "b"}},
                {"name": "write_file", "args": {"Path": f"{self.cwd}/new.txt", "Content": "x"}}]),
            self.row(2, "GENERIC", status="ERROR", error="permission check failed for write_file", content="Encountered error in step execution"),
            self.row(3, "GENERIC", status="ERROR", error="permission check failed for write_file", content="Encountered error in step execution"),
            self.row(4, "PLANNER_RESPONSE", model="m1", content="Both were denied.")])
        self.m.tick()
        self.state(job["pane"], "done")
        v = self.got(job)
        self.assertEqual((v["status"], v["final"], v["files"]), ("done", "Both were denied.", []))

    def test_error_message_fails_the_job(self):
        job, _ = self.start("agy")
        lines(self.transcript(job), [self.ask(job, "Say hi."),
                                     self.row(1, "ERROR_MESSAGE", "SYSTEM_SDK", error="You have reached your quota")])
        self.m.tick()
        self.state(job["pane"], "idle")
        v = self.got(job)
        self.assertEqual((v["status"], v["reason"], v["final"]), ("failed", "error", "You have reached your quota"))

    def test_background_command(self):
        job, _ = self.start("agy")
        log = self.transcript(job)
        task = "1dcd7b74-4e55-4621-a870-c64de834130e/task-8"
        lines(log, [self.ask(job, "run it in the background"),
                    self.row(1, "PLANNER_RESPONSE", model="m1", tool_calls=[
                        {"name": "run_command", "args": {"CommandLine": "sleep 20; echo finished", "toolSummary": "background sleep"}}]),
                    self.row(2, "GENERIC", status="RUNNING",
                             content=f"Tool is running as a background task with task id: {task}\nTask logs are available"),
                    self.row(3, "PLANNER_RESPONSE", model="m1", content="Ending my turn while it runs.")])
        self.state(job["pane"], "done")  # herdr already shows it done while the command runs
        self.m.tick()
        self.assertIsNone(self.got(job))  # answered, but the command is still running
        lines(log, [self.row(4, "SYSTEM_MESSAGE", "SYSTEM",
                             content=f'<SYSTEM_MESSAGE>\n[Message] content=Task id "{task}" finished with result:\nDuration: 20s\n</SYSTEM_MESSAGE>')])
        self.assertIsNone(self.got(job))  # finished, but agy has not answered it yet
        lines(log, [self.row(5, "PLANNER_RESPONSE", model="m1", content="It finished with code 0.")])
        v = self.got(job)
        self.assertEqual((v["status"], v["final"]), ("done", "It finished with code 0."))

    def test_user_typing_on_while_a_command_is_open_reopens_the_turn(self):
        job, _ = self.start("agy")
        log = self.transcript(job)
        task = "conv-1/task-8"
        lines(log, [self.ask(job, "run it in the background"),
                    self.row(1, "PLANNER_RESPONSE", model="m1", tool_calls=[
                        {"name": "run_command", "args": {"CommandLine": "sleep 20", "toolSummary": "background sleep"}}]),
                    self.row(2, "GENERIC", status="RUNNING", content=f"Tool is running as a background task with task id: {task}"),
                    self.row(3, "PLANNER_RESPONSE", model="m1", content="Ending my turn while it runs.")])
        self.state(job["pane"], "done")
        self.m.tick()
        self.assertIsNone(self.got(job))  # answered with an interim text, but the command is still running
        lines(log, [self.row(4, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>\nthanks, now stop it\n</USER_REQUEST>")])
        self.state(job["pane"], "idle")
        self.m.tick()
        self.assertIsNone(self.got(job))  # the turn before is not over: the job must not end with the interim text
        lines(log, [self.row(5, "PLANNER_RESPONSE", model="m1", content="Stopping it.")])
        self.state(job["pane"], "done")
        v = self.got(job)
        self.assertEqual((v["status"], v["final"]), ("done", "Stopping it."))

    def test_takes_text_only_on_agy_s_input_line(self):
        job, _ = self.start("agy")
        w = self.m._worker(job)
        self.h.screen = AGY_IDLE_HALF
        self.assertTrue(w.takes_text(job))
        self.h.screen = AGY_BUSY_NARROW
        self.assertTrue(w.takes_text(job))
        self.h.screen = self.AGY_COMMAND  # a command prompt: Enter would answer it
        self.assertFalse(w.takes_text(job))
        self.h.screen = self.AGY_TRUST
        self.assertFalse(w.takes_text(job))
        with mock.patch.object(self.h, "read", side_effect=OSError("gone")):
            self.assertFalse(w.takes_text(job))  # a screen we cannot read
        self.assertTrue(workers.Worker(self.h, "x", {}).takes_text(job))  # the other agents as they are

    def test_a_command_left_running_does_not_hold_the_job_for_ever(self):
        job, _ = self.start("agy")
        lines(self.transcript(job), [
            self.ask(job, "start the dev server"),
            self.row(1, "PLANNER_RESPONSE", model="m1", tool_calls=[
                {"name": "run_command", "args": {"CommandLine": "./dev-server", "toolSummary": "dev server"}}]),
            self.row(2, "GENERIC", status="RUNNING", content="Tool is running as a background task with task id: dev/task-1"),
            self.row(3, "PLANNER_RESPONSE", model="m1", content="The dev server is running; I'll end my turn.")])
        self.state(job["pane"], "done")
        self.m.tick()
        self.assertIsNone(self.got(job))
        self.clock.t += workers.Agy.BACKGROUND_S  # nothing more in the transcript for this long
        v = self.got(job)
        self.assertEqual((v["status"], v["final"]), ("done", "The dev server is running; I'll end my turn."))

    def test_a_canceled_background_command_does_not_hold_the_job(self):
        job, _ = self.start("agy")
        log = self.transcript(job)
        task = "conv-1/task-9"
        lines(log, [self.ask(job, "run it in the background"),
                    self.row(1, "PLANNER_RESPONSE", model="m1", tool_calls=[
                        {"name": "run_command", "args": {"CommandLine": "sleep 20", "toolSummary": "background sleep"}}]),
                    self.row(2, "GENERIC", status="RUNNING",
                             content=f"Tool is running as a background task with task id: {task}"),
                    self.row(3, "PLANNER_RESPONSE", model="m1", content="Ending my turn while it runs.")])
        self.state(job["pane"], "done")
        self.m.tick()
        self.assertIsNone(self.got(job))  # answered, but the command is still running
        lines(log, [self.row(4, "SYSTEM_MESSAGE", "SYSTEM",
                             content=f'<SYSTEM_MESSAGE>\n[Message] content=Task id "{task}" was canceled with result:\nUser canceled\n</SYSTEM_MESSAGE>')])
        v = self.got(job)  # canceled: agy will not answer it again, so nothing holds the job
        self.assertEqual((v["status"], v["final"]), ("done", "Ending my turn while it runs."))

    def test_one_system_message_can_hold_several_task_results(self):
        job, _ = self.start("agy")
        log = self.transcript(job)
        lines(log, [self.ask(job, "run both in the background"),
                    self.row(1, "PLANNER_RESPONSE", model="m1", tool_calls=[
                        {"name": "run_command", "args": {"CommandLine": "sleep 20", "toolSummary": "a"}},
                        {"name": "run_command", "args": {"CommandLine": "sleep 30", "toolSummary": "b"}}]),
                    self.row(2, "GENERIC", status="RUNNING", content="Tool is running as a background task with task id: t-1"),
                    self.row(3, "GENERIC", status="RUNNING", content="Tool is running as a background task with task id: t-2"),
                    self.row(4, "PLANNER_RESPONSE", model="m1", content="Both are running.")])
        self.state(job["pane"], "done")
        self.m.tick()
        self.assertIsNone(self.got(job))
        lines(log, [self.row(5, "SYSTEM_MESSAGE", "SYSTEM",
                             content='[Message] Task id "t-1" finished with result:\n0\n'
                                     '[Message] Task id "t-2" was canceled with result:\ncanceled')])
        self.assertIsNone(self.got(job))  # t-1 finished: agy must still answer it
        lines(log, [self.row(6, "PLANNER_RESPONSE", model="m1", content="Done.")])
        self.assertEqual(self.got(job)["final"], "Done.")

    def test_a_new_user_input_starts_with_no_open_tasks(self):
        job, _ = self.start("agy")
        log = self.transcript(job)
        lines(log, [self.ask(job, "start the dev server"),
                    self.row(1, "PLANNER_RESPONSE", model="m1", tool_calls=[
                        {"name": "run_command", "args": {"CommandLine": "./dev-server", "toolSummary": "dev server"}}]),
                    self.row(2, "GENERIC", status="RUNNING", content="Tool is running as a background task with task id: dev/task-1"),
                    self.row(3, "PLANNER_RESPONSE", model="m1", content="The dev server is running.")])
        self.state(job["pane"], "done")
        self.m.tick()
        self.assertIsNone(self.got(job))  # the dev server holds this turn
        lines(log, [self.row(4, "USER_INPUT", "USER_EXPLICIT", content="<USER_REQUEST>\nthanks, now stop it\n</USER_REQUEST>"),
                    self.row(5, "PLANNER_RESPONSE", model="m1", content="Stopping it.")])
        v = self.got(job)  # the new turn is not held by the command left over from the earlier one
        self.assertEqual((v["status"], v["final"]), ("done", "Stopping it."))

    def test_a_first_row_that_is_not_an_object_is_skipped(self):
        job, _ = self.start("agy")
        lines(self.transcript(job, "conv-3"), [[1, 2], self.ask(job)])  # valid JSON, but not a row we know
        lines(self.transcript(job), [self.ask(job)])
        self.m.tick()
        self.assertEqual(job["session"], "conv-1")  # the broken first row did not stop the search

    def test_a_declined_command_ends_the_job_as_failed(self):
        job, _ = self.start("agy")
        lines(self.transcript(job), [
            self.ask(job, "touch x1.txt"),
            self.row(1, "PLANNER_RESPONSE", model="m1", tool_calls=[
                {"name": "run_command", "args": {"CommandLine": "touch x1.txt", "toolSummary": "touch x1.txt"}}]),
            self.row(2, "GENERIC", status="ERROR", content="Encountered error in step execution",
                     error='permission check failed for unsandboxed "touch x1.txt": user denied permission to run command:\ntouch x1.txt\nDo not attempt to circumvent this denial.')])
        self.m.tick()  # the session is found
        self.state(job["pane"], "idle")  # herdr shows agy idle; nothing follows in the transcript
        v = self.got(job)
        self.assertEqual((v["status"], v["final"]), ("failed", "The user declined this: touch x1.txt"))

    def test_report_note_is_compact(self):
        job, _ = self.start("agy")
        brief = Path(job["brief"]).read_text()
        note = "- Work directly and finish or stop background commands before replying."
        self.assertEqual(self.m._worker(job).report_note(job), [note])
        self.assertIn(note, brief.splitlines())

    def test_explicit_server_flag_replaces_no_server(self):
        self.cfg["agents"]["agy"]["args"].append("--server")
        _, cmd = self.start("agy")
        args = shlex.split(cmd)
        self.assertEqual(args.count("--server"), 1)
        self.assertNotIn("--no-server", args)
        self.assertEqual(self.settings_of(cmd), {"permissions": {"deny": AGY_WORKER_DENIES}})

    def test_read_only_keeps_the_users_saved_rules(self):
        (self.data / "agy/settings.json").write_text(json.dumps(
            {"modelSelection": "gemini", "permissions": {"allow": ["run_command(git status)"],
                                                         "ask": ["write_file(*.md)"], "deny": ["read_file(secrets)"]}}))
        _, cmd = self.start("agy", role="planner")
        parts = shlex.split(cmd)
        self.assertEqual(parts.count("--settings"), 1)
        s = self.settings_of(cmd)
        self.assertNotIn("modelSelection", s)  # only the permissions leave the saved file
        self.assertNotIn("gemini", cmd)  # and nothing of the saved settings is on the command line
        self.assertEqual(s["permissions"], {"allow": ["run_command(git status)"], "ask": ["write_file(*.md)"],
                                            "deny": ["read_file(secrets)", *AGY_READ_ONLY_DENIES]})
        _, cmd = self.start("agy")
        self.assertEqual(self.settings_of(cmd)["permissions"], {
            "allow": ["run_command(git status)"], "ask": ["write_file(*.md)"],
            "deny": ["read_file(secrets)", *AGY_WORKER_DENIES],
        })

    def test_missing_or_empty_saved_settings_mean_no_saved_rules(self):
        _, cmd = self.start("agy", role="planner")  # no settings.json at all
        self.assertEqual(self.settings_of(cmd), {"permissions": {"deny": AGY_READ_ONLY_DENIES}})
        (self.data / "agy/settings.json").write_text("")
        _, cmd = self.start("agy", role="planner")
        self.assertEqual(self.settings_of(cmd), {"permissions": {"deny": AGY_READ_ONLY_DENIES}})

    def test_a_broken_saved_settings_file_fails_the_start(self):
        # the user's deny rules must not be lost silently: a saved file that exists and cannot be used stops the job
        job = {"id": "w1", "cwd": str(self.cwd), "read_only": True, "brief": str(self.dir / "w1.md")}
        w = self.m._worker({"agent": "agy"})
        for bad in ("{broken", '["not an object"]'):
            (self.data / "agy/settings.json").write_text(bad)
            with self.assertRaisesRegex(workers.StartFailed, "settings"):
                w.command(job)

    def test_the_settings_file_is_used_even_without_a_flag(self):
        # a read-only job's merged settings are always in a 0600 file next to the brief, never on the command line
        job = {"id": "w1", "cwd": str(self.cwd), "read_only": True, "brief": str(self.dir / "w1.md")}
        w = self.m._worker({"agent": "agy"})
        Path(job["brief"]).with_suffix(".settings.json").write_text("stale")  # an old file of that name: not in the way
        cmd = w.command(job)
        self.assertEqual(cmd.count("--settings"), 1)  # no --settings was given: one of ours, and a path
        p = Path(cmd[cmd.index("--settings") + 1])
        self.assertEqual(p, self.dir / "w1.settings.json")
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(p.read_text()), {"permissions": {"deny": AGY_READ_ONLY_DENIES}})

    def test_every_settings_flag_is_taken_out_and_merged_once(self):
        (self.data / "agy/settings.json").write_text(json.dumps({"permissions": {"deny": ["saved-deny"]}}))
        (self.cwd / "a.json").write_text(json.dumps({"theme": "a", "permissions": {"deny": ["first"]}}))
        (self.cwd / "b.json").write_text(json.dumps({"permissions": {"deny": ["second"]}, "theme": "b"}))
        job = {"id": "w1", "cwd": str(self.cwd), "read_only": True, "brief": str(self.dir / "w1.md")}
        self.cfg["agents"]["agy"]["args"] = ["--mode", "auto", "--settings", "a.json", "--mode", "x"]
        self.cfg["agents"]["agy"]["read_only_args"] = ["--settings=b.json"]
        cmd = self.m._worker({"agent": "agy"}).command(job)
        self.assertEqual(cmd.count("--settings"), 1)  # all of the user's taken out, exactly one added
        s = self.merged(cmd)
        self.assertEqual(s["theme"], "b")  # the later one wins for everything but the rules
        self.assertEqual(s["permissions"]["deny"], ["saved-deny", "first", "second", *AGY_READ_ONLY_DENIES])
        self.assertNotIn("a.json", " ".join(cmd))  # the user's files stay off the command line
        self.assertNotIn("b.json", " ".join(cmd))
        # a model or effort value that looks like --settings is not the user's settings: it stays what it is
        self.cfg["agents"]["agy"]["args"] = []
        self.cfg["agents"]["agy"]["read_only_args"] = []
        cmd = self.m._worker({"agent": "agy"}).command(dict(job, model="--settings=not-mine"))
        self.assertEqual(cmd.count("--settings"), 1)  # ours only
        self.assertIn("--settings=not-mine", cmd)

    def test_send_goes_through_type_and_stops_at_a_prompt(self):
        job, _ = self.start("agy")
        w = self.m._worker(job)
        w.send(job, "hello")  # Agents.start leaves agy's input line on the screen
        self.assertIn(("prompt", job["pane"], "hello"), self.h.calls)
        self.h.screen = "Run this command?\n> 1. Yes, run command\n  2. No, cancel\n\n  ↑/↓ Navigate · tab Amend\n"
        with self.assertRaises(workers.NotReady):
            w.send(job, "hello")  # a prompt came up between the check and the typing: nothing is typed
        self.assertEqual(sum(c[0] == "prompt" for c in self.h.calls), 1)

    def test_a_refused_send_changes_nothing(self):
        self.cfg["agents"]["agy"]["record"] = False
        job, _ = self.start("agy")
        w = self.m._worker(job)
        self.h.agent_state.pop(job["pane"])
        self.m.tick()  # started
        self.state(job["pane"], "idle")
        self.m.tick()  # the first prompt goes in: the screen shows the input line
        self.assertTrue(job["reports"]["prompted"])
        self.h.screen = "Run this command?\n> 1. Yes, run command\n  2. No, cancel\n\n  ↑/↓ Navigate · tab Amend\n"
        before = dict(job["reports"])
        old = w.path(job, job["reports"]["turn"])
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text("late report")
        with self.assertRaises(workers.NotReady):
            w.send(job, "more")
        self.assertEqual(job["reports"], before)  # the turn is not advanced, nothing marked interrupted
        self.assertEqual(old.read_text(), "late report")  # the old report is still there

    def test_saved_settings_of_the_wrong_shape_are_left_out(self):
        for bad in ('{"permissions": "nope"}', '{"permissions": {"deny": 5}}', '{"permissions": {"deny": null}}'):
            (self.data / "agy/settings.json").write_text(bad)
            _, cmd = self.start("agy", role="planner")
            self.assertEqual(self.settings_of(cmd), {"permissions": {"deny": AGY_READ_ONLY_DENIES}})

    def test_inline_settings_are_merged_into_the_settings_file(self):
        (self.data / "agy/settings.json").write_text(json.dumps(
            {"theme": "dark", "permissions": {"deny": ["read_file(secrets)"]}}))
        self.cfg["agents"]["agy"]["args"] = ["--mode", "auto", "--settings", '{"theme": "light"}']
        _, cmd = self.start("agy", role="planner")  # no permissions there: they come from the saved settings
        self.assertEqual(cmd.count("--settings"), 1)  # the user's flag is taken out; the file's path is passed
        s = self.settings_of(cmd)
        self.assertEqual((s["theme"], s["permissions"]["deny"]), ("light", ["read_file(secrets)", *AGY_READ_ONLY_DENIES]))
        self.cfg["agents"]["agy"]["args"] = ["--mode", "auto", "--settings", '{"permissions": {"deny": ["mine"]}}']
        _, cmd = self.start("agy", role="planner")  # its own permissions: the saved rules stay in, without duplicates
        s = self.settings_of(cmd)
        self.assertEqual((s.get("theme"), s["permissions"]["deny"]),
                         (None, ["read_file(secrets)", "mine", *AGY_READ_ONLY_DENIES]))
        _, cmd = self.start("agy")
        self.assertEqual(shlex.split(cmd).count("--settings"), 1)
        s = self.settings_of(cmd)
        self.assertEqual(s["permissions"]["deny"], ["read_file(secrets)", "mine", *AGY_WORKER_DENIES])

    def test_a_settings_file_stays_off_the_command_line(self):
        (self.dir / "briefs").mkdir()
        job = {"id": "w1", "cwd": str(self.cwd), "read_only": True, "brief": str(self.dir / "briefs" / "w1.md")}
        (self.cwd / "user.json").write_text(json.dumps({"theme": "light", "permissions": {"allow": ["run_command(ls)"]}}))
        self.cfg["agents"]["agy"]["args"] = ["--mode", "auto", "--settings", "user.json"]  # relative to the job's folder
        w = self.m._worker({"agent": "agy"})
        cmd = w.command(job)
        self.assertEqual(cmd.count("--settings"), 1)
        p = Path(cmd[cmd.index("--settings") + 1])
        self.assertEqual(p, self.dir / "briefs" / "w1.settings.json")  # next to the job's brief
        self.assertNotIn("user.json", " ".join(cmd))  # the file and its contents stay off the command line
        self.assertNotIn("run_command(ls)", " ".join(cmd))  # they may hold keys
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)  # created with that mode, never changed after
        self.assertEqual(json.loads(p.read_text()),
                         {"theme": "light", "permissions": {"allow": ["run_command(ls)"], "deny": AGY_READ_ONLY_DENIES}})
        w.closed(job, True)
        self.assertFalse(p.exists())

    def test_a_settings_file_path_is_resolved(self):
        home = self.dir / "home"
        home.mkdir()
        (home / "u.json").write_text('{"permissions": {"deny": ["mine"]}}')
        job = {"id": "w1", "cwd": str(self.cwd), "read_only": True, "brief": str(self.dir / "w1.md")}
        w = self.m._worker({"agent": "agy"})
        self.cfg["agents"]["agy"]["args"] = ["--settings", "~/u.json"]
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            cmd = w.command(job)
        s = json.loads(Path(cmd[cmd.index("--settings") + 1]).read_text())
        self.assertEqual(s["permissions"]["deny"], ["mine", *AGY_READ_ONLY_DENIES])

    def test_a_broken_settings_value_fails_the_start(self):
        job = {"id": "w1", "cwd": str(self.cwd), "read_only": True, "brief": str(self.dir / "w1.md")}
        w = self.m._worker({"agent": "agy"})
        for value in (str(self.dir / "missing.json"), "{broken", '{"permissions": 5,'):
            self.cfg["agents"]["agy"]["args"] = ["--settings", value]
            with self.assertRaisesRegex(workers.StartFailed, "settings"):
                w.command(job)

    def test_the_equals_form_of_settings_is_recognised(self):
        job = {"id": "w1", "cwd": str(self.cwd), "read_only": True, "brief": str(self.dir / "w1.md")}
        w = self.m._worker({"agent": "agy"})
        self.cfg["agents"]["agy"]["args"] = ['--settings={"permissions": {"deny": ["mine"]}}']
        cmd = w.command(job)
        self.assertEqual(cmd.count("--settings"), 1)  # the equals form is taken out; one flag of ours is added
        s = self.merged(cmd)
        self.assertEqual(s["permissions"]["deny"], ["mine", *AGY_READ_ONLY_DENIES])
        (self.cwd / "u.json").write_text("{}")
        self.cfg["agents"]["agy"]["args"] = ["--settings=u.json"]
        cmd = w.command(job)
        p = Path(cmd[cmd.index("--settings") + 1])
        self.assertEqual(p, self.dir / "w1.settings.json")  # a file: the merged settings go next to the brief
        self.assertEqual(json.loads(p.read_text())["permissions"]["deny"], AGY_READ_ONLY_DENIES)

    def test_rules_are_merged_never_lost(self):
        (self.data / "agy/settings.json").write_text(json.dumps(
            {"permissions": {"allow": ["saved-allow"], "ask": ["saved-ask"], "deny": ["saved-deny"]}}))
        job = {"id": "w1", "cwd": str(self.cwd), "read_only": True, "brief": str(self.dir / "w1.md")}
        self.cfg["agents"]["agy"]["args"] = [
            "--settings", '{"theme": "light", "permissions": {"allow": ["given-allow"], "ask": ["given-ask"], '
                          '"deny": ["given-deny", "saved-deny"], "extra": 1}}']
        cmd = self.m._worker({"agent": "agy"}).command(job)
        s = self.merged(cmd)
        self.assertEqual(s["theme"], "light")  # the user's own keys stay
        self.assertEqual(s["permissions"], {"allow": ["given-allow"], "ask": ["saved-ask", "given-ask"],
                                            "deny": ["saved-deny", "given-deny", *AGY_READ_ONLY_DENIES], "extra": 1})

    def test_inline_settings_of_the_wrong_shape_fall_back_to_the_saved_ones(self):
        (self.data / "agy/settings.json").write_text(json.dumps(
            {"theme": "dark", "permissions": {"deny": ["read_file(secrets)"]}}))
        self.cfg["agents"]["agy"]["args"] = ["--mode", "auto", "--settings", '{"permissions": 5, "theme": "light"}']
        _, cmd = self.start("agy", role="planner")  # permissions of the wrong type: missing, the saved ones come
        s = self.settings_of(cmd)
        self.assertEqual((s["theme"], s["permissions"]["deny"]), ("light", ["read_file(secrets)", *AGY_READ_ONLY_DENIES]))

    def test_agy_menus(self):
        options, at = prompt.menu(self.AGY_COMMAND)
        self.assertEqual((at, [str(o) for o in options]), (0, [
            "1. Yes, run command",
            "2. Yes, and always allow in this conversation for commands that start with 'python3 -c \"import calc; print(calc.add(2,3))'\"",
            "3. Yes, and always allow for commands that start with 'python3 -c \"import calc; print(calc.add(2,3))'\" (Persist to settings.json)",
            "4. No, cancel"]))
        for choice in ("4", "No, cancel", "4. No, cancel"):
            self.assertEqual(prompt.pick(options, choice), 3)
        moved = (self.AGY_COMMAND.replace("> 1. Yes, run command", "  1. Yes, run command")
                                   .replace("  4. No, cancel", "> 4. No, cancel"))
        self.assertEqual(prompt.menu(moved)[1], 3)  # the cursor may be on any option
        self.assertTrue(prompt.same(self.AGY_COMMAND, moved))  # and only the cursor moved
        self.assertIsNone(prompt.menu(self.AGY_COMMAND.split("  ↑/↓ Navigate")[0]))  # ">" alone is not a cursor
        self.assertFalse(prompt.same("cat x > y", "cat x y"))
        options, at = prompt.menu(self.AGY_MCP)
        self.assertEqual((at, len(options)), (0, 6))
        self.assertEqual([prompt.pick(options, c) for c in ("5", "No, deny tool call",
                                                            "6. No, and always deny tool 'orchprobe/nap' (Persist to settings.json)")],
                         [4, 3, 5])
        options, at = prompt.menu(self.AGY_TRUST)  # no numbers in agy's trust prompt
        self.assertEqual((at, [o.text for o in options]), (1, ["Yes, I trust this folder", "No, exit"]))
        moved = (self.AGY_TRUST.replace("> No, exit", "  No, exit")
                              .replace("  Yes, I trust this folder", "> Yes, I trust this folder"))
        self.assertEqual((prompt.menu(moved)[1], prompt.same(self.AGY_TRUST, moved)), (0, True))

    def test_agy_menus_that_wrap_on_a_narrow_screen(self):
        options, at = prompt.menu(self.AGY_TRUST_NARROW)  # the option text wraps back to column 0
        self.assertEqual((at, [(o.text, o.more) for o in options]), (0, [("Yes, I trust this", "folder"), ("No, exit", "")]))
        self.assertEqual(prompt.pick(options, "Yes, I trust this folder"), 0)
        moved = (self.AGY_TRUST_NARROW.replace("> Yes, I trust this", "  Yes, I trust this")
                                   .replace("  No, exit", "> No, exit"))
        self.assertEqual(prompt.menu(moved)[1], 1)  # the cursor may be on either option
        self.assertTrue(prompt.same(self.AGY_TRUST_NARROW, moved))
        orphan = self.AGY_TRUST_NARROW.replace("here.\n\n> Yes", "here.\n> Yes")  # a line above the first option belongs to none
        self.assertIsNone(prompt.menu(orphan))

    def test_a_wrapped_line_starting_with_gt_is_content_not_a_cursor(self):
        menu = "Run this command?\n> 1. Yes\n  2. No\n\n  ↑/↓ Navigate · tab Amend\n"
        self.assertFalse(prompt.same("foo bar >\n> out.txt\n\n" + menu, "foo bar >\n  out.txt\n\n" + menu))
        moved = menu.replace("> 1. Yes", "  1. Yes").replace("  2. No", "> 2. No")
        self.assertTrue(prompt.same(menu, moved))  # and the real cursor is still taken out

    def test_a_changing_status_bar_below_the_footer_is_not_a_change(self):
        changed = self.AGY_COMMAND.replace("esc to cancel", "⚑ 1 needs you · alt+[")  # the bar below the footer moves
        self.assertTrue(prompt.same(self.AGY_COMMAND, changed))
        self.assertFalse(prompt.same(self.AGY_COMMAND, self.AGY_COMMAND.replace("Run this command?", "Run that command?")))
        self.assertFalse(prompt.same(self.AGY_COMMAND, self.AGY_COMMAND.replace("4. No, cancel", "4. No, maybe")))
        old = "Run this command?\n> 1. Yes\n  2. No\n\n  ↑/↓ Navigate · tab Amend\n" + "output\n" * 6 + "A\n"
        self.assertFalse(prompt.same(old, old.replace("A\n", "B\n")))  # a footer left over further up hides nothing

    def test_waiting_sees_a_menu_wherever_it_is_on_the_screen(self):
        self.assertTrue(prompt.waiting(self.AGY_COMMAND))
        self.assertFalse(prompt.waiting("Gemini Neon · high · ⚑ 0 need you\n? for shortcuts\n"))  # agy idle
        self.assertTrue(prompt.waiting(self.AGY_CMD_SPLIT))  # the footer broken between "↑/↓" and "Navigate"
        # answered: the input box is below the footer, so agy is back to its prompt line
        self.assertFalse(prompt.waiting(self.AGY_COMMAND + "\n" + "─" * 20 + "\n> hi\n" + "─" * 20 + "\n"))

    AGY_CMD_SPLIT = (AGY_COMMAND  # the footer broken between "↑/↓" and "Navigate", as a narrow pane wraps it
                     .replace("  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command",
                              "  ↑/↓\n Navigate · tab Amend · ctrl+g edit/expand command"))

    def test_still_ignores_below_the_menu_but_not_the_head(self):
        moved = (self.AGY_COMMAND.replace("> 1. Yes, run command", "  1. Yes, run command")
                                   .replace("  4. No, cancel", "> 4. No, cancel"))
        self.assertTrue(prompt.still(self.AGY_COMMAND, moved))
        self.assertFalse(prompt.still(self.AGY_COMMAND, self.AGY_COMMAND.replace("Run this command?", "Run that command?")))
        self.assertFalse(prompt.still(self.AGY_COMMAND, self.AGY_COMMAND.replace("4. No, cancel", "4. No, maybe")))
        self.assertFalse(prompt.still(self.AGY_COMMAND, "no menu here"))

    def test_still_rejects_shell_lines_below_the_menu(self):
        old = " Do you want to proceed?\n ❯ 1. Yes\n   2. No\n\n tab to amend · esc to cancel\n"
        for hint in ("tab to amend", "esc to cancel", "ctrl+x r to report unwanted prompt"):
            self.assertTrue(prompt.still(old, old.replace("tab to amend · esc to cancel", hint)), hint)
        for line in ("/ # echo pending", "Enter passphrase for key '/x'", "u1@box:~$ "):
            self.assertFalse(prompt.still(old, old + line + "\n"), line)

    def test_fuzzy_digits_do_not_collide_with_a_literal_hash(self):
        def screen(name):
            return f"cat > {name}\n" + "─" * 40 + "\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
        self.assertTrue(prompt.same(screen("issue-1.md"), screen("issue-2.md")))  # above the ─ line, digits count as equal
        self.assertTrue(prompt.still(screen("issue-1.md"), screen("issue-2.md")))
        self.assertFalse(prompt.same(screen("issue-#.md"), screen("issue-2.md")))  # a literal "#" is not a digit run
        self.assertFalse(prompt.still(screen("issue-#.md"), screen("issue-2.md")))

    def test_whole_screen_is_shown_and_compared(self):
        self.assertIn("divi", prompt.excerpt(AGY_WIDE_DIVIDER))
        self.assertIn("der-out.md", prompt.excerpt(AGY_WIDE_DIVIDER))
        self.assertIn("divider-out.md", prompt.excerpt(CLAUDE_DIVIDER))
        self.assertFalse(prompt.same(AGY_WIDE_DIVIDER, AGY_WIDE_DIVIDER.replace("divider", "other")))
        self.assertFalse(prompt.still(AGY_WIDE_DIVIDER, AGY_WIDE_DIVIDER.replace("divider", "other")))
        self.assertFalse(prompt.same(CLAUDE_DIVIDER, CLAUDE_DIVIDER.replace("divider-out.md", "other-out.md")))
        self.assertFalse(prompt.still(CLAUDE_DIVIDER, CLAUDE_DIVIDER.replace("divider-out.md", "other-out.md")))
        # a blinking mark and a counter above the last ─ line do not count as a change
        screen = "● Running… (12s)\n" + "─" * 40 + "\n Do you want to proceed?\n sleep 10\n ❯ 1. Yes\n   2. No\n"
        self.assertTrue(prompt.same(screen, screen.replace("● Running… (12s)", "  Running… (13s)")))
        self.assertFalse(prompt.same(screen, screen.replace("sleep 10", "sleep 20")))  # digits count from the ─ line on

    def test_blocked_report_and_answer_use_the_full_screen(self):
        job, _ = self.start("agy")
        pane = job["pane"]
        prefix = "Earlier output\n" + "\n".join(f"Log line {i}" for i in range(40))
        self.h.screen = prefix + "\n" + self.AGY_COMMAND
        self.state(pane, "blocked")
        self.m.tick()
        self.clock.t += 4
        v = self.got(job)
        self.assertEqual(v["status"], "blocked")
        self.assertEqual(v["screen"], prompt.excerpt(self.h.screen))
        self.assertIn("Run this command?", v["screen"])
        self.assertIn("4. No, cancel", v["screen"])
        self.assertIn(job["screen"], mcp.fmt_job(v))
        self.assertEqual(job["screen"], prompt.excerpt(self.h.screen))
        self.assertTrue(job["screen"].startswith("Earlier output\n"))

        self.h.screen = self.h.screen.replace("Earlier output", "Changed output")
        with mock.patch.object(self.h, "keys") as keys:
            with self.assertRaisesRegex(JobError, "no longer shows the prompt"):
                self.m.answer_prompt(job["id"], "1")
            keys.assert_not_called()

        def enter(p, *keys):
            self.h.screen = AGY_IDLE_HALF
            self.state(p, "working")

        with mock.patch.object(self.h, "keys", side_effect=enter) as keys:
            answer = self.m.answer_prompt(job["id"], "1")
            keys.assert_called_once_with(pane, "enter")
        self.assertEqual(answer["status"], "starting")
        self.assertIn("Yes, run command", answer["prompt_answer"])

    def test_agy_footer_cut_off_still_counts(self):
        cut = self.AGY_COMMAND.replace("  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command", "  ↑/↓ Navi")
        self.assertTrue(prompt.waiting(cut))
        self.assertFalse(prompt.ready(cut))
        self.assertFalse(prompt.waiting(" ❯ 1. Yes\n   2. No\n Enter to select · ↑/↓ to navigate · Esc to cancel\n"))  # other agents

    def test_a_footer_broken_over_two_lines_is_still_found(self):
        self.assertTrue(prompt.waiting(self.AGY_CMD_SPLIT))
        self.assertFalse(prompt.ready(self.AGY_CMD_SPLIT))
        options, at = prompt.menu(self.AGY_CMD_SPLIT)  # the cursor is found below a wrapped footer
        self.assertEqual((at, len(options)), (0, 4))
        moved = (self.AGY_CMD_SPLIT.replace("> 1. Yes, run command", "  1. Yes, run command")
                                   .replace("  4. No, cancel", "> 4. No, cancel"))
        self.assertEqual(prompt.menu(moved)[1], 3)
        self.assertTrue(prompt.same(self.AGY_CMD_SPLIT, moved))

    def wrap(self, text, width=24):
        """The screen a pane `width` columns wide shows: every line wrapped, continuations at column 0."""
        out = []
        for line in text.split("\n"):
            out.extend(textwrap.wrap(line, width, break_on_hyphens=False) if line.strip() else [""])
        return "\n".join(out)

    def test_a_command_prompt_on_a_24_column_pane(self):
        narrow = self.wrap(self.AGY_COMMAND.replace("─" * 95, "─" * 24))  # the footer and the bar wrap to more lines
        self.assertTrue(prompt.waiting(narrow))
        self.assertFalse(prompt.ready(narrow))
        options, at = prompt.menu(narrow)
        self.assertEqual((at, len(options)), (0, 4))
        self.assertTrue(prompt.same(self.AGY_COMMAND, narrow))  # the same prompt on a narrower pane

    def test_ready_is_true_only_on_agy_s_input_line(self):
        for screen in (AGY_IDLE_NARROW, AGY_IDLE_HALF, AGY_DRAFT_NARROW, AGY_DRAFT_HALF, AGY_BUSY_NARROW):
            self.assertTrue(prompt.ready(screen))
        earlier = "─" * 42 + "\n> an earlier message\n  wrapped by the pane\n\n● Ran (something) (ctrl+o to expand)\n"
        for screen in (AGY_IDLE_NARROW, AGY_IDLE_HALF, AGY_DRAFT_NARROW, AGY_DRAFT_HALF, AGY_BUSY_NARROW):
            self.assertTrue(prompt.ready(earlier + screen))  # an older message of the user above them

    def test_ready_is_false_at_a_command_prompt_with_the_footer_cut_off(self):
        lines = AGY_COMMAND_NARROW.splitlines()

        def cut(after):
            return "\n".join(lines[:next(i for i, l in enumerate(lines) if l.strip() == after) + 1])
        self.assertFalse(prompt.ready(AGY_COMMAND_NARROW))
        for after in ("Run this command?", "> 1. Yes, run command", "4. No, cancel"):
            self.assertFalse(prompt.ready(cut(after)), after)
        for screen in (self.AGY_COMMAND, self.AGY_MCP, self.AGY_TRUST, self.AGY_TRUST_NARROW, AGY_COMMAND_NARROW,
                       "", "menu\n> 1. Yes\n  2. No", "u1@testbox.local:/tmp$ agy --mode auto\n"):
            self.assertFalse(prompt.ready(screen))
        # a command prompt whose command holds ─ and ">" lines of its own: the footer below the last one says it is
        # a prompt, not the input line
        screen = ("Command\n" + "─" * 20 + "\n\nRun this:\n" + "─" * 20 + "\n> yes\n" + "─" * 20 +
                  "\n\nRun this command?\n> 1. Yes\n  2. No\n\n  ↑/↓ Navigate · tab Amend\n")
        self.assertFalse(prompt.ready(screen))

    def test_same_sees_text_below_a_claude_footer(self):
        claude = " ❯ Yes\n   No\n\n Enter to select · ↑/↓ to navigate · Esc to cancel\nSome text below the footer\n"
        self.assertTrue(prompt.same(claude, claude))
        self.assertFalse(prompt.same(claude, claude.replace("Some text", "Other text")))

    def test_excerpt_and_same_compare_the_prompt_only(self):
        claude = ("● Creating an empty marker file in the requested folder\n"
                  "  ⎿  $ touch /tmp/x/made.txt\n" + "─" * 40 + "\n"
                  " Bash command\n Create an empty marker file in the requested folder\n" + "╌" * 40 + "\n"
                  " touch /tmp/x/made.txt\n" + "╌" * 40 + "\n"
                  " Do you want to proceed?\n ❯ 1. Yes\n   2. Yes, and always allow access to /tmp/x from this\n"
                  "      project\n   3. No\n tab to amend · esc to cancel\n")
        without = claude.replace("● Creating", "  Creating")
        self.assertTrue(prompt.same(claude, without))  # the blinking mark above the ─ line is not the prompt
        self.assertIn("⎿", prompt.excerpt(claude))  # the start of the command is shown
        wide = claude.replace("─" * 40, "─" * 80).replace("╌" * 40, "╌" * 80)
        self.assertTrue(prompt.same(claude, wide))  # only the pane got wider

        def prompt90(first):
            return "─" * 40 + "\n" + first + "\n" + "\n".join(f"  option line {i}" for i in range(86)) + "\n ❯ 1. Yes\n   2. No\n"
        self.assertEqual(len(prompt90("Do you want to proceed?").splitlines()), 90)
        self.assertFalse(prompt.same(prompt90("Do you want to proceed?"), prompt90("Do you want to stop?")))  # its first line counts

    def test_agy_command_with_settings_in_the_users_own_command(self):
        (self.cwd / "mine.json").write_text(json.dumps({"permissions": {"deny": ["mine"]}}))
        self.cfg["agents"]["agy"]["command"] = ["agy", "--settings", "mine.json"]
        job = {"id": "w1", "cwd": str(self.cwd), "read_only": True, "brief": str(self.dir / "w1.md")}
        cmd = self.m._worker({"agent": "agy"}).command(job)
        self.assertEqual(cmd.count("--settings"), 1)  # the user's one is taken out, one of ours is added
        self.assertNotIn("mine.json", " ".join(cmd))
        self.assertEqual(self.merged(cmd)["permissions"]["deny"], ["mine", *AGY_READ_ONLY_DENIES])
        reporter = self.m._worker({"agent": "agy", "reports": {"turn": 1, "done": []}}).command(job)
        self.assertEqual(reporter.count("--settings"), 1)
        self.assertNotEqual(reporter[0], "agy")  # herdr knows the executable

    def test_a_shell_prompt_below_the_footer_is_news(self):
        self.assertFalse(prompt.same(self.AGY_COMMAND, self.AGY_COMMAND + "\nu1@testbox.local:/tmp$ "))
        # the bar's own noise is not news: "esc to cancel" and "⚑ N needs you" come and go between two screens
        self.assertTrue(prompt.same(self.AGY_COMMAND,
                                    self.AGY_COMMAND.replace("esc to cancel", "⚑ 1 needs you · alt+[")))

    def test_same_number_of_lines_is_compared_line_by_line(self):
        self.assertFalse(prompt.same("rm a b\n", "rm ab\n"))  # what is inside a line counts
        self.assertFalse(prompt.same('touch "a b"\n', 'touch "a  b"\n'))  # a run of spaces is not one space
        self.assertTrue(prompt.same("rm a b\n", "rm a b  \n"))  # only the right end is stripped
        self.assertTrue(prompt.same("rm a b\n", "rm a b\n\n"))  # blank lines drop out
        self.assertTrue(prompt.same(" ❯ 1. Yes\n", "   1. Yes\n"))  # a cursor marker is one space, its column stays
        self.assertFalse(prompt.same(" ❯ 1. Yes\n", "  1. Yes\n"))  # one space less is a different line

    def test_state_uses_the_screen_when_herdr_misses_the_prompt(self):
        job, _ = self.start("agy")
        w = self.m._worker(job)
        self.assertEqual((w.state(job, "working"), w.state(job, "blocked")), ("working", "blocked"))  # only the rest
        self.h.screen = "Run this command?\n> 1. Yes\n  2. No\n\n  ↑/↓ Navigate · tab Amend\n"
        for st in ("idle", "done", "unknown"):
            self.assertEqual(w.state(job, st), "blocked")
        self.h.screen = "Gemini Neon · high · ⚑ 0 need you\n? for shortcuts\n"
        self.assertEqual(w.state(job, "idle"), "idle")
        with mock.patch.object(self.h, "read", side_effect=OSError("gone")):
            self.assertEqual(w.state(job, "idle"), "idle")  # a screen we cannot read
        self.assertEqual(workers.Worker(self.h, "x", {}).state(job, "idle"), "idle")  # the other agents do not look

    def test_a_prompt_herdr_calls_idle_still_blocks_the_job(self):
        job, _ = self.start("agy")
        lines(self.transcript(job), [self.ask(job)])
        self.m.tick()  # the session is found; the job is working
        self.h.screen = ("● Ran (python3 -c \"import calc; print(calc.add(2,3))\") (ctrl+o to expand)\n\nRun this command?\n"
                         "> 1. Yes, run command\n  2. No, cancel\n\n  ↑/↓ Navigate · tab Amend\n")
        self.state(job["pane"], "idle")  # herdr's rules miss the prompt and call the pane idle
        self.m.tick()
        self.clock.t += 4
        self.assertEqual(self.got(job)["status"], "blocked")
        self.assertIn("Run this command?", job["screen"])

        def keys(p, *ks):  # the pane moves agy's plain ">" cursor, and enter runs the chosen option
            self.h.calls.append(("keys", p, *ks))
            if ks == ("down",):
                self.h.screen = (self.h.screen.replace("> 1. Yes, run command", "  1. Yes, run command")
                                           .replace("  2. No, cancel", "> 2. No, cancel"))
            elif ks == ("enter",):
                self.h.screen = "Ran the command.\nDone.\n"
        self.h.keys = keys
        v = self.m.answer_prompt(job["id"], "2")
        self.assertEqual((v["status"], v["prompt_answer"]), ("working", "2. No, cancel"))

    def test_a_blocked_job_leaves_blocked_when_the_menu_is_gone(self):
        job, _ = self.start("agy")
        lines(self.transcript(job), [self.ask(job)])
        self.m.tick()
        self.h.screen = "Run this command?\n> 1. Yes\n  2. No\n\n  ↑/↓ Navigate · tab Amend\n"
        self.state(job["pane"], "idle")
        self.m.tick()
        self.clock.t += 4
        self.assertEqual(self.got(job)["status"], "blocked")
        self.h.screen = "Ran the command.\nDone.\n? for shortcuts\n"  # answered in the pane, or agy moved on
        self.m.tick()
        self.assertEqual(job["status"], "working")

class PiAgent(Agents):
    def msg(self, role, text="", **kw):
        return {"type": "message", "message": {"role": role, "content": [{"type": "text", "text": text}] + kw.pop("calls", []), **kw}}

    def test_reads_usage_from_assistant_messages_only(self):
        log = self.dir / "pi.jsonl"
        lines(log, [self.msg("user", "First task"),
                    self.msg("assistant", stopReason="toolUse", usage={"input": 90, "cacheRead": 10, "output": 6}),
                    self.msg("toolResult", "ok", usage={"input": 999}),
                    self.msg("assistant", "First result", stopReason="stop", usage={"input": 110, "cacheRead": 25, "output": 12}),
                    self.msg("user", "Follow-up"),
                    self.msg("assistant", "Second result", stopReason="stop",
                             usage={"inputTokens": 30, "cache_read_input_tokens": 5, "outputTokens": 7})])
        parsed = self.m._worker({"agent": "pi"}).read({}, log)
        self.assertEqual([t.final for t in parsed.values()], ["First result", "Second result"])
        self.assert_tokens(parsed[1], 200, 35, 18)
        self.assert_tokens(parsed[2], 30, 5, 7)

    def test_turns(self):
        job, cmd = self.start("pi", effort="high")
        self.assertIn(f"pi --thinking high --session-id {job['uid']} -- ", cmd)
        log = self.data / "pi/sessions/--repo--" / f"2026_{job['uid']}.jsonl"
        lines(log, [{"type": "session"}, self.msg("system"), self.msg("user", "task"),
                    self.msg("assistant", stopReason="toolUse", model="m1", calls=[{"type": "toolCall", "name": "write", "arguments": {"path": "hello.txt"}}]),
                    self.msg("toolResult", "ok"), self.msg("assistant", "RESULT 1", stopReason="stop", model="m1")])
        self.m.tick()
        self.check_three_turns(job)
        lines(log, [self.msg("user", "second"), self.msg("assistant", stopReason="error", model="m1", errorMessage="503")])
        self.assertIsNone(self.got(job))  # it is retrying
        lines(log, [self.msg("assistant", "ok now", stopReason="stop", model="m1")])
        self.assertEqual(self.got(job)["final"], "ok now")


class OpenCodeAgent(Agents):
    def test_turns(self):
        job, cmd = self.start("opencode", model="local/q")
        self.assertIn('opencode --model local/q --prompt "$(cat ', cmd)
        self.m.tick()  # no database yet
        db = sqlite3.connect(self.data / "opencode/opencode.db")
        self.addCleanup(db.close)
        db.executescript("create table session(id, parent_id); create table message(id, session_id, time_created, data);"
                         "create table part(id, message_id, session_id, time_created, data);")
        n = [0]

        def add(sid, data, *parts):
            n[0] += 1
            db.execute("insert into message values (?,?,?,?)", (f"m{n[0]}", sid, n[0], json.dumps(data)))
            for i, p in enumerate(parts):
                db.execute("insert into part values (?,?,?,?,?)", (f"p{n[0]}{i}", f"m{n[0]}", sid, 1e15, json.dumps(p)))
            db.commit()
        text = lambda t: {"type": "text", "text": t}
        db.executemany("insert into session values (?,?)", [("child", "root"), ("root", None)])
        add("child", {"role": "user"}, text(workers.marker(job)))
        add("child", {"role": "assistant", "tokens": {"input": 900, "output": 55}})
        add("root", {"role": "user"}, text(workers.marker(job)))
        add("root", {"role": "assistant", "modelID": "m1", "finish": "tool-calls", "time": {"completed": 1},
                     "tokens": {"input": 120, "cache": {"read": 30, "write": 10}, "output": 7}},
            {"type": "tool", "tool": "write", "state": {"input": {"filePath": f"{self.cwd}/hello.txt"}}})
        self.assertIsNone(self.got(job))
        self.assertEqual(job["session"], "root")
        other = {**job, "session": "child"}  # same database, other session
        self.assertEqual(self.m._worker(job).turns(other)[1].calls, [])
        self.assertEqual(len(self.m._worker(job).turns(job)[1].calls), 1)
        add("root", {"role": "assistant", "modelID": "m1", "finish": "stop", "time": {"completed": 1},
                     "tokens": {"input": 150, "cache": {"read": 80}, "output": 20}}, text("RESULT 1"))
        self.check_three_turns(job)
        add("root", {"role": "user"}, text("second"))
        add("root", {"role": "assistant", "modelID": "m1", "error": {"name": "MessageAbortedError", "data": {}},
                     "tokens": {"input": 12, "output": 2}})
        parsed = self.m._worker(job).read(job, job["record"])
        self.assert_tokens(parsed[1], 270, 110, 27)
        self.assert_tokens(parsed[2], 12, 0, 2)
        self.m.cancel(job["id"])
        self.assertEqual([c for c in self.h.calls if c[0] == "keys"], [("keys", job["pane"], "esc")] * 2)
        self.state(job["pane"], "idle")
        self.assertEqual(self.got(job)["status"], "cancelled")


class HermesAgent(Agents):
    def test_turns_come_from_its_database_not_from_herdr(self):
        job, cmd = self.start("hermes")
        self.assertIn('hermes chat --source tool -q "$(cat ', cmd)
        self.state(job["pane"], "idle")  # what herdr says while Hermes works
        db = sqlite3.connect(self.data / "hermes/state.db")
        db.executescript("create table sessions(id, model); create table messages(id integer primary key, session_id, role, content,"
                         " tool_calls, finish_reason, timestamp, tool_call_id, active default 1, compacted default 0, _compressed_summary default 0);")
        db.execute("insert into sessions values ('h1', 'm1')")

        def add(role, content, calls=None, finish=None):
            db.execute("insert into messages(session_id, role, content, tool_calls, finish_reason, timestamp) values ('h1',?,?,?,?,9e9)",
                       (role, content, json.dumps(calls) if calls else None, finish))
            db.commit()
        add("user", f"[{workers.marker(job)}]")
        add("assistant", "", [{"function": {"name": "write_file", "arguments": json.dumps({"path": "hello.txt"})}}], "tool_calls")
        self.assertIsNone(self.got(job))
        self.assertIsNone(self.got(job))
        add("tool", "ok")
        add("assistant", "RESULT 1", finish="stop")
        self.check_three_turns(job)
        db.execute("update messages set active = 0, compacted = (id < 4)")  # compaction: the kept message comes back as a new row
        db.execute("insert into messages(session_id, role, content, _compressed_summary) values ('h1', 'user', 'summary', 1)")
        add("assistant", "RESULT 1", finish="stop")
        self.assertIsNone(self.got(job))
        self.assertEqual(list(self.m._worker(job).turns(job)), [1])
        self.m.cancel(job["id"])  # nothing recorded for the second turn at all
        self.assertEqual(self.h.calls[-1], ("keys", job["pane"], "ctrl+c"))
        self.assertIsNone(self.got(job))
        self.clock.t += 10
        self.assertEqual(self.got(job)["status"], "cancelled")


class AnyHerdrAgent(Agents):
    def setUp(self):
        super().setUp()
        self.h.started = []

        class P:
            def __init__(self, code):
                self.code = code

            def poll(self):
                return self.code
        self.procs = []
        self.code = 1
        self.h.start_agent = lambda pane, name, kind, args: self.h.started.append((kind, args)) or self.procs.append(P(self.code)) or self.procs[-1]

    def ready(self):
        self.procs[-1].code = 0

    def test_reports_through_a_file(self):
        self.cfg["agents"]["agy"]["record"] = False  # agy is a full worker now; this is the record = false way
        job, _ = self.start("agy", model="gemini-4")
        self.h.agent_state.pop(job["pane"])
        self.m.tick()
        self.code = None
        self.state(job["pane"], "idle")
        self.h.agent_state.pop(job["pane"])
        self.m.tick()  # herdr refused the first start: the shell was not ready
        self.m.tick()
        settings = Path(job["brief"]).with_suffix(".settings.json")
        args = ["--mode", "auto", "--no-server", "--model", "gemini-4", "--settings", str(settings)]
        self.assertEqual(self.h.started, [("agy", args)] * 2)
        self.assertEqual(json.loads(settings.read_text()), {"permissions": {"deny": AGY_WORKER_DENIES}})
        for _ in range(9):
            self.m.tick()  # running: not started again
        self.assertEqual(len(self.h.started), 2)
        self.state(job["pane"], "idle")
        self.m.tick()
        self.assertEqual(job["status"], "starting")  # on screen, but herdr has not said it is ready
        self.ready()
        self.m.tick()
        prompt = self.h.calls[-2] if self.h.calls[-1][0] == "rename" else self.h.calls[-1]
        self.assertIn(job["brief"], prompt[2])
        brief = Path(job["brief"]).read_text()
        report = self.cwd / ".orchmcp/reports" / f"{job['uid'][:8]}-1.md"
        self.assertIn(str(report), brief)
        report.write_text("half a rep")
        self.state(job["pane"], "working")
        self.assertIsNone(self.got(job))
        report.write_text("Did it.")
        self.state(job["pane"], "done")
        self.assertEqual(self.got(job)["final"], "Did it.")
        self.assertFalse(report.exists())
        self.m.reply(job["id"], "more")
        self.assertIn(f"{job['uid'][:8]}-2.md", self.h.calls[-1][2])
        self.assertIsNone(self.got(job))
        self.clock.t += 60
        self.h.screen = "still typing"
        self.assertIsNone(self.got(job))
        self.clock.t += 60
        v = self.got(job)
        self.assertEqual(v["status"], "failed")
        self.assertIn("without writing its report", v["error"])

    def test_a_reporter_of_agy_has_agy_s_safeguards(self):
        self.cfg["agents"]["agy"]["record"] = False
        job, _ = self.start("agy", role="planner")  # read-only: the deny rules come
        w = self.m._worker(job)
        self.assertIsInstance(w, workers.Reporter)
        self.assertEqual(w.kind, "agy")
        menu = "Run this command?\n> 1. Yes, run command\n  2. No, cancel\n\n  ↑/↓ Navigate · tab Amend\n"
        self.h.screen = menu
        self.assertEqual((w.state(job, "idle"), w.state(job, "working")), ("blocked", "working"))  # as Agy does
        self.assertFalse(w.takes_text(job))
        self.h.screen = AGY_IDLE_HALF
        self.assertEqual(w.state(job, "idle"), "idle")
        self.assertTrue(w.takes_text(job))
        with mock.patch.object(self.h, "read", side_effect=OSError("gone")):
            self.assertFalse(w.takes_text(job))
            self.assertEqual(w.state(job, "idle"), "idle")
        self.assertIn("shell command", " ".join(w.report_note(job)))  # the edit tools are off: the report goes by shell

    def test_a_reporter_of_agy_waits_for_the_user_before_its_first_prompt(self):
        self.cfg["agents"]["agy"]["record"] = False
        job, _ = self.start("agy")
        self.h.agent_state.pop(job["pane"])
        self.m.tick()  # started
        self.state(job["pane"], "idle")
        self.h.screen = "Run this command?\n> 1. Yes, run command\n  2. No, cancel\n\n  ↑/↓ Navigate · tab Amend\n"
        self.m.tick()
        self.m.tick()
        self.assertFalse(any(c[0] == "prompt" for c in self.h.calls))  # the prompt on the screen is the user's
        self.h.screen = AGY_IDLE_HALF
        self.m.tick()
        prompts = [c for c in self.h.calls if c[0] == "prompt"]
        self.assertIn(job["brief"], prompts[-1][2])  # the input line is up: the task goes in

    def test_a_cancelled_turn_does_not_shift_the_next_report(self):
        job, _ = self.start("cursor")
        self.state(job["pane"], "idle")
        self.m.tick()
        self.m.cancel(job["id"])
        self.clock.t += 10
        self.assertEqual(self.got(job)["status"], "cancelled")
        d = self.cwd / ".orchmcp/reports"
        (d / f"{job['uid'][:8]}-1.md").write_text("late")
        self.m.reply(job["id"], "go on")
        self.assertIsNone(self.got(job))
        (d / f"{job['uid'][:8]}-2.md").write_text("second")
        v = self.got(job)
        self.assertEqual((v["status"], v["turn"], v["final"]), ("done", 2, "second"))
        other, _ = self.start("cursor")
        self.m.close([job["id"]])
        self.assertTrue(d.exists())  # the other one still reports there
        self.m.close([other["id"]])
        self.assertFalse(d.exists())

    def test_cancelled_while_starting_never_gets_its_task(self):
        job, _ = self.start("cursor")
        self.m.cancel(job["id"])
        self.state(job["pane"], "idle")
        self.m.tick()
        self.assertEqual((job["status"], [c for c in self.h.calls if c[0] in ("prompt", "keys")]), ("cancelled", []))


    def test_gives_up_starting(self):
        job, _ = self.start("cursor")
        self.h.agent_state.pop(job["pane"])
        for _ in range(8):
            self.m.tick()
        self.assertEqual((len(self.h.started), job["status"]), (4, "failed"))
        self.assertIn("could not start cursor", job["error"])


class Common(Agents):
    def finish(self, job, text, n=1):
        lines(self.data / "pi/sessions/r" / f"1_{job['uid']}.jsonl", [
            {"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "x"}]}},
            {"type": "message", "message": {"role": "assistant", "content": [{"type": "text", "text": text}], "stopReason": "stop"}}])
        self.m.tick()
        self.m.tick()

    def test_question_protocol(self):
        job, _ = self.start("pi")
        self.assertIn("starts with `QUESTION:`", Path(job["brief"]).read_text())
        self.finish(job, "**QUESTION:** red or blue?")
        v = self.got(job)
        self.assertEqual((v["status"], v["questions"]), ("question", [{"question": "red or blue?"}]))
        self.assertIsNone(self.got(job))  # stays a question, delivered once
        self.assertEqual(job["status"], "question")
        self.m.reply(job["id"], "", ["blue"])
        self.assertEqual((self.h.calls[-1], job["status"], job["target"]), (("prompt", job["pane"], "blue"), "working", 2))
        self.finish(job, "Painted it blue.")
        self.assertEqual(self.got(job)["final"], "Painted it blue.")

    def test_giving_up_fails_the_job_and_what_depends_on_it(self):
        job, _ = self.start("pi")
        nxt = self.m.delegate("next", agent="pi", after=[job["id"]])["id"]
        self.finish(job, "**FAILED:** no access to the repo")
        v = self.got(job)
        self.assertEqual((v["status"], v["final"]), ("failed", "**FAILED:** no access to the repo"))
        self.assertEqual(self.m.jobs[nxt]["status"], "failed")
        self.m.reply(job["id"], "use the mirror")
        self.assertEqual((job["status"], job["target"]), ("working", 2))
        self.finish(job, "2 tests FAILED: see log")  # bad results, but finished
        self.assertEqual(self.got(job)["status"], "done")

    def test_question_needs_its_colon(self):
        for text, q in (("Question 3 in the FAQ was outdated; fixed.", None), ("QUESTION: a or b?", "a or b?"), ("**Question**: a?", "a?"), ("QUESTION:", None), ("QUESTION: none. I had enough.\n\nPlan: ...", None),
                        ("QUESTION: No tests exist. Add some?", "No tests exist. Add some?")):
            self.assertEqual(workers.question_in(text), q, text)

    def test_one_jobs_trouble_stays_its_own(self):
        bad, _ = self.start("pi")
        good, _ = self.start("pi")
        self.finish(good, "ok")
        real = workers.Pi.read
        with mock.patch.object(workers.Pi, "read", lambda s, job, rec: 1 / 0 if job is bad else real(s, job, rec)):
            lines(self.data / "pi/sessions/r" / f"1_{bad['uid']}.jsonl", [])
            self.m.tick()
            self.m.tick()
            self.assertIn("ZeroDivisionError", self.m.view(bad)["error"])
            self.assertEqual(self.got(good)["status"], "done")
        self.finish(bad, "FAILED: no")
        v = self.got(bad)
        self.assertEqual((v["status"], v["final"], v.get("error")), ("failed", "FAILED: no", None))

    def test_jobs_saved_by_the_dsh_only_version(self):
        a, pane = self.run_job(task="one")
        b = self.m.delegate("two", after=[a])["id"]
        saved = json.loads(self.m.state_path.read_text())
        for j in saved["jobs"].values():
            for k in ("uid", "agent", "role", "read_only", "model", "effort", "record"):
                del j[k]
        self.m.state_path.write_text(json.dumps(saved))
        self.m = self.make()
        sid = self.a.boot(pane)
        self.a.log[sid] += turn(1, final="ok")
        for _ in range(3):
            self.m.tick()
        self.assertEqual((self.m.jobs[a]["status"], self.m.jobs[b]["status"]), ("done", "starting"))

    def test_prompt_after_the_end_does_not_lose_the_result(self):
        job, _ = self.start("pi")
        self.finish(job, "ok")
        self.state(job["pane"], "blocked")
        self.m.tick()
        self.clock.t += 4
        self.m.tick()
        self.assertEqual(job["status"], "blocked")
        self.state(job["pane"], "idle")
        self.m.tick()
        self.assertEqual(self.got(job)["final"], "ok")

    def test_closing_a_failed_job_does_not_release_what_waits_for_it(self):
        self.cfg["worker"]["max_live"] = 1
        job, _ = self.start("pi")
        nxt = self.m.delegate("next", agent="pi", after=[job["id"]])["id"]
        job.update(status="failed", result={"turn": 1, "final": "FAILED: x"})
        self.m.close([job["id"]])
        self.m.tick()
        self.assertEqual(self.m.jobs[nxt]["error"], "dependency w1 failed")

    def test_dsh_reviewer_gets_the_configured_restriction(self):
        self.cfg["agents"]["dsh"]["read_only_args"] = ["--safe"]
        self.assertEqual([self.m._worker({"agent": "dsh"}).command({"read_only": r}) for r in (True, False)], [["dsh-tui", "--safe"], ["dsh-tui"]])

    def test_dsh_model_is_a_dsh_tui_profile(self):
        self.dsh_profiles("glimmer", "dsh-tui")
        self.dsh_profiles("web", bundle="@deepseek-ai/dsh-web-app")
        (self.dir / "profiles/broken").mkdir()
        (self.dir / "profiles/broken/package.json").write_text("[")
        job, cmd = self.start("dsh", model="glimmer")
        self.assertTrue(cmd.startswith('dsh --profile glimmer -- "$(cat '), cmd)
        self.assertEqual(job["model"], "glimmer")
        for wrong in ("web", "broken", "qwen4"):  # before a pane opens
            with self.assertRaisesRegex(JobError, f"none named '{wrong}'; there is: dsh-tui, glimmer"):
                self.m.delegate("x", agent="dsh", model=wrong)
        with self.assertRaisesRegex(JobError, "can't set the effort for dsh"):
            self.m.delegate("x", agent="dsh", effort="max")
        self.assertTrue(self.start("dsh")[1].startswith('dsh-tui -- "$(cat '))
        self.cfg["roles"]["reviewer"].update(agent="dsh", model="glimmer")
        self.assertTrue(self.start(None, role="reviewer")[1].startswith("dsh --profile glimmer -- "))
        self.cfg["agents"]["dsh"]["model"] = "glimmer"  # the user's default
        self.assertTrue(self.start("dsh")[1].startswith("dsh --profile glimmer -- "))

    def test_the_tool_names_dsh_profiles_when_there_is_a_choice(self):
        def said():
            return mcp.tools(self.m)[0]["inputSchema"]["properties"]["model"]["description"]
        self.dsh_profiles("dsh-tui")
        self.assertNotIn("Here:", said())
        self.dsh_profiles("glimmer")
        self.assertIn("Here: dsh-tui, glimmer.", said())
        with mock.patch.object(workers, "available", lambda cfg: ["codex"]):
            self.assertNotIn("Here:", said())

    def test_reviewer_does_not_get_the_conversation(self):
        self.cfg["context"]["share_conversation"] = True
        shared = [self.start("pi", **kw)[0]["share_conversation"] for kw in ({}, {"role": "planner"}, {"role": "reviewer"}, {"role": "reviewer", "share_conversation": True})]
        self.assertEqual(shared, [True, True, False, True])

    def test_blocked_is_reported_and_left_to_the_user(self):
        job, _ = self.start("pi")
        self.h.screen = "Trust this folder?\n> No\n  Yes"
        self.state(job["pane"], "blocked")
        self.m.tick()
        self.assertEqual(job["status"], "starting")
        self.clock.t += 4
        v = self.got(job)
        self.assertEqual(v["status"], "blocked")
        self.assertIn("Trust this folder?", mcp.fmt_job(v))
        n = len(self.h.calls)
        with self.assertRaises(JobError):
            self.m.reply(job["id"], "yes")
        self.clock.t += 500  # no start timeout while it waits for the user
        self.assertIsNone(self.got(job))
        self.assertEqual((job["status"], len(self.h.calls)), ("blocked", n))
        self.state(job["pane"], "working")
        self.m.tick()
        self.assertEqual(job["status"], "starting")
        self.finish(job, "ok")
        self.assertEqual(self.got(job)["status"], "done")

    def stop_at(self, job, *screens):
        """The job's agent shows a menu that keys work on; Enter goes on to the next one, or lets the agent run."""
        shown = [list(s) for s in screens]

        def draw():
            if shown:
                title, options, at = shown[0]
                self.h.screen = f" {title}\n\n" + "\n".join(f" {'❯' if i == at else ' '} {o}" for i, o in enumerate(options)) + "\n\n enter to confirm"
            else:
                self.h.screen = "working on it"
            self.state(job["pane"], "blocked" if shown else "working")

        def keys(p, *ks):
            self.h.calls.append(("keys", p, *ks))
            for k in ks:
                if k == "enter":
                    self.chosen.append(shown[0][1][shown[0][2]])
                    shown.pop(0)
                else:
                    shown[0][2] = (shown[0][2] + (1 if k == "down" else -1)) % len(shown[0][1])
            draw()
        self.chosen, self.h.keys = [], keys
        draw()
        self.block(job)

    def block(self, job):
        self.m.tick()
        self.clock.t += 4
        self.assertEqual(self.got(job)["status"], "blocked")

    TRUST = ("Trust this folder? /code/app", ["No, exit", "Yes, I trust this folder"], 0)

    def test_the_users_choice_is_passed_on(self):
        job, _ = self.start("pi")
        self.stop_at(job, self.TRUST, ("Do you want to proceed?", ["1. Yes", "2. Yes, and don't ask again", "3. No (esc)"], 2))
        v = self.m.answer_prompt(job["id"], "yes, I trust this folder")
        self.assertEqual((self.chosen, v["prompt_answer"], v["status"]), (["Yes, I trust this folder"], "Yes, I trust this folder", "starting"))
        self.block(job)  # the next prompt is news
        self.assertIn("Do you want to proceed?", job["screen"])
        self.assertIn("chosen in its prompt: 1. Yes. Call wait.", mcp.call_tool(self.m, "answer_prompt", {"handle": job["id"], "choice": "1"}))
        self.assertEqual(self.chosen[1:], ["1. Yes"])
        self.finish(job, "ok")
        self.assertEqual(self.got(job)["final"], "ok")

    def test_nothing_is_chosen_unless_it_is_certain(self):
        job, _ = self.start("claude")
        with self.assertRaisesRegex(JobError, "not stopped at a prompt"):
            self.m.answer_prompt(job["id"], "Yes")
        self.stop_at(job, self.TRUST)
        for vague in ("yes", "1", "2", "trust", ""):  # it shows no numbers
            with self.assertRaisesRegex(JobError, "not one of the options.*No, exit | Yes, I trust this folder"):
                self.m.answer_prompt(job["id"], vague)
        real, self.h.keys = self.h.keys, lambda *a: None  # the cursor does not move
        with mock.patch("orchmcp.dsh.time.sleep"), mock.patch("orchmcp.dsh.time.time", side_effect=range(1000)):
            with self.assertRaisesRegex(JobError, "nothing was chosen"):
                self.m.answer_prompt(job["id"], "Yes, I trust this folder")
        self.h.keys = real
        self.h.screen = self.h.screen.replace("/code/app", "/code/other")
        with self.assertRaisesRegex(JobError, "(?s)nothing was sent.*/code/other"):
            self.m.answer_prompt(job["id"], "Yes, I trust this folder")
        self.h.screen = "Allow? [y/N]"
        job["screen"] = self.h.screen
        with self.assertRaisesRegex(JobError, "can't make out the options"):
            self.m.answer_prompt(job["id"], "y")
        self.assertEqual((self.chosen, job["status"]), ([], "blocked"))

    def test_declining_leaves_the_old_menu_on_the_screen(self):
        job, _ = self.start("claude")
        self.stop_at(job, self.TRUST)

        def keys(p, *ks):
            self.chosen += ks
            self.h.screen += "\nClaude Code didn't start because this folder isn't trusted.\n$"
        self.h.keys = keys
        v = self.m.answer_prompt(job["id"], "No, exit")  # text below the menu: the prompt is over, not still there
        self.assertEqual((self.chosen, v["prompt_answer"], job["status"]), (["enter"], "No, exit", "starting"))

    def test_enter_that_does_nothing_is_reported(self):
        job, _ = self.start("claude")
        self.stop_at(job, self.TRUST)
        self.h.keys = lambda *a: None
        with mock.patch("orchmcp.dsh.time.sleep"), mock.patch("orchmcp.dsh.time.time", side_effect=range(1000)):
            with self.assertRaisesRegex(JobError, "still there after choosing 'No, exit'"):
                self.m.answer_prompt(job["id"], "No, exit")
        self.assertEqual(job["status"], "blocked")

    def test_menus_of_real_agents(self):
        claude = ("$ claude\n────\n Trust this folder?\n\n /tmp/x\n\n Files here can run code without asking.\n\n"
                  " ❯ No, exit\n   Yes, I trust this folder\n\n enter to confirm · esc to cancel\n")
        self.assertEqual(prompt.menu(claude), ([prompt.Option("No, exit"), prompt.Option("Yes, I trust this folder")], 0))
        codex = ("  Update available · 0.177.4 → 0.179.0\n\n› 1. Update now (runs `npm install -g @openai/codex`)\n  2. Skip\n"
                 "  3. Skip until next version\n\n  enter continue · esc skip\n")
        options, at = prompt.menu(codex)
        self.assertEqual((at, [prompt.pick(options, c) for c in ("2", "skip", "3. Skip until next version")]), (0, [1, 1, 2]))
        boxed = ("│ Run this command?              │\n│   1. Yes (y)                   │\n│ ❯ 2. Yes, and don't ask again  │\n"
                 "│      for: npm test             │\n│   3. No (esc)                  │\n╰────╯")
        options, at = prompt.menu(boxed)
        self.assertEqual((at, [str(o) for o in options]), (1, ["1. Yes (y)", "2. Yes, and don't ask again for: npm test", "3. No (esc)"]))
        self.assertEqual([prompt.pick(options, c) for c in ("yes", "Yes, and don't ask again for: npm test", "no")], [0, 1, 2])
        for none in ("", "> No\n  Yes", "❯ \n", "› Ask Codex to do anything\n"):
            self.assertIsNone(prompt.menu(none), none)
        self.assertTrue(prompt.same(claude, claude.replace(" ❯ No", "   No").replace("   Yes", " ❯ Yes")))
        self.assertFalse(prompt.same("", ""))

    def test_roles(self):
        self.cfg["roles"]["reviewer"].update(agent="codex", effort="high")
        dep, _ = self.start("pi", task="build it")
        dep.update(branch="orchmcp/x/w1")
        self.finish(dep, "built")
        job, cmd = self.start(None, role="reviewer", after=[dep["id"]])
        self.assertEqual((job["agent"], job["effort"]), ("codex", "high"))
        self.assertIn("--sandbox read-only --ask-for-approval never", cmd)
        brief = Path(job["brief"]).read_text()
        for s in ("You are the reviewer", "VERDICT: approve", f"on branch orchmcp/x/w1, in {dep['cwd']}"):
            self.assertIn(s, brief)
        self.assertNotIn("Under 10 lines", brief)
        self.assertIn("codex reviewer", mcp.fmt_job(self.m.view(job)))
        job, cmd = self.start("claude", role="planner")
        self.assertIn("Edit,Write,NotebookEdit", cmd)
        self.assertEqual(job["effort"], "")  # the reviewer's effort is not the planner's

    def test_unknown_names_are_refused_before_anything_starts(self):
        for kw in ({"agent": "nope"}, {"role": "nope"}, {"model": "x"}, {"agent": "opencode", "effort": "max"}):
            with self.assertRaises(JobError):
                self.m.delegate("x", **kw)
        self.assertEqual((self.m.jobs, self.h.calls), ({}, []))

    def test_default_agent_that_is_not_installed(self):
        with mock.patch.object(workers, "available", lambda cfg: ["claude", "codex"]):
            with self.assertRaisesRegex(JobError, "dsh, the default.*claude, codex"):
                self.m.delegate("x")
            self.assertEqual(self.m.delegate("x", agent="claude")["status"], "starting")  # named: try it, PATHs differ
        with mock.patch.object(workers, "available", lambda cfg: []):
            self.assertEqual(self.m.delegate("x")["status"], "starting")

    def test_no_agent_is_the_default_by_itself(self):
        self.assertEqual(load_config(self.dir / "none.toml")["worker"]["agent"], "")
        self.cfg["worker"]["agent"] = ""
        with self.assertRaisesRegex(JobError, "name the agent with `agent`; installed here: dsh, codex"):
            self.m.delegate("x")
        self.assertEqual(self.m.delegate("x", agent="codex")["agent"], "codex")
        self.cfg["roles"]["reviewer"]["agent"] = "codex"
        self.assertEqual(self.m.delegate("x", role="reviewer")["agent"], "codex")
        with mock.patch.object(workers, "available", lambda cfg: ["codex"]):  # no choice to make
            self.assertEqual(self.m.delegate("x")["agent"], "codex")
        with mock.patch.object(workers, "available", lambda cfg: []):
            with self.assertRaisesRegex(JobError, "none of the agents orchmcp knows was found here"):
                self.m.delegate("x")

    def test_the_tool_lists_default_installed_agents_and_role_overrides(self):
        def properties():
            return mcp.tools(self.m)[0]["inputSchema"]["properties"]
        self.assertEqual(properties()["agent"]["description"], "Default: dsh. Installed: dsh, codex.")
        self.cfg["worker"]["agent"] = ""
        self.assertEqual(properties()["agent"]["description"], "Installed: dsh, codex.")
        self.cfg["roles"]["planner"]["agent"] = "codex"
        self.assertEqual(properties()["role"]["description"], "worker, planner (codex), reviewer")

    def test_dsh_settings_from_before_they_moved(self):
        p = self.dir / "old.toml"
        p.write_text('[worker]\ncommand = ["dst"]\n')
        self.assertEqual(load_config(p)["agents"]["dsh"], {"command": ["dst"]})
        p.write_text('[worker]\ncommand = ["dst"]\n[agents.dsh]\ncommand = ["mine"]\n')
        cfg = load_config(p)
        self.assertEqual(cfg["agents"]["dsh"], {"command": ["mine"]})
        self.assertNotIn("command", cfg["worker"])

    def test_config_adds_agents_and_roles(self):
        p = self.dir / "c.toml"
        p.write_text('[agents.codex]\nmodel = "m"\n[agents.mine]\nkind = "pi"\ncommand = ["my-pi"]\n[roles.tester]\ninstructions = "Test."\n')
        cfg = load_config(p)
        self.assertEqual((cfg["agents"]["codex"]["model"], cfg["agents"]["codex"]["read_only_args"][0]), ("m", "--sandbox"))
        self.cfg.update(agents=cfg["agents"], roles=cfg["roles"])
        _, cmd = self.start("mine", role="tester")
        self.assertTrue(cmd.startswith("my-pi --session-id "))
        role = mcp.tools(self.m)[0]["inputSchema"]["properties"]["role"]
        self.assertIn("tester", role["description"].split(", "))

    def test_an_agent_without_a_command_starts_its_kind(self):
        p = self.dir / "k.toml"
        p.write_text('[agents.mine]\nkind = "codex"\n')
        self.cfg.update(agents=load_config(p)["agents"])
        _, cmd = self.start("mine")
        self.assertTrue(cmd.startswith("codex "), cmd)  # the program of its kind, not one called like the name

    def test_no_tools_inside_a_worker(self):
        for inside, n in ((True, 0), (False, len(mcp.TOOLS))):
            out = io.StringIO()
            s = mcp.Server(self.m, io.StringIO(), out, inside_worker=inside)
            s.handle({"id": 1, "method": "tools/list"})
            self.assertEqual(len(json.loads(out.getvalue())["result"]["tools"]), n)
        s = mcp.Server(self.m, io.StringIO(), out := io.StringIO(), inside_worker=True)
        s.handle({"id": 2, "method": "tools/call", "params": {"name": "delegate", "arguments": {"task": "x", "wait": False}}})
        self.assertTrue(json.loads(out.getvalue())["result"]["isError"])
        self.assertEqual(self.m.jobs, {})


if __name__ == "__main__":
    unittest.main()
