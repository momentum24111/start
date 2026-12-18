from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated
from urllib.parse import urljoin, urlparse, urlunparse

import httpx
import uvicorn
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent
APP_DIR = BASE_DIR / "app"

import importlib.util

_browser_extension_spec = importlib.util.spec_from_file_location(
    "browser_extension", APP_DIR / "browser_extension.py"
)
if _browser_extension_spec is None or _browser_extension_spec.loader is None:
    raise RuntimeError("browser_extension module not found")
browser_extension = importlib.util.module_from_spec(_browser_extension_spec)
_browser_extension_spec.loader.exec_module(browser_extension)

_mcp_spec = importlib.util.spec_from_file_location("mcp_server", APP_DIR / "mcp.py")
if _mcp_spec is None or _mcp_spec.loader is None:
    raise RuntimeError("mcp module not found")
mcp_server = importlib.util.module_from_spec(_mcp_spec)
sys.modules[_mcp_spec.name] = mcp_server
_mcp_spec.loader.exec_module(mcp_server)

logger = logging.getLogger("start")

STATIC_DIR = APP_DIR / "static"
DATA_DIR = APP_DIR / "data"
BACKUP_DIR = DATA_DIR / "backups"
FAVICON_CACHE_DIR = STATIC_DIR / "assets" / "favicon-cache"
THEMES_DIR = STATIC_DIR / "themes"
LANGUAGES_DIR = STATIC_DIR / "languages"

CONFIG_EXAMPLE = DATA_DIR / "config.example.json"
SETTINGS_EXAMPLE = DATA_DIR / "settings.example.json"
CONFIG_FILE = DATA_DIR / "config.json"
SETTINGS_FILE = DATA_DIR / "settings.json"

SCHEMA_VERSION = 2
BOOKMARK_SOURCE_OPTIONS = frozenset({"manual", "browser-import"})
DEFAULT_BOOKMARK_SOURCE = "manual"

INDEX_HTML_MARKER = "__START_PKG_INITIAL_APP_TITLE__"
INDEX_HTML_PATH = STATIC_DIR / "index.html"

RUNTIME_STATE: dict = {
    "last_loaded_file": None,
    "last_loaded_at": None,
    "last_load_context": None,
    "last_written_file": None,
    "last_written_at": None,
    "last_write_context": None,
    "last_config_put_summary": None,
    "last_settings_put_summary": None,
}


class FaviconRequest(BaseModel):
    url: str = Field(min_length=3, max_length=4096)


class BookmarkMetadataRequest(BaseModel):
    url: str = Field(min_length=3, max_length=4096)


class BrowserExtensionStatusResponse(BaseModel):
    success: bool = True
    application: str = "start"
    apiVersion: int = browser_extension.API_VERSION


class BrowserBookmarkImportRequest(BaseModel):
    installationId: str = Field(min_length=1, max_length=128)
    browser: str = Field(default="unknown", max_length=64)
    browserBookmarkId: str = Field(min_length=1, max_length=256)
    title: str = Field(default="", max_length=2048)
    url: str = Field(min_length=3, max_length=4096)


class BrowserBookmarkImportResponse(BaseModel):
    status: str
    bookmarkId: str | None = None


class BrowserBookmarkBatchItem(BaseModel):
    browserBookmarkId: str = Field(min_length=1, max_length=256)
    title: str = Field(default="", max_length=2048)
    url: str = Field(min_length=3, max_length=4096)


class BrowserBookmarkBatchRequest(BaseModel):
    installationId: str = Field(min_length=1, max_length=128)
    browser: str = Field(default="unknown", max_length=64)
    bookmarks: list[BrowserBookmarkBatchItem] = Field(default_factory=list)


class BrowserBookmarkBatchResult(BaseModel):
    browserBookmarkId: str
    status: str
    bookmarkId: str | None = None


class BrowserBookmarkBatchResponse(BaseModel):
    scanned: int
    alreadyImported: int
    imported: int
    failed: int
    durationMs: int
    results: list[BrowserBookmarkBatchResult]


class BrowserDirectImportRequest(BaseModel):
    installationId: str = Field(min_length=1, max_length=128)
    title: str = Field(default="", max_length=2048)
    url: str = Field(min_length=3, max_length=4096)


FETCH_HEADERS = {
    "accept": (
        "text/html,application/xhtml+xml;q=0.9,"
        "text/plain;q=0.8,*/*;q=0.5"
    ),
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    ),
}


def ensure_directories() -> None:
    for directory in (DATA_DIR, BACKUP_DIR, FAVICON_CACHE_DIR, THEMES_DIR, LANGUAGES_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def ensure_file(target: Path, source: Path) -> None:
    if not source.exists():
        raise RuntimeError(f"Missing example file: {source}")
    if not target.exists():
        shutil.copy2(source, target)


def ensure_bootstrap() -> None:
    ensure_directories()
    ensure_file(CONFIG_FILE, CONFIG_EXAMPLE)
    ensure_file(SETTINGS_FILE, SETTINGS_EXAMPLE)


def _timestamp_now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def load_json(path: Path, *, context: str = "unknown") -> dict:
    with path.open("r", encoding="utf-8") as file:
        data = json.load(file)
    RUNTIME_STATE["last_loaded_file"] = str(path.resolve())
    RUNTIME_STATE["last_loaded_at"] = _timestamp_now()
    RUNTIME_STATE["last_load_context"] = context
    return data


def save_json(path: Path, data: dict, *, context: str = "unknown") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temp_path, path)
    RUNTIME_STATE["last_written_file"] = str(path.resolve())
    RUNTIME_STATE["last_written_at"] = _timestamp_now()
    RUNTIME_STATE["last_write_context"] = context


def _normalize_bookmark_source(value: object) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in BOOKMARK_SOURCE_OPTIONS else DEFAULT_BOOKMARK_SOURCE


def _legacy_service_image(service: dict) -> str:
    cached = str(service.get("cachedIcon") or "").strip()
    icon_url = str(service.get("iconUrl") or "").strip()
    return cached or icon_url


UNSORTED_CATEGORY_ID = "unsorted"
QUICK_ACCESS_CATEGORY_ID = "quick_access"
CATEGORY_ROLE_QUICK_ACCESS = "quick_access"
FAVORITES_CATEGORY_ID = "favorites"
UNSECTIONED_SECTION_ID = "__unsectioned__"


def _normalize_bookmark(raw: dict, *, category_id: str | None = None) -> dict:
    category_ids = (
        [
            str(cid).strip()
            for cid in raw.get("categoryIds", [])
            if str(cid).strip() and str(cid).strip() != UNSORTED_CATEGORY_ID
        ]
        if isinstance(raw.get("categoryIds"), list)
        else ([category_id] if category_id and category_id != UNSORTED_CATEGORY_ID else [])
    )
    sidebar_category_ids = (
        [
            str(cid).strip()
            for cid in raw.get("sidebarCategoryIds", [])
            if str(cid).strip() and str(cid).strip() != UNSORTED_CATEGORY_ID
        ]
        if isinstance(raw.get("sidebarCategoryIds"), list)
        else []
    )
    bookmark: dict = {
        "id": str(raw.get("id") or "").strip(),
        "title": str(raw.get("title") or raw.get("name") or "").strip(),
        "url": str(raw.get("url") or "").strip(),
        "description": str(raw.get("description") or "").strip(),
        "image": str(raw.get("image") or _legacy_service_image(raw) or "").strip(),
        "categoryIds": category_ids,
        "sidebarCategoryIds": sidebar_category_ids,
        "favorite": bool(raw.get("favorite")),
        "source": _normalize_bookmark_source(raw.get("source")),
    }
    if raw.get("openMode"):
        bookmark["openMode"] = raw["openMode"]
    if raw.get("shortcut"):
        bookmark["shortcut"] = raw["shortcut"]
    domain = str(raw.get("domain") or "").strip()
    if domain:
        bookmark["domain"] = domain
    image_source = str(raw.get("imageSource") or "").strip()
    if image_source:
        bookmark["imageSource"] = image_source
    browser_id = str(raw.get("browserId") or "").strip()
    if browser_id:
        bookmark["browserId"] = browser_id
    folder_path = str(raw.get("browserFolderPath") or "").strip()
    if folder_path:
        bookmark["browserFolderPath"] = folder_path
    extension_installation_id = str(raw.get("browserExtensionInstallationId") or "").strip()
    if extension_installation_id:
        bookmark["browserExtensionInstallationId"] = extension_installation_id
    extension_bookmark_id = str(raw.get("browserExtensionBookmarkId") or "").strip()
    if extension_bookmark_id:
        bookmark["browserExtensionBookmarkId"] = extension_bookmark_id
    extension_browser = str(raw.get("browserExtensionBrowser") or "").strip()
    if extension_browser:
        bookmark["browserExtensionBrowser"] = extension_browser
    created_at = str(raw.get("createdAt") or "").strip()
    if created_at:
        bookmark["createdAt"] = created_at
    raw_assignments = raw.get("navSectionAssignments")
    if isinstance(raw_assignments, dict):
        bookmark["navSectionAssignments"] = {
            str(nav_id).strip(): str(section_id).strip()
            for nav_id, section_id in raw_assignments.items()
            if str(nav_id).strip() and str(section_id).strip()
        }
    else:
        bookmark["navSectionAssignments"] = {}
    return bookmark


