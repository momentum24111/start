"""MCP server for Start.

The server lives inside the FastAPI process: one container, one JSON store, one
set of permissions. It speaks JSON-RPC 2.0 over HTTP POST on ``/mcp`` and is
authenticated with a bearer token created in the settings UI. A token acts with
the same rights as the person using the dashboard -- the only exception is token
management itself, which is deliberately UI-only so an agent cannot grant
itself new credentials.

No SDK, no database, no second process: this module only uses the standard
library plus FastAPI, which is already a dependency of the app.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, ContextManager, Protocol

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

TOKEN_PREFIX = "stmc_"
TOKEN_BYTES = 32
TOKEN_LABEL_MAX = 80
TOKEN_TOUCH_INTERVAL_SECONDS = 30.0

PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER_NAME = "start"
SERVER_VERSION = "2.2.0"

#: Must match app.py. Both are part of the public config schema (version 2).
QUICK_ACCESS_CATEGORY_ID = "quick_access"
FAVORITES_CATEGORY_ID = "favorites"
UNSORTED_CATEGORY_ID = "unsorted"

MAX_BOOKMARK_RESULTS = 500

THEMES = ("dark", "light")
ELEMENT_SIZES = ("small", "medium", "large")


class ToolError(Exception):
    """A tool failed in a way the caller can act on (not a protocol error)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class Store(Protocol):
    """The pieces of app.py the MCP server needs, injected explicitly."""

    def lock(self) -> ContextManager: ...
    def load_config(self) -> dict: ...
    def save_config(self, config: dict) -> dict: ...
    def load_settings(self) -> dict: ...
    def save_settings(self, settings: dict) -> None: ...


@dataclass
class Deps:
    store: Store
    normalize_url: Callable[[str], str]
    metadata: Callable[[str], Awaitable[dict]]
    favicon: Callable[[str], Awaitable[dict | None]]
    now: Callable[[], str]


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------


def hash_token(token: str) -> str:
    return f"sha256:{hashlib.sha256(token.encode('utf-8')).hexdigest()}"


def default_agent_access_settings() -> dict:
    return {"tokens": []}


def normalize_agent_access_settings(source: object) -> dict:
    if not isinstance(source, dict):
        return default_agent_access_settings()
    raw_tokens = source.get("tokens")
    tokens: list[dict] = []
    if isinstance(raw_tokens, list):
        for raw in raw_tokens:
            if not isinstance(raw, dict):
                continue
            token_id = str(raw.get("id") or "").strip()
            token_hash = str(raw.get("tokenHash") or "").strip()
            if not token_id or not token_hash:
                continue
            tokens.append(
                {
                    "id": token_id,
                    "label": str(raw.get("label") or "Agent").strip()[:TOKEN_LABEL_MAX] or "Agent",
                    "tokenHash": token_hash,
                    "tokenPrefix": str(raw.get("tokenPrefix") or "").strip(),
                    "createdAt": raw.get("createdAt") or None,
                    "lastUsedAt": raw.get("lastUsedAt") or None,
                }
            )
    return {"tokens": tokens}


def public_agent_access_settings(settings: object) -> dict:
    normalized = normalize_agent_access_settings(settings)
    return {
        "tokens": [
            {
                "id": token["id"],
                "label": token["label"],
                "tokenPrefix": token["tokenPrefix"],
                "createdAt": token["createdAt"],
                "lastUsedAt": token["lastUsedAt"],
            }
            for token in normalized["tokens"]
        ]
    }


def _generate_token() -> tuple[str, dict]:
    token = f"{TOKEN_PREFIX}{secrets.token_urlsafe(TOKEN_BYTES)}"
    record = {
        "id": secrets.token_hex(4),
        "label": "Agent",
        "tokenHash": hash_token(token),
        "tokenPrefix": f"{token[:12]}…",
        "createdAt": _utc_now(),
        "lastUsedAt": None,
    }
    return token, record


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _bearer_token(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("bearer "):
        return None
    return header[7:].strip() or None


def _authorize(deps: Deps, token: str | None, *, touch: bool = True) -> bool:
    if not token or not token.startswith(TOKEN_PREFIX):
        return False
    candidate = hash_token(token)
    with deps.store.lock():
        settings = deps.store.load_settings()
        access = normalize_agent_access_settings(settings.get("agentAccess"))
        matched = None
        for record in access["tokens"]:
            # Compare every entry: no early exit on the first match.
            if secrets.compare_digest(candidate, record["tokenHash"]):
                matched = record
        if matched is None:
            return False
        if touch:
            last_used = matched.get("lastUsedAt")
            now = time.time()
            stale = True
            if last_used:
                try:
                    stale = now - _parse_iso(last_used) >= TOKEN_TOUCH_INTERVAL_SECONDS
                except ValueError:
                    stale = True
            if stale:
                matched["lastUsedAt"] = _utc_now()
                settings["agentAccess"] = access
                deps.store.save_settings(settings)
        return True


def _parse_iso(value: str) -> float:
    text = str(value).replace("Z", "+00:00")
    return datetime.fromisoformat(text).timestamp()


def create_token(deps: Deps, label: str) -> dict:
    token, record = _generate_token()
    record["label"] = label or "Agent"
    with deps.store.lock():
        settings = deps.store.load_settings()
        access = normalize_agent_access_settings(settings.get("agentAccess"))
        access["tokens"].append(record)
        settings["agentAccess"] = access
        deps.store.save_settings(settings)
    return {
        "id": record["id"],
        "label": record["label"],
        "token": token,
        "tokenPrefix": record["tokenPrefix"],
        "createdAt": record["createdAt"],
    }


def revoke_token(deps: Deps, token_id: str) -> bool:
    with deps.store.lock():
        settings = deps.store.load_settings()
        access = normalize_agent_access_settings(settings.get("agentAccess"))
        remaining = [record for record in access["tokens"] if record["id"] != token_id]
        if len(remaining) == len(access["tokens"]):
            return False
        access["tokens"] = remaining
        settings["agentAccess"] = access
        deps.store.save_settings(settings)
    return True


# ---------------------------------------------------------------------------
# Small helpers for tools
# ---------------------------------------------------------------------------


def _text(value: object, *, limit: int = 4096) -> str:
    return str(value or "").strip()[:limit]


def _require_text(args: dict, key: str, *, limit: int = 4096) -> str:
    value = _text(args.get(key), limit=limit)
    if not value:
        raise ToolError("MISSING_FIELD", f"'{key}' is required")
    return value


def _flag(args: dict, key: str, default: bool) -> bool:
    value = args.get(key)
    return default if value is None else bool(value)


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:48] or secrets.token_hex(4)


