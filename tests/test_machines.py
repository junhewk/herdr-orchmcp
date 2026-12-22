"""Workers on other machines: two Managers, joined as over SSH, each with a fake herdr of its own."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchmcp import jobs, machines, mcp, setup, workers  # noqa: E402
from orchmcp.config import load_config  # noqa: E402
from orchmcp.host import Host  # noqa: E402
from orchmcp.jobs import JobError, Manager  # noqa: E402
from orchmcp.machines import Conn, Link, Unreachable, known, pick  # noqa: E402
from tests.test_jobs import QUESTION, Base, FakeAdapter, FakeHerdr, turn  # noqa: E402


class Wire:
    """A connection to a Host in this process; everything crosses it as JSON."""

    def __init__(self, test):
        self.test, self.host, self.open, self.n = test, Host(test.make_box), True, 0

    def alive(self):
        return self.open

    def close(self):
        self.open = False

    def ask(self, verb, args, timeout):
        t = self.test
        t.asked.append(verb)
        if t.down:
            raise Unreachable("SSH failed: no route to host")
        self.n += 1
        out = self.host.handle(json.loads(json.dumps({"id": self.n, "verb": verb, "args": args})))
        if t.swallow == verb:
            t.swallow = None
            raise Unreachable("no answer within 1 s")
        if t.during and t.during[0] == verb:
            t.during.pop()()
        return json.loads(json.dumps(out))


class Far(Base):
    def setUp(self):
        super().setUp()
        self.here = ["dsh", "codex"]
        for target, name, new in ((workers, "installed", lambda cfg, n: n in self.here), (jobs, "hostname", lambda: "mac")):
            p = mock.patch.object(target, name, new)
            p.start()
            self.addCleanup(p.stop)
        self.box_cwd = self.dir / "box-repo"
        self.box_cwd.mkdir()
        self.box_h = FakeHerdr()
        self.box_a = FakeAdapter(self.box_h)
        self.box_cfg = load_config(self.dir / "none.toml")
        self.box_cfg["worker"]["agent"] = "dsh"
        self.cfg["machines"]["box"] = {"ssh": "me@box.lan"}
        self.asked, self.down, self.swallow, self.during = [], False, None, None
        self.join()

    def make_box(self, parent, session):
        self.box = Manager(self.box_h, self.box_a, self.box_cfg, parent, self.dir / "box-state", clock=self.clock)
        return self.box

    def join(self):
        self.link = self.m._links["box"] = Link(self.m, "box", self.m.machines()["box"], connect=lambda: Wire(self))

    def far(self, **kw):
        return self.m.delegate(kw.pop("task", "Fix greet"), machine="box", cwd=kw.pop("cwd", str(self.box_cwd)), **kw)["id"]

    def step(self):
        if getattr(self, "box", None):
            self.box.tick()
        self.link.sync()
        self.m.tick()

    def begin(self, jid):
        """Hand it over and let its worker start there; returns that worker's events."""
        self.step()
        sid = self.box_a.boot(self.box.jobs[jid]["pane"])
        self.step()
        return self.box_a.log[sid]

    def collect(self, *ids):
        return self.m.wait(list(ids) or None, timeout_s=0)["ready"]


