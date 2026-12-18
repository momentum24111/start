"""
Browser Extension API tests.

Run from repository root:
  pip install -r requirements.txt
  python -m pytest tests/test_browser_extension.py -q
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


def _import(client: TestClient, token: str, **payload):
    body = {
        "installationId": "inst-1",
        "browser": "firefox",
        "browserBookmarkId": "203",
        "title": "Example",
        "url": "https://example.com",
        **payload,
    }
    return client.post(
        "/api/browser-extension/bookmarks",
        headers=_auth_headers(token),
        json=body,
    )


def _load_config(data_dir: Path) -> dict:
    return json.loads((data_dir / "config.json").read_text(encoding="utf-8"))


def _load_history(data_dir: Path) -> dict:
    return json.loads((data_dir / "browser_extension_imports.json").read_text(encoding="utf-8"))


def test_status_valid_token(client):
    test_client, _ = client
    token = _generate_token(test_client)
    response = test_client.get("/api/browser-extension/status", headers=_auth_headers(token))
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
    response = _import(test_client, token)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "imported"
    assert body["bookmarkId"]
    config = _load_config(data_dir)
    bookmark = next(b for b in config["bookmarks"] if b["id"] == body["bookmarkId"])
    assert bookmark["source"] == "browser-import"
    assert bookmark["categoryIds"] == []
    assert bookmark["favorite"] is False


def test_import_idempotent_same_browser_id(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    first = _import(test_client, token).json()
    second = _import(
        test_client,
        token,
        title="Changed",
        url="https://changed.example",
    ).json()
    assert first["status"] == "imported"
    assert second["status"] == "already_imported"
    assert second["bookmarkId"] == first["bookmarkId"]
    config = _load_config(data_dir)
    bookmark = next(b for b in config["bookmarks"] if b["id"] == first["bookmarkId"])
    assert bookmark["url"] == "https://example.com"
    assert len(config["bookmarks"]) == 1


def test_changed_url_same_browser_id_ignored(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    first = _import(test_client, token).json()
    _import(test_client, token, url="https://other.example").json()
    config = _load_config(data_dir)
    bookmark = next(b for b in config["bookmarks"] if b["id"] == first["bookmarkId"])
    assert bookmark["url"] == "https://example.com"


def test_new_browser_id_existing_url_links(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    first = _import(test_client, token, browserBookmarkId="203").json()
    second = _import(
        test_client,
        token,
        installationId="inst-b",
        browser="edge",
        browserBookmarkId="91",
        url="https://example.com/",
    ).json()
    assert first["status"] == "imported"
    assert second["status"] == "already_imported"
    assert second["bookmarkId"] == first["bookmarkId"]
    config = _load_config(data_dir)
    assert len(config["bookmarks"]) == 1
    history = _load_history(data_dir)
    linked = history["imports"]["inst-b::91"]
    assert linked["status"] == "linked_existing"
    assert linked["bookmarkId"] == first["bookmarkId"]


def test_edge_and_firefox_same_url_one_bookmark(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    edge = _import(
        test_client,
        token,
        installationId="edge-a",
        browser="edge",
        browserBookmarkId="203",
        url="https://example.com",
    ).json()
    firefox = _import(
        test_client,
        token,
        installationId="firefox-b",
        browser="firefox",
        browserBookmarkId="91",
        url="https://example.com",
    ).json()
    assert edge["status"] == "imported"
    assert firefox["status"] == "already_imported"
    assert firefox["bookmarkId"] == edge["bookmarkId"]
    assert len(_load_config(data_dir)["bookmarks"]) == 1


def test_same_installation_different_ids_same_url(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    first = _import(test_client, token, browserBookmarkId="1").json()
    second = _import(test_client, token, browserBookmarkId="2").json()
    assert first["status"] == "imported"
    assert second["status"] == "already_imported"
    assert len(_load_config(data_dir)["bookmarks"]) == 1


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("https://example.com", "https://example.com/"),
        ("https://EXAMPLE.com/", "https://example.com"),
        ("https://example.com:443/", "https://example.com/"),
        ("http://example.com:80/", "http://example.com"),
    ],
)
def test_url_normalization_identical(client, left, right):
    test_client, data_dir = client
    token = _generate_token(test_client)
    first = _import(test_client, token, browserBookmarkId="1", url=left).json()
    second = _import(test_client, token, browserBookmarkId="2", url=right).json()
    assert first["status"] == "imported"
    assert second["status"] == "already_imported"
    assert second["bookmarkId"] == first["bookmarkId"]
    assert len(_load_config(data_dir)["bookmarks"]) == 1


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("https://example.com/", "https://example.com/?utm_source=test"),
        ("https://example.com/article", "https://example.com/article#comments"),
    ],
)
def test_url_normalization_keeps_query_and_fragment_distinct(client, left, right):
    test_client, data_dir = client
    token = _generate_token(test_client)
    first = _import(test_client, token, browserBookmarkId="1", url=left).json()
    second = _import(test_client, token, browserBookmarkId="2", url=right).json()
    assert first["status"] == "imported"
    assert second["status"] == "imported"
    assert first["bookmarkId"] != second["bookmarkId"]
    assert len(_load_config(data_dir)["bookmarks"]) == 2


def test_direct_add_existing_url(client):
    test_client, _ = client
    token = _generate_token(test_client)
    _import(test_client, token, url="https://direct.example").json()
    response = test_client.post(
        "/api/browser-extension/bookmarks/direct",
        headers=_auth_headers(token),
        json={
            "installationId": "inst-1",
            "title": "Direct",
            "url": "https://direct.example/",
        },
    ).json()
    assert response["status"] == "already_exists"


def test_batch_with_existing_url_no_duplicate(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    created = _import(test_client, token, browserBookmarkId="203").json()
    body = test_client.post(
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
                    "browserBookmarkId": "999",
                    "title": "Same URL",
                    "url": "https://example.com/",
                },
            ],
        },
    ).json()
    assert body["imported"] == 0
    assert body["alreadyImported"] == 2
    assert len(_load_config(data_dir)["bookmarks"]) == 1
    statuses = {item["browserBookmarkId"]: item for item in body["results"]}
    assert statuses["203"]["status"] == "already_imported"
    assert statuses["999"]["status"] == "already_imported"
    assert statuses["999"]["bookmarkId"] == created["bookmarkId"]


def test_linked_existing_blocks_future_import(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    _import(test_client, token, browserBookmarkId="203").json()
    linked = _import(
        test_client,
        token,
        installationId="inst-b",
        browserBookmarkId="91",
        url="https://example.com",
    ).json()
    assert linked["status"] == "already_imported"
    again = _import(
        test_client,
        token,
        installationId="inst-b",
        browserBookmarkId="91",
        url="https://totally-new.example",
    ).json()
    assert again["status"] == "already_imported"
    assert again["bookmarkId"] == linked["bookmarkId"]
    assert len(_load_config(data_dir)["bookmarks"]) == 1


def test_delete_marks_all_linked_history_entries(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    created = _import(test_client, token, browserBookmarkId="203").json()
    _import(
        test_client,
        token,
        installationId="inst-b",
        browserBookmarkId="91",
        url="https://example.com",
    ).json()
    config = _load_config(data_dir)
    config["bookmarks"] = [b for b in config["bookmarks"] if b["id"] != created["bookmarkId"]]
    assert test_client.put("/api/config", json=config).status_code == 200
    history = _load_history(data_dir)
    assert history["imports"]["inst-1::203"]["status"] == "deleted_in_start"
    assert history["imports"]["inst-b::91"]["status"] == "deleted_in_start"
    retry = _import(test_client, token, browserBookmarkId="203").json()
    assert retry["status"] == "already_imported"
    assert len(_load_config(data_dir)["bookmarks"]) == 0


def test_metadata_only_for_new_bookmarks(client, monkeypatch):
    test_client, data_dir = client
    token = _generate_token(test_client)
    be = start_app.browser_extension
    calls: list[str] = []

    def track(bookmark_id: str) -> None:
        calls.append(bookmark_id)

    monkeypatch.setattr(be, "schedule_metadata_enrichment", track)

    created = _import(test_client, token, browserBookmarkId="203").json()
    linked = _import(
        test_client,
        token,
        installationId="inst-b",
        browserBookmarkId="91",
        url="https://example.com",
    ).json()
    assert created["status"] == "imported"
    assert linked["status"] == "already_imported"
    assert calls == [created["bookmarkId"]]
    assert len(_load_config(data_dir)["bookmarks"]) == 1


def test_metadata_failure_keeps_bookmark(client, monkeypatch):
    test_client, data_dir = client
    token = _generate_token(test_client)
    be = start_app.browser_extension

    def failing_collect(url: str):
        raise RuntimeError("network down")

    monkeypatch.setattr(be, "_collect_bookmark_metadata", failing_collect)
    monkeypatch.setattr(be, "schedule_metadata_enrichment", be._run_metadata_enrichment)

    result = _import(
        test_client,
        token,
        browserBookmarkId="fail-meta",
        title="Keep Me",
        url="https://keep.example",
    ).json()
    assert result["status"] == "imported"
    bookmark = next(b for b in _load_config(data_dir)["bookmarks"] if b["id"] == result["bookmarkId"])
    assert bookmark["title"] == "Keep Me"


def _create_token(client: TestClient, label: str) -> dict:
    response = client.post("/api/settings/browser-extension/tokens", json={"label": label})
    assert response.status_code == 200
    body = response.json()
    assert body["token"].startswith("stbe_")
    return body


def test_multiple_named_tokens_stay_valid(client):
    test_client, _ = client
    desktop = _create_token(test_client, "Desktop")
    phone = _create_token(test_client, "Handy")
    assert desktop["token"] != phone["token"]
    assert desktop["label"] == "Desktop"
    assert phone["label"] == "Handy"

    for entry in (desktop, phone):
        response = test_client.get(
            "/api/browser-extension/status", headers=_auth_headers(entry["token"])
        )
        assert response.status_code == 200

    listed = test_client.get("/api/settings/browser-extension/tokens").json()
    labels = {token["label"] for token in listed["tokens"]}
    assert labels == {"Desktop", "Handy"}
    assert "tokenHash" not in listed["tokens"][0]


def test_revoke_single_token_keeps_the_other(client):
    test_client, _ = client
    desktop = _create_token(test_client, "Desktop")
    phone = _create_token(test_client, "Handy")

    revoked = test_client.post(
        f"/api/settings/browser-extension/tokens/{phone['id']}/revoke", json={}
    )
    assert revoked.status_code == 200
    assert revoked.json()["revoked"] == phone["id"]

    assert (
        test_client.get(
            "/api/browser-extension/status", headers=_auth_headers(phone["token"])
        ).status_code
        == 401
    )
    assert (
        test_client.get(
            "/api/browser-extension/status", headers=_auth_headers(desktop["token"])
        ).status_code
        == 200
    )
    listed = test_client.get("/api/settings/browser-extension/tokens").json()
    assert [token["label"] for token in listed["tokens"]] == ["Desktop"]


def test_rename_token_keeps_it_valid(client):
    test_client, _ = client
    created = _create_token(test_client, "Desktop")
    renamed = test_client.post(
        f"/api/settings/browser-extension/tokens/{created['id']}/rename",
        json={"label": "  Wohnzimmer   PC  "},
    )
    assert renamed.status_code == 200
    body = renamed.json()
    assert body["ok"] is True
    assert body["label"] == "Wohnzimmer PC"
    assert [token["label"] for token in body["tokens"]] == ["Wohnzimmer PC"]

    # The token value itself must keep working after a rename.
    assert (
        test_client.get(
            "/api/browser-extension/status", headers=_auth_headers(created["token"])
        ).status_code
        == 200
    )
    listed = test_client.get("/api/settings/browser-extension/tokens").json()
    assert [token["label"] for token in listed["tokens"]] == ["Wohnzimmer PC"]
    assert listed["tokens"][0]["tokenPrefix"] == created["tokenPrefix"]


def test_rename_falls_back_to_default_label(client):
    test_client, _ = client
    created = _create_token(test_client, "Handy")
    body = test_client.post(
        f"/api/settings/browser-extension/tokens/{created['id']}/rename", json={"label": "   "}
    ).json()
    assert body["label"] == "Browser"


def test_rename_unknown_token_returns_404(client):
    test_client, _ = client
    _create_token(test_client, "Desktop")
    response = test_client.post(
        "/api/settings/browser-extension/tokens/nope/rename", json={"label": "X"}
    )
    assert response.status_code == 404


def test_revoke_unknown_token_returns_404(client):
    test_client, _ = client
    _create_token(test_client, "Desktop")
    response = test_client.post(
        "/api/settings/browser-extension/tokens/doesnotexist/revoke", json={}
    )
    assert response.status_code == 404


def test_legacy_single_token_settings_keeps_working(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    # Rewrite settings.json into the pre multi-token shape.
    settings = json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
    extension = start_app.browser_extension.normalize_browser_extension_settings(
        settings["browserExtension"]
    )
    stored = extension["tokens"][0]
    settings["browserExtension"] = {
        "apiTokenHash": stored["tokenHash"],
        "apiTokenPrefix": stored["tokenPrefix"],
        "createdAt": stored["createdAt"],
    }
    (data_dir / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

    assert (
        test_client.get("/api/browser-extension/status", headers=_auth_headers(token)).status_code
        == 200
    )
    listed = test_client.get("/api/settings/browser-extension/tokens").json()
    assert len(listed["tokens"]) == 1
    assert listed["tokens"][0]["id"].startswith("legacy-")


def test_settings_save_does_not_drop_tokens(client):
    test_client, _ = client
    desktop = _create_token(test_client, "Desktop")
    settings = test_client.get("/api/settings").json()
    settings["theme"] = "light"
    assert test_client.put("/api/settings", json=settings).status_code == 200
    assert (
        test_client.get(
            "/api/browser-extension/status", headers=_auth_headers(desktop["token"])
        ).status_code
        == 200
    )


def test_created_token_records_last_used(client):
    test_client, _ = client
    desktop = _create_token(test_client, "Desktop")
    assert desktop["createdAt"]
    test_client.get("/api/browser-extension/status", headers=_auth_headers(desktop["token"]))
    listed = test_client.get("/api/settings/browser-extension/tokens").json()
    assert listed["tokens"][0]["lastUsedAt"]


def test_token_not_logged(client, caplog):
    test_client, _ = client
    with caplog.at_level(logging.INFO):
        token = _generate_token(test_client)
        test_client.get("/api/browser-extension/status", headers=_auth_headers(token))
    combined = " ".join(record.getMessage() for record in caplog.records)
    assert token not in combined
    assert "Authorization" not in combined


def test_backup_contains_extension_imports(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    _import(test_client, token)
    assert (data_dir / "browser_extension_imports.json").exists()
    assert list((data_dir / "backups").glob("browser_extension_imports.*.json"))
    assert list((data_dir / "backups").glob("settings.*.json"))


def test_existing_manual_bookmarks_preserved(client):
    test_client, data_dir = client
    token = _generate_token(test_client)
    config = _load_config(data_dir)
    config["bookmarks"].append(
        {
            "id": "manual01",
            "title": "Manual",
            "url": "https://manual.example",
            "description": "",
            "image": "",
            "categoryIds": [],
            "sidebarCategoryIds": [],
            "favorite": False,
            "source": "manual",
        }
    )
    assert test_client.put("/api/config", json=config).status_code == 200
    _import(test_client, token, url="https://example.com").json()
    after = _load_config(data_dir)
    manual = next(b for b in after["bookmarks"] if b["id"] == "manual01")
    assert manual["source"] == "manual"
    assert manual["title"] == "Manual"


def test_normalize_bookmark_url_helpers():
    assert start_app.normalize_bookmark_url("https://EXAMPLE.com/") == "https://example.com"
    assert start_app.normalize_bookmark_url("https://example.com:443/path") == "https://example.com/path"
    assert start_app.normalize_bookmark_url("https://example.com/?q=1") == "https://example.com/?q=1"
    assert start_app.normalize_bookmark_url("https://example.com/a#x") == "https://example.com/a#x"


def test_browser_sync_endpoints_removed(client):
    test_client, _ = client
    assert test_client.get("/api/browser-sync/status").status_code == 404
    assert test_client.post("/api/browser-sync/run").status_code == 404


def test_settings_strip_legacy_browser_sync(client):
    test_client, data_dir = client
    settings = json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
    settings["browserSync"] = {
        "enabled": True,
        "githubFileUrl": "https://example.com/file.xbel",
        "githubPat": "secret",
        "syncIntervalHours": 6,
    }
    (data_dir / "settings.json").write_text(json.dumps(settings), encoding="utf-8")
    response = test_client.get("/api/settings").json()
    assert "browserSync" not in response
    payload = dict(response)
    payload["theme"] = "light"
    assert test_client.put("/api/settings", json=payload).status_code == 200
    saved = json.loads((data_dir / "settings.json").read_text(encoding="utf-8"))
    assert "browserSync" not in saved
