"""Sharing a session, or every session with a tag, with another user (item 29).

A share grants ``view`` (watch) or ``use`` (attach and type); ``""`` revokes.
Granting is an owner action: a session share goes through ``_target`` like any
other change to a session, and a tag share only ever covers the caller's own
sessions. What a share lets the other user do is decided in
``common._access``; ``live`` applies a change to terminals already open.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import auth, sessions, shares, store
from . import common, live
from .common import _pool

router = APIRouter()


def _who(body: dict) -> tuple[str, str] | JSONResponse:
    """The ``user`` and ``level`` of a share body, checked."""
    user, level = body.get("user"), body.get("level")
    if not isinstance(user, str) or not user or len(user) > 64:
        return JSONResponse({"error": "user required"}, status_code=400)
    if level not in store.SHARE_LEVELS:
        return JSONResponse({"error": "level must be view, use or \"\""}, status_code=400)
    # Revoking works for an account that is already gone; granting needs a real one.
    if level and auth.get_user(user) is None:
        return JSONResponse({"error": f"no such user: {user}"}, status_code=400)
    return user, level


def _me(request: Request) -> str | JSONResponse:
    sess = common._session(request)
    me = (sess or {}).get("username")
    if not me:
        # SERAI_AUTH=off: everyone is an anonymous admin, so there is no one to
        # share with and no one to have shared.
        return JSONResponse({"error": "sharing needs serai's login turned on"}, status_code=400)
    return me


@router.post("/api/share")
async def api_share(request: Request) -> JSONResponse:
    """Share one session. Body: {host, name, user, level}. Owner or admin only
    (``_target``). Stored on the session's saved profile, so it lasts as long
    as the profile: through /exit and a reboot, and gone when ✕ forgets it."""
    me = _me(request)
    if isinstance(me, JSONResponse):
        return me
    t = await common._target(request)
    if isinstance(t, JSONResponse):
        return t
    body, host, name = t
    who = _who(body)
    if isinstance(who, JSONResponse):
        return who
    user, level = who
    loop = asyncio.get_event_loop()
    rec = await loop.run_in_executor(_pool, store.get, host, name)
    if rec is None:
        return JSONResponse({"error": "that session has no saved profile yet"}, status_code=404)
    owner = rec.get("owner") or ""
    if not owner:
        return JSONResponse({"error": "that session has no owner, so it can't be shared"},
                            status_code=400)
    if level and user == owner:
        return JSONResponse({"error": f"{user} already owns it"}, status_code=400)
    shared = await loop.run_in_executor(_pool, store.set_shared, host, name, user, level)
    if shared is None:                    # forgotten between the get and the set
        return JSONResponse({"error": "that session has no saved profile yet"}, status_code=404)
    await live.recheck()                  # a terminal they have open now follows the change
    return JSONResponse({"ok": True, "shared": shared})


@router.post("/api/share-tag")
async def api_share_tag(request: Request) -> JSONResponse:
    """Share every session of yours that carries a tag, now or later.
    Body: {tag, user, level}."""
    me = _me(request)
    if isinstance(me, JSONResponse):
        return me
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get("tag"), str):
        return JSONResponse({"error": "tag required"}, status_code=400)
    # The tag goes through the same cleaner as a session's tags, so a share
    # names exactly the tag a session can carry.
    clean = sessions.clean_tags([body["tag"]])
    if len(clean) != 1:
        return JSONResponse({"error": "tag required"}, status_code=400)
    who = _who(body)
    if isinstance(who, JSONResponse):
        return who
    user, level = who
    if level and user == me:
        return JSONResponse({"error": "you can't share with yourself"}, status_code=400)
    loop = asyncio.get_event_loop()
    users = await loop.run_in_executor(_pool, shares.set_tag, me, clean[0], user, level)
    await live.recheck()
    return JSONResponse({"ok": True, "tag": clean[0], "users": users})


@router.get("/api/shares")
async def api_shares(request: Request) -> JSONResponse:
    """What the caller has shared: sessions (from their profiles) and tags."""
    me = _me(request)
    if isinstance(me, JSONResponse):
        return me
    loop = asyncio.get_event_loop()
    saved = await loop.run_in_executor(_pool, store.saved)
    by_tag = await loop.run_in_executor(_pool, shares.of_owner, me)
    rows = [{"host": r["host"], "name": r["name"], "kind": r.get("kind"),
             "label": r.get("label"), "user": u, "level": lv}
            for r in saved if r.get("owner") == me
            for u, lv in sorted((r.get("shared") or {}).items())]
    tags = [{"tag": t, "user": u, "level": lv}
            for t, users in sorted(by_tag.items()) for u, lv in sorted(users.items())]
    return JSONResponse({"sessions": rows, "tags": tags})


@router.get("/api/usernames")
async def api_usernames(request: Request) -> JSONResponse:
    """Everyone the caller could share with: usernames only, for any signed-in
    user (``/api/users`` is admin-only and carries more)."""
    me = _me(request)
    if isinstance(me, JSONResponse):
        return me
    loop = asyncio.get_event_loop()
    users = await loop.run_in_executor(_pool, auth.list_users)
    return JSONResponse({"users": sorted(u["username"] for u in users if u["username"] != me)})
