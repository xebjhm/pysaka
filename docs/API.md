# pysaka API Reference

## Authentication

### `BrowserAuth`
Handles interactive login via Playwright.

#### `login(group: Union[Group, str], headless: bool = False, user_data_dir: str = None, channel: str = None, *, on_failure: Callable[[str], None] = None) -> Optional[LoginCredentials]`
- **group**: The target group (e.g., `Group.NOGIZAKA46` or `"nogizaka46"`).
- **headless**: Run browser in background (default `False`). Interactive login
  needs a visible window — a fresh cookie-less headless context has no way to
  complete OAuth and times out. Use headless only for `refresh_token_headless`
  with an existing persistent profile.
- **user_data_dir**: Path to persist the browser profile. Required to keep a
  reusable session for `refresh_token_headless`; a fresh non-persistent context
  is launched when omitted.
- **channel**: System browser channel (e.g., `'msedge'`, `'chrome'`).
- **on_failure**: Keyword-only. Called once, before `None` is returned, with the
  first of these that applies:
  - `"offline"`: loading the sign-in page failed while it was still open, and no
    token arrived;
  - `"closed"`: the page or browser was closed, also while the sign-in page was
    still loading;
  - `"timeout"`: the wait for the sign-in ran out (300 s, or 45 s when `headless`);
  - `"error"`: anything else.

  It is not called on success, or when `login` raises (for example because the
  browser could not be launched). A failed page load does not end the wait, so
  `"offline"` arrives only after the window is closed or the wait runs out. An
  exception raised by the callback is logged and ignored.
- **Returns**: A `LoginCredentials` dict with `access_token`, `refresh_token`
  (`None` for web-only logins that never returned one), `cookies`, `app_id`,
  `user_agent`; or `None` if login failed.

#### `refresh_token_headless(group: Group, auth_dir: Union[str, Path], auto_install: bool = True, channel: str = None) -> Optional[LoginCredentials]`
Silently refresh an access token via a headless persistent context (no user
interaction). Reuses the browser session stored in `auth_dir`.
- **auth_dir**: Path to the persistent browser context directory (must already
  exist with a logged-in session).
- **auto_install**: If `True`, download Playwright's bundled Chromium when it is
  missing. Ignored when a system `channel` is in effect. The download is stopped
  after 15 minutes and not resumed; on a slow line, run
  `playwright install chromium` yourself first (with `PLAYWRIGHT_BROWSERS_PATH=0`,
  unless you set that variable to another value for your program).
- **channel**: System browser channel to drive (e.g. `'chrome'`, `'msedge'`);
  may also be supplied via the `PYSAKA_BROWSER_CHANNEL` environment variable.
  When set, the refresh reuses the user's installed browser and never downloads
  Chromium at runtime (that download pops a console window in a packaged GUI
  app). Tries the requested channel, then Edge, then fails closed.
- **Returns**: A `LoginCredentials` dict (with `refresh_token` set to `None`), or
  `None` if the refresh failed/timed out, including when the Chromium download failed.

## Client

### `Client`
Main API client supporting all Sakamichi groups.

**Event loops.** A `Client` may be reused one after another across event loops (for example
successive `asyncio.run` calls): its internal locks (token refresh, timeline pacing) are rebuilt
for each loop. It must not be used from several event loops running at the same time (for
example in different threads).

**Errors of the GET methods.** Every method built on `fetch_json` (`get_groups`, `get_members`,
`get_messages`, `get_profile`, `get_news`, `get_tags`, `get_fc_contents`, `get_organizations`,
`get_products`, `get_member`, `get_account`, `get_letters`, `get_past_messages`,
`get_subscription_streak`, `mark_group_read`) raises `RateLimitedError` (a subclass of `ApiError`)
on HTTP 429 and `ApiError` on every other failure: a refused request (403, any 4xx other than 404,
a 401 that stays after a successful token refresh), a server error (5xx), a network error, a timeout,
or an answer that cannot be read. `status_code` holds the HTTP status of the answer (200 for a success
answer whose body is `null` or cannot be parsed). It is `None` when there was no answer (a network error
or a timeout, kept as `__cause__`) and when the SDK itself rejects an answer (`get_groups`, and the
pagination checks of `get_messages`). An answer that cannot be parsed is not kept as `__cause__`: the
parse error holds the body or the request headers. `SessionExpiredError` means the sign-in is lost;
`RefreshFailedError` means that no refresh path worked, which can also happen offline (see its section).
Of the failures, only HTTP 404 ("nothing there") gives the empty value (`None`, `[]` or `False`), with
two exceptions: `get_groups` raises then too, and `get_member` also returns `None` for a refused lookup
and for a 200 it cannot read. An answer without entries gives the empty value too, and so does an answer
without the expected list for the methods that read a named list (`get_news`, `get_tags`, `get_fc_contents`, `get_organizations`, `get_products`, `get_letters`, `get_past_messages`),
so `[]` does not prove a 404.
`post_json`, `delete_json`, `add_favorite` and `remove_favorite` follow the same rules.

#### `__init__(group: Union[Group, str] = Group.HINATAZAKA46, access_token: str = None, refresh_token: str = None, cookies: dict = None, app_id: str = None, user_agent: str = None, auth_dir: Union[str, Path] = None, use_token_storage: bool = False, timeline_min_interval: float = 0.0)`
- **group**: Target group, enum or string (default `Group.HINATAZAKA46`).
- **access_token** / **refresh_token** / **cookies**: Credentials from
  `BrowserAuth.login`. `cookies` are required for the web-session refresh path.
- **app_id**: `X-Talk-App-ID` header value (defaults to the group config).
- **user_agent**: `User-Agent` header value (defaults to a browser User-Agent).
- **auth_dir**: Persistent browser-profile directory used by the Plan-C headless
  refresh (`refresh_token_headless`) when cookie/refresh-token refresh fails.
- **use_token_storage**: If `True`, attempts to auto-load credentials from the
  system keyring (or opt-in file fallback).
- **timeline_min_interval**: Minimum seconds between the starts of two
  `/groups/{id}/timeline` requests made through this client (default `0.0` = off).
  Also available as the settable attribute `Client.timeline_min_interval`; see
  "Timeline pacing" below.
- **Raises**: `ValueError` if an invalid group string is provided, or
  `timeline_min_interval` is negative, NaN or infinite.

#### Timeline pacing: `Client.timeline_min_interval: float`
Only `/groups/{id}/timeline` has returned HTTP 429 so far: it was observed to return 429 after
about 170 timeline requests in 5 minutes, during a one-time history scan. While the attribute is
above `0`, every HTTP request to a group's timeline made through this client waits so that
consecutive request **starts** are at least that many seconds apart (spacing at the client,
not on the wire). That covers every
`get_messages` page, its `order=asc` probe, `mark_group_read`, and the retry after a 401 inside
`fetch_json`. Other endpoints (`/groups/{id}/letters`, `/members/{id}`, ...) and CDN downloads
are never paced.
- The default `0.0` never sleeps. The value can be changed at any time (for example, set `3.0`
  before a history scan and back to `0.0` in a `finally`); a negative, NaN or infinite value
  raises `ValueError`.
- Safe under concurrent callers: waits are serialised per client, so tasks that share a client
  also share the spacing. Each client (one per service) paces independently.
- `get_messages(page_delay=)` is unchanged and adds to the pacing; pass `page_delay=0` when
  the interval is enabled so the pause is not doubled.
- Logging: `Timeline pacing set` (debug, `interval`) whenever the value changes, and one
  `Timeline pacing summary` (info, `requests`, `waited_seconds`) when pacing is switched
  back to `0.0` after at least one paced request.

**Fail-fast after a timeline 429.** Independently of `timeline_min_interval` (also at `0.0`),
once any `/groups/{id}/timeline` request through a client returns HTTP 429, that client raises
`RateLimitedError` immediately for every further timeline request, **without sending it**, until
the cooldown has passed. The cooldown is the response's `Retry-After` when it is a finite number
>= 0, capped at `TIMELINE_429_MAX_COOLDOWN` (`900.0` seconds), else `TIMELINE_429_COOLDOWN`
(`150.0` seconds); both constants live in `pysaka.client`. A later 429 can extend a running
cooldown but never shortens it, and a `Retry-After` of `0` blocks nothing. The block covers requests
already waiting in the pacing gate (they raise at once, and again after a wait if the 429 lands
while they sleep), `get_messages` pages, the `order=asc` probe, `mark_group_read` and the 401
retry. The `retry_after` of the raised error is the remaining cooldown in seconds. Other endpoints
(`/groups/{id}/letters`, `/members/{id}`, ...) are unaffected, the block ends by itself, and it is
per client (one per service). The read-only property `Client.timeline_blocked_remaining` gives
the seconds left (`None` when not blocked). Logging: `Timeline requests blocked` (warning,
`cooldown`) once when blocking starts, and a debug `Timeline request short-circuited` line
(`endpoint`, `retry_after`, `short_circuited` count) per refused request.

#### `get_groups(session: aiohttp.ClientSession, include_inactive: bool = False) -> List[dict]`
- **session**: Active aiohttp session.
- **include_inactive**: If True, returns `expired` and `suspended` subscriptions too.
- **Returns**: List of group objects. `[]` always means that the account has no matching group.
- **Raises**: `ApiError` on every failure, including a 404 and an answer that is not a list;
  `RateLimitedError` on HTTP 429; see "Errors of the GET methods".

#### `get_members(session, group_id: int) -> List[dict]`
- **group_id**: Target group ID.
- **Returns**: List of member objects (`[]` also on HTTP 404).
- **Raises**: `RateLimitedError` on HTTP 429 (not an empty list); see "Errors of the GET methods".

#### `get_messages(session, group_id: int, since_id: int = None, since_ts: str = None, max_id: int = None, progress_callback = None, clear_unread: bool = False, page_delay: float = 0.5) -> List[dict]`
- **group_id**: Target group ID.
- **since_ts**: (Primary cursor, since 0.3.0) ISO timestamp — fetch messages
  published after this time. Prefer this for incremental sync.