def _unique_id(base: str, taken: set[str]) -> str:
    candidate = base
    suffix = 2
    while candidate in taken:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _search_key(value: str) -> str:
    return re.sub(r"\s+", " ", value.lower()).strip()


def _find_category(config: dict, key: str) -> dict | None:
    wanted = _search_key(key)
    if not wanted:
        return None
    categories = [entry for entry in config.get("categories", []) if isinstance(entry, dict)]
    for entry in categories:
        if wanted == _search_key(str(entry.get("id") or "")):
            return entry
    for entry in config.get("categories", []) + config.get("sidebarCategories", []):
        if isinstance(entry, dict) and wanted == _search_key(str(entry.get("slug") or "")):
            return entry
    for entry in categories:
        if wanted == _search_key(str(entry.get("name") or "")):
            return entry
    for entry in config.get("sidebarCategories", []):
        if isinstance(entry, dict) and wanted == _search_key(str(entry.get("name") or "")):
            return entry
    return None


def _create_category(config: dict, name: str, *, icon: str = "folder", color: str = "primary") -> dict:
    taken = {str(entry.get("id") or "") for entry in config.get("categories", []) if isinstance(entry, dict)}
    taken |= {str(entry.get("id") or "") for entry in config.get("sidebarCategories", []) if isinstance(entry, dict)}
    category_id = _unique_id(_slugify(name), taken)
    entry = {
        "id": category_id,
        "name": name,
        "icon": icon or "folder",
        "color": color or "primary",
        "collapsed": False,
        "type": "service-list",
        "iframeUrl": "",
        "slots": 1,
    }
    config.setdefault("categories", []).append(entry)
    config.setdefault("categoryBookmarkOrder", {})[category_id] = []
    return entry


def _resolve_category_ids(
    config: dict,
    args: dict,
    *,
    create_missing: bool,
) -> list[str]:
    keys: list[str] = []
    raw_list = args.get("categoryIds")
    if isinstance(raw_list, list):
        keys.extend(str(item).strip() for item in raw_list if str(item).strip())
    single = _text(args.get("category"))
    if single:
        keys.append(single)
    resolved: list[str] = []
    for key in keys:
        if key == UNSORTED_CATEGORY_ID:
            continue
        category = _find_category(config, key)
        if category is None and create_missing:
            category = _create_category(config, key)
        if category is None:
            raise ToolError("CATEGORY_NOT_FOUND", f"Category '{key}' does not exist")
        category_id = str(category.get("id") or "")
        if category_id and category_id not in resolved:
            resolved.append(category_id)
    return resolved


def _set_favorite(bookmark: dict, favorite: bool) -> None:
    sidebar_ids = [
        str(cid)
        for cid in (bookmark.get("sidebarCategoryIds") if isinstance(bookmark.get("sidebarCategoryIds"), list) else [])
        if str(cid)
    ]
    if favorite and FAVORITES_CATEGORY_ID not in sidebar_ids:
        sidebar_ids.append(FAVORITES_CATEGORY_ID)
    if not favorite:
        sidebar_ids = [cid for cid in sidebar_ids if cid != FAVORITES_CATEGORY_ID]
    bookmark["sidebarCategoryIds"] = sidebar_ids
    bookmark["favorite"] = favorite


def _bookmark_public(bookmark: dict) -> dict:
    return {
        "id": bookmark.get("id"),
        "title": bookmark.get("title"),
        "url": bookmark.get("url"),
        "description": bookmark.get("description"),
        "image": bookmark.get("image"),
        "domain": bookmark.get("domain"),
        "categoryIds": list(bookmark.get("categoryIds") or []),
        "sidebarCategoryIds": list(bookmark.get("sidebarCategoryIds") or []),
        "favorite": bool(bookmark.get("favorite")),
        "openMode": bookmark.get("openMode") or "current-tab",
        "source": bookmark.get("source") or "manual",
        "createdAt": bookmark.get("createdAt"),
    }


def _category_public(config: dict, entry: dict) -> dict:
    category_id = str(entry.get("id") or "")
    bookmarks = [
        bookmark
        for bookmark in config.get("bookmarks", [])
        if category_id and category_id in (bookmark.get("categoryIds") or [])
    ]
    return {
        "id": category_id,
        "name": entry.get("name"),
        "icon": entry.get("icon"),
        "color": entry.get("color"),
        "type": entry.get("type") or "service-list",
        "slots": entry.get("slots") or 1,
        "collapsed": bool(entry.get("collapsed")),
        "bookmarkCount": len(bookmarks),
    }


def _host_label(url: str) -> str:
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or url).replace("www.", "")
    return host


