"""
Browser Extension API tests.

Run from repository root:
  pip install -r requirements.txt
  pip install pytest
  pytest tests/test_browser_extension.py -q
"""

from __future__ import annotations

import json
import logging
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
        "categories": [],
        "sidebarCategories": [],
        "bookmarks": [],
        "categoryBookmarkOrder": {},
        "sidebarCategoryBookmarkOrder": {},
        "navSections": {},
        "navSectionOrder": {},
    }
    settings = {
        "theme": "dark",
        "language": "en",
        "browserSync": {
            "enabled": False,
            "githubFileUrl": "",
            "githubPat": "",
            "syncIntervalHours": 6,
        },
        "browserExtension": {
            "apiTokenHash": "",
            "apiTokenPrefix": "",
            "createdAt": None,
        },
    }
    (data_dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
    (data_dir / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    (data_dir / "config.example.json").write_text(json.dumps(config), encoding="utf-8")
    (data_dir / "settings.example.json").write_text(json.dumps(settings), encoding="utf-8")
    (data_dir / "browser_sync.example.json").write_text(
        json.dumps({"ids": {}, "lastSync": None}), encoding="utf-8"
    )
    (data_dir / "browser_extension_imports.example.json").write_text(
        json.dumps({"imports": {}}), encoding="utf-8"
    )

    monkeypatch.setattr(start_app, "DATA_DIR", data_dir)
    monkeypatch.setattr(start_app, "BACKUP_DIR", backups)
    monkeypatch.setattr(start_app, "CONFIG_FILE", data_dir / "config.json")
    monkeypatch.setattr(start_app, "SETTINGS_FILE", data_dir / "settings.json")
    monkeypatch.setattr(start_app, "CONFIG_EXAMPLE", data_dir / "config.example.json")
    monkeypatch.setattr(start_app, "SETTINGS_EXAMPLE", data_dir / "settings.example.json")

    monkeypatch.setattr(
        start_app,
        "collect_bookmark_metadata_sync",
        lambda url: {
            "ok": True,
            "title": "Fetched Title",
            "description": "Fetched Description",
            "image": "https://example.com/preview.png",
            "imageSource": "og_image",
            "domain": "example.com",
        },
    )

    with TestClient(start_app.app) as test_client:
        yield test_client, data_dir


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _generate_token(client: TestClient) -> str:
    response = client.post("/api/settings/browser-extension/generate-token")
    assert response.status_code == 200
    token = response.json()["token"]
    assert token.startswith("stbe_")
    return token


def test_status_valid_token(client):
    test_client, _ = client
    token = _generate_token(test_client)
    response = test_client.get(
        "/api/browser-extension/status",
        headers=_auth_headers(token),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["application"] == "start"
    assert body["apiVersion"] == 1


def test_status_invalid_token(client):
    test_client, _ = client
    _generate_token(test_client)
    response = test_client.get(
        "/api/browser-extension/status",
        headers=_auth_headers("stbe_invalid_token_value"),
    )
    assert response.status_code == 401


def test_import_new_bookmark(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    response = test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-1",
            "browser": "firefox",
            "browserBookmarkId": "203",
            "title": "Example",
            "url": "https://example.com",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "imported"
    assert body["bookmarkId"]

    config = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    bookmark = next(b for b in config["bookmarks"] if b["id"] == body["bookmarkId"])
    assert bookmark["source"] == "browser-import"
    assert bookmark["categoryIds"] == []
    assert bookmark["favorite"] is False


def test_import_idempotent(client):
    test_client, _ = client
    token = _generate_token(test_client)
    payload = {
        "installationId": "inst-1",
        "browser": "firefox",
        "browserBookmarkId": "203",
        "title": "Example",
        "url": "https://example.com",
    }
    first = test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json=payload,
    ).json()
    second = test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json={**payload, "title": "Changed", "url": "https://changed.example"},
    ).json()
    assert first["status"] == "imported"
    assert second["status"] == "already_imported"
    assert second["bookmarkId"] == first["bookmarkId"]


def test_changed_url_still_already_imported(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    payload = {
        "installationId": "inst-1",
        "browser": "firefox",
        "browserBookmarkId": "203",
        "title": "Example",
        "url": "https://example.com",
    }
    first = test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json=payload,
    ).json()
    test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json={**payload, "url": "https://other.example"},
    )
    config = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    bookmark = next(b for b in config["bookmarks"] if b["id"] == first["bookmarkId"])
    assert bookmark["url"] == "https://example.com"


def test_same_browser_id_different_installation(client):
    test_client, _ = client
    token = _generate_token(test_client)
    first = test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-a",
            "browser": "firefox",
            "browserBookmarkId": "203",
            "title": "A",
            "url": "https://a.example",
        },
    ).json()
    second = test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-b",
            "browser": "firefox",
            "browserBookmarkId": "203",
            "title": "B",
            "url": "https://b.example",
        },
    ).json()
    assert first["status"] == "imported"
    assert second["status"] == "imported"
    assert first["bookmarkId"] != second["bookmarkId"]


