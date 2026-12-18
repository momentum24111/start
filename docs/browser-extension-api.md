# Browser Extension API

Technical integration notes for the `start` Browser Extension.

## Overview

Browser bookmarks enter `start` only through the companion Browser Extension:

```text
Browser
  → start Browser Extension
  → start API
  → normal start bookmark logic
```

There is **no** GitHub file, GitHub token, XBEL download, or server-side periodic sync.

Imported bookmarks become normal `start` bookmarks (`source: "browser-import"`) in **Unsorted**.

There is **no** two-way sync. `start` remains the source of truth for categories,
descriptions, organization, favorites, and metadata. Later browser edits to an already
processed bookmark are ignored.

## Authentication

```http
Authorization: Bearer <API_TOKEN>
```

- Configure tokens in `start`: Settings → Browser Extension → name + Generate token
- The plaintext token is shown **once**
- Any number of named tokens can exist at the same time, e.g. one per device
  (`Desktop`, `Handy`). Generating a token never invalidates the others
- `start` stores only SHA-256 hashes in `settings.json`
  (`browserExtension.tokens[]` with `id`, `label`, `tokenHash`, `tokenPrefix`,
  `createdAt`, `lastUsedAt`); a pre-multi-token `apiTokenHash` is migrated on read
- Revoking one token invalidates only that token

UI token admin endpoints (intended to stay behind Authelia / reverse-proxy auth):

- `GET /api/settings/browser-extension/tokens` – `{configured, tokens[]}` (labels and
  prefixes only)
- `POST /api/settings/browser-extension/tokens` – body `{"label": "Handy"}`, returns the
  plaintext token once
- `POST /api/settings/browser-extension/tokens/{id}/revoke` – revokes a single token
- `POST /api/settings/browser-extension/tokens/{id}/rename` – body `{"label": "Desktop"}`,
  changes only the label; the token value keeps working
- Legacy: `POST /api/settings/browser-extension/generate-token` (adds a token labelled
  `Browser`), `POST /api/settings/browser-extension/revoke-token` (revokes all),
  `GET /api/settings/browser-extension/status` (same shape as `/tokens`)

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

Max batch size: `5000`. Response includes per-item `results` for delete-after-import.

### Direct add (current page)

`POST /api/browser-extension/bookmarks/direct`

```json
{
  "installationId": "<INSTALLATION_ID>",
  "title": "Example",
  "url": "https://example.com"
}
```

Responses: `imported` or `already_exists`.

## Deduplication

Two separate identities:

| Concept | Key | Purpose |
|---------|-----|---------|
| Browser import identity | `installationId + browserBookmarkId` | Was this browser bookmark already processed? |
| start bookmark identity | normalized URL | Is this page already a start bookmark? |

Import order:

1. If the browser import identity is already in history → `already_imported` (no overwrite)
2. Else if the normalized URL already exists → link history (`linked_existing` internally), API still returns `already_imported`
3. Else create a new bookmark → `imported` + metadata enrichment

Multiple browser IDs (Edge, Firefox, different installations) may point at the same start bookmark.

### URL normalization (conservative)

Used only for deduplication:

- trim whitespace
- lowercase scheme and hostname
- drop default ports `:80` / `:443`
- treat empty path and `/` as identical

Not stripped in v1: query parameters, fragments, `www`, http↔https conversion.

## Import history

Stored in `app/data/browser_extension_imports.json` (included in normal JSON backups).

| Status | Meaning |
|--------|---------|
| `imported` | New start bookmark created |
| `linked_existing` | Browser ID linked to an already existing URL |
| `deleted_in_start` | Linked start bookmark was deleted; no re-import |
| `missing_in_browser` | Absent from a later full batch sync |

Deleting a start bookmark marks **all** history rows that reference that `bookmarkId` as `deleted_in_start`.

## Metadata enrichment

Only when a **new** start bookmark is created. Linking an existing URL does **not** reload metadata.

Uses the same logic as UI **Edit → Reload information**.

## Reverse proxy / Authelia

Allow Bearer access for:

```text
/api/browser-extension/*
```

Keep `/api/settings/browser-extension/*` behind normal UI authentication.

## Legacy note

Older installs may still have a leftover `app/data/browser_sync.json` from the removed
GitHub/XBEL sync. It is unused and can be deleted manually. `start` never deletes it
automatically.

## Security notes

- Never put the API token in URL query parameters
- Never commit real tokens
- Example placeholder: `<API_TOKEN>`
- Metadata fetching requests arbitrary URLs server-side (same as “Reload information”)