def _find_bookmark(config: dict, bookmark_id: str) -> dict:
    for bookmark in config.get("bookmarks", []):
        if str(bookmark.get("id") or "") == bookmark_id:
            return bookmark
    raise ToolError("BOOKMARK_NOT_FOUND", f"No bookmark with id '{bookmark_id}'")


def _insert_bookmark(config: dict, bookmark: dict) -> None:
    config.setdefault("bookmarks", []).append(bookmark)
    for category_id in bookmark.get("categoryIds") or []:
        order = config.setdefault("categoryBookmarkOrder", {}).setdefault(category_id, [])
        if bookmark["id"] not in order:
            order.append(bookmark["id"])


def _new_bookmark_id(config: dict) -> str:
    taken = {str(entry.get("id") or "") for entry in config.get("bookmarks", []) if isinstance(entry, dict)}
    while True:
        candidate = secrets.token_hex(4)
        if candidate not in taken:
            return candidate


async def _build_bookmark(args: dict, deps: Deps, config: dict, *, default_category: str | None) -> dict:
    raw_url = _require_text(args, "url")
    url = deps.normalize_url(raw_url)
    meta: dict = {}
    if _flag(args, "fetchMetadata", True):
        try:
            meta = await deps.metadata(url) or {}
        except Exception:
            meta = {}
        if not meta.get("ok"):
            meta = {}
    title = _text(args.get("title"), limit=300) or _text(meta.get("title"), limit=300) or _host_label(url)
    description = _text(args.get("description"), limit=1000) or _text(meta.get("description"), limit=1000)
    image = _text(args.get("image"), limit=4096)
    image_source = _text(args.get("imageSource"), limit=40)
    if not image and meta.get("image"):
        image = _text(meta.get("image"), limit=4096)
        image_source = _text(meta.get("imageSource"), limit=40)
    if not image and _flag(args, "fetchFavicon", True):
        try:
            cached = await deps.favicon(url)
        except Exception:
            cached = None
        if isinstance(cached, dict) and cached.get("path"):
            image = str(cached["path"])
            image_source = "favicon"
    category_keys = args.get("categoryIds")
    if not category_keys and not _text(args.get("category")) and default_category:
        args = dict(args)
        args["category"] = default_category
    category_ids = _resolve_category_ids(
        config,
        args,
        create_missing=_flag(args, "createCategoryIfMissing", bool(default_category)),
    )
    bookmark = {
        "id": _new_bookmark_id(config),
        "title": title,
        "url": url,
        "description": description,
        "image": image,
        "categoryIds": category_ids,
        "sidebarCategoryIds": [],
        "favorite": False,
        "source": "manual",
        "openMode": _text(args.get("openMode"), limit=20) or "new-tab",
        "domain": _text(meta.get("domain"), limit=200) or _host_label(url),
        "createdAt": deps.now(),
    }
    if image:
        bookmark["imageSource"] = image_source or "favicon"
    _set_favorite(bookmark, _flag(args, "favorite", False))
    return bookmark


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


def _object_schema(properties: dict, required: tuple[str, ...] = ()) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def _string(description: str, *, max_length: int = 4096) -> dict:
    return {"type": "string", "description": description, "maxLength": max_length}


def _boolean(description: str, *, default: bool | None = None) -> dict:
    schema: dict = {"type": "boolean", "description": description}
    if default is not None:
        schema["default"] = default
    return schema


def _string_array(description: str) -> dict:
    return {"type": "array", "description": description, "items": {"type": "string"}}


async def tool_get_overview(args: dict, deps: Deps) -> dict:
    config = deps.store.load_config()
    settings = deps.store.load_settings()
    categories = [entry for entry in config.get("categories", []) if isinstance(entry, dict)]
    bookmarks = [entry for entry in config.get("bookmarks", []) if isinstance(entry, dict)]
    sidebar = [entry for entry in config.get("sidebarCategories", []) if isinstance(entry, dict)]
    favorites = [entry for entry in bookmarks if entry.get("favorite")]
    return {
        "application": "Start",
        "version": SERVER_VERSION,
        "schemaVersion": config.get("schemaVersion"),
        "counts": {
            "categories": len(categories),
            "bookmarks": len(bookmarks),
            "sidebarCategories": len(sidebar),
            "favorites": len(favorites),
        },
        "categories": [
            {
                "id": entry.get("id"),
                "name": entry.get("name"),
                "icon": entry.get("icon"),
                "type": entry.get("type") or "service-list",
                "bookmarkCount": len(
                    [
                        bookmark
                        for bookmark in bookmarks
                        if str(entry.get("id") or "") in (bookmark.get("categoryIds") or [])
                    ]
                ),
            }
            for entry in categories
        ],
        "navigation": [
            {
                "id": entry.get("id"),
                "name": entry.get("name"),
                "icon": entry.get("icon"),
                "bookmarkCount": len(
                    [
                        bookmark
                        for bookmark in bookmarks
                        if str(entry.get("id") or "") in (bookmark.get("sidebarCategoryIds") or [])
                    ]
                ),
            }
            for entry in sidebar
        ],
        "favorites": [
            {"id": bookmark.get("id"), "title": bookmark.get("title"), "url": bookmark.get("url")}
            for bookmark in favorites
        ],
        "settings": {
            "theme": settings.get("theme"),
            "language": settings.get("language"),
            "elementSize": settings.get("elementSize"),
        },
    }


