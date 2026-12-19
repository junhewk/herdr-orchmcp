"""State-machine tests against a fake herdr. Run: python3 -m unittest discover -s tests"""

import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from orchd import engine as E  # noqa: E402
from orchd import store as S  # noqa: E402
from orchd.engine import OrchdError  # noqa: E402

E.time.sleep = lambda s: None  # send_dispatch pauses after /new; not needed here


class FakeHerdr:
    def __init__(self):
        self.n = 0
        self.panes: dict[str, dict] = {}
        self.ag: dict[str, dict] = {}
        self.log: list[tuple] = []

    # herdr surface used by the engine
    def agents(self):
        return copy.deepcopy(self.ag)

    def pane(self, p):
        return self.panes.get(p)

    def read(self, p, source="visible", lines=None):
        return self.panes.get(p, {}).get("screen", "")

    def tab_create(self, ws, cwd, label, env=None):
        return f"tab{self.n + 1}", self._new(cwd, env)

    def split(self, pane, direction, cwd, env=None):
        return self._new(cwd, env)

    def run(self, p, cmd):
        self.log.append((p, "run", cmd))

    def submit(self, p, text):
        self.log.append((p, "submit", text))

    def keys(self, p, *keys):
        self.log.append((p, "keys", keys))

    def rename(self, p, name):
        self.ag[p]["name"] = name

    def focus(self, p):
        pass

    def notify(self, title, body="", sound="none"):
        self.log.append((None, "notify", title))

    def close(self, p):
        self.panes.pop(p, None)
        self.ag.pop(p, None)

    # test controls
    def _new(self, cwd, env):
        self.n += 1
        p = f"w1:p{self.n}"
        self.panes[p] = {"cwd": cwd, "env": env, "screen": "qwen4-35b-a3b · ready"}
        return p

    def boot(self, p, agent="dsh-tui"):
        self.ag[p] = {"pane_id": p, "agent": agent, "agent_status": "idle", "completion_seq": 0}

    def working(self, p):
        self.ag[p]["agent_status"] = "working"

    def end_turn(self, p):
        self.ag[p]["agent_status"] = "done"
        self.ag[p]["completion_seq"] += 1

    def submits(self, p):
        return [x[2] for x in self.log if x[0] == p and x[1] == "submit"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / S.DIR).mkdir()
        self.cfg = copy.deepcopy(S.DEFAULT_CONFIG)
        self.cfg["engine"]["gone_grace_s"] = 0
        self.cfg["engine"]["submit_retry_s"] = 0
        self.cfg["notify"]["enabled"] = False
        self.h = FakeHerdr()
        self.run = E.new_run("demo", "make calc work", self.root, "w1", None, "off")

    def tearDown(self):
        self.tmp.cleanup()

    def tick(self):
        return E.tick(self.root, self.run, self.h, self.cfg)

    def boot_all(self):
        for w in self.run["workers"].values():
            if w["pane"] not in self.h.ag:
                self.h.boot(w["pane"])
        self.tick()

    def report(self, did, outcome="succeeded", subject="ok", body="did it", files=()):
        w = self.run["workers"][self.run["dispatches"][did]["worker"]]
        d, t, w = E.worker_report(self.run, did, w["pane"])
        E.worker_done(self.run, d, t, outcome, subject, body, list(files))
        self.h.end_turn(w["pane"])
        self.tick()

    def msgs(self, type_):
        return [m for m in self.run["messages"] if m["type"] == type_]


