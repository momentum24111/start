"""The shell and static assets must revalidate after a deploy."""

from __future__ import annotations

from fastapi.testclient import TestClient

import app as start_app


def test_static_assets_and_shell_revalidate():
    with TestClient(start_app.app) as client:
        for path in ("/", "/index.html", "/static/js/app.js", "/static/css/components.css"):
            response = client.get(path)
            assert response.status_code == 200, path
            assert response.headers.get("cache-control") == "no-cache", path


def test_api_responses_are_not_forced_no_cache():
    with TestClient(start_app.app) as client:
        response = client.get("/api/themes")
        assert response.status_code == 200
        assert response.headers.get("cache-control") != "no-cache"