async def tool_list_categories(args: dict, deps: Deps) -> dict:
    config = deps.store.load_config()
    items = [
        _category_public(config, entry)
        for entry in config.get("categories", [])
        if isinstance(entry, dict)
    ]
    sidebar = [
        {
            "id": entry.get("id"),
            "name": entry.get("name"),
            "icon": entry.get("icon"),
            "slug": entry.get("slug"),
            "bookmarkCount": len(
                [
                    bookmark
                    for bookmark in config.get("bookmarks", [])
                    if str(entry.get("id") or "") in (bookmark.get("sidebarCategoryIds") or [])
                ]
            ),
        }
        for entry in config.get("sidebarCategories", [])
        if isinstance(entry, dict)
    ]
    return {"categories": items, "sidebarCategories": sidebar}


async def tool_list_bookmarks(args: dict, deps: Deps) -> dict:
    config = deps.store.load_config()
    category_key = _text(args.get("category"))
    query = _search_key(_text(args.get("query")))
    favorite_only = _flag(args, "favorite", False)
    limit = args.get("limit")
    limit = int(limit) if isinstance(limit, (int, float)) and 0 < int(limit) <= MAX_BOOKMARK_RESULTS else 100

    category_id: str | None = None
    if category_key and category_key not in {UNSORTED_CATEGORY_ID, FAVORITES_CATEGORY_ID, QUICK_ACCESS_CATEGORY_ID}:
        category = _find_category(config, category_key)
        if category is None:
            raise ToolError("CATEGORY_NOT_FOUND", f"Category '{category_key}' does not exist")
        category_id = str(category.get("id") or "")

    results: list[dict] = []
    for bookmark in config.get("bookmarks", []):
        if not isinstance(bookmark, dict):
            continue
        if favorite_only and not bookmark.get("favorite"):
            continue
        if category_key == UNSORTED_CATEGORY_ID and (bookmark.get("categoryIds") or []):
            continue
        if category_key == FAVORITES_CATEGORY_ID and not bookmark.get("favorite"):
            continue
        if category_id and category_id not in (bookmark.get("categoryIds") or []):
            continue
        if query:
            haystack = " ".join(
                str(bookmark.get(key) or "")
                for key in ("title", "url", "description", "domain", "shortcut")
            )
            if query not in _search_key(haystack):
                continue
        results.append(_bookmark_public(bookmark))
    return {"count": len(results), "items": results[:limit], "truncated": len(results) > limit}


async def tool_get_bookmark(args: dict, deps: Deps) -> dict:
    config = deps.store.load_config()
    return _bookmark_public(_find_bookmark(config, _require_text(args, "id", limit=64)))


async def tool_create_bookmark(args: dict, deps: Deps) -> dict:
    config = deps.store.load_config()
    bookmark = await _build_bookmark(args, deps, config, default_category=None)
    _insert_bookmark(config, bookmark)
    saved = deps.store.save_config(config)
    for entry in saved.get("bookmarks", []):
        if entry.get("id") == bookmark["id"]:
            return {"created": True, "bookmark": _bookmark_public(entry)}
    return {"created": True, "bookmark": _bookmark_public(bookmark)}


async def tool_add_service(args: dict, deps: Deps) -> dict:
    config = deps.store.load_config()
    category_name = _text(args.get("category"), limit=80) or "Services"
    bookmark = await _build_bookmark(args, deps, config, default_category=category_name)
    _insert_bookmark(config, bookmark)
    saved = deps.store.save_config(config)
    for entry in saved.get("bookmarks", []):
        if entry.get("id") == bookmark["id"]:
            bookmark = entry
            break
    category = _find_category(saved, category_name)
    return {
        "created": True,
        "bookmark": _bookmark_public(bookmark),
        "category": {"id": category.get("id"), "name": category.get("name")} if category else None,
    }


async def tool_update_bookmark(args: dict, deps: Deps) -> dict:
    config = deps.store.load_config()
    bookmark = _find_bookmark(config, _require_text(args, "id", limit=64))
    if "title" in args:
        bookmark["title"] = _require_text(args, "title", limit=300)
    if "url" in args:
        bookmark["url"] = deps.normalize_url(_require_text(args, "url"))
    if "description" in args:
        bookmark["description"] = _text(args.get("description"), limit=1000)
    if "image" in args:
        bookmark["image"] = _text(args.get("image"), limit=4096)
        bookmark["imageSource"] = _text(args.get("imageSource"), limit=40) or "manual"
    if "openMode" in args:
        bookmark["openMode"] = _text(args.get("openMode"), limit=20) or "current-tab"
    if "favorite" in args:
        _set_favorite(bookmark, bool(args.get("favorite")))
    if "category" in args or "categoryIds" in args:
        category_ids = _resolve_category_ids(
            config,
            args,
            create_missing=_flag(args, "createCategoryIfMissing", False),
        )
        bookmark["categoryIds"] = category_ids
    if "sidebarCategoryIds" in args and isinstance(args.get("sidebarCategoryIds"), list):
        bookmark["sidebarCategoryIds"] = [
            str(value).strip() for value in args["sidebarCategoryIds"] if str(value).strip()
        ]
    saved = deps.store.save_config(config)
    for entry in saved.get("bookmarks", []):
        if entry.get("id") == bookmark["id"]:
            return {"updated": True, "bookmark": _bookmark_public(entry)}
    return {"updated": True, "bookmark": _bookmark_public(bookmark)}