- **since_id**: (Deprecated) Message ID cursor. Ignored when `since_ts` is set;
  when only `since_id` is given, the timestamp is discovered via a slower
  fallback scan.
- **max_id**: Accepted for compatibility; ignored by the API.
- **progress_callback**: Async or sync function `(date_str, count)` called during pagination.
- **clear_unread**: If `True`, the server clears the account's unread badge for
  this group (the official app's chat-open signal). Defaults to `False` so a
  background sync does **not** zero the user's unread count on the official
  mobile app.
- **page_delay**: Seconds to wait between page requests (default `0.5`). To stay under the
  API rate limit during long full-history fetches, set `Client.timeline_min_interval` instead
  (and pass `page_delay=0` so the pause is not doubled).
- **Returns**: List of message objects (sorted by ID ascending). Rows whose
  `id` is not an integer (or the ASCII digits of one, e.g. `"12"`) are dropped
  and counted in one `Timeline ids refused` warning (`group_id`, `count`) logged on every exit, including when a later page fails;
  every returned row's `id` is an `int`. The page's oldest timestamp (the
  `progress_callback` date and the cursor stop) is read from its last kept row.
  Messages published at the cursor's own timestamp are included: paging goes on past a page whose
  oldest message has exactly that timestamp, if the page carries a continuation.
  A partial last
  page (no continuation, or one echoing its continuation) is the start of the
  timeline, on a full fetch (neither `since_ts` nor `since_id`) as before the
  cursor. A full last page without a continuation is accepted as the start of
  the timeline when the room's first message (an `order=asc` probe) has the
  smallest id among the collected messages; merely being collected is not
  enough.
- **Retries**: A page request that fails with a network error, a timeout or a 5xx is sent again,
  up to `pysaka.config.TIMELINE_PAGE_RETRIES` (`3`) tries in total, after
  `pysaka.config.TIMELINE_PAGE_RETRY_DELAY` (`2.0`) seconds times the number of the failed try
  (2 s, then 4 s). Each retry logs one `timeline_page_retry` warning (`group_id`, `attempt`,
  `error_type`). This includes such a failure of the token refresh a 401 triggered. Nothing else
  is retried: not HTTP 429, not a refused request, a 404 or an unreadable answer, not
  `SessionExpiredError` or `RefreshFailedError`, and not the `order=asc` probe.
- **Raises**: `ApiError` if a page request fails (for the failures above, on its last try; with or
  without a cursor; see "Errors of the GET methods"), or if pagination stops in a way that could hide unfetched
  messages: a page answered with 404 or an empty page carrying a continuation after
  earlier pages were collected; on a full fetch, a first page answered with 404 or an empty
  first page carrying a continuation (with a cursor, both return `[]`); or, on a
  full fetch or while the cursor is still unreached, a full page with a repeated
  continuation (always), a full page with a missing continuation (unless the
  `order=asc` probe confirms the timeline start), or a page that replays
  already-collected messages; or a page that has rows but none with an integer
  `id` (nothing usable, so the room is never read as empty). On HTTP 429 it
  raises `RateLimitedError` instead of returning an empty list. A first page answered
  with 404 is asked for once and starts no token refresh; a page answered with 401 is
  still asked for again after a refresh, so `SessionExpiredError` and `RefreshFailedError`
  can come from any page request.

#### `download_file(session, url: str, filepath: Path, timestamp: str = None, *, retries: int = 3) -> bool`
- **url**: Signed media URL. Failure logs carry only its scheme, host, port and path (never the
  query string or `user:password@`).
- **filepath**: Local destination path.
- **timestamp**: (Optional) Reserved, not used.
- **retries**: Most attempts for one file before giving up.
- **Returns**: `True` if success/exists. `False`, without a request, also when the folder of `filepath`
  cannot be created, e.g. a file is in its place (`Download folder not created`).
- **Writing**: the body is streamed to `<filepath>.part`, fsynced and then renamed to `filepath`. While another
  download of the same process is writing that temp file, `<filepath>.<8 hex digits>.part` is used instead. A failed
  or cancelled download removes its own temp file. A `.part` left by a killed process is never treated as
  downloaded: `<filepath>.part` is overwritten by the next download, one with hex digits stays on disk. On a file
  system without `fsync` support (`EINVAL`, `ENOTSUP`) the sync is skipped and `fsync_unsupported` is logged.
- **One process per output folder**: the temp-file bookkeeping is per process, so two processes that download
  into the same folder can damage a file.
- **Timeouts**: each request fails after 30 s without a connection or 60 s without a byte
  (`MEDIA_CONNECT_TIMEOUT`, `MEDIA_READ_TIMEOUT` in `pysaka.config`), and is then retried. There is no total
  limit, and the session's own timeout does not apply.
- **Reason**: `take_unavailable_reason(filepath, *, include_conditional: bool = False) -> Optional[str]`
  tells, once, why the last download to `filepath` can never succeed: `http_404`, `http_410` or the
  `reason` of a refusal (below). `None` after a success and after a failure that may pass (403, 5xx, a
  network error, a truncated body). With `include_conditional=True` a download whose last answer was
  403 gives `http_403`. That reason is conditional: it stands for "unavailable" only when another file
  was downloaded in the same sync (see `settle_media_run`).
- **Refusals** (return `False`, log `Download refused` with a `reason`, no
  request sent): a URL that `pysaka.net_policy.media_url_refusal` rejects
  (`malformed`, `control_chars`, `non_ascii_host`, `encoded_host`, `scheme`,
  `userinfo`, `host`, `ip_literal`, `local_name`, `port`). An `http://` URL is
  fetched as `https://`.
- **Redirects** are followed by hand, at most 3 (so at most 4 requests), each
  target resolved against the current URL, checked the same way and upgraded to
  `https://`; every request, the first included, is sent with `allow_redirects=False`. A refused
  redirect (`redirect_<reason>`, `redirect_without_location`, `redirect_limit`)
  returns `False` at once, without retries, and leaves no `.part` file.
- **Raises**: `StorageFullError` when the drive is full: no further attempt, no `.part` file left.

#### `download_message_media(session, message: dict, output_dir: Path) -> Optional[Path]`
Download the picture, video or voice file of one message object to
`<output_dir>/<picture|video|voice>/<message id>.<ext>`. For a whole backup use `SyncManager`.
- **Raises**: `StorageFullError` when the drive is full.
- **Returns**: The file's path, or `None` when the message has no media, its `id` is not an integer or the
  download failed.

#### `get_profile(session) -> Optional[dict]`
- **Returns**: Dict containing profile info (nickname, etc.), or `None` on HTTP 404.
- **Raises**: `RateLimitedError` on HTTP 429 (not `None`); see "Errors of the GET methods".

#### `get_news(session, count: int = 20) -> List[dict]`
- **count**: Number of items to fetch (default 20).
- **Returns**: List of news/announcement items (`[]` also on HTTP 404).
- **Raises**: `RateLimitedError` on HTTP 429 (not an empty list); see "Errors of the GET methods".

#### `get_tags(session) -> List[dict]`
- **Returns**: List of tags (`[]` also on HTTP 404).
- **Raises**: `RateLimitedError` on HTTP 429 (not an empty list); see "Errors of the GET methods".

#### `get_fc_contents(session, organization_id: int = 1) -> List[dict]`
- **organization_id**: Organization ID (default 1).
- **Returns**: List of Fan Club content items (`[]` also on HTTP 404).
- **Raises**: `RateLimitedError` on HTTP 429 (not an empty list); see "Errors of the GET methods".

#### `get_organizations(session) -> List[dict]`
- **Returns**: List of organizations (`[]` also on HTTP 404).
- **Raises**: `RateLimitedError` on HTTP 429 (not an empty list); see "Errors of the GET methods".

#### `get_products(session, product_type: str = None) -> List[dict]`
- **product_type**: Optional filter (e.g. `'subscription'`, `'fc_subscription'`).
- **Returns**: List of products (`[]` also on HTTP 404).
- **Raises**: `RateLimitedError` on HTTP 429 (not an empty list); see "Errors of the GET methods".

#### `get_member(session, member_id: int) -> Optional[dict]`
- **member_id**: The member's id.
- **Returns**: The member dict (`id`, `name`, `thumbnail`, `phone_image`, ...) from
  `GET /members/{id}`, or `None` when the server does not show this member (a 4xx other than
  401 and 429) or answered 200 with a body that is `null`, cannot be parsed or is not a JSON
  object. Works for members who are no longer in any room's member list.
- **Raises**: `ApiError` on a server error (5xx), a network error, a timeout or a lasting 401; `RateLimitedError`
  on HTTP 429; `SessionExpiredError` / `RefreshFailedError` on auth failures
  (propagated from `fetch_json`).

#### `get_account(session) -> Optional[dict]`
- **Returns**: Account info dict, or `None` on HTTP 404.
- **Raises**: `RateLimitedError` on HTTP 429 (not `None`); see "Errors of the GET methods".

#### `get_letters(session, group_id: int, updated_from: str = None, count: int = 200) -> List[dict]`
- **group_id**: Target group ID.
- **updated_from**: ISO timestamp to fetch letters updated after.
- **count**: Number of letters to fetch (default 200).
- **Returns**: List of letter objects (`[]` also on HTTP 404).
- **Raises**: `RateLimitedError` on HTTP 429 (not an empty list); see "Errors of the GET methods".

#### `get_past_messages(session, group_id: int, *, strict: bool = False) -> List[dict]  # Optional[List[dict]] when strict=True`
Messages from the ~1–1.5 days before the account's first subscription to the room (still returned
after the subscription lapses or is renewed). With `strict=True`, returns None on HTTP 404 or when
the response has no `messages` list.
- **group_id**: Target group ID.
- **strict**: If True, a 404, or a response whose `messages` is missing or not a list,
  returns `None` instead of `[]`, so it can be told apart from a room with no earlier messages. Type
  checkers see `list[dict]` for `strict=False` and `Optional[list[dict]]` for `strict=True`.
