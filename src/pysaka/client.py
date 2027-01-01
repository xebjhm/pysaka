import asyncio
import contextlib
import hashlib
import hmac
import json
import math
import os
import re
import threading
import time
import uuid
from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from typing import Any, Literal, Optional, Union, overload
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import aiofiles
import aiohttp
import structlog

from .config import (
    MEDIA_CHUNK_BYTES,
    MEDIA_CONNECT_TIMEOUT,
    MEDIA_READ_TIMEOUT,
    TIMELINE_PAGE_RETRIES,
    TIMELINE_PAGE_RETRY_DELAY,
)
from .credentials import get_token_manager
from .exceptions import (
    ApiError,
    AuthError,
    RateLimitedError,
    RefreshFailedError,
    SessionExpiredError,
    StorageFullError,
    disk_full_raises,
    is_disk_full,
    raise_if_disk_full,
)
from .net_policy import as_int_id, media_url_refusal, secure_media_url
from .utils import (
    fsync_if_supported,
    get_jwt_remaining_seconds,
    get_media_extension,
    media_file_is_present,
)

logger = structlog.get_logger()

# What ``ClientResponse.json`` raises for a body that is not JSON. These errors hold the
# whole body or the sent request headers (tokens), so an ``ApiError`` for one is raised
# outside the handler: neither ``__cause__`` nor ``__context__`` then carries it.
_PARSE_ERRORS = (aiohttp.ContentTypeError, json.JSONDecodeError, UnicodeDecodeError)

# Endpoint path of a group's timeline; the only endpoint ``timeline_min_interval`` paces.
_TIMELINE_ENDPOINT = re.compile(r"^/groups/\d+/timeline$")

# Seconds a client refuses further timeline requests after one returned HTTP 429 without
# a usable ``Retry-After`` (observed cooldown: under 2.5 minutes).
TIMELINE_429_COOLDOWN = 150.0
# Upper bound in seconds for a cooldown taken from ``Retry-After``, so an absurd header
# cannot block the timeline for hours.
TIMELINE_429_MAX_COOLDOWN = 900.0

# Seconds an unanswered refresh is remembered for its credential. Its answer may have been
# lost after the server replaced the session cookie, so a "session ended" answer to the
# same credential in that time is checked once with the headless browser. Long enough for
# a caller that retries every few minutes to still find it on a late retry; remembering
# too long costs at most one extra browser start.
REFRESH_UNSETTLED_SECONDS = 1800.0
# (service, credential fingerprint) -> ``time.monotonic()`` deadline. Process-wide, because
# callers may build a new ``Client`` for every refresh. Guarded by the lock: clients may
# live in different threads. The credential itself is never kept, only an HMAC of it under
# a random key that exists only in this process.
_UNSETTLED_REFRESHES: dict[tuple[str, str], float] = {}
_UNSETTLED_LOCK = threading.Lock()
_FINGERPRINT_KEY = os.urandom(32)


# Seconds no token refresh is sent for a service after ``/update_token`` answered HTTP 429
# without a usable ``Retry-After``, and the upper bound for one taken from that header.
REFRESH_429_COOLDOWN = 60.0
REFRESH_429_MAX_COOLDOWN = 900.0
# service -> ``time.monotonic()`` deadline. Process-wide for the same reason as above.
_REFRESH_BLOCKS: dict[str, float] = {}
_REFRESH_BLOCKS_LOCK = threading.Lock()

# Temp files that a running download of this process is writing. Guarded by the lock.
_PARTS_IN_USE: set[Path] = set()
_PARTS_LOCK = threading.Lock()


def _claim_part(filepath: Path) -> Path:
    """A temp file for one download to ``filepath``, used by no other running one.

    ``<name>.part``, or ``<name>.<8 hex digits>.part`` while that one is taken.
    Give it back with :func:`_release_part`.
    """
    part = filepath.with_name(f"{filepath.name}.part")
    with _PARTS_LOCK:
        while part in _PARTS_IN_USE:
            part = filepath.with_name(f"{filepath.name}.{uuid.uuid4().hex[:8]}.part")
        _PARTS_IN_USE.add(part)
    return part


def _release_part(part: Path) -> None:
    """Remove ``part`` if it is still there and give its name back."""
    try:
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)
    finally:
        with _PARTS_LOCK:
            _PARTS_IN_USE.discard(part)


def _block_refresh(service: str, retry_after: Optional[float]) -> None:
    """Start (or extend, never shorten) the refresh cooldown of ``service`` after a 429.

    ``retry_after`` is None or finite and >= 0 (see :func:`_rate_limited`); 0 blocks nothing.
    """
    cooldown = min(REFRESH_429_COOLDOWN if retry_after is None else retry_after, REFRESH_429_MAX_COOLDOWN)
    if cooldown <= 0:
        return
    with _REFRESH_BLOCKS_LOCK:
        _REFRESH_BLOCKS[service] = max(_REFRESH_BLOCKS.get(service, 0.0), time.monotonic() + cooldown)
    logger.warning("Token refreshes blocked", service=service, cooldown=cooldown)


def _raise_if_refresh_blocked(service: str) -> None:
    """Raise ``RateLimitedError`` (with the seconds left) while the cooldown of ``service`` runs."""
    with _REFRESH_BLOCKS_LOCK:
        remaining = _REFRESH_BLOCKS.get(service, 0.0) - time.monotonic()
        if remaining <= 0:
            _REFRESH_BLOCKS.pop(service, None)
            return
    logger.info("Token refresh not sent: rate limited", service=service, retry_after=round(remaining, 3))
    raise RateLimitedError("Token refreshes blocked after HTTP 429", remaining)


def _refresh_key(service: str, credential: Any) -> tuple[str, str]:
    """Key of ``credential`` (a refresh token or a cookie dict) in ``_UNSETTLED_REFRESHES``."""
    raw = json.dumps(credential, sort_keys=True, default=str).encode("utf-8")
    return service, hmac.new(_FINGERPRINT_KEY, raw, hashlib.sha256).hexdigest()


def _mark_refresh_unsettled(key: tuple[str, str]) -> None:
    """Remember for ``REFRESH_UNSETTLED_SECONDS`` that a refresh with this credential got no answer."""
    now = time.monotonic()
    with _UNSETTLED_LOCK:
        for old in [k for k, deadline in _UNSETTLED_REFRESHES.items() if now >= deadline]:
            del _UNSETTLED_REFRESHES[old]
        _UNSETTLED_REFRESHES[key] = now + REFRESH_UNSETTLED_SECONDS


def _take_unsettled_refresh(keys: list[tuple[str, str]]) -> bool:
    """Remove the marks of ``keys``; True when one had not expired (so only one caller gets True)."""
    now = time.monotonic()
    with _UNSETTLED_LOCK:
        deadlines = [_UNSETTLED_REFRESHES.pop(key, None) for key in keys]
    return any(deadline is not None and now < deadline for deadline in deadlines)


def _clear_unsettled_refreshes(service: str) -> None:
    """Forget every mark of ``service`` (a refresh succeeded)."""
    with _UNSETTLED_LOCK:
        for key in [k for k in _UNSETTLED_REFRESHES if k[0] == service]:
            del _UNSETTLED_REFRESHES[key]