async def tool_delete_bookmark(args: dict, deps: Deps) -> dict:
    if args.get("confirm") is not True:
        raise ToolError("CONFIRM_REQUIRED", "Pass confirm=true to delete a bookmark")
    config = deps.store.load_config()
    bookmark_id = _require_text(args, "id", limit=64)
    bookmark = _find_bookmark(config, bookmark_id)
    removed = _bookmark_public(bookmark)
    config["bookmarks"] = [
        entry for entry in config.get("bookmarks", []) if entry.get("id") != bookmark_id
    ]
    for order in (config.get("categoryBookmarkOrder") or {}).values():
        if isinstance(order, list) and bookmark_id in order:
            order.remove(bookmark_id)
    for order in (config.get("sidebarCategoryBookmarkOrder") or {}).values():
        if isinstance(order, list) and bookmark_id in order:
            order.remove(bookmark_id)
    deps.store.save_config(config)
    return {"deleted": True, "bookmark": removed}


async def tool_create_category(args: dict, deps: Deps) -> dict:
    config = deps.store.load_config()
    name = _require_text(args, "name", limit=80)
    existing = _find_category(config, name)
    if existing is not None:
        raise ToolError("CATEGORY_EXISTS", f"Category '{name}' already exists")
    category = _create_category(
        config,
        name,
        icon=_text(args.get("icon"), limit=40) or "folder",
        color=_text(args.get("color"), limit=40) or "primary",
    )
    slots = args.get("slots")
    if isinstance(slots, int) and slots in (1, 2, 3):
        category["slots"] = slots
    saved = deps.store.save_config(config)
    for entry in saved.get("categories", []):
        if entry.get("id") == category["id"]:
            return {"created": True, "category": _category_public(saved, entry)}
    return {"created": True, "category": _category_public(saved, category)}


async def tool_update_category(args: dict, deps: Deps) -> dict:
    config = deps.store.load_config()
    category = _find_category(config, _require_text(args, "id", limit=80))
    if category is None:
        raise ToolError("CATEGORY_NOT_FOUND", "Category does not exist")
    if str(category.get("id")) in (QUICK_ACCESS_CATEGORY_ID, FAVORITES_CATEGORY_ID):
        if _flag(args, "allowProtected", False) is not True:
            raise ToolError("PROTECTED_CATEGORY", "This built-in category cannot be renamed")
    for key, limit in (("name", 80), ("icon", 40), ("color", 40), ("iframeUrl", 4096)):
        if key in args:
            value = _text(args.get(key), limit=limit)
            if key == "name" and not value:
                raise ToolError("MISSING_FIELD", "'name' cannot be empty")
            category[key] = value
    if "collapsed" in args:
        category["collapsed"] = bool(args.get("collapsed"))
    if "slots" in args and isinstance(args.get("slots"), int) and args["slots"] in (1, 2, 3):
        category["slots"] = args["slots"]
    if "type" in args:
        kind = _text(args.get("type"), limit=20)
        category["type"] = kind if kind in {"service-list", "iframe"} else "service-list"
    saved = deps.store.save_config(config)
    for entry in saved.get("categories", []):
        if entry.get("id") == category.get("id"):
            return {"updated": True, "category": _category_public(saved, entry)}
    return {"updated": True, "category": _category_public(saved, category)}


async def tool_delete_category(args: dict, deps: Deps) -> dict:
    if args.get("confirm") is not True:
        raise ToolError("CONFIRM_REQUIRED", "Pass confirm=true to delete a category")
    config = deps.store.load_config()
    category = _find_category(config, _require_text(args, "id", limit=80))
    if category is None:
        raise ToolError("CATEGORY_NOT_FOUND", "Category does not exist")
    category_id = str(category.get("id") or "")
    if category_id == QUICK_ACCESS_CATEGORY_ID:
        raise ToolError("PROTECTED_CATEGORY", "The quick access category cannot be deleted")
    moved_to = _text(args.get("moveBookmarksTo"), limit=80)
    target_id = None
    if moved_to:
        target = _find_category(config, moved_to)
        if target is None:
            raise ToolError("CATEGORY_NOT_FOUND", f"Target category '{moved_to}' does not exist")
        target_id = str(target.get("id") or "")
    affected = 0
    for bookmark in config.get("bookmarks", []):
        category_ids = [
            str(cid) for cid in (bookmark.get("categoryIds") or []) if str(cid) != category_id
        ]
        if category_id in (bookmark.get("categoryIds") or []):
            affected += 1
        if target_id and target_id not in category_ids:
            category_ids.append(target_id)
        bookmark["categoryIds"] = category_ids
    config["categories"] = [
        entry for entry in config.get("categories", []) if str(entry.get("id")) != category_id
    ]
    if isinstance(config.get("categoryBookmarkOrder"), dict):
        config["categoryBookmarkOrder"].pop(category_id, None)
    deps.store.save_config(config)
    return {"deleted": True, "id": category_id, "bookmarksUpdated": affected}


async def tool_move_bookmarks(args: dict, deps: Deps) -> dict:
    config = deps.store.load_config()
    ids = args.get("bookmarkIds")
    if not isinstance(ids, list) or not ids:
        raise ToolError("MISSING_FIELD", "'bookmarkIds' must be a non-empty array")
    category = _find_category(config, _require_text(args, "category", limit=80))
    if category is None:
        raise ToolError("CATEGORY_NOT_FOUND", "Category does not exist")
    category_id = str(category.get("id") or "")
    mode = _text(args.get("mode"), limit=10) or "add"
    if mode not in {"add", "replace", "remove"}:
        raise ToolError("INVALID_ARGUMENT", "'mode' must be add, replace or remove")
    moved = 0
    for bookmark_id in [str(value).strip() for value in ids if str(value).strip()]:
        bookmark = _find_bookmark(config, bookmark_id)
        current = [str(cid) for cid in (bookmark.get("categoryIds") or [])]
        if mode == "remove":
            next_ids = [cid for cid in current if cid != category_id]
        elif mode == "replace":
            next_ids = [category_id]
        else:
            next_ids = current if category_id in current else [*current, category_id]
        bookmark["categoryIds"] = next_ids
        moved += 1
    saved = deps.store.save_config(config)
    return {"updated": moved, "category": {"id": category_id, "name": category.get("name")}, "mode": mode}


