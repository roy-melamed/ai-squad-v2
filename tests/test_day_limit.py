"""Waiting for the limit on 24 hours: a ticket goes on as soon as there is room, and never before."""

import dataclasses
import re
import threading
import unittest

from squad.__main__ import only_one
from squad.agents import Outcome
from squad.config import Limits
from squad.errors import Unavailable
from tests.fakes import ScriptedAgent, ends, writes
from tests.test_engine import GOOD, Case

HOUR = 3600
FULL = Limits(usd_per_run=2, usd_per_ticket=10, usd_per_day=3)


class DayLimit(Case):
    def setUp(self):
        super().setUp()
        self.jira.label("DEMO-1")

    def add(self, number):
        self.jira.add(f"DEMO-{number}", "More", "text")
        self.jira.label(f"DEMO-{number}")

    def full(self, limits=FULL, cost=2.0):
        """DEMO-1 used up the money for the day, and DEMO-2 waits."""
        self.add(2)
        self.agent = ScriptedAgent("one", writes(GOOD, cost=cost))
        engine = self.engine(self.agent, limits=limits)
        self.go(engine)
        self.assertEqual([t["state"] for t in engine.store.tickets()], ["review", "build"])
        return engine

    def restart(self, limits, agent=None):
        """The service stops and starts, with these settings. It gets one look."""
        engine = self.engine(agent or self.agent, limits=limits)
        engine.sandbox.clear = lambda: None
        with only_one(engine):
            self.go(engine)
        return engine

    def comment_writes(self):
        return [path for method, path in self.jira.requests if method in ("POST", "PUT") and re.search("DEMO-2/comment", path)]

    def test_a_higher_limit_counts_right_after_the_restart(self):
        self.full()
        self.clock.forward(60)
        engine = self.restart(dataclasses.replace(FULL, usd_per_day=4))
        self.assertEqual(self.row(engine, "DEMO-2")["state"], "review")

    def test_a_smaller_run_counts_right_after_the_restart(self):
        for name in ("usd_per_run", "usd_per_ticket"):
            with self.subTest(name):
                self.tearDown()
                self.doCleanups()
                self.setUp()
                self.full()
                engine = self.restart(dataclasses.replace(FULL, **{name: 1}))
                self.assertEqual((self.row(engine, "DEMO-2")["state"], self.agent.tasks[1].usd), ("review", 1))

    def test_a_restart_with_the_same_limit_changes_nothing(self):
        self.full()
        before = len(self.comment_writes())
        for _ in range(3):
            self.restart(FULL)
        self.assertEqual((len(self.agent.tasks), len(self.comment_writes())), (1, before))

    def test_it_goes_on_when_old_spending_drops_out_of_the_24_hours(self):
        engine = self.full()
        self.clock.forward(24 * HOUR - 1)
        self.go(engine)
        self.assertEqual(len(self.agent.tasks), 1)
        self.clock.forward(2)  # and not at the next full hour
        self.go(engine)
        self.assertEqual(self.row(engine, "DEMO-2")["state"], "review")

    def test_it_goes_on_when_a_run_costs_less_than_was_set_aside(self):
        self.add(2)
        started, finish = threading.Event(), threading.Event()

        def slow(task, cancel):
            started.set()
            finish.wait(20)
            return writes(GOOD, cost=0.5)(task, cancel)
        agent = ScriptedAgent("one", slow, writes(GOOD, cost=0.5))
        engine = self.engine(agent, limits=FULL)
        engine.poll()
        first = threading.Thread(target=engine.work)
        first.start()
        self.assertTrue(started.wait(20))
        self.assertTrue(engine.work())  # the second ticket finds the money set aside for the first
        self.assertEqual((len(agent.tasks), engine.work()), (1, False))
        finish.set()
        first.join()
        self.assertTrue(engine.work())
        self.assertEqual((len(agent.tasks), self.row(engine, "DEMO-2")["state"]), (2, "review"))

    def test_a_waiting_ticket_is_left_alone(self):
        """No work, no comment and no time that won't hold, however long it takes."""
        engine = self.full()
        writes_before, report = len(self.comment_writes()), self.report("DEMO-2")
        for _ in range(23):
            self.clock.forward(HOUR)
            engine.poll()
            self.assertFalse(engine.work())
        self.assertEqual((len(self.comment_writes()), self.report("DEMO-2")), (writes_before, report))
        self.assertIn("the squad reached its limit of $3.00 for 24 hours", report)
        self.assertIn("It continues by itself as soon as the limit allows.", report)
        self.assertNotIn("next try", report)

    def test_a_ticket_that_loses_the_race_for_the_room_says_so_only_once(self):
        """Its claim saw room, but another worker took it before the run was written down."""
        engine = self.full()
        before = len(self.comment_writes())
        self.clock.forward(24 * HOUR + 1)
        real = engine.store.run_started

        def too_late(*args):
            engine.store.run_started = real
            other = {"key": "DEMO-9", "round": 1}
            self.assertIsNotNone(real(other, "one", 2.0, 3.0, self.clock()))
            return real(*args)
        engine.store.run_started = too_late
        self.go(engine)
        self.assertEqual((len(self.agent.tasks), len(self.comment_writes())), (1, before))
        self.assertIn("reached its limit", self.row(engine, "DEMO-2")["reason"])
        self.clock.forward(24 * HOUR + 1)
        self.go(engine)
        self.assertEqual(self.row(engine, "DEMO-2")["state"], "review")

    def test_a_note_that_jira_did_not_take_is_written_again(self):
        self.add(2)
        agent = ScriptedAgent("one", writes(GOOD, cost=2.0))
        engine = self.engine(agent, limits=FULL)
        real = engine._write_comment

        def cut(ticket, approve=None):
            if ticket["reason"]:
                raise Unavailable("no answer")
            return real(ticket, approve)
        engine._write_comment = cut
        self.go(engine)
        self.assertIn("Working on it.", self.report("DEMO-2"))
        engine._write_comment = real
        self.assertFalse(engine.work())
        self.clock.forward(601)
        self.go(engine)
        self.assertIn("as soon as the limit allows", self.report("DEMO-2"))
        self.assertEqual(len(agent.tasks), 1)

    def test_an_older_version_in_between_leaves_nothing_that_holds_a_report_back(self):
        """It finishes the ticket, but doesn't know what the ticket waited for."""
        engine = self.full()
        engine.store._run("UPDATE tickets SET state='closed', untold=1 WHERE key='DEMO-2'")
        engine = self.restart(FULL)
        self.assertEqual(self.row(engine, "DEMO-2")["untold"], 0)
        self.assertIn("closed without merging", self.report("DEMO-2"))

    def test_a_worker_that_dies_while_it_says_that_it_waits(self):
        self.add(2)
        agent = ScriptedAgent("one", writes(GOOD, cost=2.0))
        engine = self.engine(agent, limits=FULL)
        real = engine._write_comment

        def dies(ticket, approve=None):
            if ticket["reason"]:
                raise KeyboardInterrupt
            return real(ticket, approve)
        engine._write_comment = dies
        with self.assertRaises(KeyboardInterrupt):
            self.go(engine)
        self.clock.forward(HOUR)  # its claim ran out long ago
        engine = self.restart(FULL, agent)
        self.assertEqual(len(agent.tasks), 1)
        self.assertIn("as soon as the limit allows", self.report("DEMO-2"))
        self.clock.forward(24 * HOUR)
        self.go(engine)
        self.assertEqual(self.row(engine, "DEMO-2")["state"], "review")

    def test_four_workers_and_little_room_never_pass_the_limit(self):
        for number in range(2, 9):
            self.add(number)
        agent = ScriptedAgent("one", writes(GOOD, cost=0.9))
        limits = Limits(usd_per_run=2, usd_per_ticket=10, usd_per_day=5)
        engine, most = self.engine(agent, limits=limits), []
        real = engine.store.run_started

        def watched(*args):
            run = real(*args)
            most.append(engine.store.spent_since(0))
            return run
        engine.store.run_started = watched
        engine.poll()

        def drain():
            while engine.work():
                pass
        threads = [threading.Thread(target=drain) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.go(engine)  # whatever finished last left room that no worker was there to see
        self.assertLessEqual(max(most), 5)
        self.assertEqual(len(agent.tasks), 4)  # 3.6 is spent, and another run would need 2

    def test_a_provider_at_its_limit_still_waits_for_its_own_time(self):
        agent = ScriptedAgent("one", ends(Outcome.LIMIT, "limit", retry_at=self.clock() + 2 * HOUR), writes(GOOD))
        self.go(self.engine(agent, limits=FULL))
        self.assertIn("next try", self.report())
        engine = self.engine(agent, limits=dataclasses.replace(FULL, usd_per_day=100))
        self.clock.forward(HOUR)
        self.go(engine)
        self.assertEqual(len(agent.tasks), 1)
        self.clock.forward(HOUR + 120)
        self.go(engine)
        self.assertEqual(self.row(engine)["state"], "review")


if __name__ == "__main__":
    unittest.main()