def _redact_url(url: str) -> str:
    """Return ``scheme://host[:port]/path`` of ``url`` for logging.

    Signed media URLs carry their credentials in the query string, so the query
    and fragment are dropped, and so is any ``user:password@`` in the authority
    (the host is lowercased; an invalid port is dropped). A URL that cannot be
    parsed is replaced by ``"<unparseable url>"`` so that logging never raises.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparseable url>"
    host = parts.hostname or ""
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if host and port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def url_lifetime_seconds(url: str, now: Optional[float] = None) -> Optional[int]:
    """Seconds until the ``Expires`` query value of a signed URL, negative when it is past.

    ``Expires`` is read as epoch seconds; ``now`` (epoch seconds) defaults to the
    current time. None when the URL has no such value, when the value is not a
    number of at most 19 ASCII digits, or when the URL cannot be parsed. Never
    raises for a bad URL, and logs nothing.
    """
    if not isinstance(url, str):
        return None
    try:
        values = parse_qs(urlsplit(url).query).get("Expires")
    except ValueError:
        return None
    expires = as_int_id(values[0]) if values else None
    if expires is None:
        return None
    return int(expires - (time.time() if now is None else now))


def _int_or_none(value: Any) -> Optional[int]:
    """``value`` if it is a true integer (not a bool), else None — for logging
    server-supplied ids without echoing arbitrary content."""
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _rate_limited(endpoint: str, resp: Any) -> RateLimitedError:
    """Build the error for a 429 response.

    ``retry_after`` is the ``Retry-After`` header as seconds when it is a finite,
    non-negative number, else None (absent, an HTTP date, ``nan``, ``inf``, negative).
    """
    headers = getattr(resp, "headers", None)
    raw = headers.get("Retry-After") if isinstance(headers, Mapping) else None
    ignored: dict[str, str] = {}  # why a present Retry-After header was not used
    try:
        retry_after: Optional[float] = float(raw) if raw is not None else None
    except (TypeError, ValueError) as e:
        retry_after = None
        ignored = {"retry_after_ignored": "unparsable", "error_type": type(e).__name__}
    if retry_after is not None and not (math.isfinite(retry_after) and retry_after >= 0):
        retry_after = None
        ignored = {"retry_after_ignored": "not_finite_or_negative"}
    logger.warning("API rate limited", endpoint=endpoint, retry_after=retry_after, **ignored)
    return RateLimitedError(f"Rate limited at {endpoint}", retry_after)


def _raise_if_refresh_unavailable(resp: Any, plan: str) -> None:
    """Raise when ``/update_token`` answered 429 or 5xx, which says nothing about the session.

    ``plan`` names the credential used (``refresh_token`` or ``cookies``) for the log.
    Raises ``RateLimitedError`` for 429 and ``ApiError`` for 5xx.
    """
    if resp.status == 429:
        raise _rate_limited("/update_token", resp)
    if resp.status >= 500:
        logger.warning("Token refresh unavailable", plan=plan, status=resp.status)
        raise ApiError(f"Server error {resp.status}", resp.status)


def _refresh_unreachable(exc: BaseException, plan: str) -> ApiError:
    """Log and build the ``ApiError`` for a refresh request that got no usable answer."""
    logger.warning("Token refresh unavailable", plan=plan, error_type=type(exc).__name__)
    kind = "Timeout" if isinstance(exc, asyncio.TimeoutError) else "Network error"
    return ApiError(f"{kind}: {type(exc).__name__}")


class Group(Enum):
    HINATAZAKA46 = "hinatazaka46"
    NOGIZAKA46 = "nogizaka46"
    SAKURAZAKA46 = "sakurazaka46"
    YODEL = "yodel"


GROUP_CONFIG = {
    Group.HINATAZAKA46: {
        "api_base": "https://api.message.hinatazaka46.com/v2",
        "app_id": "jp.co.sonymusic.communication.keyakizaka 2.5",
        "auth_url": "https://message.hinatazaka46.com/",
        "display_name": "日向坂46",
        "organization_id": 1,
    },
    Group.NOGIZAKA46: {
        "api_base": "https://api.message.nogizaka46.com/v2",
        "app_id": "jp.co.sonymusic.communication.nogizaka 2.5",
        "auth_url": "https://message.nogizaka46.com/",
        "display_name": "乃木坂46",
        "organization_id": 1,
    },
    Group.SAKURAZAKA46: {
        "api_base": "https://api.message.sakurazaka46.com/v2",
        "app_id": "jp.co.sonymusic.communication.sakurazaka 2.5",
        "auth_url": "https://message.sakurazaka46.com/",
        "display_name": "櫻坂46",
        "organization_id": 1,
    },
    Group.YODEL: {
        "api_base": "https://api.service.yodel-app.com/v2",
        "app_id": "jp.co.sonymusic.communication.yodel 2.5",
        "auth_url": "https://service.yodel-app.com/",
        "display_name": "Yodel",
        "organization_id": None,
    },
}


class Client:
    """
    Async client for Sakamichi Groups Message API.

    Provides methods to authenticate, explore groups/members, and fetch messages.
    Handles token refresh automatically via cookies or refresh_token.

    A ``Client`` may be reused one after another across event loops (for example successive
    ``asyncio.run`` calls): its internal locks are rebuilt for each loop. It must not be used from
    several event loops running at the same time (for example in different threads).

    Attributes:
        group (Group): The target Sakamichi group.
        access_token (str): Current OAuth2 access token.
        refresh_token (str): OAuth2 refresh token.
        cookies (dict): Session cookies used for token refreshing.
        token_manager (TokenManager): Optional manager for persistent underlying storage.
    """

    def __init__(
        self,
        group: Union[Group, str] = Group.HINATAZAKA46,
        access_token: Optional[str] = None,
        refresh_token: Optional[str] = None,
        cookies: Optional[dict[str, str]] = None,
        app_id: Optional[str] = None,
        user_agent: Optional[str] = None,
        auth_dir: Optional[Union[str, Path]] = None,
        use_token_storage: bool = False,
        timeline_min_interval: float = 0.0,
    ):
        """
        Initialize the client.

        Args:
            group: The target sakamichi group (enum or string).
            access_token: The Bearer token for API authentication.
            refresh_token: The Refresh token (if available).
            cookies: Dictionary of browser cookies ("key": "value"), required for refreshing access tokens.
            app_id: The X-Talk-App-ID header value (optional, defaults to group config).
            user_agent: The User-Agent header value (optional, defaults to a browser User-Agent).
            use_token_storage: If True, attempts to load/save credentials using system keyring (or file fallback).
            timeline_min_interval: Minimum seconds between the starts of two
                ``/groups/{id}/timeline`` requests made through this client
                (default 0.0 = no pacing). See the ``timeline_min_interval`` property.

        Raises:
            ValueError: If an invalid group string is provided, or
                ``timeline_min_interval`` is negative, NaN or infinite.
        """
        if isinstance(group, str):
            try:
                group = Group(group.lower())
            except ValueError:
                raise ValueError(f"Invalid group: {group}. Must be one of {[g.value for g in Group]}") from None

        self.group = group
        self.config = GROUP_CONFIG[group]

        self.token_manager = None
        if use_token_storage:
            try:
                self.token_manager = get_token_manager()
                # Attempt to auto-load if explicit tokens not provided
                if not access_token:
                    saved = self.token_manager.load_session(self.group.value)
                    if saved:
                        access_token = saved.get("access_token")
                        refresh_token = saved.get("refresh_token") or refresh_token
                        cookies = saved.get("cookies") or cookies
                        logger.info(f"Loaded credentials for {self.group.value} from storage.")
            except Exception as e:
                logger.warning("Failed to initialize token storage", error_type=type(e).__name__)

        self.access_token = access_token
        self.refresh_token = refresh_token
        self.cookies = cookies
        self.auth_dir = Path(auth_dir) if auth_dir else None

        # Single-flight guard for token refresh (PY-I5): concurrent 401s must not
        # each POST /update_token with the same (soon-to-be-rotated) cookie.
        # PY-CORE-05: created lazily on first use (see _get_refresh_lock) rather
        # than here. On Python 3.9 (still supported) asyncio.Lock() binds the
        # event loop at construction; a `Client(...)` built at import/setup time
        # then awaited under asyncio.run() would raise "bound to a different event
        # loop". Deferring creation to the running loop avoids that.
        self._refresh_lock: Optional[asyncio.Lock] = None
        self._refresh_lock_loop: Optional[asyncio.AbstractEventLoop] = None

        # Timeline pacing (see the ``timeline_min_interval`` property). The lock is
        # created lazily for the same reason as ``_refresh_lock``.
        self._timeline_min_interval = 0.0
        self._timeline_lock: Optional[asyncio.Lock] = None
        self._timeline_lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._timeline_last_start: Optional[float] = None
        self._timeline_paced_requests = 0
        self._timeline_waited = 0.0
        # Fail-fast after a timeline 429 (see ``timeline_blocked_remaining``): a
        # ``time.monotonic()`` deadline, None when not blocked.
        self._timeline_blocked_until: Optional[float] = None
        self._timeline_short_circuited = 0
        self.timeline_min_interval = timeline_min_interval

        # Destination -> the reason its last download left for take_unavailable_reason.
        self._unavailable_media: dict[Path, str] = {}

        self.app_id = app_id or self.config["app_id"]

        self.api_base = self.config["api_base"]

        # User-Agent: an explicit override wins over the default.
        self.user_agent = user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

        self.headers = self._build_headers()
        if self.access_token:
            self.headers["Authorization"] = f"Bearer {self.access_token}"

    @property
    def timeline_min_interval(self) -> float:
        """Minimum seconds between the starts of two timeline requests (0.0 = off).

        While above 0, every HTTP request to ``/groups/{id}/timeline`` made through
        this client (``get_messages`` pages, the ``order=asc`` probe, the 401 retry
        inside ``fetch_json``, ``mark_group_read``) waits so that consecutive request
        starts are at least this many seconds apart, also under concurrent callers.
        Other endpoints and CDN downloads are never paced. May be changed at any time;
        setting a negative, NaN or infinite value raises ``ValueError``. Pacing is per client,
        i.e. per service. Callers that enable it can pass ``page_delay=0`` to
        ``get_messages`` so the pause is not doubled. The spacing is between request
        starts at this client, not on the wire: a slow response or a retry does not
        shift it.

        Independently of this setting, a timeline request that returns HTTP 429 blocks
        all timeline requests of this client for the ``Retry-After`` seconds (or
        ``TIMELINE_429_COOLDOWN`` when absent or unusable, at most
        ``TIMELINE_429_MAX_COOLDOWN``): see ``fetch_json`` and ``timeline_blocked_remaining``.
        """
        return self._timeline_min_interval

    @timeline_min_interval.setter
    def timeline_min_interval(self, value: float) -> None:
        value = float(value)
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"timeline_min_interval must be a finite number >= 0, got {value}")
        old = self._timeline_min_interval
        if value == old:
            return
        if value == 0.0 and self._timeline_paced_requests:
            logger.info(
                "Timeline pacing summary",
                requests=self._timeline_paced_requests,
                waited_seconds=round(self._timeline_waited, 3),
            )
        if old == 0.0:
            self._timeline_paced_requests = 0
            self._timeline_waited = 0.0
        self._timeline_min_interval = value
        logger.debug("Timeline pacing set", interval=value)

    async def _pace_timeline(self, endpoint: str) -> None:
        """Wait until a request to ``endpoint`` may start (timeline endpoints only).

        Serialised with one lock per client; the start time is recorded after any
        wait, so concurrent callers queue up ``timeline_min_interval`` apart.
        """
        if self._timeline_min_interval <= 0 or not _TIMELINE_ENDPOINT.match(endpoint):
            return
        loop = asyncio.get_running_loop()
        if self._timeline_lock is None or self._timeline_lock_loop is not loop:
            # First use, or the client moved to another event loop (e.g. a second
            # ``asyncio.run``): a lock with waiters is bound to its loop. The last
            # start time is kept, so the spacing carries over.
            self._timeline_lock = asyncio.Lock()
            self._timeline_lock_loop = loop
        async with self._timeline_lock:
            # A 429 may have landed while this request queued: drain without waiting and
            # without counting it as a paced request.
            self._raise_if_timeline_blocked(endpoint)
            interval = self._timeline_min_interval  # may have changed while queued
            if interval > 0:
                if self._timeline_last_start is not None:
                    wait = self._timeline_last_start + interval - time.monotonic()
                    if wait > 0:
                        await asyncio.sleep(wait)
                        self._timeline_waited += wait
                self._timeline_paced_requests += 1
            self._timeline_last_start = time.monotonic()

    @property
    def timeline_blocked_remaining(self) -> Optional[float]:
        """Seconds left of the timeline cooldown after an HTTP 429, or None if not blocked.

        While it is not None, every ``/groups/{id}/timeline`` request through this client
        raises ``RateLimitedError`` without being sent (see ``fetch_json``). Read-only;
        the block ends by itself.
        """
        remaining = self._timeline_block_left()
        return remaining if remaining > 0 else None

    def _timeline_block_left(self) -> float:
        """Seconds left of the timeline block, 0.0 when not blocked (clears an expired one)."""
        until = self._timeline_blocked_until
        if until is None:
            return 0.0
        remaining = until - time.monotonic()
        if remaining <= 0:
            self._timeline_blocked_until = None
            if self._timeline_short_circuited:
                logger.debug("Timeline block expired", short_circuited=self._timeline_short_circuited)
                self._timeline_short_circuited = 0
            return 0.0
        return remaining

    def _raise_if_timeline_blocked(self, endpoint: str) -> None:
        """Raise ``RateLimitedError`` without sending if ``endpoint`` is a blocked timeline."""
        if not _TIMELINE_ENDPOINT.match(endpoint):
            return
        remaining = self._timeline_block_left()
        if remaining > 0:
            self._timeline_short_circuited += 1
            logger.debug(
                "Timeline request short-circuited",
                endpoint=endpoint,
                retry_after=round(remaining, 3),
                short_circuited=self._timeline_short_circuited,
            )
            raise RateLimitedError(f"Timeline requests blocked after HTTP 429 at {endpoint}", remaining)

    def _block_timeline(self, endpoint: str, err: RateLimitedError) -> RateLimitedError:
        """Start (or extend, never shorten) the timeline cooldown after a 429; returns ``err``.

        The cooldown is ``err.retry_after`` (finite, >= 0) capped at
        ``TIMELINE_429_MAX_COOLDOWN``, else ``TIMELINE_429_COOLDOWN``. A cooldown of 0
        blocks nothing.
        """
        if not _TIMELINE_ENDPOINT.match(endpoint):
            return err
        cooldown = err.retry_after if err.retry_after is not None else TIMELINE_429_COOLDOWN
        if not (math.isfinite(cooldown) and cooldown >= 0):
            cooldown = TIMELINE_429_COOLDOWN
        cooldown = min(cooldown, TIMELINE_429_MAX_COOLDOWN)
        if cooldown <= 0:
            return err
        if self._timeline_block_left() <= 0:
            self._timeline_short_circuited = 0
            logger.warning("Timeline requests blocked", cooldown=cooldown)
        self._timeline_blocked_until = max(self._timeline_blocked_until or 0.0, time.monotonic() + cooldown)
        return err

    def _build_headers(self) -> dict[str, str]:
        """Build the request headers of the web client (origin, referer, browser User-Agent)."""
        return {
            "x-talk-app-id": self.app_id,
            "user-agent": self.user_agent,
            "content-type": "application/json",
            "accept": "application/json",
            "x-talk-app-platform": "web",
            "origin": self.config["auth_url"].rstrip("/"),
            "referer": self.config["auth_url"],
            "accept-language": "ja,en-US;q=0.9,en;q=0.8",
        }

    async def update_token(self, new_token: str, new_refresh_token: Optional[str] = None) -> None:
        """
        Update the instance's access token and headers.

        Args:
            new_token: The new Bearer token string.
            new_refresh_token: Optional new refresh token.
        """
        self.access_token = new_token
        if new_refresh_token:
            self.refresh_token = new_refresh_token

        self.headers["Authorization"] = f"Bearer {new_token}"
        logger.debug("Access token updated.")

        if self.token_manager:
            try:
                self.token_manager.save_session(self.group.value, self.access_token, self.refresh_token, self.cookies)
            except Exception as e:
                logger.warning("Failed to auto-save refreshed token", error_type=type(e).__name__)

    def save_session(self) -> None:
        """Manually save current session to storage if configured."""
        if self.token_manager and self.access_token:
            self.token_manager.save_session(self.group.value, self.access_token, self.refresh_token, self.cookies)

    async def fetch_json(
        self, session: aiohttp.ClientSession, endpoint: str, params: Optional[dict[str, Any]] = None
    ) -> Optional[dict[str, Any]]:
        """
        Helper method to perform JSON GET requests.

        Args:
            session: Active aiohttp ClientSession.
            endpoint: API endpoint path (e.g. "/groups"). Requests to
                ``/groups/{id}/timeline``, including the retry after a 401, wait
                first when ``timeline_min_interval`` is above 0. After any
                timeline request returned HTTP 429, timeline requests through this
                client raise ``RateLimitedError`` without being sent until the
                cooldown ends (``Retry-After`` seconds when the 429 carried a finite
                value >= 0, capped at ``TIMELINE_429_MAX_COOLDOWN``, else
                ``TIMELINE_429_COOLDOWN``; a later 429 never shortens it); requests
                waiting in the pacing gate raise at once and check again after a wait. Other endpoints are unaffected.
            params: Query parameters.

        Returns:
            The JSON body of a 200, or None when the server answered 404 (nothing there).

        Raises:
            ApiError: On every other failure, with ``status_code`` when there was an
                answer: a refused request (403, any 4xx other than 404, a 401 that
                stays after a successful token refresh), a server error (5xx) or any
                other status, and a success answer whose body is ``null`` or cannot be
                parsed (its own status, 200 for a GET); and without one: a network error or a timeout,
                kept as ``__cause__``. An answer that cannot be parsed has no
                ``__cause__``, because the parse error holds the body or the request
                headers. Also when the token refresh a 401 triggered fails with a
                network error, a timeout, a 5xx or an unreadable 200 (that last one
                without ``status_code``).
            RateLimitedError: On HTTP 429 (also during or after a token refresh), and for a
                timeline request made during the cooldown that follows such a 429
                (not sent; ``retry_after`` is the remaining cooldown in seconds).
            SessionExpiredError: If the session is invalidated during the request.
            RefreshFailedError: If a 401 triggers a token refresh and it is refused
                by every refresh plan (surfaced so callers can prompt re-login).
        """
        logger.debug("API GET request", endpoint=endpoint, params=params)
        return await self._request(session, "get", endpoint, params=params)

    async def _request(
        self,
        session: aiohttp.ClientSession,
        method: Literal["get", "post", "delete"],
        endpoint: str,
        *,
        success: tuple[int, ...] = (200,),
        read_body: bool = True,
        **kwargs: Any,
    ) -> Any:
        """Send one API request, refreshing the token and retrying once after a 401.

        The one place that maps answers to errors for :meth:`fetch_json`,
        :meth:`post_json` and :meth:`delete_json` (see ``fetch_json`` for what is
        raised). Returns the JSON body for a status in ``success`` (True with
        ``read_body=False``) and None for a 404.
        """
        url = f"{self.api_base}{endpoint}"
        try:
            for retried in (False, True):
                self._raise_if_timeline_blocked(endpoint)
                await self._pace_timeline(endpoint)
                self._raise_if_timeline_blocked(endpoint)  # a 429 may have arrived while waiting
                async with getattr(session, method)(url, headers=self.headers, **kwargs) as resp:
                    status = resp.status
                    if status in success:
                        # 204 has no body; None would read as a 404.
                        unreadable: Optional[str] = None
                        try:
                            data = True if not read_body else {} if status == 204 else await resp.json()
                        except _PARSE_ERRORS as e:
                            unreadable = type(e).__name__
                        if unreadable is not None:
                            # Outside the handler, see _PARSE_ERRORS.
                            logger.warning(
                                "API answer unreadable",
                                method=method,
                                endpoint=endpoint,
                                status=status,
                                error_type=unreadable,
                            )
                            raise ApiError("The answer could not be read", status)
                        if data is None:
                            logger.warning("API answer empty", method=method, endpoint=endpoint, status=status)
                            raise ApiError("The answer has no content", status)
                        logger.debug("API request success", method=method, endpoint=endpoint, status=status)
                        return data
                    if status == 429:
                        raise self._block_timeline(endpoint, _rate_limited(endpoint, resp))
                if status == 404:
                    logger.warning("API returned 404", method=method, endpoint=endpoint)
                    return None
                if status >= 500:
                    logger.error("API server error", method=method, endpoint=endpoint, status=status)
                    raise ApiError(f"Server error {status}", status)
                if status == 401 and not retried:
                    logger.warning("API returned 401 Unauthorized", method=method, endpoint=endpoint, will_retry=True)
                    if await self.refresh_access_token(session):
                        continue  # once more, with the new token
                # Not an auth error, also for a 401: a lost sign-in is raised by the
                # refresh, so this only says that the request was refused.
                logger.warning("API request refused", method=method, endpoint=endpoint, status=status, retried=retried)
                raise ApiError(f"Request refused: status {status}", status)
        except ApiError:
            raise
        except (SessionExpiredError, RefreshFailedError) as e:
            # Propagate auth failures so callers can prompt re-login.
            logger.debug("Auth error during API request", endpoint=endpoint, error_type=type(e).__name__)
            raise
        except aiohttp.ClientError as e:
            # Only the type: aiohttp's text can embed the full (possibly signed) URL.
            logger.error("Network error fetching", method=method, url=_redact_url(url), error_type=type(e).__name__)
            raise ApiError(f"Network error: {type(e).__name__}") from e
        except asyncio.TimeoutError as e:
            # PY-CORE-02: aiohttp's TOTAL request timeout raises asyncio.TimeoutError,
            # which is NOT an aiohttp.ClientError subclass, and its text is empty.
            logger.error("Timeout fetching", method=method, url=_redact_url(url), error_type=type(e).__name__)
            raise ApiError(f"Timeout: {type(e).__name__}") from e
        except Exception as e:
            # Only the type: the response body being handled may be quoted in the text.
            logger.error("Unexpected error fetching", method=method, endpoint=endpoint, error_type=type(e).__name__)
            raise ApiError(f"Unexpected error: {type(e).__name__}") from e

    def _get_refresh_lock(self) -> asyncio.Lock:
        """Return the single-flight refresh lock, creating it lazily.

        PY-CORE-05: the lock is created on first use (inside a running coroutine)
        rather than in ``__init__`` so that on Python 3.9 it binds to the event
        loop that actually awaits it, not whichever loop happened to exist at
        construction time. It is rebuilt when the running loop is not the one it
        was created on (a client reused across ``asyncio.run`` calls), because a
        lock that has waiters is bound to its loop and raises ``RuntimeError`` on
        another.
        """
        loop = asyncio.get_running_loop()
        if self._refresh_lock is None or self._refresh_lock_loop is not loop:
            self._refresh_lock = asyncio.Lock()
            self._refresh_lock_loop = loop
        return self._refresh_lock

    async def refresh_access_token(self, session: aiohttp.ClientSession) -> bool:
        """
        Attempt to refresh the access token (refresh_token → cookies → headless).

        Guarded by an ``asyncio.Lock`` so concurrent 401s do not race and rotate
        the session cookie under each other (single-flight, PY-I5). After
        acquiring the lock, re-checks whether another caller already refreshed
        the token and returns early if so.

        A refresh request that is not answered (network error, timeout) or is
        answered with 429, 5xx or a 200 whose body cannot be parsed as JSON says
        nothing about the session: the refresh stops there, without trying the
        remaining plans or starting a browser, and can be retried later. The stored
        credentials are left as they are. (A 200 with an empty body is taken as a
        refusal: the next plan is tried.)

        The answer may have been lost after the server had already replaced the
        session cookie; the same holds for a refresh cancelled while under way, but
        not for a 429 or a connection that was never made.
        So when a refresh with the same credential, from any client
        of this process, is told within ``REFRESH_UNSETTLED_SECONDS`` that the
        session ended, the headless browser is tried once (needs ``auth_dir``)
        before ``SessionExpiredError`` is raised. A successful refresh of the
        service ends this.

        After a 429 no refresh is sent for this service, by any client of this
        process and by no plan, until the ``Retry-After`` seconds have passed (at
        most ``REFRESH_429_MAX_COOLDOWN``; ``REFRESH_429_COOLDOWN`` when the header
        is absent or unusable). Until then this method raises ``RateLimitedError``
        at once, with the seconds left as ``retry_after``.

        Returns:
            True: a refresh was performed, or another caller already refreshed the
            token while this call waited on the lock. Every failure raises.

        Raises:
            ApiError: The refresh could not be asked for now (network error,
                timeout, 5xx or an unreadable 200). Usually not a lost sign-in:
                retry later. A network error or a timeout is kept as ``__cause__``;
                a parse error is not, because it can hold tokens.
            RateLimitedError: The same for HTTP 429 (a subclass of ``ApiError``), and
                during the cooldown that follows one.
            SessionExpiredError: The server says the session was invalidated.
            RefreshFailedError: No refresh credentials are available, or every
                available plan failed otherwise.
        """
        # Snapshot the token before we contend for the lock. If it changes while
        # we wait, another concurrent caller already refreshed → skip our attempt.
        token_before_wait = self.access_token
        async with self._get_refresh_lock():
            # PY-CORE-01: The ONLY safe early-exit is "another in-flight caller
            # already refreshed the token while we waited on the lock". Detect
            # that by the token having actually CHANGED, not by the token merely
            # looking valid: a server-revoked-but-unexpired JWT still has plenty
            # of `exp` remaining, and short-circuiting on `remaining > 300` there
            # would re-send the rejected token forever (and silently no-op a
            # consumer's proactive refresh, e.g. SakaDesk's 10-minute refresh).
            # So a genuine refresh request always reaches the server unless a
            # concurrent refresh just succeeded.
            if self.access_token != token_before_wait and self.access_token:
                remaining = self.get_token_expiry_seconds()
                # Only trust the concurrent refresh if it produced a token that
                # isn't itself already inside the danger window (otherwise fall
                # through and refresh again).
                if remaining is None or remaining > 300:
                    logger.debug(
                        "Token already refreshed by another caller; skipping redundant refresh.",
                        remaining_seconds=remaining,
                    )
                    return True
            _raise_if_refresh_blocked(self.group.value)
            sent: list[tuple[str, str]] = []
            try:
                refreshed = await self._perform_refresh(session, sent)
            except asyncio.CancelledError:
                logger.info("Token refresh cancelled", request_sent=bool(sent))
                if sent:
                    _mark_refresh_unsettled(sent[-1])
                raise
            except ApiError as e:
                if isinstance(e, RateLimitedError):
                    _block_refresh(self.group.value, e.retry_after)
                # A 429 or a connection never made cannot have replaced the cookie.
                processed = not isinstance(e, RateLimitedError) and not isinstance(
                    e.__cause__, aiohttp.ClientConnectorError
                )
                if sent and processed:  # the last credential sent is the one without an answer
                    _mark_refresh_unsettled(sent[-1])
                raise
            except AuthError:
                if self.auth_dir and self.auth_dir.exists():  # else the browser was not tried
                    _take_unsettled_refresh(sent)
                raise
            _clear_unsettled_refreshes(self.group.value)
            return refreshed

    async def _perform_refresh(self, session: aiohttp.ClientSession, sent: list[tuple[str, str]]) -> bool:
        """Run the actual token refresh flow. Must be called with the refresh lock held.

        Appends the :func:`_refresh_key` of each credential to ``sent`` before sending it.
        See :meth:`refresh_access_token` for the return/raise contract.
        """
        has_refresh_token = bool(self.refresh_token)
        has_cookies = bool(self.cookies)
        has_auth_dir = bool(self.auth_dir and self.auth_dir.exists())
        cookie_keys = list(self.cookies.keys()) if self.cookies else []

        cookies_usable = bool(self.cookies)

        logger.info(
            "Token refresh attempt starting",
            has_refresh_token=has_refresh_token,
            has_cookies=has_cookies,
            has_auth_dir=has_auth_dir,
            cookie_keys=cookie_keys,
            current_token_expiry_seconds=self.get_token_expiry_seconds(),
        )

        # Early exit only if ALL refresh methods are unavailable.
        # PY-CORE-06: a token-only Client whose token expired has no way to
        # refresh — surface that as an auth error so callers can prompt re-login,
        # instead of returning False → fetch_json None → silent empty results
        # forever. Mirrors the "all plans failed" RefreshFailedError below.
        if not self.refresh_token and not cookies_usable and not (self.auth_dir and self.auth_dir.exists()):
            logger.warning("No credentials (refresh_token/cookies/auth_dir) available for refresh.")
            raise RefreshFailedError(
                "The access token expired and no refresh credentials "
                "(refresh_token/cookies/auth_dir) are available. Please log in again."
            )

        url = f"{self.api_base}/update_token"

        # Headers for refresh: exclude Authorization, but keep Platform/Origin/Referer
        refresh_headers = self.headers.copy()
        refresh_headers.pop("Authorization", None)

        # 1. Plan A — refresh_token grant, when the /signin response carried a
        # refresh_token (captured at login).
        if self.refresh_token:
            logger.debug("Attempting refresh using refresh_token...")
            sent.append(_refresh_key(self.group.value, self.refresh_token))
            unreadable: Optional[ApiError] = None
            try:
                async with session.post(
                    url, headers=refresh_headers, json={"refresh_token": self.refresh_token}
                ) as resp:
                    _raise_if_refresh_unavailable(resp, "refresh_token")
                    if resp.status == 200:
                        data = await resp.json()
                        new_at = data.get("access_token")
                        if new_at:
                            await self.update_token(new_at, data.get("refresh_token"))
                            logger.info("Token refreshed successfully via refresh_token.")
                            return True
                    # 400/401, any other status, or a 200 without a token.
                    logger.warning("refresh_token refresh refused; falling back", status=resp.status)
            except ApiError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                # ValueError: a 200 whose body is not valid JSON (only a 200 body is read).
                failure = _refresh_unreachable(e, "refresh_token")
                if not isinstance(e, _PARSE_ERRORS):
                    raise failure from e
                unreadable = failure
            except Exception as e:
                logger.warning("refresh_token refresh failed; falling back", error_type=type(e).__name__)
            if unreadable is not None:
                raise unreadable  # outside the handler, see _PARSE_ERRORS

        # Set when the session was reported ended but the browser still gets one try.
        session_ended: Optional[SessionExpiredError] = None

        # 2. Try cookies (Web Session) if available
        if cookies_usable:
            logger.debug(
                "Attempting cookie-based refresh (Plan B)",
                cookie_count=len(self.cookies),
                session_cookie_present="session" in self.cookies,
            )
            sent.append(_refresh_key(self.group.value, self.cookies))
            cookie_status: Optional[int] = None
            cookie_unreadable: Optional[ApiError] = None
            try:
                # For web sessions, pass cookies with refresh_token:null
                async with session.post(
                    url, headers=refresh_headers, json={"refresh_token": None}, cookies=self.cookies
                ) as resp:
                    # Safe cookie key extraction (handles both real responses and mocks)
                    try:
                        response_cookie_keys = list(resp.cookies.keys()) if resp.cookies else []
                    except (TypeError, AttributeError):
                        response_cookie_keys = []

                    logger.info(
                        "Cookie refresh response received", status=resp.status, response_cookies=response_cookie_keys
                    )
                    cookie_status = resp.status
                    _raise_if_refresh_unavailable(resp, "cookies")

                    if resp.status == 200:
                        data = await resp.json()
                        new_token = data.get("access_token")
                        if new_token:
                            old_expiry = self.get_token_expiry_seconds()

                            # CRITICAL (PY-C2): Capture the rotated session cookies
                            # from the response BEFORE persisting. The server
                            # rotates the session cookie on each update_token call;
                            # persisting before capture would store the
                            # already-consumed cookie, forcing a re-login on the
                            # next restart.
                            cookies_updated = []
                            if resp.cookies:
                                for key, cookie in resp.cookies.items():
                                    self.cookies[key] = cookie.value
                                    cookies_updated.append(key)
                                logger.info(
                                    "Session cookies updated from response",
                                    updated_cookies=cookies_updated,
                                    new_cookie_count=len(self.cookies),
                                )

                            # Persist token + freshly-rotated cookies together.
                            await self.update_token(new_token)
                            new_expiry = self.get_token_expiry_seconds()

                            logger.info(
                                "Token refreshed successfully via session cookies",
                                old_expiry_seconds=old_expiry,
                                new_expiry_seconds=new_expiry,
                            )
                            return True
                        logger.warning("Cookie refresh answer carried no access token", status=resp.status)
                    elif resp.status == 400:
                        # Session invalidated (e.g., user logged in from another browser)
                        body = await resp.json()
                        # Status and size only, never the body (see PY-SEC-03 below).
                        logger.warning("Cookie refresh returned 400", status=400, body_length=len(str(body)))
                        if body.get("code") == "invalid_parameter":
                            logger.error(
                                "Session invalidated - user may have logged in elsewhere or session expired on server."
                            )
                            session_ended = SessionExpiredError(
                                "Your session has been invalidated. "
                                "This usually happens when you log in from another browser."
                            )
                            if not (has_auth_dir and _take_unsettled_refresh(sent)):
                                raise session_ended
                            # An earlier answer may have been lost after the server
                            # rotated the cookie sent now, so this refusal may only mean
                            # "old cookie": let the browser (Plan C) try once.
                            logger.warning("Session reported ended after an unanswered refresh; trying the browser")
                    elif resp.status == 401:
                        logger.warning("Cookie refresh returned 401 - session cookies may be expired")
                    else:
                        # PY-SEC-03: do NOT log the raw /update_token body — this
                        # endpoint echoes fresh access_token/refresh_token, and a
                        # non-standard status (e.g. a 403 that still carries a
                        # token) would write credential material to debug.log. Log
                        # only the status.
                        logger.warning(
                            "Cookie refresh failed with unexpected status",
                            status=resp.status,
                        )
            except (SessionExpiredError, ApiError):
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
                # ValueError: a body that claims to be JSON and is not.
                if cookie_status != 400 or not isinstance(e, (aiohttp.ContentTypeError, ValueError)):
                    failure = _refresh_unreachable(e, "cookies")
                    if not isinstance(e, _PARSE_ERRORS):
                        raise failure from e
                    cookie_unreadable = failure
                else:
                    # A 400 whose body is not JSON is still a refusal: go on to Plan C.
                    logger.warning("Cookie refresh refused without a readable reason", status=cookie_status)
            except Exception as e:
                logger.error("Cookie refresh attempt failed", error_type=type(e).__name__)
            if cookie_unreadable is not None:
                raise cookie_unreadable  # outside the handler, see _PARSE_ERRORS

        # 3. Try Headless Browser (Plan C)
        if self.auth_dir and self.auth_dir.exists():
            try:
                # Lazy import to avoid circular dependency
                from .auth import BrowserAuth

                logger.info("Attempting headless browser refresh (Plan C)...")

                # Check if playwright is installed by trying import, though BrowserAuth import essentially checked it
                creds = await BrowserAuth.refresh_token_headless(self.group, self.auth_dir)
                if creds:
                    # Update local state
                    await self.update_token(creds["access_token"])
                    self.cookies = creds.get("cookies", {})

                    # Persist immediately
                    if self.token_manager:
                        self.token_manager.save_session(
                            self.group.value, self.access_token, self.refresh_token, self.cookies
                        )

                    logger.info("Headless refresh successful!")
                    return True
            except Exception as e:
                # Only the type: Playwright's text carries the profile path.
                logger.warning("Headless refresh failed", error_type=type(e).__name__)

        if session_ended is not None:
            raise session_ended

        # All refresh plans exhausted - this is unexpected and should be reported
        logger.error("All token refresh plans failed - raising RefreshFailedError")
        raise RefreshFailedError(
            "All token refresh attempts failed unexpectedly. Please log in again to continue using the service."
        )

    def get_token_expiry_seconds(self) -> Optional[int]:
        """
        Extract expiry time from the current access token (JWT).

        Parses the JWT payload to extract the 'exp' claim and calculates
        seconds remaining until expiry. Does not verify the token signature.

        Returns:
            Seconds remaining until token expiry (can be negative if expired),
            or None if no token is set or token cannot be parsed.

        Example:
            >>> remaining = client.get_token_expiry_seconds()
            >>> if remaining is not None and remaining < 300:
            ...     # Token expires in less than 5 minutes
            ...     await client.refresh_access_token(session)
        """
        if not self.access_token:
            return None
        return get_jwt_remaining_seconds(self.access_token)

    async def refresh_if_needed(self, session: aiohttp.ClientSession, min_seconds_remaining: int = 300) -> bool:
        """
        Refresh token only if it expires within min_seconds_remaining.

        This implements "lazy refresh" - avoiding unnecessary API calls when
        the token is still valid for a reasonable time.

        Args:
            session: Active aiohttp ClientSession.
            min_seconds_remaining: Threshold in seconds. Refresh if token
                expires within this time. Default: 300 (5 minutes).

        Returns:
            True if refresh happened, False if skipped (token still valid).

        Raises:
            ApiError: If the refresh could not be asked for now (network error,
                timeout, 5xx, a 200 whose body is not JSON, or 429 as
                ``RateLimitedError``). Retry later; the sign-in is usually not lost.
            SessionExpiredError: If refresh fails due to invalidated session.
            RefreshFailedError: If the token is expired and no refresh path is
                available (no refresh_token/cookies/auth_dir), or all refresh
                attempts fail. Callers doing proactive refresh should catch this
                (in addition to SessionExpiredError) and prompt re-login.
        """
        remaining = self.get_token_expiry_seconds()

        logger.info(
            "Checking if token refresh needed",
            remaining_seconds=remaining,
            threshold_seconds=min_seconds_remaining,
            token_present=bool(self.access_token),
            cookies_present=bool(self.cookies),
            cookie_count=len(self.cookies) if self.cookies else 0,
        )

        if remaining is None:
            # Can't parse expiry, refresh to be safe
            logger.warning("Cannot parse token expiry (JWT decode failed), refreshing conservatively")
            return await self.refresh_access_token(session)

        if remaining <= 0:
            logger.warning("Token already expired!", expired_by_seconds=abs(remaining))
            return await self.refresh_access_token(session)

        if remaining <= min_seconds_remaining:
            logger.info(
                "Token expires soon, triggering refresh",
                remaining_seconds=remaining,
                threshold_seconds=min_seconds_remaining,
            )
            return await self.refresh_access_token(session)

        logger.debug(
            "Token still valid, skipping refresh",
            remaining_seconds=remaining,
            remaining_minutes=round(remaining / 60, 1),
            threshold_seconds=min_seconds_remaining,
        )
        return False

    async def get_groups(self, session: aiohttp.ClientSession, include_inactive: bool = False) -> list[dict[str, Any]]:
        """
        Fetch all subscribed groups (artists).

        Args:
            session: Active aiohttp ClientSession.
            include_inactive: If True, includes expired/suspended subscriptions
                              for open groups.

        Returns:
            List of group objects. Includes closed groups (state='closed')
            for graduation detection — callers should skip syncing these
            as their timeline/members endpoints return 404.

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning ``[]``.
            ApiError: On any other failure, including a refused request, a 404 and
                an answer that is not a list, so ``[]`` always means "no groups".
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        org_id = self.config.get("organization_id")
        params = {"organization_id": org_id} if org_id is not None else None
        groups = await self.fetch_json(session, "/groups", params)
        if not isinstance(groups, list):
            logger.warning("Group list unavailable", found_type=type(groups).__name__)
            raise ApiError("The service returned no group list")

        filtered = []
        for g in groups:
            # Always include closed groups for graduation detection.
            # Callers must skip syncing these (timeline/members return 404).
            if g.get("state") == "closed":
                filtered.append(g)
                continue

            # Open groups: check subscription state
            sub = g.get("subscription")
            sub_state = sub.get("state") if sub else None

            if sub_state == "active":
                filtered.append(g)
            elif include_inactive and sub_state is not None:
                # Include expired/suspended open groups the user previously subscribed to.
                # Skip groups with no subscription (never subscribed — avoids pulling
                # all unsubscribed orgs when organization_id is omitted for Yodel).
                filtered.append(g)
        return filtered

    async def get_members(self, session: aiohttp.ClientSession, group_id: int) -> list[dict[str, Any]]:
        """
        Fetch all members (timelines) within a group.

        Args:
            session: Active aiohttp ClientSession.
            group_id: The ID of the group/artist.

        Returns:
            List of member objects; ``[]`` also when the server answers 404 (e.g. a
            closed group).

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning ``[]``.
            ApiError: On a refused request, a server error (5xx) or a network error.
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        result = await self.fetch_json(session, f"/groups/{group_id}/members")
        return result or []

    async def _timeline_first_id(self, session: aiohttp.ClientSession, group_id: int) -> Optional[int]:
        """Id of the room's very first message (``order=asc``, one item) as an
        ``int`` (numeric strings converted like ``get_messages`` rows), or None if
        the probe found nothing or its row has no integer id. Used to tell the true start
        of a timeline apart from a dropped continuation on a full page."""
        data = await self.fetch_json(
            session,
            f"/groups/{group_id}/timeline",
            {"count": 1, "order": "asc", "clear_unread": "false"},
        )
        messages = (data or {}).get("messages") or []
        first = messages[0] if messages else None
        return as_int_id(first.get("id")) if isinstance(first, dict) else None

    async def get_messages(
        self,
        session: aiohttp.ClientSession,
        group_id: int,
        since_id: Optional[int] = None,
        since_ts: Optional[str] = None,
        max_id: Optional[int] = None,
        progress_callback=None,
        clear_unread: bool = False,
        page_delay: float = 0.5,
    ) -> list[dict[str, Any]]:
        """
        Fetch all new messages from a group's timeline.

        Args:
            session: Active aiohttp ClientSession.
            group_id: The ID of the group/artist.
            since_id: (Deprecated) Message ID cursor. Ignored when since_ts is set.
            since_ts: ISO timestamp cursor. Fetch messages published after this time.
            max_id: Ignored by API, kept for compatibility.
            progress_callback: Optional async function(date_str, count).
            clear_unread: If True, the server clears the account's unread badge for
                this group (the official app sends this on chat-open). Defaults to
                False so a background sync does NOT zero the user's unread count on
                the official mobile app.
            page_delay: Seconds to wait between page requests (default 0.5). To stay
                under the API rate limit during long full-history fetches, set
                ``timeline_min_interval`` on the client instead (and pass
                ``page_delay=0`` so the pause is not doubled).

        Returns:
            List of message dicts, sorted by ID ascending. When the timeline ends
            on a partial page (no continuation, or one echoing its continuation)
            during a full fetch (neither ``since_ts`` nor ``since_id``) or before
            reaching the cursor (``since_ts``, or one found via ``since_id``),
            that is the start of the timeline and every fetched message is
            returned. A full last page without a continuation is also accepted
            as the start of the timeline when the room's first message (probed
            with ``order=asc``) has the smallest id among the collected
            messages; merely being collected is not enough.
            Messages published at the cursor's own timestamp are included: paging
            goes on past a page whose oldest message has exactly that timestamp,
            if the page carries a continuation.
            Rows whose ``id`` is not an integer (or the ASCII digits of one) are
            dropped and counted in a ``Timeline ids refused`` warning; every
            returned row's ``id`` is an ``int``. The page's oldest timestamp
            (progress callback, cursor stop) is read from its last kept row.

        A page request that fails with a network error, a timeout or a 5xx is sent
        again, up to ``TIMELINE_PAGE_RETRIES`` tries in total, after
        ``TIMELINE_PAGE_RETRY_DELAY`` seconds times the number of the failed try
        (one ``timeline_page_retry`` warning each). This includes such a failure of
        the token refresh a 401 triggered. The ``order=asc`` probe is not retried.

        Raises:
            ApiError: If a page request fails (see ``fetch_json``; for the failures
                above, on its last try), whatever the
                cursor. Also if pagination stops in a way that could hide unfetched
                messages — a page answered with 404 or an empty page carrying a
                continuation after earlier pages were collected; on a full fetch
                (neither ``since_ts`` nor ``since_id``), a first page answered with 404 or an
                empty first page carrying a continuation (with a cursor, both
                return ``[]``); or, on a full fetch or while the cursor is still
                unreached: a full page with a repeated continuation (always), a
                full page with a missing continuation (unless the ``order=asc``
                probe confirms the timeline start), or a page that replays
                already-collected messages; or a page whose rows all lack an
                integer ``id`` (nothing usable, so the room is not read as empty).
            RateLimitedError: On HTTP 429 for any page (a subclass of
                ``ApiError``), instead of returning ``[]`` or a partial list.
            SessionExpiredError, RefreshFailedError: Auth failures of a page request.
        """
        all_messages: dict[int, dict[str, Any]] = {}
        refused_ids = 0
        page = 0
        current_continuation = None

        # Resolve the effective timestamp cursor.
        # When since_ts is given, use it directly.
        # When only since_id is given (legacy), we must discover the timestamp
        # by finding the since_id message in the stream (old behaviour).
        effective_ts: Optional[str] = since_ts
        need_discover_ts = since_id is not None and since_ts is None
        # No cursor at all: the caller wants the whole timeline.
        full_fetch = since_ts is None and since_id is None

        try:
            while True:
                params: dict[str, Any] = {
                    "count": 200,
                    "order": "desc",
                    # Defaults to false so a background sync does NOT advance the
                    # server-side read pointer (which would zero the user's unread
                    # badge on the official mobile app); only the caller opting in
                    # (e.g. mark_group_read) advances it.
                    "clear_unread": "true" if clear_unread else "false",
                }
                if current_continuation:
                    params["continuation"] = current_continuation

                if max_id and page == 0 and not current_continuation:
                    params["max_id"] = max_id

                attempt = 1
                while True:
                    try:
                        data = await self.fetch_json(session, f"/groups/{group_id}/timeline", params)
                        break
                    except ApiError as e:
                        # Only failures that may pass on their own: a 5xx, or no answer
                        # (network error, timeout). A 429 and a refusal are final.
                        passing = (e.status_code is not None and e.status_code >= 500) or isinstance(
                            e.__cause__, (aiohttp.ClientError, asyncio.TimeoutError)
                        )
                        if not passing or attempt >= TIMELINE_PAGE_RETRIES:
                            raise
                        logger.warning(
                            "timeline_page_retry",
                            group_id=group_id,
                            attempt=attempt,
                            error_type=type(e.__cause__ or e).__name__,
                        )
                        await asyncio.sleep(TIMELINE_PAGE_RETRY_DELAY * attempt)
                        attempt += 1
                if not data:
                    # No data: a 404 (the only failure fetch_json answers with None)
                    # or an empty object.
                    # If we have already collected earlier (newer) pages and have NOT
                    # reached the cursor/end, returning that partial newest-only set
                    # would let the caller advance its timestamp cursor PAST the
                    # un-fetched older-but-still-new messages — silent data loss. Fail
                    # closed so the sync is retried and the cursor is left untouched.
                    if all_messages:
                        raise ApiError(
                            f"Timeline pagination for group {group_id} aborted before "
                            f"reaching the cursor after {len(all_messages)} message(s); "
                            "refusing to return a partial page that would skip a gap."
                        )
                    if full_fetch:
                        # Without a cursor, [] reads as "empty room": a caller checking
                        # the archive against it (room_archive_complete) would pass
                        # vacuously and never re-read the room. Fail closed instead.
                        logger.warning("Timeline first page failed", group_id=group_id, reason="no_data")
                        raise ApiError(f"Timeline fetch failed for group {group_id} on the first page")
                    break

                messages = data.get("messages", [])
                if not messages:
                    # An empty page mid-pagination (earlier/newer pages already
                    # collected) that STILL carries a continuation means the server
                    # claims more data exists but returned nothing — breaking here and
                    # returning the partial newest set would advance the cursor past the
                    # un-fetched gap. Fail closed, mirroring the None-page guard above.
                    # An empty page with no continuation is a legitimate end-of-timeline.
                    # On a full fetch even an empty FIRST page with a continuation
                    # fails closed: [] would read as an empty room.
                    if (all_messages or full_fetch) and data.get("continuation"):
                        raise ApiError(
                            f"Timeline pagination for group {group_id} returned an empty "
                            f"page with a continuation after {len(all_messages)} "
                            "message(s); refusing to skip a possible gap."
                        )
                    break

                known_before_page = len(all_messages)
                accepted: list[dict[str, Any]] = []
                for m in messages:
                    # Ids name archive files: keep only integer ids (security audit
                    # 2026-11-13); a mixed page also broke the sort below.
                    mid = as_int_id(m.get("id")) if isinstance(m, dict) else None
                    if mid is None:
                        refused_ids += 1
                        continue
                    if type(m["id"]) is not int:
                        m = {**m, "id": mid}
                    all_messages[mid] = m
                    accepted.append(m)

                    # Legacy path: discover timestamp of since_id message
                    if need_discover_ts and mid == since_id:
                        effective_ts = m.get("published_at")
                        need_discover_ts = False

                if not accepted:
                    # Nothing usable on the page: its oldest timestamp is unknown, so
                    # the cursor/gap checks below cannot run. Fail closed (a retry
                    # next sync) instead of returning [] that reads as an empty room.
                    raise ApiError(f"Timeline page for group {group_id} had no usable messages")

                # Rows are newest-first, so the last accepted row is the page's oldest.
                oldest_in_batch = accepted[-1].get("published_at")
                if progress_callback:
                    if asyncio.iscoroutinefunction(progress_callback):
                        await progress_callback(oldest_in_batch, len(all_messages))
                    else:
                        progress_callback(oldest_in_batch, len(all_messages))

                # Stop condition: oldest message in this batch is older than cursor. Not
                # on equality: the cursor is inclusive (see the filter below), and the
                # next page may hold more messages with the cursor's timestamp.
                if effective_ts:
                    oldest_timestamp = oldest_in_batch or ""
                    if oldest_timestamp and oldest_timestamp < effective_ts:
                        break

                current_continuation = data.get("continuation")
                oldest_timestamp = oldest_in_batch or ""
                before_cursor = bool(effective_ts and oldest_timestamp and oldest_timestamp > effective_ts)
                # Cursor not reached yet: a timestamp cursor still older than this page,
                # or a legacy since_id whose message has not been seen yet. A full fetch
                # has no cursor and must reach the start of the timeline, so it obeys
                # the same end-of-timeline rules as an unreached cursor.
                cursor_unreached = before_cursor or need_discover_ts or full_fetch
                repeated = bool(current_continuation) and current_continuation == params.get("continuation")
                if not current_continuation or repeated:
                    # The server offers no further page. That is the genuine START of the
                    # timeline only on a partial page (fewer than ``count``) — whether the
                    # server omits the token or echoes it — and only if the page is not a
                    # replay of messages already collected. A FULL page means more data
                    # should follow (the token was dropped), and a replay means the server
                    # ignored the token; breaking on either would let the caller advance
                    # its cursor past everything older, so fail closed while the cursor is
                    # unreached and retry next sync.
                    replayed = repeated and len(all_messages) == known_before_page
                    timeline_start = len(messages) < params["count"] and not replayed
                    probe_detail = ""
                    if cursor_unreached and not timeline_start and not replayed and not repeated:
                        # A FULL last page with no continuation is ambiguous: dropped
                        # token, or a history that is an exact multiple of the page
                        # size. Ask the server for the room's first message; if we
                        # already hold it as our OLDEST message, nothing older exists
                        # (KNOWN_BUGS #1). Ids grow over time, so the room's first
                        # message must be the smallest id collected; merely holding it
                        # would also accept a server that ignores ``order=asc`` and
                        # answers with the newest message.
                        first_id = await self._timeline_first_id(session, group_id)
                        oldest_id = min(all_messages) if all_messages else None
                        timeline_start = first_id is not None and oldest_id is not None and first_id == oldest_id
                        if not timeline_start:
                            probe_first_id, oldest_collected_id = _int_or_none(first_id), _int_or_none(oldest_id)
                            logger.warning(
                                "Timeline start probe rejected",
                                group_id=group_id,
                                probe_first_id=probe_first_id,
                                oldest_collected_id=oldest_collected_id,
                            )
                            probe_detail = (
                                f" (order=asc probe: probe_first_id={probe_first_id}, "
                                f"oldest_collected_id={oldest_collected_id})"
                            )
                    if cursor_unreached and not timeline_start:
                        where = (
                            "before the start of the timeline (full fetch)"
                            if full_fetch
                            else f"while the cursor (since_ts={effective_ts}, since_id={since_id}) is still unreached"
                        )
                        raise ApiError(
                            f"Timeline pagination for group {group_id} ended (missing or "
                            f"repeated continuation) on a full or replayed page {where}"
                            f"{probe_detail}; refusing to skip a possible gap."
                        )
                    if before_cursor:
                        # Routine, not a gap: e.g. a caller's overlap window subtracted
                        # from a cursor pinned at the room's oldest message. Nothing older
                        # exists, so raising would fail every sync and freeze the room.
                        logger.warning(
                            "Timeline starts after cursor",
                            group_id=group_id,
                            oldest=oldest_timestamp,
                            cursor=effective_ts,
                        )
                    elif repeated and not timeline_start:
                        logger.warning(
                            "Timeline pagination stuck without a cursor; returning collected pages",
                            group_id=group_id,
                            collected=len(all_messages),
                        )
                    break

                page += 1
                await asyncio.sleep(page_delay)
        finally:
            # Logged on every exit (return or raise), code and count only.
            if refused_ids:
                logger.warning("Timeline ids refused", group_id=group_id, count=refused_ids)

        # Filter: keep only messages newer than the cursor
        if effective_ts:
            all_messages = {k: v for k, v in all_messages.items() if (v.get("published_at") or "") >= effective_ts}
        elif since_id:
            # Pure legacy fallback (no timestamp available at all)
            all_messages = {k: v for k, v in all_messages.items() if k > since_id}

        return sorted(all_messages.values(), key=lambda x: x["id"])

    _MEDIA_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
    _MAX_MEDIA_REDIRECTS = 3

    async def _get_media(
        self, session: aiohttp.ClientSession, url: str, part: Path
    ) -> Union[tuple[int, int, Optional[str], Optional[str]], str]:
        """GET ``url`` into ``part``, following up to ``_MAX_MEDIA_REDIRECTS`` redirects by hand.

        Each redirect target must pass :func:`pysaka.net_policy.media_url_refusal`
        (``http://`` is upgraded). The body of a 200 is streamed to ``part`` and
        fsynced; any other status writes nothing. Returns ``(status, size,
        content_length, content_encoding)`` of the final response (``size`` is the
        number of bytes written), or a refusal code: ``redirect_<code>``,
        ``redirect_without_location`` or ``redirect_limit``. Network, timeout and
        file errors propagate and may leave ``part`` behind.
        """
        current = url
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=MEDIA_CONNECT_TIMEOUT, sock_read=MEDIA_READ_TIMEOUT)
        for _ in range(self._MAX_MEDIA_REDIRECTS + 1):
            async with session.get(current, allow_redirects=False, timeout=timeout) as resp:
                if resp.status in self._MEDIA_REDIRECT_STATUSES:
                    location = resp.headers.get("Location")
                    if not location:
                        return "redirect_without_location"
                    target = urljoin(current, location)
                    refusal = media_url_refusal(target)
                    if refusal is not None:
                        return f"redirect_{refusal}"
                    current = secure_media_url(target)
                    continue
                if resp.status != 200:
                    return resp.status, 0, None, None
                size = 0
                async with aiofiles.open(part, "wb") as f:
                    async for chunk in resp.content.iter_chunked(MEDIA_CHUNK_BYTES):
                        await f.write(chunk)
                        size += len(chunk)
                    # On disk before the rename, so a power cut cannot leave a short file.
                    await f.flush()
                    await asyncio.to_thread(fsync_if_supported, f.fileno())
                return (
                    200,
                    size,
                    resp.headers.get("Content-Length"),
                    resp.headers.get("Content-Encoding"),
                )
        return "redirect_limit"

    async def download_file(
        self,
        session: aiohttp.ClientSession,
        url: str,
        filepath: Path,
        timestamp: Optional[str] = None,
        *,
        retries: int = 3,
    ) -> bool:
        """
        Download a file to disk safely: stream it to a ``*.part`` temp, fsync, then
        atomically rename. A request fails after ``MEDIA_CONNECT_TIMEOUT`` seconds
        without a connection or ``MEDIA_READ_TIMEOUT`` seconds without a byte; there
        is no total time limit. Calls that run at the same time for one ``filepath``
        each write a temp file of their own. Validates the body is non-empty and
        (when the server sends ``Content-Length`` and no ``Content-Encoding``)
        matches the declared size.
        The length check is skipped when the response carries a
        ``Content-Encoding`` header (e.g. gzip/deflate/br), since aiohttp
        transparently decompresses the body while ``Content-Length`` still
        reflects the compressed wire size. Retries transient failures
        with a short backoff. A call that fails or is cancelled leaves no file of
        its own behind. A ``*.part`` left by a killed process is never taken for a
        finished file: ``<name>.part`` is overwritten by the next download, a
        ``<name>.<hex>.part`` stays. A prior 0-byte stub is treated as missing and
        re-downloaded.

        Refuses a URL that :func:`pysaka.net_policy.media_url_refusal` rejects
        (``Download refused`` with the ``reason``; no request is sent) and fetches
        ``http://`` URLs as ``https://``. Redirects are followed by hand, at most
        ``_MAX_MEDIA_REDIRECTS``, each target checked the same way; a refused
        redirect returns False at once, without retries.

        Args:
            session: Active aiohttp ClientSession.
            url: The download URL.
            filepath: Destination Path object.
            timestamp: Optional ISO timestamp (reserved; unused).
            retries: Max attempts before giving up.

        Returns:
            True if a non-empty file exists at ``filepath`` afterward, else False.
            False, without a request, also when the folder of ``filepath`` cannot
            be created (``Download folder not created``).
            When the last answer said the file does not exist (404, 410) or the
            URL was refused, :meth:`take_unavailable_reason` tells which; it
            tells a last answer of 403 only when asked for it.

        Raises:
            StorageFullError: the drive is full. No further attempt is made and
                the ``*.part`` file is removed.
        """
        self._unavailable_media.pop(filepath, None)
        if not url:
            return True
        # A zero-byte stub from a past truncated write is NOT complete.
        if media_file_is_present(filepath):
            return True

        refusal = media_url_refusal(url)
        if refusal is not None:
            logger.warning("Download refused", reason=refusal)
            self._unavailable_media[filepath] = refusal
            return False
        url = secure_media_url(url)

        try:
            with disk_full_raises("download"):
                filepath.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            # E.g. a file where the folder belongs: this download fails, the others of a queue go on.
            logger.error("Download folder not created", error_type=type(e).__name__)
            return False
        last_err: Optional[str] = None
        last_err_is_type = False  # last_err is an exception type name, not a reason
        safe_url = _redact_url(url)

        attempt = 0
        tmp = _claim_part(filepath)
        try:
            for attempt in range(retries):
                try:
                    result = await self._get_media(session, url, tmp)
                    if isinstance(result, str):
                        # A refused redirect is a decision, not a transient error.
                        logger.warning("Download refused", reason=result)
                        self._unavailable_media[filepath] = result
                        return False
                    status, size, declared, encoding = result
                    if status != 200:
                        last_err, last_err_is_type = f"status {status}", False
                        logger.warning("Download failed", status=status, url=safe_url)
                    elif not size:
                        last_err, last_err_is_type = "empty body", False
                    elif encoding is None and declared is not None and declared.isdigit() and int(declared) != size:
                        last_err, last_err_is_type = f"size mismatch got={size} declared={declared}", False
                    else:
                        os.replace(tmp, filepath)
                        return True
                except Exception as e:  # noqa: BLE001 - transient network errors are retried
                    if is_disk_full(e):  # another attempt cannot succeed
                        raise_if_disk_full(e, "download")
                    # str(e) can embed the signed URL, so only the exception type is kept.
                    last_err, last_err_is_type = type(e).__name__, True
                    logger.warning(
                        "Download error (will retry)", url=safe_url, error_type=last_err, attempt=attempt + 1
                    )

                if attempt < retries - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
        except asyncio.CancelledError:
            logger.info("Download cancelled", attempt=attempt + 1)
            raise
        finally:
            _release_part(tmp)

        # error_type only ever holds an exception type; other failures are a reason.
        detail = {"error_type": last_err} if last_err_is_type else {"reason": last_err}
        logger.error("Download ultimately failed", url=safe_url, **detail)
        if last_err in ("status 403", "status 404", "status 410"):
            self._unavailable_media[filepath] = last_err.replace("status ", "http_")
        return False

    def take_unavailable_reason(self, filepath: Path, *, include_conditional: bool = False) -> Optional[str]:
        """Why the last :meth:`download_file` to ``filepath`` can never succeed, else None.

        ``http_404`` or ``http_410``, or the ``reason`` code of ``Download refused``.
        None after a success and after a failure that may pass (network error, 5xx,
        403, a truncated body). The answer is forgotten once taken.

        With ``include_conditional=True`` a download whose last answer was 403 gives
        ``http_403``. That reason is conditional: a 403 alone does not tell a file
        that is gone from a refusal that would meet every file, so it stands for
        "unavailable" only when another file was fetched in the same run (see
        :meth:`SyncManager.settle_media_run`).
        """
        reason = self._unavailable_media.pop(filepath, None)
        if reason == "http_403" and not include_conditional:
            return None
        return reason

    async def download_message_media(
        self, session: aiohttp.ClientSession, message: dict[str, Any], output_dir: Path
    ) -> Optional[Path]:
        """
        Download media associated with a message to the specified directory.

        Args:
            session: Active aiohttp session.
            message: Message dictionary from API.
            output_dir: Root directory for the member.

        Returns:
            Path to the downloaded file, or None if no media/download failed.

        Raises:
            StorageFullError: the drive is full (see :meth:`download_file`).
        """
        raw_type = message.get("type")
        msg_type = "text"
        if raw_type in ["image", "picture"]:
            msg_type = "picture"
        elif raw_type in ["video", "movie"]:
            msg_type = "video"
        elif raw_type == "voice":
            msg_type = "voice"

        media_url = message.get("file") or message.get("thumbnail")
        if not media_url or msg_type == "text":
            return None

        try:
            # PY-SEC-01: message["id"] is server-controlled and flows straight
            # into an on-disk filename. Coerce it to an int so a tampered/
            # malicious id (e.g. "../../evil") cannot escape target_dir via path
            # traversal; a non-integer id means we can't safely name the file.
            try:
                message_id = int(message["id"])
            except (KeyError, TypeError, ValueError):
                logger.warning("Skipping media with non-integer message id", message_id=message.get("id"))
                return None

            ext = get_media_extension(media_url, raw_type)
            target_dir = output_dir / msg_type
            target_dir.mkdir(parents=True, exist_ok=True)

            filename = f"{message_id}.{ext}"
            filepath = target_dir / filename

            if await self.download_file(session, media_url, filepath):
                return filepath
        except StorageFullError:
            raise
        except Exception as e:
            raise_if_disk_full(e, "download")
            logger.error("Message media download error", error_type=type(e).__name__)

        return None

    async def get_profile(self, session: aiohttp.ClientSession) -> Optional[dict[str, Any]]:
        """
        Fetch the current user's profile.

        Args:
            session: Active aiohttp ClientSession.

        Returns:
            Dict containing profile info (nickname, etc.), or None when the
            server answered 404 (see ``fetch_json``).

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning None.
            ApiError: On a refused request, a server error (5xx) or a network error.
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        return await self.fetch_json(session, "/profile")

    async def get_news(self, session: aiohttp.ClientSession, count: int = 20) -> list[dict[str, Any]]:
        """
        Fetch official news (announcements).

        Args:
            session: Active aiohttp ClientSession.
            count: Number of items to fetch (default 20).

        Returns:
            List of news items.

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning ``[]``.
            ApiError: On a refused request, a server error (5xx) or a network error.
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        params = {"platform": "web", "count": count}
        data = await self.fetch_json(session, "/announcements", params)
        if data and "announcements" in data:
            return data["announcements"]
        return []

    async def get_tags(self, session: aiohttp.ClientSession) -> list[dict[str, Any]]:
        """
        Fetch available tags.

        Args:
            session: Active aiohttp ClientSession.

        Returns:
            List of tags.

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning ``[]``.
            ApiError: On a refused request, a server error (5xx) or a network error.
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        data = await self.fetch_json(session, "/tags")
        if data and "tags" in data:
            return data["tags"]
        return []

    async def get_fc_contents(self, session: aiohttp.ClientSession, organization_id: int = 1) -> list[dict[str, Any]]:
        """
        Fetch Fan Club contents.

        Args:
            session: Active aiohttp ClientSession.
            organization_id: Organization ID (default 1).

        Returns:
            List of FC content items.

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning ``[]``.
            ApiError: On a refused request, a server error (5xx) or a network error.
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        data = await self.fetch_json(session, "/fc-contents", {"organization_id": organization_id})
        if data and "contents" in data:
            return data["contents"]
        return []

    async def get_organizations(self, session: aiohttp.ClientSession) -> list[dict[str, Any]]:
        """
        Fetch available organizations.

        Args:
            session: Active aiohttp ClientSession.

        Returns:
            List of organizations.

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning ``[]``.
            ApiError: On a refused request, a server error (5xx) or a network error.
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        data = await self.fetch_json(session, "/organizations")
        if data and "organizations" in data:
            return data["organizations"]
        return []

    async def get_products(
        self, session: aiohttp.ClientSession, product_type: Optional[str] = None
    ) -> list[dict[str, Any]]:
        """
        Fetch products (subscriptions etc).

        Args:
            session: Active aiohttp ClientSession.
            product_type: Optional filter (e.g. 'subscription', 'fc_subscription').

        Returns:
            List of products.

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning ``[]``.
            ApiError: On a refused request, a server error (5xx) or a network error.
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        params = {}
        if product_type:
            params["type"] = product_type
        data = await self.fetch_json(session, "/products", params)
        if data and "products" in data:
            return data["products"]
        return []

    # -------------------------------------------------------------------------
    # Additional API methods (official-app feature parity)
    # -------------------------------------------------------------------------

    async def post_json(
        self, session: aiohttp.ClientSession, endpoint: str, data: Optional[dict[str, Any]] = None
    ) -> Optional[dict[str, Any]]:
        """
        Helper method to perform JSON POST requests.

        Args:
            session: Active aiohttp ClientSession.
            endpoint: API endpoint path (e.g. "/messages/123/favorite").
            data: Request body as dict (can be None for empty body).

        Returns:
            The JSON body of a 200 or 201, ``{}`` for a 204 (done, no body), or None
            when the server answered 404.

        Raises:
            ApiError, RateLimitedError, SessionExpiredError, RefreshFailedError: every
                other failure, exactly as in :meth:`fetch_json`.
        """
        logger.debug("API POST request", endpoint=endpoint, data_keys=list(data.keys()) if data else None)
        return await self._request(session, "post", endpoint, success=(200, 201, 204), json=data)

    async def delete_json(self, session: aiohttp.ClientSession, endpoint: str) -> bool:
        """
        Helper method to perform DELETE requests.

        Args:
            session: Active aiohttp ClientSession.
            endpoint: API endpoint path.

        Returns:
            True on success (200 or 204), False when the server answered 404.

        Raises:
            ApiError, RateLimitedError, SessionExpiredError, RefreshFailedError: every
                other failure, exactly as in :meth:`fetch_json`.
        """
        logger.debug("API DELETE request", endpoint=endpoint)
        done = await self._request(session, "delete", endpoint, success=(200, 204), read_body=False)
        return done is not None

    async def get_letters(
        self, session: aiohttp.ClientSession, group_id: int, updated_from: Optional[str] = None, count: int = 200
    ) -> list[dict[str, Any]]:
        """
        Fetch user's sent letters/cards to a member.

        Args:
            session: Active aiohttp ClientSession.
            group_id: The ID of the group/member.
            updated_from: ISO timestamp to fetch letters updated after.
            count: Number of letters to fetch (default 200).

        Returns:
            List of letter objects.

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning ``[]``.
            ApiError: On a refused request, a server error (5xx) or a network error.
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        params: dict[str, Any] = {"count": count}
        if updated_from:
            params["updated_from"] = updated_from

        data = await self.fetch_json(session, f"/groups/{group_id}/letters", params)
        if data and "letters" in data:
            return data["letters"]
        return []

    @overload
    async def get_past_messages(
        self, session: aiohttp.ClientSession, group_id: int, *, strict: Literal[False] = ...
    ) -> list[dict[str, Any]]: ...

    @overload
    async def get_past_messages(
        self, session: aiohttp.ClientSession, group_id: int, *, strict: Literal[True]
    ) -> Optional[list[dict[str, Any]]]: ...

    @overload
    async def get_past_messages(
        self, session: aiohttp.ClientSession, group_id: int, *, strict: bool
    ) -> Optional[list[dict[str, Any]]]: ...

    async def get_past_messages(
        self, session: aiohttp.ClientSession, group_id: int, *, strict: bool = False
    ) -> Optional[list[dict[str, Any]]]:
        """
        Fetch historical messages (before user's subscription start date).

        Returns the roughly 1–1.5 days of messages immediately before the
        account's first subscription to the room. The server keeps returning
        them after the subscription lapses or is renewed. Does NOT mark messages
        as read.

        Args:
            session: Active aiohttp ClientSession.
            group_id: The ID of the group/member.
            strict: If True, return None when the server answered 404 or the response
                has no ``messages`` list (missing or not a list), so callers can
                tell a failure apart from a room with no earlier messages.

        Returns:
            List of historical message objects (possibly empty); None only when
            ``strict`` is True and the server answered 404 or returned no
            ``messages`` list.

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning ``[]`` (or None with ``strict``).
            ApiError: On a refused request, a server error (5xx) or a network error.
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        data = await self.fetch_json(session, f"/groups/{group_id}/past_messages")
        if strict:
            messages = data.get("messages") if isinstance(data, dict) else None
            return messages if isinstance(messages, list) else None
        if data and "messages" in data:
            return data["messages"]
        return []

    async def mark_group_read(self, session: aiohttp.ClientSession, group_id: int) -> bool:
        """Clear the account's unread count for a group on the server.

        Sends a minimal timeline fetch with ``clear_unread=true`` — the same
        signal the official app sends when you open a room. Call this only when
        the user opens a conversation and has opted in to syncing read status to
        their phone. A background sync must NOT call this (use ``get_messages``,
        which defaults to ``clear_unread=false``).

        Args:
            session: Active aiohttp ClientSession.
            group_id: The ID of the group/member room to mark read.

        Returns:
            True if the request succeeded; False when the server answered 404
            (see ``fetch_json``).

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning False.
            ApiError: On a refused request, a server error (5xx) or a network error.
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        params: dict[str, Any] = {"count": 1, "order": "desc", "clear_unread": "true"}
        data = await self.fetch_json(session, f"/groups/{group_id}/timeline", params)
        return data is not None

    async def get_subscription_streak(self, session: aiohttp.ClientSession, group_id: int) -> Optional[dict[str, Any]]:
        """
        Fetch consecutive subscription days for a member.

        Args:
            session: Active aiohttp ClientSession.
            group_id: The ID of the group/member.

        Returns:
            Dict with streak information, or None when the server
            answered 404 (see ``fetch_json``).

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning None.
            ApiError: On a refused request, a server error (5xx) or a network error.
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        return await self.fetch_json(session, f"/groups/{group_id}/consecutive-subscription-day")

    async def get_member(self, session: aiohttp.ClientSession, member_id: int) -> Optional[dict[str, Any]]:
        """
        Fetch one member's public profile (``GET /members/{id}``).

        Works for members who are no longer in any room's member list (e.g. a
        graduated member who once posted in an official room).

        Args:
            session: Active aiohttp ClientSession.
            member_id: The member's id.

        Returns:
            The member dict (``id``, ``name``, ``thumbnail``, ``phone_image``, ...),
            or None when the server does not show this member (a 4xx other than
            401 and 429) or answered 200 with a body that is ``null``, cannot be
            parsed or is not a JSON object.

        Raises:
            ApiError: On a server error (5xx) or any other status, a network error, a
                timeout or a lasting 401.
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``).
            SessionExpiredError: If the session is invalidated during the request.
            RefreshFailedError: If a 401 triggers a token refresh and it fails.
        """
        try:
            data = await self.fetch_json(session, f"/members/{member_id}")
        except ApiError as e:
            # One profile that is not shown, or whose 200 answer cannot be read, must
            # not end the room it is looked up for.
            refused = e.status_code is not None and 400 <= e.status_code < 500
            if e.status_code != 200 and (not refused or e.status_code in (401, 429)):
                raise
            return None  # logged by _request
        if data is not None and not isinstance(data, dict):
            logger.warning(
                "Member lookup returned a non-object body", member_id=member_id, found_type=type(data).__name__
            )
        return data if isinstance(data, dict) else None

    async def get_account(self, session: aiohttp.ClientSession) -> Optional[dict[str, Any]]:
        """
        Fetch user account information.

        Args:
            session: Active aiohttp ClientSession.

        Returns:
            Account info dict, or None when the server
            answered 404 (see ``fetch_json``).

        Raises:
            RateLimitedError: On HTTP 429 (a subclass of ``ApiError``), instead of
                returning None.
            ApiError: On a refused request, a server error (5xx) or a network error.
            SessionExpiredError, RefreshFailedError: auth failures (from ``fetch_json``).
        """
        return await self.fetch_json(session, "/account")

    async def add_favorite(self, session: aiohttp.ClientSession, message_id: int) -> bool:
        """
        Add a message to favorites (server-side).

        Args:
            session: Active aiohttp ClientSession.
            message_id: The ID of the message to favorite.

        Returns:
            True if successful, False when the server does not know the message (404).

        Raises:
            ApiError, RateLimitedError, SessionExpiredError, RefreshFailedError: every
                other failure (see :meth:`fetch_json`).
        """
        result = await self.post_json(session, f"/messages/{message_id}/favorite", data=None)
        # API returns {} on success
        return result is not None

    async def remove_favorite(self, session: aiohttp.ClientSession, message_id: int) -> bool:
        """
        Remove a message from favorites (server-side).

        Args:
            session: Active aiohttp ClientSession.
            message_id: The ID of the message to unfavorite.

        Returns:
            True if successful, False when the server does not know the message (404).

        Raises:
            ApiError, RateLimitedError, SessionExpiredError, RefreshFailedError: every
                other failure (see :meth:`fetch_json`).
        """
        return await self.delete_json(session, f"/messages/{message_id}/favorite")
