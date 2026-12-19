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

from orchmcp import context, dsh, mcp, plugin, setup, workers  # noqa: E402
from orchmcp.compat import tomllib  # noqa: E402
from orchmcp.config import load_config  # noqa: E402
from orchmcp.herdr import HerdrError  # noqa: E402
from orchmcp.jobs import DshAdapter, JobError, Manager, Parent  # noqa: E402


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

    def machines(self):
        return getattr(self, "saved", [])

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
        self.env = env or {}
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
        self.socks = []  # the answer_socket each events() call was given
        self.refuse = None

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

    def events(self, sid, sock=None):
        self.socks.append(sock)
        return self.log.get(sid, [])

    def inject(self, sock, text):
        self.injected.append((sock, text))

    def answer(self, pane, questions, answers, sock=None):
        if self.refuse:
            raise self.refuse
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
        self.cfg["worker"]["agent"] = "dsh"
        self.cfg["agents"]["dsh"]["plugin"] = ""  # not whatever is checked out next to this repo
        p = mock.patch.object(workers, "available", lambda cfg: ["dsh", "codex"])  # not this machine's
        p.start()
        self.addCleanup(p.stop)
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


class Plugin(Base):
    """The worker side of dsh-orchmcp is faked; its own tests cover the plugin."""

    def setUp(self):
        super().setUp()
        self.entry = self.dir / "dsh orchmcp" / "index.js"
        self.entry.parent.mkdir()
        self.entry.write_text("")
        self.cfg["agents"]["dsh"]["plugin"] = str(self.entry.parent)
        self.profile = self.dir / "profile.json"
        p = mock.patch.object(plugin, "PROFILE", self.profile)  # not this machine's
        p.start()
        self.addCleanup(p.stop)

    def serve(self, path, reply):
        """One connection per `reply` — a line, or one per connection in order; records what was asked."""
        got = []
        replies = [reply] if isinstance(reply, str) else list(reply)
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(str(path))
        srv.listen()

        def run():
            for r in replies:
                c, _ = srv.accept()
                with c, c.makefile("r") as f:
                    got.append(json.loads(f.readline()))
                    c.sendall(r.encode())
            srv.close()
        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.addCleanup(srv.close)
        self.addCleanup(t.join, 2)
        return got

    def ask(self, question=QUESTION):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, question=question, ended=False)
        self.m.tick()
        self.assertEqual(self.m.jobs[jid]["status"], "question")
        return jid, pane, sid

    def test_worker_starts_with_the_plugin_and_its_own_socket(self):
        jid, _ = self.run_job()
        overlay = self.dir / "state" / "dsh-orchmcp.yml"
        run = [c for c in self.h.calls if c[0] == "run"][0][2]
        self.assertTrue(run.startswith(f'dsh-tui --patch {overlay} -- "$(cat '), run)
        self.assertIn(json.dumps(str(self.entry.resolve())), overlay.read_text())
        sock = Path(self.h.env["ORCHMCP_SOCKET"])
        self.assertEqual(str(sock), self.m.jobs[jid]["answer_socket"])
        self.assertEqual(sock.parent.stat().st_mode & 0o777, 0o700)
        sock.write_text("")  # what a killed worker leaves behind
        self.m.close([jid])
        self.assertFalse(sock.exists())

    def test_no_plugin_means_the_plain_command(self):
        for setting, command in (("", ["dsh-tui"]), ("/nowhere", ["dsh-tui"]), (str(self.entry), ["my-wrapper"])):
            self.cfg["agents"]["dsh"].update(plugin=setting, command=command)
            jid, _ = self.run_job()
            run = [c for c in self.h.calls if c[0] == "run"][-1][2]
            self.assertTrue(run.startswith(f"{command[0]} -- "), run)
            self.assertIsNone(self.m.jobs[jid]["answer_socket"])
            self.m.close([jid])

    def test_plugin_installed_in_dsh_tui_needs_no_overlay(self):
        self.profile.write_text(json.dumps({"dsh": {"profile": {"bundles": ["@deepseek-ai/dsh-base", "dsh-orchmcp"]}}}))
        jid, _ = self.run_job()
        run = [c for c in self.h.calls if c[0] == "run"][-1][2]
        self.assertTrue(run.startswith("dsh-tui -- "), run)
        self.assertEqual(self.h.env["ORCHMCP_SOCKET"], self.m.jobs[jid]["answer_socket"])
        self.m.close([jid])
        self.cfg["agents"]["dsh"]["plugin"] = ""  # off means off
        jid, _ = self.run_job()
        self.assertIsNone(self.m.jobs[jid]["answer_socket"])

    def test_profile_without_the_plugin(self):
        for text in ("{}", "not json", '{"dsh": {"profile": {"bundles": ["other"]}}}', '{"dsh": null}'):
            self.profile.write_text(text)
            self.assertFalse(plugin.installed(), text)

    def test_overlay_goes_before_other_options(self):
        o = Path("/o.yml")
        self.assertEqual(plugin.with_overlay(["env", "A=1", "/bin/dsh-tui", "--backend", "dsh"], o),
                         ["env", "A=1", "/bin/dsh-tui", "--patch", "/o.yml", "--backend", "dsh"])

    def test_to_answer(self):
        q = {"options": [{"label": "Python"}, {"label": "Rust"}, {"label": "C, or C++"}]}
        multi = {**q, "multi_select": True}
        for question, text, want in (
            (q, "rust", {"selected": ["Rust"]}), (q, "3", {"selected": ["C, or C++"]}),
            (q, "Python, Rust", {"selected": [], "custom": "Python, Rust"}), ({}, "1", {"selected": [], "custom": "1"}),
            (multi, "python, 2, Rust", {"selected": ["Python", "Rust"]}), (multi, "c, or c++", {"selected": ["C, or C++"]}),
            (multi, "Python, maybe Go", {"selected": [], "custom": "Python, maybe Go"}),
        ):
            self.assertEqual(plugin.to_answer(question, text), want)

    def test_answer_goes_over_the_socket_without_typing(self):
        path = self.dir / "w.sock"
        got = self.serve(path, '{"v": 1, "ok": true}\n')
        DshAdapter(self.h).answer("w1:p2", QUESTION, ["no"], str(path))
        self.assertEqual(got, [{"v": 1, "op": "answer", "questions": [{"id": "q", "question": "Use an f-string?"}],
                                "answers": [{"selected": ["No"]}]}])
        self.assertFalse([c for c in self.h.calls if c[0] in ("keys", "text")])

    def test_types_only_when_the_plugin_cannot_answer(self):
        a = DshAdapter(self.h)
        typed = lambda: [c for c in self.h.calls if c[0] in ("keys", "text")]  # noqa: E731
        for i, reply in enumerate(('{"ok": false, "code": "not-open", "error": "gone"}\n', "")):  # refused; hung up
            self.serve(self.dir / f"r{i}.sock", reply)
            with self.assertRaises(plugin.Refused):
                a.answer("w1:p2", QUESTION, ["No"], str(self.dir / f"r{i}.sock"))
            self.assertEqual(typed(), [])
        self.serve(self.dir / "old.sock", '{"ok": false, "code": "version", "error": "speaks 2"}\n')
        for sock in (self.dir / "old.sock", self.dir / "missing.sock"):
            self.h.calls.clear()
            a.answer("w1:p2", QUESTION, ["No"], str(sock))
            self.assertEqual(typed(), [("keys", "w1:p2", "down"), ("keys", "w1:p2", "enter")])

    def test_question_already_answered_in_the_pane(self):
        jid, _, sid = self.ask()
        self.a.refuse = plugin.Refused("that question is not waiting for an answer")
        self.a.log[sid].append(result("q1", {"answers": [{"selected": ["Yes"]}]}))
        v = self.m.reply(jid, "No")
        self.assertEqual(v["recorded_answer"], {"answers": [{"selected": ["Yes"]}]})
        self.assertIn("already answered", v["error"])
        self.assertEqual(self.m.jobs[jid]["status"], "working")
        self.assertIsNone(self.m.jobs[jid]["error"])

    def test_refused_answer_keeps_the_question(self):
        jid, _, _ = self.ask()
        self.a.refuse = plugin.Refused("no reply")
        with self.assertRaisesRegex(JobError, "did not take the answer"):
            self.m.reply(jid, "No")
        self.assertEqual(self.m.jobs[jid]["status"], "question")

    def log_fallback(self, a, events=None):
        """Point a DshAdapter's session-log fallback at `events` instead of a real session log."""
        a._log_events = lambda sid: list(events or [])
        return a

    def test_events_come_incrementally_from_the_socket(self):
        path = self.dir / "ev.sock"
        got = self.serve(path, [
            json.dumps({"v": 1, "ok": True, "events": turn(1), "next": 2}),
            json.dumps({"v": 1, "ok": True, "events": turn(2), "next": 4}),
        ])
        a = DshAdapter(self.h)
        self.assertEqual(a.events("s1", str(path)), turn(1))
        self.assertEqual(a.events("s1", str(path)), turn(1) + turn(2))
        self.assertEqual([(g["op"], g["session"], g["after"]) for g in got],
                         [("events", "s1", 0), ("events", "s1", 2)])

    def test_no_session_falls_back_to_the_log_until_the_socket_works(self):
        path = self.dir / "ev.sock"
        got = self.serve(path, [
            json.dumps({"v": 1, "ok": False, "code": "no-session", "error": "not live yet"}),
            json.dumps({"v": 1, "ok": True, "events": turn(1), "next": 2}),
        ])
        a = self.log_fallback(DshAdapter(self.h), [{"type": "log"}])
        self.assertEqual(a.events("s1", str(path)), [{"type": "log"}])
        self.assertEqual(a.events("s1", str(path)), turn(1))
        self.assertEqual([g["after"] for g in got], [0, 0])  # the socket was tried again, from where it left off

    def test_bad_request_falls_back_and_the_socket_is_not_contacted_again(self):
        path = self.dir / "ev.sock"
        got = self.serve(path, json.dumps({"v": 1, "ok": False, "code": "bad-request", "error": "older plugin"}))
        a = self.log_fallback(DshAdapter(self.h), [{"type": "log"}])
        self.assertEqual(a.events("s1", str(path)), [{"type": "log"}])
        with mock.patch.object(plugin, "events", side_effect=AssertionError("the socket was contacted again")):
            self.assertEqual(a.events("s1", str(path)), [{"type": "log"}])
        self.assertEqual(len(got), 1)

    def test_missing_socket_file_falls_back_to_the_log_once(self):
        a = self.log_fallback(DshAdapter(self.h), [{"type": "log"}])
        with mock.patch("orchmcp.jobs._log") as logged:
            self.assertEqual(a.events("s1", str(self.dir / "gone.sock")), [{"type": "log"}])
            self.assertEqual(a.events("s1", str(self.dir / "gone.sock")), [{"type": "log"}])
        self.assertEqual(logged.call_count, 1)  # one line, then the log for good

    def test_manager_follows_the_worker_through_its_answer_socket(self):
        jid, pane = self.run_job()
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, final="ok")
        self.m.tick()
        self.m.wait(timeout_s=0)
        want = self.m.jobs[jid]["answer_socket"]
        self.assertTrue(want)
        self.assertEqual(set(self.a.socks), {want})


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
        p = mock.patch.dict(os.environ, {"HOME": str(self.home), "PATH": str(self.bin)})
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("CODEX_HOME", None)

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
        for s in ("Claude Code not found", "Codex not found", "none found"):
            self.assertIn(s, out)
        self.assertNotIn("default", out)
        self.assertFalse(self.codex.exists())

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
        self.assertEqual(dsh.answer_keys([multi], ["yes, 2"])[0][-2:], [("text", "Yes, No"), ("keys", "enter")])
        self.assertEqual(dsh.answer_keys([multi], ["1, or ask"])[0][-2:], [("text", "1, or ask"), ("keys", "enter")])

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


if __name__ == "__main__":
    unittest.main()
