# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.5.3] - 2027-01-01

### Added
- `SyncManager.save_owed_media(queue)`, `load_owed_media()` and
  `clear_owed_media()`: keep the media queue on disk (`media_owed.json` in the
  output directory), so that a run that stopped while downloading can finish
  those files first next time. `load_owed_media` returns the downloadable
  `items`, the `expired_items` (still owed) and `complete`; build a
  `MediaCursorTracker` from both lists, and only when `complete` is true (it is
  false when the list may no longer hold every file that holds a cursor back).
  Call `clear_owed_media` before the next `sync_member`. Files already on disk
  and bad entries are left out and counted. The file holds signed media URLs.
  See `docs/API.md`.
- `pysaka.url_lifetime_seconds(url)`: the seconds until a signed URL's
  `Expires`, or `None` when it has none.
- `pysaka.StorageFullError` (a subclass of `SakaError`), raised when the drive
  that holds the output is full or the user's quota is used up. The original
  `OSError` is `__cause__`.
- `BrowserAuth.login(..., on_failure=callback)`: when a login does not finish,
  `callback` gets `"offline"`, `"closed"`, `"timeout"` or `"error"` before
  `None` is returned. A window closed while the sign-in page is still loading
  gives `"closed"`, not `"offline"`. Without it, `login` returns `None` as before.
- `pysaka.MediaCursorTracker`: moves a member's cursor forward as the media that
  held it arrives, so the next sync no longer reads that stretch of the history
  again. Create one from the whole media queue after the `sync_member` calls and
  call `settle(chunk)` after each `process_media_queue` call. The cursor stops at
  the oldest message whose file is neither on disk nor given up, and never passes
  a message that failed to normalize. Without a tracker the cursor behaves as
  before. A held member's entry in `sync_state.json` has the new optional key
  `media_hold_release_ts` (also the keyword `release_ts=` of
  `SyncManager.update_sync_state`); older versions ignore it.

### Changed
- `Client.download_file` now returns `False` when the folder of the file cannot
  be created (e.g. a file is in its place). Before, the `OSError` was raised and
  ended the whole `process_media_queue` call. A full drive still raises.
- **Breaking:** a full drive now raises `StorageFullError`. Before,
  `Client.download_file` retried and returned `False`, and archive or state
  writes returned `False` (so `SyncManager.sync_member` returned 0 and
  `save_sync_state` returned `False`). `download_message_media`, `sync_member`,
  `sync_letters`, `backfill_past_messages`, `process_media_queue` and the other
  `SyncManager` calls that write let it through; catch it, free space and sync
  again. Every other failure behaves as before.
- `SyncManager.process_media_queue` now lets every item finish and saves the
  state before it raises an error of one item.
- `Client.get_messages` now sends a timeline page again when it fails with a
  network error, a timeout or a 5xx: up to 3 tries, 2 s and then 4 s apart.
  Before, the first such failure raised `ApiError`; now it is raised after the
  last try. It still never returns a partial timeline.
- `Client.download_file` now streams the body to the `*.part` file instead of
  holding the whole file in memory. A request fails after 30 s without a
  connection or 60 s without a byte (then retried as before) and has no total
  time limit; before, the session's timeout applied, which by default cut off
  any download after 5 minutes. The response must support
  `content.iter_chunked`; code that fakes the session in tests and only provides
  `read()` needs updating.
- Downloaded media and archive and state files are now fsynced before they are
  renamed into place, so a power cut cannot leave a short file behind a finished
  name. A file system that does not support fsync is written to without it.
- Downloads that run at the same time for one path now each write their own
  temp file (`<name>.part`, then `<name>.<hex>.part`), so one can no longer
  damage or remove the other's file.
- `SyncManager.update_sync_state` called without `release_ts` removes an
  existing hold (`media_hold_release_ts`) of that member.
- The `item_callback` of `SyncManager.process_media_queue` is not called for an
  item that ends in `StorageFullError`. Before, a full drive was an ordinary
  failure and gave `False`.
- `SyncManager.reconcile_member_media` raises `StorageFullError` on a full drive.
  Before, it counted the file as `failed`.

### Fixed
- `Client.get_messages` no longer misses a message that has exactly the
  timestamp of `since_ts` but is on the next page. Before, paging stopped at the
  first page whose oldest message had that timestamp; now it reads on, which can
  take one more request.

## [0.5.2] - 2027-01-01

### Removed
- **Breaking:** the `platform` argument of `Client` and its `"android"` request
  profile, together with the `platform` attribute and the `mobile_api_base`
  entries of `GROUP_CONFIG`. The client now always talks to the web API with the
  web headers, which is what `platform="web"` (the default) already did. Code
  that passed `platform=` must drop the argument.

### Changed
- The source distribution no longer contains `docs/`, `tests/`, `scripts/` or
  the repository's tooling files; it holds the package, the README, the
  changelog and the licence.

## [0.5.1] - 2026-12-30

### Added
- `pysaka.MediaRun` (also `pysaka.manager.MediaRun`), the keyword `run=` of
  `SyncManager.process_media_queue` and `SyncManager.settle_media_run(run)`:
  a media file that keeps answering 403 can now be given up. Create one
  `MediaRun()` per `SyncManager` and sync (it takes no arguments; never pass
  one run to two managers), pass it to every `process_media_queue` call of
  that sync and settle it once at the end. A file that `sync_member` queued
  and whose download ended on 403 is held in the run; the settle counts one
  failed try for it (reason `http_403`, the rule of `given_up_media`: 5
  tries, 20 hours apart) only when the same run downloaded at least one file
  and the held file is still missing at the settle. Before, a 403 was never
  counted, so such a file was asked for at every sync for ever. Without
  `run=` that is still so, and a run that is not settled counts nothing.
- `Client.take_unavailable_reason(path, include_conditional=True)` also
  answers `http_403` after a download whose last answer was 403. Without the
  keyword the answer is unchanged (`None` after a 403).

### Changed
- With `run=`, `SyncManager.process_media_queue` calls
  `Client.take_unavailable_reason(path, include_conditional=True)`. A
  hand-written stand-in for `Client` that drives a `SyncManager` with a run
  must accept that keyword. Without `run=` the call is unchanged.
