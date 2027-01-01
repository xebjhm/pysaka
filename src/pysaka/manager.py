import asyncio
import inspect
import json
import os
import threading
import time
import traceback
import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from stat import S_ISDIR
from typing import Any, Callable, Literal, Optional, TypeVar

import aiofiles
import aiohttp
import structlog

from . import profile_images, roster
from .client import Client, url_lifetime_seconds
from .config import MEDIA_GIVE_UP_INTERVAL, MEDIA_GIVE_UP_TRIES
from .exceptions import (
    RefreshFailedError,
    SessionExpiredError,
    StorageFullError,
    disk_full_raises,
    is_disk_full,
    raise_if_disk_full,
)
from .media import get_audio_metadata, get_media_dimensions
from .net_policy import as_int_id, is_contained, media_url_refusal
from .utils import (
    CANCELED_STATES,
    _normalized_type,
    _short_path,
    fsync_if_supported,
    get_media_extension,
    media_file_is_present,
    normalize_message,
    sanitize_name,
)

logger = structlog.get_logger()

# How many ``<name>.corrupt-<UTC>`` copies of one ``messages.json`` or ``sync_state.json``
# are kept (see ``SyncManager._prune_corrupt_copies``).
_MAX_CORRUPT_COPIES = 5
# Reads of ``sync_state.json`` before it counts as unreadable (antivirus/indexer locks on Windows).
_STATE_READ_ATTEMPTS = 3

# Server states where the member withdrew the post, which legitimately strips its
# media (confirmed via the live timeline probe). ANY OTHER non-"published" state is
# treated as a potential real gap and surfaced in `unresolved`, so completeness is
# never overclaimed on an unexpected/transient state (e.g. "processing").
_MEDIA_STRIPPING_STATES = CANCELED_STATES

T = TypeVar("T")

# One lock per messages.json (or any JSON file updated via _locked_update). Thread
# locks, not asyncio locks: SakaDesk's favorite toggle and the sync write both run
# their file work in worker threads (asyncio.to_thread), which an asyncio.Lock
# would not serialise. In-process only — cross-process writers are excluded by the
# consumer (SakaDesk's DataDirLock).
_FILE_LOCKS: dict[str, threading.Lock] = {}
_FILE_LOCKS_GUARD = threading.Lock()


def _error_origin(exc: BaseException) -> dict[str, str]:
    """Text-free origin of ``exc`` for logging; never includes the exception message.

    ``origin`` is the innermost traceback frame as ``<basename>:<lineno>:<function>``,
    ``pysaka_frame`` the innermost frame whose path has a ``pysaka`` component (same
    format), ``cause_type`` the type name of ``__cause__``. Keys that do not apply are
    omitted. The exception text and traceback can quote message content, so neither is used.
    """

    def label(frame: traceback.FrameSummary) -> str:
        return f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"

    out: dict[str, str] = {}
    frames = traceback.extract_tb(exc.__traceback__)
    if frames:
        out["origin"] = label(frames[-1])
        for frame in reversed(frames):
            if "pysaka" in Path(frame.filename).parts:
                out["pysaka_frame"] = label(frame)
                break
    if exc.__cause__ is not None:
        out["cause_type"] = type(exc.__cause__).__name__
    return out


def _without_exported_at(export: dict[str, Any]) -> dict[str, Any]:
    """``export`` (a ``messages.json`` document) without its ``exported_at`` stamp."""
    return {k: v for k, v in export.items() if k != "exported_at"}


def _is_skipped_empty(msg: dict[str, Any]) -> bool:
    """True for a raw API message that ``prepare_messages`` skips instead of storing.

    A text message with no text and no media (``file``/``thumbnail``) whose state is
    not canceled: these are often system/metadata entries from the subscription. A
    canceled one is a withdrawn message, not metadata, and is kept so the withdrawal
    is recorded.
    """
    return (
        _normalized_type(msg.get("type")) == "text"
        and not msg.get("text")
        and not (msg.get("file") or msg.get("thumbnail"))
        and msg.get("state") not in CANCELED_STATES
    )


def _lock_for(path: Path) -> threading.Lock:
    """Return the process-wide lock for ``path`` (case-normalised on Windows)."""
    key = os.path.normcase(str(path.absolute().resolve()))
    with _FILE_LOCKS_GUARD:
        lock = _FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _FILE_LOCKS[key] = lock
        return lock


@dataclass
class MediaRun:
    """What the media downloads of one sync saw. The caller holds it; the manager keeps no copy.

    Create one per :class:`SyncManager` and sync (never one for two managers),
    pass it as ``run=`` to every :meth:`SyncManager.process_media_queue` call of
    that sync, and give it to :meth:`SyncManager.settle_media_run` of the same
    manager once, after the last call. A file that :meth:`SyncManager.sync_member`
    queued and whose download ended on HTTP 403 is only held here, because a 403
    alone does not tell a file that is gone from a refusal that would meet every
    file. The settle counts each held file that is still missing as one failed
    try when the same run downloaded at least one file. A run that is dropped
    without a settle counts nothing and leaves nothing behind.

    Attributes:
        fetched: Files downloaded during the run. A file that was already on disk
            and an item without a URL do not count.
        held: The queue item of each file held for a 403, by destination path.

    Both start empty and are filled by the manager; they are not constructor
    arguments.
    """

    fetched: int = field(init=False, default=0)
    held: dict[Path, dict[str, Any]] = field(init=False, default_factory=dict)


class MediaCursorTracker:
    """Moves members' cursors forward as the media that held them arrives.

    :meth:`SyncManager.sync_member` holds a member's cursor at the oldest message whose
    media it queued, and stores the value to release it to as
    ``sync_state["<gid>_<mid>"]["media_hold_release_ts"]``. Create one tracker per
    manager and sync, after its last ``sync_member`` call and from its whole media
    queue, then call :meth:`settle` with each part of the queue that
    :meth:`SyncManager.process_media_queue` has worked through. A file that is not in
    ``queue`` cannot hold a cursor, so a tracker made from a part of the queue would
    release too early. Without a tracker the cursor stays held until the next sync.
    """

    def __init__(self, manager: "SyncManager", queue: list[dict[str, Any]]) -> None:
        """Index the timestamps of the queued items by member; does not look at the disk.

        Args:
            manager: The manager whose ``sync_member`` calls filled ``queue``.
            queue: The whole media queue of the sync. Items without ``state_key``
                (not queued by ``sync_member``) are ignored.
        """
        self._manager = manager
        # state_key -> destination path -> oldest timestamp of the items still holding.
        self._holding: dict[str, dict[Path, str]] = {}
        # state_key -> the hold this queue belongs to (see settle).
        self._release_ts: dict[str, Any] = {}
        for item in queue:
            state_key = item.get("state_key")
            if not state_key:
                continue
            timestamp = item.get("timestamp") or ""  # as the cursor block of the sync does
            holding = self._holding.setdefault(state_key, {})
            holding[item["path"]] = min(timestamp, holding.get(item["path"], timestamp))
            self._release_ts[state_key] = (manager.sync_state.get(state_key) or {}).get("media_hold_release_ts")

    def settle(self, processed: list[dict[str, Any]]) -> dict[str, int]:
        """Move the cursors of the members in ``processed`` as far as their media allows.

        A processed item stops holding when its file is on disk, or when it was given
        up (the rule by which the next sync would not queue it either, see
        :meth:`SyncManager.given_up_media`). Every other item keeps holding, also one
        that was not processed yet. The cursor is raised to the oldest timestamp still
        holding, at most to ``media_hold_release_ts``, and never lowered. It is
        inclusive, so the next sync reads the message it stops at again. When nothing
        holds any more, ``media_hold_release_ts`` is removed. An item older than the
        cursor does not hold it (a history scan queues such items).

        Left alone: items without ``state_key``, members without
        ``media_hold_release_ts``, and members whose hold is no longer the one the
        tracker was created with, because another sync replaced it.

        Call it after the metadata of these items was written
        (:meth:`SyncManager.update_message_metadata`), since the next sync may not read
        their messages again. A file held for a 403 is given up by
        :meth:`SyncManager.settle_media_run` only: settle its item again after that.

        It changes ``sync_state`` and saves it once when something changed: call it from
        the event loop, not from a worker thread. It looks at the disk at most once per
        processed item.

        Returns:
            ``{"advanced": n, "released": n, "held": n}``, counting members: cursors
            raised, holds removed, and members of ``processed`` still held.

        Raises:
            StorageFullError: the drive is full when ``sync_state`` is saved; the
                cursors are then moved in memory only.
        """
        manager = self._manager
        touched: dict[str, dict[Path, str]] = {}
        for item in processed:
            state_key = item.get("state_key")
            if not state_key or state_key not in self._holding:
                continue
            holding = touched.setdefault(state_key, self._holding[state_key])
            path = item["path"]
            if path in holding and (media_file_is_present(path) or self._is_given_up(item)):
                del holding[path]

        advanced = released = held = replaced = 0
        for state_key, holding in touched.items():
            entry = dict(manager.sync_state.get(state_key) or {})
            release_ts = entry.get("media_hold_release_ts")
            if not isinstance(release_ts, str):
                continue
            if release_ts != self._release_ts[state_key]:
                replaced += 1  # its media is in another queue
                continue
            cursor = entry.get("last_sync_ts") or ""
            still_holding = [timestamp for timestamp in holding.values() if timestamp >= cursor]
            target = min([release_ts, *still_holding])
            if target > cursor:
                entry["last_sync_ts"] = target
                advanced += 1
            if still_holding:
                held += 1
            else:
                del entry["media_hold_release_ts"]
                released += 1
            manager.sync_state[state_key] = entry
        if replaced:
            logger.debug("media_cursor_skipped", reason="hold_replaced", count=replaced)
        if advanced or released:
            logger.info("media_cursor_settled", advanced=advanced, released=released, held=held)
            manager.save_sync_state()  # logs its own failure; the next sync then reads more again
        return {"advanced": advanced, "released": released, "held": held}

    def _is_given_up(self, item: dict[str, Any]) -> bool:
        """True when the next sync would not queue this item any more, by the rule that sync uses."""
        message_id = item["message_id"]
        row = {"id": message_id, "file": item["url"]}
        return message_id in self._manager._given_up_ids(item["state_key"], [row])


