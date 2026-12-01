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

"""LAAVA write tools: pause, lower a daily budget, revert, list changes."""

import json
import os
import time
from typing import Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from google.ads.googleads.errors import GoogleAdsException
from mcp.types import ToolAnnotations

import ads_mcp.laava_changes as changes_core
import ads_mcp.utils as utils

ops_mcp = FastMCP("ops")

# Proposals live in memory: a restart simply invalidates them.
_PROPOSALS = changes_core.ProposalStore()

EntityType = Literal["campaign", "ad_group", "asset_group", "ad"]

_STATUS_API = {
    "campaign": {
        "collection": "campaigns",
        "query": (
            "SELECT campaign.name, campaign.status FROM campaign "
            "WHERE campaign.id = {id}"
        ),
        "read": lambda row: (row.campaign.name, row.campaign.status.name),
        "service": "CampaignService",
        "operation": "CampaignOperation",
        "request": "MutateCampaignsRequest",
        "method": "mutate_campaigns",
        "enum": "CampaignStatusEnum",
    },
    "ad_group": {
        "collection": "adGroups",
        "query": (
            "SELECT ad_group.name, ad_group.status FROM ad_group "
            "WHERE ad_group.id = {id}"
        ),
        "read": lambda row: (row.ad_group.name, row.ad_group.status.name),
        "service": "AdGroupService",
        "operation": "AdGroupOperation",
        "request": "MutateAdGroupsRequest",
        "method": "mutate_ad_groups",
        "enum": "AdGroupStatusEnum",
    },
    "asset_group": {
        "collection": "assetGroups",
        "query": (
            "SELECT asset_group.name, asset_group.status FROM asset_group "
            "WHERE asset_group.id = {id}"
        ),
        "read": lambda row: (
            row.asset_group.name,
            row.asset_group.status.name,
        ),
        "service": "AssetGroupService",
        "operation": "AssetGroupOperation",
        "request": "MutateAssetGroupsRequest",
        "method": "mutate_asset_groups",
        "enum": "AssetGroupStatusEnum",
    },
    "ad": {
        "collection": "adGroupAds",
        "query": (
            "SELECT ad_group.name, ad_group_ad.ad.id, ad_group_ad.status "
            "FROM ad_group_ad WHERE ad_group.id = {ad_group_id} "
            "AND ad_group_ad.ad.id = {id}"
        ),
        "read": lambda row: (
            f"{row.ad_group.name} / ad {row.ad_group_ad.ad.id}",
            row.ad_group_ad.status.name,
        ),
        "service": "AdGroupAdService",
        "operation": "AdGroupAdOperation",
        "request": "MutateAdGroupAdsRequest",
        "method": "mutate_ad_group_ads",
        "enum": "AdGroupAdStatusEnum",
    },
}

_BUDGET_QUERY = (
    "SELECT campaign.name, campaign_budget.resource_name, "
    "campaign_budget.amount_micros, campaign_budget.explicitly_shared, "
    "campaign_budget.reference_count, campaign_budget.period "
    "FROM campaign WHERE campaign.id = {id}"
)


def _service() -> changes_core.ChangeService:
    return changes_core.ChangeService(
        proposals=_PROPOSALS,
        log=_change_log(),
        writable_customers=changes_core.parse_customer_ids(
            os.environ.get(changes_core.WRITE_CUSTOMERS_ENV)
        ),
    )


def _change_log() -> changes_core.ChangeLog:
    return changes_core.ChangeLog(os.environ.get(changes_core.CHANGE_LOG_ENV))


def _actor() -> str:
    """The signed in Google user id, or "local" without OAuth."""
    token = get_access_token()
    claims = getattr(token, "claims", None) or {}
    return str(claims.get("sub") or "local")


