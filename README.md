# Start

![Python](https://img.shields.io/badge/python-3.11+-blue)
![FastAPI](https://img.shields.io/badge/backend-FastAPI-009688)
![Frontend](https://img.shields.io/badge/frontend-Vanilla_JS-f7df1e)
![License](https://img.shields.io/badge/license-MIT-blue.svg)

Minimal, extremely fast self hosted start page for homelabs, infrastructure and personal services.

No cloud.  
No database.  
No external CDNs.  
Just FastAPI + Vanilla JS.

---

## Screenshots

### Dashboard

![Dashboard](docs/screenshots/startpage.jpeg)

### Settings

![Settings](docs/screenshots/settings.jpeg)

---

## Features

- Extremely fast local dashboard
- Modern responsive interface
- Fully local without cloud services
- Freely organize categories and services
- Drag and drop for categories and services
- Touch support with long press
- Light and dark theme
- Multi language support
- Local favicon cache
- Automatic JSON persistence
- Automatic backups on changes
- No database required
- No external frameworks
- Vanilla JavaScript frontend
- FastAPI backend
- Live settings without reload
- Adjustable category accent strength
- Adjustable element sizes
- Mobile optimized
- MCP server for AI agents
- Named API tokens with one-time reveal
- Agent access panel with copy buttons and ready-made client config

---

## Philosophy

Start is intentionally simple.

- No user management
- No database
- No cloud dependencies
- No external APIs
- No tracking services
- No unnecessary frameworks

Everything runs locally, directly and extremely fast.

---

## Architecture

```text
Browser / Browser Extension / AI Agent (MCP)
   ↓
FastAPI Backend
   ↓
JSON Configuration
   ↓
Local Favicon Cache
```

### Backend

- FastAPI
- Python
- JSON persistence

### Frontend

- HTML
- CSS
- Vanilla JavaScript

### Storage

- `app/data/config.json`
- `app/data/settings.json`
- `app/data/browser_extension_imports.json`

### Browser Integration

The browser is not the leading instance. It is only a collection tool for new bookmarks.

```text
Browser
  → start Browser Extension
  → start API
```

`start` owns categories, descriptions, organization, favorites, and metadata.
Browser changes to already imported bookmarks are not synced back into `start`.

There is no GitHub/XBEL server sync.

The extension is its own repository:
**[momentum24111/start-browser-extension](https://github.com/momentum24111/start-browser-extension)**
— Manifest V3 for Edge, Chrome and Firefox, with screenshots, store texts and the privacy policy.

### Agent Access (MCP)

Start runs a Model Context Protocol server on the same FastAPI process at `/mcp`.
Create a named token in **Settings → Agent access**, copy the address and the token,
and paste the ready-made client configuration into an MCP-capable agent.

The token acts with the same rights as the person using the dashboard: it can read,
create, change and delete categories and bookmarks, and change settings. Token
management itself is UI-only; an agent cannot create new tokens or read token hashes.
Every write creates a backup first, and destructive tools require `confirm=true`.

```text
AI Agent
  → POST /mcp (Bearer token)
  → FastAPI (JSON-RPC 2.0)
  → app/data/config.json
```

See [docs/mcp-api.md](docs/mcp-api.md) for the protocol, the tools and security notes.
---

## Installation

### Start directly

```bash
pip install -r requirements.txt
python app.py
```

Afterwards available at:

```text
http://127.0.0.1:8080
```

---

## Project Structure

```text
app/
├── data/
│   ├── config.json
│   ├── settings.json
│   └── backups/
├── static/
│   ├── css/
│   ├── js/
│   ├── themes/
│   ├── languages/
│   └── assets/
├── app.py
└── mcp.py
```

---

## Features in Detail

### Categories

- Freely configurable
- Selectable colors
- Expand and collapse support
- Drag and drop sorting
- Responsive grid layout

### Services

- Local or external URLs
- Automatic favicon detection
- Local favicon cache
- Drag and drop
- Open in current or new tab

### Settings

- Live theme switching
- Live language switching
- Adjustable category accent strength
- Adjustable element sizes
- Restart application directly from the UI
- Browser Extension API token management
- Agent access with named MCP tokens, copy buttons and client configuration

### Browser Extension

Bookmarks are imported exclusively through the companion Browser Extension and the
Bearer-token API. Duplicate detection uses browser import history plus normalized URL
matching, so the same page from Edge and Firefox becomes one `start` bookmark.

See [docs/browser-extension-api.md](docs/browser-extension-api.md).
The extension itself lives in
[momentum24111/start-browser-extension](https://github.com/momentum24111/start-browser-extension).

### Agent Access (MCP)

The MCP server speaks JSON-RPC 2.0 over HTTP POST at `/mcp`, authenticated with a
bearer token. Tokens are stored as SHA-256 hashes in `settings.json`; the plaintext
is shown exactly once, right after creation. Each token has a label and its own
revoke button, so an agent on a laptop can be cut off without touching the token
used elsewhere.

The agent sees the same data as the dashboard and works with the same rights. It
can link a new self-hosted service in one call (`add_service`), including category,
page metadata and a cached favicon. See [docs/mcp-api.md](docs/mcp-api.md).

---

## Mobile Ready

Start works fully on:

- Desktop
- Tablet
- Smartphone

including:

- Touch drag and drop
- Long press support
- Responsive layout
- Mobile friendly interaction

---

## Data Safety

Local files containing potentially private data are excluded from version control:

```text
app/data/config.json
app/data/settings.json
app/data/browser_extension_imports.json
app/data/backups/
app/static/assets/favicon-cache/
```

After upgrading from older versions, a leftover `app/data/browser_sync.json` from the
removed GitHub/XBEL sync may still exist. It is unused and can be deleted manually.
---

## Why Start?

Many dashboards are:
- too heavy
- framework overloaded
- cloud dependent
- unnecessarily complex

Start intentionally follows a different approach:

- local
- fast
- minimal
- direct
- low maintenance

---

## License

MIT License