- **Returns**: List of historical message objects; `None` only when `strict=True` and the server
  answered 404 or returned no `messages` list.
- **Raises**: `RateLimitedError` on HTTP 429 (not `[]` or `None`); see "Errors of the GET methods".

#### `get_subscription_streak(session, group_id: int) -> Optional[dict]`
- **group_id**: Target group ID.
- **Returns**: Dict with streak information, or `None` on HTTP 404.
- **Raises**: `RateLimitedError` on HTTP 429 (not `None`); see "Errors of the GET methods".

#### `post_json(session, endpoint: str, data: dict = None) -> Optional[dict]`
- **endpoint**: API endpoint path (e.g. `"/messages/123/favorite"`).
- **data**: Request body as dict (can be `None` for empty body).
- **Returns**: The JSON body of a 200 or 201, `{}` for a 204, or `None` on HTTP 404.
- **Raises**: as `fetch_json` for every other failure.

#### `delete_json(session, endpoint: str) -> bool`
- **endpoint**: API endpoint path.
- **Returns**: `True` if successful (200 or 204), `False` on HTTP 404.
- **Raises**: as `fetch_json` for every other failure.

#### `add_favorite(session, message_id: int) -> bool`
- **message_id**: The ID of the message to favorite.
- **Returns**: `True` if successful, `False` when the server does not know the message (404).
- **Raises**: as `fetch_json` for every other failure.

#### `remove_favorite(session, message_id: int) -> bool`
- **message_id**: The ID of the message to unfavorite.
- **Returns**: `True` if successful, `False` when the server does not know the message (404).
- **Raises**: as `fetch_json` for every other failure.

#### `mark_group_read(session, group_id: int) -> bool`
- **group_id**: Target group ID.
- Explicitly clears the room's unread count on the server (the official app's
  room-open signal). Opt-in; background sync does not call this.
- **Returns**: `True` if successful, `False` on HTTP 404.
- **Raises**: `RateLimitedError` on HTTP 429 (not `False`); see "Errors of the GET methods".

#### `fetch_json(session, endpoint: str, params: dict = None) -> Optional[dict]`
Low-level authenticated GET returning parsed JSON (used internally by the
higher-level `get_*` methods). Handles token refresh. Returns `None` only on HTTP 404.
Raises `ApiError` on every other failure (see "Errors of the GET methods"), `RateLimitedError` (a
subclass of `ApiError`) on HTTP 429 (`retry_after` is `None` unless the header is a
finite, non-negative number; a timeline request during the cooldown after a timeline 429 raises it
without being sent), and `SessionExpiredError` / `RefreshFailedError` on auth failures.
See the `ApiError` example below.

#### `refresh_access_token(session) -> bool`
- **session**: Active aiohttp session.
- **Returns**: `True` if the token was refreshed (also when a concurrent call just did it).
- **Raises**:
  - `SessionExpiredError` if session is invalid server-side (e.g., logged in elsewhere).
  - `RefreshFailedError` if no refresh credentials are configured or all refresh attempts failed.
  - `ApiError` (`RateLimitedError` for HTTP 429) if the refresh request met a network error, a
    timeout, a 5xx or a 200 whose body is not JSON. The session is usually fine: keep the credentials
    and retry later. No browser is started and no other refresh path is tried.
- The answer lost with such an `ApiError`, or with a refresh cancelled while under way, may have carried a
  new session cookie (not so for a 429 or a connection that was never made). So when a refresh with
  the same credential, from any `Client` of the process, is told within 30 minutes
  (`pysaka.client.REFRESH_UNSETTLED_SECONDS`) that the session ended, the headless browser is tried once
  (when `auth_dir` exists) before `SessionExpiredError` is raised. A successful refresh of the same
  service ends this. Only a keyed hash of the credential is kept, in memory.
- After an HTTP 429 no refresh is sent for the same service, from any `Client` of the process and by any
  path, until the `Retry-After` seconds have passed (at most `pysaka.client.REFRESH_429_MAX_COOLDOWN`,
  15 minutes; `REFRESH_429_COOLDOWN`, 60 seconds, without a usable header). Until then the call raises
  `RateLimitedError` at once, with the seconds left as `retry_after`.

#### `refresh_if_needed(session, min_seconds_remaining: int = 300) -> bool`
- **session**: Active aiohttp session.
- **min_seconds_remaining**: Threshold in seconds. Refresh if token expires within this time. Default: 300 (5 minutes).
- **Returns**: `True` if refresh happened, `False` if skipped (token still valid).
- **Raises**: as `refresh_access_token`.

#### `get_token_expiry_seconds() -> Optional[int]`
- **Returns**: Seconds remaining until token expiry (can be negative if expired), or `None` if no token is set.

#### `update_token(new_token: str, new_refresh_token: str = None) -> None` (async)
Replace the client's access token (and refresh token, when given). With `use_token_storage=True` the new
sign-in is also saved; a failed save is only logged.

#### `save_session() -> None`
Manually save current session to storage if configured.

## Credentials

### `get_token_manager(allow_plaintext_fallback: bool = False) -> TokenManager`
Get the singleton `TokenManager` instance. Avoids repeated keyring probe
operations when accessed from multiple modules. `allow_plaintext_fallback` is
applied only when the singleton is first created (also honored via the
`PYSAKA_ALLOW_PLAINTEXT_KEYRING` environment variable); on a host with no secure
backend and no opt-in, the first call raises `NoSecureKeyringError`.

```python
from pysaka.credentials import get_token_manager

tm = get_token_manager()
tm.save_session("hinatazaka46", access_token, refresh_token, cookies)
```

## Sync Manager

### `SyncManager`
High-level manager for syncing messages and media.

#### `__init__(client: Client, output_dir: Path)`
- **client**: Authenticated `Client` instance.
- **output_dir**: Base directory for downloaded content (already service-specific).

Room and member `id`s name archive folders, so `sync_member`, `backfill_past_messages` and
`sync_letters` use them only as integers: a numeric string is converted to `int`; any other value
(`"../x"`, an absolute path, `True`, a negative number) makes the call return `0` without touching
the disk or the network, after a `Room ids refused` warning (`kind` = `group` or `member`).
`room_archive_complete` returns `False` for a group `id` that is not an integer.

#### `sync_member(session, group: dict, member: dict, media_queue: list, progress_callback = None, prefetched_messages: list = None, *, on_new_messages = None, ignore_cursor: bool = False) -> int`
Sync one member's messages, queue their media, and archive the member's profile images.
- **group** / **member**: Group and member object dicts (as returned by
  `get_groups` / `get_members`).
- **media_queue**: A caller-owned `list` that this method **appends** media
  download descriptors to (dicts — see `process_media_queue`); it is drained
  separately after syncing all members.
- **prefetched_messages**: (Optional) A pre-fetched group timeline. When given,
  the per-member API call is skipped and messages are filtered from this list.
  The list must hold every room message at or after `get_last_ts(group_id, member_id)` for **every** member
  synced from it, including authors who are not in the caller's member list (graduated members, the
  official account): a window that starts later moves that member's cursor past older rows whose media
  is still missing.
- **on_new_messages**: (Optional) `callback(member_info, new_messages)`, sync or
  async, called once after a successful write when messages that were not on
  disk before were added. `member_info` has `group_id`, `group_name`,
  `member_id`, `member_name`, `member_dir` (`Path`), `phone_image` and
  `initial_sync` (`bool`). Not called during corrupt-file/count-mismatch recovery,
  when `ignore_cursor=True`, or by `backfill_past_messages`. It is awaited inline,
  so a slow callback delays that member's sync (hand heavy work off, e.g. schedule a task). Its exceptions
  are logged (exception type only, never their text) and swallowed.
  - `initial_sync` is True when `messages.json` did not exist before this write;
    `new_messages` is then the member's whole fetched history, not fresh posts, so
    consumers sending notifications should ignore calls with `initial_sync=True`.
  - The callback runs before the profile-image step, so a just-changed
    `phone_image` may not be archived yet; use the `phone_image` URL from
    `member_info`.
- **ignore_cursor**: (Optional, default `False`) Take all of this member's rows from
  `prefetched_messages` (or a full fetch) instead of only those at/after the cursor. Used by a
  room's one-time history scan so rows older than the cursor (e.g. canceled ones) are merged.
  Merging is idempotent; the cursor is recomputed from the merged file as usual, except that only
  messages published at or after the previous cursor can hold it back: an older message whose media
  is still missing, or that failed to normalize, is still queued (or logged) but does not pull the
  cursor back to its date (`room_archive_complete` and Verify & Fix cover it). Without a previous
  cursor every message can hold it back, as in a normal sync. `on_new_messages` is not called for
  any row merged when `ignore_cursor=True`, including genuinely new posts that arrived since the last
  sync, so a consumer that notifies should not rely on scan runs.
- **Returns**: The number of messages **processed** (re-fetched overlap
  included, so not a count of new messages).
- A message the member withdrew has `state: "canceled"` (or `"cancelled"`, see
  `pysaka.utils.CANCELED_STATES`) and `canceled_at`, the API's `updated_at`, kept from the first
  time it was seen (omitted, never `null`, while the API row has no `updated_at`; recorded once a
  later row has one). The API returns it without text or media, so `content` captured before the
  withdrawal is kept, also when the fresh `content` is an empty string (and `media_file`, see
  `update_message_fields`). A canceled text message never seen before is stored with `content` null
  instead of being skipped; a text message with no text and no media in any state other than
  canceled (not only `published`) is still skipped.
  Published messages have neither `state` nor `canceled_at`.
- On a corrupt or count-short `messages.json`, `sync_member` re-fetches the
  member's true full history from the API (bypassing `prefetched_messages`) and
  merges add-only, so recovery never truncates the archive.
  A file that is not valid JSON, or not a JSON object, is renamed to
  `messages.json.corrupt-<UTC timestamp>` when the rebuilt one is written. It stays in place when there
  is nothing to write and is put back when the write fails. At most five copies are kept: the oldest
  and the four newest. The same limit applies to `sync_state.json`.