class TestFlow(Base):
    def test_dag_with_auto_dispatch(self):
        self.run["auto"] = {"enabled": True, "workers": 2, "worktree": "current"}
        t1 = E.add_task(self.run, "fix add", "add() must return a+b", [])
        t2 = E.add_task(self.run, "add mul", "write mul()", [])
        t3 = E.add_task(self.run, "tests", "test add and mul", [t1, t2])
        self.assertEqual(self.run["tasks"][t3]["status"], "pending")

        self.tick()  # spawns two workers and queues T1, T2
        self.assertEqual(len(self.run["workers"]), 2)
        self.assertEqual({d["status"] for d in self.run["dispatches"].values()}, {"queued"})
        self.boot_all()  # workers ready -> briefs written and prompts sent
        d1, d2 = self.run["dispatches"]["D1"], self.run["dispatches"]["D2"]
        self.assertEqual((d1["status"], d2["status"]), ("sent", "sent"))
        brief = Path(d1["brief"]).read_text()
        self.assertIn("Your dispatch ID is: D1", brief)
        self.assertIn("done --dispatch D1 --outcome succeeded", brief)
        self.assertNotIn("/new", self.h.submits(self.run["workers"]["w1"]["pane"]))

        for d in (d1, d2):
            self.h.working(self.run["workers"][d["worker"]]["pane"])
        self.tick()
        self.assertEqual(d1["status"], "active")
        self.report("D1", subject="add fixed", body="Changed - to +.", files=["calc.py"])
        self.assertEqual(self.run["tasks"][t1]["status"], "completed")
        self.assertEqual(self.run["tasks"][t3]["status"], "pending")  # still waits on T2
        self.report("D2", subject="mul added")

        d3 = self.run["dispatches"]["D3"]
        self.assertEqual(d3["task"], t3)
        self.assertEqual(d3["status"], "sent")
        pane = self.run["workers"][d3["worker"]]["pane"]
        self.assertIn("/new", self.h.submits(pane))  # reused worker gets a fresh session
        brief3 = Path(d3["brief"]).read_text()
        self.assertIn("add fixed", brief3)
        self.assertIn("Changed - to +.", brief3)
        self.assertIn("calc.py", brief3)

        self.h.working(pane)
        self.tick()
        self.report("D3")
        self.assertEqual(len(self.msgs("worker_done")), 3)
        self.assertEqual(len(self.msgs("run_complete")), 1)
        self.tick()
        self.assertEqual(len(self.msgs("run_complete")), 1)  # announced once

    def test_worker_start_manual(self):
        t1 = E.add_task(self.run, "solo", "", [])
        wid = E.spawn_worker(self.root, self.run, self.h, self.cfg)
        E.create_dispatch(self.run, t1, wid)
        self.tick()
        self.assertEqual(self.run["dispatches"]["D1"]["status"], "queued")  # agent not up yet
        self.boot_all()
        self.assertEqual(self.run["dispatches"]["D1"]["status"], "sent")
        self.assertEqual(self.run["workers"][wid]["name"], "demo-w1")
        self.assertEqual(self.h.ag[self.run["workers"][wid]["pane"]]["name"], "demo-w1")
        self.assertEqual(self.h.panes[self.run["workers"][wid]["pane"]]["env"], {"ORCHD_RUN": str(self.root)})