async def tool_reorder_bookmarks(args: dict, deps: Deps) -> dict:
    config = deps.store.load_config()
    category = _find_category(config, _require_text(args, "category", limit=80))
    if category is None:
        raise ToolError("CATEGORY_NOT_FOUND", "Category does not exist")
    category_id = str(category.get("id") or "")
    ids = args.get("bookmarkIds")
    if not isinstance(ids, list) or not ids:
        raise ToolError("MISSING_FIELD", "'bookmarkIds' must be a non-empty array")
    wanted = []
    for value in ids:
        bookmark = _find_bookmark(config, str(value).strip())
        if category_id not in (bookmark.get("categoryIds") or []):
            raise ToolError("NOT_IN_CATEGORY", f"Bookmark '{bookmark['id']}' is not in '{category.get('name')}'")
        if bookmark["id"] not in wanted:
            wanted.append(bookmark["id"])
    current = [
        str(value)
        for value in (config.get("categoryBookmarkOrder") or {}).get(category_id, [])
        if str(value) not in wanted
    ]
    config.setdefault("categoryBookmarkOrder", {})[category_id] = [*wanted, *current]
    deps.store.save_config(config)
    return {"updated": True, "category": {"id": category_id, "name": category.get("name")}, "order": config["categoryBookmarkOrder"][category_id]}


async def tool_get_settings(args: dict, deps: Deps) -> dict:
    settings = deps.store.load_settings()
    return {
        "theme": settings.get("theme"),
        "language": settings.get("language"),
        "categoryAccentStrength": settings.get("categoryAccentStrength"),
        "elementSize": settings.get("elementSize"),
        "globalShortcuts": settings.get("globalShortcuts") or {},
        "activeNavId": settings.get("activeNavId"),
    }


async def tool_update_settings(args: dict, deps: Deps) -> dict:
    changed: dict = {}
    with deps.store.lock():
        settings = deps.store.load_settings()
        if "theme" in args:
            theme = _text(args.get("theme"), limit=20)
            if theme not in THEMES:
                raise ToolError("INVALID_ARGUMENT", f"'theme' must be one of {', '.join(THEMES)}")
            settings["theme"] = theme
            changed["theme"] = theme
        if "language" in args:
            language = _text(args.get("language"), limit=10)
            if not language:
                raise ToolError("INVALID_ARGUMENT", "'language' must not be empty")
            settings["language"] = language
            changed["language"] = language
        if "elementSize" in args:
            size = _text(args.get("elementSize"), limit=20)
            if size not in ELEMENT_SIZES:
                raise ToolError("INVALID_ARGUMENT", f"'elementSize' must be one of {', '.join(ELEMENT_SIZES)}")
            settings["elementSize"] = size
            changed["elementSize"] = size
        if "categoryAccentStrength" in args:
            value = args.get("categoryAccentStrength")
            if not isinstance(value, (int, float)) or not 0 <= int(value) <= 100:
                raise ToolError("INVALID_ARGUMENT", "'categoryAccentStrength' must be between 0 and 100")
            settings["categoryAccentStrength"] = int(value)
            changed["categoryAccentStrength"] = int(value)
        deps.store.save_settings(settings)
    return {"updated": True, "settings": changed}


async def tool_replace_config(args: dict, deps: Deps) -> dict:
    if args.get("confirm") is not True:
        raise ToolError("CONFIRM_REQUIRED", "Pass confirm=true to replace the whole configuration")
    config = args.get("config")
    if not isinstance(config, dict):
        raise ToolError("INVALID_ARGUMENT", "'config' must be an object")
    saved = deps.store.save_config(config)
    return {
        "replaced": True,
        "counts": {
            "categories": len(saved.get("categories", [])),
            "bookmarks": len(saved.get("bookmarks", [])),
            "sidebarCategories": len(saved.get("sidebarCategories", [])),
        },
    }


