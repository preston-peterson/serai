"""Tag shares: "my sessions tagged x are shared with bob" (item 29).

A per-session share is a field on that session's saved profile (``store.shared``).
A tag share can't be: it covers whichever sessions carry the tag *now*, including
ones tagged later, and stops covering a session the moment it is untagged. So it
is kept per owner, here, and matched against a session's tags when access is
decided (``api.common._access``).

Tag names are free text and per user -- two people can both have a ``work`` tag
-- so a share is keyed by its owner first: ``{owner: {tag: {user: level}}}``,
stored as JSON in ``~/.config/serai/shares.json`` (0600). Usernames only, never
credentials (invariant #1). Levels are store.SHARE_LEVELS.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
from pathlib import Path

from . import paths
from .store import SHARE_LEVELS

try:
    import fcntl                      # POSIX only; absence is handled, not fatal
except ImportError:
    fcntl = None

_RANK = {"": 0, "view": 1, "use": 2}

# Same two-level guard as store._locked: a thread lock for handlers racing in
# the pool, and a flock on a sidecar for another process editing the file.
_lock = threading.RLock()


def _path() -> Path:
    return paths.config_dir() / "shares.json"


@contextlib.contextmanager
def _locked():
    with _lock:
        if fcntl is None:
            yield
            return
        try:
            fd = os.open(str(_path()) + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        except OSError:
            yield
            return
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except OSError:
                pass
            yield
        finally:
            os.close(fd)


def _load() -> dict:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    # Drop anything malformed rather than trust a hand-edited file's shape.
    out: dict[str, dict[str, dict[str, str]]] = {}
    for owner, tags in data.items():
        if not isinstance(tags, dict):
            continue
        for tag, users in tags.items():
            if not isinstance(users, dict):
                continue
            ok = {u: lv for u, lv in users.items() if lv in ("view", "use")}
            if ok:
                out.setdefault(owner, {})[tag] = ok
    return out


def _save(data: dict) -> None:
    paths.atomic_write(_path(), json.dumps(data, indent=2, sort_keys=True), 0o600)


def set_tag(owner: str, tag: str, user: str, level: str) -> dict:
    """Share ``owner``'s sessions tagged ``tag`` with ``user`` at ``level``, or
    stop (``""``). Returns that tag's new ``{user: level}``. Raises ValueError
    for a level outside SHARE_LEVELS."""
    if level not in SHARE_LEVELS:
        raise ValueError(f"invalid share level: {level!r}")
    with _locked():
        data = _load()
        users = dict(data.get(owner, {}).get(tag, {}))
        if level:
            users[user] = level
        else:
            users.pop(user, None)
        mine = data.setdefault(owner, {})
        if users:
            mine[tag] = users
        else:
            mine.pop(tag, None)
        if not mine:
            data.pop(owner, None)
        _save(data)
        return users


def of_owner(owner: str) -> dict[str, dict[str, str]]:
    """``{tag: {user: level}}`` for everything ``owner`` has shared by tag."""
    with _locked():
        return _load().get(owner, {})


def load() -> dict:
    """Every tag share, for a caller about to check many rows (one file read)."""
    with _locked():
        return _load()


def level(owner: str, tags, user: str, data: dict | None = None) -> str:
    """The highest level any of ``tags`` gives ``user`` on ``owner``'s session,
    or ``""``. Pass ``data`` from :func:`load` when checking many rows."""
    if not owner or not user or not tags:
        return ""
    mine = (load() if data is None else data).get(owner, {})
    best = ""
    for t in tags:
        lv = mine.get(t, {}).get(user, "")
        if _RANK[lv] > _RANK[best]:
            best = lv
    return best


def forget_user(user: str) -> None:
    """Drop every tag share ``user`` owns or receives -- called when the account
    is removed, so a later account with the same name inherits nothing."""
    with _locked():
        data = _load()
        data.pop(user, None)
        for owner in list(data):
            for tag in list(data[owner]):
                data[owner][tag].pop(user, None)
                if not data[owner][tag]:
                    del data[owner][tag]
            if not data[owner]:
                del data[owner]
        _save(data)