class SyncManager:
    """
    Manages synchronization of messages and media for a specific client.

    Handles state tracking, message fetching, deduplication, and media downloading.
    """

    # The media queue saved for the next run (save_owed_media), inside output_dir.
    OWED_MEDIA_FILE = "media_owed.json"

    def __init__(self, client: Client, output_dir: Path):
        """
        Initialize the SyncManager.

        Args:
            client: Authenticated Client instance.
            output_dir: Directory to store synchronized data.
        """
        self.client = client
        self.output_dir = output_dir
        self.state_file = output_dir / "sync_state.json"
        self.sync_state: dict[str, dict[str, Any]] = {}
        # What went wrong with sync_state.json at the last load (see load_sync_state):
        # None, "unreadable" (saves are refused) or "corrupt" (kept aside, started empty).
        self.sync_state_problem: Optional[Literal["unreadable", "corrupt"]] = None
        # member id -> /members/{id} result for this manager's lifetime (None = unknown)
        self._member_cache: dict[int, Optional[dict[str, Any]]] = {}
        # sync_state key -> deferred completion waiting for finalize_deferred_media:
        # backfill (queued paths, every past message normalized) and letters
        # (missing card paths, newest fetched updated_at). Memory only: a run that
        # never finalizes leaves the flags and cursors unset.
        self._pending_backfill: dict[str, tuple[list[Path], bool]] = {}
        self._pending_letters: dict[str, tuple[list[Path], str]] = {}
        # For the owed media list (save_owed_media). state_key -> (hold mark, the files
        # the hold depends on), as this manager queued them or loaded them whole.
        self._holders: dict[str, tuple[list[Any], set[Path]]] = {}
        # A loaded list was not whole: nothing saved is, until clear_owed_media.
        self._owed_incomplete = False
        self.load_sync_state()

    def load_sync_state(self) -> None:
        """Load synchronization state from JSON file.

        A file that exists but gives no state is never lost to the next save, and
        ``sync_state_problem`` says what happened (None after a good load or when
        there is no file, i.e. opening it raised ``FileNotFoundError``):

        - ``"corrupt"``: it is not a JSON object. It is renamed to
          ``sync_state.json.corrupt-<UTC timestamp>`` and the state starts empty.
        - ``"unreadable"``: reading it failed (any other ``OSError``, tried
          ``_STATE_READ_ATTEMPTS`` times), or renaming a corrupt one did. The state
          is empty in memory and :meth:`save_sync_state` refuses to write until a
          later call of this method succeeds.
        """
        # No exists() check: it also answers False for e.g. a drive that is not ready,
        # and the next save would then replace the stored cursors.
        self.sync_state_problem = None
        kept_as: Optional[str] = None
        for attempt in range(1, _STATE_READ_ATTEMPTS + 1):
            try:
                with open(self.state_file, encoding="utf-8") as f:
                    state = json.load(f)
                if not isinstance(state, dict):
                    raise ValueError("not_an_object")
                self.sync_state = state
                self.sync_state_problem = None  # an earlier attempt may have failed
                return
            except FileNotFoundError:
                self.sync_state_problem = None
                return
            except ValueError as e:
                error_type = type(e).__name__
                try:
                    kept_as = self._move_corrupt_aside(self.state_file).name
                    self.sync_state_problem = "corrupt"
                    self._prune_corrupt_copies(self.state_file)
                except OSError:
                    self.sync_state_problem = "unreadable"
                break
            except OSError as e:
                error_type = type(e).__name__
                self.sync_state_problem = "unreadable"
                if attempt < _STATE_READ_ATTEMPTS:
                    time.sleep(0.05 * attempt)
        self.sync_state = {}
        logger.error(
            "Failed to load sync state",
            file=_short_path(self.state_file),
            error_type=error_type,
            problem=self.sync_state_problem,
            kept_as=kept_as,
        )

    def save_sync_state(self) -> bool:
        """Save synchronization state to JSON file (atomic write).

        Uses a unique temp filename and retries os.replace to handle
        Windows file locking (antivirus, search indexer).

        Returns:
            True when the file was written, False when the write failed or was
            refused because the existing file could not be read
            (``sync_state_problem`` is ``"unreadable"``: writing would replace
            every stored cursor). Both are logged; ``self.sync_state`` in memory
            is unchanged.

        Raises:
            StorageFullError: the drive is full; the file on disk is unchanged.
        """
        if self.sync_state_problem == "unreadable":
            logger.warning("Sync state not saved", file=_short_path(self.state_file), reason="unreadable_at_load")
            return False
        return self._atomic_write_json(self.state_file, self.sync_state)

    @staticmethod
    def _atomic_write_json(target: Path, data: Any, retries: int = 5) -> bool:
        """Write JSON data atomically with retry for Windows file locking.

        Synchronous + blocking (it retries with ``time.sleep``). Callers writing a
        *local* payload from an async path SHOULD offload via ``asyncio.to_thread``
        (see the messages.json / metadata writes). The shared ``sync_state`` writes
        deliberately do NOT offload: callers gather ``sync_member`` across groups, so
        running the mutate+serialize on the single event-loop thread is what keeps
        ``self.sync_state`` race-free — at the cost of a brief loop stall for the
        ``fsync`` of every write (long on a slow drive) and for the rare
        Windows-lock retry. A file system without ``fsync`` support is written to
        without it (:func:`pysaka.utils.fsync_if_supported`).

        Returns True on success, False if the write/replace ultimately failed — so
        callers can avoid advancing persisted state past data that never hit disk.

        Raises:
            StorageFullError: the drive is full (never reported as False). ``target``
                keeps its previous content and the temp file is removed.
        """
        tmp = target.with_suffix(f".{uuid.uuid4().hex[:8]}.tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
                # On disk before the rename, so a power cut cannot leave a short file.
                f.flush()
                fsync_if_supported(f.fileno())

            last_err: Optional[Exception] = None
            for attempt in range(retries):
                try:
                    os.replace(tmp, target)
                    return True
                except OSError as e:
                    if is_disk_full(e):  # not a file lock: waiting does not help
                        raise
                    last_err = e
                    # Brief wait for the file lock to release before retrying.
                    if attempt < retries - 1:
                        time.sleep(0.05 * (attempt + 1))

            logger.error(
                "Failed to write file after retries",
                file=_short_path(target),
                error_type=type(last_err).__name__,
            )
            return False
        except Exception as e:
            raise_if_disk_full(e, "messages" if target.name in ("messages.json", "letters.json") else "state")
            logger.error("Failed to write file", file=_short_path(target), error_type=type(e).__name__)
            return False
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _move_corrupt_aside(path: Path) -> Path:
        """Rename ``path`` to ``<name>.corrupt-<UTC timestamp>`` and return the new path.

        Caller must hold the file's lock (``sync_state.json`` has none: it is read and
        written synchronously, see :meth:`_atomic_write_json`). Raises ``OSError`` if
        the rename fails.
        """
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        aside = path.with_name(f"{path.name}.corrupt-{stamp}")
        path.replace(aside)
        return aside

    @staticmethod
    def _prune_corrupt_copies(path: Path) -> None:
        """Keep at most ``_MAX_CORRUPT_COPIES`` copies made by :meth:`_move_corrupt_aside`.

        The oldest copy always stays (it holds what the first rebuild could not get
        back), then the newest ones. A copy that cannot be deleted is logged and left.
        """
        copies = sorted(path.parent.glob(f"{path.name}.corrupt-*"))
        for copy in copies[1 : -(_MAX_CORRUPT_COPIES - 1)]:
            try:
                copy.unlink()
                logger.info("Old unreadable copy deleted", file=copy.name)
            except OSError as e:
                logger.warning("Old unreadable copy not deleted", file=copy.name, error_type=type(e).__name__)

    @staticmethod
    def _locked_update(
        path: Path,
        mutate: Callable[[Optional[Any]], tuple[Optional[Any], T]],
        *,
        on_corrupt: Literal["raise", "discard", "quarantine", "keep_on_write"] = "raise",
    ) -> tuple[bool, T]:
        """Read-modify-write a JSON file under its process-wide lock.

        Synchronous and blocking — call via ``asyncio.to_thread`` from async code.
        The lock is not re-entrant, so ``mutate`` must not call ``_locked_update``
        (or ``update_message_fields*``) on the same path — it would deadlock.
        ``mutate`` receives the parsed file (``None`` if the file is missing, or if
        it is unreadable and ``on_corrupt`` is not ``"raise"``) and returns
        ``(data, result)``. ``data is None`` means "nothing to write". Every writer
        of a given file must go through this method, otherwise a concurrent
        read-modify-write can overwrite the other's changes.

        ``on_corrupt`` decides what happens to a file that is not valid JSON:
        ``"raise"`` raises ``ValueError``; ``"discard"`` passes ``None`` to
        ``mutate`` and logs nothing (for callers that report the corrupt file
        themselves); ``"quarantine"`` renames it to
        ``<name>.corrupt-<UTC timestamp>`` (kept for inspection), logs a warning
        with the file name and error type, and passes ``None`` to ``mutate``;
        ``"keep_on_write"`` passes ``None`` too, but renames the file the same way
        only once ``mutate`` returned data to write, so it stays in place when
        nothing replaces it. This mode also keeps a file that is valid JSON but not
        an object (passed to ``mutate`` as parsed), puts the file back when the
        write fails, limits the number of copies (:meth:`_prune_corrupt_copies`)
        and logs the renamed file at info level only (for callers that report the
        corrupt file themselves).

        Returns:
            ``(write_ok, result)``. ``write_ok`` is False only when a write was
            attempted and ``_atomic_write_json`` failed.

        Raises:
            ValueError: the file is unreadable JSON and ``on_corrupt`` is ``"raise"``.
            OSError: reading the file, or renaming it aside, failed.
            StorageFullError: the write failed because the drive is full.
        """
        with _lock_for(path):
            current: Optional[Any] = None
            if path.exists():
                try:
                    with open(path, encoding="utf-8") as f:
                        current = json.load(f)
                except ValueError as e:
                    if on_corrupt == "raise":
                        raise
                    if on_corrupt == "quarantine":
                        aside = SyncManager._move_corrupt_aside(path)
                        logger.warning(
                            "Unreadable JSON file kept aside; rebuilding",
                            file=path.name,
                            kept_as=aside.name,
                            error_type=type(e).__name__,
                        )
                    current = None
            data, result = mutate(current)
            if data is None:
                return True, result
            if on_corrupt == "keep_on_write" and not isinstance(current, dict) and path.exists():
                return SyncManager._replace_keeping_corrupt(path, data), result
            return SyncManager._atomic_write_json(path, data), result

    @staticmethod
    def _replace_keeping_corrupt(path: Path, data: Any) -> bool:
        """Write ``data`` to ``path`` after renaming the unreadable file there aside.

        Caller must hold the file's lock. Returns whether the write succeeded; if
        not, the unreadable file is put back. Raises ``OSError``, with nothing
        changed, when it cannot be renamed aside, and ``StorageFullError``, after
        putting the file back, when the drive is full.
        """
        aside = SyncManager._move_corrupt_aside(path)
        wrote = False
        try:
            wrote = SyncManager._atomic_write_json(path, data)
        finally:
            if not wrote:
                try:
                    aside.replace(path)
                except OSError as e:
                    logger.warning(
                        "Unreadable JSON file not put back",
                        file=path.name,
                        kept_as=aside.name,
                        error_type=type(e).__name__,
                    )
        if wrote:
            logger.info("Unreadable JSON file kept aside by the rebuild", file=path.name, kept_as=aside.name)
            SyncManager._prune_corrupt_copies(path)
        return wrote

    @staticmethod
    def update_message_fields_sync(messages_file: Path, message_id: int, fields: dict[str, Any]) -> bool:
        """Set ``fields`` on one message of a ``messages.json``, under the file lock.

        Blocking — for callers already running in a worker thread. From async
        code use :meth:`update_message_fields`. Use one of these instead of reading
        and rewriting the file yourself: the lock keeps a sync running at the same
        moment from losing your change (or you its new messages). It does not
        protect the change from later syncs: a sync that re-fetches this message
        replaces its record with the API's, so a field the API returns (e.g.
        ``is_favorite``) is overwritten and any other field you set is dropped,
        except the ones in ``_LOCAL_DERIVED_FIELDS`` (``width``, ``height``,
        ``media_duration``, ``is_muted``, ``media_file``), which are carried over
        when the fresh record lacks them.

        ``message_id`` is compared as-is with the stored ids, so pass an ``int``
        (a ``str`` never matches).

        Returns:
            True if the message was found and the file was written; False if the
            file is missing, the id is absent, or the write failed.

        Raises:
            ValueError: the file exists but is unreadable JSON.
            OSError: the file exists but could not be read.
        """

        def mutate(current: Optional[Any]) -> tuple[Optional[Any], bool]:
            if not isinstance(current, dict):
                return None, False
            for msg in current.get("messages", []):
                if msg.get("id") == message_id:
                    msg.update(fields)
                    return current, True
            return None, False

        wrote, found = SyncManager._locked_update(messages_file, mutate)
        return found and wrote

    @staticmethod
    async def update_message_fields(messages_file: Path, message_id: int, fields: dict[str, Any]) -> bool:
        """Async form of :meth:`update_message_fields_sync` (runs it in a thread).

        Same return value, ``message_id`` handling and exceptions (``ValueError``
        on unreadable JSON, ``OSError`` on read errors, ``StorageFullError`` on a
        full drive).
        """
        return await asyncio.to_thread(SyncManager.update_message_fields_sync, messages_file, message_id, fields)

    def update_sync_state(
        self,
        group_id: int,
        member_id: int,
        last_msg_id: int,
        count: int,
        last_ts: Optional[str] = None,
        *,
        release_ts: Optional[str] = None,
    ) -> None:
        """
        Update state for a specific member after sync.

        Args:
            group_id: ID of the group/artist.
            member_id: ID of the member.
            last_msg_id: The highest message ID synced (diagnostic only).
            count: Total message count after merge.
            last_ts: The primary cursor: the newest message's published_at timestamp,
                or an older one that the next sync must read again (inclusive).
            release_ts: When queued media lowered ``last_ts``, the value it would have
                had otherwise. Stored as ``media_hold_release_ts`` for
                :class:`MediaCursorTracker`; None removes that key.
        """
        key = f"{group_id}_{member_id}"
        # Merge, don't replace: other features keep their own keys in the entry
        # (e.g. backfill's past_backfilled_at), which a full replace would wipe on
        # every sync.
        entry = dict(self.sync_state.get(key) or {})
        entry.update(
            {
                "last_message_id": last_msg_id,
                "last_sync_ts": last_ts,
                "total_messages": count,
                "last_sync": datetime.now(timezone.utc).isoformat() + "Z",
            }
        )
        if release_ts is None:
            entry.pop("media_hold_release_ts", None)
        else:
            entry["media_hold_release_ts"] = release_ts
        self.sync_state[key] = entry
        self.save_sync_state()

    def update_total_messages(self, group_id: int, member_id: int, count: int) -> None:
        """Update only ``total_messages`` for a member (cursor fields untouched)."""
        key = f"{group_id}_{member_id}"
        entry = dict(self.sync_state.get(key) or {})
        entry["total_messages"] = count
        self.sync_state[key] = entry
        self.save_sync_state()

    def get_last_ts(self, group_id: int, member_id: int) -> Optional[str]:
        """
        Get the last synced timestamp cursor for a member.

        Returns:
            ISO timestamp string or None if never synced.
        """
        key = f"{group_id}_{member_id}"
        state = self.sync_state.get(key)
        if state:
            return state.get("last_sync_ts")
        return None

    def get_last_id(self, group_id: int, member_id: int) -> Optional[int]:
        """Get the last synced message ID (legacy, kept for diagnostics)."""
        key = f"{group_id}_{member_id}"
        state = self.sync_state.get(key)
        if state:
            return state.get("last_message_id")
        return None

    def _unavailable_media(self, state_key: str) -> dict[str, dict[str, Any]]:
        """Records of the failed tries counted for media files, by message id (as text).

        Stored as ``sync_state["<gid>_<mid>"]["unavailable_media"]``; malformed records
        are left out.
        """
        stored = (self.sync_state.get(state_key) or {}).get("unavailable_media")
        if not isinstance(stored, dict):
            return {}
        return {k: v for k, v in stored.items() if as_int_id(k) is not None and isinstance(v, dict)}

    def _given_up_ids(self, state_key: str, messages: list[dict[str, Any]]) -> set[int]:
        """Ids of the messages whose media was given up.

        Left out, so queued again: media given up because its URL was refused, when
        ``messages`` now holds an acceptable URL for it.
        """
        given_up = {
            int(k): str(v.get("reason")) for k, v in self._unavailable_media(state_key).items() if v.get("given_up_at")
        }
        for msg in messages if given_up else ():
            msg_id = as_int_id(msg.get("id")) if isinstance(msg, dict) else None
            reason = given_up.get(msg_id) if msg_id is not None else None
            if msg_id is None or reason is None or reason.startswith(("http_", "redirect_")):
                continue
            if media_url_refusal(msg.get("file") or msg.get("thumbnail")) is None:
                logger.info("Given up media has a new URL", state_key=state_key, message_id=msg_id)
                del given_up[msg_id]
        return set(given_up)

    def _count_unavailable(self, item: dict[str, Any], path: Path, reason: str) -> bool:
        """Count one failed try for a queue item; True when ``sync_state`` changed.

        A try within ``MEDIA_GIVE_UP_INTERVAL`` of the last counted one is not
        counted. The ``MEDIA_GIVE_UP_TRIES``-th one gives the file up. Another reason
        after that (see :meth:`_given_up_ids`) starts a new count.
        """
        state_key, message_id = item["state_key"], item["message_id"]
        entry = self.sync_state.get(state_key)
        if not entry:  # the member's sync did not complete; nothing is held back yet
            return False
        records = self._unavailable_media(state_key)
        previous = records.get(str(message_id)) or {}
        if previous.get("given_up_at"):
            if previous.get("reason") == reason:
                return False
            previous = {}
        now = datetime.now(timezone.utc)
        try:
            last_try = datetime.fromisoformat(previous["last_try_at"])
            tries = int(previous["tries"])
            # abs(): a clock that was set back must not stop the count for good.
            if abs((now - last_try).total_seconds()) < MEDIA_GIVE_UP_INTERVAL:
                return False
        except (KeyError, TypeError, ValueError):  # first try, or a damaged record
            tries = 0
        tries += 1
        given_up = tries >= MEDIA_GIVE_UP_TRIES
        records[str(message_id)] = {
            "reason": reason,
            "tries": tries,
            "last_try_at": now.isoformat(),
            "given_up_at": now.isoformat() if given_up else None,
            "media_type": item.get("media_type"),
            "timestamp": item.get("timestamp"),
            "file": f"{path.parent.name}/{path.name}",
        }
        self.sync_state[state_key] = {**entry, "unavailable_media": records}
        logger.warning(
            "Media given up" if given_up else "Media unavailable",
            state_key=state_key,
            message_id=message_id,
            reason=reason,
            tries=tries,
        )
        return True

    def _forget_unavailable(self, item: dict[str, Any]) -> bool:
        """Drop the record of a queue item that was fetched after all; True when there was one."""
        records = self._unavailable_media(item["state_key"])
        if records.pop(str(item["message_id"]), None) is None:
            return False
        self.sync_state[item["state_key"]] = {**self.sync_state[item["state_key"]], "unavailable_media": records}
        return True

    def given_up_media(self) -> list[dict[str, Any]]:
        """Media files of all rooms that sync stopped asking for, and that are still missing.

        A file is given up after ``MEDIA_GIVE_UP_TRIES`` failed tries, each at least
        ``MEDIA_GIVE_UP_INTERVAL`` seconds after the last (``pysaka.config``), all
        answered with "does not exist" (404, 410) or refused for their URL or for a
        redirect. A try answered with 403 counts too, but only in a sync that
        downloaded at least one file and was settled (:meth:`settle_media_run`).
        From then on the file is not queued again and no longer holds the
        member's cursor; only a file whose own URL was refused is queued again, when
        the message comes back with an acceptable one. The message itself stays archived,
        :meth:`scan_member_media` still lists the file as missing, and
        :meth:`reconcile_member_media` still tries it. A sync state that was deleted
        starts the count over.

        Empty when the sync state was not loaded (``sync_state_problem`` is
        ``"unreadable"``): check that first.

        Blocking (looks at the disk). Returns one dict per file: ``group_id``,
        ``member_id``, ``message_id``, ``media_type``, ``timestamp``, ``reason`` (see
        :meth:`Client.take_unavailable_reason`), ``tries`` and ``given_up_at``.
        """
        result: list[dict[str, Any]] = []
        for state_key in list(self.sync_state):
            gid, _, mid = state_key.partition("_")
            if as_int_id(gid) is None or as_int_id(mid) is None:
                continue  # a room entry, see _room_state_key
            for message_id, record in self._unavailable_media(state_key).items():
                if not record.get("given_up_at"):
                    continue
                folders = (self.output_dir / "messages").glob(f"{gid} */{mid} *")
                if any(media_file_is_present(folder / str(record.get("file"))) for folder in folders):
                    continue  # repaired since
                result.append(
                    {
                        "group_id": int(gid),
                        "member_id": int(mid),
                        "message_id": int(message_id),
                        **{k: record.get(k) for k in ("media_type", "timestamp", "reason", "tries", "given_up_at")},
                    }
                )
        return result

    @staticmethod
    def _room_state_key(group_id: int) -> str:
        # Never collides with "<gid>_<mid>" member keys.
        return f"room_{group_id}"

    def history_scanned(self, group_id: int) -> bool:
        """True once the room's one-time full-history scan has completed.

        Stored as ``sync_state["room_<gid>"]["history_scanned_at"]``; deleting
        ``sync_state.json`` (a force resync) clears it, so the next sync scans again.
        """
        return bool((self.sync_state.get(self._room_state_key(group_id)) or {}).get("history_scanned_at"))

    def mark_history_scanned(self, group_id: int) -> bool:
        """Record that the room's full history is archived (call only after
        :meth:`room_archive_complete` returned True for the scan's timeline).

        Returns:
            True when ``sync_state.json`` was saved. False when the save failed:
            a warning ``Room history scan not saved`` is logged, the flag stays
            set in memory (:meth:`history_scanned` is True for this manager), and
            the room is scanned again after a restart.

        Raises:
            StorageFullError: the drive is full; the flag stays set in memory only.
        """
        key = self._room_state_key(group_id)
        entry = dict(self.sync_state.get(key) or {})
        entry["history_scanned_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.sync_state[key] = entry
        if not self.save_sync_state():
            logger.warning("Room history scan not saved", group_id=group_id)
            return False
        logger.info("Room history scan recorded", group_id=group_id, history_scanned_at=entry["history_scanned_at"])
        return True

    async def room_archive_complete(self, group: dict[str, Any], messages: list[dict[str, Any]]) -> bool:
        """True when every message id in ``messages`` that sync stores is in its author's ``messages.json``.

        Authors are taken with :func:`pysaka.roster.author_id` (member 0 for messages
        without ``member_id``). Messages that sync skips (a text message with no text
        and no media whose state is not canceled), entries without an ``id`` and
        non-dict entries are not expected. A stored ``"messages": null`` counts as
        empty. False when an author's ids are missing, or when a ``messages.json`` is
        unreadable, not a JSON object, or has a ``messages`` value that is not a list
        (a warning with group id, member id and the reason is logged). False
        (``Room ids refused``) when the group id is not an integer. Catches what a
        raised exception would not: a write that failed (``sync_member`` returns 0)
        or a message that failed to normalize.
        """
        return await asyncio.to_thread(self._room_archive_complete_sync, group, messages)

    def _room_archive_complete_sync(self, group: dict[str, Any], messages: list[dict[str, Any]]) -> bool:
        gid = as_int_id(group.get("id"))
        if gid is None:
            logger.warning("Room ids refused", kind="group")
            return False
        wanted: dict[int, set[int]] = {}
        skipped = 0
        for m in messages:
            if not isinstance(m, dict) or m.get("id") is None or _is_skipped_empty(m):
                skipped += 1
                continue
            wanted.setdefault(roster.author_id(m), set()).add(m["id"])
        messages_dir = self.output_dir / "messages"
        group_dirs = list(messages_dir.glob(f"{gid} *")) if messages_dir.exists() else []
        for aid, ids in wanted.items():
            stored: set[Any] = set()
            for group_dir in group_dirs:
                for path in group_dir.glob(f"{aid} */messages.json"):
                    reason: Optional[str] = None
                    error_type: Optional[str] = None
                    try:
                        with open(path, encoding="utf-8") as f:
                            data = json.load(f)
                    except (OSError, ValueError) as e:
                        reason = "unreadable"
                        error_type = type(e).__name__
                    else:
                        if not isinstance(data, dict):
                            reason = "not_an_object"
                        elif not isinstance(data.get("messages") or [], list):
                            reason = "messages_not_a_list"
                    if reason is not None:
                        logger.warning(
                            "Room archive unreadable",
                            group_id=gid,
                            member_id=aid,
                            reason=reason,
                            **({"error_type": error_type} if error_type else {}),
                        )
                        return False
                    stored |= {m.get("id") for m in data.get("messages") or [] if isinstance(m, dict)}
            if not ids <= stored:
                logger.warning("Room archive incomplete", group_id=gid, member_id=aid, missing=len(ids - stored))
                return False
        logger.debug(
            "Room archive complete",
            group_id=gid,
            checked=sum(len(ids) for ids in wanted.values()),
            authors=len(wanted),
            skipped=skipped,
        )
        return True

    def _room_ids(
        self, group: dict[str, Any], member: dict[str, Any]
    ) -> Optional[tuple[dict[str, Any], dict[str, Any]]]:
        """Copies of ``group`` and ``member`` with ``int`` ids, or None when either id is not one.

        Room and member ids name archive folders, so ``"../x"`` or an absolute path
        must never reach a path (security audit 2026-11-13). Logs ``Room ids
        refused`` (``kind`` = ``group`` or ``member``) and returns None then.
        """
        gid = as_int_id(group.get("id"))
        mid = as_int_id(member.get("id"))
        if gid is None or mid is None:
            logger.warning("Room ids refused", kind="group" if gid is None else "member")
            return None
        return {**group, "id": gid}, {**member, "id": mid}

    @staticmethod
    def _dir_id(value: Any) -> int:
        """An id that may name a folder: a true non-negative ``int``; else ``ValueError``.

        The public entry points normalise ids with :meth:`_room_ids` first; this
        stops a caller that skipped it instead of writing outside the archive.
        """
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("bad_id")
        return value

    def _member_dir_path(self, group: dict[str, Any], member: dict[str, Any]) -> Path:
        """The on-disk directory of a member's archive (same naming as sync_member).

        Raises ``ValueError`` for an id that is not an ``int`` (see :meth:`_dir_id`).
        """
        return (
            self.output_dir
            / "messages"
            / f"{self._dir_id(group['id'])} {sanitize_name(group['name'])}"
            / f"{self._dir_id(member['id'])} {sanitize_name(member['name'])}"
        )

    def _ensure_group_dir(self, group: dict[str, Any]) -> Path:
        """Return ``messages/<gid> <name>``, renaming a room folder left under an old name.

        If the room was renamed on the server (e.g. "12th Single" -> "16th Single")
        and only a ``messages/<gid> <old name>`` folder exists, it is renamed
        instead of leaving a duplicate, and the ``media_file`` paths under the old
        folder are rewritten in every member folder's ``messages.json`` (see
        :meth:`_rewrite_media_paths`). Call this before creating anything under
        the group directory; it does not create the directory itself.

        Raises:
            ValueError: the group id is not an ``int`` (see :meth:`_dir_id`).
            OSError: the rename failed (nothing was changed).
        """
        gid = self._dir_id(group["id"])
        messages_dir = self.output_dir / "messages"
        group_dir = messages_dir / f"{gid} {sanitize_name(group['name'])}"
        if not group_dir.exists() and messages_dir.exists():
            for existing in messages_dir.iterdir():
                if existing.is_dir() and existing.name.startswith(f"{gid} "):
                    logger.info("Group renamed on server, renaming directory", old=existing.name, new=group_dir.name)
                    existing.rename(group_dir)
                    for member_dir in sorted(group_dir.iterdir()):
                        if (member_dir / "messages.json").is_file():
                            self._rewrite_media_paths(member_dir / "messages.json", existing, group_dir)
                    break
        return group_dir

    def _ensure_member_dir(self, group_dir: Path, member_id: int, name: str) -> Path:
        """Return ``group_dir/<mid> <name>``, renaming a member folder left under an old name.

        A member who changed their display name, or an author first archived under
        a fallback name (their id), keeps one folder instead of a duplicate, and the
        ``media_file`` paths under the old folder are rewritten in its
        ``messages.json`` (see :meth:`_rewrite_media_paths`). Only renames when the
        target does not exist yet; never creates the directory.

        Raises:
            ValueError: ``member_id`` is not an ``int`` (see :meth:`_dir_id`).
            OSError: the rename failed (a warning is logged; nothing was changed).
        """
        member_dir = group_dir / f"{self._dir_id(member_id)} {name}"
        if not member_dir.exists() and group_dir.exists():
            prefix = f"{member_id} "
            for existing in group_dir.iterdir():
                if existing.is_dir() and existing.name.startswith(prefix):
                    logger.info(
                        "Member renamed, renaming directory",
                        member_id=member_id,
                        old=existing.name,
                        new=member_dir.name,
                    )
                    try:
                        existing.rename(member_dir)
                    except OSError as e:
                        logger.warning(
                            "Member folder rename failed",
                            member_id=member_id,
                            old=existing.name,
                            new=member_dir.name,
                            error_type=type(e).__name__,
                        )
                        raise
                    if (member_dir / "messages.json").is_file():
                        self._rewrite_media_paths(member_dir / "messages.json", existing, member_dir)
                    break
        return member_dir

    def _renamed_member_dir(self, group: dict[str, Any], member_id: int, name: str) -> Optional[Path]:
        """:meth:`_ensure_group_dir` + :meth:`_ensure_member_dir`, or None when a rename failed.

        A failed rename (``OSError``, e.g. a file locked on Windows) is logged as a
        warning with group id, member id and the error type; the caller must then
        skip the member without writing anything or moving a cursor, so the next
        sync retries the rename instead of creating a second folder.

        Raises:
            StorageFullError: the drive is full.
        """
        try:
            return self._ensure_member_dir(self._ensure_group_dir(group), member_id, name)
        except OSError as e:
            raise_if_disk_full(e, "messages")
            logger.warning(
                "Sync skipped: folder rename failed",
                group_id=group["id"],
                member_id=member_id,
                error_type=type(e).__name__,
            )
            return None

    def _rewrite_media_paths(self, messages_file: Path, old_dir: Path, new_dir: Path) -> None:
        """After renaming ``old_dir`` to ``new_dir``, point ``media_file`` values at the new folder.

        ``media_file`` is relative to ``output_dir`` with the separator of the OS
        that wrote it (``\\`` on Windows, ``/`` elsewhere), so the old prefix is
        matched with either separator. Only the prefix is replaced, in the record's
        own separator style; a value that does not start with the old folder, and
        every other field, are left as they are. Runs under the file lock. A failure
        is logged (file and error type) and not raised: the folder is already renamed.
        Only a full drive raises (``StorageFullError``).
        """
        old_prefix = old_dir.relative_to(self.output_dir).as_posix() + "/"
        new_prefix = new_dir.relative_to(self.output_dir).as_posix()

        def mutate(current: Optional[Any]) -> tuple[Optional[Any], int]:
            messages = current.get("messages") if isinstance(current, dict) else None
            if not isinstance(messages, list):
                return None, 0
            updated = 0
            for msg in messages:
                value = msg.get("media_file") if isinstance(msg, dict) else None
                if not isinstance(value, str) or not value.replace("\\", "/").startswith(old_prefix):
                    continue
                sep = value[len(old_prefix) - 1]
                msg["media_file"] = new_prefix.replace("/", sep) + sep + value[len(old_prefix) :]
                updated += 1
            return (current if updated else None), updated

        rel_file = str(messages_file.relative_to(self.output_dir))
        try:
            wrote, updated = self._locked_update(messages_file, mutate, on_corrupt="discard")
        except OSError as e:
            logger.warning("Media paths not updated after folder rename", file=rel_file, error_type=type(e).__name__)
            return
        if not wrote:
            logger.warning("Media paths not updated after folder rename", file=rel_file, error_type="write_failed")
        elif updated:
            logger.info("Media paths updated after folder rename", file=rel_file, updated=updated)

    @staticmethod
    def _type_counts(messages: list[dict[str, Any]]) -> dict[str, int]:
        counts = {"text": 0, "video": 0, "picture": 0, "voice": 0}
        for msg in messages:
            mtype = msg.get("type", "text")
            if mtype in counts:
                counts[mtype] += 1
        return counts

    @staticmethod
    async def _notify_new_messages(
        callback: Callable[[dict[str, Any], list[dict[str, Any]]], Any],
        member_info: dict[str, Any],
        new_messages: list[dict[str, Any]],
    ) -> None:
        """Invoke a consumer callback; its failures must never break a sync.

        Only the exception type is logged: its text or traceback may quote the
        message text the callback was handling.
        """
        try:
            result = callback(member_info, new_messages)
            if inspect.isawaitable(result):
                await result
        except Exception as e:
            logger.error(
                "on_new_messages callback failed",
                member_id=member_info.get("member_id"),
                error_type=type(e).__name__,
            )

    async def sync_member(
        self,
        session: aiohttp.ClientSession,
        group: dict[str, Any],
        member: dict[str, Any],
        media_queue: list[dict[str, Any]],
        progress_callback: Optional[Any] = None,
        prefetched_messages: Optional[list[dict[str, Any]]] = None,
        *,
        on_new_messages: Optional[Callable[[dict[str, Any], list[dict[str, Any]]], Any]] = None,
        ignore_cursor: bool = False,
    ) -> int:
        """
        Syncs messages for a member, prepares the media queue, and archives the
        member's profile images.

        Args:
            session: Active aiohttp session.
            group: Group object dict.
            member: Member object dict.
            media_queue: List to append media download tasks to.
            progress_callback: Optional callback for progress updates.
            prefetched_messages: Pre-fetched group timeline messages. When
                provided, the API call is skipped and messages are filtered
                from this list instead (using this member's own cursor). The
                list must hold every room message at or after
                ``get_last_ts(group_id, member_id)`` for EVERY member synced
                from it, including authors who are not in the caller's member
                list (graduated members, the official account): a window that
                starts later moves that member's cursor past older rows whose
                media is still missing.
            on_new_messages: Optional ``callback(member_info, new_messages)``
                (sync or async) called once after a successful write when at
                least one message was not on disk before. Not called during
                corrupt-file / count-mismatch recovery or when
                ``ignore_cursor`` is True. Exceptions it raises are
                logged (exception type only) and swallowed. The callback is
                awaited inline, so a slow callback delays that member's sync;
                hand heavy work off (e.g. schedule a task). ``member_info`` has
                ``group_id``, ``group_name``, ``member_id``, ``member_name``,
                ``member_dir``, ``phone_image`` and ``initial_sync``. ``initial_sync`` is True
                when ``messages.json`` did not exist before this write, in which
                case ``new_messages`` is the whole fetched history, not fresh
                posts; consumers sending notifications should ignore those calls.
                The callback runs before the profile-image step, so a just-changed
                ``phone_image`` may not be archived yet; use the ``phone_image``
                URL from ``member_info``.
            ignore_cursor: Take all of this member's rows from ``prefetched_messages``
                (or a full fetch) instead of only those at/after the cursor. Used by a
                room's one-time history scan so rows older than the cursor (e.g.
                canceled ones) are merged. Merging is idempotent; the cursor is
                recomputed from the merged file as usual, except that only messages
                published at or after the previous cursor can hold it back: an older
                message whose media is still missing, or that failed to normalize, is
                still queued (or logged) but does not pull the cursor back to its date
                (``room_archive_complete`` and Verify & Fix cover it). Without a
                previous cursor every message can hold it back, as in a normal sync.
                ``on_new_messages`` is not called for any row merged in this call,
                including genuinely new posts that arrived since the last sync, so a
                consumer that notifies should not rely on scan runs.

        Messages without a ``member_id`` belong to member 0, the room author (see
        :mod:`pysaka.roster`). Member 0 has no profile images, so none are
        archived for it. A member folder left under an old name (or a room folder
        left under an old room name) is renamed to the current name instead of
        creating a second folder, and ``media_file`` paths into the old folder are
        rewritten in the affected ``messages.json`` files.

        The member's ``messages.json`` is written only when its content other than
        ``exported_at`` changes. The cursor is inclusive, so every sync re-reads the
        newest message; when that brings nothing new or changed, the file and its
        modification time stay as they were (the cursor state is still saved), so
        ``exported_at`` records the last change to the archive, not the last sync.

        If a room or member folder left under an old name cannot be renamed
        (``OSError``, e.g. a file locked on Windows), a warning with group id,
        member id and error type is logged and 0 is returned: nothing is written,
        the cursor is untouched and profile images are skipped, so the next sync
        retries the rename. A full drive raises ``StorageFullError`` instead.

        Returns:
            Number of messages processed in this run (includes re-fetched
            overlap, so it is not a count of new messages).

        Returns 0 without touching the disk when the group or member id is not an
        integer (``Room ids refused``); numeric-string ids are used as ``int``.

        Raises:
            SessionExpiredError, RefreshFailedError: auth failures propagate.
            StorageFullError: an archive or state file could not be written
                because the drive is full (the profile-image step only logs it).
        """
        checked = self._room_ids(group, member)
        if checked is None:
            return 0
        group, member = checked
        processed = await self._sync_member_messages(
            session,
            group,
            member,
            media_queue,
            progress_callback,
            prefetched_messages,
            on_new_messages=on_new_messages,
            ignore_cursor=ignore_cursor,
        )
        if processed is None:
            # A folder rename failed: archiving profile images now would create the
            # new folder next to the old one and split the archive.
            return 0
        if member["id"] != roster.ROOM_AUTHOR_ID:
            await self._archive_profile_images_safely(session, group, member)
        else:
            logger.debug("Profile images skipped: room author", group_id=group["id"], member_id=member["id"])
        return processed

    _MEMBER_PROFILE_KEYS = ("thumbnail", "phone_image", "portrait")

    async def extra_room_members(
        self,
        session: aiohttp.ClientSession,
        group: dict[str, Any],
        api_members: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        name_hints: Optional[dict[int, dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        """Members to sync for this room **in addition to** ``api_members``.

        ``/groups/{id}/members`` is the room's current lineup; earlier lineups and
        members posting in official rooms are missing from it, and sync would drop
        their messages. This returns one member dict per author of ``messages``
        not in ``api_members`` (ascending id), then member 0 (the room author,
        ``pysaka.roster.room_author``) when a message has no usable ``member_id``
        (absent, or not an int / decimal string) and 0 is not in ``api_members``.
        Rows sync skips as empty (non-canceled text with no text and no media) are
        ignored, so they never create an author or an empty folder.

        A name is resolved from, in order: ``name_hints`` (id -> member dict, e.g.
        every room's member list fetched in this sync); the member block of a local
        ``messages/* */<id> */messages.json`` (only when its ``name`` is a non-empty
        string other than the fallback ``str(id)``); ``Client.get_member`` (cached per manager); else ``str(id)``. A
        message is never dropped because its author's name is unknown; a later sync
        that learns the name renames the folder.

        Raises:
            ApiError, SessionExpiredError, RefreshFailedError: ``ApiError``
                (including ``RateLimitedError``), ``SessionExpiredError`` or
                ``RefreshFailedError`` from ``Client.get_member``; none is cached.
        """
        hints = name_hints or {}
        gid = group["id"]
        # Rows sync skips as empty (see _is_skipped_empty) are never stored, so their
        # author must not get a folder: an empty "<mid> <name>" or "0 <room>" folder
        # would make a 1:1 room look like a group chat.
        stored = [m for m in messages if not _is_skipped_empty(m)]
        if len(stored) != len(messages):
            logger.debug(
                "Skipped-empty rows ignored for extra members", group_id=gid, ignored=len(messages) - len(stored)
            )
        messages = stored
        # author_id maps a member_id it cannot read to the room author; say so, or a
        # malformed id would silently merge a member's messages into member 0.
        unusable = [
            type(m.get("member_id")).__name__
            for m in messages
            if m.get("member_id") is not None
            and roster.author_id(m) == roster.ROOM_AUTHOR_ID
            and (isinstance(m["member_id"], bool) or m["member_id"] not in (0, "0"))
        ]
        if unusable:
            logger.warning(
                "Messages with unusable member_id attributed to room author",
                group_id=gid,
                count=len(unusable),
                id_types=sorted(set(unusable)),
            )
        extra_ids = roster.extra_author_ids((m["id"] for m in api_members), messages)
        result: list[dict[str, Any]] = []
        for aid in extra_ids:
            if aid == roster.ROOM_AUTHOR_ID:
                result.append(roster.room_author(group))
                logger.debug("Room member resolved", group_id=gid, member_id=aid, source="room")
            else:
                result.append(await self._resolve_member(session, aid, hints, group_id=gid))
        if extra_ids:
            logger.info("Extra room members", group_id=gid, member_ids=extra_ids, count=len(extra_ids))
        return result

    async def _resolve_member(
        self,
        session: aiohttp.ClientSession,
        member_id: int,
        hints: dict[int, dict[str, Any]],
        *,
        group_id: Optional[int] = None,
    ) -> dict[str, Any]:
        """Resolve one extra author's member dict; logs the source (hint/local/api/fallback)."""
        hinted = hints.get(member_id)
        if hinted and hinted.get("name"):
            logger.debug("Room member resolved", group_id=group_id, member_id=member_id, source="hint")
            return dict(hinted)
        local = await asyncio.to_thread(self._local_member_block, member_id)
        if local:
            logger.debug("Room member resolved", group_id=group_id, member_id=member_id, source="local")
            return local
        cached_lookup = member_id in self._member_cache
        if not cached_lookup:
            fetched = await self.client.get_member(session, member_id)
            self._member_cache[member_id] = fetched if fetched and fetched.get("name") else None
        cached = self._member_cache[member_id]
        if cached:
            logger.debug(
                "Room member resolved",
                group_id=group_id,
                member_id=member_id,
                source="api",
                cached=cached_lookup,
            )
            return {"id": member_id, "name": cached["name"], **{k: cached.get(k) for k in self._MEMBER_PROFILE_KEYS}}
        logger.warning(
            "Room member name unknown, using id as name",
            group_id=group_id,
            member_id=member_id,
            source="fallback",
            cached=cached_lookup,
        )
        return {"id": member_id, "name": str(member_id)}

    def _local_member_block(self, member_id: int) -> Optional[dict[str, Any]]:
        """Member block of any archived room folder for ``member_id`` with a real name.

        A real name is a non-empty string other than the fallback ``str(member_id)``.
        """
        messages_dir = self.output_dir / "messages"
        if not messages_dir.exists():
            return None
        for path in messages_dir.glob(f"* */{member_id} */messages.json"):
            try:
                with open(path, encoding="utf-8") as f:
                    block = json.load(f).get("member")
            except (OSError, ValueError, AttributeError) as e:
                logger.warning(
                    "Local member block unreadable",
                    member_id=member_id,
                    file=str(path.relative_to(self.output_dir)),
                    error_type=type(e).__name__,
                )
                continue
            name = block.get("name") if isinstance(block, dict) else None
            if isinstance(name, str) and name and name != str(member_id):
                return {"id": member_id, "name": name, **{k: block.get(k) for k in self._MEMBER_PROFILE_KEYS}}
        return None

    async def backfill_past_messages(
        self,
        session: aiohttp.ClientSession,
        group: dict[str, Any],
        member: dict[str, Any],
        media_queue: Optional[list[dict[str, Any]]] = None,
    ) -> int:
        """Merge the room's pre-subscription messages into the member's archive.

        Runs once per member: once ``past_backfilled_at`` is set in the member's
        sync_state entry, later calls return immediately. Requires a prior
        successful :meth:`sync_member` (no entry or no ``messages.json`` →
        skipped). Fetches its own media (or queues it for the caller, see
        *Deferred media*), because Verify & Fix takes fresh URLs from the
        timeline, which never contains these messages. The flag is set
        only when the request succeeded, no past message failed to normalize and
        every queued file is on disk; otherwise it stays unset and later calls
        retry (merging is idempotent). Cursor fields are never touched and
        ``on_new_messages`` is never fired.

        Returns 0 for member 0 (the room author), which has no own timeline or
        letters.

        Deferred media: with ``media_queue`` (a list), the media items are
        appended to it in the :meth:`sync_member` item format instead of being
        downloaded here, so the caller fetches them with the rest of its queue
        (and merges their dimensions as usual). The flag is then not set by
        this call: :meth:`finalize_deferred_media`, called after the caller's
        downloads, sets it under the same rule. When nothing had to be queued,
        the usual rule applies here at once (the flag is set unless a past
        message failed to normalize). Call it at most once per member before
        finalizing: a second call queues the same files again. With ``None``
        (the default) the media is downloaded here, as before.

        Args:
            session: Active aiohttp session.
            group: Group dict (``id``, ``name``).
            member: Member dict (``id``, ``name``).
            media_queue: Optional caller queue for deferred media downloads.

        Returns:
            Number of messages that were not in the archive before.

        Raises:
            SessionExpiredError: authentication failed (also
                ``RefreshFailedError``); the flag is left unset.
            StorageFullError: the drive is full (a download or a file write).
            OSError: reading or writing ``messages.json`` or its media failed
                after the fetch (other unexpected errors after the fetch also
                propagate), so callers should wrap the call. These do not raise
                and leave the flag unset: a failed fetch (a warning is logged and
                0 returned) and, when this member has past messages to merge, a
                ``messages.json`` that is unreadable JSON or not a JSON object
                (left untouched; a warning is logged, with the found type for a
                non-object; 0 returned) or whose write failed (logged by the
                write; 0 returned).

        Returns 0 without touching the disk when the group or member id is not an
        integer (``Room ids refused``); numeric-string ids are used as ``int``.
        """
        checked = self._room_ids(group, member)
        if checked is None:
            return 0
        group, member = checked
        gid, mid = group["id"], member["id"]
        if mid == roster.ROOM_AUTHOR_ID:
            logger.debug("Backfill skipped: room author", group_id=gid, member_id=mid)
            return 0
        key = f"{gid}_{mid}"
        entry = self.sync_state.get(key)
        if not entry or entry.get("past_backfilled_at"):
            return 0
        member_dir = self._member_dir_path(group, member)
        messages_file = member_dir / "messages.json"
        if not messages_file.exists():
            return 0

        try:
            past = await self.client.get_past_messages(session, gid, strict=True)
        except (SessionExpiredError, RefreshFailedError):
            raise
        except Exception as e:
            logger.warning("Past message fetch failed", group_id=gid, error_type=type(e).__name__)
            return 0
        if past is None:
            logger.warning("Past message fetch failed", group_id=gid)
            return 0

        mine = [m for m in past if roster.author_id(m) == mid]
        queue: list[dict[str, Any]] = []
        processed, earliest_failed_ts, _ = self.prepare_messages(mine, member_dir, queue)

        added = 0
        if processed:

            def mutate(current: Optional[Any]) -> tuple[Optional[Any], tuple[int, int, Optional[str]]]:
                if not isinstance(current, dict):
                    # None: the file vanished after the existence check above.
                    return None, (0, -1, None if current is None else type(current).__name__)
                base = current.get("messages", [])
                base_ids = {m.get("id") for m in base}
                new_count = sum(1 for m in processed if m["id"] not in base_ids)
                merged = self._merge_messages(base, processed, group_id=gid, member_id=mid)
                merged.sort(key=lambda x: x.get("timestamp") or "")
                current["messages"] = merged
                current["total_messages"] = len(merged)
                current["message_type_counts"] = self._type_counts(merged)
                return current, (new_count, len(merged), None)

            try:
                wrote, (added, total, found_type) = await asyncio.to_thread(self._locked_update, messages_file, mutate)
            except ValueError:
                logger.warning("Backfill skipped: messages.json unreadable", group_id=gid, member_id=mid)
                return 0
            if found_type is not None:
                logger.warning(
                    "Backfill skipped: messages.json is not an object",
                    group_id=gid,
                    member_id=mid,
                    found_type=found_type,
                )
                return 0
            if not wrote or total < 0:
                return 0
            self.update_total_messages(gid, mid, total)

        if media_queue is not None and queue:
            # Deferred: the caller downloads these with its own queue, then
            # finalize_deferred_media applies the completion rule below.
            media_queue.extend(queue)
            self._pending_backfill[key] = ([item["path"] for item in queue], earliest_failed_ts is None)
            logger.info(
                "Past messages backfilled",
                group_id=gid,
                member_id=mid,
                added=added,
                complete=False,
                deferred=len(queue),
            )
            return added

        metadata = await self.process_media_queue(session, queue)
        if metadata.get(member_dir):
            await self.update_message_metadata(messages_file, metadata[member_dir])

        complete = earliest_failed_ts is None and all(media_file_is_present(item["path"]) for item in queue)
        if complete:
            self.sync_state[key]["past_backfilled_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.save_sync_state()
        logger.info("Past messages backfilled", group_id=gid, member_id=mid, added=added, complete=complete)
        return added

    _LETTER_PAGE = 200
    _LETTER_MAX_PAGES = 50

    @staticmethod
    def _is_letter_id(value: Any) -> bool:
        """A letter id is a true integer (not a bool, str or float)."""
        return isinstance(value, int) and not isinstance(value, bool)

    @staticmethod
    def _timestamp_text(value: Any) -> str:
        """``value`` if it is a string, else ``""`` (a non-string timestamp is missing)."""
        return value if isinstance(value, str) else ""

    @staticmethod
    def _quarantine_corrupt_letters(path: Path) -> bool:
        """Move an unreadable ``letters.json`` aside as ``letters.json.corrupt-<UTC>``.

        Blocking, takes the file's lock. Returns True when the file existed but
        was not valid JSON and was renamed (kept for inspection), else False.
        """
        with _lock_for(path):
            if not path.exists():
                return False
            try:
                with open(path, encoding="utf-8") as f:
                    json.load(f)
            except ValueError:
                SyncManager._move_corrupt_aside(path)
                return True
            return False

    async def sync_letters(
        self,
        session: aiohttp.ClientSession,
        group: dict[str, Any],
        member: dict[str, Any],
        media_queue: Optional[list[dict[str, Any]]] = None,
    ) -> int:
        """Archive the account's sent letters to this member.

        Stores ``<member_dir>/letters.json`` (``client_token`` is never stored) and
        each letter-card image at ``<member_dir>/letters/<id>.<ext>``. Uses its own
        cursor ``letters_updated_at`` in the member's sync_state entry. The cursor
        moves to the newest ``updated_at`` among all letters fetched for the room
        only when the fetch was complete (it ended on a short page; an empty page
        after a full one, the page cap, or a page with no new letter are treated as
        incomplete) and every image of this member's letters is on disk, so a failed
        image is re-fetched with a fresh signed URL next run. When a complete
        fetch returned letters but none to this member and ``letters.json`` does
        not exist, an empty ``{"version": 1, "letters": []}`` is written so the
        cursor persists (an incomplete fetch writes nothing).
        Pages of 200 are chained by the last letter's ``created_at`` (not its
        ``updated_at``, which a later favourite would push past unseen letters).
        A letter whose ``id`` is not an integer (a string, float, bool or a missing
        id) is skipped and only the id's type name is logged. A non-string
        ``created_at``/``updated_at`` counts as missing (stored as ``None``).
        The cursor is used only while ``letters.json`` exists: if it is missing
        the cursor is dropped and everything is fetched again; if it is not valid
        JSON it is renamed to ``letters.json.corrupt-<UTC timestamp>`` (kept for
        inspection), the cursor is dropped, and the letters are rebuilt from a
        full fetch in the same call.
        Returns 0 for member 0 (the room author), which has no own timeline or
        letters.
        Works for expired subscriptions (the server still returns their letters).
        Never touches the message cursor and never fires ``on_new_messages``.
        Deferred images: with ``media_queue`` (a list), each card image not yet
        on disk is appended to it as ``{"url", "path", "timestamp": None,
        "media_type": "picture", "kind": "letter"}`` (no ``member_dir``, so
        :meth:`process_media_queue` returns no metadata for it and nothing
        reaches ``messages.json``) instead of being downloaded here. After a
        complete fetch whose images are not all on disk yet, the cursor move
        waits for :meth:`finalize_deferred_media`; with every image already
        present it moves at once. Call it at most once per member before
        finalizing. With ``None`` (the default) the images are downloaded here,
        as before. The log line ``Letters synced`` says what happened to the
        cursor: ``advanced``, ``unchanged``, ``held`` (an image is missing),
        ``deferred`` or ``incomplete`` (the fetch was incomplete).
        ``letters.json`` is written only when its content changes or it is
        created. Before that write (and only when there is something to write),
        a room folder left under an old room name and a member folder left under
        an old member name are renamed (with their ``media_file`` paths
        rewritten, as in :meth:`sync_member`), so letters and messages share one
        folder.

        Raises:
            SessionExpiredError, RefreshFailedError: auth failures propagate.
            StorageFullError: the drive is full (a download or a file write).
            OSError: creating the member directory, or file I/O after the fetch,
                failed (other unexpected errors after the fetch also propagate),
                so callers should wrap the call. A failed fetch does not raise: it
                logs and returns 0 (a corrupt ``letters.json`` is already set aside
                by then, so the next call rebuilds it). A failed folder rename does
                not raise either (except on a full drive): a warning with group id, member id and error type
                is logged and 0 returned, nothing is written and the letters cursor
                is untouched.

        Returns:
            Number of letters that were not in ``letters.json`` before (all of
            them after a corrupt or missing file).

        Returns 0 without touching the disk when the group or member id is not an
        integer (``Room ids refused``); numeric-string ids are used as ``int``.
        """
        checked = self._room_ids(group, member)
        if checked is None:
            return 0
        group, member = checked
        gid, mid = group["id"], member["id"]
        if mid == roster.ROOM_AUTHOR_ID:
            logger.debug("Letters skipped: room author", group_id=gid, member_id=mid)
            return 0
        key = f"{gid}_{mid}"
        member_dir = self._member_dir_path(group, member)
        letters_file = member_dir / "letters.json"
        if await asyncio.to_thread(self._quarantine_corrupt_letters, letters_file):
            logger.warning("letters.json unreadable; kept aside and rebuilding", group_id=gid, member_id=mid)
        # A cursor is only trustworthy next to the letters.json it describes.
        stored_cursor = (self.sync_state.get(key) or {}).get("letters_updated_at")
        cursor = stored_cursor if isinstance(stored_cursor, str) and stored_cursor and letters_file.exists() else None
        if stored_cursor is not None and cursor is None:
            entry = dict(self.sync_state[key])
            entry.pop("letters_updated_at")
            self.sync_state[key] = entry
            self.save_sync_state()
        fetched: dict[int, dict[str, Any]] = {}
        bad_id_types: set[str] = set()
        updated_from = cursor
        complete = False
        try:
            for page_no in range(self._LETTER_MAX_PAGES):
                page = await self.client.get_letters(session, gid, updated_from=updated_from, count=self._LETTER_PAGE)
                # Only true integers identify a letter ("12", 1.9, True are not ids);
                # the rest is dropped here and reported once below.
                keyed = [(item["id"], item) for item in page if self._is_letter_id(item.get("id"))]
                new_ids = [letter_id for letter_id, _ in keyed if letter_id not in fetched]
                for letter_id, letter in keyed:
                    fetched[letter_id] = letter
                bad_id_types.update(
                    type(item.get("id")).__name__
                    for item in page
                    if item.get("member_id") == mid and not self._is_letter_id(item.get("id"))
                )
                if len(page) < self._LETTER_PAGE:
                    # An empty page after a full one is impossible (updated_from is
                    # inclusive), so it means the server answered 404.
                    complete = page_no == 0 or bool(page)
                    break
                if not new_ids:
                    break
                # Page by the last letter's creation time, not its updated_at: every
                # letter with a higher id has updated_at >= created_at >= this value,
                # whereas a favourited boundary letter's later updated_at would skip
                # them. Inclusive overlap on purpose: deduped by id above.
                last = page[-1]
                updated_from = (
                    self._timestamp_text(last.get("created_at"))
                    or self._timestamp_text(last.get("updated_at"))
                    or updated_from
                )
        except (SessionExpiredError, RefreshFailedError):
            raise
        except Exception as e:
            logger.warning("Letter fetch failed", group_id=gid, error_type=type(e).__name__)
            return 0

        if bad_id_types:
            logger.warning("Letters skipped: id is not an integer", group_id=gid, id_types=sorted(bad_id_types))
        records: list[dict[str, Any]] = []
        downloads: list[tuple[str, Path]] = []
        for letter_id, letter in fetched.items():
            if letter.get("member_id") != mid:
                continue
            url = letter.get("file")
            image_file = f"letters/{letter_id}.{get_media_extension(url, 'picture')}" if url else None
            if url and image_file:
                downloads.append((url, member_dir / image_file))
            records.append(
                {
                    "id": letter_id,
                    "member_id": mid,
                    "text": letter.get("text") or "",
                    "created_at": self._timestamp_text(letter.get("created_at")) or None,
                    "updated_at": self._timestamp_text(letter.get("updated_at")) or None,
                    "is_favorite": bool(letter.get("is_favorite")),
                    "image_file": image_file,
                    "width": letter.get("thumbnail_width"),
                    "height": letter.get("thumbnail_height"),
                }
            )

        added = 0
        # A member with no letters of its own still needs a letters.json after a
        # complete fetch: the cursor is dropped whenever the file is missing, so
        # without it every call would refetch the whole room.
        if records or (complete and fetched and not letters_file.exists()):

            def mutate(current: Optional[Any]) -> tuple[Optional[Any], int]:
                existing = current.get("letters", []) if isinstance(current, dict) else []
                by_id = {item.get("id"): item for item in existing}
                new_count = sum(1 for r in records if r["id"] not in by_id)
                for r in records:
                    prev = by_id.get(r["id"])
                    if prev and r["image_file"] is None and prev.get("image_file"):
                        r["image_file"] = prev["image_file"]
                    by_id[r["id"]] = r
                letters = sorted(by_id.values(), key=lambda item: self._timestamp_text(item.get("created_at")))
                merged = {"version": 1, "letters": letters}
                return (None if merged == current else merged), new_count

            # Rename a renamed room's / member's folder before creating anything.
            renamed = self._renamed_member_dir(group, mid, sanitize_name(member["name"]))
            if renamed is None:
                return 0
            member_dir = renamed
            with disk_full_raises("messages"):
                member_dir.mkdir(parents=True, exist_ok=True)
            try:
                wrote, added = await asyncio.to_thread(self._locked_update, letters_file, mutate)
            except ValueError:
                # Unreadable letters.json: leave it for inspection and refetch everything next time.
                entry = dict(self.sync_state.get(key) or {})
                entry.pop("letters_updated_at", None)
                self.sync_state[key] = entry
                self.save_sync_state()
                logger.warning("letters.json unreadable; letters cursor reset", group_id=gid, member_id=mid)
                return 0
            if not wrote:
                return 0

            if media_queue is None:
                for url, path in downloads:
                    await self.client.download_file(session, url, path)
            else:
                # Deferred: no member_dir (and no message_id), so process_media_queue
                # returns no metadata for letter cards and nothing reaches messages.json.
                deferred = [
                    {"url": url, "path": path, "timestamp": None, "media_type": "picture", "kind": "letter"}
                    for url, path in downloads
                    if not media_file_is_present(path)
                ]
                media_queue.extend(deferred)

        missing = [path for _, path in downloads if not media_file_is_present(path)]
        cursor = "incomplete"
        if complete:
            # Over everything fetched, not just this member's rows: other members' letters
            # in the same group are not ours, so there is nothing to re-fetch for them.
            newest = max((self._timestamp_text(item.get("updated_at")) for item in fetched.values()), default="")
            if not missing:
                cursor = "advanced" if self._advance_letters_cursor(key, newest) else "unchanged"
            elif media_queue is not None:
                self._pending_letters[key] = (missing, newest)
                cursor = "deferred"
            else:
                cursor = "held"
        logger.info(
            "Letters synced",
            group_id=gid,
            member_id=mid,
            added=added,
            complete=complete,
            cursor=cursor,
            missing=len(missing),
        )
        return added

    def _advance_letters_cursor(self, key: str, newest: str) -> bool:
        """Move ``letters_updated_at`` forward to ``newest`` (never back). True when saved."""
        entry = dict(self.sync_state.get(key) or {})
        if newest and newest > self._timestamp_text(entry.get("letters_updated_at")):
            entry["letters_updated_at"] = newest
            self.sync_state[key] = entry
            self.save_sync_state()
            return True
        return False

    def finalize_deferred_media(self) -> dict[str, Any]:
        """Complete the backfills and letter syncs whose media was deferred.

        Call after downloading the items that :meth:`backfill_past_messages`
        and :meth:`sync_letters` appended to a caller ``media_queue``. For each
        pending backfill, ``past_backfilled_at`` is set when every past message
        normalized, its sync_state entry still exists and every queued file is
        on disk. For each pending letter sync whose card images are all on disk,
        ``letters_updated_at`` moves forward (never back) to the newest fetched
        ``updated_at``. ``sync_state`` is saved once if anything changed, and
        the pending set is cleared either way, so an entry that could not
        complete is retried by the next sync (merging is idempotent); a backfill
        whose sync_state entry is gone is not retried (backfill needs that
        entry). Each incomplete entry is logged (``Deferred media left
        pending`` with its state key, kind, reason and missing-file count).
        Pending entries are kept in memory only: a run that never calls this
        leaves the flags and cursors unset.

        Returns:
            ``{"backfill_marked": n, "letters_marked": n, "still_pending": n,
            "saved": bool}``. ``letters_marked`` counts letter syncs whose
            images are all on disk (the cursor is written only when newer);
            ``still_pending`` counts entries left incomplete; ``saved`` is
            False only when a needed ``sync_state`` write failed (the new
            values then stay in memory for this run only).

        Raises:
            StorageFullError: the drive is full when ``sync_state`` is saved; the
                new values stay in memory for this run only.
        """
        report: dict[str, Any] = {"backfill_marked": 0, "letters_marked": 0, "still_pending": 0}
        changed = False
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def left_pending(key: str, kind: str, reason: str, missing: int) -> None:
            report["still_pending"] += 1
            logger.info("Deferred media left pending", state_key=key, kind=kind, reason=reason, missing=missing)

        for key, (paths, normalized) in self._pending_backfill.items():
            missing = sum(1 for p in paths if not media_file_is_present(p))
            if not normalized:
                left_pending(key, "backfill", "not_normalized", missing)
            elif key not in self.sync_state:
                left_pending(key, "backfill", "no_state", missing)
            elif missing:
                left_pending(key, "backfill", "media_missing", missing)
            else:
                self.sync_state[key]["past_backfilled_at"] = stamp
                report["backfill_marked"] += 1
                changed = True
        for key, (paths, newest) in self._pending_letters.items():
            missing = sum(1 for p in paths if not media_file_is_present(p))
            if missing:
                left_pending(key, "letters", "media_missing", missing)
                continue
            entry = dict(self.sync_state.get(key) or {})
            if newest and newest > self._timestamp_text(entry.get("letters_updated_at")):
                entry["letters_updated_at"] = newest
                self.sync_state[key] = entry
                changed = True
            report["letters_marked"] += 1
        self._pending_backfill.clear()
        self._pending_letters.clear()
        report["saved"] = self.save_sync_state() if changed else True
        if not report["saved"]:
            logger.warning("Deferred media finalize could not save sync_state")
        logger.info("Deferred media finalized", **report)
        return report

    async def archive_profile_images(
        self,
        session: aiohttp.ClientSession,
        group: dict[str, Any],
        member: dict[str, Any],
        member_dir: Path,
    ) -> dict[str, int]:
        """Download the member's current profile images and record them in
        ``<member_dir>/profile_images/index.json``.

        Idempotent: an image already on disk (non-empty) is skipped. A failed
        download is not indexed and is retried on the next call. An unreadable
        ``index.json`` is renamed to ``index.json.corrupt-<UTC timestamp>`` (kept
        for inspection, a warning is logged) and a fresh index is built; the old
        history is not carried over (the image files stay on disk).

        Returns:
            ``{"downloaded": n, "skipped": n, "failed": n}``.

        Raises:
            StorageFullError: the drive is full (a download or the index write).
        """
        urls = profile_images.image_urls(group, member)
        root = member_dir / profile_images.DIR_NAME
        return await self._archive_image_set(session, root, urls)

    async def _archive_image_set(
        self, session: aiohttp.ClientSession, root: Path, urls: dict[str, str]
    ) -> dict[str, int]:
        """Download ``urls`` (kind -> URL) under ``root/<kind>/<basename>`` and
        update ``root/index.json``. Shared by member and account images."""
        report = {"downloaded": 0, "skipped": 0, "failed": 0}
        archived: dict[str, tuple[str, str]] = {}
        for kind, url in urls.items():
            rel = profile_images.relative_file(kind, url)
            if rel is None:
                report["failed"] += 1
                continue
            path = root / rel
            if media_file_is_present(path):
                report["skipped"] += 1
            elif await self.client.download_file(session, url, path):
                report["downloaded"] += 1
            else:
                report["failed"] += 1
                continue
            archived[kind] = (rel, url)

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        def mutate(current: Optional[Any]) -> tuple[Optional[Any], None]:
            return profile_images.merge_index(current, archived, urls, now_iso), None

        if urls or (root / profile_images.INDEX_NAME).exists():
            with disk_full_raises("state"):
                root.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(
                self._locked_update, root / profile_images.INDEX_NAME, mutate, on_corrupt="quarantine"
            )
        return report

    async def _archive_profile_images_safely(
        self, session: aiohttp.ClientSession, group: dict[str, Any], member: dict[str, Any]
    ) -> None:
        """Run :meth:`archive_profile_images`; any failure is logged, never raised,
        so it cannot change sync_member's result or the cursor."""
        try:
            report = await self.archive_profile_images(session, group, member, self._member_dir_path(group, member))
            if report["downloaded"] or report["failed"]:
                logger.info("Profile images archived", member_id=member.get("id"), **report)
        except Exception as e:
            logger.warning("Profile image archiving failed", member_id=member.get("id"), error_type=type(e).__name__)

    async def archive_account_profile(self, session: aiohttp.ClientSession) -> dict[str, int]:
        """Archive the account's own nickname and avatar for this service.

        Writes ``<output_dir>/account/profile.json`` (``name`` and ``updated_at``
        only — birthday, sex, subdivision and FC accounts are personal data the
        app does not need and are never stored or logged) and archives the avatar
        under ``account/profile_images/`` with the same index/history as member
        images. A missing, non-string or empty ``name``, and a missing or
        non-string ``updated_at``, keep the stored value (``""``/``None`` on first
        write); only a non-empty string ``thumbnail`` is archived. An unreadable ``profile.json`` (or avatar
        ``index.json``) is renamed to ``<name>.corrupt-<UTC timestamp>`` (kept
        for inspection, a warning with the file name is logged) and rebuilt. Auth errors (``SessionExpiredError``,
        ``RefreshFailedError``) propagate; any other error, from the fetch or
        from the file/avatar work after it, yields all-zero counts and this
        method's own error log carries the exception type only (never the
        nickname). A failed avatar download is logged by
        :meth:`Client.download_file` with the URL's scheme, host, port and path
        (the signed query string and any ``user:password@`` are redacted).

        Returns:
            ``{"downloaded": n, "skipped": n, "failed": n}`` for the avatar
            (all zero when nothing was archived or a non-auth error occurred).
        """
        empty = {"downloaded": 0, "skipped": 0, "failed": 0}
        try:
            profile = await self.client.get_profile(session)
        except (SessionExpiredError, RefreshFailedError):
            raise
        except Exception as e:
            logger.warning("Profile fetch failed", error_type=type(e).__name__)
            return empty
        if not isinstance(profile, dict):
            return empty

        name = profile.get("name")
        updated_at = profile.get("updated_at")
        thumbnail = profile.get("thumbnail")
        urls = {"thumbnail": thumbnail} if isinstance(thumbnail, str) and thumbnail else {}

        def mutate(current: Optional[Any]) -> tuple[Optional[Any], None]:
            stored = current if isinstance(current, dict) else {}
            kept_name = stored.get("name")
            kept_updated_at = stored.get("updated_at")
            record = {
                "version": 1,
                "name": name if isinstance(name, str) and name else (kept_name if isinstance(kept_name, str) else ""),
                "updated_at": updated_at
                if isinstance(updated_at, str)
                else (kept_updated_at if isinstance(kept_updated_at, str) else None),
            }
            return (None if current == record else record), None

        try:
            account_dir = self.output_dir / "account"
            account_dir.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(self._locked_update, account_dir / "profile.json", mutate, on_corrupt="quarantine")
            return await self._archive_image_set(session, account_dir / profile_images.DIR_NAME, urls)
        except (SessionExpiredError, RefreshFailedError):
            raise
        except Exception as e:
            logger.warning("Account profile archiving failed", error_type=type(e).__name__)
            return empty

    async def _sync_member_messages(
        self,
        session: aiohttp.ClientSession,
        group: dict[str, Any],
        member: dict[str, Any],
        media_queue: list[dict[str, Any]],
        progress_callback: Optional[Any] = None,
        prefetched_messages: Optional[list[dict[str, Any]]] = None,
        *,
        on_new_messages: Optional[Callable[[dict[str, Any], list[dict[str, Any]]], Any]] = None,
        ignore_cursor: bool = False,
    ) -> Optional[int]:
        """
        Message part of :meth:`sync_member` (see there for arguments).

        Returns:
            Number of messages processed in this run (re-fetched overlap
            included), or None when a room/member folder rename failed (nothing
            was written and the cursor is untouched).
        """
        gid = group["id"]
        mid = member["id"]
        mname = sanitize_name(member["name"])

        # output_dir is already service-specific (e.g., output/日向坂46/)
        # so we only need to add messages/ and the group directory
        renamed = self._renamed_member_dir(group, mid, mname)
        if renamed is None:
            return None
        member_dir = renamed
        with disk_full_raises("messages"):
            member_dir.mkdir(parents=True, exist_ok=True)
            for t in ["picture", "video", "voice"]:
                (member_dir / t).mkdir(exist_ok=True)

        last_ts = self.get_last_ts(gid, mid)
        logger.info("Syncing member", member=mname, member_id=mid, last_ts=last_ts)

        state_key = f"{gid}_{mid}"
        existing_file = member_dir / "messages.json"

        async def fetch_for_member(since_ts: Optional[str], *, recovery: bool = False) -> list[dict[str, Any]]:
            """Fetch this member's messages, filtered by the ``since_ts`` cursor.

            Normal path: when a shared ``prefetched_messages`` timeline was supplied,
            filter it by member (and by ``since_ts`` when set; ``since_ts=None`` here
            means a first sync with no cursor, i.e. take all of the member's rows).

            Recovery path (``recovery=True``): fetch the member's TRUE full history
            from the API, bypassing ``prefetched_messages``. The prefetched timeline
            is only the group's incremental window, so it CANNOT supply full history —
            filtering it during recovery truncated the archive (PY-MGR-01). ``since_ts``
            is None here and full history is fetched regardless.
            """
            if prefetched_messages is not None and not recovery:
                # Pre-fetched: filter by member_id AND this member's timestamp cursor
                filtered = [
                    x
                    for x in prefetched_messages
                    if roster.author_id(x) == mid and (since_ts is None or (x.get("published_at") or "") >= since_ts)
                ]
                logger.info("Filtered prefetched messages for member", count=len(filtered), member=mname)
                return filtered

            fetched = await self.client.get_messages(
                session, gid, since_ts=None if recovery else since_ts, progress_callback=progress_callback
            )
            logger.info("Fetched messages", count=len(fetched), group_id=gid)

            # Filter for member
            fetched = [x for x in fetched if roster.author_id(x) == mid]
            logger.info("Filtered messages for member", count=len(fetched), member=mname)
            return fetched

        try:
            messages = await fetch_for_member(None if ignore_cursor else last_ts)
            if ignore_cursor:
                logger.debug(
                    "Cursor ignored for room scan", group_id=gid, member_id=mid, last_ts=last_ts, count=len(messages)
                )

            # Load existing (may be corrupt / truncated — see recovery below)
            existing_msgs: list[dict[str, Any]] = []
            corrupt = False
            if existing_file.exists():
                try:
                    async with aiofiles.open(existing_file, encoding="utf-8") as f:
                        data = json.loads(await f.read())
                        existing_msgs = data.get("messages", [])
                except Exception:
                    # Corrupt file (e.g. force-close during write). The existing
                    # history is unreadable, so a full re-fetch is required.
                    logger.warning(
                        "corrupt_messages_file",
                        member=mname,
                        member_id=mid,
                        group_id=gid,
                    )
                    corrupt = True

            # Integrity check: if the file has fewer messages than sync_state
            # recorded, data was lost (e.g. past force-close overwrote the
            # file with only new messages).
            expected = (self.sync_state.get(state_key) or {}).get("total_messages", 0)
            mismatch = expected > 0 and len(existing_msgs) < expected
            if mismatch:
                logger.warning(
                    "message_count_mismatch",
                    member=mname,
                    member_id=mid,
                    group_id=gid,
                    expected=expected,
                    actual=len(existing_msgs),
                )

            # Recovery: on corruption or count mismatch, the incremental fetch
            # above (bounded by last_ts) only returned NEW messages, which would
            # overwrite the file with a truncated history. Re-fetch the member's
            # TRUE full history from the API (recovery=True bypasses the prefetched
            # incremental window, which cannot contain full history — PY-MGR-01).
            # Keep any readable existing_msgs and merge, so recovery can only ADD:
            # for a corrupt (unreadable) file existing_msgs is already [], but for a
            # count mismatch the file is readable and must not be discarded.
            recovering = corrupt or mismatch
            if recovering:
                logger.info(
                    "recovering_full_history",
                    member=mname,
                    member_id=mid,
                    group_id=gid,
                    preserved_existing=len(existing_msgs),
                )
                messages = await fetch_for_member(None, recovery=True)
                # Fail closed: an empty full-history re-fetch does not prove an empty
                # room (get_messages without a cursor raises on every failure, but a
                # room that has messages can also answer with an empty list for a
                # moment). Writing here would
                # overwrite a corrupt/short file with an EMPTY archive and advance
                # the cursor — the exact truncation recovery exists to prevent. So
                # skip the write and the cursor advance and retry next sync. Any
                # readable existing_msgs stay on disk untouched. (Review follow-up
                # to PY-MGR-01.)
                if not messages:
                    logger.error(
                        "recovery_fetch_empty_skipping_write",
                        member=mname,
                        member_id=mid,
                        group_id=gid,
                        preserved_existing=len(existing_msgs),
                    )
                    return 0

            # No new messages and nothing to recover: nothing to write.
            if not messages and not recovering:
                return 0

            # Process & Prepare (on the recovered full set when recovering)
            # A scan re-reads rows older than the cursor. Their missing media or a
            # failed normalize must not drag the cursor back to an old date for good
            # (every later sync would re-read from there): room_archive_complete and
            # Verify & Fix cover those rows. Rows at/after the old cursor still clamp.
            queued_before = len(media_queue)
            processed, earliest_failed_ts, earliest_pending_media_ts = self.prepare_messages(
                messages,
                member_dir,
                media_queue,
                cursor_floor=last_ts if ignore_cursor else None,
                given_up=self._given_up_ids(state_key, messages),
            )
            for item in media_queue[queued_before:]:
                # Lets process_media_queue count failed tries and MediaCursorTracker find the member.
                item["state_key"] = state_key
            # Taken now: other members append to a shared queue during the awaits below.
            queued_paths = {item["path"] for item in media_queue[queued_before:]}
            # A hold of an earlier sync says nothing about the rows read now. If this sync
            # stops before update_sync_state, its queue must not release that hold: a row
            # that failed to normalize queued no media.
            if (self.sync_state.get(state_key) or {}).pop("media_hold_release_ts", None) is not None:
                logger.info("media_cursor_hold", state_key=state_key, queued=len(queued_paths), held=False)

            member_block = {
                "id": mid,
                "name": mname,
                "group_id": gid,
                "portrait": member.get("portrait"),
                "thumbnail": member.get("thumbnail"),
                "phone_image": member.get("phone_image"),
                "group_thumbnail": group.get("thumbnail"),
            }

            def mutate(
                current: Optional[Any],
            ) -> tuple[Optional[Any], tuple[list[dict[str, Any]], list[dict[str, Any]], bool]]:
                # Merge against the file as it is NOW, under the lock — not the copy
                # read before the API call. Another writer (e.g. a favorite toggle)
                # may have rewritten it since; merging the stale copy would drop
                # that change, and the other writer's stale copy would drop ours.
                if not isinstance(current, dict) and not corrupt and existing_file.exists():
                    # Readable at the pre-read, unreadable now (a corrupt pre-read was
                    # already logged above). Falls back to the pre-read copy.
                    logger.warning(
                        "messages.json unreadable at write time; merging the earlier read",
                        member_id=mid,
                        group_id=gid,
                    )
                base = current.get("messages", []) if isinstance(current, dict) else existing_msgs
                base_ids = {m.get("id") for m in base}
                new_msgs = [m for m in processed if m["id"] not in base_ids]
                # Dedupe (Upsert: prefer fresh API data, but preserve locally-derived
                # media metadata the API never returns — see _merge_messages).
                merged = self._merge_messages(base, processed, group_id=gid, member_id=mid)
                merged.sort(key=lambda x: x.get("timestamp") or "")
                export_data = {
                    "exported_at": datetime.now(timezone.utc).isoformat() + "Z",
                    "member": member_block,
                    "total_messages": len(merged),
                    "message_type_counts": self._type_counts(merged),
                    "messages": merged,
                }
                # First write of this member's archive (file absent, not merely
                # unreadable); evaluated under the lock like the merge itself.
                initial = current is None and not existing_file.exists()
                # The inclusive cursor re-reads the newest message on every sync.
                # When the archive is otherwise identical, keep the file as it is:
                # a rewrite with only a new exported_at changes its mtime, which
                # readers take as new content (e.g. a stat-based HTTP ETag).
                if isinstance(current, dict) and _without_exported_at(current) == _without_exported_at(export_data):
                    logger.debug("messages.json unchanged; write skipped", member_id=mid, group_id=gid)
                    return None, (merged, new_msgs, initial)
                return export_data, (merged, new_msgs, initial)

            wrote, (merged, new_msgs, initial_sync) = await asyncio.to_thread(
                self._locked_update, existing_file, mutate, on_corrupt="keep_on_write"
            )
            if not wrote:
                # The messages never hit disk — do NOT advance the cursor, or the next
                # sync would skip them permanently. Abort this member; retry next run.
                logger.error("Skipping cursor advance: messages.json write failed", member=mname)
                return 0

            # Update State. Kept synchronous (NOT offloaded to a thread): callers gather
            # sync_member across groups, all sharing self.sync_state — running the
            # mutate+serialize on the event loop keeps it atomic under cooperative
            # scheduling. (The messages.json write above writes a local dict, so it is
            # safe to offload.)
            if recovering:
                # The rebuilt history comes from the group timeline, which never
                # holds pre-subscription messages, so a corrupt-file rebuild loses
                # the backfilled ones. Re-arm the backfill (merging is idempotent;
                # the server keeps serving them). update_sync_state saves below.
                (self.sync_state.get(state_key) or {}).pop("past_backfilled_at", None)
            max_id = max(x["id"] for x in merged) if merged else 0
            newest_ts = max((x.get("timestamp") or "" for x in merged), default=None)
            # If any message failed to normalize, do NOT advance the cursor to or
            # past it. The next sync fetches published_at >= cursor (inclusive), so
            # an un-clamped cursor would filter the failed message out forever —
            # silent data loss. Clamping to the earliest failure re-fetches it (and
            # its successful siblings, idempotently) next run. A failed message with
            # no timestamp clamps to "" (full re-fetch) — safe over lossy.
            if earliest_failed_ts is not None and newest_ts is not None:
                newest_ts = min(newest_ts, earliest_failed_ts)
            # Also hold the cursor behind any message whose media is still queued
            # (not yet confirmed on disk). If the media phase is interrupted, the
            # next timestamp-filtered sync re-fetches these messages and re-downloads.
            # Media that is unavailable for good stops doing so once it was given up
            # (see given_up_media): prepare_messages no longer queues it.
            # MediaCursorTracker moves the cursor on to release_ts as the media lands.
            release_ts: Optional[str] = None
            if earliest_pending_media_ts is not None and newest_ts is not None:
                if earliest_pending_media_ts < newest_ts:
                    release_ts = newest_ts
                    newest_ts = earliest_pending_media_ts
            self.update_sync_state(gid, mid, max_id, len(merged), last_ts=newest_ts, release_ts=release_ts)
            self._holders[state_key] = (self._hold_mark(state_key), queued_paths)
            if release_ts is not None:
                logger.info("media_cursor_hold", state_key=state_key, queued=len(queued_paths), held=True)

            if on_new_messages is not None and new_msgs and not recovering and not ignore_cursor:
                member_info = {
                    "group_id": gid,
                    "group_name": group["name"],
                    "member_id": mid,
                    "member_name": member["name"],
                    "member_dir": member_dir,
                    "phone_image": member.get("phone_image"),
                    "initial_sync": initial_sync,
                }
                await self._notify_new_messages(on_new_messages, member_info, new_msgs)

            return len(processed)

        except (SessionExpiredError, RefreshFailedError, StorageFullError):
            # Neither is "no new messages": propagate so the caller can prompt
            # re-login (or report the full drive) instead of a successful empty sync.
            raise
        except Exception as e:
            # Only the type: the exception text (or its traceback) may quote message content.
            logger.error(
                "Error syncing member",
                member=mname,
                member_id=mid,
                group_id=gid,
                error_type=type(e).__name__,
                **_error_origin(e),
            )
            return 0

    def prepare_messages(
        self,
        messages: list[dict[str, Any]],
        member_dir: Path,
        queue: list[dict[str, Any]],
        *,
        cursor_floor: Optional[str] = None,
        given_up: Collection[int] = (),
    ) -> tuple[list[dict[str, Any]], Optional[str], Optional[str]]:
        """
        Normalize messages and queue media downloads.

        Args:
            messages: List of raw message dicts.
            member_dir: Directory for member's files.
            queue: Media download waiting queue.
            cursor_floor: When set, only messages whose ``published_at`` is at or
                after it count toward ``earliest_failed_ts`` and
                ``earliest_pending_media_ts`` (older ones are still queued, and
                logged when they fail). None (default): every message counts.
            given_up: Ids of messages whose missing media is not queued any more (see
                :meth:`given_up_media`); it does not count toward
                ``earliest_pending_media_ts`` either. How many were left out is logged.

        Returns:
            A tuple ``(processed, earliest_failed_ts, earliest_pending_media_ts)``.
            ``processed`` is the list of normalized message dicts.
            ``earliest_failed_ts`` is the ``published_at`` of the oldest message that
            failed to normalize (``""`` if such a message had no timestamp), or ``None``
            if every message processed. The caller must not advance the sync cursor to or past
            ``earliest_failed_ts`` — doing so would drop the failed message
            permanently on the next timestamp-filtered sync.
            ``earliest_pending_media_ts`` is the ``published_at`` (or ``""`` if none) of
            the oldest message whose media was queued for download; ``None`` if no media
            was queued. The caller must not advance the cursor past it.

        Rows whose ``id`` is not an integer (:func:`pysaka.net_policy.as_int_id`) are
        dropped: not queued, not stored, not checked on disk and not counted in
        ``earliest_failed_ts``; they are counted in a ``Messages refused`` warning
        (``reason=bad_id``). A media path that would leave ``member_dir`` is dropped
        the same way (``reason=outside_member_dir``).
        """
        processed = []
        earliest_failed_ts: Optional[str] = None
        earliest_pending_media_ts: Optional[str] = None
        below_floor_pending = 0
        below_floor_failed = 0
        refused_ids = 0
        refused_paths = 0
        given_up_skipped = 0
        for msg in messages:
            # Ids name files: a row whose id cannot is dropped, not failed. Retrying
            # never fixes it, so it must not hold the cursor (security audit
            # 2026-11-13, ledger C-T5), and nothing is queued, stored or stat()ed.
            msg_id = as_int_id(msg.get("id")) if isinstance(msg, dict) else None
            if msg_id is None:
                refused_ids += 1
                continue
            if type(msg["id"]) is not int:
                msg = {**msg, "id": msg_id}
            try:
                # Normalize core fields
                p_msg = normalize_message(msg)
                msg_type = p_msg["type"]
                raw_type = p_msg.pop("_raw_type", "text")  # Remove internal helper field

                # Media
                media_url = msg.get("file") or msg.get("thumbnail")
                if media_url:
                    ext = get_media_extension(media_url, raw_type)

                    subdir = "other"
                    if msg_type == "picture":
                        subdir = "picture"
                    elif msg_type == "video":
                        subdir = "video"
                    elif msg_type == "voice":
                        subdir = "voice"

                    filepath = member_dir / subdir / f"{msg_id}.{ext}"
                    if not is_contained(filepath, member_dir, strict=True):
                        refused_paths += 1
                        continue

                    # Compute presence the same way scan_member_media does: absent OR zero-byte = missing.
                    media_present = media_file_is_present(filepath)

                    # Logic: If file doesn't exist or is zero-byte, queue it.
                    if not media_present and msg_id in given_up:
                        given_up_skipped += 1
                    elif not media_present:
                        queue.append(
                            {
                                "url": media_url,
                                "path": filepath,
                                "timestamp": msg.get("published_at"),
                                "message_id": msg_id,
                                "media_type": msg_type,
                                "member_dir": member_dir,
                            }
                        )
                        # Hold the cursor behind this message until its media is on
                        # disk, so an interrupted download is re-fetched next run.
                        pending_ts = msg.get("published_at") or ""
                        if cursor_floor is None or pending_ts >= cursor_floor:
                            if earliest_pending_media_ts is None or pending_ts < earliest_pending_media_ts:
                                earliest_pending_media_ts = pending_ts
                        else:
                            below_floor_pending += 1

                    p_msg["media_file"] = str(filepath.relative_to(self.output_dir))

                    # Extract dimensions if file exists (already downloaded or will be processed)
                    if media_present:
                        width, height = get_media_dimensions(filepath, msg_type)
                        if width and height:
                            p_msg["width"] = width
                            p_msg["height"] = height

                # Skip empty text messages (see _is_skipped_empty; room_archive_complete
                # uses the same rule, so a skipped message is never expected on disk).
                if _is_skipped_empty(msg):
                    logger.debug("Skipping empty text message", message_id=msg.get("id"))
                    continue

                processed.append(p_msg)
            except Exception as e:
                mid = msg.get("id")
                # Track the oldest failure's timestamp so the caller can hold the
                # cursor behind it and re-fetch next run instead of losing it.
                failed_ts = msg.get("published_at") or ""
                if cursor_floor is None or failed_ts >= cursor_floor:
                    if earliest_failed_ts is None or failed_ts < earliest_failed_ts:
                        earliest_failed_ts = failed_ts
                else:
                    below_floor_failed += 1
                # Only the type: the exception text may quote the message that failed.
                logger.error("Prepare error", message_id=mid, error_type=type(e).__name__, **_error_origin(e))
        if refused_ids:
            logger.warning("Messages refused", reason="bad_id", count=refused_ids)
        if refused_paths:
            logger.warning("Messages refused", reason="outside_member_dir", count=refused_paths)
        if given_up_skipped:
            logger.info("Media not queued: given up", member_dir=member_dir.name, count=given_up_skipped)
        if below_floor_pending or below_floor_failed:
            logger.debug(
                "Old rows excluded from cursor clamp",
                member_dir=member_dir.name,
                cursor_floor=cursor_floor,
                pending_media=below_floor_pending,
                failed=below_floor_failed,
            )
        return processed, earliest_failed_ts, earliest_pending_media_ts

    # Media metadata derived locally from the downloaded file — the message API
    # never returns these fields. Each sync re-fetches an overlapping window and
    # rebuilds messages from the API, so a whole-object upsert would drop them on
    # every re-sync. width/height are also recomputed in prepare_messages for
    # on-disk files, but is_muted/media_duration are computed only once (at
    # download, in process_media_queue), so carrying them forward here is what
    # keeps them alive across re-syncs.
    #
    # media_file is the pointer to the already-downloaded file. It is only set in
    # prepare_messages when the API still returns a media URL, so when a member
    # withdraws a post (state -> canceled, URL stripped) the fresh record omits it.
    # Inheriting it keeps the archived media reachable; dropping it would orphan a
    # file that can no longer be re-downloaded (PY-MGR-02). A genuine media change
    # sets a fresh media_file, which wins (inheritance only fills an omitted field).
    _LOCAL_DERIVED_FIELDS = ("width", "height", "media_duration", "is_muted", "media_file")

    @staticmethod
    def _merge_messages(
        existing_msgs: list[dict[str, Any]],
        processed: list[dict[str, Any]],
        *,
        group_id: Optional[int] = None,
        member_id: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        """Upsert ``processed`` over ``existing_msgs`` (prefer fresh API data),
        carrying forward locally-derived media metadata the API cannot supply.

        A field is only inherited from the stored record when the fresh message
        omits it — a freshly re-derived value (e.g. is_muted recomputed on a
        re-download) always wins. A canceled (withdrawn) message arrives without
        text: it keeps the ``content`` captured earlier and the first non-empty
        ``canceled_at`` seen. A fresh row without ``canceled_at`` (the API sent no
        ``updated_at``) inherits the stored one; when none is stored yet (or a
        stored ``None`` from an earlier write), the fresh value is recorded.

        ``group_id`` / ``member_id`` only label the log lines: ``info`` when a stored
        message turns canceled (ids, ``canceled_at`` and whether its content was
        kept, never the text), ``debug`` when a canceled message is first stored.
        """
        merged = {m["id"]: m for m in existing_msgs}
        for pm in processed:
            prev = merged.get(pm["id"])
            if prev:
                for key in SyncManager._LOCAL_DERIVED_FIELDS:
                    if key not in pm and key in prev:
                        pm[key] = prev[key]
                if pm.get("state") in CANCELED_STATES:
                    # A withdrawn message comes back without text: keep what we
                    # captured before the withdrawal, and the first cancel time seen.
                    if not pm.get("content") and prev.get("content"):
                        pm["content"] = prev["content"]
                    if prev.get("canceled_at"):
                        pm["canceled_at"] = prev["canceled_at"]
                    if prev.get("state") not in CANCELED_STATES:
                        logger.info(
                            "Stored message turned canceled",
                            group_id=group_id,
                            member_id=member_id,
                            message_id=pm["id"],
                            canceled_at=pm.get("canceled_at"),
                            content_kept=bool(pm.get("content")),
                        )
            elif pm.get("state") in CANCELED_STATES:
                logger.debug(
                    "Canceled message stored without earlier copy",
                    group_id=group_id,
                    member_id=member_id,
                    message_id=pm["id"],
                    canceled_at=pm.get("canceled_at"),
                )
            merged[pm["id"]] = pm
        return list(merged.values())

    def scan_member_media(self, member_dir: Path) -> dict[str, Any]:
        """
        Offline scan of a member's messages.json for missing media.

        A media file is 'missing' if it does not exist OR has zero bytes.
        Expected paths are resolved as ``self.output_dir / msg["media_file"]``.

        Returns:
            ``{"checked": int, "missing": list[dict], "unresolved": list[dict],
            "error": str | None}`` where each missing descriptor is
            ``{"message_id", "media_type", "path": Path, "timestamp"}`` and each
            ``unresolved`` descriptor is ``{"message_id", "media_type", "timestamp"}``
            (no path). ``unresolved`` lists media-type messages that have no recorded
            ``media_file`` (the media URL was absent at sync time, e.g. a
            source-removed stub): they cannot be located or verified on disk, so they
            are reported separately rather than silently ignored — otherwise the
            result would claim 'all present' while such media is genuinely absent.
            A ``media_file`` that is not a string or is not strictly inside
            ``output_dir`` is also listed in ``unresolved`` (no path) and never checked on disk.

            ``error`` is ``None`` for a readable manifest. When messages.json cannot
            be used it is set to a stable id so callers can distinguish it from a
            fully-synced member (which also yields checked=0/missing=[]):
            ``"manifest_missing"`` (absent), ``"manifest_unreadable"`` (present but
            corrupt/unreadable), or ``"manifest_invalid"`` (valid JSON but not an
            object). In every case the zero/empty counts are still returned.
        """
        result: dict[str, Any] = {"checked": 0, "missing": [], "unresolved": [], "error": None}
        refused = 0
        messages_file = member_dir / "messages.json"
        if not messages_file.exists():
            # An absent manifest is NOT the same as a fully-synced member (which also
            # yields checked=0/missing=[]). Signal it distinctly so callers can tell
            # "nothing synced yet" apart from "all present".
            result["error"] = "manifest_missing"
            return result
        try:
            with open(messages_file, encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:  # noqa: BLE001
            # A corrupt/unreadable manifest must be surfaced, not collapsed into a
            # clean-looking empty result that reads as "fully synced".
            logger.warning(
                "saka.scan.manifest_unreadable", file=_short_path(messages_file), error_type=type(e).__name__
            )
            result["error"] = "manifest_unreadable"
            return result

        if not isinstance(data, dict):
            logger.warning("saka.scan.manifest_invalid", file=_short_path(messages_file))
            result["error"] = "manifest_invalid"
            return result

        for msg in data.get("messages", []):
            mtype = msg.get("type")
            if mtype not in ("picture", "video", "voice"):
                continue
            media_file = msg.get("media_file")
            if not media_file:
                # A withdrawn post (state in _MEDIA_STRIPPING_STATES, e.g.
                # "canceled" — the member withdrew it, which strips its media)
                # legitimately has no media and is NOT a completeness gap. The state
                # is recorded on disk; skip it silently. Any OTHER non-published
                # state falls through and is surfaced below, so an unexpected or
                # transient state can't silently hide a real gap.
                state = msg.get("state")
                if state in _MEDIA_STRIPPING_STATES:
                    continue
                # Otherwise: a published media-type message with no recorded media
                # path — genuinely unaccounted. Surface it so completeness is never
                # overclaimed.
                result["unresolved"].append(
                    {
                        "message_id": msg.get("id"),
                        "media_type": mtype,
                        "timestamp": msg.get("timestamp") or msg.get("published_at"),
                    }
                )
                continue
            if not isinstance(media_file, str) or not is_contained(
                self.output_dir / media_file, self.output_dir, strict=True
            ):
                # A stored path that leaves the archive is never checked or re-downloaded
                # (security audit 2026-11-13: Verify & Fix recreated it). Paths into other
                # folders of the archive stay "missing", as before (rename tests rely on it).
                refused += 1
                result["unresolved"].append(
                    {
                        "message_id": msg.get("id"),
                        "media_type": mtype,
                        "timestamp": msg.get("timestamp") or msg.get("published_at"),
                    }
                )
                continue
            result["checked"] += 1
            path = self.output_dir / media_file
            present = media_file_is_present(path)
            if not present:
                result["missing"].append(
                    {
                        "message_id": msg.get("id"),
                        "media_type": mtype,
                        "path": path,
                        "timestamp": msg.get("timestamp") or msg.get("published_at"),
                    }
                )
        if refused:
            logger.warning("saka.scan.media_file_refused", count=refused)
        return result

    async def process_media_queue(
        self,
        session: aiohttp.ClientSession,
        queue: list[dict[str, Any]],
        concurrency: int = 5,
        progress_callback: Optional[Any] = None,
        item_callback: Optional[Any] = None,
        *,
        run: Optional[MediaRun] = None,
    ) -> dict[Path, dict[int, dict[str, Any]]]:
        """
        Downloads files in the queue.

        Concurrency is managed by the caller's session wrapper (PooledSession)
        which acquires/releases pool slots per HTTP request. The ``concurrency``
        parameter is kept for backward compatibility but is no longer used
        internally.

        Args:
            session: Active aiohttp session (or PooledSession wrapper).
            queue: List of media items to download.
            concurrency: Deprecated — kept for backward compatibility.
            progress_callback: Optional ``(completed, total)`` callback (sync or
                async), called after each successful download; ``completed``
                counts successes only.
            item_callback: Optional ``(ok)`` callback (sync or async), called
                once per item: ``True`` after a successful download, ``False``
                after a failed one or when the item is refused (see below), so a
                caller can count processed items. Not called for an item that
                ended in ``StorageFullError``.
            run: Optional :class:`MediaRun` of the sync this call belongs to: the
                same object for every call of one sync of this manager (one per
                ``SyncManager`` and sync), given to :meth:`settle_media_run`
                after the last one.

        A callback that raises is logged (``Media queue callback failed``, with
        the callback name and error type) and never stops the downloads.

        Items whose ``path`` is not a ``Path`` (or string) are refused with
        ``reason="bad_path"``, and those whose ``path`` is not strictly inside this
        manager's ``output_dir`` with ``reason="outside_output_dir"``. Neither is
        downloaded (``item_callback(False)``); each reason gets one
        ``Media items refused`` warning with its ``count``.

        For items that :meth:`sync_member` queued (they carry ``state_key``), a file
        that does not exist on the server, or whose URL is refused, is counted in
        ``sync_state``, which is saved once at the end; after enough tries it is given
        up (see :meth:`given_up_media`). A later success drops the count.

        A file whose download ended on HTTP 403 is never counted here. With ``run``,
        such a file that :meth:`sync_member` queued is held in the run, which also
        counts every file this call downloaded (queued by :meth:`sync_member` or
        not); :meth:`settle_media_run` decides about the held files. Without
        ``run`` the manager keeps nothing about a 403. (The client holds what a
        path's last download left for :meth:`Client.take_unavailable_reason`, a 403
        as a 404, until it is taken or that path is downloaded again; for an item
        without ``state_key`` nothing here takes it.)

        Returns:
            Dict mapping member_dir to {message_id: metadata_dict} for downloaded media.
            metadata_dict contains: width, height, media_duration, is_muted (as applicable).

        Raises:
            StorageFullError: the drive is full. Raised after every item has
                finished and ``sync_state`` was saved; the items that failed for
                this are not counted as unavailable.
        """
        if not queue:
            return {}

        async def _call_safely(callback: Any, name: str, *args: Any) -> None:
            # A caller's callback must never abort the queue (and lose the
            # metadata of files already downloaded).
            try:
                if asyncio.iscoroutinefunction(callback):
                    await callback(*args)
                else:
                    callback(*args)
            except Exception as e:
                logger.warning("Media queue callback failed", callback=name, error_type=type(e).__name__)

        # Concurrency is managed by the caller's PooledSession / AdaptivePool.
        # No local semaphore needed — each HTTP request in download_file
        # acquires a pool slot via the session wrapper.
        total = len(queue)
        completed = 0
        refused = {"bad_path": 0, "outside_output_dir": 0}
        state_changed = False
        # Group metadata by member_dir for efficient batch updates
        metadata_by_dir: dict[Path, dict[int, dict[str, Any]]] = {}

        async def worker(item: dict[str, Any]) -> None:
            nonlocal completed, state_changed
            raw_path = item.get("path")
            path = Path(raw_path) if isinstance(raw_path, str) else raw_path
            if not isinstance(path, Path) or not is_contained(path, self.output_dir, strict=True):
                refused["bad_path" if not isinstance(path, Path) else "outside_output_dir"] += 1
                if item_callback:
                    await _call_safely(item_callback, "item", False)
                return
            # For the run, only a file this call downloads counts as fetched.
            was_present = run is not None and media_file_is_present(path)
            res = await self.client.download_file(session, item["url"], path, item["timestamp"])
            if run is not None and res and item["url"] and not was_present:
                run.fetched += 1
            if item.get("state_key"):
                if res:
                    state_changed |= self._forget_unavailable(item)
                    if run is not None:
                        run.held.pop(path, None)  # held earlier in this run, fetched after all
                else:
                    reason = (
                        self.client.take_unavailable_reason(path)
                        if run is None
                        else self.client.take_unavailable_reason(path, include_conditional=True)
                    )
                    if run is not None and reason == "http_403":
                        run.held[path] = item  # counted or not by settle_media_run
                    elif isinstance(reason, str):
                        state_changed |= self._count_unavailable(item, path, reason)
            if res:
                media_type = item.get("media_type", "")
                member_dir = item.get("member_dir")
                if member_dir:
                    metadata: dict[str, Any] = {}

                    # Extract dimensions for pictures and videos
                    if media_type in ("picture", "video"):
                        width, height = get_media_dimensions(path, media_type)
                        if width and height:
                            metadata["width"] = width
                            metadata["height"] = height

                    # Extract audio metadata for videos and voice messages
                    if media_type in ("video", "voice"):
                        audio_meta = get_audio_metadata(path, media_type)
                        if audio_meta.get("duration") is not None:
                            metadata["media_duration"] = audio_meta["duration"]
                        if audio_meta.get("is_muted") is not None:
                            metadata["is_muted"] = audio_meta["is_muted"]

                    if metadata:
                        if member_dir not in metadata_by_dir:
                            metadata_by_dir[member_dir] = {}
                        metadata_by_dir[member_dir][item["message_id"]] = metadata

                completed += 1
                if progress_callback:
                    await _call_safely(progress_callback, "progress", completed, total)
            if item_callback:
                await _call_safely(item_callback, "item", bool(res))

        # Let every worker finish before raising, so the tries counted so far are saved.
        results = await asyncio.gather(*[worker(item) for item in queue], return_exceptions=True)
        for reason, count in refused.items():
            if count:
                logger.warning("Media items refused", reason=reason, count=count)
        if state_changed:
            self.save_sync_state()  # logs its own failure; the tries are then counted again
        errors = [r for r in results if isinstance(r, BaseException)]
        if errors:
            raise next((e for e in errors if isinstance(e, StorageFullError)), errors[0])
        return metadata_by_dir

    def settle_media_run(self, run: MediaRun) -> dict[str, int]:
        """Decide about the files that ``run`` held for a 403; call it once, after the sync's last media queue.

        ``run`` must be one that only this manager was given (one per
        ``SyncManager`` and sync): its held items are counted in this manager's
        ``sync_state``.

        When the run downloaded at least one file, each held file that is still
        missing gets one failed try counted with the reason ``http_403``, by the
        rule of every other reason (``MEDIA_GIVE_UP_TRIES`` tries,
        ``MEDIA_GIVE_UP_INTERVAL`` apart; see :meth:`given_up_media`), and
        ``sync_state`` is saved when a try was counted. A held file that is on disk
        by now (for example because another queue item of the run fetched it) is
        not counted. When the run downloaded nothing, nothing is counted and the
        held files are asked for again at the next sync. Either way the run is
        emptied, so a second settle counts nothing. Logs ``Media run settled``
        with the three counts.

        It changes and saves ``sync_state`` the way :meth:`process_media_queue`
        does: call it from the event loop, not from a worker thread. It looks at
        the disk at most once per held file.

        Returns:
            ``{"held": n, "fetched": n, "counted": n}``: the files held for a 403
            (also those on disk by now), the files the run downloaded, and the
            tries counted now (a try within ``MEDIA_GIVE_UP_INTERVAL`` of the last
            counted one is not).

        Raises:
            StorageFullError: the drive is full when ``sync_state`` is saved.
        """
        held, fetched = len(run.held), run.fetched
        counted = 0
        if fetched:
            for path, item in run.held.items():
                # A held file that is on disk by now is not unavailable.
                if not media_file_is_present(path):
                    counted += int(self._count_unavailable(item, path, "http_403"))
        run.held.clear()
        run.fetched = 0
        if counted:
            self.save_sync_state()  # logs its own failure; the tries are then counted again
        logger.info("Media run settled", held=held, fetched=fetched, counted=counted)
        return {"held": held, "fetched": fetched, "counted": counted}

    def save_owed_media(self, queue: list[dict[str, Any]]) -> bool:
        """Save a media queue, so that the next run can download what is still owed.

        Writes ``<output_dir>/media_owed.json`` (``OWED_MEDIA_FILE``), replacing the
        list saved before: ``{"version": 1, "saved_at": <UTC ISO>, "items": [...]}``,
        each item with all of its keys, ``path`` and ``member_dir`` relative to
        ``output_dir``, plus ``"complete": <bool>``. An item without a ``path``, with
        a ``path`` or ``member_dir`` that is not a path, or with one that is not
        below ``output_dir``, is left out: ``complete`` is then False, and
        ``owed_media_not_saved`` gives a ``count`` per ``reason`` (``no_path``,
        ``bad_path``, ``outside_output_dir``).

        The file also keeps, per member of the items, the cursor hold at this
        moment (``"holds"``: ``media_hold_release_ts`` and ``last_sync``).
        ``complete`` is also False, logged as ``owed_media_saved_incomplete``, when
        a held member of ``queue`` has files that may be missing from it: this
        manager must have queued them (:meth:`sync_member`) or loaded them in a
        complete list, and each must be in ``queue`` or on disk. And it stays False
        after :meth:`load_owed_media` returned ``complete`` False, until
        :meth:`clear_owed_media`.

        The file holds the signed media URLs: it stays in the archive folder and
        is removed by :meth:`clear_owed_media`. Logs
        ``media_url_lifetime`` (seconds until the URLs of ``queue`` expire, see
        :func:`pysaka.url_lifetime_seconds`). Blocking.

        Returns:
            True when the file was written, False when the write failed (logged).

        Raises:
            StorageFullError: the drive is full; the file keeps its previous content.
        """
        lifetimes = [url_lifetime_seconds(item.get("url", "")) for item in queue]
        known = [seconds for seconds in lifetimes if seconds is not None]
        logger.info(
            "media_url_lifetime",
            min_seconds=min(known, default=None),
            max_seconds=max(known, default=None),
            unknown=len(lifetimes) - len(known),
        )
        items: list[dict[str, Any]] = []
        left_out = {"no_path": 0, "bad_path": 0, "outside_output_dir": 0}
        for item in queue:
            if "path" not in item:
                left_out["no_path"] += 1
                continue
            stored = dict(item)
            try:
                stored["path"] = Path(item["path"]).relative_to(self.output_dir).as_posix()
                if item.get("member_dir") is not None:
                    stored["member_dir"] = Path(item["member_dir"]).relative_to(self.output_dir).as_posix()
            except TypeError:
                left_out["bad_path"] += 1
                continue
            except ValueError:
                left_out["outside_output_dir"] += 1
                continue
            items.append(stored)
        for reason, count in left_out.items():
            if count:
                logger.warning("owed_media_not_saved", reason=reason, count=count)
        keys = {item["state_key"] for item in items if isinstance(item.get("state_key"), str)}
        paths = {Path(item["path"]) for item in queue if isinstance(item.get("path"), (str, Path))}
        unknown = sum(1 for key in keys if not self._knows_every_holder(key, paths))
        complete = len(items) == len(queue) and not unknown and not self._owed_incomplete
        if not complete:
            logger.info(
                "owed_media_saved_incomplete",
                left_out=len(queue) - len(items),
                unknown_members=unknown,
                loaded_incomplete=self._owed_incomplete,
            )
        document = {
            "version": 1,
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "complete": complete,
            "holds": {key: self._hold_mark(key) for key in sorted(keys)},
            "items": items,
        }
        return self._atomic_write_json(self.output_dir / self.OWED_MEDIA_FILE, document)

    def _hold_mark(self, state_key: str) -> list[Any]:
        """What identifies the member's cursor hold: ``[media_hold_release_ts, last_sync]``.

        ``last_sync`` tells two syncs apart that ended on the same release value.
        """
        entry = self.sync_state.get(state_key)
        if not isinstance(entry, dict):
            entry = {}
        return [entry.get("media_hold_release_ts"), entry.get("last_sync")]

    def _knows_every_holder(self, state_key: str, paths: set[Path]) -> bool:
        """True when no file that holds the member's cursor can be missing from ``paths``."""
        mark = self._hold_mark(state_key)
        if mark[0] is None:  # no hold: nothing a tracker could release
            return True
        known = self._holders.get(state_key)
        if known is None or known[0] != mark:
            return False
        return all(path in paths or media_file_is_present(path) for path in known[1])

    def load_owed_media(self) -> dict[str, Any]:
        """The media that :meth:`save_owed_media` saved and that is still owed.

        ``items`` go to :meth:`process_media_queue` and :meth:`settle_media_run`
        like freshly queued ones. ``expired_items`` are still owed too, but their
        URL is past its ``Expires``, so there is nothing to download from it. Build
        a tracker only when ``complete`` is True, and from both lists::

            MediaCursorTracker(manager, loaded["items"] + loaded["expired_items"])

        A file the tracker does not know cannot hold a cursor. Build it at once, before
        any :meth:`sync_member` call. When ``complete`` is False, download ``items``
        without a tracker: the cursor stays held, and the next history read queues
        everything again.

        A list that is not complete also makes every later :meth:`save_owed_media`
        of this manager write ``complete`` False, until :meth:`clear_owed_media`.

        The file is not changed. It is treated as untrusted: a bad entry is
        refused, never raised.

        Returns:
            ``{"items": [...], "expired_items": [...], "total": n, "saved": n,
            "expired": n, "refused": n, "complete": bool}``. Both lists have the
            saved keys, ``path`` and ``member_dir`` as ``Path`` below
            ``output_dir``; entries saved twice are returned twice. ``total`` counts
            the entries of the file, ``saved`` those whose file is already on disk
            (in neither list), ``expired`` those in ``expired_items``. ``refused``
            counts the entries that are malformed, whose ``path`` or ``member_dir``
            is absolute, holds ``..`` or resolves (links followed) to somewhere not
            below ``output_dir/messages``, whose ``path`` is not below its
            ``member_dir``, or whose folder cannot exist (a file in the way, or
            checking it fails). ``complete`` is False when an entry was refused, or
            the file does not say ``"complete": true``, or a member that has a cursor
            hold now has another one in ``sync_state`` than the file was saved with (a
            sync ran since).
            Without a list (no file, or it cannot be read, is not such a document
            or has another version: ``owed_media_unreadable`` with a ``reason``)
            both lists are empty, the counts zero and ``complete`` True. Blocking
            (looks at the disk).
        """
        result: dict[str, Any] = {
            "items": [],
            "expired_items": [],
            "total": 0,
            "saved": 0,
            "expired": 0,
            "refused": 0,
            "complete": True,
        }
        try:
            with open(self.output_dir / self.OWED_MEDIA_FILE, encoding="utf-8") as f:
                document = json.load(f)
        except FileNotFoundError:
            return result
        except (OSError, ValueError, RecursionError) as e:
            reason = "read_error" if isinstance(e, OSError) else "not_json"
            logger.warning("owed_media_unreadable", reason=reason, error_type=type(e).__name__)
            return result
        if not isinstance(document, dict) or document.get("version") != 1:
            reason = "version" if isinstance(document, dict) else "not_an_object"
            logger.warning("owed_media_unreadable", reason=reason)
            return result
        entries = document.get("items")
        if not isinstance(entries, list):
            logger.warning("owed_media_unreadable", reason="no_item_list")
            return result

        result["total"] = len(entries)
        messages_root = self.output_dir.resolve() / "messages"
        for entry in entries:
            item = self._owed_item(entry, messages_root)
            if item is None:
                result["refused"] += 1
                continue
            if media_file_is_present(item["path"]):
                result["saved"] += 1
                continue
            lifetime = url_lifetime_seconds(item["url"])
            if lifetime is not None and lifetime <= 0:
                result["expired"] += 1
                result["expired_items"].append(item)
                continue
            result["items"].append(item)
        holds = document.get("holds")
        if not isinstance(holds, dict):
            holds = {}
        owed = [*result["items"], *result["expired_items"]]
        keys = set(holds) | {item["state_key"] for item in owed if "state_key" in item}
        marks = {key: self._hold_mark(key) for key in keys}
        # Without a hold now there is nothing to release: settle skips the member, and a
        # later hold has another mark. A member that finished must not spoil the others.
        stale = sum(1 for key in keys if marks[key][0] is not None and holds.get(key) != marks[key])
        result["complete"] = result["refused"] == 0 and document.get("complete") is True and not stale
        if result["complete"]:
            for key in keys:
                self._holders[key] = (marks[key], {item["path"] for item in owed if item.get("state_key") == key})
        else:
            self._owed_incomplete = True
        logger.info(
            "owed_media_loaded",
            total=result["total"],
            remaining=len(result["items"]),
            saved=result["saved"],
            expired=result["expired"],
            refused=result["refused"],
            complete=result["complete"],
            changed_holds=stale,
        )
        return result

    def _owed_item(self, entry: Any, root: Path) -> Optional[dict[str, Any]]:
        """The queue item of one saved entry, or None when it is malformed or not below ``root``."""
        if not isinstance(entry, dict) or "timestamp" not in entry:
            return None
        url = entry.get("url")
        if not isinstance(url, str) or not url:
            return None
        if not isinstance(entry["timestamp"], (str, type(None))):
            return None
        if any(key in entry and not isinstance(entry[key], str) for key in ("media_type", "kind")):
            return None
        if "message_id" in entry and (type(entry["message_id"]) is not int or entry["message_id"] < 0):
            return None
        # process_media_queue and MediaCursorTracker read message_id of items with these keys.
        has_member_dir = entry.get("member_dir") is not None
        if (has_member_dir or "state_key" in entry) and "message_id" not in entry:
            return None
        if "state_key" in entry:
            state_key = entry["state_key"]
            if not isinstance(state_key, str):
                return None
            gid, _, mid = state_key.partition("_")
            if as_int_id(gid) is None or as_int_id(mid) is None:
                return None
        path = self._owed_path(entry.get("path"), root)
        if path is None:
            return None
        item = {**entry, "path": path}
        if has_member_dir:
            member_dir = self._owed_path(entry["member_dir"], root)
            if member_dir is None or not is_contained(path.resolve(), member_dir.resolve(), strict=True):
                return None
            item["member_dir"] = member_dir
        return item

    def _owed_path(self, value: Any, root: Path) -> Optional[Path]:
        """``output_dir / value`` for a saved relative path, else None.

        None unless it resolves to somewhere below ``root`` and its nearest
        existing ancestor is a folder.
        """
        if not isinstance(value, str) or "\x00" in value:
            return None
        relative = Path(value)
        if relative.anchor or ".." in relative.parts:
            return None
        path = self.output_dir / relative
        try:
            value.encode("utf-8")  # a lone surrogate cannot name a file
            # Resolved, so that a link inside the archive cannot lead out of it.
            if not is_contained(path.resolve(), root, strict=True):
                return None
            for parent in path.parents:
                try:
                    mode = parent.stat().st_mode
                except (FileNotFoundError, NotADirectoryError):
                    continue  # not created yet, or below a file: look further up
                return path if S_ISDIR(mode) else None
        except (OSError, ValueError, RuntimeError):  # RuntimeError: a link loop
            return None
        return None

    def clear_owed_media(self) -> None:
        """Remove the list saved by :meth:`save_owed_media`, if there is one.

        Also removes the temp files (``media_owed.<8 hex digits>.tmp``, signed URLs
        too) that a process killed during a save left. A failure is logged
        (``owed_media_not_cleared``), not raised. Once the list is gone, a later
        save can say ``complete`` True again (see :meth:`load_owed_media`).
        """
        target = self.output_dir / self.OWED_MEDIA_FILE

        def remove(file: Path) -> bool:
            try:
                file.unlink(missing_ok=True)
                return True
            except OSError as e:
                logger.warning("owed_media_not_cleared", error_type=type(e).__name__)
                return False

        if remove(target):
            self._owed_incomplete = False
        try:
            # The temp names of _atomic_write_json.
            leftovers = list(self.output_dir.glob(f"{target.stem}.{'[0-9a-f]' * 8}.tmp"))
        except OSError as e:
            logger.warning("owed_media_not_cleared", error_type=type(e).__name__)
            return
        for file in leftovers:
            remove(file)

    async def update_message_metadata(self, messages_file: Path, metadata: dict[int, dict[str, Any]]) -> None:
        """
        Update messages.json with extracted media metadata.

        Args:
            messages_file: Path to messages.json file.
            metadata: Dict mapping message_id to metadata dict
                      (may contain: width, height, media_duration, is_muted).

        Runs under the file lock (see :meth:`_locked_update`). A failed write is
        logged, not raised, except on a full drive (``StorageFullError``).
        """
        if not metadata or not messages_file.exists():
            return

        def mutate(current: Optional[Any]) -> tuple[Optional[Any], None]:
            if not isinstance(current, dict):
                return None, None
            updated = False
            for msg in current.get("messages", []):
                msg_metadata = metadata.get(msg.get("id"))
                if msg_metadata:
                    for key, value in msg_metadata.items():
                        if value is not None:
                            msg[key] = value
                            updated = True
            return (current if updated else None), None

        try:
            wrote, _ = await asyncio.to_thread(self._locked_update, messages_file, mutate)
            if not wrote:
                logger.error("Failed to write message metadata", file=_short_path(messages_file))
        except StorageFullError:
            raise
        except Exception as e:
            logger.error(
                "Failed to update message metadata", file=_short_path(messages_file), error_type=type(e).__name__
            )

    async def reconcile_member_media(
        self,
        session: aiohttp.ClientSession,
        member_dir: Path,
        missing: list[dict[str, Any]],
        timeline_messages: list[dict[str, Any]],
        progress_callback: Optional[Any] = None,
    ) -> dict[str, int]:
        """
        Backfill a member's missing media using fresh URLs from a re-fetched
        timeline. Matches each missing message_id to a ``file``/``thumbnail`` URL,
        downloads via ``process_media_queue`` (hardened ``download_file``), then
        re-checks disk truth and writes back dimension metadata.

        Returns ``{"repaired", "failed", "still_missing"}``. Raises
        ``StorageFullError`` when the drive is full.
        """
        report = {"repaired": 0, "failed": 0, "still_missing": 0}
        if not missing:
            return report

        url_by_id: dict[Any, str] = {}
        for m in timeline_messages:
            url = m.get("file") or m.get("thumbnail")
            if url:
                url_by_id[m.get("id")] = url

        queue: list[dict[str, Any]] = []
        for d in missing:
            url = url_by_id.get(d["message_id"])
            if url:
                queue.append(
                    {
                        "url": url,
                        "path": d["path"],
                        "timestamp": d.get("timestamp"),
                        "message_id": d["message_id"],
                        "media_type": d["media_type"],
                        "member_dir": member_dir,
                    }
                )

        metadata_by_dir = await self.process_media_queue(session, queue, progress_callback=progress_callback)

        # Re-check disk truth: a queued item counts as repaired only if the file
        # is now present and non-empty.
        for item in queue:
            p = item["path"]
            ok = media_file_is_present(p)
            if ok:
                report["repaired"] += 1
            else:
                report["failed"] += 1
        report["still_missing"] = len(missing) - report["repaired"]

        member_meta = metadata_by_dir.get(member_dir)
        if member_meta:
            await self.update_message_metadata(member_dir / "messages.json", member_meta)
        return report
