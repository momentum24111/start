# MCP API

Start ships a Model Context Protocol server. It runs in the same FastAPI process as
the dashboard — one container, one JSON store, one deployment. There is no second
service and no database.

## Connect

1. Open **Settings → Agent access**.
2. Create a named token (for example `Hermes`). The plaintext token is shown once,
   next to the address, with a copy button for each value.
3. Paste the ready-made client configuration into the agent, or use the address and
   token directly.

```text
URL:   https://<your-start-host>/mcp
Auth:  Authorization: Bearer stmc_...
```

The **Agent configuration** block contains both a JSON snippet and a
`claude mcp add` command. Any MCP client that supports remote HTTP servers works.

## Token management

Tokens are managed in the settings UI. The endpoints below are UI endpoints: they
are protected by whatever protects the dashboard (reverse proxy auth, VPN, LAN),
not by the agent token itself.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/settings/agent-access` | Address plus token list (labels, prefixes, timestamps — never hashes) |
| `POST` | `/api/settings/agent-access/tokens` | Create a token: `{"label": "Hermes"}` |
| `POST` | `/api/settings/agent-access/tokens/{id}/revoke` | Revoke one token immediately |

Each token is stored as a SHA-256 hash in `app/data/settings.json`:

```json
"agentAccess": {
  "tokens": [
    {
      "id": "a1b2c3d4",
      "label": "Hermes",
      "tokenHash": "sha256:…",
      "tokenPrefix": "stmc_AbCdEf…",
      "createdAt": "2026-12-04T10:00:00Z",
      "lastUsedAt": "2026-12-04T10:05:00Z"
    }
  ]
}
```

`lastUsedAt` is written at most once every 30 seconds per token. Tokens are 256-bit
random values (`secrets.token_urlsafe(32)`) and are compared in constant time.

## Protocol

JSON-RPC 2.0 over HTTP POST. Responses are JSON — no SSE, no session state, no
batch requests.

| Request | Response |
| --- | --- |
| `initialize` | negotiated `protocolVersion`, `capabilities.tools.listChanged = false`, `serverInfo` |
| `notifications/initialized` | `202` with an empty body |
| `ping` | `{}` |
| `tools/list` | every tool with its JSON Schema |
| `tools/call` | `content` (text) plus `structuredContent` (the same object) |

Supported protocol versions: `2025-06-18`, `2025-03-26`, `2024-11-05`. Without a
valid bearer token the endpoint answers `401` with `UNAUTHENTICATED`.

A tool failure is not a protocol error: `tools/call` answers with `isError: true`
and a stable code (`CONFIRM_REQUIRED`, `CATEGORY_NOT_FOUND`, `BOOKMARK_NOT_FOUND`,
`PROTECTED_CATEGORY`, …). Unknown tools and methods are JSON-RPC errors.

## Tools

| Tool | Effect |
| --- | --- |
| `get_overview` | Counts, categories, navigation and settings |
| `list_categories` | Homepage and navigation categories with bookmark counts |
| `list_bookmarks` | Filter by category, free text or favorites |
| `get_bookmark` | One bookmark by id |
| `create_bookmark` | Create a bookmark, optionally fetching metadata and favicon |
| `add_service` | Shortcut for linking a service: bookmark + category + metadata + favicon |
| `update_bookmark` | Change selected fields, including category assignment and favorite |
| `delete_bookmark` | Delete a bookmark (`confirm=true`) |
| `create_category` | Create a homepage category |
| `update_category` | Rename, recolor, resize or retype a category |
| `delete_category` | Delete a category, optionally moving its bookmarks (`confirm=true`) |
| `move_bookmarks` | Add, replace or remove a category assignment |
| `reorder_bookmarks` | Put the given bookmarks first, in order |
| `get_settings` | Theme, language, element size, shortcuts — no secrets |
| `update_settings` | Change theme, language, element size, accent strength |
| `replace_config` | Replace the whole configuration for navigation/section edits (`confirm=true`) |

`add_service` is the intended path for a newly installed service:

```bash
curl -s https://<your-start-host>/mcp \
  -H "Authorization: Bearer stmc_..." \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {
      "name": "add_service",
      "arguments": {
        "url": "http://10.0.10.60:3000",
        "title": "Uptime Kuma",
        "category": "Monitoring"
      }
    }
  }'
```

The tool creates the category if it does not exist, fetches the page title and
description, caches the favicon and writes the bookmark. The response contains the
created bookmark and its category.

## Security

- A token has the same rights as the dashboard user: read, create, update, delete,
  and settings. There is no read-only scope.
- Token management is UI-only. An agent cannot create, list or revoke tokens, and
  `get_settings` never returns token hashes or the browser-extension token.
- Every config write creates a backup under `app/data/backups/` before saving.
- Destructive tools require `confirm=true`; deleting the quick-access category is
  refused.
- `PUT /api/settings` ignores `agentAccess` from the client, so a settings save
  cannot overwrite or drop stored hashes.
- The plaintext token is returned exactly once, from the create endpoint. It is not
  written to logs or to the config file.

## Reverse proxy

The dashboard is usually behind a reverse proxy. That proxy must forward `/mcp` to
the app unchanged, while it may keep its own authentication for the UI and the
`/api/settings/*` endpoints. A proxy that answers `/mcp` itself (for example with a
SPA fallback) makes the endpoint unreachable even though the server is running.

Example for Caddy:

```caddyfile
handle /mcp* {
    reverse_proxy 10.0.10.43:8080
}
```

The app answers `POST /mcp` itself; the proxy must not require the UI session for
this path. The bearer token is the only credential for the agent.

## Limits

- One process, file-based JSON. Concurrent writers are serialized by the app lock;
  a multi-instance deployment is not supported.
- No SSE and no server-initiated messages. `tools/list` is static.
- Bookmarks are limited by the same batch rules as the UI; `list_bookmarks` returns
  at most 500 entries per call and reports `truncated`.