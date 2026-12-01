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

"""LAAVA deployment guard: caller allow list and a write kill switch.

Both checks run on the server, so an MCP client or model cannot turn them off.

* ``GOOGLE_ADS_MCP_ALLOWED_EMAILS``: comma separated Google account e-mail
  addresses that may use the server when OAuth is enabled. An empty list
  rejects every request.
* ``ADS_WRITE_ENABLED``: only the value ``true`` allows the LAAVA write tools
  (``LAAVA_WRITE_TOOLS``). Anything else, including unset, blocks them. Any
  other tool that is not annotated as read only is always blocked.
"""

import logging
import os
from collections.abc import Mapping
from typing import Any

from fastmcp.exceptions import AuthorizationError, ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware

logger = logging.getLogger(__name__)

ALLOWED_EMAILS_ENV = "GOOGLE_ADS_MCP_ALLOWED_EMAILS"
WRITE_ENABLED_ENV = "ADS_WRITE_ENABLED"

ACCESS_DENIED_MESSAGE = (
    "Access denied: this Google account is not allowed to use this server."
)
WRITES_DISABLED_MESSAGE = (
    "Write tools are disabled on this server. Only read only tools can run."
)
NOT_APPROVED_MESSAGE = "This tool is not an approved write tool on this server."

# The only write tools that ADS_WRITE_ENABLED can unlock. Upstream write tools
# have no LAAVA limits, so they stay blocked even if somebody mounts them.
LAAVA_WRITE_TOOLS = frozenset({"ops_pause", "ops_lower_budget", "ops_revert"})


def parse_allowed_emails(raw: str | None) -> frozenset[str]:
    """Parses a comma separated e-mail list into normalized addresses."""
    if not raw:
        return frozenset()
    return frozenset(
        part.strip().lower() for part in raw.split(",") if part.strip()
    )


def writes_enabled_from(raw: str | None) -> bool:
    """Returns True only for an explicit ``true`` value."""
    return (raw or "").strip().lower() == "true"


def is_allowed_caller(
    claims: Mapping[str, Any] | None, allowed_emails: frozenset[str]
) -> bool:
    """Checks that the token carries a verified, allow listed e-mail."""
    if not claims:
        return False
    email = claims.get("email")
    if not isinstance(email, str):
        return False
    # Google's tokeninfo endpoint returns the strings "true" / "false", the
    # userinfo endpoint returns booleans. "false" must not count as verified.
    if str(claims.get("email_verified")).strip().lower() != "true":
        return False
    return email.strip().lower() in allowed_emails


class LaavaGuardMiddleware(Middleware):
    """Enforces the caller allow list and the write kill switch."""

    def __init__(
        self,
        *,
        auth_required: bool,
        allowed_emails: frozenset[str],
        writes_enabled: bool,
    ):
        self.auth_required = auth_required
        self.allowed_emails = allowed_emails
        self.writes_enabled = writes_enabled
        if auth_required and not allowed_emails:
            logger.error(
                "%s is empty: every authenticated request will be rejected.",
                ALLOWED_EMAILS_ENV,
            )

    @classmethod
    def from_env(cls, *, auth_required: bool) -> "LaavaGuardMiddleware":
        return cls(
            auth_required=auth_required,
            allowed_emails=parse_allowed_emails(
                os.environ.get(ALLOWED_EMAILS_ENV)
            ),
            writes_enabled=writes_enabled_from(
                os.environ.get(WRITE_ENABLED_ENV)
            ),
        )

    def _authorize_caller(self) -> None:
        if not self.auth_required:
            return
        token = get_access_token()
        claims = getattr(token, "claims", None)
        if not is_allowed_caller(claims, self.allowed_emails):
            # The address itself is deliberately not logged.
            logger.warning("Rejected a request from a non allow listed caller.")
            raise AuthorizationError(ACCESS_DENIED_MESSAGE)

    async def on_request(self, context: Any, call_next: Any) -> Any:
        self._authorize_caller()
        return await call_next(context)

    async def on_call_tool(self, context: Any, call_next: Any) -> Any:
        if not await self._is_read_only(context):
            if not self.writes_enabled:
                raise ToolError(WRITES_DISABLED_MESSAGE)
            if context.message.name not in LAAVA_WRITE_TOOLS:
                raise ToolError(NOT_APPROVED_MESSAGE)
        return await call_next(context)

    async def _is_read_only(self, context: Any) -> bool:
        """True only if the tool is explicitly read only.

        An unknown tool, a missing annotation or a lookup error count as not
        read only.
        """
        read_only = False
        try:
            tool = await context.fastmcp_context.fastmcp.get_tool(
                context.message.name
            )
            annotations = getattr(tool, "annotations", None)
            read_only = getattr(annotations, "read_only_hint", None) is True
        except Exception:  # fail closed
            logger.warning("Could not resolve a tool; treating it as write.")
        return read_only
