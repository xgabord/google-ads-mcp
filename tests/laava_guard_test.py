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

"""Tests for the LAAVA caller allow list and write kill switch."""

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastmcp.exceptions import AuthorizationError, ToolError

from ads_mcp import laava_guard
from ads_mcp.config import ToolsConfig

ALLOWED = frozenset({"owner@example.com"})


def _token(**claims):
    return SimpleNamespace(claims=claims)


def _guard(auth_required=True, allowed=ALLOWED, writes=False):
    return laava_guard.LaavaGuardMiddleware(
        auth_required=auth_required,
        allowed_emails=allowed,
        writes_enabled=writes,
    )


def _tool_context(tool=None, error=None, name="some_tool"):
    get_tool = AsyncMock(return_value=tool, side_effect=error)
    return SimpleNamespace(
        message=SimpleNamespace(name=name),
        fastmcp_context=SimpleNamespace(
            fastmcp=SimpleNamespace(get_tool=get_tool)
        ),
    )


def _tool(read_only):
    return SimpleNamespace(
        annotations=SimpleNamespace(read_only_hint=read_only)
    )


class TestParsing(unittest.TestCase):

    def test_parse_allowed_emails(self):
        self.assertEqual(
            laava_guard.parse_allowed_emails(" A@Example.com, ,b@example.com"),
            frozenset({"a@example.com", "b@example.com"}),
        )
        self.assertEqual(laava_guard.parse_allowed_emails(None), frozenset())
        self.assertEqual(laava_guard.parse_allowed_emails(""), frozenset())

    def test_only_true_enables_writes(self):
        for raw in ("true", " TRUE "):
            self.assertTrue(laava_guard.writes_enabled_from(raw))
        for raw in (None, "", "false", "1", "yes"):
            self.assertFalse(laava_guard.writes_enabled_from(raw))

    def test_caller_needs_verified_allow_listed_email(self):
        ok = laava_guard.is_allowed_caller
        for verified in (True, "true"):
            claims = {"email": "Owner@Example.com", "email_verified": verified}
            self.assertTrue(ok(claims, ALLOWED))
        for verified in (False, "false", None):
            claims = {"email": "owner@example.com", "email_verified": verified}
            self.assertFalse(ok(claims, ALLOWED))
        self.assertFalse(
            ok({"email": "x@example.com", "email_verified": True}, ALLOWED)
        )
        self.assertFalse(ok({"email_verified": True}, ALLOWED))
        self.assertFalse(ok(None, ALLOWED))

    def test_empty_allow_list_rejects_everyone(self):
        claims = {"email": "owner@example.com", "email_verified": True}
        self.assertFalse(laava_guard.is_allowed_caller(claims, frozenset()))


class TestDeploymentConfig(unittest.TestCase):

    def test_write_namespaces_are_disabled(self):
        config = ToolsConfig.load("laava_tools_config.yaml")
        self.assertFalse(config.is_namespace_enabled("labels"))
        self.assertFalse(config.is_namespace_enabled("assets"))
        for namespace in ("customers", "search", "metadata", "ops"):
            self.assertTrue(config.is_namespace_enabled(namespace))


class TestMiddleware(unittest.IsolatedAsyncioTestCase):

    async def _request(self, guard, token):
        call_next = AsyncMock(return_value="ok")
        with patch.object(laava_guard, "get_access_token", return_value=token):
            result = await guard.on_request(SimpleNamespace(), call_next)
        return result, call_next

    async def test_allowed_caller_passes(self):
        token = _token(email="owner@example.com", email_verified="true")
        result, _ = await self._request(_guard(), token)
        self.assertEqual(result, "ok")

    async def test_other_callers_are_rejected(self):
        for token in (
            None,
            _token(email="x@example.com", email_verified="true"),
        ):
            with self.assertRaises(AuthorizationError):
                await self._request(_guard(), token)

    async def test_stdio_mode_has_no_allow_list(self):
        result, _ = await self._request(_guard(auth_required=False), None)
        self.assertEqual(result, "ok")

    async def test_read_only_tool_runs_when_writes_disabled(self):
        call_next = AsyncMock(return_value="ok")
        result = await _guard().on_call_tool(
            _tool_context(_tool(True)), call_next
        )
        self.assertEqual(result, "ok")

    async def test_other_tools_are_blocked_when_writes_disabled(self):
        for context in (
            _tool_context(_tool(False)),
            _tool_context(_tool(None)),
            _tool_context(SimpleNamespace(annotations=None)),
            _tool_context(None),
            _tool_context(error=RuntimeError("lookup failed")),
        ):
            call_next = AsyncMock()
            with self.assertRaises(ToolError):
                await _guard().on_call_tool(context, call_next)
            call_next.assert_not_awaited()

    async def test_laava_write_tools_run_when_enabled(self):
        for name in laava_guard.LAAVA_WRITE_TOOLS:
            call_next = AsyncMock(return_value="ok")
            result = await _guard(writes=True).on_call_tool(
                _tool_context(_tool(False), name=name), call_next
            )
            self.assertEqual(result, "ok")

    async def test_other_write_tools_stay_blocked_when_enabled(self):
        for name in ("assets_create_asset", "labels_manage_labels", "ops_x"):
            call_next = AsyncMock()
            with self.assertRaises(ToolError):
                await _guard(writes=True).on_call_tool(
                    _tool_context(_tool(False), name=name), call_next
                )
            call_next.assert_not_awaited()

    async def test_laava_write_tools_are_blocked_when_disabled(self):
        call_next = AsyncMock()
        with self.assertRaises(ToolError):
            await _guard().on_call_tool(
                _tool_context(_tool(False), name="ops_pause"), call_next
            )
        call_next.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
