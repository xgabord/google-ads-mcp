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

"""Rules, proposals and the change log for the LAAVA write tools.

Only changes that reduce spend can be proposed: pausing an enabled entity and
lowering a daily budget. The one other change is restoring a value that this
server itself changed a short while ago.

Every change takes two calls. The first validates it and returns a proposal id
that only this server can issue. The second applies it, once, if the id is
still fresh, the caller is the same, the parameters are the same and the value
in the account has not changed in between.

* ``ADS_WRITE_CUSTOMER_IDS``: comma separated accounts that may be changed.
  An empty list allows none.
* ``ADS_CHANGE_LOG_PATH``: JSON lines file for the change log. Without it, or
  when it cannot be written, nothing is changed.
"""

import datetime
import json
import math
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

WRITE_CUSTOMERS_ENV = "ADS_WRITE_CUSTOMER_IDS"
CHANGE_LOG_ENV = "ADS_CHANGE_LOG_PATH"

PROPOSAL_TTL_SECONDS = 15 * 60
REVERT_WINDOW_SECONDS = 24 * 60 * 60

PAUSE = "pause"
LOWER_BUDGET = "lower_budget"
REVERT = "revert"

BUDGET = "campaign_budget"
STATUS_ENTITIES = ("campaign", "ad_group", "asset_group", "ad")

_DIGITS = re.compile(r"[0-9]+")


class ChangeError(Exception):
    """A change that is not allowed or could not be completed."""


@dataclass(frozen=True)
class Snapshot:
    """The current state of the value a change would touch."""

    label: str
    value: str | int
    resource_name: str
    shared: bool = False
    daily: bool = True


@dataclass(frozen=True)
class Request:
    """What the caller asked for, compared between the two calls."""

    kind: str
    customer_id: str
    target: tuple[tuple[str, str], ...]
    wanted: str | int


@dataclass(frozen=True)
class Proposal:
    """A validated change waiting for the second call."""

    request: Request
    old: str | int
    new: str | int
    label: str
    actor: str
    created: float


def require_id(value: Any, name: str) -> str:
    """Returns a numeric id as a string, or rejects anything else."""
    text = str(value).strip()
    if not _DIGITS.fullmatch(text):
        raise ChangeError(f"'{name}' must contain digits only.")
    return text


def require_customer_id(value: Any) -> str:
    """Returns a customer id without the optional hyphens."""
    return require_id(str(value).replace("-", ""), "customer_id")


def parse_customer_ids(raw: str | None) -> frozenset[str]:
    """Parses the comma separated list of writable accounts."""
    parts = (part.strip().replace("-", "") for part in (raw or "").split(","))
    return frozenset(part for part in parts if _DIGITS.fullmatch(part))


def budget_micros(amount: Any) -> int:
    """Converts a daily amount in account currency to micros."""
    if isinstance(amount, bool) or not isinstance(amount, (int, float)):
        raise ChangeError("'daily_amount' must be a number.")
    if not math.isfinite(amount) or amount <= 0:
        raise ChangeError("'daily_amount' must be greater than zero.")
    return round(amount * 1_000_000)


def amount(micros: str | int) -> str:
    """Formats micros as an amount in account currency."""
    return f"{int(micros) / 1_000_000:.2f}".rstrip("0").rstrip(".")


def readable(target: Mapping[str, str], value: str | int) -> str:
    """Formats a status or a budget in micros for people."""
    if target.get("type") == BUDGET:
        return f"{amount(value)} per day"
    return str(value)


def pause_value(snapshot: Snapshot) -> str:
    """Returns the new status, if the entity can be paused."""
    if snapshot.value != "ENABLED":
        raise ChangeError(
            f"Only an ENABLED entity can be paused. Current status: "
            f"{snapshot.value}."
        )
    return "PAUSED"


def lower_budget_value(snapshot: Snapshot, micros: int) -> int:
    """Returns the new budget, if it is a plain lowering."""
    if snapshot.shared:
        raise ChangeError(
            "This budget is shared by several campaigns. Change it in the "
            "Google Ads interface."
        )
    if not snapshot.daily:
        raise ChangeError("Only daily budgets can be changed.")
    if micros >= int(snapshot.value):
        raise ChangeError(
            "Only lowering is allowed. Current daily budget: "
            f"{amount(snapshot.value)}."
        )
    return micros