- `Client.get_messages` no longer refreshes the token and asks again when the
  first page comes back without data (a 404, for example a closed room, or an
  empty object). Before, that page started one token refresh and a second
  request, so a closed room could raise `SessionExpiredError` or
  `RefreshFailedError` (always `RefreshFailedError` for a client that holds
  only an access token). The page is asked for once and the result is what
  the old code gave when the second request came back without data too: `[]`
  with a cursor, `ApiError` without. (When the second request would have
  brought rows, the old code returned them.) A page answered with 401 is
  still refreshed and asked for again.

## [0.5.0] - 2026-12-29

### Added
- `SyncManager.sync_state_problem`: `None` after a normal load, `"unreadable"`
  when `sync_state.json` could not be read (locked, or on a drive that is not
  ready) and `"corrupt"` when it was damaged and has been set aside.
- `pysaka.client.REFRESH_UNSETTLED_SECONDS` (30 minutes): how long a token
  refresh that got no answer is remembered.
- `pysaka.blog.BlogListError` (a subclass of `ApiError`): raised by the blog
  scrapers when a blog or member list could not be read to its end. `reason`
  is `"refused"`, `"unreadable"` or `"network"`; for `"network"` the
  `status_code` is `None` and the original error is the `__cause__`.
- `pysaka.blog.BlogDetailError` (a subclass of `ValueError`): raised by
  `get_blog_detail` for a page that answered but could not be read. `reason`
  is `"refused"` or `"unreadable"`, with the `status_code`.
- `pysaka.blog.SkippedPost(id, reason)` and the keyword `skipped=` of the
  scrapers' `get_blogs`: posts left out of a listing are appended to the
  caller's list, with `reason` `"refused"`, `"unreadable"` or `"gone"` (the
  post's page answered 404 or 410).
- `TokenManager.load_session_strict` and `delete_session_strict`
  (`KeyringStore.load_strict` / `delete_strict`), with
  `pysaka.credentials.CredentialStoreError` (`reason` `"unavailable"`,
  `"unreadable"` or `"not_deleted"`). They tell "no entry" from "the store
  could not be read"; `load_session` still answers `None` for both, and
  `delete_session` reports nothing.
- `SyncManager.given_up_media()`: the media files that were given up and are
  still missing (see Changed). It reads from disk, so call it off the event
  loop. `SyncManager.prepare_messages` takes an optional `given_up=()`.
- `Client.take_unavailable_reason(path)`: why the last download of that file
  was refused (`http_404`, `http_410` or a refusal code), once.
- `pysaka.config.MEDIA_GIVE_UP_TRIES` (5) and `MEDIA_GIVE_UP_INTERVAL`
  (20 hours); `pysaka.client.REFRESH_429_COOLDOWN` (60 seconds) and
  `REFRESH_429_MAX_COOLDOWN` (15 minutes).

### Changed
- **Breaking:** `Client.refresh_access_token` and `Client.refresh_if_needed`
  now raise `ApiError` (`RateLimitedError` for HTTP 429) when the refresh meets
  a network error, a timeout, a 5xx or a 200 whose body cannot be parsed as
  JSON, and they try no other refresh path after it (an empty 200 body is
  taken as a refusal: the next path is tried). Before, they went on to the
  cookies, started a hidden browser and then raised `RefreshFailedError`
  ("please log in again") although the session was still good. A 5xx and a 429 carry
  their `status_code`, the others have none; a network error or a timeout is
  the `__cause__`, a body that is not JSON is not kept. Migration: callers
  that catch only `AuthError` (or its two subclasses) around a refresh must
  also catch `ApiError`, keep the session, and try again later.
- When a refresh got no answer (an `ApiError` other than a 429 or a connection
  that was never made, or a cancellation while the request was out) and a later
  refresh with the same credential, from any `Client` in the process, is told
  within `REFRESH_UNSETTLED_SECONDS` that the session ended, the headless
  browser is tried once (if `auth_dir` exists) before `SessionExpiredError` is
  raised. The lost answer may have carried a new session cookie.
- **Breaking:** `Client.fetch_json` returns `None` only for a 404. A refusal
  (another 4xx, a lasting 401), a network error, a timeout, a body that cannot
  be parsed and a 200 whose body is `null` now raise `ApiError`
  (`RateLimitedError` for a 429). `status_code` is the HTTP status of the
  answer, also when its body could not be parsed, and `None` for a network
  error or a timeout (kept as `__cause__`). Migration: catch `ApiError`
  wherever `None` was taken to mean "failed".
- **Breaking:** `Client.get_groups` raises `ApiError` on every failure, a 404
  included, so `[]` now means "no groups". Before, a refused request also
  gave `[]`. The error for a 404 or for an answer that is not a list has no
  `status_code`. Migration: code that took an empty list for a failure
  (`if not groups:`) must catch `ApiError`.
- **Breaking:** `Client.get_members`, `get_messages`, `get_news`, `get_tags`,
  `get_fc_contents`, `get_organizations`, `get_products`, `get_profile`,
  `get_account`, `get_letters`, `get_past_messages`,
  `get_subscription_streak` and `mark_group_read` raise `ApiError` when the
  request is refused or fails. Of the failures, only a 404 still gives their
  empty value (`get_messages` without a cursor raises for a 404 too). A 200
  answer without entries gives it as before, and so does one without the
  expected list for the calls that read a named list (`get_news`, `get_tags`,
  `get_fc_contents`, `get_organizations`, `get_products`, `get_letters`,
  `get_past_messages`).
  `Client.get_member` returns `None` for a 4xx other than 401 and 429 and for
  a 200 it cannot read, and raises for a lasting 401, a 5xx, a network error
  and a timeout. Migration: catch `ApiError` wherever the empty value was
  taken to mean "failed".
- **Breaking:** `Client.post_json`, `add_favorite`, `delete_json` and
  `remove_favorite` return `None` / `False` only for a 404 and raise
  `ApiError` otherwise (`RateLimitedError` for a 429). Before, a refusal
  gave `None` (`post_json`) or `False` (`add_favorite`) and a timeout came
  out as `asyncio.TimeoutError`, and `delete_json` and `remove_favorite`
  returned `False` for every failure, a network error, a timeout and a 5xx
  included.
  `post_json` gives the body of a 201 and `{}` for a 204, which used to read
  as failures. Migration: catch `ApiError` around these calls; `None` /
  `False` now only means "not there".