class _Account:
    """Reads and changes one Google Ads account."""

    def __init__(self, customer_id: str, login_customer_id: str | None):
        self.customer_id = customer_id
        self.client = utils.get_googleads_client(
            login_customer_id=login_customer_id
        )

    def _get(self, service_name: str) -> Any:
        return utils.get_googleads_service_from_client(
            self.client, service_name
        )

    def _one_row(self, query: str) -> Any:
        rows = list(
            self._get("GoogleAdsService").search(
                customer_id=self.customer_id, query=query
            )
        )
        if len(rows) != 1:
            raise changes_core.ChangeError(
                "Nothing was found with this id in this account."
            )
        return rows[0]

    def read(self, target: dict[str, str]) -> changes_core.Snapshot:
        if target["type"] == changes_core.BUDGET:
            row = self._one_row(_BUDGET_QUERY.format(id=target["campaign_id"]))
            budget = row.campaign_budget
            return changes_core.Snapshot(
                label=row.campaign.name,
                value=int(budget.amount_micros),
                resource_name=budget.resource_name,
                shared=bool(budget.explicitly_shared)
                or budget.reference_count > 1,
                daily=budget.period.name == "DAILY",
            )
        api = _STATUS_API[target["type"]]
        row = self._one_row(api["query"].format(**target))
        label, status = api["read"](row)
        entity_id = target["id"]
        if target["type"] == "ad":
            entity_id = f"{target['ad_group_id']}~{entity_id}"
        return changes_core.Snapshot(
            label=label,
            value=status,
            resource_name=(
                f"customers/{self.customer_id}/{api['collection']}/{entity_id}"
            ),
        )

    def apply(
        self,
        target: dict[str, str],
        snapshot: changes_core.Snapshot,
        new: str | int,
        validate_only: bool,
    ) -> None:
        if target["type"] == changes_core.BUDGET:
            api = {
                "service": "CampaignBudgetService",
                "operation": "CampaignBudgetOperation",
                "request": "MutateCampaignBudgetsRequest",
                "method": "mutate_campaign_budgets",
            }
        else:
            api = _STATUS_API[target["type"]]
        operation = self.client.get_type(api["operation"])
        resource = operation.update
        resource.resource_name = snapshot.resource_name
        if target["type"] == changes_core.BUDGET:
            resource.amount_micros = int(new)
            operation.update_mask.paths.append("amount_micros")
        else:
            enum = getattr(self.client.enums, api["enum"])
            resource.status = getattr(enum, str(new))
            operation.update_mask.paths.append("status")
        request = self.client.get_type(api["request"])
        request.customer_id = self.customer_id
        request.operations.append(operation)
        request.validate_only = validate_only
        getattr(self._get(api["service"]), api["method"])(request=request)


def _run(
    *,
    kind: str,
    customer_id: str,
    target: dict[str, str],
    wanted: str | int,
    decide: Any,
    login_customer_id: str | int | None,
    validate_only: bool,
    checksum: str | None,
) -> str:
    login = (
        changes_core.require_customer_id(login_customer_id)
        if login_customer_id
        else None
    )
    account: list[_Account] = []

    def _account() -> _Account:
        if not account:
            account.append(_Account(customer_id, login))
        return account[0]

    result = _service().run(
        request=changes_core.Request(
            kind=kind,
            customer_id=customer_id,
            target=tuple(sorted(target.items())),
            wanted=wanted,
        ),
        actor=_actor(),
        validate_only=validate_only,
        checksum=checksum,
        read=lambda: _account().read(target),
        decide=decide,
        apply=lambda snapshot, new, dry: _account().apply(
            target, snapshot, new, dry
        ),
    )
    return json.dumps(result, indent=2, ensure_ascii=False)


def _as_tool_error(exc: Exception) -> ToolError:
    if isinstance(exc, GoogleAdsException):
        return ToolError(utils.format_google_ads_error(exc))
    return ToolError(f"Error: {exc}")


