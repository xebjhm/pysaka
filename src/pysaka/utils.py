import base64
import errno
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import structlog

from .exceptions import is_disk_full

logger = structlog.get_logger()

# What ``os.fsync`` raises on a file system that cannot do it.
_FSYNC_UNSUPPORTED_ERRNOS = (errno.EINVAL, errno.ENOTSUP)

MEDIA_EXTENSIONS: dict[str, str] = {"image": "jpg", "picture": "jpg", "voice": "m4a", "movie": "mp4", "video": "mp4"}


def fsync_if_supported(fd: int) -> None:
    """``os.fsync(fd)``, skipped with a log line on a file system that does not support it.

    ``EINVAL`` and ``ENOTSUP`` are logged as ``fsync_unsupported``; every other
    ``OSError``, a full drive included, is raised.
    """
    try:
        os.fsync(fd)
    except OSError as e:
        if is_disk_full(e) or e.errno not in _FSYNC_UNSUPPORTED_ERRNOS:
            raise
        logger.warning("fsync_unsupported", error_type=type(e).__name__, errno=e.errno)


def sanitize_name(name: str) -> str:
    """
    Sanitize directory names to be filesystem-safe.

    Args:
        name: The raw input string.

    Returns:
        A filesystem-safe string: control characters (0x00-0x1f) are removed,
        path separators ('/', '\\') and traversal components ('..') are replaced
        with '_', and Windows-forbidden characters (<>:"|?*) are replaced with
        '_'. Spaces are preserved for readability.
    """
    # Strip control characters FIRST (0x00-0x1f) so a control byte can't hide a
    # traversal sequence across the collapse below (e.g. ".\x1f." -> ".." would
    # otherwise survive as a real ".." after the byte is removed later).
    name = "".join(c for c in name if ord(c) > 0x1F)
    # Replace path separators, then collapse ".." until stable — a single-pass
    # str.replace misses overlapping runs (e.g. "....." leaves a "..").
    name = name.replace("/", "_").replace("\\", "_")
    while ".." in name:
        name = name.replace("..", "_")
    # Strip characters forbidden on Windows: < > : " | ? *
    forbidden = '<>:"|?*'
    for ch in forbidden:
        name = name.replace(ch, "_")
    return name.strip()


def get_media_extension(url: Optional[str], msg_type: str) -> str:
    """
    Determine file extension from URL or fallback to type default.

    Args:
        url: The download URL.
        msg_type: The message type (e.g., 'picture').

    Returns:
        The detected or default extension (no dot).
    """
    if url:
        parsed = urlparse(url)
        path = parsed.path
        if "." in path:
            ext = path.split(".")[-1].lower()
            if ext in ["jpg", "jpeg", "png", "gif", "webp", "m4a", "mp3", "wav", "mp4", "mov", "webm"]:
                return ext
    return MEDIA_EXTENSIONS.get(msg_type, "bin")


def media_file_is_present(path: Path) -> bool:
    """True if a media file exists and is non-empty. A 0-byte stub counts as
    missing (absent path, permission error, or zero size -> False)."""
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def parse_jwt_expiry(token: str) -> Optional[int]:
    """
    Extract expiry timestamp from a JWT token.

    Decodes the JWT payload (without verification) to extract the 'exp' claim.
    This is sufficient for client-side token lifetime management.

    Args:
        token: A JWT token string (header.payload.signature format).

    Returns:
        Unix timestamp (seconds since epoch) when the token expires,
        or None if the token is invalid or has no 'exp' claim.

    Example:
        >>> token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJleHAiOjE3MDAwMDAwMDB9.sig"
        >>> exp = parse_jwt_expiry(token)
        >>> if exp and exp > time.time():
        ...     print("Token is valid")
    """
    if not token:
        return None

    try:
        parts = token.split(".")
        if len(parts) < 2:
            return None

        # JWT payload is base64url encoded (uses '-'/'_'); pad to a multiple of 4.
        payload = parts[1]
        payload += "=" * (-len(payload) % 4)
        decoded = base64.urlsafe_b64decode(payload)
        data = json.loads(decoded)

        if "exp" in data:
            return int(data["exp"])
    except Exception:
        pass

    return None


