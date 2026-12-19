"""orchmcp jobs, the dsh log parser and the MCP layer, against fake herdr and fake dsh sessions."""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchmcp import context, dsh, mcp  # noqa: E402
from orchmcp.config import load_config  # noqa: E402
from orchmcp.herdr import HerdrError  # noqa: E402
from orchmcp.jobs import JobError, Manager, Parent  # noqa: E402


class FakeHerdr:
    def __init__(self):
        self.panes = {"w1:p1": {"tab": "w1:t1"}}  # the requester
        self.agent_state = {"w1:p1": {"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle"}}
        self.n = 1
        self.tabs = 1
        self.calls = []
        self.screen = "worker screen"

    def _pane(self, tab):
        self.n += 1
        pid = f"w1:p{self.n}"
        self.panes[pid] = {"tab": tab}
        return pid

    def agents(self):
        return dict(self.agent_state)

    def pane(self, p):
        return self.panes.get(p)

    def pids(self, p):
        return {int(p.split("p")[-1]) * 100}

    def read(self, p, source="visible", lines=None):
        return self.screen

    def tab_create(self, ws, cwd, label, env=None):
        self.tabs += 1
        tab = f"w1:t{self.tabs}"
        self.calls.append(("tab", label))
        return tab, self._pane(tab)

    def split(self, p, direction, cwd, env=None):
        if p not in self.panes:
            raise HerdrError("pane_not_found", p)
        self.calls.append(("split", p, direction))
        return self._pane(self.panes[p]["tab"])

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


def turn(n, prompt="task", final=None, files=(), question=None, ended=True, reason="completed"):
    ev = [{"type": "turn/start", "data": {"turn": n}},
          {"type": "user/message", "data": {"content": [{"type": "text", "text": prompt}], "source": {"kind": "user"}}}]
    for f in files:
        ev.append({"type": "tool/call", "data": {"turn": n, "callId": f"c{f}", "name": "edit",
                                                  "arguments": json.dumps({"file_path": f})}})
    if question:
        ev.append({"type": "tool/call", "data": {"turn": n, "callId": f"q{n}", "name": "ask_user_question",
                                                  "arguments": json.dumps({"questions": question})}})
    if final:
        ev.append({"type": "assistant/message", "data": {"turn": n, "message": {
            "content": [{"type": "reasoning", "text": "hmm"}, {"type": "text", "text": final}],
            "source": {"kind": "model", "model": "qwen4-35b-a3b"}}}})
    if ended:
        ev.append({"type": "turn/end", "data": {"turn": n, "reason": {"kind": reason}}})
    return ev


def result(call_id, payload):
    return {"type": "tool/result", "data": {"message": {"toolCallId": call_id,
                                                       "content": [{"type": "text", "text": json.dumps(payload)}]}}}


QUESTION = [{"id": "q", "question": "Use an f-string?", "multi_select": False,
             "options": [{"label": "Yes", "description": "rewrite"}, {"label": "No", "description": "keep"}]}]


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
        self.parent = Parent(pane="w1:p1", workspace="w1", session_id="sess-1", cwd=str(self.cwd), agent="Claude Code")
        self.m = self.make()

    def make(self):
        return Manager(self.h, self.a, self.cfg, self.parent, self.dir / "state", clock=self.clock)

    def tearDown(self):
        self.tmp.cleanup()

    def run_job(self, **kw):
        v = self.m.delegate(kw.pop("task", "Fix greet"), **kw)
        return v["id"], self.m.jobs[v["id"]]["pane"]


class JobFlow(Base):
    def test_delegate_starts_visible_worker_with_brief_as_first_prompt(self):
        jid, pane = self.run_job(task="Make greet say hello", context_notes="keep it short", files=["greet.py"])
        self.assertEqual(jid, "w1")
        self.assertIn(("tab", "orchmcp"), self.h.calls)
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
        self.assertIn(("rename", pane, "orchmcp-w1"), self.h.calls)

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

    def test_grid_placement(self):
        self.cfg["worker"]["max_live"] = 8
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
        self.assertTrue(job["cwd"].endswith(".orchmcp/worktrees/sess-1-w1"))
        self.assertEqual(job["branch"], "orchmcp/sess-1/w1")
        self.assertIn("separate git worktree", Path(job["brief"]).read_text())
        self.assertIn(".orchmcp/", (self.cwd / ".git" / "info" / "exclude").read_text())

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

    def test_no_wake_while_collected(self):
        self.finish()
        self.m.wait(timeout_s=0)
        self.clock.t += 5
        self.m.tick()
        self.m.tick()
        self.assertEqual(self.prompts(), [])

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

    def test_answer_keys(self):
        q = QUESTION[0]
        self.assertEqual(dsh.answer_keys([q], ["yes"]), [[("keys", "enter")]])
        self.assertEqual(dsh.answer_keys([q], ["2"]), [[("keys", "down"), ("keys", "enter")]])
        self.assertEqual(dsh.answer_keys([q], ["only on Fridays"]),
                         [[("keys", "down"), ("keys", "down"), ("text", "only on Fridays"), ("keys", "enter")]])
        multi = dict(q, multi_select=True)
        self.assertEqual(dsh.answer_keys([multi], ["Yes"])[0][-2:], [("text", "Yes"), ("keys", "enter")])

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
        self.assertEqual(short, "User: Keep the public API.")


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
                         ["delegate", "wait", "reply", "status", "result", "cancel", "close"])
        self.assertEqual(msgs[2]["error"]["code"], -32601)

    def test_tool_call_round_trip(self):
        out = io.StringIO()
        s = mcp.Server(self.m, out=out)
        s._call(7, {"name": "delegate", "arguments": {"task": "Fix greet"}})
        s._call(8, {"name": "reply", "arguments": {"handle": "w9", "text": "x"}})
        msgs = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertIn("w1 starting", msgs[0]["result"]["content"][0]["text"])
        self.assertTrue(msgs[1]["result"]["isError"])
        self.assertIn("unknown job", msgs[1]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
