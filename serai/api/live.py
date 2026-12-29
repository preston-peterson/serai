"""Terminals held open through a share (item 29), so a share that ends or changes
takes effect at once rather than at the next attach.

``ws_attach`` decides access when a terminal opens; nothing re-asks while it
stays open. So every attach that rests on a share is listed here, and anything
that can change a share calls :func:`recheck`, which re-applies the attach rule
and tells each terminal whose answer is now different. Owners and admins are
never listed: no share can change what they may do.

In memory only, on the server's event loop: a restart drops every socket, and
each one is checked again as it reconnects.
"""

from __future__ import annotations

import asyncio

from .. import shares, store
from . import common


class Grant:
    """One open terminal, and the access its user was let in with. ``changed``
    resolves to the new access (``""`` when the share is gone)."""

    def __init__(self, host: str, name: str, owner: str, user: str, access: str) -> None:
        self.host, self.name, self.owner, self.user = host, name, owner, user
        self.access = access
        self.changed: asyncio.Future = asyncio.get_running_loop().create_future()


_live: set[Grant] = set()

# Held by a recheck and by a rename, so a recheck never looks a session up while
# its profile is between two names (it would read as unshared and be cut off).
_lock = asyncio.Lock()


def add(host: str, name: str, owner: str, user: str, access: str) -> Grant:
    grant = Grant(host, name, owner, user, access)
    _live.add(grant)
    return grant


def drop(grant: Grant) -> None:
    _live.discard(grant)


def _access_now(asked: list[tuple[str, str, str, str]]) -> list[str]:
    """The rule ws_attach applies to a running session, from what is stored now:
    a profile's tags and shares count only while it is this owner's."""
    tag_shares = shares.load()
    out = []
    for host, name, owner, user in asked:
        rec = store.get(host, name) or {}
        if rec.get("owner") != owner:
            rec = {}
        out.append(common._access({"username": user, "admin": False}, owner,
                                  rec.get("tags"), rec.get("shared"), tag_shares))
    return out


async def recheck() -> None:
    """Tell every open shared terminal whose access is no longer what it was."""
    if not _live:
        return
    async with _lock:
        grants = list(_live)
        now = await asyncio.get_running_loop().run_in_executor(
            common._pool, _access_now, [(g.host, g.name, g.owner, g.user) for g in grants])
        for g, access in zip(grants, now):
            if access != g.access and not g.changed.done():
                g.changed.set_result(access)


async def rename(host: str, old: str, new: str) -> None:
    """Move a session's saved profile to its new name (``store.rename``), and the
    open terminals with it: a share follows its session through a rename."""
    async with _lock:
        await asyncio.get_running_loop().run_in_executor(common._pool, store.rename, host, old, new)
        for g in _live:
            if (g.host, g.name) == (host, old):
                g.name = new