- Messages without a `member_id` belong to member 0, the room author (`pysaka.roster`). Member 0
  has no profile images, so none are archived for it, and `backfill_past_messages` and
  `sync_letters` return 0 for it.
- A member folder left under an old name (`messages/<gid> */<mid> <old name>`) is renamed to the
  member's current name instead of creating a second folder, and so is a room folder left under an
  old room name (`messages/<gid> <old name>`). When both the old and the new folder exist, neither
  is touched. After a rename, every `media_file` that starts with the old folder is rewritten to the
  new one in the affected `messages.json` (the member's, or every member folder's for a room
  rename), keeping the value's own `\` or `/` separators (`media_file` is relative to
  `output_dir` with the separator of the OS that wrote it). Other values and fields are untouched.
  A failure to rewrite is logged (file and error type) and does not fail the sync, except on a full
  drive (`StorageFullError`). If the rename
  itself fails (`OSError`, e.g. a file locked on Windows), a warning with group id, member id and
  error type is logged and `sync_member` returns 0: nothing is written, the cursor is untouched and
  profile images are skipped, so the next sync retries the rename.
- **Raises**: `SessionExpiredError` / `RefreshFailedError` on auth failures, and `StorageFullError`
  when an archive or state file cannot be written because the drive is full (the profile-image step
  only logs it).

#### `update_message_fields(messages_file: Path, message_id: int, fields: dict) -> bool` (async, static) / `update_message_fields_sync(messages_file, message_id, fields) -> bool` (blocking, static)
Set fields on one message under the file's lock. Use this for every local edit of `messages.json`
(e.g. favorites) so a concurrent sync cannot lose either change. The lock does not protect the
change from later syncs: a sync that re-fetches the message replaces its record with the API's, so a
field the API returns (e.g. `is_favorite`) is overwritten and any other field you set is dropped,
except `width`, `height`, `media_duration`, `is_muted` and `media_file` (`_LOCAL_DERIVED_FIELDS`),
which are carried over when the fresh record lacks them. The blocking form is for callers
already in a worker thread; the async form runs it in a thread. `message_id` is compared as-is with
the stored ids, so pass an `int`. Returns False if the file is missing, the id is absent or the write
failed. Raises `ValueError` if the file is unreadable JSON, `OSError` on read errors and
`StorageFullError` when the drive is full.

#### `archive_profile_images(session, group: dict, member: dict, member_dir: Path) -> dict`
Download the current list icon (`group.thumbnail`), chat icon (`member.thumbnail`) and call-screen
image (`member.phone_image`) into `member_dir/profile_images/<kind>/<basename>` and record them in
`profile_images/index.json`:
`{"version": 1, "current": {kind: url}, "images": [{"kind", "file", "url", "first_seen"}]}`
(`current` maps each kind to its latest URL; `images` is the history of distinct files). URLs are
stored without their query string and fragment, so CDN signatures never reach the disk. Kinds are
`thumbnail`, `phone_image` and `group_thumbnail`. Called automatically by `sync_member`, where a
failure is logged and never affects the result or the cursor. Returns `{"downloaded", "skipped", "failed"}`.
- **Raises**: `StorageFullError` when the drive is full (a download or the `index.json` write).
- An unreadable `index.json` is renamed to `index.json.corrupt-<UTC timestamp>` (kept for
  inspection; a warning with the file name is logged) and a fresh index is built: the old history
  entries and `first_seen` values are not carried over (the image files stay on disk).
- The current image of a kind is the `images[]` entry where
  `entry["kind"] == kind and entry["file"] == profile_images.relative_file(kind, index["current"][kind])`
  — match by file, never by full URL (CDN URLs can carry changing query strings). If no entry
  matches, the current image has not been archived yet; use the URL in `current[kind]` (this works for
  public CDN URLs only — a signed private URL, such as the account avatar, needs a fresh API URL).

#### `extra_room_members(session, group: dict, api_members: list[dict], messages: list[dict], name_hints: dict[int, dict] = None) -> list[dict]`
Members to sync for a room in addition to `api_members` (the `/groups/{id}/members` lineup): one
member dict per author of `messages` missing from `api_members` (ascending id), then member 0
(`roster.room_author(group)`) when a message has no usable `member_id` (absent, or not an int /
decimal string) and 0 is not in `api_members`. Rows that sync skips as empty
(non-canceled `text` messages with no text and no media) are ignored, so they never create an
author (no empty folder). Sync each with `sync_member` so their messages are no longer dropped. Each dict has at least `id` and `name`, plus `thumbnail`,
`phone_image` and `portrait` when known. The name is resolved from, first hit wins:
1. `name_hints[id]` (a member dict with a `name`), returned as given.
2. The `member` block of a local `messages/* */<id> */messages.json` whose `name` is a non-empty
   string other than `str(id)`.
3. `Client.get_member` (cached per `SyncManager`, including a `None` result for unknown ids).
4. `{"id": id, "name": str(id)}`; a later sync that learns the name renames the folder.
- **Raises**: `ApiError` (including `RateLimitedError`), `SessionExpiredError` or
  `RefreshFailedError` from `Client.get_member`; none is cached, so isolate each room in the caller.

#### `backfill_past_messages(session, group: dict, member: dict, media_queue: list = None) -> int`
Merge the room's pre-subscription messages (`Client.get_past_messages`) into the member's archive
and download their media. Requires a prior successful `sync_member` for the member. Runs once per
member: `past_backfilled_at` is set in sync_state only when the request succeeded, no message failed
to normalize and every queued media file is on disk; otherwise the next call retries (merging is
idempotent). A corrupt-file or count-mismatch recovery in `sync_member` clears the flag, so the
next call merges the pre-subscription messages again. Never moves the cursor and never fires
`on_new_messages`. Returns the number of messages added.
- **media_queue**: (Optional) A caller-owned list. The media items are then appended to it, in the
  `sync_member` format, instead of being downloaded here, and `past_backfilled_at` waits for
  `finalize_deferred_media` when something was queued. Call it at most once per member before that.
- **Raises**: `SessionExpiredError` / `RefreshFailedError` / `StorageFullError` propagate. `OSError` (and other
  unexpected errors) after the fetch can propagate too, so wrap the call. These do not raise and
  leave the flag unset: a failed fetch (a warning is logged, returns 0) and, when the member has
  past messages to merge, a `messages.json` that is unreadable JSON or not a JSON object (left
  untouched; a warning, with the found type for a non-object, is logged; returns 0) or whose write
  failed (logged by the write; returns 0).

#### `sync_letters(session, group: dict, member: dict, media_queue: list = None) -> int`
Archive the account's sent letters to this member into `<member_dir>/letters.json` and each
letter-card image into `<member_dir>/letters/<id>.<ext>`. `client_token` is never stored. Works for
expired subscriptions (the server still returns their letters). Uses its own cursor
`letters_updated_at` in the member's sync_state entry; it never touches the message cursor and
never fires `on_new_messages`. The cursor advances (to the newest `updated_at` among all letters
fetched for the room) only when the fetch was complete (it ended on a short page; an empty page
after a full one, hitting the page cap, or a page with no new letter count as incomplete) and every
image of this member's letters is on disk, so a failed image is re-fetched (with a fresh signed
URL) on the next call. When a complete fetch returned letters but none to this member and
`letters.json` does not exist, an empty `{"version": 1, "letters": []}` is written so the cursor
persists; an incomplete fetch writes nothing. A letter whose `id` is not an integer (a string such as `"12"`, a float, a bool or a missing id) is
skipped, and only the id's type name is logged. A non-string `created_at`/`updated_at` counts as missing (stored as `null`).
The cursor is used only while `letters.json` exists: if the file is missing the cursor is dropped and
all letters are fetched again; an unreadable file is renamed to `letters.json.corrupt-<UTC timestamp>`
(kept for inspection), the cursor is dropped, and the letters are rebuilt from a full fetch in the same
call. Fetches up to 50 pages of 200 letters per
call, chaining each page from the last letter's `created_at` (not `updated_at`, which a later
favorite would push past letters not yet fetched); `letters.json` is written only when its content
changes or it is created. Before that write (and only when there is something to write), a room
folder left under an old room name and a member folder left under an old member name are renamed,
with their `media_file` paths rewritten (as `sync_member` does), so letters and messages share one
folder.

With a `media_queue` list, letter-card images that are not on disk yet are appended to it instead of being
downloaded here, and the cursor then waits for `finalize_deferred_media`. Call it at most once per member
before that.

`letters.json` shape, sorted by `created_at`:
`{"version": 1, "letters": [{"id", "member_id", "text", "created_at", "updated_at", "is_favorite",
"image_file", "width", "height"}]}`. `image_file` is relative to the member dir
(`letters/<id>.<ext>`) or `None` for a letter without an image; `width`/`height` are the card
thumbnail's size. Returns the number of letters that were not in `letters.json` before (all of them after a corrupt or
missing file).
- **Raises**: `SessionExpiredError` / `RefreshFailedError` / `StorageFullError` propagate. A failed fetch does not raise:
  it logs and returns 0 (a corrupt `letters.json` is already set aside by then, so the next call
  rebuilds it). A failed folder rename does not raise either (except on a full drive): a warning with group id, member id
  and error type is logged and 0 returned, nothing is written and the letters cursor is untouched.
  `OSError` from file I/O after the fetch can propagate (like `backfill_past_messages`), so callers
  should wrap the call.

#### `finalize_deferred_media() -> dict`
Complete the `backfill_past_messages` and `sync_letters` calls that were given a `media_queue`. Call it after
`process_media_queue` has worked through that queue. It sets `past_backfilled_at` or moves the letters cursor
only where every queued file is on disk; the rest is tried again by the next sync. The waiting entries are
kept in memory only, so a run that never calls it leaves them for the next sync.
- **Returns**: `{"backfill_marked", "letters_marked", "still_pending", "saved"}`: three counts, and whether
  `sync_state.json` was saved (`True` also when nothing had to be saved).
