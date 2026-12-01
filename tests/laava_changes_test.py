# Copyright 2026 LAAVA.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for the LAAVA change rules, proposals and change log."""

import os
import tempfile
import unittest

from ads_mcp import laava_changes as core

CUSTOMER = "1234567890"


class Clock:

    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class Account:
    """A stand-in for one value in a Google Ads account."""

    def __init__(self, value="ENABLED", fail=False, **snapshot):
        self.value = value
        self.fail = fail
        self.snapshot = snapshot
        self.calls = []

    def read(self):
        return core.Snapshot(
            label="Campaign",
            value=self.value,
            resource_name="customers/1/campaigns/2",
            **self.snapshot,
        )

    def apply(self, snapshot, new, validate_only):
        self.calls.append((new, validate_only))
        if validate_only:
            return
        if self.fail:
            raise RuntimeError("API failure")
        self.value = new


def _request(kind=core.PAUSE, wanted="PAUSED", customer=CUSTOMER):
    return core.Request(
        kind=kind,
        customer_id=customer,
        target=(("id", "2"), ("type", "campaign")),
        wanted=wanted,
    )


class Base(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = os.path.join(directory.name, "changes.jsonl")
        self.clock = Clock()
        self.log = core.ChangeLog(self.path)
        self.proposals = core.ProposalStore(self.clock)
        self.service = core.ChangeService(
            proposals=self.proposals,
            log=self.log,
            writable_customers=frozenset({CUSTOMER}),
            clock=self.clock,
        )

    def run_change(
        self,
        account,
        checksum=None,
        request=None,
        actor="me",
        decide=core.pause_value,
    ):
        return self.service.run(
            request=request or _request(),
            actor=actor,
            validate_only=checksum is None,
            checksum=checksum,
            read=account.read,
            decide=decide,
            apply=account.apply,
        )

    def statuses(self):
        return [entry["status"] for entry in self.log.entries()]


class TestRules(unittest.TestCase):

    def test_ids_must_be_digits(self):
        self.assertEqual(core.require_id(" 42 ", "id"), "42")
        self.assertEqual(core.require_customer_id("123-456-7890"), CUSTOMER)
        for bad in ("", "4 2", "1 OR 1=1", "-1", "4.2"):
            with self.assertRaises(core.ChangeError):
                core.require_id(bad, "id")

    def test_parse_customer_ids(self):
        self.assertEqual(
            core.parse_customer_ids("123-456-7890, 22 ,x,"),
            frozenset({CUSTOMER, "22"}),
        )
        self.assertEqual(core.parse_customer_ids(None), frozenset())

    def test_budget_micros(self):
        self.assertEqual(core.budget_micros(20000), 20_000_000_000)
        for bad in (0, -5, float("nan"), float("inf"), True, "100"):
            with self.assertRaises(core.ChangeError):
                core.budget_micros(bad)

    def test_amounts_are_readable(self):
        self.assertEqual(core.amount(1_000_000_000_000), "1000000")
        self.assertEqual(core.amount(28_500_000_000), "28500")
        self.assertEqual(core.amount(1_500_000), "1.5")

    def test_only_enabled_can_be_paused(self):
        for status in ("PAUSED", "REMOVED"):
            with self.assertRaises(core.ChangeError):
                core.pause_value(Account(status).read())

    def test_budget_can_only_go_down(self):
        snapshot = Account(100).read()
        self.assertEqual(core.lower_budget_value(snapshot, 99), 99)
        for micros in (100, 101):
            with self.assertRaises(core.ChangeError):
                core.lower_budget_value(snapshot, micros)

    def test_shared_and_total_budgets_are_rejected(self):
        for account in (Account(100, shared=True), Account(100, daily=False)):
            with self.assertRaises(core.ChangeError):
                core.lower_budget_value(account.read(), 50)


class TestFlow(Base):

    def test_propose_changes_nothing(self):
        account = Account()
        result = self.run_change(account)
        self.assertEqual(result["status"], "PROPOSED")
        self.assertEqual(result["change"]["from"], "ENABLED")
        self.assertEqual(result["change"]["to"], "PAUSED")
        self.assertEqual(account.calls, [("PAUSED", True)])
        self.assertEqual(account.value, "ENABLED")
        self.assertEqual(self.statuses(), [])

    def test_commit_applies_once_and_logs(self):
        account = Account()
        checksum = self.run_change(account)["checksum"]
        result = self.run_change(account, checksum)
        self.assertEqual(result["status"], "APPLIED")
        self.assertEqual(account.value, "PAUSED")
        self.assertEqual(self.statuses(), ["pending", "committed"])
        with self.assertRaises(core.ChangeError):
            self.run_change(account, checksum)

    def test_made_up_checksum_is_rejected(self):
        account = Account()
        with self.assertRaises(core.ChangeError):
            self.run_change(account, "0" * 32)
        self.assertEqual(account.calls, [])

    def test_other_parameters_or_user_are_rejected(self):
        account = Account()
        checksum = self.run_change(account)["checksum"]
        with self.assertRaises(core.ChangeError):
            self.run_change(account, checksum, actor="somebody else")
        with self.assertRaises(core.ChangeError):
            self.run_change(account, checksum, request=_request(wanted="x"))
        self.assertEqual(account.value, "ENABLED")

    def test_expired_proposal_is_rejected(self):
        account = Account()
        checksum = self.run_change(account)["checksum"]
        self.clock.now += core.PROPOSAL_TTL_SECONDS + 1
        with self.assertRaises(core.ChangeError):
            self.run_change(account, checksum)
        self.assertEqual(account.value, "ENABLED")

    def test_changed_value_is_rejected(self):
        account = Account(100)
        request = _request(core.LOWER_BUDGET, 50)

        def decide(snapshot):
            return core.lower_budget_value(snapshot, 50)

        proposal = self.run_change(account, request=request, decide=decide)
        account.value = 40
        with self.assertRaises(core.ChangeError):
            self.run_change(account, proposal["checksum"], request=request)
        self.assertEqual(account.value, 40)

    def test_other_account_is_not_writable(self):
        account = Account()
        with self.assertRaises(core.ChangeError):
            self.run_change(account, request=_request(customer="999"))
        self.assertEqual(account.calls, [])

    def test_failed_change_is_logged(self):
        account = Account(fail=True)
        checksum = self.run_change(account)["checksum"]
        with self.assertRaises(RuntimeError):
            self.run_change(account, checksum)
        self.assertEqual(self.statuses(), ["pending", "failed"])

    def test_unwritable_log_blocks_the_change(self):
        account = Account()
        checksum = self.run_change(account)["checksum"]
        self.log.path = os.path.join(self.path, "missing", "changes.jsonl")
        with self.assertRaises(core.ChangeError):
            self.run_change(account, checksum)
        self.assertEqual(account.value, "ENABLED")

    def test_missing_log_setting_blocks_proposals(self):
        self.log.path = None
        account = Account()
        with self.assertRaises(core.ChangeError):
            self.run_change(account)
        self.assertEqual(account.calls, [])


class TestRevertEligibility(Base):

    def commit_pause(self):
        account = Account()
        checksum = self.run_change(account)["checksum"]
        return self.run_change(account, checksum)["change_id"]

    def test_recent_change_can_be_reverted(self):
        change_id = self.commit_pause()
        entry = self.log.revertible(change_id, self.clock.now)
        self.assertEqual((entry["old"], entry["new"]), ("ENABLED", "PAUSED"))

    def test_old_or_unknown_change_cannot_be_reverted(self):
        change_id = self.commit_pause()
        late = self.clock.now + core.REVERT_WINDOW_SECONDS + 1
        for args in ((change_id, late), ("nope", self.clock.now)):
            with self.assertRaises(core.ChangeError):
                self.log.revertible(*args)

    def test_change_is_reverted_only_once(self):
        change_id = self.commit_pause()
        revert = {"change_id": "r1", "kind": core.REVERT, "reverts": change_id}
        self.log.append({**revert, "status": "pending"})
        with self.assertRaises(core.ChangeError):
            self.log.revertible(change_id, self.clock.now)
        self.log.append({**revert, "status": "failed"})
        self.log.revertible(change_id, self.clock.now)
        self.log.append({**revert, "change_id": "r2", "status": "committed"})
        with self.assertRaises(core.ChangeError):
            self.log.revertible(change_id, self.clock.now)
        with self.assertRaises(core.ChangeError):
            self.log.revertible("r2", self.clock.now)

    def test_broken_log_lines_are_skipped(self):
        change_id = self.commit_pause()
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write("{broken\n[]\n")
        self.log.revertible(change_id, self.clock.now)


if __name__ == "__main__":
    unittest.main()
