"""Workers other than dsh-tui: session records in each agent's real format, roles, questions and blocked prompts."""

import io
import json
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchmcp import mcp, prompt, workers  # noqa: E402
from orchmcp.config import load_config  # noqa: E402
from orchmcp.herdr import HerdrError  # noqa: E402
from orchmcp.jobs import JobError  # noqa: E402
from tests.test_jobs import Base, turn  # noqa: E402


def lines(path: Path, rows: list, mode="a"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open(mode) as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)


class Agents(Base):
    """Each agent gets an empty data folder of its own; the helpers write what the real one writes."""

    def setUp(self):
        super().setUp()
        self.data = self.dir / "data"
        for a in ("claude", "codex", "pi", "opencode", "hermes"):
            (self.data / a).mkdir(parents=True)
            self.cfg["agents"][a]["data_dir"] = str(self.data / a)

    def start(self, agent, **kw):
        jid, pane = self.run_job(agent=agent, **kw)
        job = self.m.jobs[jid]
        self.state(pane, "working")
        return job, [c for c in self.h.calls if c[0] == "run"][-1][2] if any(c[0] == "run" for c in self.h.calls) else ""

    def state(self, pane, status):
        self.h.agent_state[pane] = {"pane_id": pane, "agent": "x", "agent_status": status}

    def got(self, job):
        self.m.tick()
        r = self.m.wait([job["id"]], timeout_s=0)["ready"]
        return r[0] if r else None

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

    def say(self, stop, *blocks):
        return {"type": "assistant", "message": {"model": "m1", "stop_reason": stop, "content": list(blocks)}}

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

    def test_turns(self):
        (self.data / "codex/config.toml").write_text('[mcp_servers.orchmcp]\ncommand = "x"\n')
        job, cmd = self.start("codex", model="gpt-6.2-sol", effort="max")
        for s in ("codex -m gpt-6.2-sol -c 'model_reasoning_effort=\"max\"'", "mcp_servers.orchmcp.env.ORCHMCP_JOB"):
            self.assertIn(s, cmd)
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


class PiAgent(Agents):
    def msg(self, role, text="", **kw):
        return {"type": "message", "message": {"role": role, "content": [{"type": "text", "text": text}] + kw.pop("calls", []), **kw}}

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
        add("root", {"role": "user"}, text(workers.marker(job)))
        add("root", {"role": "assistant", "modelID": "m1", "finish": "tool-calls", "time": {"completed": 1}},
            {"type": "tool", "tool": "write", "state": {"input": {"filePath": f"{self.cwd}/hello.txt"}}})
        self.assertIsNone(self.got(job))
        self.assertEqual(job["session"], "root")
        other = {**job, "session": "child"}  # same database, other session
        self.assertEqual(self.m._worker(job).turns(other)[1].calls, [])
        self.assertEqual(len(self.m._worker(job).turns(job)[1].calls), 1)
        add("root", {"role": "assistant", "modelID": "m1", "finish": "stop", "time": {"completed": 1}}, text("RESULT 1"))
        self.check_three_turns(job)
        add("root", {"role": "user"}, text("second"))
        add("root", {"role": "assistant", "modelID": "m1", "error": {"name": "MessageAbortedError", "data": {}}})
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
        job, _ = self.start("agy", model="gemini-4")
        self.h.agent_state.pop(job["pane"])
        self.m.tick()
        self.code = None
        self.state(job["pane"], "idle")
        self.h.agent_state.pop(job["pane"])
        self.m.tick()  # herdr refused the first start: the shell was not ready
        self.m.tick()
        self.assertEqual(self.h.started, [("agy", ["--mode", "accept-edits", "--model", "gemini-4"])] * 2)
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
        v = self.m.answer_prompt(job["id"], "No, exit")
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

    def test_the_tool_says_who_chooses(self):
        def said():
            return mcp.tools(self.m)[0]["inputSchema"]["properties"]["agent"]["description"]
        self.assertIn("Default: dsh; name another only when", said())
        self.cfg["worker"]["agent"] = ""
        self.assertIn("pick one that suits the task", said())
        self.assertNotIn("Default", said())
        self.cfg["roles"]["planner"]["agent"] = "codex"
        self.assertIn("leave it out there: planner (codex)", said())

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
        self.assertIn("Also: tester", json.dumps(mcp.tools(self.m)))

    def test_no_tools_inside_a_worker(self):
        for inside, n in ((True, 0), (False, len(mcp.TOOLS))):
            out = io.StringIO()
            s = mcp.Server(self.m, io.StringIO(), out, inside_worker=inside)
            s.handle({"id": 1, "method": "tools/list"})
            self.assertEqual(len(json.loads(out.getvalue())["result"]["tools"]), n)
        s = mcp.Server(self.m, io.StringIO(), out := io.StringIO(), inside_worker=True)
        s.handle({"id": 2, "method": "tools/call", "params": {"name": "delegate", "arguments": {"task": "x"}}})
        self.assertTrue(json.loads(out.getvalue())["result"]["isError"])
        self.assertEqual(self.m.jobs, {})


if __name__ == "__main__":
    unittest.main()