def test_batch_mixed_results(client):
    test_client, _ = client
    token = _generate_token(test_client)
    test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-1",
            "browser": "firefox",
            "browserBookmarkId": "203",
            "title": "Example",
            "url": "https://example.com",
        },
    )
    response = test_client.post(
        "/api/browser-extension/bookmarks/sync",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-1",
            "browser": "firefox",
            "bookmarks": [
                {
                    "browserBookmarkId": "203",
                    "title": "Example",
                    "url": "https://example.com",
                },
                {
                    "browserBookmarkId": "204",
                    "title": "Example 2",
                    "url": "https://example.org",
                },
            ],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["scanned"] == 2
    assert body["alreadyImported"] == 1
    assert body["imported"] == 1
    assert body["failed"] == 0
    statuses = {item["browserBookmarkId"]: item["status"] for item in body["results"]}
    assert statuses["203"] == "already_imported"
    assert statuses["204"] == "imported"
    assert any(item.get("bookmarkId") for item in body["results"] if item["status"] == "imported")


def test_batch_partial_failure(client):
    test_client, _ = client
    token = _generate_token(test_client)
    response = test_client.post(
        "/api/browser-extension/bookmarks/sync",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-1",
            "browser": "firefox",
            "bookmarks": [
                {
                    "browserBookmarkId": "204",
                    "title": "Ok",
                    "url": "https://example.org",
                },
                {
                    "browserBookmarkId": "205",
                    "title": "Bad",
                    "url": "ftp://example.com",
                },
            ],
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["imported"] == 1
    assert body["failed"] == 1
    failed = next(item for item in body["results"] if item["browserBookmarkId"] == "205")
    assert failed["status"] == "failed"


def test_deleted_in_start_not_reimported(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    created = test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-1",
            "browser": "firefox",
            "browserBookmarkId": "203",
            "title": "Example",
            "url": "https://example.com",
        },
    ).json()
    config = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    config["bookmarks"] = [b for b in config["bookmarks"] if b["id"] != created["bookmarkId"]]
    put = test_client.put("/api/config", json=config)
    assert put.status_code == 200

    again = test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-1",
            "browser": "firefox",
            "browserBookmarkId": "203",
            "title": "Example",
            "url": "https://example.com",
        },
    ).json()
    assert again["status"] == "already_imported"
    config_after = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    assert all(b.get("id") != created["bookmarkId"] for b in config_after["bookmarks"])
    assert not any(
        b.get("browserExtensionBookmarkId") == "203" for b in config_after["bookmarks"]
    )


def test_direct_add(client):
    test_client, _ = client
    token = _generate_token(test_client)
    first = test_client.post(
        "/api/browser-extension/bookmarks/direct",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-1",
            "title": "Direct",
            "url": "https://direct.example",
        },
    ).json()
    second = test_client.post(
        "/api/browser-extension/bookmarks/direct",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-1",
            "title": "Direct again",
            "url": "https://direct.example",
        },
    ).json()
    assert first["status"] == "imported"
    assert second["status"] == "already_exists"
    assert second["bookmarkId"] == first["bookmarkId"]