def _is_quick_access_category(entry: dict) -> bool:
    category_id = str(entry.get("id") or "").strip()
    role = str(entry.get("role") or "").strip()
    return category_id == QUICK_ACCESS_CATEGORY_ID or role == CATEGORY_ROLE_QUICK_ACCESS


def _build_quick_access_category(raw: dict | None = None) -> dict:
    source = raw if isinstance(raw, dict) else {}
    return {
        "id": QUICK_ACCESS_CATEGORY_ID,
        "role": CATEGORY_ROLE_QUICK_ACCESS,
        "name": str(source.get("name") or "Quick access").strip() or "Quick access",
        "icon": str(source.get("icon") or "flash").strip() or "flash",
        "color": str(source.get("color") or "primary").strip() or "primary",
        "collapsed": bool(source.get("collapsed")),
        "type": "service-list",
        "iframeUrl": "",
        "slots": 1,
    }


def _ensure_quick_access_category(categories: list[dict]) -> list[dict]:
    quick_access_entries = [entry for entry in categories if _is_quick_access_category(entry)]
    others = [entry for entry in categories if not _is_quick_access_category(entry)]
    if quick_access_entries:
        return [_build_quick_access_category(quick_access_entries[0]), *others]
    return [_build_quick_access_category(), *others]


def _list_bookmark_list_category_ids(categories: list[dict]) -> set[str]:
    result: set[str] = set()
    for entry in categories:
        category_id = str(entry.get("id") or "").strip()
        if not category_id or _is_quick_access_category(entry):
            continue
        category_type = str(entry.get("type") or "service-list").strip().lower()
        if category_type == "iframe":
            continue
        result.add(category_id)
    return result


def _normalize_bookmark_category_assignments(
    bookmark: dict,
    *,
    list_category_ids: set[str],
    custom_sidebar_ids: set[str],
) -> dict:
    category_ids = [
        str(cid).strip()
        for cid in (bookmark.get("categoryIds") if isinstance(bookmark.get("categoryIds"), list) else [])
        if str(cid).strip() and str(cid).strip() != UNSORTED_CATEGORY_ID
    ]
    sidebar_category_ids = [
        str(cid).strip()
        for cid in (
            bookmark.get("sidebarCategoryIds") if isinstance(bookmark.get("sidebarCategoryIds"), list) else []
        )
        if str(cid).strip()
        and str(cid).strip() != UNSORTED_CATEGORY_ID
        and str(cid).strip() != QUICK_ACCESS_CATEGORY_ID
    ]

    has_quick_access = QUICK_ACCESS_CATEGORY_ID in category_ids
    homepage_ids = [cid for cid in category_ids if cid in list_category_ids]
    other_ids = [
        cid
        for cid in category_ids
        if cid != QUICK_ACCESS_CATEGORY_ID and cid not in list_category_ids
    ]
    bookmark["categoryIds"] = [
        *([QUICK_ACCESS_CATEGORY_ID] if has_quick_access else []),
        *homepage_ids,
        *other_ids,
    ]

    favorite = bool(bookmark.get("favorite")) or FAVORITES_CATEGORY_ID in sidebar_category_ids
    if favorite and FAVORITES_CATEGORY_ID not in sidebar_category_ids:
        sidebar_category_ids.append(FAVORITES_CATEGORY_ID)
    # Nur gültige Sidebar-IDs und Favoriten behalten.
    bookmark["sidebarCategoryIds"] = [
        cid
        for cid in sidebar_category_ids
        if cid == FAVORITES_CATEGORY_ID or cid in custom_sidebar_ids
    ]
    bookmark["favorite"] = FAVORITES_CATEGORY_ID in bookmark["sidebarCategoryIds"]
    return bookmark


def _normalize_category_entry(raw: dict) -> dict:
    if _is_quick_access_category(raw):
        return _build_quick_access_category(raw)
    entry = {key: value for key, value in raw.items() if key != "services"}
    entry["type"] = str(entry.get("type") or "service-list").strip().lower()
    if entry["type"] not in {"service-list", "iframe"}:
        entry["type"] = "service-list"
    entry["iframeUrl"] = str(entry.get("iframeUrl") or "").strip()
    slots = entry.get("slots")
    entry["slots"] = slots if isinstance(slots, int) and slots in (1, 2, 3) else 1
    role = str(entry.get("role") or "").strip()
    if role:
        entry["role"] = role
    return entry


def _normalize_sidebar_category_entry(raw: dict) -> dict:
    icon = str(raw.get("icon") or "folder").strip() or "folder"
    return {
        "id": str(raw.get("id") or "").strip(),
        "name": str(raw.get("name") or "").strip(),
        "icon": icon,
    }


def _normalize_sidebar_category_bookmark_order(
    raw: object, sidebar_categories: list[dict], bookmarks: list[dict]
) -> dict[str, list[str]]:
    valid_category_ids = {
        str(category.get("id") or "").strip()
        for category in sidebar_categories
        if str(category.get("id") or "").strip() and str(category.get("id") or "").strip() != UNSORTED_CATEGORY_ID
    }
    valid_bookmark_ids = {str(bookmark.get("id") or "").strip() for bookmark in bookmarks}
    valid_bookmark_ids.discard("")
    source = raw if isinstance(raw, dict) else {}
    normalized: dict[str, list[str]] = {}

    for category_id in valid_category_ids:
        listed = source.get(category_id) if isinstance(source.get(category_id), list) else []
        seen: set[str] = set()
        order: list[str] = []
        for bookmark_id in listed:
            bid = str(bookmark_id or "").strip()
            if not bid or bid not in valid_bookmark_ids or bid in seen:
                continue
            seen.add(bid)
            order.append(bid)
        for bookmark in bookmarks:
            bid = str(bookmark.get("id") or "").strip()
            sidebar_category_ids = (
                bookmark.get("sidebarCategoryIds")
                if isinstance(bookmark.get("sidebarCategoryIds"), list)
                else []
            )
            if category_id not in sidebar_category_ids or bid in seen:
                continue
            order.append(bid)
            seen.add(bid)
        normalized[category_id] = order
    return normalized


def _normalize_category_bookmark_order(
    raw: object, categories: list[dict], bookmarks: list[dict]
) -> dict[str, list[str]]:
    valid_category_ids = {str(c.get("id") or "").strip() for c in categories}
    valid_category_ids.discard("")
    valid_bookmark_ids = {str(b.get("id") or "").strip() for b in bookmarks}
    valid_bookmark_ids.discard("")
    source = raw if isinstance(raw, dict) else {}
    normalized: dict[str, list[str]] = {}

    for category_id in valid_category_ids:
        listed = source.get(category_id) if isinstance(source.get(category_id), list) else []
        seen: set[str] = set()
        order: list[str] = []
        for bookmark_id in listed:
            bid = str(bookmark_id or "").strip()
            if not bid or bid not in valid_bookmark_ids or bid in seen:
                continue
            seen.add(bid)
            order.append(bid)
        for bookmark in bookmarks:
            bid = str(bookmark.get("id") or "").strip()
            category_ids = bookmark.get("categoryIds") if isinstance(bookmark.get("categoryIds"), list) else []
            if category_id not in category_ids or bid in seen:
                continue
            order.append(bid)
            seen.add(bid)
        normalized[category_id] = order
    return normalized


def _has_legacy_services(data: dict) -> bool:
    for entry in data.get("categories", []):
        if isinstance(entry, dict) and entry.get("services"):
            return True
    return False