TOOLS: tuple[dict, ...] = (
    {
        "name": "get_overview",
        "title": "Get overview",
        "description": "Compact overview of the dashboard: categories, bookmark counts, navigation and settings.",
        "inputSchema": _object_schema({}),
        "handler": tool_get_overview,
    },
    {
        "name": "list_categories",
        "title": "List categories",
        "description": "List homepage categories and navigation categories with their bookmark counts.",
        "inputSchema": _object_schema({}),
        "handler": tool_list_categories,
    },
    {
        "name": "list_bookmarks",
        "title": "List bookmarks",
        "description": "List or search bookmarks. Filter by category, free text or favorites.",
        "inputSchema": _object_schema(
            {
                "category": _string("Category id, slug or name, or 'unsorted' / 'favorites'."),
                "query": _string("Free-text search over title, URL, description and domain."),
                "favorite": _boolean("Only return favorites."),
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_BOOKMARK_RESULTS, "default": 100},
            }
        ),
        "handler": tool_list_bookmarks,
    },
    {
        "name": "get_bookmark",
        "title": "Get bookmark",
        "description": "Read one bookmark by id.",
        "inputSchema": _object_schema({"id": _string("Bookmark id.", max_length=64)}, ("id",)),
        "handler": tool_get_bookmark,
    },
    {
        "name": "create_bookmark",
        "title": "Create bookmark",
        "description": (
            "Create a bookmark. Metadata and favicon are fetched by default. "
            "The category can be an id, slug or name; if it does not exist it is created when "
            "createCategoryIfMissing is true."
        ),
        "inputSchema": _object_schema(
            {
                "url": _string("Target URL.", max_length=4096),
                "title": _string("Display title. Falls back to page title or hostname.", max_length=300),
                "description": _string("Short description.", max_length=1000),
                "category": _string("Category id, slug or name.", max_length=80),
                "categoryIds": _string_array("One or more category ids, slugs or names."),
                "createCategoryIfMissing": _boolean("Create unknown categories.", default=False),
                "fetchMetadata": _boolean("Fetch page title, description and preview image.", default=True),
                "fetchFavicon": _boolean("Cache the site favicon when no preview image exists.", default=True),
                "favorite": _boolean("Mark as favorite.", default=False),
                "openMode": _string("'new-tab' or 'current-tab'.", max_length=20),
            },
            ("url",),
        ),
        "handler": tool_create_bookmark,
    },
    {
        "name": "add_service",
        "title": "Add service",
        "description": (
            "Convenience tool for linking a self-hosted service: creates the bookmark with metadata, "
            "favicon and category in one call. Unknown categories are created automatically."
        ),
        "inputSchema": _object_schema(
            {
                "url": _string("Service URL.", max_length=4096),
                "title": _string("Service name. Falls back to page title or hostname.", max_length=300),
                "description": _string("Short description.", max_length=1000),
                "category": _string("Category name (default: Services).", max_length=80),
                "favorite": _boolean("Mark as favorite.", default=False),
                "openMode": _string("'new-tab' or 'current-tab'.", max_length=20),
            },
            ("url",),
        ),
        "handler": tool_add_service,
    },
    {
        "name": "update_bookmark",
        "title": "Update bookmark",
        "description": "Change fields of an existing bookmark. Only the fields you pass are changed.",
        "inputSchema": _object_schema(
            {
                "id": _string("Bookmark id.", max_length=64),
                "title": _string("New title.", max_length=300),
                "url": _string("New URL.", max_length=4096),
                "description": _string("New description.", max_length=1000),
                "image": _string("New preview image URL or /static path."),
                "imageSource": _string("Image source marker.", max_length=40),
                "category": _string("Replace all categories with this one.", max_length=80),
                "categoryIds": _string_array("Replace all categories with this list."),
                "createCategoryIfMissing": _boolean("Create unknown categories.", default=False),
                "favorite": _boolean("Favorite flag."),
                "openMode": _string("'new-tab' or 'current-tab'.", max_length=20),
                "sidebarCategoryIds": _string_array("Navigation category ids."),
            },
            ("id",),
        ),
        "handler": tool_update_bookmark,
    },
    {
        "name": "delete_bookmark",
        "title": "Delete bookmark",
        "description": "Delete a bookmark. Requires confirm=true. A backup is written automatically.",
        "inputSchema": _object_schema(
            {
                "id": _string("Bookmark id.", max_length=64),
                "confirm": _boolean("Must be true."),
            },
            ("id", "confirm"),
        ),
        "handler": tool_delete_bookmark,
    },
    {
        "name": "create_category",
        "title": "Create category",
        "description": "Create a homepage category.",
        "inputSchema": _object_schema(
            {
                "name": _string("Category name.", max_length=80),
                "icon": _string("Material Design icon name.", max_length=40),
                "color": _string("Accent color key.", max_length=40),
                "slots": {"type": "integer", "enum": [1, 2, 3]},
            },
            ("name",),
        ),
        "handler": tool_create_category,
    },
    {
        "name": "update_category",
        "title": "Update category",
        "description": "Change a category's name, icon, color, size or type.",
        "inputSchema": _object_schema(
            {
                "id": _string("Category id, slug or name.", max_length=80),
                "name": _string("New name.", max_length=80),
                "icon": _string("Material Design icon name.", max_length=40),
                "color": _string("Accent color key.", max_length=40),
                "collapsed": _boolean("Collapsed state on the dashboard."),
                "slots": {"type": "integer", "enum": [1, 2, 3]},
                "type": {"type": "string", "enum": ["service-list", "iframe"]},
                "iframeUrl": _string("URL for iframe categories."),
            },
            ("id",),
        ),
        "handler": tool_update_category,
    },
    {
        "name": "delete_category",
        "title": "Delete category",
        "description": (
            "Delete a category. Requires confirm=true. Bookmarks are kept; pass moveBookmarksTo to "
            "reassign them to another category."
        ),
        "inputSchema": _object_schema(
            {
                "id": _string("Category id, slug or name.", max_length=80),
                "confirm": _boolean("Must be true."),
                "moveBookmarksTo": _string("Category that receives the bookmarks.", max_length=80),
            },
            ("id", "confirm"),
        ),
        "handler": tool_delete_category,
    },
    {
        "name": "move_bookmarks",
        "title": "Move bookmarks",
        "description": "Add, replace or remove a category assignment for one or more bookmarks.",
        "inputSchema": _object_schema(
            {
                "bookmarkIds": _string_array("Bookmark ids."),
                "category": _string("Target category id, slug or name.", max_length=80),
                "mode": {"type": "string", "enum": ["add", "replace", "remove"], "default": "add"},
            },
            ("bookmarkIds", "category"),
        ),
        "handler": tool_move_bookmarks,
    },
    {
        "name": "reorder_bookmarks",
        "title": "Reorder bookmarks",
        "description": "Put the given bookmarks first, in this order; the rest keep their relative order.",
        "inputSchema": _object_schema(
            {
                "category": _string("Category id, slug or name.", max_length=80),
                "bookmarkIds": _string_array("Bookmark ids in the desired order."),
            },
            ("category", "bookmarkIds"),
        ),
        "handler": tool_reorder_bookmarks,
    },
    {
        "name": "get_settings",
        "title": "Get settings",
        "description": "Read theme, language, element size and shortcut settings. Secrets are never returned.",
        "inputSchema": _object_schema({}),
        "handler": tool_get_settings,
    },
    {
        "name": "update_settings",
        "title": "Update settings",
        "description": "Change theme, language, element size or category accent strength.",
        "inputSchema": _object_schema(
            {
                "theme": {"type": "string", "enum": list(THEMES)},
                "language": _string("Language code, e.g. en or de.", max_length=10),
                "elementSize": {"type": "string", "enum": list(ELEMENT_SIZES)},
                "categoryAccentStrength": {"type": "integer", "minimum": 0, "maximum": 100},
            }
        ),
        "handler": tool_update_settings,
    },
    {
        "name": "replace_config",
        "title": "Replace configuration",
        "description": (
            "Replace the whole dashboard configuration. Requires confirm=true. Use this for navigation "
            "and section edits that the granular tools do not cover. A backup is written first."
        ),
        "inputSchema": _object_schema(
            {
                "config": {"type": "object", "description": "Complete configuration object."},
                "confirm": _boolean("Must be true."),
            },
            ("config", "confirm"),
        ),
        "handler": tool_replace_config,
    },
)