- **Raises**: `StorageFullError` when the drive is full at that save.

#### `archive_account_profile(session) -> dict`
Archive the account's own nickname and avatar for this service. Writes
`<output_dir>/account/profile.json` = `{"version": 1, "name": str, "updated_at": str}` and archives
the avatar (kind `thumbnail`) into `<output_dir>/account/profile_images/` with the same `index.json`
history as member profile images, so an app can show the user's avatar beside their letters.
The same current-image rule as for `archive_profile_images` applies to `account/profile_images/index.json`:
match the `images[]` entry by `kind` and `file` (via `profile_images.relative_file`), never by full URL.
Birthday, sex, subdivision (region) and FC accounts are returned by `/profile` too but are
deliberately **not** stored or logged. A missing profile writes nothing. A missing, non-string or
empty `name`, and a missing or non-string `updated_at`, keep the stored value (`""`/`null` on the
first write), and only a non-empty string `thumbnail` is archived. An unreadable `profile.json` (or
avatar `index.json`) is renamed to `<name>.corrupt-<UTC timestamp>` (kept for inspection; a warning
with the file name is logged) and rebuilt. Idempotent: an avatar already on disk is skipped, a
changed avatar adds a history entry. Returns `{"downloaded", "skipped", "failed"}` for the avatar.
Not called by `sync_member`; call it once per service.
- **Raises**: `SessionExpiredError` / `RefreshFailedError` propagate. Any other error (the fetch,
  or the file and avatar work after it, e.g. `OSError`) returns all-zero counts, and this method's
  own error log carries the exception type only (never the nickname). A failed avatar download is
  logged by `Client.download_file` with the URL's scheme, host, port and path (query string and any
  `user:password@` redacted).

#### `process_media_queue(session, queue: list, concurrency: int = 5, progress_callback = None, item_callback = None, *, run: MediaRun = None) -> dict[Path, dict[int, dict]]`
Download every media item in `queue` and extract media metadata.
- **queue**: A list of media descriptor **dicts**, each with keys `url`, `path`
  (`Path`), `timestamp`, `message_id`, `media_type`, and `member_dir` (`Path`).
  (These are the dicts `sync_member` appended.) An item whose `path` is not a
  `Path` (or string) is not downloaded (`reason="bad_path"`), nor is one whose
  `path` is not strictly inside the manager's `output_dir`
  (`reason="outside_output_dir"`); each reason gets one `Media items refused`
  warning with its `count`, and `item_callback(False)` is called for the item.
- An item queued by `sync_member` (it carries `state_key`; pass items on unchanged) whose file does not
  exist on the server (404, 410) or whose URL is refused is counted in `sync_state.json`; see
  `given_up_media`.
- **item_callback**: Optional `(ok: bool)` callback (sync or async), called once
  per item including refused and failed ones, but not for an item that ended in
  `StorageFullError`; one that raises is logged and never stops the queue.
- **concurrency**: Deprecated and ignored — concurrency is governed by the
  caller's session/pool wrapper.
- **run**: Optional `pysaka.MediaRun` of the sync this call belongs to; pass the
  same object to every call of one sync of this manager. Without it a file whose download ended on 403 is
  never counted. With it, such a file (when `sync_member` queued it) is held in the run,
  every file the call downloaded is counted there (one that was already on disk is not),
  and `settle_media_run` decides.
- **Returns**: A dict mapping each `member_dir` (`Path`) to
  `{message_id: metadata}`, where `metadata` may contain `width`, `height`,
  `media_duration`, and `is_muted`. Feed the per-member slice to
  `update_message_metadata` to persist it.
- **Raises**: `StorageFullError` when the drive is full. It is raised after every item has finished and
  `sync_state.json` was saved; items that failed for this are not counted as unavailable.

#### `MediaRun()` and `settle_media_run(run: MediaRun) -> dict`
A file that keeps answering 403 is counted towards "given up" only in a sync that
downloaded at least one file: a 403 alone does not tell a file that is gone from a
refusal that would meet every file. One `process_media_queue` call cannot know what the
other calls of the same sync downloaded, so the caller holds that state. `MediaRun()`
takes no arguments; `fetched` and `held` are filled by the manager.

```python
from pysaka import MediaRun

run = MediaRun()                                    # one per SyncManager and sync
for chunk in chunks:
    await manager.process_media_queue(session, chunk, run=run)
manager.settle_media_run(run)                       # once, after the last call
```

- `settle_media_run` counts one failed try (reason `http_403`) for each held file that
  is still missing when the run downloaded at least one file, by the rule of
  `given_up_media` (5 tries, 20 hours apart), saves `sync_state.json` when a try was
  counted, empties the run and logs `Media run settled` (`held`, `fetched`, `counted`).
  A held file that is on disk by the settle (another queue item of the run fetched it)
  is not counted; `held` in the answer still includes it. When the run downloaded
  nothing, nothing is counted.
- **Returns**: `{"held": n, "fetched": n, "counted": n}`.
- A run that is never settled counts nothing: the files are asked for again at the next
  sync, as without `run`. Nothing of a run is kept by the manager, so a sync that stops
  early only has to drop the object. Use a new object for every sync of every
  `SyncManager`: a run that two managers shared would let a download of one speak for a
  403 of the other, and the settle would count the other's held items in this manager's
  state.
- It changes and saves the sync state: call it from the event loop, not from a worker
  thread.

#### `MediaCursorTracker(manager: SyncManager, queue: list)` and `settle(processed: list) -> dict`
`sync_member` holds a member's cursor at the oldest message whose media it queued, so that an
interrupted download is asked for again. The cursor is inclusive: the next sync reads the message at
the cursor again, and everything after it. A tracker moves the cursor forward as the files arrive;
without one it stays held until the next sync, which then reads that whole stretch again.

```python
from pysaka import MediaCursorTracker

tracker = MediaCursorTracker(manager, queue)        # after the last sync_member, whole queue
for chunk in chunks:                                # parts of the same queue
    metadata = await manager.process_media_queue(session, chunk, run=run)
    for member_dir, by_id in metadata.items():
        await manager.update_message_metadata(member_dir / "messages.json", by_id)
    tracker.settle(chunk)
manager.settle_media_run(run)
tracker.settle(queue)                               # files that the line above gave up
```

- A processed item stops holding when its file is on disk or was given up (see `given_up_media`). An item
  that failed otherwise, or that was not processed yet, keeps holding.
- For each member in `processed`, the cursor is raised to the oldest timestamp still holding, at most to
  the value it would have had without queued media (never past a message that failed to normalize), and
  is never lowered. That value is `media_hold_release_ts` in the member's `sync_state.json` entry; it
  exists only while media holds the cursor back. Versions before 0.5.3 ignore it.
- Left alone: items without `state_key`, members without `media_hold_release_ts`, and members that
  another sync has read since the tracker was created and whose `media_hold_release_ts` it changed
  (debug `media_cursor_skipped`).
- Create one tracker per manager and sync, from the **whole** queue: a file the tracker does not know
  cannot hold a cursor.
- Write the metadata of a chunk before settling it, as above: the next sync may not read those messages
  again.
- **Returns**: `{"advanced": n, "released": n, "held": n}`, counting members: cursors raised, holds
  removed, and members of `processed` still held. Logs `media_cursor_settled` with these counts and
  saves `sync_state.json` once when a cursor or a hold changed.
- **Raises**: `StorageFullError` when the drive is full as the state is saved.
- It changes and saves the sync state: call it from the event loop, not from a worker thread.

#### `given_up_media() -> list[dict]`
Media files `sync_member` no longer asks for, and that are still missing. A missing file normally holds
the member's cursor back, so that it is asked for again at every sync. After
`pysaka.config.MEDIA_GIVE_UP_TRIES` (5) failed tries, each at least `MEDIA_GIVE_UP_INTERVAL` (20 hours)
after the last counted one and answered with 404, 410 or a refused URL, the file is given up (warning
`Media given up`), and the cursor moves on at the next sync (or at the next
`MediaCursorTracker.settle` of its item). A try answered with 403 counts only
through a settled `MediaRun` whose sync downloaded at least one file (see `settle_media_run`). Other
failures never count.
- The message stays archived with its `media_file`; `scan_member_media` still lists the file as missing
  and `reconcile_member_media` still tries it. A file given up for its URL is queued again when the
  message comes back with an acceptable one; a file given up for a 404, a 410, a 403 or a refused
  redirect is not. A force resync (deleting `sync_state.json`) starts over.
- When `sync_state_problem` is `"unreadable"` the state was not loaded and this list is empty: check
  that first.
- **Returns**: One dict per file: `group_id`, `member_id`, `message_id`, `media_type`, `timestamp`,
  `reason` (see `download_file`), `tries`, `given_up_at` (ISO, UTC). A file that is on disk by now is
  left out. Looks at the disk: call it off the event loop.

#### `save_owed_media(queue: list) -> bool`, `load_owed_media() -> dict`, `clear_owed_media() -> None`
Media URLs are signed and are not stored in `messages.json`, so a run that stops while it downloads
loses them. Save the queue before downloading, and the next run can finish those files first.

```python
# Next run, before reading the timelines: finish what the last one left.
owed = manager.load_owed_media()
tracker = None                                      # build it now, before any sync_member
if owed["complete"]:
    tracker = MediaCursorTracker(manager, owed["items"] + owed["expired_items"])
owed_run = MediaRun()                               # a run of its own, never settled
metadata = await manager.process_media_queue(session, owed["items"], run=owed_run)
for member_dir, by_id in metadata.items():          # write the metadata before settling
    await manager.update_message_metadata(member_dir / "messages.json", by_id)
if tracker:
    tracker.settle(owed["items"])
manager.clear_owed_media()                          # always, before the first sync_member

# Then sync as usual, with the new queue saved until it is downloaded.
...                                                 # sync_member calls fill `queue`
manager.save_owed_media(queue)                      # replaces the list
...                                                 # download, write metadata, settle
manager.clear_owed_media()
```

**Rule:** once the owed items are settled, call `clear_owed_media()` before the first `sync_member`.

