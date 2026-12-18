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
STATUS_LINKED_EXISTING = "linked_existing"
STATUS_DELETED_IN_START = "deleted_in_start"
STATUS_MISSING_IN_BROWSER = "missing_in_browser"

# History statuses that mean this browser bookmark ID was already processed.
PROCESSED_HISTORY_STATUSES = frozenset(
    {
        STATUS_IMPORTED,
        STATUS_LINKED_EXISTING,
        STATUS_DELETED_IN_START,
        STATUS_MISSING_IN_BROWSER,
    }
)

MAX_BATCH_SIZE = 5000
TOKEN_PREFIX = "stbe_"
TOKEN_BYTES = 32
TOKEN_LABEL_MAX = 80
DEFAULT_TOKEN_LABEL = "Browser"
# `lastUsedAt` is refreshed at most this often so a busy extension sync does
# not rewrite settings.json (and its backup) on every request.
TOKEN_TOUCH_INTERVAL_SECONDS = 900
METADATA_WORKERS = 3

# XBEL/GitHub browser sync was removed. Leftover local `browser_sync.json` files
# are unused and may be deleted manually after migration.

_config_lock = threading.RLock()
_state_lock = threading.RLock()
_paths: dict[str, Path] = {}
_load_json: Callable[..., dict] | None = None
_save_json: Callable[..., None] | None = None
_create_backup: Callable[[Path], Path] | None = None
_migrate_config: Callable[[object], dict] | None = None
_collect_bookmark_metadata: Callable[[str], Any] | None = None
_apply_metadata_to_bookmark: Callable[[dict, dict], bool] | None = None
_normalize_bookmark_url: Callable[[str], str] | None = None
_find_bookmark_by_url: Callable[[dict, str], dict | None] | None = None

_metadata_executor: ThreadPoolExecutor | None = None


def configure(
    *,
    data_dir: Path,
    load_json: Callable[..., dict],
    save_json: Callable[..., None],
    create_backup: Callable[[Path], Path | None],
    migrate_config: Callable[[object], dict],
    collect_bookmark_metadata: Callable[[str], Any],
    apply_metadata_to_bookmark: Callable[[dict, dict], bool],
    normalize_bookmark_url: Callable[[str], str],
    find_bookmark_by_url: Callable[[dict, str], dict | None],
) -> None:
    global _paths, _load_json, _save_json, _create_backup, _migrate_config
    global _collect_bookmark_metadata, _apply_metadata_to_bookmark
    global _normalize_bookmark_url, _find_bookmark_by_url, _metadata_executor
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
    _normalize_bookmark_url = normalize_bookmark_url
    _find_bookmark_by_url = find_bookmark_by_url
    if _metadata_executor is None:
        _metadata_executor = ThreadPoolExecutor(
            max_workers=METADATA_WORKERS,
            thread_name_prefix="be-meta",
        )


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
    return {"tokens": []}


def _extension_fragment(settings: object) -> object:
    """Accept either the full settings document or the `browserExtension` block."""
    if isinstance(settings, dict) and "browserExtension" in settings:
        return settings.get("browserExtension")
    return settings


def _clean_label(value: object) -> str:
    label = " ".join(str(value or "").split())[:TOKEN_LABEL_MAX]
    return label or DEFAULT_TOKEN_LABEL


def _normalize_token_record(raw: object) -> dict | None:
    if not isinstance(raw, dict):
        return None
    token_hash = str(raw.get("tokenHash") or "").strip()
    if not token_hash:
        return None
    token_id = str(raw.get("id") or "").strip() or f"token-{token_hash.rsplit(':', 1)[-1][:8]}"
    created_at = raw.get("createdAt")
    last_used_at = raw.get("lastUsedAt")
    return {
        "id": token_id,
        "label": _clean_label(raw.get("label")),
        "tokenHash": token_hash,
        "tokenPrefix": str(raw.get("tokenPrefix") or "").strip(),
        "createdAt": str(created_at).strip() or None if created_at is not None else None,
        "lastUsedAt": str(last_used_at).strip() or None if last_used_at is not None else None,
    }


def normalize_browser_extension_settings(raw: object | None) -> dict:
    source = raw if isinstance(raw, dict) else {}
    tokens: list[dict] = []
    seen: set[str] = set()
    raw_tokens = source.get("tokens")
    if isinstance(raw_tokens, list):
        for entry in raw_tokens:
            record = _normalize_token_record(entry)
            if record is None or record["id"] in seen:
                continue
            seen.add(record["id"])
            tokens.append(record)
    # Migration: a single-token install (pre multi-token) keeps working as-is.
    legacy_hash = str(source.get("apiTokenHash") or "").strip()
    if not tokens and legacy_hash:
        tokens.append(
            {
                "id": f"legacy-{legacy_hash.rsplit(':', 1)[-1][:8]}",
                "label": DEFAULT_TOKEN_LABEL,
                "tokenHash": legacy_hash,
                "tokenPrefix": str(source.get("apiTokenPrefix") or "").strip(),
                "createdAt": source.get("createdAt") or None,
                "lastUsedAt": None,
            }
        )
    return {"tokens": tokens}