@ops_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def pause(
    customer_id: str | int,
    entity_type: EntityType,
    entity_id: str | int,
    ad_group_id: str | int | None = None,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Pauses an enabled campaign, ad group, asset group or ad.

    Two steps: call with validate_only=True (default), show the returned
    change to the user and wait for explicit approval, then call again with
    validate_only=False, the same parameters and the returned checksum.

    Args:
        customer_id: Google Ads customer ID.
        entity_type: 'campaign', 'ad_group', 'asset_group' or 'ad'.
        entity_id: ID of the entity. For 'ad', the ad ID.
        ad_group_id: Required for 'ad' only.
        login_customer_id: Optional manager customer ID.
        validate_only: True proposes the change, False applies it.
        checksum: Value returned by the validate_only=True call.
    """
    try:
        if entity_type not in changes_core.STATUS_ENTITIES:
            raise changes_core.ChangeError("Unknown 'entity_type'.")
        target = {
            "type": entity_type,
            "id": changes_core.require_id(entity_id, "entity_id"),
        }
        if entity_type == "ad":
            if ad_group_id is None:
                raise changes_core.ChangeError(
                    "'ad_group_id' is required for an ad."
                )
            target["ad_group_id"] = changes_core.require_id(
                ad_group_id, "ad_group_id"
            )
        return _run(
            kind=changes_core.PAUSE,
            customer_id=changes_core.require_customer_id(customer_id),
            target=target,
            wanted="PAUSED",
            decide=changes_core.pause_value,
            login_customer_id=login_customer_id,
            validate_only=validate_only,
            checksum=checksum,
        )
    except (changes_core.ChangeError, GoogleAdsException) as exc:
        raise _as_tool_error(exc) from exc


@ops_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def lower_budget(
    customer_id: str | int,
    campaign_id: str | int,
    daily_amount: float,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Lowers the daily budget of one campaign. Raising is not possible.

    Two steps: call with validate_only=True (default), show the returned
    change to the user and wait for explicit approval, then call again with
    validate_only=False, the same parameters and the returned checksum.

    Args:
        customer_id: Google Ads customer ID.
        campaign_id: Campaign whose own (not shared) budget is lowered.
        daily_amount: New daily budget in the account currency, e.g. 20000.
        login_customer_id: Optional manager customer ID.
        validate_only: True proposes the change, False applies it.
        checksum: Value returned by the validate_only=True call.
    """
    try:
        micros = changes_core.budget_micros(daily_amount)
        return _run(
            kind=changes_core.LOWER_BUDGET,
            customer_id=changes_core.require_customer_id(customer_id),
            target={
                "type": changes_core.BUDGET,
                "campaign_id": changes_core.require_id(
                    campaign_id, "campaign_id"
                ),
            },
            wanted=micros,
            decide=lambda snapshot: changes_core.lower_budget_value(
                snapshot, micros
            ),
            login_customer_id=login_customer_id,
            validate_only=validate_only,
            checksum=checksum,
        )
    except (changes_core.ChangeError, GoogleAdsException) as exc:
        raise _as_tool_error(exc) from exc


@ops_mcp.tool(
    annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True)
)
def revert(
    change_id: str,
    login_customer_id: str | int | None = None,
    validate_only: bool = True,
    checksum: str | None = None,
) -> str:
    """Restores the previous value of a change made by this server.

    Only changes from the last 24 hours, only once, and only while the account
    still holds the value that the change wrote. Reverting can enable an entity
    or raise a budget back, so show that clearly when asking for approval.

    Args:
        change_id: Id of the change, see the changes tool.
        login_customer_id: Optional manager customer ID.
        validate_only: True proposes the revert, False applies it.
        checksum: Value returned by the validate_only=True call.
    """
    try:
        entry = _change_log().revertible(change_id, time.time())

        def _decide(snapshot: changes_core.Snapshot) -> str | int:
            if snapshot.value != entry["new"]:
                raise changes_core.ChangeError(
                    "The value was changed again after that change, so it "
                    "will not be overwritten."
                )
            return entry["old"]

        return _run(
            kind=changes_core.REVERT,
            customer_id=entry["customer_id"],
            target=dict(entry["target"]),
            wanted=change_id,
            decide=_decide,
            login_customer_id=login_customer_id,
            validate_only=validate_only,
            checksum=checksum,
        )
    except (changes_core.ChangeError, GoogleAdsException) as exc:
        raise _as_tool_error(exc) from exc


@ops_mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def changes(limit: int = 20) -> str:
    """Lists the latest entries of the change log, newest first.

    Args:
        limit: Number of entries, 1 to 100.
    """
    try:
        entries = _change_log().entries()
    except changes_core.ChangeError as exc:
        raise _as_tool_error(exc) from exc
    count = max(1, min(int(limit), 100))
    latest = list(reversed(entries))[:count]
    for entry in latest:
        entry.pop("actor", None)
    return json.dumps(latest, indent=2, ensure_ascii=False)