class ChangeLog:
    """Append only JSON lines log of the changes."""

    def __init__(self, path: str | None):
        self.path = path

    def _require_path(self) -> str:
        if not self.path:
            raise ChangeError(f"The change log is not set ({CHANGE_LOG_ENV}).")
        return self.path

    def append(self, entry: Mapping[str, Any]) -> None:
        path = self._require_path()
        line = json.dumps(dict(entry), ensure_ascii=False, sort_keys=True)
        try:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise ChangeError(f"The change log cannot be written: {exc}")

    def entries(self) -> list[dict[str, Any]]:
        path = self._require_path()
        if not os.path.exists(path):
            return []
        result = []
        try:
            with open(path, "r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict):
                        result.append(entry)
        except OSError as exc:
            raise ChangeError(f"The change log cannot be read: {exc}")
        return result

    def revertible(self, change_id: str, now: float) -> dict[str, Any]:
        """Returns the committed change that may still be reverted."""
        entries = self.entries()
        committed = [e for e in entries if e.get("status") == "committed"]
        found = [e for e in committed if e.get("change_id") == change_id]
        if not found:
            raise ChangeError("No committed change has this change_id.")
        entry = found[-1]
        if entry.get("kind") == REVERT:
            raise ChangeError("A revert cannot be reverted.")
        # A "pending" revert without an outcome may have reached the account,
        # so it blocks a second attempt just like a committed one.
        attempts = {
            e.get("change_id"): e.get("status")
            for e in entries
            if e.get("reverts") == change_id
        }
        if any(status != "failed" for status in attempts.values()):
            raise ChangeError("This change has already been reverted.")
        if now - float(entry.get("timestamp", 0)) > REVERT_WINDOW_SECONDS:
            raise ChangeError(
                "Only changes from the last 24 hours can be reverted."
            )
        return entry


class ProposalStore:
    """Holds validated proposals in memory until they are applied."""

    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._items: dict[str, Proposal] = {}
        self._lock = threading.Lock()

    def put(self, proposal: Proposal) -> str:
        with self._lock:
            now = self._clock()
            self._items = {
                key: item
                for key, item in self._items.items()
                if now - item.created <= PROPOSAL_TTL_SECONDS
            }
            proposal_id = secrets.token_hex(16)
            self._items[proposal_id] = proposal
            return proposal_id

    def take(self, proposal_id: str, request: Request, actor: str) -> Proposal:
        """Removes and returns a proposal that matches this call."""
        with self._lock:
            item = self._items.get(proposal_id)
            if item is None:
                raise ChangeError(
                    "Unknown or already used checksum. Call again with "
                    "validate_only=True."
                )
            if item.actor != actor or item.request != request:
                raise ChangeError(
                    "The checksum belongs to a different change. Use exactly "
                    "the same parameters."
                )
            del self._items[proposal_id]
            if self._clock() - item.created > PROPOSAL_TTL_SECONDS:
                raise ChangeError(
                    "The proposal has expired. Call again with "
                    "validate_only=True."
                )
            return item


class ChangeService:
    """Runs the propose and apply steps of a change.

    ``read()`` returns the current Snapshot. ``decide(snapshot)`` returns the
    new value or raises ChangeError. ``apply(snapshot, new, validate_only)``
    sends the change to Google Ads.
    """

    _commit_lock = threading.Lock()

    def __init__(
        self,
        *,
        proposals: ProposalStore,
        log: ChangeLog,
        writable_customers: frozenset[str],
        clock: Callable[[], float] = time.time,
    ):
        self.proposals = proposals
        self.log = log
        self.writable_customers = writable_customers
        self.clock = clock

    def run(
        self,
        *,
        request: Request,
        actor: str,
        validate_only: bool,
        checksum: str | None,
        read: Callable[[], Snapshot],
        decide: Callable[[Snapshot], str | int],
        apply: Callable[[Snapshot, str | int, bool], None],
    ) -> dict[str, Any]:
        if request.customer_id not in self.writable_customers:
            raise ChangeError(
                "This account is not writable on this server "
                f"({WRITE_CUSTOMERS_ENV})."
            )
        if validate_only:
            return self._propose(request, actor, read, decide, apply)
        if not checksum:
            raise ChangeError(
                "'checksum' from a validate_only=True call is required."
            )
        with self._commit_lock:
            return self._commit(request, actor, checksum, read, apply)

    def _propose(self, request, actor, read, decide, apply):
        # Fail early if the log is unusable.
        self.log.entries()
        snapshot = read()
        new = decide(snapshot)
        apply(snapshot, new, True)
        proposal_id = self.proposals.put(
            Proposal(
                request=request,
                old=snapshot.value,
                new=new,
                label=snapshot.label,
                actor=actor,
                created=self.clock(),
            )
        )
        target = dict(request.target)
        return {
            "status": "PROPOSED",
            "checksum": proposal_id,
            "expires_in_seconds": PROPOSAL_TTL_SECONDS,
            "change": {
                "operation": request.kind,
                "customer_id": request.customer_id,
                "target": target,
                "name": snapshot.label,
                "from": readable(target, snapshot.value),
                "to": readable(target, new),
            },
            "message": (
                "Nothing has changed. Show this change to the user and wait "
                "for explicit approval, then call again with "
                "validate_only=False, the same parameters and this checksum."
            ),
        }

    def _commit(self, request, actor, checksum, read, apply):
        proposal = self.proposals.take(checksum, request, actor)
        snapshot = read()
        if snapshot.value != proposal.old:
            raise ChangeError(
                "The value in the account has changed since the proposal. "
                "Nothing was changed; make a new proposal."
            )
        target = dict(request.target)
        entry = {
            "change_id": secrets.token_hex(8),
            "kind": request.kind,
            "customer_id": request.customer_id,
            "target": target,
            "name": proposal.label,
            "old": proposal.old,
            "new": proposal.new,
            "actor": actor,
        }
        if request.kind == REVERT:
            entry["reverts"] = request.wanted
        # Written before the change, so that no change can go unrecorded.
        self._record(entry, "pending")
        try:
            apply(snapshot, proposal.new, False)
        except Exception as exc:
            self._record(entry, "failed", error=str(exc)[:500])
            raise
        result = {
            "status": "APPLIED",
            "change_id": entry["change_id"],
            "name": proposal.label,
            "from": readable(target, proposal.old),
            "to": readable(target, proposal.new),
        }
        try:
            self._record(entry, "committed")
        except ChangeError as exc:
            result["warning"] = f"Applied, but not marked in the log: {exc}"
        return result

    def _record(self, entry, status, **extra):
        now = self.clock()
        stamp = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
        self.log.append(
            {
                **entry,
                **extra,
                "status": status,
                "timestamp": now,
                "time": stamp.isoformat(timespec="seconds"),
            }
        )
