"""orchmcp jobs, the dsh log parser and the MCP layer, against fake herdr and fake dsh sessions."""

import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchmcp import __version__, cli, context, dsh, mcp, setup, workers  # noqa: E402
from orchmcp.compat import tomllib  # noqa: E402
from orchmcp.config import load_config  # noqa: E402
from orchmcp.herdr import HerdrError  # noqa: E402
from orchmcp.jobs import DshAdapter, JobError, Manager, Parent, WaitCancelled  # noqa: E402


class FakeHerdr:
    def __init__(self):
        self.panes = {"w1:p1": {"tab": "w1:t1"}}  # the requester
        self.agent_state = {"w1:p1": {"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle"}}
        self.n = 1
        self.tabs = 1
        self.calls = []
        self.screen = "worker screen"
        self.sizes = {"w1:p1": (182, 74)}

    def _pane(self, tab):
        self.n += 1
        pid = f"w1:p{self.n}"
        self.panes[pid] = {"tab": tab}
        self.sizes[pid] = (182, 74)
        return pid

    def agents(self):
        return dict(self.agent_state)

    def machines(self):
        return getattr(self, "saved", [])

    def pane(self, p):
        return self.panes.get(p) and {**self.panes[p], "tab_id": self.panes[p]["tab"]}

    def layout(self, p):
        tab = self.panes[p]["tab"]
        return {q: self.sizes[q] for q, v in self.panes.items() if v["tab"] == tab}

    def label(self, p, text):
        self.calls.append(("label", p, text))

    def pids(self, p):
        return {int(p.split("p")[-1]) * 100}

    def read(self, p, source="visible", lines=None):
        return self.screen

    def tab_create(self, ws, cwd, label, env=None):
        self.tabs += 1
        tab = f"w1:t{self.tabs}"
        self.calls.append(("tab", label))
        self.env = env or {}
        return tab, self._pane(tab)

    def split(self, p, direction, cwd, env=None):
        if p not in self.panes:
            raise HerdrError("pane_not_found", p)
        self.calls.append(("split", p, direction))
        self.env = env or {}
        new, (w, h) = self._pane(self.panes[p]["tab"]), self.sizes[p]
        self.sizes[p] = self.sizes[new] = (w // 2, h) if direction == "right" else (w, h // 2)
        return new

    def close(self, p):
        self.calls.append(("close", p))
        self.panes.pop(p, None)
        self.agent_state.pop(p, None)

    def run(self, p, cmd):
        self.calls.append(("run", p, cmd))

    def rename(self, p, name):
        self.calls.append(("rename", p, name))

    def prompt(self, p, text):
        self.calls.append(("prompt", p, text))

    def notify(self, title, body=""):
        self.calls.append(("notify", title))

    def text(self, p, t):
        self.calls.append(("text", p, t))

    def keys(self, p, *k):
        self.calls.append(("keys", p, *k))


class FakeAdapter:
    """dsh-tui sessions as event lists; tests append turns."""

    def __init__(self, h: FakeHerdr):
        self.h = h
        self.sessions = {}  # pane -> session id
        self.log = {}  # session id -> events
        self.injected = []
        self.answered = []

    def launch_command(self, command, brief, inline):
        from orchmcp.jobs import DshAdapter
        return DshAdapter.launch_command(self, command, brief, inline)

    def boot(self, pane):
        sid = f"s-{pane}"
        self.sessions[pane] = sid
        self.log[sid] = []
        self.h.agent_state[pane] = {"pane_id": pane, "agent": "dsh-tui", "agent_status": "working"}
        return sid

    def find_session(self, pane):
        sid = self.sessions.get(pane)
        return {"sessionId": sid, "socketPath": f"/sock/{sid}"} if sid else None

    def events(self, sid):
        return self.log.get(sid, [])

    def inject(self, sock, text):
        self.injected.append((sock, text))

    def answer(self, pane, questions, answers):
        self.answered.append((pane, answers))
        sid = self.sessions[pane]
        call = [e for e in self.log[sid] if e["type"] == "tool/call" and e["data"]["name"] == "ask_user_question"][-1]
        self.log[sid].append(result(call["data"]["callId"], {"answers": [{"selected": answers}]}))

    def interrupt(self, pane):
        self.h.keys(pane, "esc")


def turn(n, prompt="task", final=None, files=(), question=None, ended=True, reason="completed", *, usage=None):
    ev = [{"type": "turn/start", "data": {"turn": n}},
          {"type": "user/message", "data": {"content": [{"type": "text", "text": prompt}], "source": {"kind": "user"}}}]
    for f in files:
        ev.append({"type": "tool/call", "data": {"turn": n, "callId": f"c{f}", "name": "edit",
                                                  "arguments": json.dumps({"file_path": f})}})
    if question:
        ev.append({"type": "tool/call", "data": {"turn": n, "callId": f"q{n}", "name": "ask_user_question",
                                                  "arguments": json.dumps({"questions": question})}})
    if final:
        message = {
            "content": [{"type": "reasoning", "text": "hmm"}, {"type": "text", "text": final}],
            "source": {"kind": "model", "model": "qwen4-35b-a3b"},
        }
        if usage is not None:
            message["usage"] = usage
        ev.append({"type": "assistant/message", "data": {"turn": n, "message": message}})
    if ended:
        ev.append({"type": "turn/end", "data": {"turn": n, "reason": {"kind": reason}}})
    return ev


def result(call_id, payload):
    return {"type": "tool/result", "data": {"message": {"toolCallId": call_id,
                                                       "content": [{"type": "text", "text": json.dumps(payload)}]}}}


def write_agy_transcript(brain: Path, sid: str, *rows: dict):
    path = brain / sid / ".system_generated" / "logs" / "transcript_full.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


QUESTION = [{"id": "q", "question": "Use an f-string?", "multi_select": False,
             "options": [{"label": "Yes", "description": "rewrite"}, {"label": "No", "description": "keep"}]}]

AGY_IDLE = "─" * 40 + "\n>\n" + "─" * 40 + "\n? for shortcuts\n"
AGY_MENU = "Run this command?\n> 1. Yes, run command\n  2. No, cancel\n\n  ↑/↓ Navigate · tab Amend\nesc to cancel\n"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.cwd = self.dir / "repo"
        self.cwd.mkdir()
        (self.cwd / "greet.py").write_text("def greet(n):\n    return n\n")
        self.h = FakeHerdr()
        self.a = FakeAdapter(self.h)
        self.clock = Clock()
        self.cfg = load_config(self.dir / "none.toml")
        self.cfg["context"]["share_conversation"] = False
        self.cfg["worker"]["agent"] = "dsh"
        p = mock.patch.object(workers, "available", lambda cfg: ["dsh", "codex"])  # not this machine's
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(dsh, "PROFILES_DIR", self.dir / "profiles")  # nor this one's
        p.start()
        self.addCleanup(p.stop)
        self.parent = Parent(pane="w1:p1", workspace="w1", session_id="sess-1", cwd=str(self.cwd), agent="Claude Code")
        self.m = self.make()

    def make(self):
        return Manager(self.h, self.a, self.cfg, self.parent, self.dir / "state", clock=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def dsh_profiles(self, *names, bundle=dsh.TUI_BUNDLE):
        for n in names:
            p = dsh.PROFILES_DIR / n / "package.json"
            p.parent.mkdir(parents=True)
            p.write_text(json.dumps({"dsh": {"profile": {"bundles": ["@deepseek-ai/dsh-base", bundle]}}}))

    def run_job(self, **kw):
        v = self.m.delegate(kw.pop("task", "Fix greet"), **kw)
        return v["id"], self.m.jobs[v["id"]]["pane"]


class JobFlow(Base):
    def test_delegate_starts_visible_worker_with_brief_as_first_prompt(self):
        jid, pane = self.run_job(task="Make greet say hello", context_notes="keep it short", files=["greet.py"])
        self.assertEqual(jid, "w1")
        self.assertIn(("split", "w1:p1", "right"), self.h.calls)  # where the requester is
        self.assertIn(("label", pane, "repo w1"), self.h.calls)
        run = [c for c in self.h.calls if c[0] == "run"][0]
        self.assertTrue(run[2].startswith('dsh-tui -- "$(cat '))
        brief = Path(self.m.jobs[jid]["brief"]).read_text()
        for s in ("## Task", "Make greet say hello", "keep it short", "greet.py (2 lines)", "ask_user_question",
                  "final message is passed back"):
            self.assertIn(s, brief)
        self.assertEqual(self.m.jobs[jid]["status"], "starting")
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "starting")
        self.a.boot(pane)
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "working")
        self.assertIn(("rename", pane, "repo-w1"), self.h.calls)

    def test_done_turn_returns_exact_final_message_and_files(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, final="⏵ Reporting\n\nChanged greet; tests pass.", files=[str(self.cwd / "greet.py")])
        self.m.tick()
        r = self.m.wait(timeout_s=0)
        self.assertEqual(len(r["ready"]), 1)
        v = r["ready"][0]
        self.assertEqual((v["status"], v["final"], v["files"], v["model"]), ("done", "Changed greet; tests pass.", ["greet.py"], "qwen4-35b-a3b"))
        self.assertEqual(self.m.wait(timeout_s=0), {"ready": [], "pending": []})  # delivered once

    def test_wait_timeout_lists_running_jobs(self):
        jid, pane = self.run_job()
        r = self.m.wait(timeout_s=0)
        self.assertEqual(r["ready"], [])
        self.assertEqual(r["pending"][0]["status"], "starting")

    def test_wait_mcp_and_cli_report_job_tokens_and_session_total(self):
        first, first_pane = self.run_job(task="First task")
        second, second_pane = self.run_job(task="Second task")
        legacy, legacy_pane = self.run_job(task="No usage available")
        s1, s2, s3 = (self.a.boot(pane) for pane in (first_pane, second_pane, legacy_pane))
        self.m.tick()
        self.a.log[s1] += turn(1, final="Interim result",
                               usage={"input_tokens": 350, "cached_tokens": 80, "output_tokens": 40})
        self.a.log[s1] += turn(2, final="First result",
                               usage={"input_tokens": 550, "cached_tokens": 120, "output_tokens": 60})
        self.a.log[s2] += turn(1, final="Second result",
                               usage={"input_tokens": 525, "cached_tokens": 110, "output_tokens": 75})
        self.a.log[s3] += turn(1, final="Legacy result")
        self.m.tick()

        ready = {v["id"]: v for v in self.m.wait(all_=True, timeout_s=0)["ready"]}
        self.assertEqual(ready[first]["tokens"], {"input": 900, "cached": 200, "output": 100, "total": 1000})
        self.assertEqual(ready[second]["tokens"], {"input": 525, "cached": 110, "output": 75, "total": 600})
        self.assertNotIn("tokens", ready[legacy])
        self.assertIn("1.0k tok", mcp.fmt_job(ready[first]))
        self.assertIn("600 tok", mcp.fmt_job(ready[second]))
        self.assertNotIn(" tok", mcp.fmt_job(ready[legacy]))

        with mock.patch.object(cli, "STATE_DIR", self.m.state_dir):
            output = cli.render(cli.load_sessions()).splitlines()
        for jid, suffix in ((first, "First result  1k tok"), (second, "Second result  600 tok"), (legacy, "Legacy result")):
            row = next(line for line in output if line.startswith(f"  {jid} "))
            self.assertTrue(row.endswith(suffix), row)
        self.assertIn("  total: 1.6k tok (cached: 310)", output)

    def test_wait_close_collects_all_reports_and_only_closes_finished_panes(self):
        self.cfg["worker"]["max_live"] = 5
        self.cfg["agents"]["codex"]["data_dir"] = str(self.dir / "codex")
        outcomes = (
            ("done", turn(1, final="Complete")),
            ("failed", turn(1, final="FAILED: Tool unavailable")),
            ("cancelled", turn(1, final="Partial work", reason="interrupted")),
            ("question", turn(1, question=QUESTION, ended=False)),
        )
        jobs = {}
        for state, events in outcomes:
            jid, pane = self.run_job(task=f"Task for {state}")
            jobs[state] = (jid, pane)
            sid = self.a.boot(pane)
            self.m.tick()
            if state == "cancelled":
                self.m.cancel(jid)
            self.a.log[sid] += events
            self.h.agent_state[pane]["agent_status"] = "idle"
        jid, pane = self.run_job(task="Requires approval", agent="codex")
        jobs["blocked"] = (jid, pane)
        self.h.agent_state[pane] = {"pane_id": pane, "agent": "codex", "agent_status": "blocked"}
        self.h.screen = AGY_MENU
        self.m.tick()
        self.clock.t += 4
        self.m.tick()

        with mock.patch.object(self.m.changed, "wait", side_effect=AssertionError("all reports should be ready")):
            text = mcp.call_tool(self.m, "wait", {"all": True, "close": True})
        for state, (jid, pane) in jobs.items():
            with self.subTest(state=state):
                self.assertIn(f"{jid} {state}", text)
                if state in ("done", "failed", "cancelled"):
                    self.assertEqual(self.m.jobs[jid]["status"], "closed")
                    self.assertIsNone(self.h.pane(pane))
                else:
                    self.assertEqual(self.m.jobs[jid]["status"], state)
                    self.assertIsNotNone(self.h.pane(pane))
        self.assertCountEqual([c for c in self.h.calls if c[0] == "close"],
                              [("close", jobs[state][1]) for state in ("done", "failed", "cancelled")])

    def test_after_hands_dependency_report_to_next_worker(self):
        j1, p1 = self.run_job(task="Write the parser")
        j2 = self.m.delegate("Write tests for the parser", after=[j1])["id"]
        self.assertEqual(self.m.jobs[j2]["status"], "queued")
        s1 = self.a.boot(p1)
        self.m.tick()
        self.a.log[s1] += turn(1, final="Parser in parse.py; entry point parse(text).", files=["parse.py"])
        self.m.tick()
        self.assertEqual(self.m.jobs[j2]["status"], "starting")
        brief = Path(self.m.jobs[j2]["brief"]).read_text()
        self.assertIn("Parser in parse.py; entry point parse(text).", brief)
        self.assertIn("Changed files: parse.py", brief)

    def test_long_messages_between_agents_arrive_whole(self):
        final = "\n".join(f"finding {i}: " + "detail " * 10 for i in range(200))
        for role in ("worker", "planner", "reviewer"):
            with self.subTest(role=role):
                j1, p1 = self.run_job(role=role)
                j2 = self.m.delegate("Use the report", after=[j1])["id"]
                s1 = self.a.boot(p1)
                self.m.tick()
                self.a.log[s1] += turn(1, final=final)
                self.m.tick()
                self.assertIn(final.strip(), mcp.call_tool(self.m, "wait", {"handles": [j1]}))
                self.assertIn(final.strip(), Path(self.m.jobs[j2]["brief"]).read_text())
                self.m.close([j1, j2])

    def test_a_follow_up_too_long_to_type_is_handed_over_as_a_file(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, final="ok")
        self.m.tick()
        self.m.wait([jid], timeout_s=0)
        text = "é" * 70_000  # 140 kB
        self.m.reply(jid, text)
        path = self.m.brief_dir / f"{jid}-2.md"
        self.assertEqual(path.read_text(), text + "\n")
        self.assertIn(str(path), self.a.injected[-1][1])
        self.assertLess(len(self.a.injected[-1][1]), 1000)

    def test_failed_dependency_fails_dependent(self):
        j1, p1 = self.run_job()
        j2 = self.m.delegate("next", after=[j1])["id"]
        self.m.cancel(j1)  # still starting: interrupt...
        self.m.jobs[j1]["status"] = "failed"
        self.m.tick()
        self.assertEqual(self.m.jobs[j2]["status"], "failed")
        self.assertIn("dependency w1 failed", self.m.jobs[j2]["error"])

    def test_unknown_dependency_rejected(self):
        with self.assertRaises(JobError):
            self.m.delegate("x", after=["w9"])

    def test_model_and_effort_must_not_start_with_a_dash(self):
        for kw in ({"model": "-evil"}, {"effort": "-evil"}):
            with self.assertRaises(JobError):
                self.m.delegate("x", **kw)

    def test_question_then_answer_then_done(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, question=QUESTION, ended=False)
        self.m.tick()
        r = self.m.wait(timeout_s=0)
        self.assertEqual(r["ready"][0]["status"], "question")
        self.assertEqual(r["ready"][0]["questions"][0]["question"], "Use an f-string?")
        text = mcp.fmt_job(r["ready"][0])
        self.assertIn("1. Yes - rewrite", text)
        v = self.m.reply(jid, "No")
        self.assertEqual(self.a.answered, [(pane, ["No"])])
        self.assertEqual(v["recorded_answer"], {"answers": [{"selected": ["No"]}]})
        self.assertEqual(self.m.jobs[jid]["status"], "working")
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "working")  # answered: not asked again
        self.a.log[sid] += [{"type": "assistant/message", "data": {"turn": 1, "message": {"content": [{"type": "text", "text": "Kept it."}], "source": {}}}},
                            {"type": "turn/end", "data": {"turn": 1, "reason": {"kind": "completed"}}}]
        self.m.tick()
        self.assertEqual(self.m.wait(timeout_s=0)["ready"][0]["final"], "Kept it.")

    def test_question_already_answered_in_the_pane(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, question=QUESTION, ended=False)
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "question")
        self.a.log[sid].append(result("q1", {"answers": [{"selected": ["Yes"]}]}))
        v = self.m.reply(jid, "No")
        self.assertEqual(self.a.answered, [])  # nothing was typed
        self.assertEqual(v["recorded_answer"], {"answers": [{"selected": ["Yes"]}]})
        self.assertIn("already answered", v["error"])
        self.assertEqual((self.m.jobs[jid]["status"], self.m.jobs[jid]["error"]), ("working", None))

    def test_multiple_questions_need_answers_list(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, question=QUESTION * 2, ended=False)
        self.m.tick()
        with self.assertRaises(JobError):
            self.m.reply(jid, "Yes")
        self.m.reply(jid, "", answers=["Yes", "No"])
        self.assertEqual(self.a.answered[-1][1], ["Yes", "No"])

    def test_follow_up_continues_same_session(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, final="v1")
        self.m.tick()
        self.m.wait(timeout_s=0)
        self.m.reply(jid, "Also handle empty names.")
        self.assertEqual(self.a.injected, [(f"/sock/{sid}", "Also handle empty names.")])
        self.assertEqual((self.m.jobs[jid]["status"], self.m.jobs[jid]["target"]), ("working", 2))
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "working")  # turn 1 is old news
        self.a.log[sid] += turn(2, final="v2", files=["greet.py"])
        self.m.tick()
        v = self.m.wait(timeout_s=0)["ready"][0]
        self.assertEqual((v["final"], v["turn"], v["files"]), ("v2", 2, ["greet.py"]))

    def test_reply_while_working_is_refused(self):
        jid, pane = self.run_job()
        self.a.boot(pane)
        self.m.tick()
        with self.assertRaises(JobError):
            self.m.reply(jid, "more")

    def test_user_continuing_in_pane_is_followed(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, final="v1")
        self.m.tick()
        self.m.wait(timeout_s=0)
        self.a.log[sid] += turn(2, ended=False)
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "working")
        self.a.log[sid] += [{"type": "turn/end", "data": {"turn": 2, "reason": {"kind": "completed"}}}]
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["result"]["turn"], 2)

    def test_pane_closed_by_hand_fails_job(self):
        jid, pane = self.run_job()
        self.a.boot(pane)
        self.m.tick()
        self.h.close(pane)
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "working")  # grace
        self.clock.t += 10
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "failed")
        self.assertIn("closed", self.m.jobs[jid]["error"])

    def test_hand_closed_pane_calls_worker_closed(self):
        jid, pane = self.run_job()
        self.a.boot(pane)
        self.m.tick()
        closed = []
        with mock.patch.object(self.m._worker(self.m.jobs[jid]), "closed", lambda job, last: closed.append(last)):
            self.h.close(pane)
            self.m.tick()  # grace
            self.clock.t += 10
            self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "failed")
        self.assertEqual(closed, [True])

    def test_worker_exit_fails_job_with_screen(self):
        jid, pane = self.run_job()
        self.a.boot(pane)
        self.m.tick()
        self.h.agent_state.pop(pane)
        self.h.screen = "Error: gateway unreachable"
        self.m.tick()
        self.clock.t += 10
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "failed")
        self.assertIn("gateway unreachable", self.m.jobs[jid]["error"])

    def test_start_timeout(self):
        jid, pane = self.run_job()
        self.clock.t += 200
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "failed")

    def test_cancel(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        self.m.cancel(jid)
        self.assertIn(("keys", pane, "esc"), self.h.calls)
        self.a.log[sid] += turn(1, final="partial", reason="interrupted")
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "cancelled")
        j2 = self.m.delegate("later", after=[jid])["id"]
        self.m.tick()
        self.assertEqual(self.m.jobs[j2]["status"], "failed")

    def test_max_live_queues_then_evicts_collected_worker(self):
        self.cfg["worker"]["max_live"] = 1
        j1, p1 = self.run_job()
        j2 = self.m.delegate("second")["id"]
        self.assertEqual(self.m.jobs[j2]["status"], "queued")
        s1 = self.a.boot(p1)
        self.m.tick()
        self.a.log[s1] += turn(1, final="done")
        self.m.tick()
        self.assertEqual(self.m.jobs[j2]["status"], "queued")  # w1 not collected yet: keep it
        self.m.wait([j1], timeout_s=0)
        self.m.tick()
        self.assertEqual(self.m.jobs[j1]["status"], "closed")
        self.assertIn(("close", p1), self.h.calls)
        self.assertEqual(self.m.jobs[j2]["status"], "starting")

    def test_workers_share_the_requesters_tab_while_there_is_room(self):
        self.cfg["worker"]["max_live"] = 8
        for i in range(5):
            self.m.delegate(f"t{i}")
        kinds = [c for c in self.h.calls if c[0] in ("tab", "split")]
        self.assertEqual(kinds, [("split", "w1:p1", "right"), ("split", "w1:p2", "down"), ("split", "w1:p2", "down"),
                                 ("split", "w1:p3", "down"), ("tab", "repo workers")])
        self.assertEqual(self.h.sizes["w1:p1"], (91, 74))  # split once only

    def test_two_requesters_in_one_folder_have_different_names(self):
        def rename(p, name):
            if name == "repo-w1":
                raise HerdrError("agent_name_taken", name)
            self.h.calls.append(("rename", p, name))
        self.h.rename = rename
        jid, pane = self.run_job(name="fix")
        self.a.boot(pane)
        self.m.tick()
        self.assertIn(("rename", pane, f"repo-{self.m.tag}-w1"), self.h.calls)
        self.assertIn(("label", pane, f"repo-{self.m.tag} w1 · fix"), self.h.calls)

    def test_no_room_beside_a_small_requester(self):
        self.h.sizes["w1:p1"] = (100, 30)
        self.run_job()
        self.assertIn(("tab", "repo workers"), self.h.calls)

    def test_waiting_for_all_does_not_hang_when_the_rest_needs_the_panes(self):
        self.cfg["worker"]["max_live"] = 1
        j1, p1 = self.run_job(task="a")
        j2 = self.m.delegate("b")["id"]
        sid = self.a.boot(p1)
        self.m.tick()
        self.assertFalse(self.m._stuck())  # j1 still runs
        self.a.log[sid] += turn(1, final="ok")
        self.m.tick()
        self.assertEqual(self.m.jobs[j2]["status"], "queued")
        with mock.patch.object(self.m.changed, "wait", side_effect=AssertionError("would hang")):
            r = self.m.wait(all_=True, timeout_s=600)
        self.assertEqual(([v["id"] for v in r["ready"]], [v["id"] for v in r["pending"]]), ([j1], [j2]))
        self.m.tick()
        self.assertEqual(self.m.jobs[j2]["status"], "starting")

    def test_waiting_for_all_returns_what_holds_up_the_rest(self):
        j1, _ = self.run_job(task="a")
        self.m.delegate("b", after=[j1])
        for status in ("question", "blocked"):
            self.m.jobs[j1]["status"] = status
            self.assertTrue(self.m._stuck(), status)
        for status in ("working", "done", "failed"):  # these go on by themselves
            self.m.jobs[j1]["status"] = status
            self.assertFalse(self.m._stuck(), status)

    def finished(self):
        jid, pane = self.run_job(auto_close=True)
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, final="ok")
        self.m.tick()
        return jid, pane

    def test_a_pane_the_user_has_sent_on_stays_open(self):
        jid, pane = self.finished()
        with mock.patch.object(self.h, "agents", return_value={pane: {"agent_status": "working"}}), \
                mock.patch("orchmcp.jobs.time.sleep"):
            self.assertEqual(self.m.wait([jid], timeout_s=0)["ready"][0]["final"], "ok")
        self.assertIsNotNone(self.h.pane(pane))

    def test_a_report_is_not_lost_when_its_pane_cannot_be_closed(self):
        jid, _ = self.finished()
        with mock.patch.object(self.m, "close", side_effect=HerdrError("timeout", "x")):
            self.assertEqual(self.m.wait([jid], timeout_s=0)["ready"][0]["final"], "ok")

    def test_requesters_with_similar_keys_have_their_own_tags(self):
        tags = {Manager(self.h, self.a, self.cfg, Parent(p, "w1", None, str(self.cwd), "Codex"), self.dir / "state").tag
                for p in ("w1:p1", "w1:p2")}
        self.assertEqual(len(tags), 2)

    def test_grid_placement(self):
        self.cfg["worker"].update(max_live=8, place="tab")
        for i in range(5):
            self.m.delegate(f"t{i}")
        kinds = [c for c in self.h.calls if c[0] in ("tab", "split")]
        self.assertEqual([k[0] for k in kinds], ["tab", "split", "split", "split", "tab"])
        self.assertEqual([k[2] for k in kinds if k[0] == "split"], ["right", "down", "down"])

    def test_close_collected(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, final="ok")
        self.m.tick()
        self.assertEqual(self.m.close()["closed"], [])  # not collected
        self.m.wait(timeout_s=0)
        self.assertEqual(self.m.close()["closed"], [jid])
        with self.assertRaises(JobError):
            self.m.reply(jid, "more")

    def test_isolate_uses_worktree(self):
        os.system(f"git -C {self.cwd} init -q && git -C {self.cwd} -c user.email=t@t -c user.name=t commit -q --allow-empty -m init")
        v = self.m.delegate("x", isolate=True)
        job = self.m.jobs[v["id"]]
        self.assertTrue(job["cwd"].endswith(f".orchmcp/worktrees/{self.m.tag}-w1"))
        self.assertEqual(job["branch"], f"orchmcp/{self.m.tag}/w1")
        self.assertIn("separate git worktree", Path(job["brief"]).read_text())
        self.assertIn(".orchmcp/", (self.cwd / ".git" / "info" / "exclude").read_text())

    def test_a_worktree_made_from_a_worktree_is_not_inside_it(self):
        g = f"git -c user.email=t@t -c user.name=t -C"
        os.system(f"{g} {self.cwd} init -q && {g} {self.cwd} commit -q --allow-empty -m init")
        first = self.m.jobs[self.m.delegate("x", isolate=True)["id"]]["cwd"]
        os.system(f"{g} {first} commit -q --allow-empty -m further")
        second = self.m.jobs[self.m.delegate("y", isolate=True, cwd=first)["id"]]["cwd"]
        self.assertEqual(Path(second).parent, Path(first).parent)
        self.assertEqual(context.git(second, "log", "-1", "--format=%s").strip(), "further")  # but from its state

    def test_state_survives_restart(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        m2 = self.make()
        self.assertEqual(m2.jobs[jid]["status"], "working")
        self.a.log[sid] += turn(1, final="after restart")
        m2.tick()
        self.assertEqual(m2.wait(timeout_s=0)["ready"][0]["final"], "after restart")
        self.assertEqual(m2.delegate("next")["id"], "w2")


class Reuse(Base):
    def finish(self, jid, pane, collect=True):
        sid = self.a.sessions.get(pane)
        if sid is None:
            sid = self.a.boot(pane)
            self.m.tick()
        job = self.m.jobs[jid]
        self.a.log[sid] += turn(job["target"], final="Prior result")
        self.h.agent_state[pane]["agent_status"] = "idle"
        self.m.tick()
        self.assertEqual(job["status"], "done")
        if collect:
            self.assertEqual(self.m.wait([jid], timeout_s=0)["ready"][0]["status"], "done")
        return sid

    def test_all_reuse_forms_keep_the_pane_and_send_a_compact_delta(self):
        jid, pane = self.run_job(task="Original task", context_notes="Earlier notes. " * 100)
        sid = self.finish(jid, pane)
        job = self.m.jobs[jid]
        original = Path(job["brief"]).read_text()
        for n, reuse in enumerate(("auto", True, "w1"), start=1):
            with self.subTest(reuse=reuse), mock.patch.object(context, "diff", return_value="+new doc") as diff:
                task = f"Update the docs ({n})"
                text = mcp.call_tool(self.m, "delegate", {"task": task, "wait": False, "reuse": reuse, "context": "Use short examples",
                                                         "files": ["greet.py:1-2"], "diff": "HEAD"})
                self.assertIn(f"{jid} working (reused)", text)
                self.assertEqual(list(self.m.jobs), [jid])
                self.assertEqual((job["pane"], job["session"], job["reuses"], job["target"], job["task"]),
                                 (pane, sid, n, n + 1, task))
                self.assertEqual(len(self.a.injected), n)
                socket, delta = self.a.injected[-1]
                self.assertEqual(socket, f"/sock/{sid}")
                self.assertTrue(delta.startswith(f"## Task\n{task}\n"))
                for section in ("## Context\nUse short examples", "## Files\n- greet.py:1-2", "## Diff", "+new doc"):
                    self.assertIn(section, delta)
                for original_text in ("Original task", "Earlier notes.", "## Rules", "Prior result"):
                    self.assertNotIn(original_text, delta)
                self.assertLess(len(delta), len(original) // 2)
                diff.assert_called_once_with(str(self.cwd), "HEAD", self.cfg["context"]["diff_chars"])
                self.finish(jid, pane)
        self.assertEqual(Path(job["brief"]).read_text(), original)
        self.assertEqual([c[1] for c in self.h.calls if c[0] == "run"], [pane])

    def test_max_reuses_limits_both_automatic_and_explicit_reuse(self):
        self.cfg["worker"]["max_reuses"] = 1
        jid, pane = self.run_job()
        self.finish(jid, pane)
        self.assertEqual(self.m.delegate("One more task", reuse=True)["id"], jid)
        self.finish(jid, pane)
        with self.assertRaisesRegex(JobError, f"{jid} is not an eligible worker to reuse"):
            self.m.delegate("Explicitly over the limit", reuse=jid)
        fresh = self.m.delegate("Automatically over the limit", reuse="auto")
        self.assertNotEqual(fresh["id"], jid)
        self.assertNotEqual(fresh["pane"], pane)
        self.assertEqual(self.m.jobs[jid]["reuses"], 1)
        self.assertEqual(self.m.jobs[fresh["id"]]["reuses"], 0)

    def test_automatic_reuse_chooses_a_collected_worker_over_busier_panes(self):
        idle, idle_pane = self.run_job()
        self.finish(idle, idle_pane)
        busy, busy_pane = self.run_job()
        self.a.boot(busy_pane)
        self.m.tick()
        uncollected, uncollected_pane = self.run_job()
        self.finish(uncollected, uncollected_pane, collect=False)
        removed, removed_pane = self.run_job()
        self.finish(removed, removed_pane)
        self.h.close(removed_pane)
        for handle in (busy, uncollected, removed):
            with self.subTest(handle=handle), self.assertRaisesRegex(JobError, f"{handle} is not an eligible worker to reuse"):
                self.m.delegate("Explicit ineligible pane", reuse=handle)
        self.assertEqual(self.m.delegate("Find the idle pane", reuse=True)["pane"], idle_pane)

    def test_reviewers_are_never_reused(self):
        jid, pane = self.run_job(role="reviewer")
        self.finish(jid, pane)
        with self.assertRaisesRegex(JobError, "reuse requires a non-reviewer job"):
            self.m.delegate("Review again", role="reviewer", reuse=jid)
        fresh = self.m.delegate("Review again", role="reviewer", reuse=True)
        self.assertNotEqual(fresh["id"], jid)
        self.assertEqual(self.a.injected, [])

    def test_isolated_tasks_and_workers_are_not_reused(self):
        jid, pane = self.run_job()
        self.finish(jid, pane)
        worktree = self.dir / "worktree"
        worktree.mkdir()
        with self.assertRaisesRegex(JobError, "reuse requires a non-reviewer job without isolate or after"):
            self.m.delegate("Isolate explicitly", isolate=True, reuse=jid)
        with mock.patch.object(context, "make_worktree", return_value=(str(worktree), "orchmcp/isolated")):
            fresh = self.m.delegate("Isolate automatically", isolate=True, reuse="auto")
        self.assertNotEqual(fresh["id"], jid)
        self.finish(fresh["id"], fresh["pane"])
        with self.assertRaisesRegex(JobError, "is not an eligible worker to reuse"):
            self.m.delegate("Work in the old worktree", cwd=str(worktree), reuse=fresh["id"])
        self.assertEqual(self.a.injected, [])

    def test_after_starts_a_new_job_and_protects_its_upstream_worker(self):
        jid, pane = self.run_job()
        self.finish(jid, pane)
        prerequisite, _ = self.run_job()
        with self.assertRaisesRegex(JobError, "reuse requires a non-reviewer job without isolate or after"):
            self.m.delegate("Wait for prerequisite", after=[prerequisite], reuse=jid)
        dependent = self.m.delegate("Needs both results", after=[prerequisite, jid], reuse=True)
        self.assertEqual((dependent["status"], dependent["after"]), ("queued", [prerequisite, jid]))
        self.assertNotEqual(dependent["id"], jid)
        with self.assertRaisesRegex(JobError, f"{jid} is not an eligible worker to reuse"):
            self.m.delegate("Do not overwrite the prerequisite report", reuse=jid)
        fresh = self.m.delegate("Independent task", reuse="auto")
        self.assertNotEqual(fresh["id"], jid)
        self.assertEqual(self.a.injected, [])


class AgyMain(Base):
    TRUST = " Trust this folder?\n\n ❯ No, exit\n   Yes, I trust this folder\n\n enter to confirm\n"

    def blocked(self, screen=None):
        jid, pane = self.run_job()
        job = self.m.jobs[jid]
        screen = screen or self.TRUST
        job.update(status="blocked", was="working", was_delivered=False, delivered=False,
                   blocked_since=self.clock(), screen="\n".join(l for l in screen.splitlines() if l.strip()))
        self.h.screen = screen
        return jid, pane, job

    def test_reply_turns_not_ready_into_a_job_error(self):
        jid = self.m.delegate("Fix greet", agent="agy")["id"]
        job = self.m.jobs[jid]
        job.update(status="done", session="agy-1", target=1, delivered=True, finished=self.clock())
        before = (job["status"], job["target"], job["delivered"], job["started"], job["finished"])
        with mock.patch.object(self.m._worker(job), "send", side_effect=workers.NotReady("prompt")):
            with self.assertRaisesRegex(JobError, r"nothing was sent: the pane of w1 \([^)]+\) does not show agy's input line\."
                                                   r" It may be at a prompt that is the user's to answer; the user should look there"):
                self.m.reply(jid, "more")
        self.assertEqual([c for c in self.h.calls if c[0] == "prompt"], [])
        self.assertEqual((job["status"], job["target"], job["delivered"], job["started"], job["finished"]), before)

    def claude_screen(self, at=0, command="touch /tmp/x/made-by-\n probe.txt"):
        options = (("1. Yes",), ("2. Yes, and always allow access to", "/tmp/x", "from this project"),
                   ("3. Yes, and switch to auto mode · auto mode", "handles these prompts for you"), ("4. No",))
        lines = ["─" * 40, " Bash command", " Create an empty probe file", "╌" * 40, *command.splitlines(), "╌" * 40,
                 " Do you want to proceed?"]
        for i, option in enumerate(options):
            lines.append((" ❯ " if i == at else "   ") + option[0])
            lines += ["      " + rest for rest in option[1:]]
        lines += ["", " tab to amend · esc to cancel" if at in (0, 3) else " esc to cancel"]
        return "\n".join(lines) + "\n"

    def claude_job(self, at=0):
        state = {"at": at, "done": False}
        jid, pane, job = self.blocked(self.claude_screen(at))
        def keys(p, *ks):
            self.h.calls.append(("keys", p, *ks))
            for k in ks:
                if k == "down":
                    state["at"] = min(state["at"] + 1, 3)
                elif k == "up":
                    state["at"] = max(state["at"] - 1, 0)
                elif k == "enter":
                    state["done"] = True
            self.h.screen = "working on it\n" if state["done"] else self.claude_screen(state["at"])
        self.h.keys = keys
        return jid, pane, job, state

    def test_answer_prompt_chooses_4_and_2_when_the_hint_line_changes(self):
        for choice, want in (("4. No", "4. No"), ("Yes, and always allow access to /tmp/x from this project",
                                                    "2. Yes, and always allow access to /tmp/x from this project")):
            jid, pane, job, state = self.claude_job()
            v = self.m.answer_prompt(jid, choice)
            self.assertEqual((v["prompt_answer"], v["status"]), (want, "working"))

    def test_answer_prompt_refuses_when_the_command_changes_after_a_key(self):
        jid, pane, job, state = self.claude_job()
        real_keys = self.h.keys
        def keys(p, *ks):
            if ks == ("down",):
                state["at"] = 1
                self.h.screen = self.claude_screen(1, command="touch /tmp/x/other.txt")
            else:
                real_keys(p, *ks)
        self.h.keys = keys
        with mock.patch("orchmcp.dsh.time.sleep"), mock.patch("orchmcp.dsh.time.time", side_effect=range(1000)):
            with self.assertRaisesRegex(JobError, "nothing was chosen"):
                self.m.answer_prompt(jid, "4. No")
        self.assertNotIn(("keys", pane, "enter"), self.h.calls)

    def test_answer_prompt_refuses_when_the_command_changes_before_enter(self):
        jid, pane, job = self.blocked(self.claude_screen())
        seen = {"n": 0}
        def read(p, *a, **k):
            seen["n"] += 1
            return self.claude_screen() if seen["n"] == 1 else self.claude_screen(command="touch /tmp/x/other.txt")
        self.h.read = read
        with self.assertRaisesRegex(JobError, "prompt changed before Enter"):
            self.m.answer_prompt(jid, "1. Yes")
        self.assertNotIn(("keys", pane, "enter"), self.h.calls)

    def test_answer_prompt_enter_that_does_nothing_is_still_there_for_option_2(self):
        jid, pane, job, state = self.claude_job()
        real_keys = self.h.keys
        def keys(p, *ks):
            if ks == ("enter",):
                self.h.calls.append(("keys", p, *ks))  # does nothing: the hint line changes only with the cursor
            else:
                real_keys(p, *ks)
        self.h.keys = keys
        with mock.patch("orchmcp.dsh.time.sleep"), mock.patch("orchmcp.dsh.time.time", side_effect=range(1000)):
            with self.assertRaisesRegex(JobError, "still there after choosing"):
                self.m.answer_prompt(jid, "Yes, and always allow access to /tmp/x from this project")
        self.assertIn(("keys", pane, "enter"), self.h.calls)
        self.assertEqual(job["status"], "blocked")

    def test_prompt_lines_covers_the_visible_screen(self):
        lines = [f"filler {i}" for i in range(20)] + ["Run this command?", "> 1. Yes", "  2. No", "", "  ↑/↓ Navigate · tab Amend"]
        jid, pane, job = self.blocked("\n".join(lines) + "\n")
        job["screen"] = job["screen"].replace("filler 0", "filler X")  # outside 15 lines, inside 60
        with self.assertRaisesRegex(JobError, "nothing was sent"):
            self.m.answer_prompt(jid, "1. Yes")
        self.assertEqual([c for c in self.h.calls if c[0] == "keys"], [])

    def test_sweep_cleans_up_a_settings_file_once_the_pane_is_gone(self):
        jid = self.m.delegate("Fix greet", agent="agy")["id"]
        job = self.m.jobs[jid]
        settings = Path(job["brief"]).with_suffix(".settings.json")
        settings.write_text("{}")
        job.update(status="failed", error="boom")
        self.m.tick()  # the pane is still there: agy may still need the file
        self.assertTrue(settings.exists())
        self.assertFalse(job.get("swept"))
        job["pane"] = None
        self.clock.t += 61  # the sweep runs at most once a minute
        self.m.tick()
        self.assertFalse(settings.exists())
        self.assertTrue(job["swept"])

    def test_sweep_retries_when_the_unlink_fails_once(self):
        jid = self.m.delegate("Fix greet", agent="agy")["id"]
        job = self.m.jobs[jid]
        settings = Path(job["brief"]).with_suffix(".settings.json")
        settings.write_text("{}")
        job.update(status="failed", error="boom", pane=None)
        orig_unlink = Path.unlink
        failed = {"once": False}
        def unlink(self, missing_ok=False):
            if self == settings and not failed["once"]:
                failed["once"] = True
                raise PermissionError("nope")
            return orig_unlink(self, missing_ok=missing_ok)
        with mock.patch.object(Path, "unlink", unlink):
            self.m.tick()
            self.assertTrue(settings.exists())
            self.assertFalse(job.get("swept"))  # the next sweep tries again
            self.clock.t += 61
            self.m.tick()
        self.assertFalse(settings.exists())
        self.assertTrue(job["swept"])

    def test_failed_start_cleans_up_the_settings_file(self):
        orig = workers.Worker.prepare
        def prepare(self, job):
            Path(job["brief"]).with_suffix(".settings.json").write_text("{}")  # what a worker leaves next to the brief
            return orig(self, job)
        with mock.patch.object(workers.Worker, "prepare", prepare), \
             mock.patch.object(Manager, "_place", side_effect=RuntimeError("no pane")):
            self.m.delegate("Fix greet", agent="agy")
        job = self.m.jobs["w1"]
        self.assertEqual(job["status"], "failed")
        self.assertIn("no pane", job["error"])
        self.assertTrue(Path(job["brief"]).exists())
        self.assertFalse(Path(job["brief"]).with_suffix(".settings.json").exists())

    def test_answer_prompt_moves_cursor_from_one_snapshot(self):
        jid, pane, job = self.blocked()
        def keys(p, *ks):
            self.h.calls.append(("keys", p, *ks))
            if ks == ("down",):
                self.h.screen = self.h.screen.replace("❯ No, exit", "  No, exit").replace("   Yes", " ❯ Yes")
            elif ks == ("enter",):
                self.h.screen = "working on it\n"
        self.h.keys = keys
        v = self.m.answer_prompt(jid, "Yes, I trust this folder")
        self.assertEqual((v["status"], v["prompt_answer"]), ("working", "Yes, I trust this folder"))
        self.assertIn(("keys", pane, "enter"), self.h.calls)

    def test_answer_prompt_initial_mismatch_updates_screen_and_sends_nothing(self):
        jid, pane, job = self.blocked()
        job["screen"] = "some older prompt"
        with self.assertRaisesRegex(JobError, "(?s)nothing was sent:.*Trust this folder"):
            self.m.answer_prompt(jid, "No, exit")
        self.assertEqual(job["screen"], "\n".join(l for l in self.TRUST.splitlines() if l.strip()))
        self.assertEqual([c for c in self.h.calls if c[0] == "keys"], [])

    def test_answer_prompt_loop_rejects_a_different_prompt_with_same_options(self):
        jid, pane, job = self.blocked()
        def keys(p, *ks):
            self.h.calls.append(("keys", p, *ks))
            if ks == ("down",):
                self.h.screen = " Trust that folder?\n\n   No, exit\n ❯ Yes, I trust this folder\n\n enter to confirm\n"
        self.h.keys = keys
        with self.assertRaisesRegex(JobError, "nothing was chosen"):
            self.m.answer_prompt(jid, "Yes, I trust this folder")
        self.assertNotIn(("keys", pane, "enter"), self.h.calls)

    def test_answer_prompt_reads_again_before_enter(self):
        jid, pane, job = self.blocked()
        seen = {"n": 0}
        def read(p, *a, **k):
            seen["n"] += 1
            return self.TRUST if seen["n"] == 1 else " Trust that folder?\n\n ❯ No, exit\n   Yes, I trust this folder\n\n enter to confirm\n"
        self.h.read = read
        with self.assertRaisesRegex(JobError, "prompt changed before Enter.*user has to answer it in pane"):
            self.m.answer_prompt(jid, "No, exit")
        self.assertNotIn(("keys", pane, "enter"), self.h.calls)

    def test_asker_is_stored_at_creation_and_used_after_session_changes(self):
        jid, pane = self.run_job()
        job = self.m.jobs[jid]
        self.assertEqual(job["asker"], "sess-1")
        self.m.parent.session_id = "sess-2"  # agy and Codex send a new id with every call
        job["share_conversation"] = True
        with mock.patch.object(context, "conversation_digest", lambda sid, n: f"TALK OF {sid}"):
            self.assertEqual(self.m._given(job)["talk"], "TALK OF sess-1")

    def test_given_falls_back_for_a_job_without_asker(self):
        jid, pane = self.run_job()
        job = self.m.jobs[jid]
        del job["asker"]
        job["share_conversation"] = True
        self.m.parent.session_id = "sess-new"
        with mock.patch.object(context, "conversation_digest", lambda sid, n: f"TALK OF {sid}"):
            self.assertEqual(self.m._given(job)["talk"], "TALK OF sess-new")

    def test_parcel_uses_asker_for_a_job_on_another_machine(self):
        jid, pane = self.run_job()
        job = self.m.jobs[jid]
        job["share_conversation"] = True
        self.m.parent.session_id = "sess-2"
        with mock.patch.object(context, "conversation_digest", lambda sid, n: f"TALK OF {sid}"):
            parcel = self.m.parcel(job)
        self.assertEqual(parcel["given"]["talk"], "TALK OF sess-1")  # _given ran here, with this job's asker

    def test_worker_for_a_reports_job_is_a_reporter_cached_apart(self):
        job = {"agent": "agy", "record": None, "reports": {"turn": 1, "done": []}}
        reporter = self.m._worker(job)
        self.assertIsInstance(reporter, workers.Reporter)
        self.assertEqual((reporter.kind, reporter.spec.get("record")), ("agy", False))
        self.assertIs(self.m._worker(job), reporter)
        normal = self.m._worker({"agent": "agy"})
        self.assertIsInstance(normal, workers.Agy)
        self.assertIsNot(normal, reporter)
        self.assertEqual(set(self.m._workers), {"agy"})
        self.assertEqual(set(self.m._report_workers), {"agy"})

    def test_brief_is_set_before_prepare(self):
        seen = []
        orig = workers.Worker.prepare
        def spy(self, job):
            seen.append(job.get("brief"))
            return orig(self, job)
        with mock.patch.object(workers.Worker, "prepare", spy):
            jid, pane = self.run_job()
        self.assertEqual(seen, [self.m.jobs[jid]["brief"]])
        self.assertTrue(Path(seen[0]).exists())


class Setup(unittest.TestCase):
    """A fake home, with `claude` and `codex` as small scripts on a PATH of their own."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.link = self.home / ".local/bin/orchmcp"
        self.codex = self.home / ".codex/config.toml"
        self.agy_path = self.home / ".gemini/config/mcp_config.json"
        self.agy_skill = self.home / ".gemini/config/skills/orchmcp/SKILL.md"
        self.agy_settings = self.home / ".gemini/antigravity-cli/settings.json"
        p = mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": str(self.bin)})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("CODEX_HOME", None)
        # Defaults, not whoever runs this: load_config() would read the real ~/.config/orchmcp/config.toml.
        p = mock.patch.object(setup, "load_config", lambda *a, **k: load_config(self.home / "no-such-config.toml"))
        p.start()
        self.addCleanup(p.stop)

    def tool(self, name, body="exit 0"):
        f = self.bin / name
        f.write_text(f"#!/bin/sh\n{body}\n")
        f.chmod(0o755)

    def claude(self):
        reg = self.home / "registered"
        self.tool("claude", f'if [ "$2" = get ]; then read -r l < {reg} && echo "$l"; else echo "$@" > {reg}; fi 2>/dev/null')
        return reg

    def run_setup(self):
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            return setup.main(), out.getvalue()

    def test_first_run_registers_both_and_a_second_changes_nothing(self):
        reg = self.claude()
        self.tool("codex")
        self.codex.parent.mkdir()
        self.codex.write_text('model = "x"\n[projects."/p"]\ntrust_level = "trusted"')
        self.codex.chmod(0o600)
        code, out = self.run_setup()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.link.resolve(), setup.LAUNCHER)
        self.assertEqual(reg.read_text().strip(), f"mcp add --scope user orchmcp -- {self.link} mcp")
        cfg = tomllib.loads(self.codex.read_text())
        self.assertEqual(cfg["projects"], {"/p": {"trust_level": "trusted"}})
        self.assertEqual(cfg["mcp_servers"]["orchmcp"], {
            "command": str(self.link), "args": ["mcp"], "tool_timeout_sec": 1860,
            "env_vars": ["HERDR_PANE_ID", "HERDR_WORKSPACE_ID", "HERDR_SOCKET_PATH", "SSH_AUTH_SOCK"]})
        self.assertEqual(self.codex.stat().st_mode & 0o777, 0o600)
        before = self.codex.read_text()
        code, out = self.run_setup()
        self.assertEqual((code, out.count("already registered"), self.codex.read_text()), (0, 2, before))

    def write_agy(self, data):
        self.agy_path.parent.mkdir(parents=True, exist_ok=True)
        self.agy_path.write_text(json.dumps(data, indent=2) + "\n")
        return self.agy_path.read_text()

    def test_register_agy_installs_and_updates_the_managed_skill(self):
        self.tool("agy")
        self.assertIn("skill installed", setup.register_agy(self.link))
        installed = self.agy_skill.read_text()
        self.assertIn("name: orchmcp", installed.splitlines())
        self.assertIn(setup.AGY_SKILL_MARKER, installed.splitlines())
        self.assertIn("wait=False", installed)
        self.agy_skill.write_text(f"{setup.AGY_SKILL_MARKER}\nOld instructions\n")
        self.assertIn("skill updated", setup.register_agy(self.link))
        self.assertEqual(self.agy_skill.read_text(), installed)
        self.assertIn("skill up to date", setup.register_agy(self.link))

    def test_register_agy_preserves_a_custom_skill(self):
        self.tool("agy")
        custom = b"---\nname: orchmcp\n---\nCustom instructions.\n"
        self.agy_skill.parent.mkdir(parents=True)
        self.agy_skill.write_bytes(custom)
        self.assertIn("skill kept (custom)", setup.register_agy(self.link))
        self.assertEqual(self.agy_skill.read_bytes(), custom)
        self.assertTrue(self.agy_settings.is_file())

    def test_register_agy_merges_permissions_without_duplicates(self):
        self.tool("agy")
        self.agy_settings.parent.mkdir(parents=True)
        saved = {"theme": "dark", "permissions": {"allow": ["read_file(*)"], "ask": ["run_command(*)"],
                                                  "deny": ["write_file(*)"]}}
        self.agy_settings.write_text(json.dumps(saved))
        self.assertIn("permissions updated", setup.register_agy(self.link))
        after = self.agy_settings.read_text()
        self.assertEqual(json.loads(after), {"theme": "dark", "permissions": {
            "allow": ["read_file(*)", "mcp(orchmcp/*)"],
            "ask": ["run_command(*)", "mcp(orchmcp/answer_prompt)"],
            "deny": ["write_file(*)"],
        }})
        self.assertIn("permissions up to date", setup.register_agy(self.link))
        self.assertEqual(self.agy_settings.read_text(), after)

    def test_register_agy_respects_existing_orchmcp_denials(self):
        self.tool("agy")
        self.agy_settings.parent.mkdir(parents=True)
        for deny in ("mcp(orchmcp/*)", "mcp(orchmcp)", "  mcp(orchmcp/answer_prompt)  "):
            with self.subTest(deny=deny):
                saved = json.dumps({"permissions": {"deny": [deny], "allow": ["read_file(*)"]}}, indent=2)
                self.agy_settings.write_text(saved)
                self.assertIn("orchmcp deny rule", setup.register_agy(self.link))
                self.assertEqual(self.agy_settings.read_text(), saved)

    def test_register_agy_configures_empty_settings(self):
        self.tool("agy")
        self.agy_settings.parent.mkdir(parents=True)
        for empty in ("", " \n\t"):
            with self.subTest(empty=empty):
                self.agy_settings.write_text(empty)
                self.assertIn("permissions updated", setup.register_agy(self.link))
                self.assertEqual(json.loads(self.agy_settings.read_text()), {"permissions": {
                    "allow": ["mcp(orchmcp/*)"], "ask": ["mcp(orchmcp/answer_prompt)"],
                }})

    def test_register_agy_leaves_invalid_settings_alone(self):
        self.tool("agy")
        self.agy_settings.parent.mkdir(parents=True)
        invalid = b'{"permissions": [\n'
        self.agy_settings.write_bytes(invalid)
        self.assertIn("permissions skipped", setup.register_agy(self.link))
        self.assertEqual(self.agy_settings.read_bytes(), invalid)
        self.assertEqual(json.loads(self.agy_path.read_text())["mcpServers"]["orchmcp"]["command"], str(self.link))

    def test_agy_first_run_on_empty_config(self):
        self.tool("agy")
        self.agy_path.parent.mkdir(parents=True)
        self.agy_path.write_text("")  # a fresh install leaves the file empty
        code, out = self.run_setup()
        self.assertEqual(code, 0, out)
        self.assertIn(f"agy: registered in {self.agy_path}", out)
        self.assertEqual(json.loads(self.agy_path.read_text()), {"mcpServers": {"orchmcp": {
            "command": str(self.link), "args": ["mcp"], "timeoutSeconds": 1860}}})
        before = self.agy_path.read_text()
        code, out = self.run_setup()
        self.assertEqual((code, self.agy_path.read_text()), (0, before))
        self.assertIn("agy: already registered", out)

    def test_agy_first_run_keeps_other_servers_and_keys(self):
        self.tool("agy")
        self.write_agy({"other": 1, "mcpServers": {"other": {"command": "/opt/other", "args": []}}})
        code, out = self.run_setup()
        self.assertEqual(code, 0, out)
        cfg = json.loads(self.agy_path.read_text())
        self.assertEqual(cfg["other"], 1)
        self.assertEqual(cfg["mcpServers"]["other"], {"command": "/opt/other", "args": []})
        self.assertEqual(cfg["mcpServers"]["orchmcp"], {
            "command": str(self.link), "args": ["mcp"], "timeoutSeconds": 1860})
        before = self.agy_path.read_text()
        self.assertIn("agy: already registered", self.run_setup()[1])
        self.assertEqual(self.agy_path.read_text(), before)

    def test_agy_new_file_gets_mode_600(self):
        self.tool("agy")
        self.assertIn("agy: registered in", self.run_setup()[1])
        self.assertEqual(self.agy_path.stat().st_mode & 0o777, 0o600)

    def test_agy_missing_timeout_is_added(self):
        self.tool("agy")
        for timeout in (None, 0):
            entry = {"command": str(self.link), "args": ["mcp"], "note": "keep me"}
            if timeout is not None:
                entry["timeoutSeconds"] = timeout
            self.write_agy({"mcpServers": {"orchmcp": entry}})
            code, out = self.run_setup()
            self.assertEqual(code, 0, out)
            self.assertIn("added timeoutSeconds 1860", out)
            self.assertEqual(json.loads(self.agy_path.read_text())["mcpServers"]["orchmcp"],
                             {**entry, "timeoutSeconds": 1860})

    def test_agy_existing_timeouts_and_other_servers_left_alone(self):
        self.tool("agy")
        for timeout, want in ((180, "calls stop after 180 s"), (1500, "calls stop after 1500 s"), (1860, "agy: already registered"),
                              (3600, "agy: already registered"), (-1, "agy: already registered")):
            before = self.write_agy({"mcpServers": {"orchmcp": {
                "command": str(self.link), "args": ["mcp"], "timeoutSeconds": timeout}}})
            code, out = self.run_setup()
            self.assertEqual((code, self.agy_path.read_text()), (0, before), timeout)
            self.assertIn(want, out, timeout)
            if 0 < timeout < 1860:
                self.assertIn("may take 1500 s", out)
                self.assertIn(str(self.agy_path), out)
        before = self.write_agy({"mcpServers": {"orchmcp": {"command": "/opt/other", "args": ["mcp"]}}})
        code, out = self.run_setup()
        self.assertEqual((code, self.agy_path.read_text()), (0, before))
        self.assertIn(f"agy: has another orchmcp server, left as it is (see {self.agy_path})", out)

    def test_agy_invalid_json_and_wrong_shapes_leave_file_alone(self):
        self.tool("agy")
        for text in ("{not json", '["mcpServers"]', '{"mcpServers": []}',
                     '{"mcpServers": {"orchmcp": "not an object"}}'):
            self.agy_path.parent.mkdir(parents=True, exist_ok=True)
            self.agy_path.write_text(text)
            code, out = self.run_setup()
            self.assertEqual((code, self.agy_path.read_text()), (0, text))
            self.assertIn(f"agy: could not edit {self.agy_path}:", out)
            self.assertIn("Add this to it:", out)
            self.assertIn(f'"command": "{self.link}"', out)
            self.assertIn('"timeoutSeconds": 1860', out)

    def test_agy_null_orchmcp_entry_is_not_an_object(self):
        self.tool("agy")
        before = '{"mcpServers": {"orchmcp": null}}'
        self.agy_path.parent.mkdir(parents=True, exist_ok=True)
        self.agy_path.write_text(before)
        code, out = self.run_setup()
        self.assertEqual((code, self.agy_path.read_text()), (0, before))
        self.assertIn(f"agy: could not edit {self.agy_path}:", out)
        self.assertIn("Add this to it:", out)

    def test_agy_our_command_but_other_args_is_another_server(self):
        self.tool("agy")
        for entry in ({"command": str(self.link), "args": ["other"]},
                      {"command": str(self.link), "args": ["mcp", "extra"]},
                      {"command": str(self.link)}):
            before = self.write_agy({"mcpServers": {"orchmcp": entry}})
            code, out = self.run_setup()
            self.assertEqual((code, self.agy_path.read_text()), (0, before), entry)
            self.assertIn(f"agy: has another orchmcp server, left as it is (see {self.agy_path})", out)
            self.assertNotIn("added timeoutSeconds", out)

    def test_agy_duplicate_keys_leave_file_alone(self):
        self.tool("agy")
        for text in ('{"mcpServers": {}, "mcpServers": {}}',
                     '{"mcpServers": {"orchmcp": {"command": "x"}, "orchmcp": {"command": "y"}}}'):
            self.agy_path.parent.mkdir(parents=True, exist_ok=True)
            self.agy_path.write_text(text)
            code, out = self.run_setup()
            self.assertEqual((code, self.agy_path.read_text()), (0, text))
            self.assertIn(f"agy: could not edit {self.agy_path}:", out)
            self.assertIn("Add this to it:", out)

    def test_agy_non_finite_numbers_leave_file_alone(self):
        self.tool("agy")
        for text in ('{"mcpServers": {}, "big": 1e400}',
                     '{"mcpServers": {"orchmcp": {"command": "x", "args": ["mcp"], "timeoutSeconds": 1e400}}}',
                     '{"big": NaN}', '{"big": Infinity}', '{"big": -Infinity}'):
            self.agy_path.parent.mkdir(parents=True, exist_ok=True)
            self.agy_path.write_text(text)
            code, out = self.run_setup()
            self.assertEqual((code, self.agy_path.read_text()), (0, text))
            self.assertIn(f"agy: could not edit {self.agy_path}:", out)
            self.assertIn("Add this to it:", out)
        with self.assertRaises(ValueError):
            setup._dump_agy({"big": float("inf")})

    def test_agy_deeply_nested_json_does_not_raise(self):
        self.tool("agy")
        text = "[" * 3000 + "]" * 3000
        self.agy_path.parent.mkdir(parents=True, exist_ok=True)
        self.agy_path.write_text(text)
        code, out = self.run_setup()
        self.assertEqual((code, self.agy_path.read_text()), (0, text))
        self.assertIn(f"agy: could not edit {self.agy_path}:", out)

    def test_agy_symlink_loop_does_not_raise(self):
        self.tool("agy")
        self.agy_path.parent.mkdir(parents=True, exist_ok=True)
        self.agy_path.symlink_to(self.agy_path)
        code, out = self.run_setup()
        self.assertEqual(code, 0)
        self.assertIn(f"agy: could not edit {self.agy_path}:", out)
        self.assertIn("Add this to it:", out)
        self.assertTrue(self.agy_path.is_symlink())

    def test_write_refuses_a_file_changed_since_it_was_read(self):
        path = self.home / "config.toml"
        path.write_text('model = "x"\n')
        setup._write(path, 'model = "y"\n', old='model = "x"\n')
        self.assertEqual(path.read_text(), 'model = "y"\n')
        path.write_text('model = "changed"\n')
        with self.assertRaisesRegex(ValueError, "changed at the same moment"):
            setup._write(path, 'model = "z"\n', old='model = "y"\n')
        self.assertEqual(path.read_text(), 'model = "changed"\n')
        self.assertEqual(list(self.home.glob("*.orchmcp-*")), [])  # the temporary file is gone

    def test_finite_float_refuses_numbers_a_rewrite_would_change(self):
        for text in ("1e-400", "9007199254740993.0", "1e400"):
            with self.assertRaises(ValueError):
                setup._finite_float(text)
        self.assertEqual([setup._finite_float(t) for t in ("0.1", "1.50", "1e3")], [0.1, 1.5, 1000.0])

    def test_finite_float_rejects_a_huge_exponent(self):
        with self.assertRaises(ValueError):
            setup._finite_float("1e9999999999999999999")

    def test_an_older_codex_entry_gets_the_ssh_variable(self):
        self.tool("codex")
        self.codex.parent.mkdir()
        old = setup.codex_section(self.link).replace(', "SSH_AUTH_SOCK"', "")
        self.codex.write_text('model = "x"\n\n' + old)
        self.assertIn("added SSH_AUTH_SOCK", self.run_setup()[1])
        self.assertEqual(self.codex.read_text(), 'model = "x"\n\n' + setup.codex_section(self.link))
        self.codex.write_text(old.replace('env_vars = [', 'env_vars = ["MINE", '))  # edited by hand: only say it
        self.assertIn("lack SSH_AUTH_SOCK", self.run_setup()[1])

    def test_missing_agents_are_skipped(self):
        code, out = self.run_setup()
        self.assertEqual(code, 0)
        for s in ("Claude Code not found", "Codex not found", "agy not found", "none found"):
            self.assertIn(s, out)
        self.assertNotIn("default", out)
        self.assertFalse(self.codex.exists())
        self.assertFalse(self.agy_path.exists())

    def test_a_default_that_is_missing_is_named(self):
        cfg = load_config(self.codex)  # no such file: the defaults
        cfg["worker"]["agent"] = "pi"
        with mock.patch.object(setup, "load_config", lambda: cfg):
            self.assertIn("pi is not on your PATH; it is your default", self.run_setup()[1])

    def test_link_moves_from_an_older_install_but_never_replaces_a_strangers_file(self):
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(self.home / "old/bin/orchmcp")  # dangling: herdr removed the old install
        code, out = self.run_setup()
        self.assertEqual((code, self.link.resolve()), (0, setup.LAUNCHER))
        self.assertIn("was ", out)
        self.link.unlink()
        self.link.write_text("mine")
        code, out = self.run_setup()
        self.assertEqual((code, self.link.read_text()), (1, "mine"))

    def test_existing_registrations_are_left_alone(self):
        self.tool("claude", "echo 'Command: /opt/other'")
        self.tool("codex")
        self.codex.parent.mkdir()
        for text, want in (('[mcp_servers.orchmcp]\ncommand = "x"\n', "lack HERDR_PANE_ID"),
                           ("not = [toml", "could not edit"), ("mcp_servers = {}\n", "could not edit")):
            self.codex.write_text(text)
            code, out = self.run_setup()
            self.assertEqual((code, self.codex.read_text()), (0, text))
            self.assertIn(want, out)
            self.assertIn("another orchmcp server", out)


class Wake(Base):
    def finish(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, final="ok")
        self.m.tick()
        return jid

    def prompts(self):
        return [c for c in self.h.calls if c[0] == "prompt"]

    def test_shared_agy_wakes_the_session_pane_even_with_another_cwd_match(self):
        self.parent.agent, self.parent.pane, self.parent.workspace = "agy", None, None
        jid = self.finish()
        self.assertIsNone(self.parent.pane)
        self.assertEqual(self.prompts(), [])

        cwd_pane = self.h._pane("w1:t1")
        session_pane = self.h._pane("w1:t1")
        self.h.agent_state[cwd_pane] = {"pane_id": cwd_pane, "workspace_id": "w1", "agent": "agy",
                                        "agent_status": "idle", "cwd": str(self.cwd)}
        self.h.agent_state[session_pane] = {"pane_id": session_pane, "workspace_id": "w2", "agent": "agy",
                                            "agent_status": "idle", "agent_session": self.parent.session_id,
                                            "cwd": str(self.dir)}
        self.h.screen = AGY_IDLE
        self.m.tick()
        self.assertEqual((self.parent.pane, self.parent.workspace), (session_pane, "w2"))
        self.assertEqual(self.prompts(), [])
        self.clock.t += 5
        self.m.tick()
        self.clock.t += 5
        self.m.tick()
        self.assertEqual([call[1] for call in self.prompts()], [session_pane])
        self.assertIn(f"{jid} done", self.prompts()[0][2])

    def test_shared_agy_resolves_pane_by_cwd_or_foreground_cwd(self):
        self.parent.agent = "agy"
        alias = self.dir / "repo-alias"
        alias.symlink_to(self.cwd, target_is_directory=True)
        for field in ("cwd", "foreground_cwd"):
            with self.subTest(field=field):
                self.parent.pane, self.parent.workspace = None, None
                self.h.agent_state = {
                    "w1:p1": {"pane_id": "w1:p1", "agent": "claude", "cwd": str(self.cwd)},
                    "w1:p2": {"pane_id": "w1:p2", "agent": "agy", "cwd": str(self.dir)},
                    "w2:p1": {"pane_id": "w2:p1", "workspace_id": "w2", "agent": "agy",
                              "agent_session": "different-session", field: str(alias)},
                }
                self.assertTrue(self.m.resolve_agy_pane())
                self.assertEqual((self.parent.pane, self.parent.workspace), ("w2:p1", "w2"))

    def test_shared_agy_only_falls_back_to_an_unambiguous_agy_pane(self):
        self.parent.agent, self.parent.pane, self.parent.workspace = "agy", None, None
        for pane in ("w1:p2", "w1:p3"):
            self.h.agent_state[pane] = {"pane_id": pane, "workspace_id": "w1", "agent": "agy", "cwd": str(self.dir)}
        self.assertFalse(self.m.resolve_agy_pane())
        self.assertIsNone(self.parent.pane)
        del self.h.agent_state["w1:p2"]
        self.assertTrue(self.m.resolve_agy_pane())
        self.assertEqual((self.parent.pane, self.parent.workspace), ("w1:p3", "w1"))

    def test_wakes_idle_requester_once_after_delay(self):
        self.finish()
        self.m.tick()
        self.assertEqual(self.prompts(), [])
        self.clock.t += 5
        self.m.tick()
        self.assertEqual(len(self.prompts()), 1)
        self.assertIn("w1 done", self.prompts()[0][2])
        self.assertIn("orchmcp wait", self.prompts()[0][2])
        self.clock.t += 5
        self.m.tick()
        self.assertEqual(len(self.prompts()), 1)

    def test_waits_for_busy_requester(self):
        self.h.agent_state["w1:p1"]["agent_status"] = "working"
        self.finish()
        self.clock.t += 5
        self.m.tick()
        self.m.tick()
        self.assertEqual(self.prompts(), [])
        self.h.agent_state["w1:p1"]["agent_status"] = "done"
        self.m.tick()
        self.assertEqual(len(self.prompts()), 1)

    def test_no_wake_while_agy_sits_on_a_prompt(self):
        self.m.parent.agent = "agy"
        self.finish()
        self.h.screen = "Allow calling this tool?\n> 1. Yes, allow tool call\n  2. No, deny tool call\n\n  ↑/↓ Navigate · tab Amend\n"
        self.clock.t += 5
        self.m.tick()
        self.m.tick()
        self.assertEqual(self.prompts(), [])  # typing there would answer the prompt
        with mock.patch.object(self.h, "read", side_effect=OSError("gone")):
            self.m.tick()  # a screen we cannot read: try later
        self.assertEqual(self.prompts(), [])
        self.h.screen = AGY_IDLE
        self.m.tick()
        self.assertEqual(len(self.prompts()), 1)

    def test_no_wake_until_agy_input_line_is_shown(self):
        self.m.parent.agent = "agy"
        self.finish()
        self.h.screen = AGY_MENU
        self.clock.t += 5
        self.m.tick()
        self.m.tick()
        self.assertEqual(self.prompts(), [])  # a menu is not positive evidence
        self.h.screen = ""
        self.m.tick()
        self.assertEqual(self.prompts(), [])  # neither is an empty screen
        self.h.screen = AGY_IDLE
        self.m.tick()
        self.assertEqual(len(self.prompts()), 1)

    def test_no_wake_when_agy_screen_cannot_be_read_for_ready(self):
        self.m.parent.agent = "agy"
        self.finish()
        self.clock.t += 5
        with mock.patch.object(self.h, "read", side_effect=HerdrError("gone", "gone")):
            self.m.tick()
            self.m.tick()
        self.assertEqual(self.prompts(), [])

    def test_the_wake_still_goes_to_other_agents(self):
        self.finish()
        self.h.screen = "Allow calling this tool?\n> 1. Yes\n\n  ↑/↓ Navigate · tab Amend\n"  # not agy: no menu to answer
        self.clock.t += 5
        self.m.tick()
        self.assertEqual(len(self.prompts()), 1)

    def test_no_wake_while_collected(self):
        self.finish()
        self.m.wait(timeout_s=0)
        self.clock.t += 5
        self.m.tick()
        self.m.tick()
        self.assertEqual(self.prompts(), [])

    def _wait_in_background(self, handles):
        """A `wait` that stays open, as Claude Code leaves one running once it moved it to the background."""
        stop = threading.Event()
        def run():
            try:
                self.m.wait(handles, timeout_s=600, cancelled=stop)
            except WaitCancelled:
                pass
        t = threading.Thread(target=run)
        t.start()
        def end():
            stop.set()
            with self.m.lock:
                self.m.changed.notify_all()
            t.join(5)
        self.addCleanup(end)
        self.assertTrue(dsh.wait_for(lambda: self.m.waiters, 5, 0.01))
        return end

    def test_a_wait_for_one_job_does_not_silence_the_others(self):
        other, _ = self.run_job()
        self._wait_in_background([other])
        jid = self.finish()
        self.clock.t += 5
        self.m.tick()
        self.assertEqual(len(self.prompts()), 1)
        self.assertIn(f"{jid} done", self.prompts()[0][2])
        self.assertNotIn(f"{other} ", self.prompts()[0][2])

    def test_no_wake_for_a_job_an_open_wait_will_report(self):
        slow, _ = self.run_job()
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        with self.m.lock:
            self.m._awaited.append({slow, jid})  # e.g. all=true: it holds the finished one back too
        self.a.log[sid] += turn(1, final="ok")
        self.m.tick()
        self.clock.t += 5
        self.m.tick()
        self.m.tick()
        self.assertEqual(self.prompts(), [])

    def test_a_closed_wait_leaves_the_twin_open(self):
        jid, _ = self.run_job()
        end = self._wait_in_background([jid])
        with self.m.lock:
            self.m._awaited.append({jid})
        end()
        self.assertEqual((self.m.waiters, self.m._awaited), (0, [{jid}]))

    def test_unknown_requester_gets_notification(self):
        self.h.agent_state.pop("w1:p1")
        self.finish()
        self.clock.t += 5
        self.m.tick()
        self.m.tick()
        self.assertIn(("notify", "orchmcp"), self.h.calls)


class DshLog(unittest.TestCase):
    def test_turns(self):
        ev = turn(1, prompt="p", final="first") + turn(2, final=None, ended=False, question=QUESTION)
        ev.insert(2, {"type": "tool/call", "data": {"turn": 1, "callId": "x", "name": "apply_patch", "arguments": json.dumps(
            {"input": "*** Begin Patch\n*** Add File: a.py\n+x\n*** Update File: b.py\n*** Move to: c.py\n*** End Patch"})}})
        ts = dsh.turns(ev)
        self.assertEqual((ts[1].prompt, ts[1].final, ts[1].ended), ("p", "first", True))
        self.assertEqual(ts[1].files, ["a.py", "b.py", "c.py"])
        self.assertEqual(ts[2].question["call"], "q2")
        ts = dsh.turns(ev + [result("q2", {"answers": []})])
        self.assertIsNone(ts[2].question)

    def test_tokens_from_messages_and_turn_end_stay_in_their_turn(self):
        first = turn(1, final="First", usage={"input_tokens": 100, "cache_read_input_tokens": 10, "output_tokens": 7})
        first[-1]["usage"] = {"inputTokens": 20, "cachedInputTokens": 3, "outputTokens": 5}
        second = turn(2, final="Second")
        second[-2]["data"]["usage"] = {"input_tokens": 50, "cached_tokens": 4, "output_tokens": 6}
        parsed = dsh.turns(first + second + turn(3, final="No usage"))
        counts = [(t.input_tokens, t.cached_tokens, t.output_tokens, t.total_tokens) for t in parsed.values()]
        self.assertEqual(counts, [(120, 13, 12, 132), (50, 4, 6, 56), (0, 0, 0, 0)])

    def test_answer_keys(self):
        q = QUESTION[0]
        self.assertEqual(dsh.answer_keys([q], ["yes"]), [[("keys", "enter")]])
        self.assertEqual(dsh.answer_keys([q], ["2"]), [[("keys", "down"), ("keys", "enter")]])
        self.assertEqual(dsh.answer_keys([q], ["only on Fridays"]),
                         [[("keys", "down"), ("keys", "down"), ("text", "only on Fridays"), ("keys", "enter")]])
        multi = dict(q, multi_select=True)
        self.assertEqual(dsh.answer_keys([multi], ["Yes"])[0][-2:], [("text", "Yes"), ("keys", "enter")])
        self.assertEqual(dsh.answer_keys([multi], ["yes, 2"])[0][-2:], [("text", "Yes, No"), ("keys", "enter")])
        self.assertEqual(dsh.answer_keys([multi], ["1, or ask"])[0][-2:], [("text", "1, or ask"), ("keys", "enter")])

    def test_options_spelled_out(self):
        options = ["Python", "Rust", "C, or C++"]
        for text, want in (("python, 2, Rust", "Python, Rust"), ("c, or c++", "C, or C++"), ("3", "C, or C++"),
                           ("Python, maybe Go", "Python, maybe Go"), ("4", "4"), ("", "")):
            self.assertEqual(dsh.spelled_out(text, options), want)

    def test_inject_wire_format(self):
        import socket
        import threading
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.sock")
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(path)
            srv.listen(1)
            got = []

            def accept():
                c, _ = srv.accept()
                buf = b""
                while chunk := c.recv(4096):
                    buf += chunk
                c.close()
                got.extend(buf.decode().splitlines())

            t = threading.Thread(target=accept)
            t.start()
            dsh.inject(path, "line one\nline two")
            t.join(2)
            srv.close()
        self.assertEqual([json.loads(l) for l in got], [
            {"type": "prompt.append", "text": "line one\nline two"},
            {"type": "command.execute", "command": "prompt.submit"}])


class Conversation(unittest.TestCase):
    def test_digest_keeps_messages_whole(self):
        with tempfile.TemporaryDirectory() as d:
            projects = Path(d)
            log = projects / "repo" / "with-code.jsonl"
            log.parent.mkdir()
            rows = [
                {"type": "user", "message": {"content":
                    "Use `greet`.\n\n```python\n" + "print('example')\n" * 70 + "```\n\nKeep the function name."}},
                {"type": "assistant", "message": {"content":
                    "I drafted it.\n````markdown\n```text\nnested example\n```\n````\nThe names look good."}},
            ]
            log.write_text("\n".join(json.dumps(row) for row in rows))
            with mock.patch.object(context, "CLAUDE_PROJECTS", projects):
                digest = context.conversation_digest("with-code", 4000)
        self.assertEqual(digest, "\n\n".join(f"{who}: {row['message']['content']}" for who, row in zip(("User", "Assistant"), rows)))

    def test_agy_workspace_metadata_takes_precedence_over_tool_directory(self):
        with tempfile.TemporaryDirectory() as d:
            brain = Path(d) / "brain"
            tools_cwd, workspace = Path(d) / "tools", Path(d) / "repo"
            tools_cwd.mkdir()
            workspace.mkdir()
            tools_row = {"type": "PLANNER_RESPONSE", "tool_calls": [{"name": "run_command", "args": {"Cwd": str(tools_cwd)}}]}
            meta_row = {"type": "USER_INPUT", "content": f"<USER_REQUEST>Task</USER_REQUEST>\n"
                        f"<ADDITIONAL_METADATA>\nWorkspace: `{workspace}`\n</ADDITIONAL_METADATA>"}
            with mock.patch.object(context, "AGY_BRAIN", brain):
                write_agy_transcript(brain, "root", tools_row)
                self.assertEqual(context.agy_workspace_cwd("root"), str(tools_cwd))
                write_agy_transcript(brain, "root", tools_row, meta_row)
                self.assertEqual(context.agy_workspace_cwd("root"), str(workspace))
                self.assertIsNone(context.agy_workspace_cwd("unknown-root"))

    def test_digest_keeps_words_not_tools(self):
        with tempfile.TemporaryDirectory() as d:
            proj = Path(d) / "-home-x"
            proj.mkdir()
            rows = [
                {"type": "user", "message": {"content": "Let's refactor the parser."}},
                {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "secret"},
                                                               {"type": "text", "text": "Plan: split lexer."},
                                                               {"type": "tool_use", "name": "Bash"}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "content": "huge output"}]}},
                {"type": "user", "message": {"content": "<system-reminder>noise</system-reminder>"}},
                {"type": "user", "isMeta": True, "message": {"content": "meta"}},
                {"type": "user", "message": {"content": "Keep the public API."}},
            ]
            (proj / "abc.jsonl").write_text("\n".join(json.dumps(r) for r in rows))
            old = context.CLAUDE_PROJECTS
            context.CLAUDE_PROJECTS = Path(d)
            try:
                out = context.conversation_digest("abc", 1000)
                short = context.conversation_digest("abc", 30)
            finally:
                context.CLAUDE_PROJECTS = old
        self.assertEqual(out, "User: Let's refactor the parser.\n\nAssistant: Plan: split lexer.\n\nUser: Keep the public API.")
        self.assertEqual(short, "[2 earlier messages left out]\n\nUser: Keep the public API.")

    def test_digest_reads_codex_rollout(self):
        sid = "01a28cd2-f051-7b32-8457-cd90c24da5ad"
        with tempfile.TemporaryDirectory() as d:
            proj = Path(d) / "2026" / "12" / "19"
            proj.mkdir(parents=True)

            def done(thread, item):
                return {"type": "event_msg",
                        "payload": {"type": "item_completed", "thread_id": thread, "item": item}}

            rows = [
                # response_item lines repeat the same messages and add system instructions
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                                                      "content": [{"type": "input_text", "text": "duplicate"}]}},
                done("other-thread", {"type": "UserMessage", "content": [{"type": "text", "text": "another session"}]}),
                done(sid, {"type": "McpToolCall", "content": [{"type": "text", "text": "tool noise"}]}),
                done(sid, {"type": "UserMessage", "content": [{"type": "text", "text": "Call the probe ping tool once."}]}),
                "not json at all",
                "null",
                {"type": "event_msg", "payload": {"type": "item_completed", "thread_id": sid,
                                                  "item": "not a dict"}},
                # assistant content blocks use a capital-T "Text" here
                done(sid, {"type": "AgentMessage", "content": [{"type": "Text", "text": "I’ll send one probe ping."}]}),
                done(sid, {"type": "AgentMessage", "content": [{"type": "Text", "text": "PROBE DONE"}]}),
            ]
            lines = [r if isinstance(r, str) else json.dumps(r) for r in rows]
            (proj / f"rollout-2026-12-19T14-42-44-{sid}.jsonl").write_text("\n".join(lines))
            old_c, old_x = context.CLAUDE_PROJECTS, context.CODEX_SESSIONS
            context.CLAUDE_PROJECTS = Path(d) / "no-claude-here"
            context.CODEX_SESSIONS = Path(d)
            try:
                out = context.conversation_digest(sid, 4000)
                bad = context.conversation_digest("../*", 4000)
            finally:
                context.CLAUDE_PROJECTS, context.CODEX_SESSIONS = old_c, old_x
        self.assertEqual(out, "User: Call the probe ping tool once.\n\nAssistant: I’ll send one probe ping.\n\nAssistant: PROBE DONE")
        self.assertEqual(bad, "")

    def test_digest_reads_agy_transcript(self):
        sid = "agy-session-1"
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / sid / ".system_generated" / "logs" / "transcript_full.jsonl"
            path.parent.mkdir(parents=True)
            rows = [
                {"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE",
                 "content": "<USER_REQUEST>\nCall the nap tool once.\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nThe current local time is: noon.\n</ADDITIONAL_METADATA>"},
                # planner rows with only tool calls, and GENERIC tool results, carry no spoken text
                {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "tool_calls": [{"name": "read_file"}]},
                {"step_index": 2, "source": "MODEL", "type": "GENERIC", "content": "tool output"},
                # only USER_EXPLICIT input is the user's
                {"step_index": 3, "source": "MODEL", "type": "USER_INPUT", "content": "<USER_REQUEST>\nNot the user.\n</USER_REQUEST>"},
                {"step_index": 4, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "It returned: slept 1s fine."},
                "not json at all",
                "null",
                {"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": ""},
                {"step_index": 6, "source": "MODEL", "type": "SYSTEM_MESSAGE", "content": "system noise"},
                {"step_index": 7, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>\nNow call it again.\n</USER_REQUEST>"},
            ]
            path.write_text("\n".join(json.dumps(r) for r in rows))
            old_c, old_x, old_a = context.CLAUDE_PROJECTS, context.CODEX_SESSIONS, context.AGY_BRAIN
            context.CLAUDE_PROJECTS = Path(d) / "no-claude-here"
            context.CODEX_SESSIONS = Path(d) / "no-codex-here"
            context.AGY_BRAIN = Path(d)
            try:
                out = context.conversation_digest(sid, 4000)
            finally:
                context.CLAUDE_PROJECTS, context.CODEX_SESSIONS, context.AGY_BRAIN = old_c, old_x, old_a
        self.assertEqual(out, "User: Call the nap tool once.\n\nAssistant: It returned: slept 1s fine.\n\nUser: Now call it again.")


class BriefContext(Base):
    def test_truncated_diff_starts_with_stat_and_keeps_untracked_files(self):
        cwd = str(self.cwd)
        context.git(cwd, "init", "-q")
        context.git(cwd, "add", "greet.py")
        ref = context.git(cwd, "write-tree").strip()
        with (self.cwd / "greet.py").open("a") as f:
            f.write("    # A long line for the diff\n" * 25)
        (self.cwd / "extra.py").touch()
        stat = context.git(cwd, "diff", "--stat", ref).strip()
        patch = context.git(cwd, "diff", ref)
        self.assertIn("greet.py", stat)
        limit = 100
        short = context.diff(cwd, ref, limit)
        self.assertTrue(short.startswith(f"{stat}\n\n{patch[:limit]}\n"))
        self.assertIn(f"diff cut at {limit} chars", short)
        self.assertTrue(short.endswith("Untracked files: extra.py"))
        self.assertEqual(context.diff(cwd, ref), patch + "\nUntracked files: extra.py")  # no limit by default
        self.assertEqual(context.diff(cwd, ref, len(patch)), patch + "\nUntracked files: extra.py")

    def test_describe_files_resolves_range_and_single_line_references(self):
        (self.cwd / "greet.py:2-3").write_text("Actual file\nwith a colon\nin its name.\n")
        files = ["greet.py:1-2", "greet.py:2", "missing.py:1-2", "greet.py:2-3"]
        self.assertEqual(context.describe_files(str(self.cwd), files), [
            "- greet.py:1-2 (2 lines)", "- greet.py:2 (2 lines)", "- missing.py:1-2 (not found)",
            "- greet.py:2-3 (3 lines)",
        ])


class Protocol(Base):
    def test_initialize_and_tools(self):
        out = io.StringIO()
        s = mcp.Server(self.m, out=out)
        s.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        s.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        s.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        s.handle({"jsonrpc": "2.0", "id": 3, "method": "nope"})
        msgs = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(msgs[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual([t["name"] for t in msgs[1]["result"]["tools"]],
                         ["delegate", "wait", "reply", "answer_prompt", "status", "result", "cancel", "close"])
        self.assertEqual(msgs[2]["error"]["code"], -32601)

    def test_tool_call_round_trip(self):
        out = io.StringIO()
        s = mcp.Server(self.m, out=out)
        s._call(7, {"name": "delegate", "arguments": {"task": "Fix greet", "wait": False}})
        s._call(8, {"name": "reply", "arguments": {"handle": "w9", "text": "x"}})
        msgs = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertIn("w1 starting", msgs[0]["result"]["content"][0]["text"])
        self.assertTrue(msgs[1]["result"]["isError"])
        self.assertIn("unknown job", msgs[1]["result"]["content"][0]["text"])

    def test_payload_stays_under_3200_bytes(self):
        size = len(mcp.INSTRUCTIONS) + len(json.dumps(mcp.tools(self.m)))
        self.assertLess(size, 3200)

    def test_receipts_say_what_to_do_next(self):
        last = mcp.call_tool(self.m, "delegate", {"task": "Fix greet", "wait": False}).splitlines()[-1]
        self.assertTrue(last.startswith("next: go on with your own work. With none left, end your turn"), last)
        open_ = mcp.call_tool(self.m, "wait", {"timeout_s": 0})
        self.assertIn("still open: w1 starting", open_)
        self.assertIn("\nnext: go on", open_)
        self.cfg["wake"]["enabled"] = False  # nothing would wake it
        self.assertIn("With none left, wait", mcp.call_tool(self.m, "wait", {"timeout_s": 0}))

    def test_a_review_comes_back_in_one_call_and_is_not_repeated(self):
        def finish(_timeout):
            pane = self.m.jobs["w1"]["pane"]
            sid = self.a.boot(pane)
            self.m.tick()
            self.a.log[sid] += turn(1, final="a.py:3 - breaks on 0 -> guard\nVERDICT: changes needed")
            self.h.agent_state[pane]["agent_status"] = "idle"
            self.m.tick()

        with mock.patch.object(self.m.changed, "wait", side_effect=finish):
            text = mcp.call_tool(self.m, "delegate", {"task": "Review", "role": "reviewer"})
        self.assertIn("a.py:3 - breaks on 0", text)
        self.assertIn("No second review", text)
        self.assertEqual(self.m.jobs["w1"]["status"], "closed")
        self.assertIn("the only review", self.cfg["roles"]["reviewer"]["instructions"])

    def test_delegate_waits_long_unless_told_otherwise(self):
        with mock.patch.object(self.m, "wait", return_value={"ready": [], "pending": [{"id": "w1", "status": "working"}]}) as wait:
            text = mcp.call_tool(self.m, "delegate", {"task": "x"})
            self.assertEqual((wait.call_args.kwargs["timeout_s"], wait.call_args.kwargs["close"]), (1500, True))
            self.assertIn("still open: w1 working\nnext: go on", text)
            mcp.call_tool(self.m, "delegate", {"task": "x", "auto_close": False, "timeout_s": 5})
            self.assertEqual((wait.call_args.kwargs["timeout_s"], wait.call_args.kwargs["close"]), (5, False))

    def test_delegate_wait_and_auto_close_return_the_result_in_one_call(self):
        out = io.StringIO()
        server = mcp.Server(self.m, out=out)

        def finish_waiting_job(_timeout):
            job = self.m.jobs["w1"]
            self.assertEqual(job["status"], "starting")
            sid = self.a.boot(job["pane"])
            self.m.tick()
            self.a.log[sid] += turn(1, final="Updated greet and verified it.")
            self.h.agent_state[job["pane"]]["agent_status"] = "idle"
            self.m.tick()

        with mock.patch.object(self.m.changed, "wait", side_effect=finish_waiting_job) as wait:
            server._call(7, {"name": "delegate", "arguments": {"task": "Fix greet", "wait": True, "auto_close": True}})
        wait.assert_called_once()
        message = json.loads(out.getvalue())
        self.assertEqual(message["id"], 7)
        self.assertFalse(message["result"]["isError"])
        self.assertIn("w1 done", message["result"]["content"][0]["text"])
        self.assertIn("Updated greet and verified it.", message["result"]["content"][0]["text"])
        job = self.m.jobs["w1"]
        self.assertEqual((job["status"], job["ended_as"]), ("closed", "done"))
        self.assertIsNone(self.h.pane(job["pane"]))
        self.assertIn(("close", job["pane"]), self.h.calls)
        self.assertEqual(self.m.result("w1")["final"], "Updated greet and verified it.")

    def test_wait_is_capped_below_claude_codes_idle_limit(self):
        with mock.patch.object(self.m, "wait", return_value={"ready": [], "pending": []}) as wait:
            mcp.call_tool(self.m, "wait", {"timeout_s": 3000})
            mcp.call_tool(self.m, "delegate", {"task": "Fix greet", "wait": True, "timeout_s": 3000})
        self.assertEqual(wait.call_args_list[0].args[2], 1500)
        self.assertEqual(wait.call_args_list[1].kwargs["timeout_s"], 1500)

    def _until(self, ok):
        self.assertTrue(dsh.wait_for(ok, 5, 0.01))

    def test_waiting_calls_report_progress_only_when_asked(self):
        jid, pane = self.run_job()
        for meta in ({"progressToken": 0}, {}):  # 0 is a valid token
            out, release = io.StringIO(), threading.Event()
            s = mcp.Server(self.m, out=out)
            with mock.patch.object(mcp, "PROGRESS_S", 0.02), \
                    mock.patch.object(self.m, "wait", side_effect=lambda *a, **k: release.wait(0.3) or {"ready": [], "pending": []}):
                s._call(7, {"name": "wait", "arguments": {}, "_meta": meta})
            msgs = [json.loads(l) for l in out.getvalue().splitlines()]
            self.assertEqual(msgs[-1]["id"], 7)  # nothing after the answer
            ticks = msgs[:-1]
            if not meta:
                self.assertEqual(ticks, [])
                continue
            self.assertGreater(len(ticks), 1)
            self.assertEqual({(t["method"], t["params"]["progressToken"]) for t in ticks}, {("notifications/progress", 0)})
            values = [t["params"]["progress"] for t in ticks]
            self.assertEqual(values, sorted(set(values)))  # must increase

    def test_cancelled_wait_leaves_the_report_for_the_next_one(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        out = io.StringIO()
        s = mcp.Server(self.m, out=out)
        s.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call",
                  "params": {"name": "wait", "arguments": {"handles": [jid], "close": True}}})
        self._until(lambda: self.m.waiters == 1)
        with self.m.lock:  # it finishes just as the client gives up
            s.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}})
            self.a.log[sid] += turn(1, final="Changed greet.")
            self.m.tick()
        self._until(lambda: not s._calls)
        self.assertEqual((out.getvalue(), self.m.waiters), ("", 0))
        self.assertFalse(self.m.jobs[jid]["delivered"])
        self.assertIsNotNone(self.h.pane(pane))
        self.assertEqual(self.m.wait([jid], timeout_s=0)["ready"][0]["final"], "Changed greet.")

    def test_cancelling_an_unknown_call_is_ignored(self):
        out = io.StringIO()
        s = mcp.Server(self.m, out=out)
        for rid in (99, None, []):
            s.handle({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": rid}})
        self.assertEqual(out.getvalue(), "")

    def test_codex_initialize_sets_agent_and_thread_id(self):
        out = io.StringIO()
        s = mcp.Server(self.m, out=out)
        state_path = self.m.state_path
        s.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "codex-mcp-client"}}})
        self.assertEqual(self.m.parent.agent, "Codex")
        s._call(2, {"name": "status", "_meta": {"threadId": "th-42"}})
        self.assertEqual(self.m.parent.session_id, "th-42")
        self.assertEqual(self.m.state_path, state_path)  # computed once at construction
        s._call(3, {"name": "status"})  # no _meta: session_id stays
        self.assertEqual(self.m.parent.session_id, "th-42")
        s._call(4, {"name": "status", "_meta": {"threadId": 7}})  # non-string: ignored
        self.assertEqual(self.m.parent.session_id, "th-42")

    def test_agy_initialize_sets_agent_and_meta_ids(self):
        out = io.StringIO()
        s = mcp.Server(self.m, out=out)
        state_path = self.m.state_path
        root = "antigravity.google/root_conversation_id"
        conv = "antigravity.google/conversation_id"
        # the parent starts as Claude Code: agy's _meta is ignored until initialize names agy
        s._call(1, {"name": "status", "_meta": {root: "root-1"}})
        self.assertEqual(self.m.parent.session_id, "sess-1")
        s.handle({"jsonrpc": "2.0", "id": 2, "method": "initialize",
                  "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "antigravity-client"}}})
        self.assertEqual(self.m.parent.agent, "agy")
        s._call(3, {"name": "status", "_meta": {root: "root-1", conv: "sub-1"}})  # root wins over the subagent's
        self.assertEqual(self.m.parent.session_id, "root-1")
        self.assertEqual(self.m.state_path, state_path)  # computed once at construction
        s._call(4, {"name": "status", "_meta": {conv: "sub-2"}})  # only the subagent id
        self.assertEqual(self.m.parent.session_id, "sub-2")
        s._call(5, {"name": "status"})  # no _meta: session_id stays
        self.assertEqual(self.m.parent.session_id, "sub-2")
        s._call(6, {"name": "status", "_meta": {root: 7}})  # non-string: ignored
        self.assertEqual(self.m.parent.session_id, "sub-2")
        s._call(7, {"name": "status", "_meta": {root: "", conv: "sub-3"}})  # empty root falls back
        self.assertEqual(self.m.parent.session_id, "sub-3")

    def test_shared_agy_routes_roots_to_distinct_managers_and_state_files(self):
        shared_parent = Parent(None, None, None, str(self.dir), "agent")
        primary = Manager(self.h, self.a, self.cfg, shared_parent, self.dir / "shared-state", clock=self.clock)
        out = io.StringIO()
        s = mcp.Server(primary, out=out)
        s.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "antigravity-client"}}})

        root = "antigravity.google/root_conversation_id"
        conv = "antigravity.google/conversation_id"
        brain = self.dir / "brain"
        other = self.dir / "other-repo"
        other.mkdir()
        workspaces = {"root-a": self.cwd, "root-b": other}
        panes = {sid: self.h._pane("w1:t1") for sid in workspaces}
        self.h.agent_state[panes["root-a"]] = {"pane_id": panes["root-a"], "workspace_id": "w1", "agent": "agy",
                                               "agent_session": "root-a"}
        self.h.agent_state[panes["root-b"]] = {"pane_id": panes["root-b"], "workspace_id": "w1", "agent": "agy",
                                               "cwd": str(other)}
        with mock.patch.object(context, "AGY_BRAIN", brain):
            for mid, (sid, cwd) in enumerate(workspaces.items(), start=2):
                write_agy_transcript(brain, sid, {"type": "USER_INPUT", "additional_metadata": {"cwd": str(cwd)}})
                s._call(mid, {"name": "delegate", "arguments": {"task": f"Task in {sid}", "wait": False},
                              "_meta": {root: sid, conv: "shared-child"}})
            for mid, sid in enumerate(workspaces, start=4):
                s._call(mid, {"name": "status", "_meta": {root: sid, conv: "another-child"}})

        replies = {r["id"]: r["result"] for r in map(json.loads, out.getvalue().splitlines())}
        for mid in (2, 3, 4, 5):
            self.assertFalse(replies[mid]["isError"], replies[mid])
        self.assertIn("Task in root-a", replies[4]["content"][0]["text"])
        self.assertNotIn("Task in root-b", replies[4]["content"][0]["text"])
        self.assertIn("Task in root-b", replies[5]["content"][0]["text"])
        self.assertNotIn("Task in root-a", replies[5]["content"][0]["text"])
        self.assertIsNot(s._agy_managers["root-a"], s._agy_managers["root-b"])
        self.assertIsNone(primary.parent.pane)
        self.assertEqual(primary.jobs, {})
        self.assertFalse(primary.state_path.exists())
        for sid, cwd in workspaces.items():
            with self.subTest(sid=sid):
                manager = s._agy_managers[sid]
                self.assertEqual(manager.state_path, primary.state_dir / "sessions" / f"{sid}.json")
                saved = json.loads(manager.state_path.read_text())
                parent = saved["parent"]
                self.assertEqual((parent["session_id"], parent["cwd"], parent["pane"]), (sid, str(cwd), panes[sid]))
                self.assertEqual(list(saved["jobs"]), ["w1"])
                job = saved["jobs"]["w1"]
                self.assertEqual((job["asker"], job["cwd"], job["task"]), (sid, str(cwd), f"Task in {sid}"))
                self.assertIn(f"cwd: {cwd}", Path(job["brief"]).read_text())

    def test_concurrent_calls_keep_their_own_asker(self):
        root = "antigravity.google/root_conversation_id"
        out = io.StringIO()
        s = mcp.Server(self.m, out=out)
        s.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "antigravity-client"}}})
        held, release = threading.Event(), threading.Event()
        orig_new = Manager._new
        def slow_new(self_, *a, **k):
            held.set()
            release.wait(5)
            return orig_new(self_, *a, **k)
        with mock.patch.object(Manager, "_new", slow_new):
            a = threading.Thread(target=s._call, args=(2, {"name": "delegate", "arguments": {"task": "Fix greet", "wait": False}, "_meta": {root: "sess-A"}}))
            a.start()
            self.assertTrue(held.wait(5))
            b = threading.Thread(target=s._call, args=(3, {"name": "status", "_meta": {root: "sess-B"}}))
            b.start()
            for _ in range(500):  # B overwrites the shared field before its call waits on the lock
                if self.m.parent.session_id == "sess-B":
                    break
                threading.Event().wait(0.01)
            else:
                self.fail("B's call did not reach the shared session id")
            release.set()
            a.join(5)
            b.join(5)
        self.assertFalse(a.is_alive() or b.is_alive())
        self.assertEqual(self.m.jobs["w1"]["asker"], "sess-A")
        self.assertEqual(self.m.parent.session_id, "sess-B")  # the shared field still tracks the last call

    def test_agy_inside_worker_lists_same_tools_and_instructions(self):
        def agy_server(inside_worker):
            out = io.StringIO()
            s = mcp.Server(self.m, out=out, inside_worker=inside_worker)
            s.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "antigravity-client"}}})
            s.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            return out, s

        outside_out, _ = agy_server(False)
        inside_out, inside = agy_server(True)
        outside = [json.loads(l) for l in outside_out.getvalue().splitlines()]
        inside_msgs = [json.loads(l) for l in inside_out.getvalue().splitlines()]
        self.assertEqual(inside_msgs[0]["result"]["instructions"], mcp.INSTRUCTIONS)
        self.assertEqual(inside_msgs[0]["result"]["instructions"], outside[0]["result"]["instructions"])
        self.assertEqual(inside_msgs[1]["result"]["tools"], outside[1]["result"]["tools"])
        self.assertEqual([t["name"] for t in inside_msgs[1]["result"]["tools"]],
                         ["delegate", "wait", "reply", "answer_prompt", "status", "result", "cancel", "close"])
        jobs = len(self.m.jobs)
        inside.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                       "params": {"name": "delegate", "arguments": {"task": "Fix greet", "wait": False}}})
        last = json.loads(inside.out.getvalue().splitlines()[-1])
        self.assertTrue(last["result"]["isError"])
        self.assertEqual(last["result"]["content"][0]["text"],
                         "orchmcp is off inside its own workers; do the work yourself")
        self.assertEqual(len(self.m.jobs), jobs)  # still refused: no job may be created

    def test_other_client_inside_worker_gets_no_tools(self):
        out = io.StringIO()
        s = mcp.Server(self.m, out=out, inside_worker=True)
        s.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "claude-code"}}})
        s.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        s.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                  "params": {"name": "delegate", "arguments": {"task": "Fix greet", "wait": False}}})
        msgs = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(msgs[0]["result"]["instructions"], "Not available inside an orchmcp worker.")
        self.assertEqual(msgs[1]["result"]["tools"], [])
        self.assertTrue(msgs[2]["result"]["isError"])
        self.assertEqual(self.m.jobs, {})

    def test_claude_initialize_ignores_meta_thread(self):
        out = io.StringIO()
        s = mcp.Server(self.m, out=out)
        s.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"protocolVersion": "2025-06-18", "clientInfo": {"name": "claude-code"}}})
        self.assertEqual(self.m.parent.agent, "Claude Code")
        s._call(2, {"name": "status", "_meta": {"threadId": "th-42"}})
        self.assertEqual(self.m.parent.session_id, "sess-1")
        s.handle({"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {}})  # no clientInfo
        self.assertEqual(self.m.parent.agent, "Claude Code")


class Manifest(unittest.TestCase):
    """herdr-plugin.toml: what `herdr plugin install` and the marketplace read."""

    def setUp(self):
        self.root = Path(__file__).resolve().parents[1]
        self.manifest = tomllib.loads((self.root / "herdr-plugin.toml").read_text())

    def test_required_fields_and_ids(self):
        for key in ("id", "name", "version", "min_herdr_version"):
            self.assertTrue(self.manifest.get(key), key)
        self.assertRegex(self.manifest["id"], r"\A[A-Za-z0-9.:_-]+\Z")
        for kind in ("actions", "panes"):
            ids = [e["id"] for e in self.manifest[kind]]
            self.assertEqual(len(ids), len(set(ids)), kind)
            for i in ids:
                self.assertNotIn(".", i)

    def test_version_is_the_one_orchmcp_reports(self):
        self.assertEqual(self.manifest["version"], __version__)

    def test_commands_start_the_launcher(self):
        for entry in self.manifest["build"] + self.manifest["panes"]:
            self.assertIn("bin/orchmcp", entry["command"])
        self.assertTrue(os.access(self.root / "bin/orchmcp", os.X_OK))


if __name__ == "__main__":
    unittest.main()
