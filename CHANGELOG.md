# Changelog

All notable changes to Start are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and the project uses [Semantic Versioning](https://semver.org/).

## [2.4.0] - 2026-12-18

### Added

- Mobile sidebar follows the finger: swiping from the left edge drags the menu in from
  the left side by side with the touch, and swiping left closes it again. The backdrop
  fades with the drag progress; releasing past the middle or flicking opens/closes.
  Vertical scrolling inside the menu and the rest of the page is unaffected.

## [2.3.0] - 2026-12-18

### Added

- Tokens can be renamed at any time (Rename next to Disable on each entry). The token
  value stays valid; only the label changes.
- "Generate token" now sits directly next to the name field, so it is obvious that the
  name is entered first.

## [2.2.0] - 2026-12-18

### Added

- Multiple named browser-extension tokens. Each device (desktop, phone, ...) gets its own
  token with a label, prefix, creation time, last-used time and individual revoke.
  Creating a token no longer invalidates existing ones; an existing single token is
  migrated automatically.
- Settings rows stack on small screens: the label sits above the control and the control
  spans the full width. Token action buttons share a row instead of stacking.

### Fixed

- Deploy keeps the shared data directory as a single symlink. Previously each release
  linked `config.json` and `settings.json` individually; the app writes atomically
  (temp file plus `rename`), which replaces a file symlink with a real file. Releases
  then drifted apart and a deploy could serve older data.

## [2.1.0] - 2026-12-04

### Added

- MCP server at `/mcp` (JSON-RPC 2.0 over HTTP) in the same FastAPI process.
- Agent access panel in the settings with MCP address, token, copy buttons and a
  ready-made client configuration (JSON and `claude mcp add`).
- Named agent tokens with one-time plaintext reveal, prefix, creation time,
  last-used time and individual revoke.
- 16 MCP tools covering overview, categories, bookmarks, services, settings and a
  full-config replacement; `add_service` links a new self-hosted service with
  category, metadata and cached favicon in one call.
- `docs/mcp-api.md` with protocol, tools, security notes and reverse-proxy setup.
- Tests for authentication, token lifecycle, tool calls, destructive confirmations
  and secret isolation (`tests/test_mcp.py`).

### Changed

- The favicon download logic is shared between the UI endpoint and the MCP server.
- Settings responses expose the public agent-token list (labels and prefixes only).
- Application version is now `2.1.0`.

### Security

- Agent tokens are stored as SHA-256 hashes; plaintext is never persisted.
- `PUT /api/settings` ignores `agentAccess`, so saving settings cannot erase tokens.
- MCP tools cannot read or manage tokens; token management stays in the UI.