- **Breaking:** the blog scrapers' `get_blogs_metadata`, `get_blogs` and
  `get_members` raise `BlogListError` for a refused page, an answer that
  cannot be decoded (on Nogizaka also one without its `data` list), a network
  error or a timeout, after the entries read so far. Before, a refused page
  ended a listing without an exception and `get_members` returned `{}`, so a
  refusal read as "the end" or "nobody", and network errors and timeouts came
  out as `aiohttp.ClientError` / `asyncio.TimeoutError`. Migration: catch
  `BlogListError` (move what your handlers for those two did to it) and do not
  record a list as complete when it was raised; with `get_blogs`, also look
  at `skipped`, because a post whose own page was refused is left out without
  an exception. One limit remains on Hinatazaka and Sakurazaka: a page that
  answers 200 without any post entry (a maintenance page, for example) ends
  the listing like the real end, and `get_members` returns `{}` for a page
  without a member (on Nogizaka: for a list without a named active member).
  Both are logged (`blog_list_page_without_entries` or, on Sakurazaka,
  `blog_list_page_without_new_entries`; `member_list_without_members`); do
  not take `{}` as "the group has no members". Handlers for `aiohttp.ClientError` and
  `asyncio.TimeoutError` around these three calls no longer match. Any
  other exception from a caller's own session passes through unchanged, and
  so does cancellation; the one exception is a `ValueError` on a post's own
  page in `get_blogs`, which counts as an unreadable post.
- **Breaking:** `get_blog_detail` raises `BlogDetailError` for every page that
  answered but could not be read. Hinatazaka and Sakurazaka used to return an
  empty post for a page without content; Nogizaka read an answer without a
  `data` list as "not found". Migration: catch `BlogDetailError` before
  `ValueError` (it is one) and try the post again later. "Not found" stays a
  plain `ValueError`, and network errors and timeouts are still raised as
  they come, so keep those handlers there.
- Nogizaka listings: a post whose date is `null` or cannot be parsed is kept
  with `published_at=None` (handle `None` when sorting or formatting); a post
  without readable text is a `SkippedPost` in `get_blogs`, not an empty post;
  rows without a `code` are passed over with one log line per page, and a page
  that has only such rows raises `BlogListError("unreadable")`. `title`,
  `url`, `member_id` and `member_name` are `""` where the API sends `null`
  (they were `None`), and a number there becomes text.
- `SyncManager.sync_member` gives up on a media file that is gone for good.
  A file that answers 404 or 410, or whose address is refused, is counted;
  after `MEDIA_GIVE_UP_TRIES` tries at least `MEDIA_GIVE_UP_INTERVAL` apart
  it is recorded in `sync_state.json` and no longer holds the cursor. Before,
  one such file held the cursor for good. A file given up because its address
  was refused is asked for again when the message comes back with one that is
  accepted; one given up for a 404, a 410 or a refused redirect is not
  (`reconcile_member_media` still tries it).
  `SyncManager.process_media_queue` counts the tries and saves
  `sync_state.json` once when a count changed; pass queue items on unchanged
  (they carry a new key, `state_key`).
- **Breaking:** `SyncManager.process_media_queue` calls
  `Client.take_unavailable_reason(path)` after a failed download. Migration:
  a hand-written stand-in for `Client` that drives a `SyncManager` needs that
  method; returning `None` is enough.
- After a 429 on a token refresh, `Client.refresh_access_token` (and every
  request that needs a refresh) raises `RateLimitedError` without sending a
  request until the wait is over: the server's `Retry-After`, at most
  `REFRESH_429_MAX_COOLDOWN`, or `REFRESH_429_COOLDOWN` when it gives none.
  Keep the credentials and wait `retry_after` seconds.
- `KeyringStore` and `TokenManager`: while the test of the keyring backend
  keeps failing, only the first failure in a row logs the "Default keyring
  backend seems broken" warning and the two "no secure backend" errors; the
  repeats log the same text at debug, so a caller that retries during an
  outage no longer fills its log. The first success after such a run logs
  `saka.cred.keyring_available_again` (info, `failed_attempts`). The
  plaintext fallback's own lines are logged every time, as before, and what
  is raised is unchanged.

### Fixed
- `SyncManager` no longer replaces a `sync_state.json` it could not read with
  an empty one. A file that is locked, or on a drive that is not ready, is
  retried and then left alone (saves are refused); a damaged one is renamed to
  `sync_state.json.corrupt-<UTC timestamp>`.
- `SyncManager.sync_member` renames an unreadable `messages.json` to
  `messages.json.corrupt-<UTC timestamp>` before it writes the rebuilt archive
  (at most five copies are kept). Before, the damaged file was overwritten.
- The automatic Chromium download in `BrowserAuth.refresh_token_headless` no
  longer blocks the event loop, and a failed download is reported as failed.
  It is stopped after 15 minutes and not resumed; on a slow line, install
  Chromium yourself first (see `auto_install` in `docs/API.md`).

### Security
- `BrowserAuth` and the token refresh no longer log file paths, URLs that can
  carry sign-in data, or the error text of Playwright or the credential store,
  only the error type and a reason. The body of a 400 answer to a token
  refresh is no longer logged, only its status and length.

## [0.4.10] - 2026-12-16