class Flow(Far):
    def test_a_job_there_from_delegate_to_close(self):
        jid = self.far(context_notes="keep it short")
        log = self.begin(jid)
        self.assertEqual([c for c in self.h.calls if c[0] in ("tab", "run")], [])  # nothing opened here
        self.assertEqual(self.m.jobs[jid]["status"], "working")
        brief = Path(self.box.jobs[jid]["brief"]).read_text()
        for s in ("orchmcp job w1", f"Requester on mac in {self.cwd}. Their copy may differ.",
                  "keep it short", f"cwd: {self.box_cwd}."):
            self.assertIn(s, brief)
        log += turn(1, final="Done there.", files=[str(self.box_cwd / "greet.py")])
        self.step()
        v = self.collect()[0]
        self.assertEqual((v["status"], v["final"], v["files"], v["machine"]), ("done", "Done there.", ["greet.py"], "box"))
        self.assertIn("on box", mcp.fmt_job(v))
        self.assertFalse(self.box.jobs[jid]["delivered"])
        self.step()
        self.assertTrue(self.box.jobs[jid]["delivered"])  # so that its pane may be reused there
        self.step()
        self.assertEqual(self.collect(), [])  # reported once

        self.m.reply(jid, "also the docs")
        self.assertEqual(self.box_a.injected[-1][1], "also the docs")
        self.assertEqual(self.m.jobs[jid]["status"], "working")
        log += turn(2, final="Docs too.")
        self.step()
        self.assertEqual(self.collect()[0]["final"], "Docs too.")
        self.assertIn("steps", self.m.result(jid, "turn"))
        self.assertEqual(self.m.close()["closed"], [jid])
        self.assertIn(("close", self.box.jobs[jid]["pane"]), self.box_h.calls)
        self.assertIsNone(self.m.pace("box"))

    def test_questions_and_blocked_prompts_come_across(self):
        jid = self.far()
        log = self.begin(jid)
        log += turn(1, question=QUESTION, ended=False)
        self.step()
        self.assertEqual(self.collect()[0]["questions"][0]["question"], "Use an f-string?")
        self.assertIn("recorded_answer", self.m.reply(jid, "Yes"))
        self.assertEqual(self.box_a.answered[-1][1], ["Yes"])

        c = self.far(agent="codex")
        self.step()
        self.box_h.agent_state[self.box.jobs[c]["pane"]] = {"pane_id": self.box.jobs[c]["pane"], "agent_status": "blocked"}
        self.step()
        self.clock.t += 5
        self.step()
        text = mcp.fmt_job(self.collect(c)[0])
        self.assertIn("Pane w1:p3 on box is at a prompt only the user may answer.", text)
        self.assertIn("worker screen", text)

    def test_reports_cross_between_machines(self):
        a, pane = self.run_job(task="Design it")
        b = self.far(task="Build it", after=[a])
        self.step()
        self.assertNotIn("delegate", self.asked)  # waits here, not there
        sid = self.a.boot(pane)
        self.m.tick()
        self.a.log[sid] += turn(1, final="Use a queue.")
        self.m.tick()
        log = self.begin(b)
        brief = Path(self.box.jobs[b]["brief"]).read_text()
        self.assertIn("It ran on mac, another machine than yours", brief)
        self.assertIn("Use a queue.", brief)
        c = self.m.delegate("Document it", after=[b])["id"]
        log += turn(1, final="Built with a queue.")
        self.step()
        self.assertEqual(self.m.jobs[c]["status"], "starting")
        self.assertIn("It ran on box, another machine than yours", Path(self.m.jobs[c]["brief"]).read_text())

    def test_the_requesters_diff_and_conversation_travel(self):
        with mock.patch.object(jobs.context, "diff", lambda cwd, ref, n: f"DIFF OF {cwd}"), \
                mock.patch.object(jobs.context, "conversation_digest", lambda sid, n: f"TALK OF {sid}"):
            jid = self.far(diff="HEAD", share_conversation=True)
            self.step()
        brief = Path(self.box.jobs[jid]["brief"]).read_text()
        self.assertIn(f"DIFF OF {self.cwd}", brief)
        self.assertIn("Uncommitted changes on mac", brief)
        self.assertIn("TALK OF sess-1", brief)
        self.assertNotIn("given", self.box.jobs[jid])

    def test_wake_names_the_machine(self):
        jid = self.far()
        self.begin(jid).extend(turn(1, final="ok"))
        self.step()
        self.clock.t += 10
        self.m.tick()
        self.assertIn("w1 done on box", [c for c in self.h.calls if c[0] == "prompt"][-1][2])

    def test_panes_there_do_not_use_up_slots_here(self):
        self.cfg["worker"]["max_live"] = 1
        self.begin(self.far())
        self.assertEqual(self.m.jobs[self.run_job()[0]]["status"], "starting")