def _extract_legacy_bookmarks_from_categories(
    raw_categories: object,
) -> tuple[list[dict], dict[str, list[str]]]:
    """Services aus Kategorien in flache Lesezeichen überführen."""
    bookmarks: list[dict] = []
    bookmark_by_id: dict[str, dict] = {}
    category_bookmark_order: dict[str, list[str]] = {}

    for raw_category in raw_categories if isinstance(raw_categories, list) else []:
        if not isinstance(raw_category, dict):
            continue
        category_id = str(raw_category.get("id") or "").strip()
        category_type = str(raw_category.get("type") or "service-list").strip().lower()
        if category_type == "iframe":
            continue

        order: list[str] = []
        for raw_service in raw_category.get("services", []):
            if not isinstance(raw_service, dict):
                continue
            service_id = str(raw_service.get("id") or "").strip()
            if not service_id:
                continue
            if service_id in bookmark_by_id:
                existing = bookmark_by_id[service_id]
                category_ids = existing.setdefault("categoryIds", [])
                if category_id and category_id not in category_ids:
                    category_ids.append(category_id)
            else:
                bookmark = _normalize_bookmark(raw_service, category_id=category_id or None)
                bookmark["id"] = service_id
                bookmark_by_id[service_id] = bookmark
                bookmarks.append(bookmark)
            order.append(service_id)
        if category_id:
            category_bookmark_order[category_id] = order

    return bookmarks, category_bookmark_order


def _merge_bookmark_lists(existing: list[dict], legacy: list[dict]) -> list[dict]:
    by_id: dict[str, dict] = {}
    for bookmark in existing:
        bid = str(bookmark.get("id") or "").strip()
        if bid:
            by_id[bid] = bookmark
    for bookmark in legacy:
        bid = str(bookmark.get("id") or "").strip()
        if not bid:
            continue
        if bid in by_id:
            merged = by_id[bid]
            for category_id in bookmark.get("categoryIds", []):
                category_ids = merged.setdefault("categoryIds", [])
                if category_id not in category_ids:
                    category_ids.append(category_id)
            if not str(merged.get("title") or "").strip() and bookmark.get("title"):
                merged["title"] = bookmark["title"]
            if not str(merged.get("url") or "").strip() and bookmark.get("url"):
                merged["url"] = bookmark["url"]
            if not str(merged.get("image") or "").strip() and bookmark.get("image"):
                merged["image"] = bookmark["image"]
        else:
            by_id[bid] = bookmark
    return list(by_id.values())


def _normalize_nav_section_entry(raw: dict) -> dict:
    entry = raw if isinstance(raw, dict) else {}
    section_type = str(entry.get("type") or "service-list").strip().lower()
    if section_type not in {"service-list", "iframe"}:
        section_type = "service-list"
    icon = str(entry.get("icon") or "folder").strip() or "folder"
    return {
        "id": str(entry.get("id") or "").strip(),
        "name": str(entry.get("name") or "").strip(),
        "icon": icon,
        "color": str(entry.get("color") or "primary").strip() or "primary",
        "collapsed": bool(entry.get("collapsed")),
        "type": section_type,
        "iframeUrl": str(entry.get("iframeUrl") or "").strip(),
        "slots": 1,
    }


def _normalize_nav_sections(raw: object, valid_nav_ids: list[str]) -> dict[str, list[dict]]:
    source = raw if isinstance(raw, dict) else {}
    normalized: dict[str, list[dict]] = {}
    for nav_id in valid_nav_ids:
        listed = source.get(nav_id) if isinstance(source.get(nav_id), list) else []
        normalized[nav_id] = [
            section
            for section in (_normalize_nav_section_entry(entry) for entry in listed if isinstance(entry, dict))
            if section.get("id")
        ]
    return normalized


def _normalize_nav_section_order(
    raw: object, valid_nav_ids: list[str], nav_sections_by_nav_id: dict[str, list[dict]]
) -> dict[str, list[str]]:
    source = raw if isinstance(raw, dict) else {}
    normalized: dict[str, list[str]] = {}
    for nav_id in valid_nav_ids:
        listed = source.get(nav_id) if isinstance(source.get(nav_id), list) else []
        valid_ids = {str(section.get("id") or "").strip() for section in nav_sections_by_nav_id.get(nav_id, [])}
        valid_ids.discard("")
        seen: set[str] = set()
        order: list[str] = []
        for raw_id in listed:
            section_id = str(raw_id or "").strip()
            if (
                not section_id
                or (section_id not in valid_ids and section_id != UNSECTIONED_SECTION_ID)
                or section_id in seen
            ):
                continue
            seen.add(section_id)
            order.append(section_id)
        for section_id in valid_ids:
            if section_id in seen:
                continue
            seen.add(section_id)
            order.append(section_id)
        if UNSECTIONED_SECTION_ID not in seen:
            order.append(UNSECTIONED_SECTION_ID)
        normalized[nav_id] = order
    return normalized


def _normalize_bookmark_section_assignments(
    raw_assignments: object, valid_nav_ids: list[str], nav_sections_by_nav_id: dict[str, list[dict]]
) -> dict[str, str]:
    source = raw_assignments if isinstance(raw_assignments, dict) else {}
    normalized: dict[str, str] = {}
    for nav_id in valid_nav_ids:
        section_id = str(source.get(nav_id) or "").strip()
        if not section_id:
            continue
        valid_ids = {str(section.get("id") or "").strip() for section in nav_sections_by_nav_id.get(nav_id, [])}
        valid_ids.discard("")
        if section_id in valid_ids:
            normalized[nav_id] = section_id
    return normalized


def migrate_config(data: object) -> dict:
    """Legacy-Config (services in Kategorien) in einheitliches Lesezeichenmodell überführen."""
    if not isinstance(data, dict):
        return {
            "schemaVersion": SCHEMA_VERSION,
            "categories": [],
            "sidebarCategories": [],
            "bookmarks": [],
            "categoryBookmarkOrder": {},
            "sidebarCategoryBookmarkOrder": {},
            "navSections": {},
            "navSectionOrder": {},
        }

    categories = [
        _normalize_category_entry(entry)
        for entry in data.get("categories", [])
        if isinstance(entry, dict)
        and str(entry.get("id") or "").strip()
        and str(entry.get("id") or "").strip() != UNSORTED_CATEGORY_ID
    ]
    categories = _ensure_quick_access_category(categories)
    sidebar_categories = [
        _normalize_sidebar_category_entry(entry)
        for entry in data.get("sidebarCategories", [])
        if isinstance(entry, dict)
        and str(entry.get("id") or "").strip()
        and str(entry.get("id") or "").strip() != UNSORTED_CATEGORY_ID
        and str(entry.get("id") or "").strip() != QUICK_ACCESS_CATEGORY_ID
    ]
    existing_bookmarks = [
        _normalize_bookmark(entry)
        for entry in data.get("bookmarks", [])
        if isinstance(entry, dict)
    ] if isinstance(data.get("bookmarks"), list) else []

    legacy_bookmarks, legacy_order = _extract_legacy_bookmarks_from_categories(data.get("categories", []))
    bookmarks = _merge_bookmark_lists(existing_bookmarks, legacy_bookmarks)

    order_source: dict[str, list[str]] = {}
    raw_order = data.get("categoryBookmarkOrder")
    if isinstance(raw_order, dict):
        order_source.update(raw_order)
    for category_id, order in legacy_order.items():
        if category_id not in order_source or not order_source.get(category_id):
            order_source[category_id] = order
    order_source.pop(UNSORTED_CATEGORY_ID, None)

    sidebar_order_source: dict[str, list[str]] = {}
    raw_sidebar_order = data.get("sidebarCategoryBookmarkOrder")
    if isinstance(raw_sidebar_order, dict):
        sidebar_order_source.update(raw_sidebar_order)
    sidebar_order_source.pop(UNSORTED_CATEGORY_ID, None)
    sidebar_order_source.pop(QUICK_ACCESS_CATEGORY_ID, None)

    sidebar_nav_ids = [
        str(category.get("id") or "").strip()
        for category in sidebar_categories
        if str(category.get("id") or "").strip()
    ]
    nav_sections = _normalize_nav_sections(data.get("navSections"), sidebar_nav_ids)
    nav_section_order = _normalize_nav_section_order(data.get("navSectionOrder"), sidebar_nav_ids, nav_sections)
    list_category_ids = _list_bookmark_list_category_ids(categories)
    custom_sidebar_ids = set(sidebar_nav_ids)
    for bookmark in bookmarks:
        bookmark["navSectionAssignments"] = _normalize_bookmark_section_assignments(
            bookmark.get("navSectionAssignments"),
            sidebar_nav_ids,
            nav_sections,
        )
        _normalize_bookmark_category_assignments(
            bookmark,
            list_category_ids=list_category_ids,
            custom_sidebar_ids=custom_sidebar_ids,
        )

    return {
        "schemaVersion": SCHEMA_VERSION,
        "categories": categories,
        "sidebarCategories": sidebar_categories,
        "bookmarks": bookmarks,
        "categoryBookmarkOrder": _normalize_category_bookmark_order(
            order_source, categories, bookmarks
        ),
        "sidebarCategoryBookmarkOrder": _normalize_sidebar_category_bookmark_order(
            sidebar_order_source, sidebar_categories, bookmarks
        ),
        "navSections": nav_sections,
        "navSectionOrder": nav_section_order,
    }


