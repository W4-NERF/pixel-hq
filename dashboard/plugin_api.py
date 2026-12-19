"""Pixel HQ backend: /api/plugins/pixel-hq/{snapshot,live,page,blocker/action,review,roster,soul-history}.

Collector and UI live in ``<repo>/pixelhq``; the plugin folder is usually a symlink into the repo, hence
``resolve()``. The whole ``pixelhq`` directory is loaded exactly once, when this file is imported, as the
package ``pixelhq_plugin`` (see ``pixelhq_loader.py``); requests never re-execute modules, so one backend
process always runs one consistent version of the code. The routes mount when the Hermes gateway starts:
after updating Pixel HQ, restart the gateway (``hermes gateway restart``); until then the old code keeps
serving and the footer reports the stale backend. Config and roster data are read inside each
collector/live/review/action invocation, not at import time. Snapshots are cached (default 30 s), so data
edits appear on the next cache miss or invalidation; the live endpoint is uncached.
"""
from __future__ import annotations

import asyncio
import importlib
import importlib.util
import json
import sys
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse


def _loader():
    """The shared loader module: built completely first, then published with ``setdefault`` (one instance)."""
    mod = sys.modules.get("pixelhq_plugin_loader")
    if mod is None:
        spec = importlib.util.spec_from_file_location(
            "pixelhq_plugin_loader", Path(__file__).resolve().parents[1] / "pixelhq_loader.py")
        candidate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(candidate)
        mod = sys.modules.setdefault(spec.name, candidate)
    return mod


_PACKAGE = _loader().load()


def _module(name: str):
    """One module of the package loaded at start-up, e.g. ``_module("collect")``."""
    return importlib.import_module(f"{_PACKAGE.__name__}.{name}")


router = APIRouter()
_cache: dict = {"t": 0.0, "data": None}
_lock = asyncio.Lock()


@router.get("/snapshot")
async def snapshot(max_age: int = 30):
    async with _lock:
        if _cache["data"] is None or time.time() - _cache["t"] > max(5, max_age):
            _cache["data"] = await asyncio.to_thread(_module("collect").collect)
            _cache["t"] = time.time()
    return _cache["data"]


@router.get("/live")
async def live():
    """What is every bot doing right now (10-s polling, ~30 ms, uncached)."""
    return await asyncio.to_thread(_module("live").query, {})


@router.get("/page")
async def page():
    return {"html": _module("page").page_html(None)}


NOT_JSON = "body: expected application/json."


def _is_json(request: Request) -> bool:
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


def _json_only(request: Request) -> None:
    """Every writing route accepts JSON only, whatever the framework version does with other bodies.

    A ``text/plain`` or form POST is a "simple" cross-origin request: a browser sends it without a CORS preflight.
    """
    if not _is_json(request):
        raise HTTPException(status_code=415, detail=NOT_JSON)


@router.post("/blocker/action", dependencies=[Depends(_json_only)])
async def blocker_action(body: dict):
    """Action on a blocked card (logic in pixelhq/actions.py; writes only through the kanban CLI)."""
    result = await asyncio.to_thread(_module("actions").run, body or {})
    if result.get("ok"):
        # Under the lock: a snapshot collected while the CLI ran must not be cached as fresh afterwards.
        async with _lock:
            _cache["data"] = None
    return result


def _append_review(body: dict) -> dict:
    collect = _module("collect")
    cfg, roster = collect.context()
    known = {bot["id"] for bot in collect.roster_bots(collect.read_profiles(cfg=cfg), roster=roster, cfg=cfg)}
    return _module("reviews").append(body, cfg, known)


@router.post("/review", dependencies=[Depends(_json_only)])
async def review(body: dict):
    """Write only to the review JSONL, then invalidate even an in-flight snapshot."""
    async with _lock:
        result = await asyncio.to_thread(_append_review, body)
        if result.get("ok"):
            _cache["data"] = None
    return result


def _save_roster(body: dict) -> dict:
    collect = _module("collect")
    cfg = collect.cfgmod.load()
    profiles = collect.read_profiles(cfg=cfg)
    return _module("roster").save(body, cfg, profiles)


@router.post("/roster", dependencies=[Depends(_json_only)])
async def roster(body: dict):
    """Save only the fixed plugin-data roster; serialize writes with snapshot collection."""
    async with _lock:
        result = await asyncio.to_thread(_save_roster, body)
        if result.get("ok"):
            _cache["data"] = None
    return result


SOUL_BODY_LIMIT = 512 * 1024  # a 64 KiB SOUL plus JSON escaping fits well below this


def _refused(exc) -> JSONResponse:
    """Handled refusals carry a short message only: no path, no request value, never a 500 for bad input."""
    return JSONResponse({"ok": False, "message": exc.message}, status_code=exc.status)


async def _soul_call(function, *args):
    history = _module("soul_history")
    try:
        cfg = _module("collect").cfgmod.load()
        return await asyncio.to_thread(function, *args, cfg)
    except history.HistoryError as exc:
        return _refused(exc)


async def _body(request: Request, limit: int) -> bytes | None:
    """The request body, or None as soon as it exceeds ``limit``: an oversized upload is never held in memory."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > limit:
        return None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _save_soul(body, cfg: dict) -> dict:
    collect = _module("collect")

    def known() -> set:
        profiles = collect.read_profiles(cfg=cfg)
        return {str(name).lower() for name in profiles} | {
            str(bot["id"]).lower() for bot in collect.roster_bots(profiles, cfg=cfg)}
    return _module("soul_history").save(body, cfg, known=known)


@router.post("/soul-history")
async def soul_history_save(request: Request):
    """Back up the previous SOUL (pixelhq/soul_history.py); the body never chooses a path."""
    history = _module("soul_history")
    if not _is_json(request):
        return _refused(history.HistoryError(NOT_JSON, 415))
    raw = await _body(request, SOUL_BODY_LIMIT)
    if raw is None:
        return _refused(history.HistoryError("body: too large."))
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):  # malformed, not UTF-8, or nested too deeply
        return _refused(history.HistoryError("body: expected JSON."))
    return await _soul_call(_save_soul, body)


@router.get("/soul-history")
async def soul_history_list(bot: str = "", sourceKey: str = ""):
    history = _module("soul_history")
    return await _soul_call(lambda cfg: history.list_versions(bot, sourceKey, cfg))


@router.get("/soul-history/item")
async def soul_history_item(bot: str = "", sourceKey: str = "", id: str = ""):
    history = _module("soul_history")
    return await _soul_call(lambda cfg: history.item(bot, sourceKey, id, cfg))
