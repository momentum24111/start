from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

logger = logging.getLogger("start.browser_extension")

API_VERSION = 1
BOOKMARK_SOURCE = "browser-import"
STATUS_IMPORTED = "imported"
STATUS_DELETED_IN_START = "deleted_in_start"
STATUS_MISSING_IN_BROWSER = "missing_in_browser"

MAX_BATCH_SIZE = 5000
TOKEN_PREFIX = "stbe_"
TOKEN_BYTES = 32
METADATA_WORKERS = 3

# XBEL/GitHub Sync (browser_sync.json) uses different browser IDs and German status
# strings. Those IDs are not reliably mappable to installationId + browserBookmarkId,
# so extension import history stays in a separate file.

_config_lock = threading.RLock()
_state_lock = threading.RLock()
_paths: dict[str, Path] = {}
_load_json: Callable[..., dict] | None = None
_save_json: Callable[..., None] | None = None
_create_backup: Callable[[Path], Path] | None = None
_migrate_config: Callable[[object], dict] | None = None
_collect_bookmark_metadata: Callable[[str], Any] | None = None
_apply_metadata_to_bookmark: Callable[[dict, dict], bool] | None = None
_normalize_page_url: Callable[[str], str] | None = None

_metadata_executor: ThreadPoolExecutor | None = None


def configure(
    *,
    data_dir: Path,
    load_json: Callable[..., dict],
    save_json: Callable[..., None],
    create_backup: Callable[[Path], Path],
    migrate_config: Callable[[object], dict],
    collect_bookmark_metadata: Callable[[str], Any],
    apply_metadata_to_bookmark: Callable[[dict, dict], bool],
    normalize_page_url: Callable[[str], str],
) -> None:
    global _paths, _load_json, _save_json, _create_backup, _migrate_config
    global _collect_bookmark_metadata, _apply_metadata_to_bookmark, _normalize_page_url
    global _metadata_executor
    _paths = {
        "data_dir": data_dir,
        "state_file": data_dir / "browser_extension_imports.json",
        "state_example": data_dir / "browser_extension_imports.example.json",
        "config_file": data_dir / "config.json",
        "settings_file": data_dir / "settings.json",
    }
    _load_json = load_json
    _save_json = save_json
    _create_backup = create_backup
    _migrate_config = migrate_config
    _collect_bookmark_metadata = collect_bookmark_metadata
    _apply_metadata_to_bookmark = apply_metadata_to_bookmark
    _normalize_page_url = normalize_page_url
    if _metadata_executor is None:
        _metadata_executor = ThreadPoolExecutor(
            max_workers=METADATA_WORKERS,
            thread_name_prefix="be-meta",
        )


def set_config_lock(lock: threading.RLock) -> None:
    global _config_lock
    _config_lock = lock


@contextmanager
def config_lock():
    with _config_lock:
        yield