- `save_owed_media` writes `<output_dir>/media_owed.json` (`SyncManager.OWED_MEDIA_FILE`), with `path` and
  `member_dir` relative to `output_dir`, and `"complete"`. **Each save replaces the list**: owed items you
  still want (also `expired_items`) and that the new queue does not hold must be saved together with it,
  in one call. Values of extra keys you add to an item must be JSON. An item without a usable
  `path`, or with a `path` or `member_dir` that is not below `output_dir`, is left out, the file then says
  `"complete": false`, and `owed_media_not_saved` counts it per `reason` (`no_path`, `bad_path`,
  `outside_output_dir`).
- The file says `"complete": true` only when a tracker built from it would know every file that holds a
  cursor back. `save_owed_media` writes `false` (and logs `owed_media_saved_incomplete`) when it left an
  item out; when a held member of the queue has files this manager queued (or loaded in a complete list)
  that are neither in the queue nor on disk; when it did not queue or load that member's hold at all (e.g.
  a queue kept from another manager); and, after `load_owed_media` returned `complete` False, until
  `clear_owed_media`. It also records each member's hold (`holds`).
- `save_owed_media` logs `media_url_lifetime` (`min_seconds`, `max_seconds`, `unknown`). Returns
  `False` when the write failed; raises `StorageFullError` when the drive is full. **The file holds signed
  media URLs**: do not copy it out of the archive, and remove it with `clear_owed_media`.
- `load_owed_media` returns `{"items", "expired_items", "total", "saved", "expired", "refused",
  "complete"}`. Both lists hold queue items with the saved keys (`path` and `member_dir` as `Path`).
  - `items` can be downloaded. `expired_items` are still owed, but their URL is past its `Expires`.
  - `saved` counts the entries whose file is on disk by now; they are in neither list.
  - `refused` counts malformed entries, paths that are absolute, hold `..` or resolve to somewhere not
    below `output_dir/messages`, a `path` that is not below its `member_dir`, and folders that cannot
    exist. Entries saved twice come back twice.
  - **Build a `MediaCursorTracker` only when `complete` is True, and from `items + expired_items`**: a file
    the tracker does not know cannot hold a cursor, which would then move past media still missing. When
    `complete` is False (an entry was refused, the file does not say it is complete, or a member that is
    held now has another hold than at the save, e.g. a sync ran and was stopped before it saved its own
    list; a hold released since, because the files arrived, does not count), download
    `items` without a tracker: the cursor stays held, and the next history read queues everything again.
  - Without a list (no file, or it cannot be read or has another version: `owed_media_unreadable` with a
    `reason`) both lists are empty and `complete` is True. The file is not changed.
- Give the owed items a `MediaRun` of their own and do **not** settle it: a dead link without an `Expires`
  value answers 403, and a link that is merely old must not be counted towards "given up".
- `clear_owed_media` removes the file, and the temp files a killed process left; a missing file is fine,
  and a failure is only logged.
- All three block: they read or write the disk. `load_owed_media` and `save_owed_media` do file system
  work per entry, so call them through `asyncio.to_thread`, and only while no sync of this manager is
  running: load before the first `sync_member` starts, save after the last one has returned and before the
  downloads start.

#### `url_lifetime_seconds(url: str, now: float = None) -> Optional[int]`
`from pysaka import url_lifetime_seconds`. Seconds until the `Expires` query value (epoch seconds) of a
signed URL, negative when it is past; `None` when the URL has no such value or it is not a number.
`now` defaults to the current time.

#### `update_message_metadata(messages_file: Path, metadata: dict[int, dict])`
Write extracted media metadata back into a member's `messages.json` (atomic write, under the same
per-file lock as `update_message_fields` and `sync_member`).
- **messages_file**: Path to the member's `messages.json` (not the member dir).
- **metadata**: `{message_id: {width?, height?, media_duration?, is_muted?}}`,
  typically one member's slice of the `process_media_queue` result.
- **Raises**: `StorageFullError` when the drive is full; other write failures are only logged.

#### `scan_member_media(member_dir: Path) -> dict`
Offline scan of a member's `messages.json` for missing media (no network).
- **Returns**: `{"checked": int, "missing": list[dict], "unresolved": list[dict],
  "error": str | None}`. `missing` items are `{message_id, media_type, path,
  timestamp}`; `unresolved` items (media-type messages with no recorded
  `media_file`, or one that is not a string or does not point strictly inside
  `output_dir`, which is never checked on disk and counted in a
  `saka.scan.media_file_refused` warning) are `{message_id, media_type,
  timestamp}`. `error` is `None` for
  a readable manifest, else one of `"manifest_missing"` / `"manifest_unreadable"`
  / `"manifest_invalid"` so an unsynced member is distinguishable from a fully
  present one.

#### `reconcile_member_media(session, member_dir: Path, missing: list, timeline_messages: list, progress_callback = None) -> dict`
Backfill a member's missing media using fresh URLs from a re-fetched timeline,
then re-check disk truth and persist any new dimension metadata.
- **missing**: The `missing` list from `scan_member_media`.
- **timeline_messages**: A freshly fetched member/group timeline supplying new
  signed URLs keyed by `message_id`.
- **Returns**: `{"repaired": int, "failed": int, "still_missing": int}`.
- **Raises**: `StorageFullError` when the drive is full.

#### `save_sync_state() -> bool`
Write `sync_state.json` atomically. Returns `True` on success, `False` when the write failed or was
refused because `sync_state_problem` is `"unreadable"` (the
failure is logged; the in-memory state is unchanged).
Raises `StorageFullError` when the drive is full; the file keeps its previous content. Every method
that saves the state (`settle_media_run` and `mark_history_scanned` included) raises it too.

#### `sync_state_problem: Optional[Literal["unreadable", "corrupt"]]`
What happened to an existing `sync_state.json` at the last load (on construction, or
`load_sync_state()`); `None` when it was read or does not exist. Check it after creating a
`SyncManager`: in both other cases the state is empty, so every room would be read again in full.
- `"unreadable"`: reading failed (e.g. a file lock or a drive that is not ready; tried three times), or
  the file is not a JSON object and could not be renamed. The file is left alone and nothing is saved
  until `load_sync_state()` succeeds.
- `"corrupt"`: not a JSON object. It was renamed to `sync_state.json.corrupt-<UTC timestamp>` and a
  new state is started.

### One-time history scan

Earlier versions dropped messages from authors missing from `/groups/{id}/members`, so callers
re-read each room's whole timeline once. The flag lives in `sync_state.json` as
`room_<gid>: {"history_scanned_at": "<UTC %Y-%m-%dT%H:%M:%SZ>"}`; it never collides with the
`<gid>_<mid>` member keys, and deleting `sync_state.json` (a force resync) clears it.

#### `history_scanned(group_id: int) -> bool`
True when `room_<gid>.history_scanned_at` is set.

#### `mark_history_scanned(group_id: int) -> bool`
Set `history_scanned_at` to the current UTC time and save `sync_state.json`. Call it only after
`room_archive_complete` returned True for the scan's timeline.
- **Returns**: `True` when `sync_state.json` was saved (info `Room history scan recorded`).
  `False` when the save failed (warning `Room history scan not saved`, with `group_id`): the flag
  stays set in memory, so `history_scanned` is True for this `SyncManager`, but the room is
  scanned again after a restart.

#### `room_archive_complete(group: dict, messages: list[dict]) -> bool` (async)
True when every message id in `messages` that `sync_member` stores is in `messages.json` of its
author (`roster.author_id`, so member 0 for messages without `member_id`) under
`messages/<gid> */<author> */`. Messages that sync skips (a text message with no text and no media
that is not canceled), entries without an `id` and non-dict entries are not expected. An empty list
is complete, and a stored `"messages": null` counts as empty. Returns False when an author has no
stored folder or misses an id (a warning with group id, member id and the number missing is
logged), or when a `messages.json` is unreadable JSON, not a JSON object, or has a `messages` value
that is not a list (a warning with group id, member id and the reason — `unreadable`,
`not_an_object` or `messages_not_a_list` — is logged). It catches what a raised exception would
not: a write that failed (`sync_member` returned 0) or a message that failed to normalize. Reads
files in a worker thread.

Recommended caller sequence per room when `history_scanned(gid)` is False:
1. `Client.get_messages(session, gid, page_delay=0)` for the whole timeline, with
   `client.timeline_min_interval = 3.0` set for the scan (reset it to `0.0` in a `finally`).
2. `sync_member(..., prefetched_messages=timeline, ignore_cursor=True)` for each API member and
   each member from `extra_room_members`.
3. `room_archive_complete(group, timeline)`.
4. `mark_history_scanned(gid)` only if step 3 returned True; otherwise the next run scans again.

### `SyncManager.prepare_messages`
Rows whose `id` is not an integer are dropped (not queued, not stored, not checked on disk and not
held against the cursor via `earliest_failed_ts`) and counted in a `Messages refused` warning with
`reason="bad_id"`; a media path that would not stay strictly inside the member folder is dropped
the same way with `reason="outside_member_dir"`. Numeric-string ids are stored as `int`.
Missing media of the message ids in `given_up` (default empty; `sync_member` passes the files of
`given_up_media`) is not queued and does not hold the cursor.

## Network policy helpers

### `pysaka.net_policy`
Checks on server-supplied ids and URLs before they reach the disk or the network. No I/O.

- `as_int_id(value) -> Optional[int]`: `value` as a non-negative `int` (`bool` excluded; a string
  only when ASCII digits, at most 19), else `None`.
- `is_contained(path: Path, base: Path, *, strict: bool = False) -> bool`: whether `path` is
  `base` or inside it, judged lexically (`..` collapsed, links not followed). With `strict=True`
  `base` itself does not count.
- `media_url_refusal(url) -> Optional[str]`: why `url` must not be downloaded (a log code, see
  `download_file`), or `None`. Host names that resolve to private addresses are not refused.