### Fixed
- `SyncManager.sync_member` no longer rewrites the member's `messages.json`
  when a sync brings nothing new or changed. Before, every sync rewrote it with
  only a new `exported_at` (the inclusive cursor re-reads the newest message),
  so its modification time changed and readers that key on it (such as an HTTP
  `ETag` built from the file's stat) treated the archive as new content. Its
  `exported_at` now records the last change to the archive, not the last sync.

## [0.4.9] - 2026-11-26

### Added
- `pysaka.net_policy`: `as_int_id`, `is_contained` (with `strict=True` for
  files), `media_url_refusal` and `secure_media_url`, the checks the SDK now
  applies to server ids and media URLs.

### Changed
- `Client.get_messages` drops timeline rows whose `id` is not an integer (or
  its ASCII digits) and logs `Timeline ids refused` with the count (also when a
  later page fails); every returned row's `id` is an `int`. Before, such rows
  were returned with their raw ids, so a string id reached file names, and a
  page mixing them with integer ids raised `TypeError` or `KeyError`. The
  page's oldest timestamp (progress callback, cursor stop) comes from its last
  kept row, so a non-dict or refused last row no longer crashes or moves the
  cursor. On full and incremental fetches alike, a page with rows but none
  usable now raises `ApiError`.
- `SyncManager.sync_member`, `backfill_past_messages` and `sync_letters`
  return 0 without touching the disk when the group or member `id` is not an
  integer (`Room ids refused`); numeric-string ids are used as `int`.
  `room_archive_complete` returns False for such a group.
- `SyncManager.prepare_messages` drops rows whose `id` is not an integer: they
  are not queued, stored or checked on disk and no longer hold the cursor
  (`earliest_failed_ts` ignores them); logged as `Messages refused`. A media
  path that would leave the member folder is dropped the same way.
- `SyncManager.process_media_queue` refuses items whose `path` is not a `Path` or `str`
  or not strictly inside the manager's `output_dir` (not downloaded,
  `item_callback(False)`, one `Media items refused` warning per `reason`:
  `bad_path` or `outside_output_dir`). `SyncManager.scan_member_media` lists a
  `media_file` that is not a string or is not strictly inside `output_dir`
  under `unresolved`.

### Security
- `Client.download_file` refuses media URLs that are not public web addresses
  (other schemes, IP literals, local names, non-default ports, user info) with
  `Download refused` and sends no request; `http://` is fetched as `https://`.
  Redirects are followed by hand (at most 3), each target checked the same way;
  a refused redirect is not retried and leaves no `.part` file. Before,
  aiohttp followed up to 10 redirects unchecked.
- The log redaction processor also redacts `api_key`, `apikey`, `x-api-key`
  and `x-goog-api-key` values and Gemini (`AIza...`) and `sk-...` key shapes in
  free text.

### Fixed
- `NogizakaBlogScraper` entries built from the blog API (`_parse_blog_from_api`)
  put the API's main image `img` into `BlogEntry.images` as the raw value, often
  a relative `/files/...` path, and listed it twice when the post body also
  contained it. Now it is made absolute on `https://www.nogizaka46.com` like the
  body images and listed once; a non-string `img` is ignored.

## [0.4.8] - 2026-11-10

### Added
- `SyncManager.backfill_past_messages(..., media_queue=None)` and
  `SyncManager.sync_letters(..., media_queue=None)` can defer their media.
  Before, both always downloaded media inline (pre-subscription message media,
  letter-card images), outside the caller's media queue and progress count.
  With a list, the items are appended to it instead: backfill items use the
  `sync_member` item format; letter items are
  `{"url", "path", "timestamp": None, "media_type": "picture", "kind": "letter"}`
  with no `member_dir`, so `process_media_queue` returns no metadata for them.
  The `past_backfilled_at` flag and the `letters_updated_at` cursor then wait
  for `finalize_deferred_media()`; when nothing had to be queued, the usual
  rules apply at once, as inline. Call each at most once per member before
  finalizing. The default `None` keeps the previous inline behavior.
- `SyncManager.finalize_deferred_media()` applies the usual completion rules to
  the deferred backfills and letter syncs once the caller has downloaded the
  queued files (the letters cursor only moves forward), saves `sync_state` once
  if anything changed, clears the pending set, logs each entry it leaves
  incomplete with the reason, and returns
  `{"backfill_marked", "letters_marked", "still_pending", "saved"}`. Pending
  entries live in memory only, so a run that never calls it leaves the flags
  unset and the next sync retries.
- `SyncManager.process_media_queue(..., item_callback=None)`: an `(ok: bool)`
  callback (sync or async) called once per item, for failures too, so a caller
  can count processed files. `progress_callback` still counts successes only.

### Changed
- `SyncManager.process_media_queue`: a `progress_callback` (or the new
  `item_callback`) that raises is now logged and no longer aborts the queue.
  Before, the exception escaped and the metadata of files already downloaded
  was lost.
- The `Letters synced` log line now carries `cursor` (`advanced`, `unchanged`,
  `held`, `deferred` or `incomplete`) and `missing` instead of only `complete`.

## [0.4.7] - 2026-11-10

### Added
- **Member birthdays.** Blog scrapers can read members' birthdays from the official profile pages (Hinatazaka, Sakurazaka; Nogizaka when its member API answers).

## [0.4.6] - 2026-11-03

### Added
- `Client.timeline_min_interval` (also the `Client(..., timeline_min_interval=0.0)`
  keyword) paces `/groups/{id}/timeline` requests: while above 0, consecutive
  request starts through that client are at least that many seconds apart,
  covering every `get_messages` page, its `order=asc` probe, `mark_group_read`
  and the 401 retry in `fetch_json`, also under concurrent callers. Other
  endpoints and CDN downloads are never paced. Default `0.0` keeps today's
  behavior (no pacing); a negative, NaN or infinite value raises `ValueError`. Set it
  (e.g. `3.0`) for history scans (the timeline was observed to return 429
  after about 170 timeline requests in 5 minutes), and pass `page_delay=0` to
  avoid doubling the pause.
- Timeline fail-fast after HTTP 429, with or without `timeline_min_interval`:
  once a `/groups/{id}/timeline` request returns 429, the `Client` raises
  `RateLimitedError` immediately, without sending, for every further timeline
  request (`get_messages` pages, `mark_group_read`, `fetch_json`, the 401 retry,
  and requests already waiting in the pacing gate), with `retry_after` set to the
  remaining cooldown. The cooldown is the response's `Retry-After` (finite, >= 0,
  at most `pysaka.client.TIMELINE_429_MAX_COOLDOWN` = 900 s) or else
  `pysaka.client.TIMELINE_429_COOLDOWN` (150 s); a later 429 never shortens it.
  It ends by itself, is per client, and other endpoints are unaffected. The new
  read-only `Client.timeline_blocked_remaining` returns the seconds left (`None`
  when not blocked). Before, queued requests kept going out and each got another
  429, so a caller's circuit breaker could not stop them.
- `Client.get_messages(..., page_delay=0.5)` makes the pause between page
  requests configurable (default unchanged).