def get_jwt_remaining_seconds(token: str) -> Optional[int]:
    """
    Get seconds remaining until a JWT token expires.

    Convenience function that wraps parse_jwt_expiry() and calculates
    the time remaining from now.

    Args:
        token: A JWT token string.

    Returns:
        Seconds remaining until expiry (can be negative if expired),
        or None if the token is invalid or has no 'exp' claim.

    Example:
        >>> remaining = get_jwt_remaining_seconds(token)
        >>> if remaining is not None and remaining < 300:
        ...     # Token expires in less than 5 minutes
        ...     await refresh_token()
    """
    exp_timestamp = parse_jwt_expiry(token)
    if exp_timestamp is None:
        return None

    now = datetime.now(timezone.utc).timestamp()
    return int(exp_timestamp - now)


def is_jwt_expired(token: str) -> bool:
    """
    Check if a JWT token is expired.

    Args:
        token: A JWT token string.

    Returns:
        True if the token is expired or cannot be parsed, False otherwise.
        Returns True on parse failure as a safe default (treat unknown as expired).

    Example:
        >>> if is_jwt_expired(access_token):
        ...     raise SessionExpiredError("Token has expired")
    """
    remaining = get_jwt_remaining_seconds(token)
    if remaining is None:
        return True  # Assume expired if can't parse
    return remaining <= 0


def _short_path(path: Path) -> str:
    """``parent/name`` of ``path`` for logging (no absolute path, so no user name)."""
    return f"{path.parent.name}/{path.name}"


CANCELED_STATES = frozenset({"canceled", "cancelled"})
"""Server states of a message the member withdrew (text and media stripped)."""


def _normalized_type(raw_type: Any) -> str:
    """Map an API message type to the export type: text, video, picture or voice."""
    if raw_type in ["image", "picture"]:
        return "picture"
    if raw_type in ["video", "movie"]:
        return "video"
    if raw_type in ["voice"]:
        return "voice"
    return "text"


def normalize_message(msg: dict[str, Any]) -> dict[str, Any]:
    """
    Normalizes a raw API message into the standard export format.
    Handles type mapping (image->picture, movie->video) and field selection.

    Args:
        msg: Raw API message dictionary.

    A message in a non-``published`` state keeps it as ``state``; a canceled one
    (see :data:`CANCELED_STATES`) also gets ``canceled_at`` = the API's
    ``updated_at``, omitted when the row has no ``updated_at``.

    Returns:
        Normalized message dictionary.
    """
    raw_type = msg.get("type")
    msg_type = _normalized_type(raw_type)

    normalized: dict[str, Any] = {
        "id": msg["id"],
        "timestamp": msg.get("published_at"),  # ISO string from API
        "type": msg_type,
        # Favorite state is only readable via this timeline field — the API has
        # no list/read-favorites endpoint — so it refreshes only for messages
        # inside the sync window. See favorites.py "FAVORITE-READ LIMITATION";
        # revisit with a rooted-Android capture of the official client.
        "is_favorite": msg.get("is_favorite", False),
        "content": msg.get("text"),
        # raw type useful for extension determination later
        "_raw_type": raw_type,
    }
    # Record a non-"published" server state (e.g. "canceled" = the member withdrew
    # the post, which strips its media). Kept on disk so the app can tell a
    # withdrawn post apart from genuinely-missing media; omitted for normal
    # published messages to avoid bloating every record.
    state = msg.get("state")
    if state and state != "published":
        normalized["state"] = state
        if state in CANCELED_STATES and msg.get("updated_at"):
            # When the member withdrew it (the server bumps updated_at on cancel).
            # Omitted (never stored as None) when the row has no updated_at, so a
            # later sync that sees one still records it.
            normalized["canceled_at"] = msg["updated_at"]
    return normalized
