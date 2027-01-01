import contextlib
import errno
from collections.abc import Iterator
from typing import Optional

import structlog

logger = structlog.get_logger()

# EDQUOT (a user's quota is used up) does not exist on every platform.
_DISK_FULL_ERRNOS = tuple(n for n in (errno.ENOSPC, getattr(errno, "EDQUOT", None)) if n is not None)
_WINDOWS_ERROR_DISK_FULL = 112


class SakaError(Exception):
    """Base exception for pysaka library."""

    pass


class AuthError(SakaError):
    """Authentication related errors."""

    pass


class ApiError(SakaError):
    """API request related errors.

    Also raised by a token refresh that could not reach the service, got a 5xx
    (429: ``RateLimitedError``) or got a 200 whose body is not JSON. That is a
    passing failure to retry later, usually not a lost sign-in.

    Attributes:
        status_code: The HTTP status of the answer. None when there was no answer
            (a network error or a timeout, kept as ``__cause__``), when the SDK
            rejected an answer itself, and for a failed token refresh other than a
            5xx or a 429.
    """

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


class RateLimitedError(ApiError):
    """The API answered 429 Too Many Requests.

    Raised instead of returning None so a rate-limited response is never mistaken
    for "no data" (an empty group list, timeline or member list). Retry later.

    Attributes:
        retry_after: Seconds from the ``Retry-After`` header; None when the
            header is absent, not a number, not finite or negative. For a
            timeline request or a token refresh held back by the cooldown after
            an earlier 429 (never sent) it is the remaining cooldown in seconds.
    """

    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message, 429)
        self.retry_after = retry_after


class SessionExpiredError(AuthError):
    """
    Raised when the session has been invalidated server-side.

    This typically happens when:
    - The user logged in from another device/browser
    - The session was explicitly revoked on the server

    User message: "Authentication session has expired. Please log in again to continue using the service."
    """

    pass


class RefreshFailedError(AuthError):
    """
    Raised when no token refresh path worked: no refresh credentials are
    available, or every available path was refused or failed (a failed headless
    browser included, also when it failed because the machine is offline).

    A refresh request that met a network error, a timeout, 429, 5xx or a 200 whose
    body is not JSON raises ApiError instead.

    User message: "Authentication failed unexpectedly. Please log in again to continue using the service."
    Optional: Include "Report issue" action since this is unexpected.
    """

    pass


class StorageFullError(SakaError):
    """The drive that holds the output has no space left (or the quota is used up).

    Raised by a media download and by a write of an archive or state file, instead
    of the ordinary failure result: nothing else can be written until space is
    freed. The file being written keeps its previous content, and the original
    ``OSError`` is ``__cause__``.
    """

    def __init__(self, message: str = "No space left on the output drive"):
        super().__init__(message)


def is_disk_full(exc: BaseException) -> bool:
    """True for an ``OSError`` that says the drive or the user's quota is full."""
    if not isinstance(exc, OSError):
        return False
    return exc.errno in _DISK_FULL_ERRNOS or getattr(exc, "winerror", None) == _WINDOWS_ERROR_DISK_FULL


def raise_if_disk_full(exc: BaseException, where: str) -> None:
    """Raise ``StorageFullError`` from ``exc`` (logged as ``storage_full``) when :func:`is_disk_full`.

    ``where`` is ``"download"``, ``"messages"`` or ``"state"``.
    """
    if is_disk_full(exc):
        logger.error("storage_full", where=where)
        raise StorageFullError() from exc


@contextlib.contextmanager
def disk_full_raises(where: str) -> Iterator[None]:
    """:func:`raise_if_disk_full` for an ``OSError`` of the block; others pass unchanged."""
    try:
        yield
    except OSError as e:
        raise_if_disk_full(e, where)
        raise
