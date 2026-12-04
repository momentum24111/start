"""MCP server tests.

Run from the repository root:
  python -m pytest tests/test_mcp.py -q
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app as start_app


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    backups = data_dir / "backups"
    backups.mkdir()

    config = {
        "schemaVersion": 2,
        "categories": [
            {"id": "quick_access", "role": "quick_access", "name": "Quick access", "icon": "flash", "slots": 1},
            {"id": "infra", "name": "Infrastructure", "icon": "server", "slots": 1},
        ],
        "sidebarCategories": [],
        "bookmarks": [],
        "categoryBookmarkOrder": {"quick_access": [], "infra": []},
        "sidebarCategoryBookmarkOrder": {},
        "navSections": {},
        "navSectionOrder": {},
    }
    settings = {
        "theme": "dark",
        "language": "en",
        "browserExtension": {"apiTokenHash": "", "apiTokenPrefix": "", "createdAt": None},
        "agentAccess": {"tokens": []},
    }
    (data_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (data_dir / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    (data_dir / "config.example.json").write_text(json.dumps(config), encoding="utf-8")
    (data_dir / "settings.example.json").write_text(json.dumps(settings), encoding="utf-8")
    (data_dir / "browser_extension_imports.example.json").write_text(
        json.dumps({"imports": {}}), encoding="utf-8"
    )

    monkeypatch.setattr(start_app, "DATA_DIR", data_dir)
    monkeypatch.setattr(start_app, "BACKUP_DIR", backups)
    monkeypatch.setattr(start_app, "CONFIG_FILE", data_dir / "config.json")
    monkeypatch.setattr(start_app, "SETTINGS_FILE", data_dir / "settings.json")
    monkeypatch.setattr(start_app, "CONFIG_EXAMPLE", data_dir / "config.example.json")
    monkeypatch.setattr(start_app, "SETTINGS_EXAMPLE", data_dir / "settings.example.json")

    async def fake_metadata(url: str) -> dict:
        return {
            "ok": True,
            "title": "Fetched Title",
            "description": "Fetched Description",
            "image": "https://example.com/preview.png",
            "imageSource": "og_image",
            "domain": "example.com",
        }

    async def fake_favicon(url: str) -> dict:
        return {
            "path": "/static/assets/favicon-cache/test.ico",
            "sourceUrl": "https://example.com/favicon.ico",
        }

    deps = start_app.mcp_server.RUNTIME["deps"]
    monkeypatch.setattr(deps, "metadata", fake_metadata)
    monkeypatch.setattr(deps, "favicon", fake_favicon)

    with TestClient(start_app.app) as test_client:
        yield test_client, data_dir


def _generate_token(client: TestClient, label: str = "Hermes") -> dict:
    response = client.post("/api/settings/agent-access/tokens", json={"label": label})
    assert response.status_code == 200, response.text
    return response.json()


def _rpc(client: TestClient, token: str, method: str, params: dict | None = None, rid: int = 1):
    return client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {token}"},
        json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}},
    )


def _call(client: TestClient, token: str, name: str, arguments: dict | None = None) -> dict:
    response = _rpc(client, token, "tools/call", {"name": name, "arguments": arguments or {}})
    assert response.status_code == 200, response.text
    body = response.json()
    assert "result" in body, body
    return body["result"]


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_requires_bearer_token(client):
    test_client, _ = client
    response = _rpc(test_client, "", "initialize")
    assert response.status_code == 401
    assert response.json()["error"]["data"]["code"] == "UNAUTHENTICATED"

    response = test_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert response.status_code == 401


def test_initialize_and_tool_list(client):
    test_client, _ = client
    token = _generate_token(test_client)["token"]

    response = _rpc(
        test_client,
        token,
        "initialize",
        {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test"}},
    )
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"]["name"] == "start"
    assert result["capabilities"]["tools"]["listChanged"] is False

    response = test_client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {token}"},
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert response.status_code == 202

    tools = _rpc(test_client, token, "tools/list").json()["result"]["tools"]
    names = {tool["name"] for tool in tools}
    assert {"get_overview", "add_service", "create_bookmark", "delete_bookmark", "update_settings"} <= names
    assert all(tool["inputSchema"]["type"] == "object" for tool in tools)


def test_add_service_creates_category_and_bookmark(client):
    test_client, data_dir = client
    token = _generate_token(test_client)["token"]

    result = _call(
        test_client,
        token,
        "add_service",
        {"url": "http://10.0.0.5:2283", "title": "Immich", "category": "Media"},
    )
    assert result["isError"] is False
    payload = result["structuredContent"]
    assert payload["created"] is True
    assert payload["bookmark"]["title"] == "Immich"
    assert payload["bookmark"]["image"] == "https://example.com/preview.png"
    assert payload["category"]["name"] == "Media"

    config = _read_json(data_dir / "config.json")
    category = next(entry for entry in config["categories"] if entry["name"] == "Media")
    bookmark = next(entry for entry in config["bookmarks"] if entry["title"] == "Immich")
    assert category["id"] in bookmark["categoryIds"]
    assert bookmark["id"] in config["categoryBookmarkOrder"][category["id"]]
    assert (data_dir / "backups").exists()


def test_create_bookmark_favorite_and_search(client):
    test_client, _ = client
    token = _generate_token(test_client)["token"]

    created = _call(
        test_client,
        token,
        "create_bookmark",
        {
            "url": "https://home.example.com",
            "title": "Home Assistant",
            "category": "Infrastructure",
            "favorite": True,
        },
    )["structuredContent"]["bookmark"]
    assert created["favorite"] is True
    assert "favorites" in created["sidebarCategoryIds"]

    found = _call(
        test_client, token, "list_bookmarks", {"query": "assistant"}
    )["structuredContent"]
    assert found["count"] == 1
    assert found["items"][0]["id"] == created["id"]

    by_category = _call(
        test_client, token, "list_bookmarks", {"category": "infra"}
    )["structuredContent"]
    assert by_category["count"] == 1


def test_delete_bookmark_requires_confirm(client):
    test_client, _ = client
    token = _generate_token(test_client)["token"]

    bookmark = _call(
        test_client,
        token,
        "create_bookmark",
        {"url": "https://example.org", "title": "Example"},
    )["structuredContent"]["bookmark"]

    refused = _call(test_client, token, "delete_bookmark", {"id": bookmark["id"]})
    assert refused["isError"] is True
    assert refused["structuredContent"]["error"]["code"] == "CONFIRM_REQUIRED"

    deleted = _call(
        test_client, token, "delete_bookmark", {"id": bookmark["id"], "confirm": True}
    )
    assert deleted["isError"] is False
    assert deleted["structuredContent"]["deleted"] is True

    remaining = _call(test_client, token, "list_bookmarks")["structuredContent"]
    assert remaining["count"] == 0


def test_settings_do_not_leak_tokens(client):
    test_client, _ = client
    token = _generate_token(test_client)["token"]

    settings = _call(test_client, token, "get_settings")["structuredContent"]
    assert "agentAccess" not in settings
    assert "browserExtension" not in settings
    assert settings["theme"] == "dark"

    updated = _call(test_client, token, "update_settings", {"theme": "light"})
    assert updated["structuredContent"]["updated"] is True
    assert _read_json(start_app.SETTINGS_FILE)["theme"] == "light"


def test_settings_put_cannot_overwrite_agent_tokens(client):
    test_client, data_dir = client
    token = _generate_token(test_client)["token"]

    current = test_client.get("/api/settings").json()
    current["agentAccess"] = {"tokens": []}
    response = test_client.put("/api/settings", json=current)
    assert response.status_code == 200

    ping = _rpc(test_client, token, "ping")
    assert ping.status_code == 200
    stored = _read_json(data_dir / "settings.json")
    assert len(stored["agentAccess"]["tokens"]) == 1


def test_token_listing_and_revoke(client):
    test_client, _ = client
    created = _generate_token(test_client, "Laptop")

    listing = test_client.get("/api/settings/agent-access").json()
    assert listing["mcpUrl"].endswith("/mcp")
    assert len(listing["tokens"]) == 1
    entry = listing["tokens"][0]
    assert entry["label"] == "Laptop"
    assert entry["tokenPrefix"].startswith("stmc_")
    assert "tokenHash" not in json.dumps(listing)

    assert _rpc(test_client, created["token"], "ping").status_code == 200
    revoked = test_client.post(
        f"/api/settings/agent-access/tokens/{created['id']}/revoke"
    )
    assert revoked.status_code == 200
    assert _rpc(test_client, created["token"], "ping").status_code == 401

    missing = test_client.post("/api/settings/agent-access/tokens/nope/revoke")
    assert missing.status_code == 404


def test_replace_config_requires_confirm(client):
    test_client, data_dir = client
    token = _generate_token(test_client)["token"]
    config = _read_json(data_dir / "config.json")

    refused = _call(test_client, token, "replace_config", {"config": config})
    assert refused["isError"] is True
    assert refused["structuredContent"]["error"]["code"] == "CONFIRM_REQUIRED"

    config["sidebarCategories"] = [{"id": "reading", "name": "Reading", "icon": "book"}]
    replaced = _call(
        test_client, token, "replace_config", {"config": config, "confirm": True}
    )
    assert replaced["isError"] is False
    assert _read_json(data_dir / "config.json")["sidebarCategories"][0]["name"] == "Reading"


def test_protocol_errors(client):
    test_client, _ = client
    token = _generate_token(test_client)["token"]

    unknown = _rpc(test_client, token, "does/not/exist")
    assert unknown.json()["error"]["code"] == -32601

    unknown_tool = _rpc(
        test_client, token, "tools/call", {"name": "nope", "arguments": {}}
    )
    assert unknown_tool.json()["error"]["code"] == -32602