def ensure_bootstrap() -> None:
    example = _paths["state_example"]
    target = _paths["state_file"]
    if not example.exists():
        example.write_text(
            json.dumps({"imports": {}}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    if not target.exists() and example.exists():
        target.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")


def _timestamp_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _generate_bookmark_id() -> str:
    return secrets.token_hex(4)


def import_key(installation_id: str, browser_bookmark_id: str) -> str:
    return f"{installation_id}::{browser_bookmark_id}"


def default_browser_extension_settings() -> dict:
    return {
        "apiTokenHash": "",
        "apiTokenPrefix": "",
        "createdAt": None,
    }


def normalize_browser_extension_settings(raw: object | None) -> dict:
    source = raw if isinstance(raw, dict) else {}
    defaults = default_browser_extension_settings()
    created_at = source.get("createdAt")
    if created_at is not None:
        created_at = str(created_at).strip() or None
    return {
        "apiTokenHash": str(source.get("apiTokenHash") or "").strip(),
        "apiTokenPrefix": str(source.get("apiTokenPrefix") or "").strip(),
        "createdAt": created_at,
    }


def public_browser_extension_settings(settings: dict | None) -> dict:
    normalized = normalize_browser_extension_settings(
        (settings or {}).get("browserExtension") if isinstance(settings, dict) else settings
    )
    configured = bool(normalized["apiTokenHash"])
    return {
        "configured": configured,
        "apiTokenPrefix": normalized["apiTokenPrefix"] if configured else "",
        "createdAt": normalized["createdAt"] if configured else None,
    }


def merge_browser_extension_settings(existing: dict | None, incoming: dict | None) -> dict:
    """Preserve token hash when the client sends the public settings shape."""
    current = normalize_browser_extension_settings(
        (existing or {}).get("browserExtension") if isinstance(existing, dict) else existing
    )
    payload = incoming if isinstance(incoming, dict) else {}
    if "apiTokenHash" in payload and str(payload.get("apiTokenHash") or "").strip():
        return normalize_browser_extension_settings(payload)
    # Keep secret fields; allow clearing only via dedicated revoke endpoint.
    return current


def hash_api_token(token: str) -> str:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def generate_api_token() -> tuple[str, dict]:
    """Return (plaintext_token, settings_fragment). Plaintext is shown once."""
    token = f"{TOKEN_PREFIX}{secrets.token_urlsafe(TOKEN_BYTES)}"
    prefix = f"{token[:12]}…"
    fragment = {
        "apiTokenHash": hash_api_token(token),
        "apiTokenPrefix": prefix,
        "createdAt": _timestamp_now(),
    }
    return token, fragment


def verify_api_token(provided: str | None, settings: dict | None) -> bool:
    if not provided:
        return False
    normalized = normalize_browser_extension_settings(
        (settings or {}).get("browserExtension") if isinstance(settings, dict) else settings
    )
    expected = normalized.get("apiTokenHash") or ""
    if not expected:
        return False
    candidate = hash_api_token(provided.strip())
    return secrets.compare_digest(candidate, expected)


def load_state() -> dict:
    ensure_bootstrap()
    data = _load_json(_paths["state_file"], context="browser_extension:load_state")
    if not isinstance(data, dict):
        data = {}
    if not isinstance(data.get("imports"), dict):
        data["imports"] = {}
    return data


def save_state(data: dict) -> None:
    _create_backup(_paths["state_file"])
    _save_json(_paths["state_file"], data, context="browser_extension:save_state")


def _load_migrated_config(*, context: str) -> dict:
    raw = _load_json(_paths["config_file"], context=context)
    return _migrate_config(raw)


def _load_settings() -> dict:
    data = _load_json(_paths["settings_file"], context="browser_extension:settings")
    return data if isinstance(data, dict) else {}


def _save_settings(settings: dict) -> None:
    _create_backup(_paths["settings_file"])
    _save_json(_paths["settings_file"], settings, context="browser_extension:settings")


def _save_config(config: dict) -> None:
    config["schemaVersion"] = 2
    _create_backup(_paths["config_file"])
    _save_json(_paths["config_file"], config, context="browser_extension:config")


def _find_bookmark_by_id(config: dict, bookmark_id: str | None) -> dict | None:
    if not bookmark_id:
        return None
    bookmarks = config.get("bookmarks", [])
    if not isinstance(bookmarks, list):
        return None
    for bookmark in bookmarks:
        if isinstance(bookmark, dict) and bookmark.get("id") == bookmark_id:
            return bookmark
    return None


def _find_bookmark_by_extension_ids(
    config: dict, installation_id: str, browser_bookmark_id: str
) -> dict | None:
    bookmarks = config.get("bookmarks", [])
    if not isinstance(bookmarks, list):
        return None
    for bookmark in bookmarks:
        if not isinstance(bookmark, dict):
            continue
        if (
            str(bookmark.get("browserExtensionInstallationId") or "").strip() == installation_id
            and str(bookmark.get("browserExtensionBookmarkId") or "").strip() == browser_bookmark_id
        ):
            return bookmark
    return None


def _find_bookmark_by_url(config: dict, url: str) -> dict | None:
    target = _normalize_page_url(url) if _normalize_page_url else url.strip()
    bookmarks = config.get("bookmarks", [])
    if not isinstance(bookmarks, list):
        return None
    for bookmark in bookmarks:
        if not isinstance(bookmark, dict):
            continue
        existing = str(bookmark.get("url") or "").strip()
        if not existing:
            continue
        normalized = _normalize_page_url(existing) if _normalize_page_url else existing
        if normalized == target:
            return bookmark
    return None


def _append_bookmark(config: dict, bookmark: dict) -> None:
    bookmarks = config.get("bookmarks")
    if not isinstance(bookmarks, list):
        bookmarks = []
        config["bookmarks"] = bookmarks
    bookmarks.append(bookmark)


def _new_extension_bookmark(
    *,
    title: str,
    url: str,
    installation_id: str | None = None,
    browser_bookmark_id: str | None = None,
    browser: str | None = None,
) -> dict:
    page_url = _normalize_page_url(url) if _normalize_page_url else url.strip()
    bookmark: dict[str, Any] = {
        "id": _generate_bookmark_id(),
        "title": str(title or "").strip(),
        "url": page_url,
        "description": "",
        "image": "",
        "categoryIds": [],
        "sidebarCategoryIds": [],
        "favorite": False,
        "source": BOOKMARK_SOURCE,
        "openMode": "new-tab",
        "createdAt": _timestamp_now(),
    }
    if installation_id:
        bookmark["browserExtensionInstallationId"] = installation_id
    if browser_bookmark_id:
        bookmark["browserExtensionBookmarkId"] = browser_bookmark_id
    if browser:
        bookmark["browserExtensionBrowser"] = browser
    return bookmark


def _set_import_record(
    state: dict,
    *,
    installation_id: str,
    browser_bookmark_id: str,
    browser: str,
    bookmark_id: str | None,
    status: str,
    imported_at: str | None = None,
) -> None:
    imports = state.setdefault("imports", {})
    if not isinstance(imports, dict):
        imports = {}
        state["imports"] = imports
    key = import_key(installation_id, browser_bookmark_id)
    previous = imports.get(key) if isinstance(imports.get(key), dict) else {}
    record = {
        "installationId": installation_id,
        "browser": browser or str(previous.get("browser") or "").strip() or "unknown",
        "browserBookmarkId": browser_bookmark_id,
        "bookmarkId": bookmark_id,
        "status": status,
        "importedAt": imported_at
        or str(previous.get("importedAt") or "").strip()
        or _timestamp_now(),
        "updatedAt": _timestamp_now(),
    }
    imports[key] = record


def _get_import_record(state: dict, installation_id: str, browser_bookmark_id: str) -> dict | None:
    imports = state.get("imports")
    if not isinstance(imports, dict):
        return None
    record = imports.get(import_key(installation_id, browser_bookmark_id))
    return record if isinstance(record, dict) else None


def _is_valid_http_url(url: str) -> bool:
    try:
        normalized = _normalize_page_url(url) if _normalize_page_url else url.strip()
        parsed = urlparse(normalized)
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if not parsed.netloc:
        return False
    return True


def schedule_metadata_enrichment(bookmark_id: str) -> None:
    if not bookmark_id or _metadata_executor is None:
        return
    _metadata_executor.submit(_run_metadata_enrichment, bookmark_id)


def _run_metadata_enrichment(bookmark_id: str) -> None:
    try:
        with config_lock():
            config = _load_migrated_config(context="browser_extension:meta:load")
            bookmark = _find_bookmark_by_id(config, bookmark_id)
            if not bookmark:
                return
            url = str(bookmark.get("url") or "").strip()
            if not url:
                return

        assert _collect_bookmark_metadata is not None
        metadata = _collect_bookmark_metadata(url)
        if not isinstance(metadata, dict) or metadata.get("ok") is False:
            logger.warning("Browser extension metadata enrichment failed for bookmark %s", bookmark_id)
            return

        with config_lock():
            config = _load_migrated_config(context="browser_extension:meta:apply")
            bookmark = _find_bookmark_by_id(config, bookmark_id)
            if not bookmark:
                return
            assert _apply_metadata_to_bookmark is not None
            if _apply_metadata_to_bookmark(bookmark, metadata):
                _save_config(config)
                logger.info("Browser extension metadata applied for bookmark %s", bookmark_id)
    except Exception:
        logger.exception(
            "Browser extension metadata enrichment error for bookmark %s",
            bookmark_id,
        )


def import_browser_bookmark(
    *,
    installation_id: str,
    browser: str,
    browser_bookmark_id: str,
    title: str,
    url: str,
    enrich_metadata: bool = True,
) -> dict:
    installation_id = str(installation_id or "").strip()
    browser_bookmark_id = str(browser_bookmark_id or "").strip()
    browser = str(browser or "").strip() or "unknown"
    title = str(title or "").strip()
    url = str(url or "").strip()

    if not installation_id:
        raise ValueError("installationId_required")
    if not browser_bookmark_id:
        raise ValueError("browserBookmarkId_required")
    if not url or not _is_valid_http_url(url):
        raise ValueError("invalid_url")

    logger.info(
        "Browser extension import started (installation=%s, browserBookmarkId=%s)",
        installation_id,
        browser_bookmark_id,
    )

    with config_lock():
        with _state_lock:
            state = load_state()
            config = _load_migrated_config(context="browser_extension:import")
            record = _get_import_record(state, installation_id, browser_bookmark_id)

            if record is not None:
                status = str(record.get("status") or "")
                bookmark_id = record.get("bookmarkId") if isinstance(record.get("bookmarkId"), str) else None
                if status == STATUS_DELETED_IN_START:
                    logger.info("Browser extension import skipped (deleted_in_start)")
                    return {
                        "status": "already_imported",
                        "bookmarkId": bookmark_id,
                        "historyStatus": status,
                    }

                existing = _find_bookmark_by_id(config, bookmark_id) if bookmark_id else None
                if existing is None:
                    existing = _find_bookmark_by_extension_ids(
                        config, installation_id, browser_bookmark_id
                    )
                if existing is not None:
                    logger.info("Browser extension import already known (status=%s)", status)
                    return {
                        "status": "already_imported",
                        "bookmarkId": str(existing.get("id") or "") or bookmark_id,
                        "historyStatus": status,
                    }

                # History committed but config write may have failed earlier — recover once.
                if status in {STATUS_IMPORTED, STATUS_MISSING_IN_BROWSER}:
                    bookmark = _new_extension_bookmark(
                        title=title,
                        url=url,
                        installation_id=installation_id,
                        browser_bookmark_id=browser_bookmark_id,
                        browser=browser,
                    )
                    if bookmark_id:
                        bookmark["id"] = bookmark_id
                    _append_bookmark(config, bookmark)
                    _set_import_record(
                        state,
                        installation_id=installation_id,
                        browser_bookmark_id=browser_bookmark_id,
                        browser=browser,
                        bookmark_id=bookmark["id"],
                        status=STATUS_IMPORTED,
                        imported_at=str(record.get("importedAt") or "") or None,
                    )
                    save_state(state)
                    _save_config(config)
                    if enrich_metadata:
                        schedule_metadata_enrichment(bookmark["id"])
                    return {
                        "status": "imported",
                        "bookmarkId": bookmark["id"],
                    }

                logger.info("Browser extension import already known (status=%s)", status)
                return {
                    "status": "already_imported",
                    "bookmarkId": bookmark_id,
                    "historyStatus": status,
                }

            existing = _find_bookmark_by_extension_ids(config, installation_id, browser_bookmark_id)
            if existing is not None:
                bookmark_id = str(existing.get("id") or "")
                _set_import_record(
                    state,
                    installation_id=installation_id,
                    browser_bookmark_id=browser_bookmark_id,
                    browser=browser,
                    bookmark_id=bookmark_id or None,
                    status=STATUS_IMPORTED,
                )
                save_state(state)
                return {
                    "status": "already_imported",
                    "bookmarkId": bookmark_id or None,
                    "historyStatus": STATUS_IMPORTED,
                }

            bookmark = _new_extension_bookmark(
                title=title,
                url=url,
                installation_id=installation_id,
                browser_bookmark_id=browser_bookmark_id,
                browser=browser,
            )
            # Persist history before config so a retry cannot create a duplicate bookmark.
            _set_import_record(
                state,
                installation_id=installation_id,
                browser_bookmark_id=browser_bookmark_id,
                browser=browser,
                bookmark_id=bookmark["id"],
                status=STATUS_IMPORTED,
            )
            save_state(state)
            _append_bookmark(config, bookmark)
            _save_config(config)
            logger.info("Browser extension import succeeded (bookmarkId=%s)", bookmark["id"])

    if enrich_metadata:
        schedule_metadata_enrichment(bookmark["id"])

    return {
        "status": "imported",
        "bookmarkId": bookmark["id"],
    }


def import_browser_bookmarks_batch(
    *,
    installation_id: str,
    browser: str,
    bookmarks: list[dict],
    mark_missing: bool = True,
) -> dict:
    started = datetime.now(timezone.utc)
    installation_id = str(installation_id or "").strip()
    browser = str(browser or "").strip() or "unknown"
    if not installation_id:
        raise ValueError("installationId_required")
    if not isinstance(bookmarks, list):
        raise ValueError("bookmarks_required")
    if len(bookmarks) > MAX_BATCH_SIZE:
        raise ValueError("batch_too_large")

    logger.info(
        "Browser extension batch sync started (installation=%s, count=%s)",
        installation_id,
        len(bookmarks),
    )

    results: list[dict] = []
    imported = 0
    already_imported = 0
    failed = 0
    seen_ids: set[str] = set()

    for entry in bookmarks:
        if not isinstance(entry, dict):
            failed += 1
            results.append({"browserBookmarkId": "", "status": "failed"})
            continue
        browser_bookmark_id = str(entry.get("browserBookmarkId") or "").strip()
        seen_ids.add(browser_bookmark_id)
        try:
            result = import_browser_bookmark(
                installation_id=installation_id,
                browser=browser,
                browser_bookmark_id=browser_bookmark_id,
                title=str(entry.get("title") or ""),
                url=str(entry.get("url") or ""),
                enrich_metadata=True,
            )
            status = result.get("status")
            item: dict[str, Any] = {
                "browserBookmarkId": browser_bookmark_id,
                "status": status,
            }
            if result.get("bookmarkId"):
                item["bookmarkId"] = result["bookmarkId"]
            results.append(item)
            if status == "imported":
                imported += 1
            else:
                already_imported += 1
        except Exception:
            logger.exception(
                "Browser extension batch item failed (browserBookmarkId=%s)",
                browser_bookmark_id,
            )
            failed += 1
            results.append(
                {
                    "browserBookmarkId": browser_bookmark_id,
                    "status": "failed",
                }
            )

    if mark_missing and installation_id:
        try:
            _mark_missing_in_browser(installation_id, seen_ids)
        except Exception:
            logger.exception("Browser extension missing_in_browser update failed")

    duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
    return {
        "scanned": len(bookmarks),
        "alreadyImported": already_imported,
        "imported": imported,
        "failed": failed,
        "durationMs": duration_ms,
        "results": results,
    }


def _mark_missing_in_browser(installation_id: str, present_browser_ids: set[str]) -> None:
    with _state_lock:
        state = load_state()
        imports = state.get("imports")
        if not isinstance(imports, dict):
            return
        changed = False
        for key, record in list(imports.items()):
            if not isinstance(record, dict):
                continue
            if str(record.get("installationId") or "").strip() != installation_id:
                continue
            status = str(record.get("status") or "")
            if status == STATUS_DELETED_IN_START:
                continue
            browser_bookmark_id = str(record.get("browserBookmarkId") or "").strip()
            if not browser_bookmark_id or browser_bookmark_id in present_browser_ids:
                continue
            if status == STATUS_MISSING_IN_BROWSER:
                continue
            if status != STATUS_IMPORTED:
                continue
            record["status"] = STATUS_MISSING_IN_BROWSER
            record["updatedAt"] = _timestamp_now()
            imports[key] = record
            changed = True
        if changed:
            save_state(state)


def import_direct_bookmark(*, installation_id: str, title: str, url: str) -> dict:
    installation_id = str(installation_id or "").strip()
    title = str(title or "").strip()
    url = str(url or "").strip()
    if not installation_id:
        raise ValueError("installationId_required")
    if not url or not _is_valid_http_url(url):
        raise ValueError("invalid_url")

    logger.info("Browser extension direct add started")

    with config_lock():
        config = _load_migrated_config(context="browser_extension:direct")
        existing = _find_bookmark_by_url(config, url)
        if existing is not None:
            return {
                "status": "already_exists",
                "bookmarkId": str(existing.get("id") or "") or None,
            }
        bookmark = _new_extension_bookmark(
            title=title,
            url=url,
            installation_id=installation_id,
        )
        _append_bookmark(config, bookmark)
        _save_config(config)

    schedule_metadata_enrichment(bookmark["id"])
    logger.info("Browser extension direct add succeeded (bookmarkId=%s)", bookmark["id"])
    return {
        "status": "imported",
        "bookmarkId": bookmark["id"],
    }


def handle_config_deletions(old_config: dict, new_config: dict) -> bool:
    """Mark extension imports as deleted_in_start when their start bookmark disappears."""
    old_bookmarks = old_config.get("bookmarks") if isinstance(old_config.get("bookmarks"), list) else []
    new_bookmarks = new_config.get("bookmarks") if isinstance(new_config.get("bookmarks"), list) else []
    new_ids = {
        str(bookmark.get("id") or "").strip()
        for bookmark in new_bookmarks
        if isinstance(bookmark, dict) and str(bookmark.get("id") or "").strip()
    }

    removed: list[tuple[str, str, str | None]] = []
    for bookmark in old_bookmarks:
        if not isinstance(bookmark, dict):
            continue
        bookmark_id = str(bookmark.get("id") or "").strip()
        if not bookmark_id or bookmark_id in new_ids:
            continue
        installation_id = str(bookmark.get("browserExtensionInstallationId") or "").strip()
        browser_bookmark_id = str(bookmark.get("browserExtensionBookmarkId") or "").strip()
        if installation_id and browser_bookmark_id:
            removed.append((installation_id, browser_bookmark_id, bookmark_id))

    if not removed:
        # Also match by history bookmarkId for records without fields on bookmark.
        with _state_lock:
            state = load_state()
            imports = state.get("imports")
            if not isinstance(imports, dict):
                return False
            changed = False
            for record in imports.values():
                if not isinstance(record, dict):
                    continue
                if str(record.get("status") or "") == STATUS_DELETED_IN_START:
                    continue
                bookmark_id = str(record.get("bookmarkId") or "").strip()
                if bookmark_id and bookmark_id not in new_ids:
                    # Only if it existed in old config
                    if any(
                        isinstance(b, dict) and str(b.get("id") or "").strip() == bookmark_id
                        for b in old_bookmarks
                    ):
                        record["status"] = STATUS_DELETED_IN_START
                        record["updatedAt"] = _timestamp_now()
                        changed = True
            if changed:
                save_state(state)
            return changed

    with _state_lock:
        state = load_state()
        changed = False
        for installation_id, browser_bookmark_id, bookmark_id in removed:
            record = _get_import_record(state, installation_id, browser_bookmark_id)
            browser = "unknown"
            if isinstance(record, dict):
                if str(record.get("status") or "") == STATUS_DELETED_IN_START:
                    continue
                browser = str(record.get("browser") or "").strip() or "unknown"
            _set_import_record(
                state,
                installation_id=installation_id,
                browser_bookmark_id=browser_bookmark_id,
                browser=browser,
                bookmark_id=bookmark_id,
                status=STATUS_DELETED_IN_START,
                imported_at=str(record.get("importedAt")) if isinstance(record, dict) else None,
            )
            changed = True
        if changed:
            save_state(state)
        return changed


def on_config_saved(old_config: dict, new_config: dict) -> None:
    with config_lock():
        handle_config_deletions(old_config, new_config)


def rotate_api_token() -> dict:
    token, fragment = generate_api_token()
    with config_lock():
        settings = _load_settings()
        settings["browserExtension"] = fragment
        _save_settings(settings)
    logger.info("Browser extension API token rotated")
    return {
        "token": token,
        "prefix": fragment["apiTokenPrefix"],
        "createdAt": fragment["createdAt"],
    }


def revoke_api_token() -> dict:
    with config_lock():
        settings = _load_settings()
        settings["browserExtension"] = default_browser_extension_settings()
        _save_settings(settings)
    logger.info("Browser extension API token revoked")
    return {"ok": True, "configured": False}


def get_token_status() -> dict:
    settings = _load_settings()
    return public_browser_extension_settings(settings)


_BEARER_RE = re.compile(r"^Bearer\s+(.+)$", re.IGNORECASE)


def extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    match = _BEARER_RE.match(authorization.strip())
    if not match:
        return None
    token = match.group(1).strip()
    return token or None
