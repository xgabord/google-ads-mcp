# LAAVA Google Ads MCP on xCloud (Docker + Nginx)

## Scope
This fork adds xCloud deployment configuration to the official Google Ads MCP.
The server is read only by default: `docker-compose.yml` selects
`laava_tools_config.yaml`, which leaves the upstream `labels` and
`assets` write tools unmounted, and the LAAVA guard blocks every tool that is
not annotated as read only unless writes are switched on (see below).

## Access guard (`ads_mcp/laava_guard.py`)
Active whenever the OAuth client variables are set (the HTTP deployment).

| Variable | Meaning |
| --- | --- |
| `GOOGLE_ADS_MCP_ALLOWED_EMAILS` | Required. Comma separated Google accounts that may use the server. The e-mail must be verified by Google. Empty means nobody. |
| `ADS_WRITE_ENABLED` | Only `true` allows the LAAVA write tools. Default `false`. Upstream write tools stay blocked either way. |
| `ADS_WRITE_CUSTOMER_IDS` | Comma separated accounts that may be changed. Default empty: none. |
| `ADS_CHANGE_LOG_PATH` | Change log file, set by `docker-compose.yml` on the persistent volume. |

## Write tools (`ads_mcp/tools/laava_ops.py`)
| Tool | What it does |
| --- | --- |
| `ops_pause` | Pauses an enabled campaign, ad group, asset group or ad. |
| `ops_lower_budget` | Lowers a campaign's own daily budget. No raising, no shared or total budgets. |
| `ops_revert` | Restores the previous value of a change made here: within 24 hours, once, and only if the value was not changed since. This can enable an entity or raise a budget back. |
| `ops_changes` | Read only: lists the change log. |

Every write takes two calls. `validate_only=True` (default) runs a Google Ads
dry run and returns the old and new value with a `checksum` that only this
server can issue. `validate_only=False` applies it once, within 15 minutes, if
the same user sends the same parameters and the account value is unchanged.
The change is logged as `pending` before it is sent, so nothing is applied
without a log entry.

**Limit:** the second call is made by the same client as the first. The
approval between them is the user's confirmation in the chat; the server does
not verify it. That is why this phase only reduces spend (plus revert).

**Before redeploying:** add `GOOGLE_ADS_MCP_ALLOWED_EMAILS` to the xCloud
Environment File. Docker Compose refuses to start without it.

**After deploying:** run `customers_list_accessible_customers` from the
allowed account, then confirm that a different Google account is rejected.

## Prerequisites
- Google Cloud project `laava-marketing-mcp` with Google Ads API enabled and
  sufficient access to production Google Ads accounts (Explorer or higher).
- Google Auth Platform OAuth client of type **Web application** with the
  approved redirect URI `https://ads-mcp.laava.hu/auth/callback`.
- The Google account used to sign in must have access to LAAVA Google Ads.
- xCloud **Docker + Nginx** server (the existing LAAVA AI v2 Nginx managed
  server does not support xCloud-managed Python/Docker Git deployments).
- Domain `ads-mcp.laava.hu` mapped to the selected xCloud server, with HTTPS.

## xCloud deployment
1. Add a Docker + Nginx server in xCloud (requires separate server approval
   if no such server currently exists).
2. **New Site > Deploy via Git**.
3. Repository: `https://github.com/xgabord/google-ads-mcp`, branch
   `deploy/xcloud-docker`.
4. Deploy method: Docker Compose, filename `docker-compose.yml`.
5. Public domain: `ads-mcp.laava.hu`. Primary web port: `8080`.
6. In xCloud's private Environment File settings, enter the variables from
   `.env.example` and actual OAuth client values. Never commit any
   production values to Git, and never send secrets in chat.
7. Generate two *different*, high-entropy secrets on a trusted machine for
   `GOOGLE_ADS_MCP_JWT_SIGNING_KEY` and
   `GOOGLE_ADS_MCP_STORAGE_ENCRYPTION_KEY`. Keep them stable across redeploys.
8. Deploy. Confirm the HTTPS address and connect an OAuth-capable MCP client
   to `https://ads-mcp.laava.hu/mcp`.
9. Log in with the authorized Google Ads user; test
   `customers_list_accessible_customers` and then a read-only GAQL query
   for LAAVA (`7424587400`).
10. Restrict access, set monitoring, and complete an authenticated MCP security
    audit before adding any write-capable tools.

## OAuth persistence
The named Docker volume `google_ads_mcp_oauth` persists the encrypted
FastMCP OAuth state across container replacements. Keep the encryption and
JWT-signing keys stable and protected. The service is bound to
`127.0.0.1:8080` on the Docker host; the public endpoint uses xCloud Nginx
with TLS.

## OAuth testing limitation
External Google OAuth consent apps in *Testing* may issue refresh tokens that
expire after seven days for requested scopes beyond basic identity. Review
the consent screen's production / verification requirements separately from
Google Ads API access before relying on a long-lived connection.