class Trouble(Far):
    def test_a_lost_answer_does_not_start_the_job_twice(self):
        jid = self.far()
        self.swallow = "delegate"
        with self.assertRaises(Unreachable):
            self.link.sync()
        self.assertFalse(self.m.jobs[jid]["sent"])
        self.link.sync()  # a new connection, a new Manager there, the same saved job
        self.assertTrue(self.m.jobs[jid]["sent"])
        self.assertEqual(len([c for c in self.box_h.calls if c[0] == "run"]), 1)

    def test_work_goes_on_through_a_broken_connection(self):
        jid = self.far()
        log = self.begin(jid)
        self.down = True
        with self.assertRaises(Unreachable) as e:
            self.link.sync()
        self.m.out_of_touch("box", str(e.exception))
        pending = self.m.wait(timeout_s=0)["pending"][0]
        self.assertEqual(pending["status"], "working")
        self.assertIn("no route to host", pending["error"])
        log += turn(1, final="Finished meanwhile.")
        self.down = False
        self.link.sync()  # the Manager there is new, too
        self.step()
        v = self.collect()[0]
        self.assertEqual((v["final"], "error" in v), ("Finished meanwhile.", False))

    def test_a_restarted_requester_finds_its_jobs(self):
        jid = self.far()
        log = self.begin(jid)
        self.m = self.make()
        self.join()
        log += turn(1, final="Still here.")
        self.step()
        self.assertEqual(self.collect()[0]["final"], "Still here.")
        self.assertEqual(self.far(), "w2")

    def test_gives_up_handing_over_after_a_while(self):
        jid = self.far()
        self.clock.t += machines.HAND_OVER_S + 1  # asleep, perhaps: one failure proves nothing
        self.m.out_of_touch("box", "box: SSH failed")
        self.assertEqual(self.m.jobs[jid]["status"], "starting")
        for _ in range(machines.HAND_OVER_TRIES):
            self.m.out_of_touch("box", "box: SSH failed")
        self.assertEqual(self.m.jobs[jid]["status"], "failed")
        self.assertIn("could not hand it over", self.m.jobs[jid]["error"])

    def test_cancel_before_and_while_handing_over(self):
        a = self.far()
        self.m.cancel(a)
        self.step()
        self.assertEqual((self.m.jobs[a]["status"], "delegate" in self.asked), ("cancelled", False))
        b = self.far()
        self.during = ["delegate", lambda: self.m.cancel(b)]
        self.step()
        self.assertEqual(self.m.jobs[b]["status"], "cancelled")
        self.assertEqual(self.box.jobs[b]["status"], "closed")

    def test_cancel_and_close_while_it_runs(self):
        jid = self.far()
        self.begin(jid)
        self.m.cancel(jid)
        self.assertIn(("keys", self.box.jobs[jid]["pane"], "esc"), self.box_h.calls)
        self.down = True
        self.assertIn("no route to host", self.m.close([jid])["later"][0])
        self.assertEqual(self.m.wait(timeout_s=0), {"ready": [], "pending": []})
        self.assertEqual((self.m.pace("box"), self.box.jobs[jid]["status"]), (1.5, "working"))
        self.down = False
        self.link.sync()
        self.assertEqual((self.m.pace("box"), self.box.jobs[jid]["status"]), (None, "closed"))

    def test_a_job_the_other_machine_forgot(self):
        jid = self.far()
        self.begin(jid)
        self.box.jobs.clear()
        self.link.sync()
        self.assertEqual((self.m.jobs[jid]["status"], self.m.jobs[jid]["error"]), ("failed", "box no longer knows this job"))


    def lose(self, verb):
        self.swallow = verb
        with self.assertRaises(Unreachable) as e:
            self.link.sync()
        self.m.out_of_touch("box", str(e.exception))

    def test_a_job_that_may_have_arrived_is_never_given_up(self):
        a, b = self.far(), self.far()
        self.lose("delegate")
        log = self.box_a.log[self.box_a.boot(self.box.jobs[a]["pane"])]
        self.clock.t += 3600
        for _ in range(machines.HAND_OVER_TRIES + 1):
            self.m.out_of_touch("box", "box: SSH failed")
        self.assertEqual([self.m.jobs[j]["status"] for j in (a, b)], ["starting", "failed"])  # b was never offered
        log += turn(1, final="Was running all along.")
        for _ in range(3):
            self.step()
        self.assertEqual(self.collect(a)[0]["final"], "Was running all along.")

    def test_a_job_that_may_have_arrived_and_is_cancelled_is_closed_there(self):
        jid = self.far()
        self.lose("delegate")
        self.assertIn("while box was taking it", self.m.cancel(jid)["error"])
        self.assertEqual(self.box.jobs[jid]["status"], "starting")
        self.m = self.make()  # even after a restart
        self.join()
        self.assertEqual(self.m.pace("box"), 1.5)
        self.link.sync()
        self.assertEqual((self.box.jobs[jid]["status"], self.m.jobs[jid]["status"], self.m.pace("box")), ("closed", "cancelled", None))

    def test_a_second_question_is_not_taken_for_the_first(self):
        jid = self.far()
        log = self.begin(jid)
        log += turn(1, question=QUESTION, ended=False)
        self.step()
        self.assertEqual(self.collect()[0]["status"], "question")
        log += [{"type": "tool/result", "data": {"message": {"toolCallId": "q1", "content": [{"type": "text", "text": '{"answers": []}'}]}}}]
        self.box.tick()  # the user answers in the pane, and it asks again before we hear of either
        log += [{"type": "tool/call", "data": {"turn": 1, "callId": "q1b", "name": "ask_user_question",
                                               "arguments": json.dumps({"questions": [{"question": "And the name?"}]})}}]
        self.step()
        self.assertEqual(self.collect()[0]["questions"][0]["question"], "And the name?")

    def test_the_users_choice_goes_to_the_other_machine(self):
        jid = self.far(agent="codex")
        self.step()
        job = self.box.jobs[jid]
        self.box_h.screen = " Trust it?\n\n › 1. Yes, continue\n   2. No, quit"
        self.box_h.agent_state[job["pane"]] = {"pane_id": job["pane"], "agent_status": "blocked"}
        self.step()
        self.clock.t += 4
        self.step()
        self.step()
        self.assertEqual(self.m.jobs[jid]["status"], "blocked")
        with self.assertRaisesRegex(JobError, "1. Yes, continue | 2. No, quit"):
            self.m.answer_prompt(jid, "ok")

        def keys(p, *k):
            self.box_h.calls.append(("keys", p, *k))
            self.box_h.screen = "working"
        self.box_h.keys = keys
        v = self.m.answer_prompt(jid, "Yes, continue")
        self.assertEqual((v["prompt_answer"], self.m.jobs[jid]["status"]), ("1. Yes, continue", "starting"))
        self.assertEqual([c for c in self.box_h.calls if c[0] == "keys"], [("keys", job["pane"], "enter")])

    def test_an_older_orchmcp_there_is_named_as_the_reason(self):
        jid = self.far(agent="codex")
        self.step()
        with mock.patch.object(self.link, "on_job", side_effect=JobError("unknown request 'answer_prompt'")):
            with self.assertRaisesRegex(JobError, "on box is too old for this; on that machine, run: herdr plugin update orchmcp"):
                self.m.answer_prompt(jid, "Yes")

    def test_a_second_blocked_prompt_is_not_taken_for_the_first(self):
        jid = self.far(agent="codex")
        self.step()
        pane = self.box.jobs[jid]["pane"]

        def prompt(state):
            self.box_h.agent_state[pane] = {"pane_id": pane, "agent_status": state}
            self.box.tick()
            self.clock.t += 5
            self.box.tick()
        prompt("blocked")
        self.step()
        self.assertEqual(self.collect()[0]["status"], "blocked")
        prompt("working")
        self.box_h.screen = "another prompt"
        prompt("blocked")
        self.step()
        self.assertEqual(self.collect()[0]["screen"], "another prompt")
        self.step()
        self.assertEqual(self.collect(), [])

    def test_a_result_survives_its_pane(self):
        far, (near, pane) = self.far(), self.run_job()
        self.begin(far).extend(turn(1, final="Far result."))
        self.a.log[self.a.boot(pane)] += turn(1, final="Near result.")
        for m, h, jid in ((self.box, self.box_h, far), (self.m, self.h, near)):
            for _ in range(2):
                m.tick()
            h.close(m.jobs[jid]["pane"])  # closed by the user before anyone collected it
            for _ in range(2):
                m.tick()
                self.clock.t += 7
            self.assertEqual(m.jobs[jid]["status"], "closed")
        self.step()
        self.assertEqual(sorted(v["final"] for v in self.collect()), ["Far result.", "Near result."])
        self.assertEqual(self.collect(), [])

    def test_the_same_reply_again_is_not_a_second_one(self):
        jid = self.far()
        log = self.begin(jid)
        log += turn(1, final="Ready to push.")
        self.step()
        self.collect()
        self.swallow = "reply"
        with self.assertRaisesRegex(Unreachable, "sending the same one again is safe"):
            self.m.reply(jid, "now push it")
        log += turn(2, final="Pushed.")
        self.box.tick()
        self.m.reply(jid, "now push it")
        self.assertEqual([t for _, t in self.box_a.injected], ["now push it"])
        self.step()
        self.assertEqual(self.collect()[0]["final"], "Pushed.")
        self.m.reply(jid, "now push it")  # meant this time
        self.assertEqual(len(self.box_a.injected), 2)

    def test_jobs_outlive_the_machine_list(self):
        jid = self.far()
        self.begin(jid)
        self.cfg["machines"].clear()  # renamed, or herdr did not answer
        self.m = self.make()
        self.assertEqual(self.m._link("box").spec["ssh"], "me@box.lan")
        with self.assertRaisesRegex(JobError, "unknown machine"):
            self.m.delegate("x", machine="box")

    def test_the_whole_final_message_needs_no_worker_here(self):
        jid = self.far()
        self.begin(jid).extend(turn(1, final="x" * 9000))
        self.step()
        self.assertEqual(self.collect()[0]["final"], "x" * 9000)  # nothing is cut unless the user sets a cap
        self.cfg["result"]["chars"] = 100
        self.assertIn("result(handle) has the rest", self.m.view(self.m.jobs[jid], full=True)["final"])
        self.m.jobs[jid]["agent"] = "only-there"
        self.assertEqual(len(self.m.result(jid)["final"]), 9000)