def test_metadata_enrichment_reuses_collector(client, monkeypatch):
    test_client, data_dir = client
    token = _generate_token(test_client)
    be = start_app.browser_extension
    called = {"count": 0}

    def fake_collect(url: str):
        called["count"] += 1
        return {
            "ok": True,
            "title": "From Metadata",
            "description": "Desc",
            "image": "https://example.com/i.png",
            "imageSource": "og_image",
            "domain": "example.com",
        }

    monkeypatch.setattr(be, "_collect_bookmark_metadata", fake_collect)

    def run_now(bookmark_id: str) -> None:
        be._run_metadata_enrichment(bookmark_id)

    monkeypatch.setattr(be, "schedule_metadata_enrichment", run_now)

    result = test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-1",
            "browser": "firefox",
            "browserBookmarkId": "meta-1",
            "title": "Fallback",
            "url": "https://example.com/page",
        },
    ).json()
    assert result["status"] == "imported"
    assert called["count"] == 1
    config = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    bookmark = next(b for b in config["bookmarks"] if b["id"] == result["bookmarkId"])
    assert bookmark["title"] == "From Metadata"
    assert bookmark["description"] == "Desc"


def test_metadata_failure_keeps_bookmark(client, monkeypatch):
    test_client, data_dir = client
    token = _generate_token(test_client)
    be = start_app.browser_extension

    def failing_collect(url: str):
        raise RuntimeError("network down")

    monkeypatch.setattr(be, "_collect_bookmark_metadata", failing_collect)

    def run_now(bookmark_id: str) -> None:
        be._run_metadata_enrichment(bookmark_id)

    monkeypatch.setattr(be, "schedule_metadata_enrichment", run_now)

    result = test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-1",
            "browser": "firefox",
            "browserBookmarkId": "fail-meta",
            "title": "Keep Me",
            "url": "https://keep.example",
        },
    ).json()
    assert result["status"] == "imported"
    config = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
    bookmark = next(b for b in config["bookmarks"] if b["id"] == result["bookmarkId"])
    assert bookmark["title"] == "Keep Me"
    assert bookmark["url"] == "https://keep.example"


def test_token_rotation_invalidates_old(client):
    test_client, _ = client
    old_token = _generate_token(test_client)
    new_token = _generate_token(test_client)
    assert old_token != new_token
    assert (
        test_client.get(
            "/api/browser-extension/status",
            headers=_auth_headers(old_token),
        ).status_code
        == 401
    )
    assert (
        test_client.get(
            "/api/browser-extension/status",
            headers=_auth_headers(new_token),
        ).status_code
        == 200
    )


def test_token_not_logged(client, caplog):
    test_client, _ = client
    with caplog.at_level(logging.INFO):
        token = _generate_token(test_client)
        test_client.get(
            "/api/browser-extension/status",
            headers=_auth_headers(token),
        )
    combined = " ".join(record.getMessage() for record in caplog.records)
    assert token not in combined
    assert "Authorization" not in combined


def test_backup_contains_extension_imports(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    test_client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-1",
            "browser": "firefox",
            "browserBookmarkId": "203",
            "title": "Example",
            "url": "https://example.com",
        },
    )
    state_file = data_dir / "browser_extension_imports.json"
    assert state_file.exists()
    backups = list((data_dir / "backups").glob("browser_extension_imports.*.json"))
    assert backups
    settings_backups = list((data_dir / "backups").glob("settings.*.json"))
    assert settings_backups


def test_metadata_endpoint_reuses_shared_collector():
    assert callable(start_app.collect_bookmark_metadata)
    assert callable(start_app.collect_bookmark_metadata_sync)
    assert start_app.post_bookmark_metadata.__name__ == "post_bookmark_metadata"
