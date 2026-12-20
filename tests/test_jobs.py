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

from orchmcp import __version__, context, dsh, mcp, setup, workers  # noqa: E402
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
        for timeout, want in ((180, "calls stop after 180 s"), (1860, "agy: already registered"),
                              (3600, "agy: already registered"), (-1, "agy: already registered")):
            before = self.write_agy({"mcpServers": {"orchmcp": {
                "command": str(self.link), "args": ["mcp"], "timeoutSeconds": timeout}}})
            code, out = self.run_setup()
            self.assertEqual((code, self.agy_path.read_text()), (0, before), timeout)
            self.assertIn(want, out, timeout)
            if 0 < timeout < 1860:
                self.assertIn("1800 s", out)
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
            a = threading.Thread(target=s._call, args=(2, {"name": "delegate", "arguments": {"task": "Fix greet"}, "_meta": {root: "sess-A"}}))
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
                       "params": {"name": "delegate", "arguments": {"task": "Fix greet"}}})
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
                  "params": {"name": "delegate", "arguments": {"task": "Fix greet"}}})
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
