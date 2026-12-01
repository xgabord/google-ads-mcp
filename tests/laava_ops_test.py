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

"""Tests the LAAVA tools against the real Google Ads message types."""

import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from google.ads.googleads.client import GoogleAdsClient
from google.auth.credentials import AnonymousCredentials

from ads_mcp import laava_changes as core
from ads_mcp import laava_guard
from ads_mcp.config import ToolsConfig
from ads_mcp.coordinator import initialize_and_mount_tools
from ads_mcp.tools import laava_ops

CUSTOMER = "1234567890"


class OpsBase(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.real = GoogleAdsClient(
            credentials=AnonymousCredentials(),
            developer_token="fake-token",
            use_proto_plus=True,
        )

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = {
            core.WRITE_CUSTOMERS_ENV: CUSTOMER,
            core.CHANGE_LOG_ENV: os.path.join(directory.name, "log.jsonl"),
        }
        self.services = {}
        self.rows = []
        client = MagicMock()
        client.get_type.side_effect = self.real.get_type
        client.enums = self.real.enums

        def service(_client, name):
            return self.services.setdefault(name, MagicMock())

        search = MagicMock()
        search.search.side_effect = lambda **_: list(self.rows)
        self.services["GoogleAdsService"] = search
        for patcher in (
            patch.dict(os.environ, env),
            patch("ads_mcp.utils.get_googleads_client", return_value=client),
            patch(
                "ads_mcp.utils.get_googleads_service_from_client",
                side_effect=service,
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def row(self):
        return self.real.get_type("GoogleAdsRow")

    def requests(self, service, method):
        calls = getattr(self.services[service], method).call_args_list
        return [call.kwargs["request"] for call in calls]


class TestPause(OpsBase):

    def test_every_entity_type_builds_a_valid_request(self):
        cases = {
            "campaign": ("campaign", "CampaignService", "mutate_campaigns"),
            "ad_group": ("ad_group", "AdGroupService", "mutate_ad_groups"),
            "asset_group": (
                "asset_group",
                "AssetGroupService",
                "mutate_asset_groups",
            ),
            "ad": (
                "ad_group_ad",
                "AdGroupAdService",
                "mutate_ad_group_ads",
            ),
        }
        for entity_type, (field, service, method) in cases.items():
            row = self.row()
            enum_name = laava_ops._STATUS_API[entity_type]["enum"]
            holder = getattr(row, field)
            holder.status = getattr(self.real.enums, enum_name).ENABLED
            self.rows = [row]
            args = {
                "customer_id": CUSTOMER,
                "entity_type": entity_type,
                "entity_id": "22",
            }
            if entity_type == "ad":
                args["ad_group_id"] = "11"
            proposal = json.loads(laava_ops.pause(**args))
            applied = json.loads(
                laava_ops.pause(
                    **args,
                    validate_only=False,
                    checksum=proposal["checksum"],
                )
            )
            self.assertEqual(applied["status"], "APPLIED", entity_type)
            dry, real = self.requests(service, method)
            self.assertTrue(dry.validate_only)
            self.assertFalse(real.validate_only)
            update = real.operations[0].update
            self.assertEqual(update.status.name, "PAUSED")
            self.assertEqual(
                list(real.operations[0].update_mask.paths), ["status"]
            )
            suffix = "11~22" if entity_type == "ad" else "22"
            self.assertTrue(update.resource_name.endswith("/" + suffix))

    def test_query_injection_is_rejected(self):
        with self.assertRaises(ToolError):
            laava_ops.pause(CUSTOMER, "campaign", "1 OR campaign.id > 0")
        self.services["GoogleAdsService"].search.assert_not_called()


class TestBudgetAndRevert(OpsBase):

    def budget_row(self, amount, count=1):
        row = self.row()
        row.campaign.name = "Campaign"
        budget = row.campaign_budget
        budget.resource_name = f"customers/{CUSTOMER}/campaignBudgets/7"
        budget.amount_micros = amount * 1_000_000
        budget.reference_count = count
        budget.period = self.real.enums.BudgetPeriodEnum.DAILY
        return row

    def apply(self, tool, **args):
        proposal = json.loads(tool(**args))
        return json.loads(
            tool(**args, validate_only=False, checksum=proposal["checksum"])
        )

    def last_amount(self):
        request = self.requests(
            "CampaignBudgetService", "mutate_campaign_budgets"
        )[-1]
        return request.operations[0].update.amount_micros

    def test_lower_then_revert(self):
        self.rows = [self.budget_row(30000)]
        result = self.apply(
            laava_ops.lower_budget,
            customer_id=CUSTOMER,
            campaign_id="5",
            daily_amount=20000,
        )
        self.assertEqual(result["to"], "20000 per day")
        self.assertEqual(self.last_amount(), 20_000_000_000)

        self.rows = [self.budget_row(20000)]
        reverted = self.apply(laava_ops.revert, change_id=result["change_id"])
        self.assertEqual(reverted["to"], "30000 per day")
        self.assertEqual(self.last_amount(), 30_000_000_000)
        with self.assertRaises(ToolError):
            laava_ops.revert(result["change_id"])

        log = json.loads(laava_ops.changes())
        self.assertEqual(log[0]["kind"], core.REVERT)
        self.assertNotIn("actor", log[0])

    def test_raise_and_shared_budget_are_rejected(self):
        for row, amount in (
            (self.budget_row(100), 200),
            (self.budget_row(100, count=2), 50),
        ):
            self.rows = [row]
            with self.assertRaises(ToolError):
                laava_ops.lower_budget(CUSTOMER, "5", amount)
        self.assertNotIn("CampaignBudgetService", self.services)


class TestDeploymentMount(unittest.IsolatedAsyncioTestCase):

    async def test_deployment_exposes_only_these_tools(self):
        config = ToolsConfig.load("laava_tools_config.yaml")
        server = FastMCP("deployment")
        with patch.object(ToolsConfig, "load", return_value=config):
            initialize_and_mount_tools(server)
        tools = {tool.name: tool for tool in await server.list_tools()}
        writes = {
            name
            for name, tool in tools.items()
            if tool.annotations.read_only_hint is not True
        }
        self.assertEqual(writes, set(laava_guard.LAAVA_WRITE_TOOLS))
        self.assertEqual(
            set(tools) - writes,
            {
                "customers_list_accessible_customers",
                "search_search",
                "metadata_get_resource_metadata",
                "ops_changes",
            },
        )
        for name in writes:
            properties = tools[name].parameters["properties"]
            self.assertIs(properties["validate_only"]["default"], True)
            self.assertIn("checksum", properties)

    async def test_default_config_does_not_mount_laava_tools(self):
        config = ToolsConfig.load("ads_mcp/tools_config.yaml")
        self.assertFalse(config.is_namespace_enabled("ops"))


if __name__ == "__main__":
    unittest.main()