class Asking(Far):
    def test_what_the_other_machine_lacks_is_said_at_once(self):
        with self.assertRaisesRegex(JobError, "box has no folder /nope"):
            self.far(cwd="/nope")
        with self.assertRaisesRegex(JobError, "isolate needs a git repository"):
            self.far(isolate=True)
        with self.assertRaisesRegex(JobError, "claude is not installed on box.*dsh, codex"):
            self.far(agent="claude")
        self.here = ["codex"]
        with self.assertRaisesRegex(JobError, "dsh, the default there, is not installed on box"):
            self.far()
        self.box_cfg["worker"]["agent"] = ""
        with self.assertRaisesRegex(JobError, "name the agent with `agent`; installed on box: dsh, codex"):
            self.far()
        self.down = True
        with self.assertRaisesRegex(Unreachable, "box: SSH failed"):
            self.far(agent="codex")
        self.assertEqual(self.m.jobs, {})

    def test_roles_are_the_requesters_and_can_name_the_machine(self):
        self.cfg["roles"]["reviewer"].update(machine="box", agent="codex", model="m9", effort="high", instructions="MY RULES")
        jid = self.m.delegate("Review", role="reviewer", cwd=str(self.box_cwd))["id"]
        self.step()
        job = self.box.jobs[jid]
        self.assertEqual((job["agent"], job["model"], job["effort"], job["read_only"]), ("codex", "m9", "high", True))
        self.assertIn("MY RULES", Path(job["brief"]).read_text())
        self.assertIn("read-only", self.box_h.calls[-1][2])
        self.assertIsNone(self.m.jobs[self.m.delegate("Review", role="reviewer", machine="here")["id"]]["machine"])

    def test_paths_follow_the_home_folder(self):
        with mock.patch.object(jobs.Path, "home", lambda: Path("/Users/me")):
            self.assertEqual([jobs._there(p) for p in ("/Users/me/code/x", "/Users/me", "/Users/meg/x", "/srv/x", "~/x")],
                             ["~/code/x", "~", "/Users/meg/x", "/srv/x", "~/x"])

    def test_which_machines_there_are(self):
        self.h.saved = [{"label": "Work", "target": "me@work.lan", "session": "agents", "enabled": True},
                        {"label": "Old", "target": "old", "session": "default", "enabled": False}]
        self.cfg["machines"].update(gpu={}, box={"enabled": False})
        m = known(self.cfg, self.h)
        self.assertEqual(m, {"Work": {"ssh": "me@work.lan", "session": "agents"}, "gpu": {"ssh": "gpu"}})
        self.assertEqual([pick(n, m) for n in ("work", "work.lan", "GPU", "here", None)], ["Work", "Work", "gpu", None, None])
        with self.assertRaisesRegex(JobError, "unknown machine 'old'; known: Work, gpu"):
            pick("old", m)

    def test_the_tool_offers_machines_only_when_there_are_some(self):
        def props():
            return mcp.tools(self.m)[0]["inputSchema"]["properties"]
        self.assertIn("Known: box.", props()["machine"]["description"])
        self.far()
        self.assertIn("Known: box (dsh, codex).", props()["machine"]["description"])
        self.cfg["machines"].clear()
        self.assertNotIn("machine", props())

    def test_dsh_profiles_there_can_be_seen_and_chosen(self):
        self.dsh_profiles("dsh-tui", "glimmer")
        self.far(agent="dsh", model="glimmer")
        self.step()
        self.assertTrue([c for c in self.box_h.calls if c[0] == "run"][-1][2].startswith("dsh --profile glimmer -- "))
        self.assertIn("Known: box (dsh, codex; dsh models: dsh-tui, glimmer).",
                      mcp.tools(self.m)[0]["inputSchema"]["properties"]["machine"]["description"])
        with self.assertRaisesRegex(JobError, "there is: dsh-tui, glimmer"):
            self.far(agent="dsh", model="nope")
        self.assertEqual(machines.offers({"agents": ["dsh"]}), "dsh")  # an orchmcp from before v0.7.1

    def test_host_refuses_what_it_should(self):
        h = Host(self.make_box)
        hello = {"protocol": machines.PROTOCOL, "you": "box", "key": "k@1", "agent": "x", "cwd": "/", "machine": "mac"}
        self.assertIn("say hello first", h.handle({"id": 1, "verb": "poll", "args": {"ack": []}})["error"])
        self.assertIn("too old", h.handle({"id": 1, "verb": "hello", "args": {**hello, "protocol": 99}})["error"])
        self.assertIn("bad session key", h.handle({"id": 1, "verb": "hello", "args": {**hello, "key": "../x"}})["error"])
        self.assertIn("unknown request", h.handle({"id": 1, "verb": "_manager", "args": {}})["error"])
        self.assertIn("ok", h.handle({"id": 1, "verb": "hello", "args": hello}))