- `pysaka.roster` (`ROOM_AUTHOR_ID`, `author_id`, `extra_author_ids`,
  `room_author`) and `SyncManager.sync_member(..., ignore_cursor=True)`, which merges a
  member's rows older than the cursor and does not call `on_new_messages` (not
  even for posts that arrived since the last sync). Only messages at or after
  the previous cursor can hold the cursor back: an old message with missing
  media or a failed normalize no longer pins it to that old date.
- `SyncManager.prepare_messages(..., cursor_floor=None)`: when set, only
  messages published at or after it count toward the returned earliest
  failed / pending-media timestamps.
- `SyncManager.extra_room_members(session, group, api_members, messages, name_hints=None)`
  returns the authors of a room's timeline missing from `/groups/{id}/members`
  (earlier lineups, members posting in official rooms) plus member 0 when a
  message has no usable `member_id` (absent, or not an int / decimal string)
  and 0 is not in `api_members`. Sync them with `sync_member` so their messages
  are no longer dropped. Rows that sync skips as empty (non-canceled text with
  no text and no media) do not create an author, so a 1:1 room gets no empty
  member 0 folder.
- `SyncManager.history_scanned`, `mark_history_scanned` and `room_archive_complete`
  let callers re-read each room's whole timeline once (flag in `sync_state.json`
  as `room_<gid>`), recovering messages from authors that earlier versions
  dropped. `room_archive_complete` does not expect the messages sync skips
  (empty text messages that are not canceled).
- `pysaka.utils.CANCELED_STATES`: the server states (`canceled`, `cancelled`) of a
  message the member withdrew. A canceled message now carries `canceled_at`
  (the API's `updated_at`, kept from the first time it was seen; omitted, never
  `null`, while the API row has no `updated_at`).
- Log breadcrumbs for the room-roster and scan decisions, for diagnosing bug
  reports from `debug.log`. `info`: `Extra room members`, `Room history scan
  recorded`, `Stored message turned canceled`. `warning`: unknown extra-author
  names, `Messages with unusable member_id attributed to room author`, `Local
  member block unreadable`, `Member lookup returned a non-object body`; the
  `API rate limited` warning also says why an unusable `Retry-After` was
  ignored (`retry_after_ignored`, `error_type`). `debug`: per-author name
  source, `Room archive complete`, cursor exclusions during a scan, canceled
  skeletons and skipped member 0 calls. Logs carry ids, counts, error types
  and relative `messages/...` folder names; never message text.

### Changed
- `sync_member` assigns messages without `member_id` to member 0 (the room
  itself) instead of no member. `sync_member` and `sync_letters` rename
  `messages/<gid> */<mid> <old name>` to the member's current name instead of
  creating a second folder. If a member or room folder rename fails
  (`OSError`, e.g. a file locked on Windows), `sync_member` and `sync_letters`
  log a warning and return 0 without writing or moving a cursor (before: the
  error escaped `sync_member`).
- `Client.get_member(session, member_id)` now returns `None` when the response
  body is not a JSON object (before: the raw body). It also works for members
  who are no longer in any room's member list (e.g. graduated members who
  posted in an official room).
- **Breaking:** HTTP 429 now raises `RateLimitedError` (a subclass of `ApiError`)
  from every `Client` method built on `fetch_json`: `fetch_json`, `get_groups`,
  `get_members`, `get_messages`, `get_profile`, `get_account`, `get_member`,
  `get_news`, `get_tags`, `get_fc_contents`, `get_organizations`,
  `get_products`, `get_letters`, `get_past_messages`, `get_subscription_streak`
  and `mark_group_read`. Before, they returned their failure value while rate
  limited (`None`, `[]` or `False`), which callers could not tell apart from
  "nothing there". `retry_after` holds the `Retry-After` header in seconds, or
  `None` when it is absent, not a number, not finite or negative. Callers that
  already handle `ApiError` need no change; others should catch
  `RateLimitedError` and back off.
- `SyncManager.save_sync_state()` now returns `True` when `sync_state.json`
  was written and `False` when the write failed (before: always `None`).
  Callers that ignore the result need no change.

### Fixed
- Error logs no longer carry exception text, which could quote message content,
  signed URLs or local paths: `Prepare error`, `Error syncing member`,
  `Failed to update message metadata`, `Unexpected error fetching` and `Message
  media download error` now log `error_type` plus ids. `Error syncing member`
  logs a text-free `origin` (`file:line:function`, `pysaka_frame`, `cause_type`)
  instead of a traceback. Network, timeout and download failures log the
  redacted URL, and the `ApiError` raised for a network error or timeout reads
  `Network error: <ExceptionType>` / `Timeout: <ExceptionType>` instead of
  embedding the exception text. Media probe and file-error logs show
  `parent/name` instead of the absolute path (no user name).
- Renaming a room folder (`messages/<gid> <old room name>`) or a member folder
  (`<mid> <old name>`) left every stored `media_file` pointing into the old
  folder, so the app showed broken media and Verify & Fix re-downloaded into
  the old path, recreating it. `sync_member` and `sync_letters` now rewrite the
  `media_file` values that start with the old folder in the affected
  `messages.json` files, keeping each value's `\` or `/` separators; other
  values and fields are left as they are.
- **Withdrawn messages are now archived instead of dropped**: a canceled text
  message was skipped before (the withdrawal was never recorded) and a canceled
  photo/video lost its archived caption on the next re-fetch. `sync_member` now
  stores canceled messages with `state` and `canceled_at` (the server's
  `updated_at`, first sight), keeping any content captured before the
  withdrawal. A text message with no text and no media in any state other
  than canceled (not only `published`) is still skipped.
- `Client.get_messages` without a cursor (neither `since_ts` nor `since_id`)
  now raises `ApiError` when the first timeline page fails (a 4xx other than
  429, a 401 that persists after the token refresh, or an unexpected error).
  Before, it returned `[]`, which looks like an empty room, so
  `room_archive_complete` passed and a history scan could be recorded as done
  for a room that was never read. With a cursor, a failed first page still
  returns `[]`.