class TestRecovery(Base):
    def setUp(self):
        super().setUp()
        self.t1 = E.add_task(self.run, "solo", "do it", [])
        self.wid = E.spawn_worker(self.root, self.run, self.h, self.cfg)
        self.pane = self.run["workers"][self.wid]["pane"]
        E.create_dispatch(self.run, self.t1, self.wid)
        self.boot_all()
        self.d = self.run["dispatches"]["D1"]

    def test_nudge_then_stall(self):
        self.h.working(self.pane)
        self.tick()
        self.h.end_turn(self.pane)  # turn over, no report
        self.tick()
        self.assertEqual(self.d["nudges"], 1)
        self.assertIn("has no report yet", self.h.submits(self.pane)[-1])
        self.h.working(self.pane)
        self.tick()
        self.h.end_turn(self.pane)
        self.tick()
        self.assertEqual(self.d["status"], "stalled")
        self.assertEqual(len(self.msgs("stalled")), 1)
        # a late report is still accepted
        self.report("D1")
        self.assertEqual(self.run["tasks"][self.t1]["status"], "completed")

    def test_question_and_reply(self):
        self.h.working(self.pane)
        self.tick()
        d, t, w = E.worker_report(self.run, "D1", self.pane)
        mid = E.ask(self.run, d, t, w, "tabs or spaces?", ["tabs", "spaces"])
        self.h.end_turn(self.pane)
        self.tick()
        self.assertEqual(self.d["status"], "asked")
        self.assertEqual(self.d["nudges"], 0)  # asking is a valid way to end a turn
        E.reply(self.run, mid, "spaces")
        self.tick()
        self.assertIn("spaces", self.h.submits(self.pane)[-1])
        self.assertEqual(self.d["status"], "sent")
        self.h.working(self.pane)
        self.tick()
        self.report("D1")
        self.assertEqual(self.run["tasks"][self.t1]["status"], "completed")

    def test_escalation_blocks_task_until_reply(self):
        d, t, w = E.worker_report(self.run, "D1", self.pane)
        mid = E.escalate(self.run, d, t, w, "Blocked: no network", "pip install fails")
        self.assertEqual(t["status"], "blocked")
        E.reply(self.run, mid, "skip the install; vendor the module")
        self.assertEqual(t["status"], "dispatched")

    def test_local_prompt_becomes_escalation_once(self):
        self.h.ag[self.pane]["agent_status"] = "blocked"
        self.tick()
        self.tick()
        self.assertEqual(len(self.msgs("escalation")), 1)

    def test_resubmit_enter_when_prompt_not_taken(self):
        self.tick()
        self.assertEqual(self.d["resubmits"], 1)
        self.assertIn((self.pane, "keys", ("enter",)), self.h.log)

    def test_worker_exit_and_breaker(self):
        for attempt in range(3):
            self.h.ag.pop(self.pane)
            self.tick()  # missing_since set
            self.tick()  # grace 0 -> gone
            self.assertEqual(self.run["dispatches"][f"D{attempt + 1}"]["status"], "failed")
            if attempt < 2:
                self.assertEqual(self.run["tasks"][self.t1]["status"], "ready")
                self.wid = E.spawn_worker(self.root, self.run, self.h, self.cfg)
                self.pane = self.run["workers"][self.wid]["pane"]
                E.create_dispatch(self.run, self.t1, self.wid)
                self.boot_all()
        self.assertEqual(self.run["tasks"][self.t1]["status"], "failed")
        self.assertEqual(len(self.msgs("dispatch_failed")), 3)

    def test_fencing(self):
        with self.assertRaises(OrchdError):
            E.worker_report(self.run, "D1", "w1:p999")  # wrong pane
        self.report("D1")
        with self.assertRaises(OrchdError):
            E.worker_report(self.run, "D1", self.pane)  # already settled
        with self.assertRaises(OrchdError):
            E.worker_report(self.run, "D9", self.pane)

    def test_model_check(self):
        w = self.run["workers"][self.wid]
        self.tick()  # checked on the first tick after the worker is ready
        self.assertTrue(w.get("model_checked"))  # fake screen shows qwen4-35b-a3b
        self.assertEqual(self.msgs("warning"), [])
        wid2 = E.spawn_worker(self.root, self.run, self.h, self.cfg)
        p2 = self.run["workers"][wid2]["pane"]
        self.h.panes[p2]["screen"] = "deepseek-flash · ready"
        self.boot_all()
        self.assertEqual(self.msgs("warning"), [])  # not yet: the TUI may still be drawing
        self.run["workers"][wid2]["ready_at"] -= 60
        self.tick()
        self.tick()
        self.assertEqual(len(self.msgs("warning")), 1)

    def test_stop_returns_task(self):
        E.stop_dispatch(self.run, self.h, self.d)
        self.assertEqual(self.d["status"], "stopped")
        self.assertEqual(self.run["tasks"][self.t1]["status"], "ready")
        self.assertIsNone(self.run["workers"][self.wid]["dispatch"])


class TestGatesAndWake(Base):
    def test_gate_blocks_then_feeds_brief(self):
        t1 = E.add_task(self.run, "refactor", "", [])
        gid = E.create_gate(self.run, t1, "shared component or page only?", ["shared", "page-only"])
        self.assertEqual(self.run["tasks"][t1]["status"], "blocked")
        with self.assertRaises(OrchdError):
            E.resolve_gate(self.run, gid, "maybe")
        E.resolve_gate(self.run, gid, "page-only")
        E.resolve_gate(self.run, gid, "page-only")  # same answer is fine
        with self.assertRaises(OrchdError):
            E.resolve_gate(self.run, gid, "shared")  # answer_conflict
        self.assertEqual(self.run["tasks"][t1]["status"], "ready")
        wid = E.spawn_worker(self.root, self.run, self.h, self.cfg)
        E.create_dispatch(self.run, t1, wid)
        self.boot_all()
        self.assertIn("page-only", Path(self.run["dispatches"]["D1"]["brief"]).read_text())

    def test_coordinator_wake(self):
        self.run["coordinator"].update(pane="w1:coord", wake="prompt")
        self.h.boot("w1:coord", agent="claude")
        self.h.working("w1:coord")
        t1 = E.add_task(self.run, "solo", "", [])
        wid = E.spawn_worker(self.root, self.run, self.h, self.cfg)
        E.create_dispatch(self.run, t1, wid)
        self.boot_all()
        self.h.working(self.run["workers"][wid]["pane"])
        self.tick()
        self.report("D1")
        self.assertEqual(self.h.submits("w1:coord"), [])  # coordinator busy: no typing into it
        self.h.ag["w1:coord"]["agent_status"] = "idle"
        self.tick()
        wakes = self.h.submits("w1:coord")
        self.assertEqual(len(wakes), 1)
        self.assertIn("check", wakes[0])
        self.assertIn(f"--run {self.root}", wakes[0])
        self.tick()
        self.assertEqual(len(self.h.submits("w1:coord")), 1)  # no repeat for the same mail


if __name__ == "__main__":
    unittest.main()