- `secure_media_url(url: str) -> str`: `url` with `http://` replaced by `https://` and a default
  or empty port dropped; call it only for a URL `media_url_refusal` accepted.

## Roster helpers

### `pysaka.roster`
Derives who authored a room's messages. `GET /groups/{id}/members` lists only a room's current
lineup, so rotating-lineup and official rooms hold messages from authors missing from it. No I/O.

- `ROOM_AUTHOR_ID: int = 0`: member id for messages the API returns without `member_id` (the room
  itself, shown by the official app with the room name and logo).
- `author_id(message: dict) -> int`: the message's `member_id` when it is an int (bool excluded),
  the int value of a decimal-digit string, else `ROOM_AUTHOR_ID`.
- `extra_author_ids(api_member_ids: Iterable[int], messages: Iterable[dict]) -> list[int]`: the
  authors of `messages` missing from `api_member_ids`, real ids ascending, then `ROOM_AUTHOR_ID`
  last if any message has no author.
- `room_author(group: dict) -> dict`: the member dict standing for the room itself,
  `{"id": 0, "name": group["name"] or str(group["id"]), "thumbnail": group.get("thumbnail")}`.

## Credentials

### `TokenManager`
Secure credential storage using system keyring (Windows Credential Manager, macOS Keychain, Linux Secret Service).

#### `__init__(allow_plaintext_fallback: bool = False)`
Initialize the token manager, backed by a secure OS keyring.
- **allow_plaintext_fallback**: If `True` (or the
  `PYSAKA_ALLOW_PLAINTEXT_KEYRING` environment variable is set to a truthy
  value), fall back to the insecure `keyrings.alt` plaintext store when no secure
  backend is available. This only obfuscates data (base64+zlib), it is **not**
  encryption, so it is off by default.
- **Raises**: `NoSecureKeyringError` when no secure backend exists and the
  plaintext fallback has not been opted in — e.g. on headless/CI/container hosts.
  Callers on such systems must opt in explicitly or handle this exception.

Each credential is isolated under its own keyring service (`pysaka:<group>`);
credentials written under the pre-0.4.2 shared-service layout are transparently
migrated on first read.

#### `save_session(group: str, access_token: str, refresh_token: str = None, cookies: dict = None)`
- **group**: Group identifier (e.g., `"hinatazaka46"`).
- **access_token**: OAuth access token.
- **refresh_token**: (Optional) OAuth refresh token.
- **cookies**: (Optional) Session cookies.

#### `load_session(group: str) -> Optional[dict]`
- **group**: Group identifier.
- **Returns**: Dictionary with `access_token`, `refresh_token`, `cookies` or `None`.

#### `delete_session(group: str)`
- **group**: Group identifier.
Remove stored credentials for this group. Never raises, also when the store refused.

#### `load_session_strict(group: str) -> Optional[dict]`
- **Returns**: As `load_session`, but `None` only when no session is stored. Changes nothing in the store.
- **Raises**: `CredentialStoreError` if the store could not be asked or the entry is damaged
  (`load_session` returns `None` then).

#### `delete_session_strict(group: str) -> bool`
Remove the stored credentials and read back that they are gone. Residue in the insecure `keyrings.alt`
file of another environment is removed too, but not checked.
- **Returns**: `True` when the store accepted a delete and the session is gone when read back. `False`
  when no session was found, or when it is gone although the store reported the delete as failed. Nothing
  is stored afterwards in either case.
- **Raises**: `CredentialStoreError` if the session is still stored or the store could not be asked.

`KeyringStore` has the same two calls as `load_strict(group)` and `delete_strict(group)`. On a
`CredentialStore` subclass that does not implement them they raise `NotImplementedError`.

## Logging

### `pysaka.logging.configure_logging`
Log output is redacted at any nesting depth. A value under one of the keys `access_token`,
`refresh_token`, `token`, `password`, `secret`, `cookie`, `cookies`, `authorization`, `api_key`,
`apikey`, `x-api-key` or `x-goog-api-key` (matched case-insensitively) becomes `***REDACTED***`.
In every string (including the event message) `Bearer` values, bare JWTs, Gemini API keys (`AIza`
plus 35 characters) and `sk-` keys (20 or more characters after the prefix) are replaced the same
way; a key glued to a preceding letter, digit, `_` or `-` (as in `task-...`) is left readable.

## Media Utilities

### `get_media_dimensions(filepath: Path, media_type: str) -> tuple[Optional[int], Optional[int]]`
Extract dimensions from a media file.

- **filepath**: Path to the media file.
- **media_type**: Type of media (`'picture'`, `'video'`, or other).
- **Returns**: Tuple of `(width, height)` or `(None, None)` for non-visual media.

```python
from pathlib import Path
from pysaka.media import get_media_dimensions

# Image
width, height = get_media_dimensions(Path("photo.jpg"), "picture")
# Returns: (1920, 1080)

# Video
width, height = get_media_dimensions(Path("clip.mp4"), "video")
# Returns: (1280, 720)

# Audio (no dimensions)
width, height = get_media_dimensions(Path("voice.m4a"), "voice")
# Returns: (None, None)
```

### `get_image_dimensions(filepath: Path) -> tuple[Optional[int], Optional[int]]`
Extract dimensions from an image file using Pillow.

### `get_video_dimensions(filepath: Path) -> tuple[Optional[int], Optional[int]]`
Extract dimensions from a video file using pymediainfo.

### `get_audio_metadata(filepath: Path, media_type: str) -> dict[str, float | bool | None]`
Extract audio metadata from a video/voice file using pymediainfo.
- **media_type**: `'video'` or `'voice'` (any other type returns the empty result).
- **Returns**: `{"duration": <seconds | None>, "is_muted": <bool | None>}`.
  `duration` is the General-track duration converted from ms to seconds;
  `is_muted` is set only for `'video'` (`True` when the file has no audio track).

## Blog Scrapers

Public blog scrapers for official member blogs. No authentication required.

### `BaseBlogScraper`
Abstract base class for all blog scrapers.

### `NogizakaBlogScraper(session: aiohttp.ClientSession)`
Scraper for Nogizaka46 official blog (www.nogizaka46.com).

### `SakurazakaBlogScraper(session: aiohttp.ClientSession)`
Scraper for Sakurazaka46 official blog (sakurazaka46.com).

### `HinatazakaBlogScraper(session: aiohttp.ClientSession)`
Scraper for Hinatazaka46 official blog (www.hinatazaka46.com).

#### Common Methods
All scrapers implement:

##### `get_members() -> dict[str, str]`
- **Returns**: Dictionary mapping `member_id` to `member_name` for active members. Empty when the site
  answered 200 but no member could be read from the answer (warning `member_list_without_members`), for
  example a maintenance page on Hinatazaka or Sakurazaka: do not take `{}` as "the group has no members".
- **Raises**: `BlogListError` if the list was refused or could not be decoded (on Nogizaka also: has no
  usable `data` list), network errors and timeouts included. Other exceptions pass through as for
  `get_blogs_metadata`.

##### `get_members_with_thumbnails() -> list[MemberInfo]`
- **Returns**: List of `MemberInfo` (id, name, thumbnail_url) for active members. Unlike `get_members`, a
  page the site refused is only logged, so the list can be empty or partial; network errors and timeouts
  propagate as `aiohttp.ClientError` / `asyncio.TimeoutError`.

##### `get_member_birthdays() -> dict[str, str]`
- **Returns**: Dictionary mapping each member's name, exactly as the site writes it, to `"YYYY-MM-DD"`.
  Members whose birthday could not be read are left out. A failed request does not raise: the result is then
  empty (warning `birthdays_unavailable`). Nogizaka's site has been seen answering without data.

##### `get_blogs_metadata(member_id: str, since_date: datetime = None, max_pages: int = 3, member_name: str = None) -> AsyncIterator[BlogEntry]`
Fast metadata-only listing (parses list pages only, **no** detail fetches).
- **member_id**: The member's unique identifier.
- **since_date**: (Optional) Only yield blogs published after this date.
- **max_pages**: Maximum list pages to fetch per member (default 3).
- **member_name**: (Optional) Filter to this member (some sites list "featured"
  blogs from others).
- **Yields**: `BlogEntry` objects with metadata only (`content` is empty). Handle `published_at=None`: a
  post without a readable date is kept.
- **Raises**: `BlogListError` if a list page could not be read, after yielding the entries of the pages
  before it. Network errors and timeouts are included (`reason="network"`).
  An exception of your own session wrapper passes through unchanged unless it is an
  `aiohttp.ClientError` or a timeout, or, in `get_blogs`, a `ValueError` on a post's own page (it counts
  as an unreadable post); cancellation always does.
  Ending without an exception means that the end of the list, `since_date`, `max_pages` or the safety
  cap of 100 pages (logged) was reached. On Hinatazaka and Sakurazaka a page that answers 200 without any
  post entry is taken as the end of the list (info `blog_list_page_without_entries`; on Sakurazaka
  `blog_list_page_without_new_entries` when the page has list boxes but no new post in them), so a page
  served with 200 that is not a list page, such as a maintenance page, cannot be told from the end.

##### `get_blogs(member_id: str, since_date: datetime = None, *, skipped: list[SkippedPost] = None) -> AsyncIterator[BlogEntry]`
Full-content listing (**slow** — fetches detail per blog; for indexing use
`get_blogs_metadata`).
- **member_id**: The member's unique identifier.
- **since_date**: (Optional) Stop when reaching blogs before this date.
- **skipped**: (Optional) A caller-owned list. One `SkippedPost` is appended for each listed post that is
  left out. Use a new list per call; calls on one scraper may run at the same time.
- **Yields**: `BlogEntry` objects for each blog post. A post whose own page was refused, unreadable or gone
  is logged, added to `skipped` and left out; the listing goes on. Handle `published_at=None` here too.
  A Nogizaka row without an ID (`code`) never reaches `skipped`: it cannot be named, so both listings only
  log how many a page had. A page on which no row has one raises `BlogListError` (`"unreadable"`).
- **Raises**: as `get_blogs_metadata`, also when a post's own page meets a network error or a timeout.