- `Client.get_messages` without a cursor now applies the same end-of-timeline
  checks as with a cursor, and raises `ApiError` instead of returning a
  truncated history when a full page repeats its continuation, a page replays
  already-collected messages, an empty first page carries a continuation, or a
  full last page has no continuation and the `order=asc` probe does not return
  the smallest collected id. Before, these ended pagination and returned the
  pages collected so far (a repeated continuation only logged `Timeline
  pagination stuck without a cursor`). A partial last page, with or without an
  echoed continuation, still ends the timeline normally.
- `SyncManager.mark_history_scanned` logged `Room history scan recorded` even
  when saving `sync_state.json` failed. It now returns `True` when the flag was
  saved, and `False` (with a `Room history scan not saved` warning) when the
  save failed; the flag then stays set in memory only, and the room is scanned
  again after a restart.

## [0.4.5] - 2026-11-03

### Added
- `SyncManager.update_message_fields(messages_file, message_id, fields)` (and the
  blocking `update_message_fields_sync`) update one message under a per-file
  lock, so the edit is not lost to a concurrent sync. A later sync that
  re-fetches the message still replaces its record: fields the API returns
  (e.g. `is_favorite`) are overwritten, and only `width`, `height`,
  `media_duration`, `is_muted` and `media_file` are carried over.
- `SyncManager.sync_member(..., on_new_messages=callback)` reports the messages
  that were not on disk before, with the member's `phone_image`, for
  notifications. Exceptions raised by the callback are logged by type only and
  swallowed.
- `sync_member` now archives the member's list icon, chat icon and call-screen
  image into `profile_images/` with an `index.json` history
  (`SyncManager.archive_profile_images`). URLs in `index.json` are stored
  without their query string, so CDN signatures are never written to disk. An
  unreadable `index.json` is kept as `index.json.corrupt-<UTC timestamp>` and
  rebuilt, with a warning logged.
- `SyncManager.backfill_past_messages(session, group, member)` adds the room's
  pre-subscription messages and their media once per member, without moving the
  cursor.
- `SyncManager.sync_letters(session, group, member)` archives the account's sent
  letters (text + letter-card image) into `letters.json` and `letters/`, with
  its own `letters_updated_at` cursor; works for expired subscriptions. A
  missing `letters.json` triggers a full refetch, and an unreadable one is kept
  as `letters.json.corrupt-<UTC timestamp>` and rebuilt in the same call. When
  a complete fetch returns letters but none to this member, an empty
  `letters.json` is written so the cursor persists instead of the whole room
  being refetched on every call.
- `Client.get_past_messages(..., strict=True)` returns None on a failed request,
  or on a response whose `messages` is missing or not a list, instead of `[]`.
  The default (`strict=False`) is unchanged and typed as `list[dict]`; only
  `strict=True` is typed `Optional[list[dict]]`.
- `member_info` passed to `on_new_messages` has `initial_sync`, True when the
  member's `messages.json` was created by that sync (the callback then gets the
  whole fetched history); ignore those calls when sending notifications.
- `SyncManager.archive_account_profile(session)` stores the account's own
  nickname and avatar (with avatar history) under `account/`; other profile
  fields (birthday, sex, region, FC accounts) are not stored. An unreadable
  `account/profile.json` is kept as `profile.json.corrupt-<UTC timestamp>` and
  rebuilt.

### Fixed
- `Client.download_file` failure logs no longer include the signed query string of
  the media URL, nor any `user:password@` in it (only scheme, host, port and
  path), nor exception text that may embed it.
- `Client.get_messages`: when the `order=asc` probe does not confirm the start of
  the timeline, the `ApiError` text and a `Timeline start probe rejected` warning
  now include the probed first id and the oldest collected id, so a room that
  stops syncing can be diagnosed.
- **A favorite (or any local `messages.json` edit) made while a sync was writing
  the same file could drop the newly synced messages permanently**, because the
  cursor had already advanced past them. `sync_member` and
  `update_message_metadata` now merge under the same per-file lock as
  `update_message_fields`.
- `SyncManager.update_sync_state` keeps keys it does not own in the member's
  entry (such as `past_backfilled_at`) instead of replacing the whole entry;
  corrupt-file or count-mismatch recovery clears `past_backfilled_at` so
  `backfill_past_messages` merges the pre-subscription messages again.
- `Client.get_messages` no longer raises `ApiError` forever for a room whose
  whole history is an exact multiple of 200 messages: a full last page without a
  continuation is accepted when an `order=asc` probe returns the smallest id
  collected, i.e. the room's first message.

## [0.4.4] - 2026-11-02

### Fixed
- `Client.get_messages` no longer raises `ApiError` when the timeline ends on a
  partial page (fewer than a full page of 200 messages; no continuation, or one
  echoing its continuation) before reaching the cursor. That is the start of
  the room's timeline, not a gap — e.g. a caller's overlap window subtracted
  from a cursor pinned at the room's oldest message. Since 0.4.3 it raised on
  every sync for such rooms, so `SyncManager` callers never advanced the cursor
  and the room stopped receiving new messages permanently. It now returns the
  messages and logs a `Timeline starts after cursor` warning.
- `Client.get_messages` still fails closed while the cursor is unreached when
  pagination ends on a full page (missing or repeated continuation) or the
  server replays already-collected messages, and this now also applies to a
  legacy `since_id` cursor whose message has not been seen yet (previously it
  returned only the newest pages, letting callers skip older messages).

## [0.4.3] - 2026-07-08

### Added
- `BrowserAuth.refresh_token_headless` accepts a `channel` argument (also read
  from the `PYSAKA_BROWSER_CHANNEL` env var) to drive the user's installed system
  browser (e.g. `"chrome"`, `"msedge"`) for the silent token refresh. When set,
  it tries that channel, falls back to Edge, and never downloads Chromium at
  runtime — the download otherwise spawns a Node subprocess that pops a console
  window inside a packaged GUI app. Unset (the default) preserves the previous
  bundled-Chromium behaviour with `auto_install` as the fallback, so headless
  server usage is unchanged.

### Changed
- **Breaking:** `TokenManager`, `get_token_manager`, and `KeyringStore` now raise
  `NoSecureKeyringError` on hosts with no secure keyring backend (headless / CI /
  container, or a locked Secret Service) instead of silently writing an
  obfuscated plaintext file. **Migration:** opt in with
  `allow_plaintext_fallback=True` or set `PYSAKA_ALLOW_PLAINTEXT_KEYRING=1` (and
  install the `pysaka[headless]` extra) to keep the previous fallback behaviour,
  or handle the exception and prompt for secure storage.