def recover_config_from_backups() -> dict | None:
    """Versucht Lesezeichen aus dem neuesten Config-Backup wiederherzustellen."""
    if not BACKUP_DIR.exists():
        return None
    backups = sorted(
        BACKUP_DIR.glob("config.*.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for backup_file in backups:
        try:
            with backup_file.open("r", encoding="utf-8") as file:
                backup_data = json.load(file)
            migrated = migrate_config(backup_data)
            if migrated.get("bookmarks"):
                return migrated
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            continue
    return None


def create_backup(path: Path) -> Path | None:
    if not path.exists():
        return None
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    backup_file = BACKUP_DIR / f"{path.stem}.{timestamp}.json"
    shutil.copy2(path, backup_file)
    return backup_file


def list_themes() -> list[str]:
    themes: list[str] = []
    for child in THEMES_DIR.iterdir():
        if child.is_dir() and (child / "theme.css").exists():
            themes.append(child.name)
    return sorted(themes)


def list_languages() -> list[dict]:
    languages: list[dict] = []
    for file in sorted(LANGUAGES_DIR.glob("*.json")):
        content = load_json(file, context="list_languages")
        languages.append(
            {
                "code": file.stem,
                "name": content.get("meta", {}).get("name", file.stem),
            }
        )
    return languages


def normalize_page_url(raw_url: str) -> str:
    parsed = urlparse(raw_url.strip())
    if not parsed.scheme:
        return f"https://{raw_url.strip()}"
    return raw_url.strip()


def normalize_bookmark_url(raw_url: str) -> str:
    """
    Conservative URL normalization for bookmark deduplication.

    - trim whitespace
    - lowercase scheme and hostname
    - drop default ports (:80 / :443)
    - treat empty path and "/" as identical
    Does NOT strip query, fragment, www, or change http↔https.
    """
    text = str(raw_url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        return text
    hostname = (parsed.hostname or "").lower()
    if not hostname:
        return text

    if ":" in hostname:
        host_part = f"[{hostname}]"
    else:
        host_part = hostname

    port = parsed.port
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        netloc = host_part
    else:
        netloc = f"{host_part}:{port}"

    path = parsed.path or ""
    # Keep "/" when query/fragment is present so ?q=1 stays "/?q=1".
    if path == "/" and not parsed.query and not parsed.fragment:
        path = ""

    return urlunparse((scheme, netloc, path, "", parsed.query, parsed.fragment))


def find_bookmark_by_normalized_url(config: dict, url: str) -> dict | None:
    """Find a bookmark whose URL matches after normalize_bookmark_url."""
    target = normalize_bookmark_url(url)
    if not target:
        return None
    bookmarks = config.get("bookmarks", [])
    if not isinstance(bookmarks, list):
        return None
    for bookmark in bookmarks:
        if not isinstance(bookmark, dict):
            continue
        existing = str(bookmark.get("url") or "").strip()
        if not existing:
            continue
        if normalize_bookmark_url(existing) == target:
            return bookmark
    return None


def _parse_sizes_attr(sizes_val: str) -> int:
    """Largest edge length from a sizes attribute (e.g. '16x16 32x32')."""
    if not sizes_val or not sizes_val.strip():
        return 0
    lowered = sizes_val.lower()
    if "any" in lowered:
        return 256
    best = 0
    for part in re.split(r"[\s,]+", sizes_val.strip()):
        part = part.strip()
        if not part:
            continue
        match = re.match(r"^(\d+)\s*x\s*(\d+)$", part, flags=re.IGNORECASE)
        if match:
            width, height = int(match.group(1)), int(match.group(2))
            best = max(best, width, height)
    return best


def _infer_size_from_path(path: str) -> int:
    path_l = path.lower()
    for pattern in (
        r"favicon-(\d{2,4})\.png$",
        r"apple-icon-(\d{2,4})\.png$",
        r"icon-(\d{2,4})\.png$",
    ):
        match = re.search(pattern, path_l)
        if match:
            return int(match.group(1))
    return 0


def _rel_tokens(rel_raw: str) -> list[str]:
    return [t.strip().lower() for t in re.split(r"[\s,]+", rel_raw.strip()) if t.strip()]


def _rel_is_apple_touch(tokens: list[str]) -> bool:
    return any(t.startswith("apple-touch") for t in tokens)


def _link_tags(html: str) -> list[str]:
    return re.findall(r"<link\b[^>]*>", html, flags=re.IGNORECASE)


def _parse_link_tag(tag: str) -> tuple[str, str, str, str] | None:
    """href_raw, rel_raw, mime, sizes_val (may be empty)."""
    href_match = re.search(r"""href\s*=\s*["']([^"']+)["']""", tag, flags=re.IGNORECASE)
    rel_match = re.search(r"""rel\s*=\s*["']([^"']+)["']""", tag, flags=re.IGNORECASE)
    if not href_match or not rel_match:
        return None
    href_raw = href_match.group(1).strip()
    rel_raw = rel_match.group(1).strip()
    if not href_raw:
        return None
    type_match = re.search(r"""type\s*=\s*["']([^"']+)["']""", tag, flags=re.IGNORECASE)
    sizes_match = re.search(r"""sizes\s*=\s*["']([^"']+)["']""", tag, flags=re.IGNORECASE)
    mime = type_match.group(1).strip() if type_match else ""
    sizes_val = sizes_match.group(1).strip() if sizes_match else ""
    return href_raw, rel_raw, mime, sizes_val


def _entry_size_from_link(sizes_val: str, absolute: str) -> int:
    size = _parse_sizes_attr(sizes_val)
    if size == 0:
        size = _infer_size_from_path(urlparse(absolute).path or "")
    return size


def extract_web_manifest_urls(html: str, page_base_url: str) -> list[str]:
    """Absolute manifest URLs from <link rel=\"manifest\" …>."""
    seen: set[str] = set()
    out: list[str] = []
    for tag in _link_tags(html):
        parsed = _parse_link_tag(tag)
        if not parsed:
            continue
        href_raw, rel_raw, _, _ = parsed
        tokens = _rel_tokens(rel_raw)
        if "manifest" not in tokens:
            continue
        absolute = urljoin(page_base_url, href_raw)
        if absolute not in seen:
            seen.add(absolute)
            out.append(absolute)
    return out


def _html_link_svg_icon_entries(html: str, base_url: str) -> list[tuple[int, int, str]]:
    """
    Priority 0: SVG favicons from <link> (not apple-touch, not mask-icon, not manifest).
    Prefers declared image/svg+xml or .svg href (matches common high-quality icons).
    """
    out: list[tuple[int, int, str]] = []
    for tag in _link_tags(html):
        parsed = _parse_link_tag(tag)
        if not parsed:
            continue
        href_raw, rel_raw, mime, sizes_val = parsed
        tokens = _rel_tokens(rel_raw)
        if "manifest" in tokens:
            continue
        if _rel_is_apple_touch(tokens):
            continue
        rel_lower = rel_raw.lower()
        if "mask-icon" in rel_lower:
            continue
        if "icon" not in rel_lower:
            continue
        mime_l = mime.lower()
        path_l = (urlparse(href_raw).path or "").lower()
        is_svg = "image/svg+xml" in mime_l or path_l.endswith(".svg")
        if not is_svg:
            continue
        absolute = urljoin(base_url, href_raw)
        size = _entry_size_from_link(sizes_val, absolute)
        out.append((0, size, absolute))
    return out


def _html_link_png_non_apple_entries(html: str, base_url: str) -> list[tuple[int, int, str]]:
    """Priority 1: PNG from <link rel=…icon…> (excluding apple-touch)."""
    out: list[tuple[int, int, str]] = []
    for tag in _link_tags(html):
        parsed = _parse_link_tag(tag)
        if not parsed:
            continue
        href_raw, rel_raw, mime, sizes_val = parsed
        tokens = _rel_tokens(rel_raw)
        if "manifest" in tokens:
            continue
        if _rel_is_apple_touch(tokens):
            continue
        rel_lower = rel_raw.lower()
        if "mask-icon" in rel_lower:
            continue
        if "icon" not in rel_lower:
            continue
        mime_l = mime.lower()
        path_l = (urlparse(href_raw).path or "").lower()
        is_png = "image/png" in mime_l or path_l.endswith(".png")
        if not is_png:
            continue
        absolute = urljoin(base_url, href_raw)
        size = _entry_size_from_link(sizes_val, absolute)
        out.append((1, size, absolute))
    return out


def _html_link_apple_png_entries(html: str, base_url: str) -> list[tuple[int, int, str]]:
    """Priority 2: PNG apple-touch icons."""
    out: list[tuple[int, int, str]] = []
    for tag in _link_tags(html):
        parsed = _parse_link_tag(tag)
        if not parsed:
            continue
        href_raw, rel_raw, mime, sizes_val = parsed
        tokens = _rel_tokens(rel_raw)
        if "manifest" in tokens:
            continue
        if not _rel_is_apple_touch(tokens):
            continue
        mime_l = mime.lower()
        path_l = (urlparse(href_raw).path or "").lower()
        is_png = "image/png" in mime_l or path_l.endswith(".png")
        if not is_png:
            continue
        absolute = urljoin(base_url, href_raw)
        size = _entry_size_from_link(sizes_val, absolute)
        out.append((2, size, absolute))
    return out


def _manifest_png_entries_from_data(data: dict, manifest_url: str) -> list[tuple[int, int, str]]:
    """Priority 1: PNG icons declared in a Web App Manifest (same bucket as HTML PNG icons)."""
    out: list[tuple[int, int, str]] = []
    icons = data.get("icons")
    if not isinstance(icons, list):
        return out
    for icon in icons:
        if not isinstance(icon, dict):
            continue
        src = icon.get("src")
        if not isinstance(src, str) or not src.strip():
            continue
        href = src.strip()
        absolute = urljoin(manifest_url, href)
        mime = str(icon.get("type") or "").lower()
        path_l = (urlparse(absolute).path or "").lower()
        is_png = "image/png" in mime or path_l.endswith(".png")
        if not is_png:
            continue
        sizes_val = str(icon.get("sizes") or "")
        size = _entry_size_from_link(sizes_val, absolute)
        out.append((1, size, absolute))
    return out


async def _collect_manifest_png_entries(
    client: httpx.AsyncClient, html: str, page_base_url: str
) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    for manifest_url in extract_web_manifest_urls(html, page_base_url):
        try:
            response = await client.get(
                manifest_url,
                headers={
                    "accept": (
                        "application/manifest+json,application/json;q=0.9,"
                        "text/plain;q=0.1,*/*;q=0.05"
                    )
                },
            )
            response.raise_for_status()
            if len(response.content) > 2_000_000:
                continue
            data = json.loads(response.text.lstrip("\ufeff"))
            if not isinstance(data, dict):
                continue
            out.extend(_manifest_png_entries_from_data(data, manifest_url))
        except Exception:
            continue
    return out


def _finalize_favicon_candidates(scored: list[tuple[int, int, str]]) -> list[str]:
    """Sort by ascending priority, then descending declared size; first occurrence wins per URL."""
    scored.sort(key=lambda row: (row[0], -row[1]))
    seen: set[str] = set()
    ordered: list[str] = []
    for _, _, url in scored:
        if url in seen:
            continue
        seen.add(url)
        ordered.append(url)
    return ordered


def is_probably_image_url(url: str) -> bool:
    path = Path(urlparse(url).path or "")
    return path.suffix.lower() in {".ico", ".png", ".svg", ".jpg", ".jpeg", ".webp", ".gif"}


def is_valid_image_bytes(data: bytes) -> bool:
    """Reject HTML/text error pages saved with a fake image extension."""
    if len(data) < 12:
        return False
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if len(data) >= 6 and data[:3] == b"GIF" and data[3:6] in (b"87a", b"89a"):
        return True
    if len(data) >= 3 and data[:2] == b"\xff\xd8":
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if len(data) >= 4 and data[:4] == b"\x00\x00\x01\x00":
        return True
    sample = data[: min(len(data), 8192)].lstrip().lower()
    if sample.startswith(b"<svg"):
        return True
    if sample.startswith(b"<?xml") and b"<svg" in data[: min(len(data), 16384)].lower():
        return True
    return False


def _meta_tag_content(page_html: str, *keys: str) -> str:
    for key in keys:
        patterns = (
            rf'<meta[^>]+(?:property|name)\s*=\s*["\']{re.escape(key)}["\'][^>]+content\s*=\s*["\']([^"\']+)["\']',
            rf'<meta[^>]+content\s*=\s*["\']([^"\']+)["\'][^>]+(?:property|name)\s*=\s*["\']{re.escape(key)}["\']',
        )
        for pattern in patterns:
            match = re.search(pattern, page_html, flags=re.IGNORECASE)
            if match:
                return html.unescape(match.group(1).strip())
    return ""


def extract_page_title(page_html: str) -> str:
    meta_title = _meta_tag_content(page_html, "og:title", "twitter:title")
    if meta_title:
        return meta_title
    match = re.search(r"<title[^>]*>([^<]+)</title>", page_html, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    return html.unescape(re.sub(r"\s+", " ", match.group(1)).strip())


def extract_page_description(page_html: str) -> str:
    return _meta_tag_content(page_html, "og:description", "twitter:description", "description")


def extract_preview_image_url(page_html: str, base_url: str) -> str:
    for key in ("og:image", "og:image:url", "twitter:image", "twitter:image:src"):
        raw = _meta_tag_content(page_html, key)
        if raw:
            return urljoin(base_url, raw)
    return ""


def _extract_og_image_url(page_html: str, base_url: str) -> str:
    for key in ("og:image", "og:image:url"):
        raw = _meta_tag_content(page_html, key)
        if raw:
            return urljoin(base_url, raw)
    return ""


def _extract_twitter_image_url(page_html: str, base_url: str) -> str:
    for key in ("twitter:image", "twitter:image:src"):
        raw = _meta_tag_content(page_html, key)
        if raw:
            return urljoin(base_url, raw)
    return ""


def _html_link_apple_icon_entries(html: str, base_url: str) -> list[tuple[int, str]]:
    """Largest apple-touch icons (any image format)."""
    out: list[tuple[int, str]] = []
    for tag in _link_tags(html):
        parsed = _parse_link_tag(tag)
        if not parsed:
            continue
        href_raw, rel_raw, _, sizes_val = parsed
        tokens = _rel_tokens(rel_raw)
        if "manifest" in tokens:
            continue
        if not _rel_is_apple_touch(tokens):
            continue
        absolute = urljoin(base_url, href_raw)
        size = _entry_size_from_link(sizes_val, absolute)
        out.append((size, absolute))
    return out


def _largest_png_favicon_url(
    html: str, base_url: str, manifest_entries: list[tuple[int, int, str]]
) -> str:
    scored: list[tuple[int, str]] = [
        (size, url) for _, size, url in _html_link_png_non_apple_entries(html, base_url)
    ]
    scored.extend((size, url) for _, size, url in manifest_entries)
    if not scored:
        return ""
    scored.sort(key=lambda row: -row[0])
    return scored[0][1]


async def resolve_bookmark_preview_image(
    client: httpx.AsyncClient, html: str, final_url: str
) -> tuple[str, str]:
    """
    Preview image URL and source key with priority:
    og:image, twitter:image, apple-touch-icon, largest PNG favicon, favicon.ico
    """
    base = final_url
    parsed_final = urlparse(final_url)
    page_favicon_ico = f"{parsed_final.scheme}://{parsed_final.netloc}/favicon.ico"

    image = _extract_og_image_url(html, base)
    if image:
        return image, "og_image"

    image = _extract_twitter_image_url(html, base)
    if image:
        return image, "twitter_image"

    apple_entries = _html_link_apple_icon_entries(html, base)
    if apple_entries:
        apple_entries.sort(key=lambda row: -row[0])
        return apple_entries[0][1], "apple_touch_icon"

    manifest_entries = await _collect_manifest_png_entries(client, html, base)
    image = _largest_png_favicon_url(html, base, manifest_entries)
    if image:
        return image, "png_favicon"

    return page_favicon_ico, "favicon"


def format_hostname_domain(hostname: str) -> str:
    host = str(hostname or "").strip().lower()
    if host.startswith("www."):
        return host[4:]
    return host


def bookmark_metadata_failure(page_url: str) -> dict:
    parsed = urlparse(page_url)
    return {
        "ok": False,
        "title": "",
        "description": "",
        "image": "",
        "imageSource": "",
        "domain": format_hostname_domain(parsed.hostname or ""),
    }


async def fetch_page_html(raw_url: str) -> tuple[str, str]:
    page_url = normalize_page_url(raw_url)
    async with httpx.AsyncClient(follow_redirects=True, timeout=6.0) as client:
        response = await client.get(
            page_url,
            headers=FETCH_HEADERS,
        )
        response.raise_for_status()
        return response.text, str(response.url)


async def resolve_favicon_candidates(raw_url: str) -> list[str]:
    """
    Build ordered favicon URLs (first working download wins in post_favicon):

    0. SVG <link rel=…icon…> (not apple-touch / mask-icon / manifest)
    1. Largest PNG from manifest icons and non–apple-touch <link> icons
    2. Largest PNG apple-touch-icon
    3. /favicon.ico on the final document origin (after redirects)
    4. /favicon.ico on the origin of the URL entered by the user
    """
    page_url = normalize_page_url(raw_url)
    parsed_input = urlparse(page_url)
    input_origin = f"{parsed_input.scheme}://{parsed_input.netloc}"
    input_favicon_ico = f"{input_origin}/favicon.ico"

    if is_probably_image_url(page_url):
        return [page_url]

    scored: list[tuple[int, int, str]] = []

    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=6.0) as client:
            response = await client.get(
                page_url,
                headers=FETCH_HEADERS,
            )
            response.raise_for_status()
            final = urlparse(str(response.url))
            page_origin = f"{final.scheme}://{final.netloc}"
            page_favicon_ico = f"{page_origin}/favicon.ico"

            content_type = (response.headers.get("content-type") or "").lower()
            if "html" not in content_type:
                scored.append((3, 0, page_favicon_ico))
                scored.append((4, 0, input_favicon_ico))
                return _finalize_favicon_candidates(scored)

            base = str(response.url)
            html = response.text
            scored.extend(_html_link_svg_icon_entries(html, base))
            scored.extend(_html_link_png_non_apple_entries(html, base))
            scored.extend(await _collect_manifest_png_entries(client, html, base))
            scored.extend(_html_link_apple_png_entries(html, base))
            scored.append((3, 0, page_favicon_ico))
            scored.append((4, 0, input_favicon_ico))
    except Exception:
        scored.append((3, 0, input_favicon_ico))
        scored.append((4, 0, input_favicon_ico))

    return _finalize_favicon_candidates(scored)


def apply_metadata_to_bookmark(bookmark: dict, metadata: dict) -> bool:
    """Apply the same fields as the UI 'Informationen neu laden' path."""
    if not bookmark or not isinstance(metadata, dict) or metadata.get("ok") is False:
        return False
    changed = False
    title = str(metadata.get("title") or "").strip()
    if title:
        bookmark["title"] = title
        changed = True
    description = str(metadata.get("description") or "").strip()
    if description != str(bookmark.get("description") or "").strip():
        bookmark["description"] = description
        changed = True
    domain = str(metadata.get("domain") or "").strip()
    if domain and domain != str(bookmark.get("domain") or "").strip():
        bookmark["domain"] = domain
        changed = True
    image = str(metadata.get("image") or "").strip()
    if image and image != str(bookmark.get("image") or "").strip():
        bookmark["image"] = image
        changed = True
    image_source = str(metadata.get("imageSource") or "").strip()
    if image_source and image_source != str(bookmark.get("imageSource") or "").strip():
        bookmark["imageSource"] = image_source
        changed = True
    return changed


def collect_bookmark_metadata_sync(raw_url: str) -> dict:
    """Synchronous wrapper used by browser-extension background enrichment."""
    page_url = normalize_page_url(raw_url)
    if is_probably_image_url(page_url):
        parsed = urlparse(page_url)
        return {
            "ok": True,
            "title": "",
            "description": "",
            "image": page_url,
            "imageSource": "favicon",
            "domain": format_hostname_domain(parsed.hostname or ""),
        }
    try:
        with httpx.Client(follow_redirects=True, timeout=10.0) as client:
            response = client.get(page_url, headers=FETCH_HEADERS)
            response.raise_for_status()
            final_url = str(response.url)
            html_text = response.text
            image, image_source = _resolve_bookmark_preview_image_sync(client, html_text, final_url)
    except Exception:
        return bookmark_metadata_failure(page_url)

    title = extract_page_title(html_text)
    description = extract_page_description(html_text)
    parsed = urlparse(final_url)
    domain = format_hostname_domain(parsed.hostname or "")
    return {
        "ok": True,
        "title": title,
        "description": description,
        "image": image,
        "imageSource": image_source,
        "domain": domain,
    }


def _resolve_bookmark_preview_image_sync(
    client: httpx.Client, html_text: str, final_url: str
) -> tuple[str, str]:
    base = final_url
    parsed_final = urlparse(final_url)
    page_favicon_ico = f"{parsed_final.scheme}://{parsed_final.netloc}/favicon.ico"

    image = _extract_og_image_url(html_text, base)
    if image:
        return image, "og_image"

    image = _extract_twitter_image_url(html_text, base)
    if image:
        return image, "twitter_image"

    apple_entries = _html_link_apple_icon_entries(html_text, base)
    if apple_entries:
        apple_entries.sort(key=lambda row: -row[0])
        return apple_entries[0][1], "apple_touch_icon"

    manifest_entries = _collect_manifest_png_entries_sync(client, html_text, base)
    image = _largest_png_favicon_url(html_text, base, manifest_entries)
    if image:
        return image, "png_favicon"

    return page_favicon_ico, "favicon"


def _collect_manifest_png_entries_sync(
    client: httpx.Client, html_text: str, base_url: str
) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []
    for manifest_url in extract_web_manifest_urls(html_text, base_url):
        try:
            response = client.get(
                manifest_url,
                headers={
                    "accept": (
                        "application/manifest+json,application/json;q=0.9,"
                        "text/plain;q=0.1,*/*;q=0.05"
                    )
                },
            )
            response.raise_for_status()
            if len(response.content) > 2_000_000:
                continue
            data = json.loads(response.text.lstrip("\ufeff"))
            if not isinstance(data, dict):
                continue
            out.extend(_manifest_png_entries_from_data(data, manifest_url))
        except Exception:
            continue
    return out


async def collect_bookmark_metadata(raw_url: str) -> dict:
    """Shared metadata collector for UI 'Informationen neu laden' and API."""
    page_url = normalize_page_url(raw_url)
    if is_probably_image_url(page_url):
        parsed = urlparse(page_url)
        return {
            "ok": True,
            "title": "",
            "description": "",
            "image": page_url,
            "imageSource": "favicon",
            "domain": format_hostname_domain(parsed.hostname or ""),
        }

    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=10.0) as client:
            response = await client.get(
                page_url,
                headers=FETCH_HEADERS,
            )
            response.raise_for_status()
            final_url = str(response.url)
            html_text = response.text
            image, image_source = await resolve_bookmark_preview_image(client, html_text, final_url)
    except Exception:
        return bookmark_metadata_failure(page_url)

    title = extract_page_title(html_text)
    description = extract_page_description(html_text)
    parsed = urlparse(final_url)
    domain = format_hostname_domain(parsed.hostname or "")

    return {
        "ok": True,
        "title": title,
        "description": description,
        "image": image,
        "imageSource": image_source,
        "domain": domain,
    }


@asynccontextmanager
async def lifespan(_: FastAPI):
    ensure_bootstrap()
    browser_extension.configure(
        data_dir=DATA_DIR,
        load_json=load_json,
        save_json=save_json,
        create_backup=create_backup,
        migrate_config=migrate_config,
        collect_bookmark_metadata=collect_bookmark_metadata_sync,
        apply_metadata_to_bookmark=apply_metadata_to_bookmark,
        normalize_bookmark_url=normalize_bookmark_url,
        find_bookmark_by_url=find_bookmark_by_normalized_url,
    )
    browser_extension.ensure_bootstrap()
    yield


app = FastAPI(title="Start", version="2.3.0", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def add_no_cache_headers(request, call_next):
    """Force revalidation of the shell and static assets after a deploy.

    StaticFiles sends ETag/Last-Modified but no Cache-Control, so browsers may
    keep an old app.js for hours after an update. The app is small; a conditional
    request per asset is cheap.
    """
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/static/") or path in {"/", "/index.html"}:
        response.headers["Cache-Control"] = "no-cache"
    return response


def config_needs_save(raw: object, migrated: dict) -> bool:
    if not isinstance(raw, dict):
        return True
    if int(raw.get("schemaVersion") or 1) < SCHEMA_VERSION:
        return True
    if not isinstance(raw.get("bookmarks"), list):
        return True
    if _has_legacy_services(raw):
        return True
    raw_bookmarks = raw.get("bookmarks") if isinstance(raw.get("bookmarks"), list) else []
    migrated_bookmarks = migrated.get("bookmarks") if isinstance(migrated.get("bookmarks"), list) else []
    if len(migrated_bookmarks) > len(raw_bookmarks):
        return True
    return False


@app.get("/api/config")
def get_config() -> dict:
    raw = load_json(CONFIG_FILE, context="api:get_config")
    migrated = migrate_config(raw)
    if not migrated.get("bookmarks") and migrated.get("categories"):
        recovered = recover_config_from_backups()
        if recovered:
            migrated = recovered
    if config_needs_save(raw, migrated):
        create_backup(CONFIG_FILE)
        save_json(CONFIG_FILE, migrated, context="api:get_config:migrate")
    return migrated


@app.put("/api/config")
def put_config(payload: dict) -> dict:
    with browser_extension.config_lock():
        old_config = migrate_config(load_json(CONFIG_FILE, context="api:put_config:before"))
        normalized = migrate_config(payload)
        encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True).encode("utf-8")
        categories = normalized.get("categories", [])
        bookmarks = normalized.get("bookmarks", [])
        RUNTIME_STATE["last_config_put_summary"] = {
            "at": _timestamp_now(),
            "sha256": hashlib.sha256(encoded).hexdigest(),
            "bytes": len(encoded),
            "category_count": len(categories) if isinstance(categories, list) else 0,
            "bookmark_count": len(bookmarks) if isinstance(bookmarks, list) else 0,
        }
        create_backup(CONFIG_FILE)
        save_json(CONFIG_FILE, normalized, context="api:put_config")
        browser_extension.on_config_saved(old_config, normalized)
    return {"ok": True}


def _sanitize_settings_for_client(settings: dict) -> dict:
    sanitized = dict(settings) if isinstance(settings, dict) else {}
    sanitized.pop("browserSync", None)
    sanitized["browserExtension"] = browser_extension.public_browser_extension_settings(sanitized)
    sanitized["agentAccess"] = mcp_server.public_agent_access_settings(sanitized.get("agentAccess"))
    return sanitized


@app.get("/api/settings")
def get_settings() -> dict:
    settings = load_json(SETTINGS_FILE, context="api:get_settings")
    if not isinstance(settings, dict):
        settings = {}
    if "browserExtension" not in settings:
        settings["browserExtension"] = browser_extension.default_browser_extension_settings()
    if "agentAccess" not in settings:
        settings["agentAccess"] = mcp_server.default_agent_access_settings()
    return _sanitize_settings_for_client(settings)


@app.put("/api/settings")
def put_settings(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid settings payload")
    existing = load_json(SETTINGS_FILE, context="api:put_settings:before")
    if not isinstance(existing, dict):
        existing = {}
    merged = dict(payload)
    merged.pop("browserSync", None)
    merged["browserExtension"] = browser_extension.merge_browser_extension_settings(
        existing,
        payload.get("browserExtension"),
    )
    # Agent tokens are managed only through the dedicated endpoints. A settings
    # save must never overwrite or drop the stored hashes.
    merged["agentAccess"] = mcp_server.normalize_agent_access_settings(existing.get("agentAccess"))
    encoded = json.dumps(merged, ensure_ascii=False, sort_keys=True).encode("utf-8")
    RUNTIME_STATE["last_settings_put_summary"] = {
        "at": _timestamp_now(),
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "bytes": len(encoded),
        "keys": sorted(merged.keys()),
    }
    create_backup(SETTINGS_FILE)
    save_json(SETTINGS_FILE, merged, context="api:put_settings")
    return {"ok": True}


@app.get("/api/debug/storage")
def get_debug_storage() -> dict:
    return {
        "runtime": {
            "pid": os.getpid(),
            "cwd": str(Path.cwd().resolve()),
            "base_dir": str(BASE_DIR.resolve()),
            "argv": list(sys.argv),
            "python_executable": sys.executable,
        },
        "paths": {
            "config_file": str(CONFIG_FILE.resolve()),
            "settings_file": str(SETTINGS_FILE.resolve()),
            "config_example": str(CONFIG_EXAMPLE.resolve()),
            "settings_example": str(SETTINGS_EXAMPLE.resolve()),
        },
        "last_io": dict(RUNTIME_STATE),
        "files": {
            "config_exists": CONFIG_FILE.exists(),
            "settings_exists": SETTINGS_FILE.exists(),
            "config_mtime": datetime.fromtimestamp(CONFIG_FILE.stat().st_mtime).isoformat(timespec="seconds")
            if CONFIG_FILE.exists()
            else None,
            "settings_mtime": datetime.fromtimestamp(SETTINGS_FILE.stat().st_mtime).isoformat(timespec="seconds")
            if SETTINGS_FILE.exists()
            else None,
        },
    }


def _exec_same_process() -> None:
    """Prozess durch denselben Interpreter mit identischen Argumenten ersetzen."""
    time.sleep(0.35)
    os.execv(sys.executable, [sys.executable, *sys.argv])


@app.post("/api/restart")
def post_restart() -> dict:
    threading.Thread(target=_exec_same_process, daemon=True).start()
    return {"ok": True}


@app.get("/api/themes")
def get_themes() -> dict:
    return {"themes": list_themes()}


@app.get("/api/languages")
def get_languages() -> dict:
    return {"languages": list_languages()}


@app.post("/api/bookmark-metadata")
async def post_bookmark_metadata(payload: BookmarkMetadataRequest) -> dict:
    return await collect_bookmark_metadata(payload.url)


def require_browser_extension_auth(
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    token = browser_extension.extract_bearer_token(authorization)
    settings = load_json(SETTINGS_FILE, context="browser_extension:auth")
    token_id = browser_extension.authenticate_api_token(token, settings)
    if token_id is None:
        raise HTTPException(status_code=401, detail="Unauthorized")
    browser_extension.touch_token_usage(token_id)


@app.get("/api/browser-extension/status", response_model=BrowserExtensionStatusResponse)
def get_browser_extension_status(
    _: None = Depends(require_browser_extension_auth),
) -> BrowserExtensionStatusResponse:
    return BrowserExtensionStatusResponse(
        success=True,
        application="start",
        apiVersion=browser_extension.API_VERSION,
    )


@app.post("/api/browser-extension/bookmarks", response_model=BrowserBookmarkImportResponse)
def post_browser_extension_bookmark(
    payload: BrowserBookmarkImportRequest,
    _: None = Depends(require_browser_extension_auth),
) -> BrowserBookmarkImportResponse:
    try:
        result = browser_extension.import_browser_bookmark(
            installation_id=payload.installationId,
            browser=payload.browser,
            browser_bookmark_id=payload.browserBookmarkId,
            title=payload.title,
            url=payload.url,
        )
    except ValueError as exc:
        code = str(exc)
        if code == "invalid_url":
            raise HTTPException(status_code=400, detail="Invalid URL") from exc
        raise HTTPException(status_code=400, detail="Invalid request") from exc
    return BrowserBookmarkImportResponse(
        status=str(result.get("status") or "failed"),
        bookmarkId=result.get("bookmarkId"),
    )


@app.post("/api/browser-extension/bookmarks/sync", response_model=BrowserBookmarkBatchResponse)
def post_browser_extension_bookmarks_sync(
    payload: BrowserBookmarkBatchRequest,
    _: None = Depends(require_browser_extension_auth),
) -> BrowserBookmarkBatchResponse:
    if len(payload.bookmarks) > browser_extension.MAX_BATCH_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"Batch exceeds maximum of {browser_extension.MAX_BATCH_SIZE} bookmarks",
        )
    try:
        result = browser_extension.import_browser_bookmarks_batch(
            installation_id=payload.installationId,
            browser=payload.browser,
            bookmarks=[item.model_dump() for item in payload.bookmarks],
        )
    except ValueError as exc:
        code = str(exc)
        if code == "batch_too_large":
            raise HTTPException(
                status_code=400,
                detail=f"Batch exceeds maximum of {browser_extension.MAX_BATCH_SIZE} bookmarks",
            ) from exc
        raise HTTPException(status_code=400, detail="Invalid request") from exc
    return BrowserBookmarkBatchResponse(
        scanned=int(result.get("scanned") or 0),
        alreadyImported=int(result.get("alreadyImported") or 0),
        imported=int(result.get("imported") or 0),
        failed=int(result.get("failed") or 0),
        durationMs=int(result.get("durationMs") or 0),
        results=[
            BrowserBookmarkBatchResult(
                browserBookmarkId=str(item.get("browserBookmarkId") or ""),
                status=str(item.get("status") or "failed"),
                bookmarkId=item.get("bookmarkId"),
            )
            for item in result.get("results") or []
            if isinstance(item, dict)
        ],
    )


@app.post("/api/browser-extension/bookmarks/direct", response_model=BrowserBookmarkImportResponse)
def post_browser_extension_bookmark_direct(
    payload: BrowserDirectImportRequest,
    _: None = Depends(require_browser_extension_auth),
) -> BrowserBookmarkImportResponse:
    try:
        result = browser_extension.import_direct_bookmark(
            installation_id=payload.installationId,
            title=payload.title,
            url=payload.url,
        )
    except ValueError as exc:
        code = str(exc)
        if code == "invalid_url":
            raise HTTPException(status_code=400, detail="Invalid URL") from exc
        raise HTTPException(status_code=400, detail="Invalid request") from exc
    return BrowserBookmarkImportResponse(
        status=str(result.get("status") or "failed"),
        bookmarkId=result.get("bookmarkId"),
    )


class BrowserExtensionTokenRequest(BaseModel):
    label: str = Field(default=browser_extension.DEFAULT_TOKEN_LABEL, max_length=browser_extension.TOKEN_LABEL_MAX)


@app.get("/api/settings/browser-extension/tokens")
def get_browser_extension_tokens() -> dict:
    """UI endpoint: named tokens (hashes stay server-side)."""
    return browser_extension.get_token_status()


@app.post("/api/settings/browser-extension/tokens")
def post_browser_extension_token(payload: BrowserExtensionTokenRequest) -> dict:
    """UI endpoint (behind reverse-proxy auth). Returns plaintext token once."""
    return browser_extension.create_api_token(payload.label)


@app.post("/api/settings/browser-extension/tokens/{token_id}/revoke")
def post_revoke_browser_extension_token(token_id: str):
    result = browser_extension.revoke_api_token(token_id)
    if not result.get("ok"):
        return JSONResponse({"ok": False, "detail": "Token not found"}, status_code=404)
    return result


@app.post("/api/settings/browser-extension/tokens/{token_id}/rename")
def post_rename_browser_extension_token(token_id: str, payload: BrowserExtensionTokenRequest):
    """Rename a token; the token value itself stays valid."""
    result = browser_extension.rename_api_token(token_id, payload.label)
    if not result.get("ok"):
        return JSONResponse({"ok": False, "detail": "Token not found"}, status_code=404)
    return result


# Legacy single-token endpoints: they keep working for older clients but no
# longer clobber other tokens.
@app.post("/api/settings/browser-extension/generate-token")
def post_generate_browser_extension_token() -> dict:
    result = browser_extension.create_api_token(browser_extension.DEFAULT_TOKEN_LABEL)
    return {
        "ok": True,
        "id": result["id"],
        "label": result["label"],
        "token": result["token"],
        "prefix": result["tokenPrefix"],
        "createdAt": result["createdAt"],
        "configured": True,
    }


@app.post("/api/settings/browser-extension/revoke-token")
def post_revoke_all_browser_extension_tokens() -> dict:
    return browser_extension.revoke_api_token()


@app.get("/api/settings/browser-extension/status")
def get_browser_extension_token_status() -> dict:
    return browser_extension.get_token_status()


class _StartStore:
    """Adapter between the MCP module and the app's JSON persistence."""

    def lock(self):
        return browser_extension.config_lock()

    def load_config(self) -> dict:
        return migrate_config(load_json(CONFIG_FILE, context="mcp:load_config"))

    def save_config(self, config: dict) -> dict:
        with browser_extension.config_lock():
            old_config = migrate_config(load_json(CONFIG_FILE, context="mcp:save_config:before"))
            normalized = migrate_config(config)
            create_backup(CONFIG_FILE)
            save_json(CONFIG_FILE, normalized, context="mcp:save_config")
            browser_extension.on_config_saved(old_config, normalized)
        return normalized

    def load_settings(self) -> dict:
        settings = load_json(SETTINGS_FILE, context="mcp:load_settings")
        if not isinstance(settings, dict):
            settings = {}
        if "agentAccess" not in settings:
            settings["agentAccess"] = mcp_server.default_agent_access_settings()
        return settings

    def save_settings(self, settings: dict) -> None:
        normalized = dict(settings)
        normalized["agentAccess"] = mcp_server.normalize_agent_access_settings(
            normalized.get("agentAccess")
        )
        create_backup(SETTINGS_FILE)
        save_json(SETTINGS_FILE, normalized, context="mcp:save_settings")


def _mcp_timestamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


async def cache_favicon_for_url(raw_url: str) -> dict:
    """Download and cache the best favicon for a URL. Shared by UI and MCP."""
    candidates = await resolve_favicon_candidates(raw_url)
    last_error: Exception | None = None

    async with httpx.AsyncClient(follow_redirects=True, timeout=6.0) as client:
        for candidate_url in candidates:
            file_hash = hashlib.sha256(candidate_url.encode("utf-8")).hexdigest()[:24]
            suffix = Path(urlparse(candidate_url).path).suffix or ".ico"
            if len(suffix) > 5:
                suffix = ".ico"
            filename = f"{file_hash}{suffix}"
            target_file = FAVICON_CACHE_DIR / filename

            if target_file.exists():
                cached = target_file.read_bytes()
                if is_valid_image_bytes(cached):
                    return {
                        "path": f"/static/assets/favicon-cache/{filename}",
                        "sourceUrl": candidate_url,
                    }
                try:
                    target_file.unlink()
                except OSError:
                    pass

            try:
                response = await client.get(candidate_url)
                response.raise_for_status()
            except Exception as exc:
                last_error = exc
                continue

            body = response.content
            if not is_valid_image_bytes(body):
                last_error = ValueError("Response is not a valid image")
                continue

            try:
                target_file.write_bytes(body)
            except OSError as exc:
                last_error = exc
                continue

            return {
                "path": f"/static/assets/favicon-cache/{filename}",
                "sourceUrl": candidate_url,
            }

    if last_error is not None:
        raise HTTPException(status_code=400, detail=f"Favicon download failed: {last_error}") from last_error
    raise HTTPException(status_code=400, detail="Favicon download failed")


@app.post("/api/favicon")
async def post_favicon(payload: FaviconRequest) -> dict:
    return await cache_favicon_for_url(payload.url)


mcp_server.install(
    app,
    mcp_server.Deps(
        store=_StartStore(),
        normalize_url=normalize_page_url,
        metadata=collect_bookmark_metadata,
        favicon=cache_favicon_for_url,
        now=_mcp_timestamp,
    ),
)


@app.exception_handler(RuntimeError)
def runtime_error_handler(_, exc: RuntimeError) -> JSONResponse:
    return JSONResponse(status_code=500, content={"detail": str(exc)})


def _build_index_html() -> str:
    """Liefert index.html mit festem Starttitel (kein sichtbarer Platzhalter beim ersten Paint)."""
    ensure_bootstrap()
    # appTitle aus settings.json wird nicht mehr verwendet; alte Dateien bleiben lesbar.
    escaped = html.escape("Start", quote=False)
    template = INDEX_HTML_PATH.read_text(encoding="utf-8")
    if INDEX_HTML_MARKER not in template:
        raise RuntimeError(f"Missing inject marker {INDEX_HTML_MARKER!r} in index.html")
    return template.replace(INDEX_HTML_MARKER, escaped)


@app.get("/")
@app.get("/index.html")
def get_app_index() -> HTMLResponse:
    body = _build_index_html()
    return HTMLResponse(
        content=body,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store"},
    )


@app.api_route("/api/{full_path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
def api_not_found(full_path: str):
    """Ensure unknown /api/* paths return 404 instead of StaticFiles 405."""
    raise HTTPException(status_code=404, detail="Not Found")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="root")


if __name__ == "__main__":
    uvicorn.run("app:app", host="0.0.0.0", port=8080, reload=False)
