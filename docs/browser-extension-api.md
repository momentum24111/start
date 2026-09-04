# Browser Extension API

Technical integration notes for the `start` Browser Extension.

## Overview

The extension sends browser bookmarks to `start` over a dedicated API.
Imported bookmarks become normal `start` bookmarks (`source: "browser-import"`) in **Unsorted**.

There is **no** two-way sync. `start` remains the source of truth.

The existing GitHub/XBEL browser sync remains available in parallel. Its import history
(`browser_sync.json`) uses different IDs and is **not** merged with extension IDs, because
XBEL bookmark IDs are not reliably mappable to `installationId + browserBookmarkId`.

## Authentication

```http
Authorization: Bearer <API_TOKEN>
```

- Configure the token in `start`: Settings → Integrations → Browser Extension → Generate token
- The plaintext token is shown **once**
- `start` stores only a SHA-256 hash in `settings.json` (`browserExtension.apiTokenHash`)
- Token rotation invalidates the previous token

UI token admin endpoints (intended to stay behind Authelia / reverse-proxy auth):

- `POST /api/settings/browser-extension/generate-token`
- `POST /api/settings/browser-extension/revoke-token`
- `GET /api/settings/browser-extension/status`

## Endpoints

Base URL: `https://<START_HOST>`

### Status

`GET /api/browser-extension/status`

```json
{
  "success": true,
  "application": "start",
  "apiVersion": 1
}
```

### Import one bookmark

`POST /api/browser-extension/bookmarks`

```json
{
  "installationId": "<INSTALLATION_ID>",
  "browser": "firefox",
  "browserBookmarkId": "203",
  "title": "Example",
  "url": "https://example.com"
}
```

Responses:

```json
{ "status": "imported", "bookmarkId": "<START_BOOKMARK_ID>" }
```

```json
{ "status": "already_imported", "bookmarkId": "<START_BOOKMARK_ID>" }
```

Identity key: `installationId + browserBookmarkId`  
Changes in the browser (title/URL) do **not** overwrite existing `start` bookmarks.

### Batch sync

`POST /api/browser-extension/bookmarks/sync`

```json
{
  "installationId": "<INSTALLATION_ID>",
  "browser": "firefox",
  "bookmarks": [
    {
      "browserBookmarkId": "203",
      "title": "Example",
      "url": "https://example.com"
    }
  ]
}
```

Max batch size: `5000`.

Response includes per-item `results` for delete-after-import.

Bookmarks previously imported for the same `installationId` but missing from the batch
may be marked `missing_in_browser` in the import history. Status `deleted_in_start` is never
overwritten by `missing_in_browser`.

### Direct add (current page)

`POST /api/browser-extension/bookmarks/direct`

```json
{
  "installationId": "<INSTALLATION_ID>",
  "title": "Example",
  "url": "https://example.com"
}
```

Responses: `imported` or `already_exists` (URL match against existing bookmarks).

## Import history

Stored in `app/data/browser_extension_imports.json` (included in normal JSON backups).

Statuses:

| Status | Meaning |
|--------|---------|
| `imported` | Successfully imported |
| `deleted_in_start` | Bookmark deleted in `start`; will not be re-imported |
| `missing_in_browser` | No longer present in a full batch sync |

## Metadata enrichment

Every newly created extension bookmark triggers the same logic as UI
**Edit → Reload information** (`POST /api/bookmark-metadata` / `collect_bookmark_metadata`).

Enrichment runs in a small background worker pool after the import is committed.
Metadata failures are logged and do **not** roll back the bookmark.

## Reverse proxy / Authelia

The web UI may stay behind Authelia. The extension uses Bearer tokens and should call
`start` directly for:

```text
/api/browser-extension/*
```

Example (placeholder only): allow this path without Authelia session auth on
`https://<START_HOST>`, while keeping `/api/settings/browser-extension/*` protected by the
normal UI authentication.

## CORS

Browser extension background scripts typically do not require permissive CORS.
`start` does **not** enable `Access-Control-Allow-Origin: *`.

## SSRF note

Metadata fetching requests arbitrary page URLs server-side (same as the existing
“Reload information” feature). There is currently no private-IP blocklist. Expose the
extension API only on trusted networks / behind appropriate access controls.

## Security notes

- Never put the API token in URL query parameters
- Never commit real tokens
- Example placeholder: `<API_TOKEN>`