- `SyncManager.scan_member_media` now returns an `error` field
  (`None` / `"manifest_missing"` / `"manifest_unreadable"` / `"manifest_invalid"`)
  so callers can distinguish an unsynced or corrupt member manifest from a
  fully-present one. Previously an unreadable/missing manifest collapsed into a
  clean-looking empty result that read as "all media present".
- **Breaking:** `Client.refresh_access_token` and `Client.refresh_if_needed` now
  raise `RefreshFailedError` when the token is expired and there is no usable
  refresh path (no `refresh_token`/cookies/`auth_dir`), instead of returning
  `False`. An unrefreshable session now surfaces as an auth error a caller can act
  on rather than silently yielding empty results. **Migration:** proactive-refresh
  callers should catch `RefreshFailedError` in addition to `SessionExpiredError`.

### Fixed
- **Data loss:** `SyncManager` no longer truncates a member's message history
  during recovery. A readable-but-short or corrupt `messages.json` is now rebuilt
  from the member's TRUE full history (fetched from the API, bypassing the
  incremental `prefetched_messages` window) and merged add-only, instead of being
  overwritten with just the incremental window.
- **Data loss:** locally-derived media metadata (`width`, `height`,
  `media_duration`, `is_muted`, and the `media_file` pointer) is now preserved
  across re-syncs. These fields — which the message API never returns — were
  dropped on every re-sync's whole-object upsert; `media_file` in particular is
  now inherited so a withdrawn post (state `canceled`, URL stripped) keeps its
  already-downloaded media reachable instead of orphaning the file.
- `Client.refresh_access_token` is now single-flight: concurrent 401s no longer
  each `POST /update_token` with the same soon-to-be-rotated cookie, and the
  rotated cookie is persisted before the next request uses it.
- `get_messages` also fails closed on a continuation gap detected *before* the
  cursor is reached (in addition to the incomplete-pagination guard), so a
  partial timeline can no longer advance the caller's cursor past unfetched
  messages.
- A failed legacy-credential migration is now surfaced (raises) instead of
  returning the credential as if migrated, and corrupt/undecodable stored data
  logs a greppable `saka.cred.load_failed` id distinct from the never-stored case.
- Blog sync skips an individual deleted blog post (`BlogGoneError`) instead of
  aborting the whole member's backfill.
- `Client.refresh_access_token` now refreshes a server-revoked-but-unexpired token
  instead of early-exiting on the remaining `exp`, so a rejected token is no longer
  re-sent indefinitely and a consumer's proactive refresh is no longer silently
  no-oped.
- Blog incremental sync no longer permanently skips a second same-day post: a
  date-only list date is now compared at day granularity against the
  time-precision cursor. A date parse failure logs and returns `None` instead of
  fabricating the current time (which had poisoned stored publish dates and the
  cursor), and the page-cap failsafe is applied uniformly across all scrapers,
  logging when it — rather than an empty page — ends pagination.
- Hardened media download and logging: the on-disk media filename is derived from
  a validated integer message id (path-traversal safety), secret redaction now
  recurses nested structures, and the token-refresh error path no longer logs the
  raw response body.

## [0.4.2] - 2026-07-04

### Fixed
- Credentials no longer clobber each other in the OS keyring. Every credential
  (login sessions and stored API keys) was written under a single keyring
  service, separated only by the keyring username; keyring's Windows backend
  routes the newest write to the bare `service` target, so credentials churned
  through one slot and a routine session re-save (e.g. the re-auth around an app
  update or reinstall) could silently wipe a stored API key. Each credential is
  now isolated under its own service (`pysaka:<group>`), and existing credentials
  are transparently migrated on first read so upgrades keep sessions and keys.
- `get_messages` now fails closed on an incomplete timeline pagination. If a
  continuation page fails to fetch (a non-raising error path), or the server
  returns an empty page that still carries a continuation, before the cursor or
  the end of the timeline is reached, it raises instead of returning the partial
  newest-only set — otherwise the caller would advance its timestamp cursor past
  the un-fetched older-but-still-new messages, silently losing them. (An empty
  page with no continuation remains a normal end-of-timeline.)

### Changed
- Messages now record a non-"published" server `state` (e.g. `canceled` — the
  member withdrew the post, which strips its media). `normalize_message` keeps it
  on disk; `scan_member_media` excludes only genuinely-withdrawn states
  (`canceled`) from `unresolved` since a withdrawn post has no media by design
  (not a completeness gap). Any other unexpected non-published state (e.g. a
  transient `processing`) is still surfaced in `unresolved`, so it can't silently
  hide a real gap. Published messages stay lean (no `state` field).
- `SyncManager.scan_member_media` now also reports `unresolved` — a list of
  media-type messages (each `{message_id, media_type, timestamp}`) that have no
  recorded media file because the media URL was absent at sync time (e.g. media
  removed on the server). These were previously skipped entirely, which could let
  a completeness check report "all media present" while such media was genuinely
  missing and unrecoverable.

## [0.4.1] - 2026-07-03

### Fixed
- Sync no longer strands message media when a media download is interrupted: the
  per-member cursor is held behind any message whose media is not yet on disk, and
  `download_file` now writes atomically with validation and retries.

### Added
- `SyncManager.scan_member_media` / `reconcile_member_media` primitives for
  detecting and backfilling missing message media.

## [0.4.0] - 2026-07-01

### Added
- Mobile auth mode: `platform` parameter with an Android header/host profile,
  verified per-group `mobile_api_base`, and `refresh_token` capture from the
  signin response so mobile mode can refresh via `/update_token`.
- Absolute Android purity — in android mode, web session cookies are never used
  for token refresh (refresh_token grant only); web behavior unchanged.