def public_browser_extension_settings(settings: dict | None) -> dict:
    normalized = normalize_browser_extension_settings(_extension_fragment(settings))
    tokens = [
        {
            "id": token["id"],
            "label": token["label"],
            "tokenPrefix": token["tokenPrefix"],
            "createdAt": token["createdAt"],
            "lastUsedAt": token["lastUsedAt"],
        }
        for token in normalized["tokens"]
    ]
    return {"configured": bool(tokens), "tokens": tokens}


def merge_browser_extension_settings(existing: dict | None, incoming: dict | None) -> dict:
    """Token hashes only exist server-side: a settings save must never drop them."""
    return normalize_browser_extension_settings(_extension_fragment(existing))


def hash_api_token(token: str) -> str:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def generate_api_token(label: str = "") -> tuple[str, dict]:
    """Return (plaintext_token, token_record). Plaintext is shown once."""
    token = f"{TOKEN_PREFIX}{secrets.token_urlsafe(TOKEN_BYTES)}"
    record = {
        "id": secrets.token_hex(4),
        "label": _clean_label(label),
        "tokenHash": hash_api_token(token),
        "tokenPrefix": f"{token[:12]}…",
        "createdAt": _timestamp_now(),
        "lastUsedAt": None,
    }
    return token, record


def authenticate_api_token(provided: str | None, settings: dict | None) -> str | None:
    """Return the id of the matching token, or None when no token matches."""
    if not provided:
        return None
    normalized = normalize_browser_extension_settings(_extension_fragment(settings))
    if not normalized["tokens"]:
        return None
    candidate = hash_api_token(provided.strip())
    matched_id: str | None = None
    for record in normalized["tokens"]:
        # Compare every entry: no early exit on the first match.
        if secrets.compare_digest(candidate, record["tokenHash"]):
            matched_id = record["id"]
    return matched_id


def verify_api_token(provided: str | None, settings: dict | None) -> bool:
    return authenticate_api_token(provided, settings) is not None


def touch_token_usage(token_id: str) -> None:
    """Record when a token was last used (throttled to keep writes low)."""
    if not token_id:
        return
    with config_lock():
        settings = _load_settings()
        normalized = normalize_browser_extension_settings(settings.get("browserExtension"))
        changed = False
        for record in normalized["tokens"]:
            if record["id"] != token_id:
                continue
            last_used = record.get("lastUsedAt")
            if last_used:
                try:
                    age = datetime.now(timezone.utc).timestamp() - _parse_iso_timestamp(last_used)
                except ValueError:
                    age = TOKEN_TOUCH_INTERVAL_SECONDS
                if age < TOKEN_TOUCH_INTERVAL_SECONDS:
                    return
            record["lastUsedAt"] = _timestamp_now()
            changed = True
        if not changed:
            return
        settings["browserExtension"] = normalized
        _save_settings(settings)


def _parse_iso_timestamp(value: str) -> float:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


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


def _lookup_bookmark_by_url(config: dict, url: str) -> dict | None:
    if _find_bookmark_by_url is not None:
        return _find_bookmark_by_url(config, url)
    target = _normalize_url(url)
    bookmarks = config.get("bookmarks", [])
    if not isinstance(bookmarks, list):
        return None
    for bookmark in bookmarks:
        if not isinstance(bookmark, dict):
            continue
        existing = str(bookmark.get("url") or "").strip()
        if existing and _normalize_url(existing) == target:
            return bookmark
    return None


def _normalize_url(url: str) -> str:
    if _normalize_bookmark_url is not None:
        return _normalize_bookmark_url(url)
    return str(url or "").strip()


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
    page_url = _normalize_url(url)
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
        normalized = _normalize_url(url)
        parsed = urlparse(normalized)
    except Exception:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if not parsed.netloc:
        return False
    return True


