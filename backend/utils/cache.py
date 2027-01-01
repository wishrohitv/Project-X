"""
Versioned cache keys.

Readers build keys that embed the current version of every scope the cached
value depends on. Writers invalidate by INCR-ing a scope's version, which is
O(1); stale entries are never read again and expire on their own TTL.

This replaces `SCAN`-and-`DELETE` invalidation, which walked the whole Redis
keyspace on every like, bookmark or follow.

Scopes used:
    feed              anything shown in feeds and post lists (post created, edited, deleted)
    viewer:<user_id>  per-viewer state (is_liked, is_bookmarked, is_following ...)
    post:<post_id>    one post: detail, replies, interacted-user lists, counters
    user:<user_id>    one user's follower/following lists
    notifications:<user_id>
"""

from __future__ import annotations

import logging

Log = logging.getLogger(__name__)

_PREFIX = "cache_ver:"


def _redis():
    from database import redis_client

    return redis_client


def cache_key(name: str, scopes: tuple[str, ...] | list[str], *parts) -> str | None:
    """
    Build `name:v<versions>:<parts...>`. Returns None when the versions can't
    be read, which makes get/set below skip the cache for this request.
    """
    try:
        values = _redis().mget([f"{_PREFIX}{s}" for s in scopes]) if scopes else []
    except Exception as e:
        Log.warning(f"Cache version read failed: {e}")
        return None
    version = "v" + ".".join(str(v or 0) for v in values)
    return ":".join([name, version, *(str(p) for p in parts)])


def bump(*scopes: str | None) -> None:
    """Invalidate everything cached under these scopes. Never raises."""
    real = [s for s in scopes if s]
    if not real:
        return
    try:
        pipe = _redis().pipeline(transaction=False)
        for scope in real:
            pipe.incr(f"{_PREFIX}{scope}")
        pipe.execute()
    except Exception as e:  # A cache problem must not fail the write
        Log.warning(f"Cache invalidation failed: {e}")


def bump_throttled(scope: str, min_interval: int) -> bool:
    """
    Bump `scope` at most once per `min_interval` seconds. For wide scopes
    (every feed) that would otherwise be invalidated on every counter flush
    and never serve a hit under write load.
    """
    try:
        if not _redis().set(
            f"{_PREFIX}{scope}:throttle", "1", nx=True, ex=min_interval
        ):
            return False
    except Exception as e:
        Log.warning(f"Cache invalidation failed: {e}")
        return False
    bump(scope)
    return True


def get(key: str | None) -> str | None:
    if key is None:
        return None
    try:
        return _redis().get(key)
    except Exception as e:
        Log.warning(f"Cache read failed: {e}")
        return None


def put(key: str | None, value: str, ttl: int) -> None:
    if key is None:
        return
    try:
        _redis().set(key, value, ex=ttl)
    except Exception as e:
        Log.warning(f"Cache write failed: {e}")