- `mark_group_read()` — opt-in clear of a room's unread count on the server
  (the official app's room-open signal).

### Changed
- Announcements query sends `platform=android` in android mode to match the app.
- Large `messages.json` / metadata writes are offloaded via `asyncio.to_thread`
  so the blocking write + retry no longer stalls the event loop.

### Fixed
- **Data loss:** a failed `messages.json` write no longer advances the sync
  cursor — previously a swallowed write error moved the cursor past messages
  that never hit disk, permanently skipping them on the next sync.
- **Data loss:** a message that fails to normalize no longer lets the cursor
  advance past it; it is re-fetched on the next sync instead of being dropped.
- `fetch_json` now propagates `RefreshFailedError` instead of swallowing it into
  `None`, so a dead session surfaces as a re-login prompt rather than empty data.
- Background sync no longer clears the official app's unread badge; read state is
  now controlled explicitly via the timeline `clear_unread` flag.
- Browser login closes exactly once, so a teardown error can no longer discard a
  fully successful login (previously `login()` could return `None` on success).
- Infinite retry loop in `get_messages()` when the first page returns `None`.
- `SessionExpiredError` / `RefreshFailedError` propagate from `delete_json`
  instead of being swallowed into `return False`.

### Security
- `sanitize_name()` strips path-traversal sequences (`..`, `/`, `\`), including
  `..` hidden across a control byte; control characters are removed first.
- JWT decoding uses urlsafe base64 with correct padding.

## [0.3.0] - 2026-03-21

### Changed
- **Breaking:** Package renamed from `pyhako`/`pyzaka` to `pysaka`
- Incremental sync now uses timestamp-based cursor instead of message ID
- `get_messages()` accepts `since_ts` parameter for cursor-based fetching
- `sync_member()` accepts `prefetched_messages` for group-level batching
- Integrity check resets on any message count drop (stricter)

### Added
- Log rotation with separate `error.log` file
- Thread name included in structlog output

### Fixed
- Message loss prevented during force-close with atomic temp file writes
- Overly aggressive low-ID message warning removed

## [0.2.0] - 2026-03-15

### Added
- Yodel service with multi-organization support
- `RefreshFailedError` exception and `is_active` single source of truth
- OAuth cookie preservation for Google, Apple, and LINE providers
- `get_token_manager()` singleton factory for credential management
- File handler support and configurable log levels
- API methods for official app feature parity (media duration, is_muted)
- Lazy token refresh to reduce unnecessary API calls
- JWT parsing shared utilities
- `BlogGoneError` for permanently removed blogs (404/410)
- Blog URL normalization and Sakurazaka thumbnail support
- `keyrings.alt` declared as optional dependency for headless environments

### Changed
- Client now uses `get_token_manager()` singleton instead of creating new instances
- Blog `MemberInfo` moved to `base.py` for shared access
- `get_blog_thumbnail` renamed to `get_blog_detail_metadata`
- Removed internal semaphore from `process_media_queue`

### Fixed
- TLS certificate verification enabled on all API calls (removed `ssl=False`)
- Session cookie value no longer logged in plaintext
- Token prefix removed from debug logs to prevent leakage
- Incremental sync correctly handles non-sequential message IDs
- Nogizaka blog content truncation and path issues resolved
- Sakurazaka blog timestamp parsing uses correct `.blog-foot .date` selector
- Sakurazaka `og:title` site suffix stripped during parsing
- Group official accounts excluded from member lists
- Group rename detection prevents duplicate directories
- Dead `max_id is not None` guard removed from sync manager

### Security
- Removed `ssl=False` from all 9 aiohttp API calls — TLS verification now active
- Session cookie values redacted from debug logs
- mypy overrides documented with rationale for remaining suppressions

## [0.1.1] - 2026-01-11

### Added
- Blog backup support with parallel downloading for all three groups
- Media dimension extraction (width/height) for images and videos
- `SessionExpiredError` exception for proper session handling
- `display_name` configuration option
- Git Flow workflow documentation (CONTRIBUTING.md, PR template)

### Changed
- Improved browser mimicry with proper headers (Accept, Accept-Language, Origin, Platform)
- Optimized headless refresh wait condition

### Fixed
- Token refresh now sends `refresh_token: null` to match browser behavior
- Added `x-talk-app-platform` header for correct web token refresh
- Removed Authorization header that caused refresh failures

### Documentation
- Added official Terms of Service links and warnings
- Added blog scraper documentation

## [0.1.0] - 2026-01-11

### Added
- Initial pysaka core library release
- Multi-group support: Hinatazaka46, Nogizaka46, Sakurazaka46
- OAuth browser authentication flow
- Message synchronization with incremental updates
- Media downloading with progress tracking
- Member information and avatar management
- SQLite database for sync state persistence
- Async/await API design
- Comprehensive type hints
- Property-based testing with Hypothesis

### Security
- Secure credential storage via system keyring
- Token refresh without storing plaintext credentials

[Unreleased]: https://github.com/xebjhm/pysaka/compare/v0.5.3...HEAD
[0.5.3]: https://github.com/xebjhm/pysaka/compare/v0.5.2...v0.5.3
[0.5.2]: https://github.com/xebjhm/pysaka/compare/v0.5.1...v0.5.2
[0.5.1]: https://github.com/xebjhm/pysaka/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/xebjhm/pysaka/compare/v0.4.10...v0.5.0
[0.4.10]: https://github.com/xebjhm/pysaka/compare/v0.4.9...v0.4.10
[0.4.9]: https://github.com/xebjhm/pysaka/compare/v0.4.8...v0.4.9
[0.4.8]: https://github.com/xebjhm/pysaka/compare/v0.4.7...v0.4.8
[0.4.7]: https://github.com/xebjhm/pysaka/compare/v0.4.6...v0.4.7
[0.4.6]: https://github.com/xebjhm/pysaka/compare/v0.4.5...v0.4.6
[0.4.5]: https://github.com/xebjhm/pysaka/compare/v0.4.4...v0.4.5
[0.4.4]: https://github.com/xebjhm/pysaka/compare/v0.4.3...v0.4.4
[0.4.3]: https://github.com/xebjhm/pysaka/compare/v0.4.2...v0.4.3
[0.4.2]: https://github.com/xebjhm/pysaka/compare/v0.4.1...v0.4.2
[0.4.1]: https://github.com/xebjhm/pysaka/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/xebjhm/pysaka/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/xebjhm/pysaka/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/xebjhm/pysaka/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/xebjhm/pysaka/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/xebjhm/pysaka/releases/tag/v0.1.0