def _history_already_processed(record: dict | None) -> bool:
    if not isinstance(record, dict):
        return False
    status = str(record.get("status") or "")
    return status in PROCESSED_HISTORY_STATUSES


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

            # 1) Browser import identity already known → never create/overwrite.
            if _history_already_processed(record):
                status = str(record.get("status") or "")
                bookmark_id = (
                    record.get("bookmarkId") if isinstance(record.get("bookmarkId"), str) else None
                )
                logger.info("Browser extension import already known (status=%s)", status)
                return {
                    "status": "already_imported",
                    "bookmarkId": bookmark_id,
                    "historyStatus": status,
                }

            # 2) URL already exists as a normal start bookmark → link history only.
            existing_by_url = _lookup_bookmark_by_url(config, url)
            if existing_by_url is not None:
                bookmark_id = str(existing_by_url.get("id") or "") or None
                _set_import_record(
                    state,
                    installation_id=installation_id,
                    browser_bookmark_id=browser_bookmark_id,
                    browser=browser,
                    bookmark_id=bookmark_id,
                    status=STATUS_LINKED_EXISTING,
                )
                save_state(state)
                logger.info(
                    "Browser extension import linked to existing bookmark (bookmarkId=%s)",
                    bookmark_id,
                )
                return {
                    "status": "already_imported",
                    "bookmarkId": bookmark_id,
                    "historyStatus": STATUS_LINKED_EXISTING,
                }

            # 3) Create a new start bookmark.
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
            if status not in {STATUS_IMPORTED, STATUS_LINKED_EXISTING}:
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
        existing = _lookup_bookmark_by_url(config, url)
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
    """Mark all history rows pointing at deleted start bookmarks as deleted_in_start."""
    old_bookmarks = old_config.get("bookmarks") if isinstance(old_config.get("bookmarks"), list) else []
    new_bookmarks = new_config.get("bookmarks") if isinstance(new_config.get("bookmarks"), list) else []
    old_ids = {
        str(bookmark.get("id") or "").strip()
        for bookmark in old_bookmarks
        if isinstance(bookmark, dict) and str(bookmark.get("id") or "").strip()
    }
    new_ids = {
        str(bookmark.get("id") or "").strip()
        for bookmark in new_bookmarks
        if isinstance(bookmark, dict) and str(bookmark.get("id") or "").strip()
    }
    removed_ids = old_ids - new_ids
    if not removed_ids:
        return False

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
            if bookmark_id and bookmark_id in removed_ids:
                record["status"] = STATUS_DELETED_IN_START
                record["updatedAt"] = _timestamp_now()
                changed = True
        if changed:
            save_state(state)
        return changed


def on_config_saved(old_config: dict, new_config: dict) -> None:
    with config_lock():
        handle_config_deletions(old_config, new_config)


def create_api_token(label: str = "") -> dict:
    """Add another named token. Existing tokens keep working."""
    token, record = generate_api_token(label)
    with config_lock():
        settings = _load_settings()
        extension = normalize_browser_extension_settings(settings.get("browserExtension"))
        extension["tokens"].append(record)
        settings["browserExtension"] = extension
        _save_settings(settings)
    logger.info("Browser extension API token created (label=%s)", record["label"])
    return {
        "ok": True,
        "id": record["id"],
        "label": record["label"],
        "token": token,
        "tokenPrefix": record["tokenPrefix"],
        "createdAt": record["createdAt"],
        "configured": True,
    }


def revoke_api_token(token_id: str | None = None) -> dict:
    """Revoke one token by id; without an id every token is revoked."""
    with config_lock():
        settings = _load_settings()
        extension = normalize_browser_extension_settings(settings.get("browserExtension"))
        tokens = extension["tokens"]
        if token_id:
            remaining = [record for record in tokens if record["id"] != token_id]
            found = len(remaining) != len(tokens)
            if not found:
                return {"ok": False, "configured": bool(tokens), "revoked": None}
            extension["tokens"] = remaining
        else:
            extension = default_browser_extension_settings()
        settings["browserExtension"] = extension
        _save_settings(settings)
    logger.info("Browser extension API token revoked (id=%s)", token_id or "all")
    return {
        "ok": True,
        "configured": bool(extension["tokens"]),
        "revoked": token_id or "all",
        "tokens": public_browser_extension_settings(extension)["tokens"],
    }


def rename_api_token(token_id: str, label: str) -> dict:
    """Rename one token. The token itself stays valid."""
    new_label = _clean_label(label)
    with config_lock():
        settings = _load_settings()
        extension = normalize_browser_extension_settings(settings.get("browserExtension"))
        target = next((record for record in extension["tokens"] if record["id"] == token_id), None)
        if target is None:
            return {"ok": False, "configured": bool(extension["tokens"]), "id": None, "label": None}
        if target["label"] != new_label:
            target["label"] = new_label
            settings["browserExtension"] = extension
            _save_settings(settings)
    logger.info("Browser extension API token renamed (id=%s, label=%s)", token_id, new_label)
    return {
        "ok": True,
        "configured": True,
        "id": token_id,
        "label": new_label,
        "tokens": public_browser_extension_settings(extension)["tokens"],
    }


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
