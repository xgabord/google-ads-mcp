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

"""Checks that the server registers the LAAVA guard for OAuth deployments."""

import importlib
import os
import unittest
from unittest.mock import patch

from ads_mcp.laava_guard import LaavaGuardMiddleware


def _guards(server):
    return [
        mw for mw in server.middleware if isinstance(mw, LaavaGuardMiddleware)
    ]


class TestGuardWiring(unittest.TestCase):

    def test_stdio_server_has_no_guard(self):
        with patch.dict(os.environ, {}, clear=True):
            import ads_mcp.coordinator as coord

            coord = importlib.reload(coord)
            self.assertEqual(_guards(coord.mcp), [])

    @patch("fastmcp.server.auth.providers.google.GoogleProvider")
    def test_oauth_server_has_read_only_guard(self, _mock_provider):
        env = {
            "GOOGLE_ADS_MCP_OAUTH_CLIENT_ID": "dummy_client_id",
            "GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET": "dummy_client_secret",
            "GOOGLE_ADS_MCP_STORAGE_TYPE": "memory",
            "GOOGLE_ADS_MCP_ALLOWED_EMAILS": "owner@example.com",
        }
        import ads_mcp.coordinator as coord

        self.addCleanup(lambda: importlib.reload(coord))
        with patch.dict(os.environ, env, clear=True):
            reloaded = importlib.reload(coord)
            guards = _guards(reloaded.mcp)

        self.assertEqual(len(guards), 1)
        self.assertTrue(guards[0].auth_required)
        self.assertFalse(guards[0].writes_enabled)
        self.assertEqual(
            guards[0].allowed_emails, frozenset({"owner@example.com"})
        )


if __name__ == "__main__":
    unittest.main()