HERDR = """#!%s
import json, os, sys, time, uuid
a = sys.argv[1:]
new = uuid.uuid4().hex[:4]
if a[:2] == ["tab", "create"]:
    print(json.dumps({"result": {"tab": {"tab_id": "t" + new}, "root_pane": {"pane_id": "p" + new}}}))
elif a[:2] == ["pane", "run"]:
    with open(os.environ["RUNS"], "a") as f:
        f.write(a[2] + "\\n")
    time.sleep(0.7)
elif a[:2] == ["pane", "get"]:
    print(json.dumps({"result": {"pane": {"pane_id": a[2]}}}))
else:
    print(json.dumps({"result": {"agents": []}}))
""" % sys.executable


class Processes(unittest.TestCase):
    """Real `orchmcp host` processes, stopped while herdr is still starting a worker."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "bin").mkdir()
        for name, text in (("herdr", HERDR), ("codex", "#!/bin/sh\n")):
            (self.dir / "bin" / name).write_text(text)
            (self.dir / "bin" / name).chmod(0o755)
        self.runs = self.dir / "runs"
        self.runs.touch()
        self.env = {"HOME": tmp.name, "PATH": f"{self.dir}/bin:/usr/bin:/bin", "SHELL": "/bin/sh", "RUNS": str(self.runs), "PYTHONDONTWRITEBYTECODE": "1"}

    def host(self):
        argv = [sys.executable, str(Path(__file__).resolve().parents[1] / "bin" / "orchmcp"), "host"]
        with mock.patch.dict(os.environ, self.env, clear=True):
            c = Conn(argv)
        self.addCleanup(c.close)
        self.assertIn("ok", c.ask("hello", {"protocol": machines.PROTOCOL, "you": "box", "key": "k@1", "agent": "x", "cwd": "/", "machine": "mac"}, 30))
        return c

    def job(self, jid):
        return {"id": jid, "uid": str(uuid.uuid4()), "task": "t", "files": [], "cwd": str(self.dir), "isolate": False, "name": "", "notes": "",
                "who": {"agent": "codex", "role": "worker", "read_only": False, "model": "", "effort": ""},
                "given": {"role": None, "after": [], "diff": [], "talk": ""}}

    def started(self, n):
        end = time.monotonic() + 20
        while len(self.runs.read_text().splitlines()) < n:
            self.assertLess(time.monotonic(), end, "worker did not start")
            time.sleep(0.02)

    def test_a_new_connection_takes_over_from_one_that_is_busy_starting(self):
        a, w1 = self.host(), self.job("w1")
        a.p.stdin.write(json.dumps({"id": 99, "verb": "delegate", "args": w1}) + "\n")
        a.p.stdin.flush()
        self.started(1)
        b = self.host()
        self.assertEqual(a.p.wait(10), 0)
        self.assertEqual(b.ask("delegate", w1, 20)["ok"]["job"]["status"], "starting")
        self.assertEqual(len(self.runs.read_text().splitlines()), 1)

    def test_a_queued_job_that_starts_as_the_connection_ends(self):
        (self.dir / ".config" / "orchmcp").mkdir(parents=True)
        (self.dir / ".config" / "orchmcp" / "config.toml").write_text("[worker]\nmax_live = 1\n")
        a, w1, w2 = self.host(), self.job("w1"), self.job("w2")
        a.ask("delegate", w1, 20)
        self.assertEqual(a.ask("delegate", w2, 20)["ok"]["job"]["status"], "queued")
        a.ask("close", {"id": "w1", "uid": w1["uid"]}, 20)
        self.started(2)
        a.p.stdin.close()
        self.assertEqual(a.p.wait(10), 0)
        seen = self.host().ask("poll", {"ack": []}, 20)["ok"]["jobs"]["w2"]
        self.assertEqual((seen["status"], bool(seen["pane"])), ("starting", True))
        self.assertEqual(len(self.runs.read_text().splitlines()), 2)


class Pipe(unittest.TestCase):
    def ask(self, script, timeout=10):
        c = Conn(["sh", "-c", script])
        try:
            return c.ask("hello", {}, timeout)
        finally:
            c.close()

    def test_login_messages_are_skipped(self):
        self.assertEqual(self.ask("echo Welcome; echo '[1]'; read x; echo '{\"id\": 1, \"ok\": {}}'"), {"id": 1, "ok": {}})

    def test_failures_say_what_to_do(self):
        for script, said in (("echo 'Permission denied (publickey).' >&2; exit 255", "SSH failed: Permission denied"),
                             ("exit 127", "not installed there; run this on it: herdr plugin install"),
                             ("echo \"error: argument cmd: invalid choice: 'host'\" >&2; exit 2", "too old.*herdr plugin update"),
                             ("exit 3", "connection ended .exit 3"), ("sleep 5", "no answer within 1 s")):
            with self.assertRaisesRegex(Unreachable, said):
                self.ask(script, 1 if "sleep" in script else 10)


if __name__ == "__main__":
    unittest.main()