```python
skipped: list[SkippedPost] = []
async for entry in scraper.get_blogs(member_id, skipped=skipped):
    store(entry)
to_retry = [post.id for post in skipped if post.reason != "gone"]
```

##### `get_blog_detail(blog_id: str, member_id: str = None) -> BlogEntry`
- **blog_id**: The unique identifier of the blog post.
- **member_id**: (Optional) The member's identifier, used by some scrapers for URL construction.
- **Returns**: A `BlogEntry` with full content.
- **Raises**: `BlogGoneError` if the post was permanently removed (404/410);
  `BlogDetailError` (a subclass of `ValueError`) if its page could not be read (another HTTP status, or a
  page without the content element, e.g. a maintenance page, or on Nogizaka without readable text);
  `ValueError` if not found; network errors and timeouts as `aiohttp.ClientError` / `asyncio.TimeoutError`.

##### `get_blog_detail_metadata(blog_id: str) -> tuple[str | None, datetime | None, str | None]`
- Fetch authoritative `(thumbnail_url, published_at, title)` from a blog's detail
  page — used when list pages have incomplete data.

### `BlogEntry`
Dataclass representing a blog post.

#### Attributes
- **id**: `str` - Unique blog identifier.
- **title**: `str` - Blog post title.
- **content**: `str` - HTML content of the blog.
- **published_at**: `Optional[datetime]` - Publication timestamp (JST); `None` when the site gave no readable date.
- **url**: `str` - Full URL to the blog post.
- **images**: `list[str]` - List of image URLs.
- **member_id**: `str` - Member identifier.
- **member_name**: `str` - Member display name.

### `SkippedPost`
Frozen dataclass: a listed post that `get_blogs` left out.

#### Attributes
- **id**: `str` - Blog identifier.
- **reason**: `str` - `"refused"` or `"unreadable"` (see `BlogDetailError`; may work later), or `"gone"`
  (removed for good, HTTP 404/410).

### `get_scraper(group: Group, session: aiohttp.ClientSession) -> BaseBlogScraper`
Factory function to get the appropriate scraper for a group.

```python
from pysaka.blog import get_scraper
from pysaka import Group

async with aiohttp.ClientSession() as session:
    scraper = get_scraper(Group.HINATAZAKA46, session)
    members = await scraper.get_members()
```

### `MemberInfo`
Dataclass representing a member with profile image.

#### Attributes
- **id**: `str` - Member ID (ct parameter for blogs).
- **name**: `str` - Member name in Japanese.
- **thumbnail_url**: `str` - URL to member's profile image on CDN.

```python
from pysaka.blog import MemberInfo
```

## Exceptions

### `SakaError`
Base exception of pysaka's errors, except `BlogDetailError` and `BlogGoneError` (see their sections).

### `AuthError`
Authentication related errors. Subclass of `SakaError`.

### `ApiError`
API request errors: every failed request other than a lost sign-in. A 404 gives the empty value instead,
unless the method's section says that it raises (see "Errors of the GET methods"). Subclass of
`SakaError`. Also raised by a token refresh that met a network error, a timeout, a 5xx or a 200 whose
body is not JSON: a passing failure to retry, usually not a lost sign-in.

- **status_code**: `Optional[int]` - the HTTP status of the answer; `None` when there was no answer, when
  the SDK rejected the answer itself, and for a failed token refresh other than a 5xx or a 429.

```python
from pysaka import ApiError

try:
    data = await client.fetch_json(session, "/endpoint")
except ApiError as e:
    print(f"API error (status {e.status_code}): {e}")
```

### `RateLimitedError`
Subclass of `ApiError`, raised when the API answers HTTP 429 Too Many Requests.
Raised by `fetch_json` and by every `Client` method built on it (see "Errors of the GET methods"
under `Client`), instead of returning `None`, `[]` or `False`. It is also raised, without a
request being sent, for a timeline request made while the client's timeline cooldown after an
earlier 429 is running (see "Timeline pacing"), and for a token refresh during the cooldown after a
429 on a refresh (see `refresh_access_token`); `retry_after` is then the remaining cooldown.

- **status_code**: `429`.
- **retry_after**: `Optional[float]` - seconds from the `Retry-After` header, or
  `None` when the header is absent, not a number, not finite (`nan`, `inf`) or negative.
  For a request refused during one of these cooldowns it is always set: the remaining seconds.

```python
import asyncio

from pysaka import RateLimitedError

try:
    members = await client.get_members(session, group_id)
except RateLimitedError as e:
    # Back off; retry_after is None when the server sent no usable header
    await asyncio.sleep(e.retry_after or 60)
```

### `BlogListError`
Subclass of `ApiError`, raised when a blog list or member list could not be read to its end. Entries
already yielded are valid, but the list is not complete: do not record it as such.

- **reason**: `"refused"` (an HTTP status other than 200), `"unreadable"` (an answer whose content could
  not be read) or `"network"` (a network error or a timeout; the original error is `__cause__`).
- **status_code**: `Optional[int]` - the HTTP status; `None` for `"network"`.

```python
from pysaka.blog import BlogListError

ended_without_error = False
try:
    async for entry in scraper.get_blogs_metadata(member_id, max_pages=100):
        store(entry)
    # The end of the list, or a limit (max_pages, the safety cap of 100 pages). On Hinatazaka and
    # Sakurazaka also a page that answered 200 without entries: see get_blogs_metadata.
    ended_without_error = True
except BlogListError as e:
    print(f"List stopped early ({e.reason}, status {e.status_code}); try again later")
```

### `BlogDetailError`
Subclass of `ValueError`, raised by `get_blog_detail` when the post's page answered but could not be read.
It may work later. Import it from `pysaka.blog`.

- **reason**: `"refused"` (an HTTP status other than 200, 404 and 410) or `"unreadable"`.
- **status_code**: `int` - the HTTP status.

### `BlogGoneError`
Raised when a blog post has been permanently removed (HTTP 404/410).

```python
from pysaka.blog import BlogGoneError

try:
    entry = await scraper.get_blog_detail(blog_id)
except BlogGoneError:
    print("Blog post has been removed")
```

### `SessionExpiredError`
Raised when the session has been invalidated server-side (e.g., user logged in from another device).

```python
from pysaka import Client, SessionExpiredError

try:
    await client.refresh_access_token(session)
except SessionExpiredError:
    # Expected scenario - session revoked server-side
    print("Session expired. Please log in again.")
```

### `RefreshFailedError`
Raised when no token refresh path worked: no refresh credentials are configured, or every available
path was refused or failed.
Not raised when the refresh request itself could not be answered (network error, timeout, 429, 5xx or a 200 whose body is not JSON):
that is an `ApiError`. A failed headless browser refresh still raises it, also when it failed because the
PC is offline (a client with only an `auth_dir`, or one whose other credentials were refused).

```python
from pysaka import Client, RefreshFailedError

try:
    await client.refresh_access_token(session)
except RefreshFailedError:
    # Unexpected failure - consider reporting
    print("Refresh failed unexpectedly. Please log in again.")
```

### `StorageFullError`
Subclass of `SakaError`. The drive that holds the output has no space left, or the user's quota is used up
(`ENOSPC`, `EDQUOT`, Windows error 112). Raised instead of the ordinary failure result by
`Client.download_file` (without further attempts) and by the `SyncManager` calls that download media or write
archive or state files. The file being written keeps its previous content and no partial file is left; the
original `OSError` is `__cause__`. Free space, then sync again. `archive_account_profile` and the profile-image
step of `sync_member` are best-effort and only log it.

```python
from pysaka import StorageFullError

try:
    await manager.process_media_queue(session, queue)
except StorageFullError:
    print("The drive is full.")
```

### `NoSecureKeyringError`
Subclass of `SakaError`. Raised by `TokenManager` / `get_token_manager` /
`KeyringStore` when no secure OS keyring backend is available and the insecure
plaintext fallback has not been opted in (headless/CI/container hosts, or a
locked Secret Service). Opt in via `allow_plaintext_fallback=True` or the
`PYSAKA_ALLOW_PLAINTEXT_KEYRING` environment variable, or install the
`pysaka[headless]` extra and handle the exception.

```python
from pysaka.credentials import get_token_manager, NoSecureKeyringError

try:
    tm = get_token_manager()
except NoSecureKeyringError:
    # No secure keyring (e.g. server/container). Opt in explicitly if acceptable:
    tm = get_token_manager(allow_plaintext_fallback=True)
```

### `CredentialStoreError`
Subclass of `SakaError` (import it from `pysaka.credentials`), raised by the strict credential calls. It
holds no credential data and not the store's own error text.

- **reason**: `"unavailable"` (the store could not be asked), `"unreadable"` (the entry is damaged) or
  `"not_deleted"` (the entry is still there).
- **error_type**: `Optional[str]` - type name of the underlying error.

## Enums

### `Group`
- `Group.NOGIZAKA46`
- `Group.SAKURAZAKA46`
- `Group.HINATAZAKA46`
- `Group.YODEL`

## Configuration

### `GROUP_CONFIG`
Dictionary containing group-specific configuration including `display_name` for localized folder names.

```python
from pysaka.client import GROUP_CONFIG, Group

config = GROUP_CONFIG[Group.HINATAZAKA46]
print(config["display_name"])  # "日向坂46"
```

### Environment variables

| Variable | Effect |
|----------|--------|
| `HAKO_ENV` | `development` (default): pretty console logs. `production`: JSON logs with secret redaction. |
| `PYSAKA_ALLOW_PLAINTEXT_KEYRING` | Truthy (`1`/`true`/`yes`/`on`) opts in to the insecure `keyrings.alt` plaintext fallback when no secure keyring backend exists (see `NoSecureKeyringError`). Off by default. Requires the `pysaka[headless]` extra. |
| `PYSAKA_BROWSER_CHANNEL` | System browser channel (e.g. `chrome`, `msedge`) for `refresh_token_headless`. When set, the silent refresh drives the installed browser and never downloads Chromium at runtime. |