TOOL_INDEX = {tool["name"]: tool for tool in TOOLS}

#: Runtime dependencies, set by install(). Exposed so tests can swap the
#: metadata/favicon fetchers without touching the HTTP surface.
RUNTIME: dict = {"deps": None}


def _tool_schemas() -> list[dict]:
    return [
        {
            "name": tool["name"],
            "title": tool["title"],
            "description": tool["description"],
            "inputSchema": tool["inputSchema"],
        }
        for tool in TOOLS
    ]


# ---------------------------------------------------------------------------
# JSON-RPC transport
# ---------------------------------------------------------------------------


def _ok(request_id: Any, result: dict) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "result": result})


def _error(request_id: Any, code: int, message: str, data: dict | None = None) -> JSONResponse:
    error: dict = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "error": error})


def _tool_failure(error: ToolError) -> dict:
    payload = {"error": {"code": error.code, "message": error.message}}
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "structuredContent": payload,
        "isError": True,
    }


def _tool_success(result: dict) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
        "structuredContent": result,
        "isError": False,
    }


def _mcp_url(request: Request) -> str:
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    proto = forwarded_proto or request.url.scheme
    host = forwarded_host or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}/mcp"


class TokenCreateRequest(BaseModel):
    label: str = Field(default="Agent", max_length=TOKEN_LABEL_MAX)


def install(app: FastAPI, deps: Deps) -> None:
    """Register the MCP endpoint and the token management endpoints."""
    RUNTIME["deps"] = deps

    @app.get("/api/settings/agent-access")
    def get_agent_access(request: Request) -> dict:
        settings = deps.store.load_settings()
        return {
            "mcpUrl": _mcp_url(request),
            "tokens": public_agent_access_settings(settings.get("agentAccess"))["tokens"],
        }

    @app.post("/api/settings/agent-access/tokens")
    def post_agent_access_token(payload: TokenCreateRequest) -> dict:
        label = " ".join(str(payload.label or "").split())[:TOKEN_LABEL_MAX] or "Agent"
        return create_token(deps, label)

    @app.post("/api/settings/agent-access/tokens/{token_id}/revoke")
    def post_agent_access_revoke(token_id: str):
        if not revoke_token(deps, token_id):
            return JSONResponse({"ok": False, "detail": "Token not found"}, status_code=404)
        return {"ok": True, "revoked": token_id}

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> Response:
        token = _bearer_token(request)
        if not _authorize(deps, token):
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {
                        "code": -32001,
                        "message": "Unauthorized",
                        "data": {"code": "UNAUTHENTICATED"},
                    },
                },
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )

        try:
            body = await request.json()
        except ValueError:
            return _error(None, -32700, "Parse error")

        if not isinstance(body, dict):
            return _error(None, -32600, "Invalid request: batch is not supported")

        method = body.get("method")
        request_id = body.get("id")
        params = body.get("params")
        if not isinstance(params, dict):
            params = {}

        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return _ok(
                request_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": (
                        "Start is a self-hosted start page. Use get_overview first. "
                        "Bookmarks live in categories; add_service is the shortcut for linking a "
                        "new self-hosted service. Writes are saved immediately and a backup is "
                        "created before every change. Destructive tools require confirm=true."
                    ),
                },
            )

        if method in {"notifications/initialized", "notifications/cancelled"}:
            return Response(status_code=202)

        if method == "ping":
            return _ok(request_id, {})

        if method == "tools/list":
            return _ok(request_id, {"tools": _tool_schemas()})

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {}
            tool = TOOL_INDEX.get(str(name or ""))
            if tool is None:
                return _error(
                    request_id,
                    -32602,
                    f"Unknown tool: {name}",
                    {"code": "UNKNOWN_TOOL"},
                )
            try:
                result = await tool["handler"](arguments, RUNTIME["deps"])
            except ToolError as error:
                return _ok(request_id, _tool_failure(error))
            except Exception as error:  # pragma: no cover - defensive boundary
                return _ok(
                    request_id,
                    _tool_failure(
                        ToolError("INTERNAL_ERROR", f"{type(error).__name__}: {error}")
                    ),
                )
            return _ok(request_id, _tool_success(result))

        return _error(request_id, -32601, f"Method not found: {method}")