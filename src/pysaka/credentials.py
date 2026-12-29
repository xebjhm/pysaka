import base64
import json
import os
import platform
import threading
import zlib
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Optional

import structlog

from .exceptions import SakaError

logger = structlog.get_logger()

SERVICE_NAME = "pysaka"

# Each credential is stored under its OWN keyring service ("pysaka:<group>")
# with a single fixed entry name. keyring's Windows backend always writes the
# newest credential for a service to the bare "service" target and relocates the
# previous occupant to "user@service" (see keyring backends/Windows.py). Sharing
# one service across many groups therefore churns every credential through a
# single target, letting them clobber one another -- e.g. a routine login/token
# re-save (which happens around an app update or reinstall) overwrites the stored
# LLM API key. One credential per service removes that shared target entirely.
_ENTRY_USERNAME = "credential"


def _service_for(group: str) -> str:
    """Keyring service name isolating a single credential group."""
    return f"{SERVICE_NAME}:{group}"


# Environment variable that opts in to the insecure plaintext keyring fallback.
# Set to "1"/"true"/"yes"/"on" to allow it when no secure backend is available.
PLAINTEXT_FALLBACK_ENV = "PYSAKA_ALLOW_PLAINTEXT_KEYRING"

# Consecutive failed tests of the default keyring backend in this process (the
# probe in KeyringStore.__init__). A failed probe adds one, a successful one sets
# it back to zero. A caller may retry for as long as the OS store is out, so three
# lines are loud only for the first failure of a run and at debug, with the same
# text, for the repeats: "Default keyring backend seems broken" (warning), "No
# secure keyring backend available" (error) and TokenManager's "Keyring
# initialization failed: no secure backend available" (error). The lines of the
# opt-in plaintext fallback itself (switched, not found, also failed) are logged at
# their own level every time. The first success after a run logs
# "saka.cred.keyring_available_again" with the length of the run. The test of the
# plaintext fallback itself is not counted, but once that fallback is installed it
# is the default backend, so the next successful probe ends the run like any other.
# Guarded by _failed_probes_lock.
_failed_probes = 0
_failed_probes_lock = threading.Lock()


class NoSecureKeyringError(SakaError):
    """
    Raised when no secure OS keyring backend is available and the insecure
    plaintext fallback has not been explicitly opted in to.

    The plaintext fallback (``keyrings.alt.file.PlaintextKeyring``) only
    obfuscates data (base64+zlib) and is NOT encryption, so credentials would be
    recoverable by any user-level read. To avoid silently downgrading, we refuse
    to persist unless the caller opts in via the ``allow_plaintext_fallback``
    flag or the ``PYSAKA_ALLOW_PLAINTEXT_KEYRING`` environment variable.
    """

    # False when the failed backend test behind this error was a repeat in a run of
    # failures (see _failed_probes): TokenManager then logs its line at debug.
    _first_in_run = True


class CredentialStoreError(SakaError):
    """
    Raised by the strict calls when the credential store did not do what was asked,
    so the caller must not conclude that a credential is absent or gone.

    Carries no credential data and no text of the store's own error, only its type.

    Attributes:
        reason: ``"unavailable"`` (the store could not be asked), ``"unreadable"`` (there
            is an entry, but its content is damaged) or ``"not_deleted"`` (the entry is
            still there after the delete).
        error_type: Type name of the underlying error, or None.
    """

    def __init__(self, reason: str, error_type: Optional[str] = None):
        super().__init__(f"Credential store: {reason}" + (f" ({error_type})" if error_type else ""))
        self.reason = reason
        self.error_type = error_type


def _plaintext_fallback_env_enabled() -> bool:
    """Return True if the plaintext fallback env var opts in to the fallback."""
    return os.getenv(PLAINTEXT_FALLBACK_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _count_failed_probe() -> bool:
    """Count one failed backend test; return True if it is the first of a run."""
    global _failed_probes
    with _failed_probes_lock:
        _failed_probes += 1
        return _failed_probes == 1


def _reset_failed_probes() -> int:
    """Set the count of failed backend tests to zero; return the count before that."""
    global _failed_probes
    with _failed_probes_lock:
        failed_attempts = _failed_probes
        _failed_probes = 0
        return failed_attempts


def _refusal(first_in_run: bool) -> NoSecureKeyringError:
    """Build the error for a failed backend test without the plaintext opt-in.

    Built here so that no local of ``KeyringStore.__init__`` holds the raised error:
    that would be a reference cycle (frame, error, traceback) on every failed retry.
    """
    error = NoSecureKeyringError(
        "No secure keyring backend is available (headless/CI/container "
        "or locked Secret Service). Refusing to store credentials in "
        "plaintext. To opt in to the insecure plaintext fallback "
        "(base64+zlib obfuscation, NOT encryption), pass "
        "allow_plaintext_fallback=True or set the environment variable "
        f"{PLAINTEXT_FALLBACK_ENV}=1."
    )
    error._first_in_run = first_in_run
    return error


def _compress_data(data: str) -> str:
    """Compress and base64-encode data for storage in size-limited backends."""
    compressed = zlib.compress(data.encode("utf-8"), level=9)
    return base64.b64encode(compressed).decode("ascii")


def _decompress_data(data: str) -> str:
    """Decompress base64-encoded data."""
    try:
        compressed = base64.b64decode(data.encode("ascii"))
        return zlib.decompress(compressed).decode("utf-8")
    except Exception as e:
        # Fallback: data might not be compressed (legacy)
        logger.debug("Data not compressed (legacy format), using raw", error=str(e))
        return data


def is_windows() -> bool:
    return platform.system() == "Windows"


def get_user_data_dir() -> Path:
    """
    Get the platform-specific user data directory for pysaka.

    Returns:
        - Windows: %APPDATA%/pysaka
        - macOS: ~/Library/Application Support/pysaka
        - Linux: ~/.local/share/pysaka
    """
    system = platform.system()

    if system == "Windows":
        appdata = Path.home() / "AppData" / "Roaming" / SERVICE_NAME
    elif system == "Darwin":  # macOS
        appdata = Path.home() / "Library" / "Application Support" / SERVICE_NAME
    else:  # Linux and others
        appdata = Path.home() / ".local" / "share" / SERVICE_NAME

    appdata.mkdir(parents=True, exist_ok=True)
    return appdata


def get_auth_dir() -> Path:
    """
    Get the browser auth data directory for session persistence.

    Returns:
        Path to `{user_data_dir}/auth_data` (e.g. ~/.local/share/pysaka/auth_data)
    """
    auth_dir = get_user_data_dir() / "auth_data"
    auth_dir.mkdir(parents=True, exist_ok=True)
    return auth_dir


class CredentialStore(ABC):
    @abstractmethod
    def save(self, group: str, token_data: dict[str, Any]) -> None:
        pass

    @abstractmethod
    def load(self, group: str) -> Optional[dict[str, Any]]:
        pass

    @abstractmethod
    def delete(self, group: str) -> None:
        pass

    def load_strict(self, group: str) -> Optional[dict[str, Any]]:
        """Like ``load``, but None only when there is no entry.

        Raises:
            CredentialStoreError: If the store or the entry could not be read.
        """
        raise NotImplementedError

    def delete_strict(self, group: str) -> bool:
        """Like ``delete``, but the entry is known to be gone afterwards.

        Returns:
            True when the store accepted a delete and the entry is gone when read back.
            False when no entry was found, or when it is gone although the store reported
            the delete as failed. Nothing is stored afterwards in either case.

        Raises:
            CredentialStoreError: If the entry is still there or the store could not be asked.
        """
        raise NotImplementedError


class KeyringStore(CredentialStore):
    # Class default so instances built via __new__ (e.g. in tests that inject a
    # fake backend) still expose the attribute; __init__ overrides it with the
    # PlaintextKeyring instance only when the insecure fallback is actually used.
    _plaintext_kr: Any = None

    def __init__(self, allow_plaintext_fallback: bool = False):
        """
        Tests the default keyring backend with a write and a delete. The first failure
        in a row logs "Default keyring backend seems broken" as a warning and, when the
        fallback is not allowed, "No secure keyring backend available" as an error;
        repeats log these two lines at debug. The fallback's own lines are logged at
        their own level every time. A success after failures logs
        ``saka.cred.keyring_available_again`` (info) with ``failed_attempts``.

        Args:
            allow_plaintext_fallback: If True (or the ``PYSAKA_ALLOW_PLAINTEXT_KEYRING``
                environment variable is set), fall back to the insecure
                ``keyrings.alt.file.PlaintextKeyring`` when no secure OS backend is
                available. This only obfuscates credentials (base64+zlib), it is
                NOT encryption, so it is disabled by default. When not allowed and
                no secure backend exists, a :class:`NoSecureKeyringError` is raised
                instead of silently writing plaintext (PY-I7/SEC-3).
        """
        allow_plaintext = allow_plaintext_fallback or _plaintext_fallback_env_enabled()
        # Holds the PlaintextKeyring instance when the insecure fallback is in use,
        # so we can re-enforce restrictive file permissions on each save.
        self._plaintext_kr: Any = None
        try:
            import keyring

            # Linux Headless Fallback Logic
            # We attempt to verify the backend works. If not, we optionally try
            # keyrings.alt — but only when the caller has explicitly opted in.
            try:
                # Probe the backend with a write operation
                keyring.set_password("pysaka_probe", "probe", "ok")
                keyring.delete_password("pysaka_probe", "probe")
            except Exception as e:
                first_in_run = _count_failed_probe()
                log_broken = logger.warning if first_in_run else logger.debug
                log_broken(f"Default keyring backend seems broken (headless?): {e}")

                if not allow_plaintext:
                    # Do NOT silently downgrade to plaintext on disk. Refuse to
                    # persist unless the caller opts in explicitly (PY-I7/SEC-3).
                    log_refused = logger.error if first_in_run else logger.debug
                    log_refused(
                        "No secure keyring backend available and plaintext fallback "
                        "is not allowed. Credentials will not be written in plaintext."
                    )
                    raise _refusal(first_in_run) from e

                # Opt-in plaintext fallback
                try:
                    from keyrings.alt.file import PlaintextKeyring

                    plaintext_kr = PlaintextKeyring()
                    keyring.set_keyring(plaintext_kr)
                    logger.warning(
                        "Switched to insecure PlaintextKeyring (keyrings.alt) fallback. "
                        "Credentials are only obfuscated (base64+zlib), NOT encrypted."
                    )

                    # Verify fallback
                    keyring.set_password("pysaka_probe", "probe", "ok")
                    keyring.delete_password("pysaka_probe", "probe")

                    # On POSIX, tighten permissions on the plaintext store file so
                    # it is not world/group-readable.
                    self._plaintext_kr = plaintext_kr
                    self._secure_plaintext_file(plaintext_kr)
                except ImportError:
                    logger.error("keyrings.alt not found. Cannot provide fallback.")
                    raise e from None
                except NoSecureKeyringError:
                    raise
                except Exception as fallback_error:
                    logger.error(f"Fallback backend also failed: {fallback_error}")
                    raise e from None
            else:
                failed_attempts = _reset_failed_probes()
                if failed_attempts:
                    logger.info("saka.cred.keyring_available_again", failed_attempts=failed_attempts)

            self._keyring = keyring
        except ImportError:
            raise SakaError("keyring package is not installed.") from None

    @staticmethod
    def _secure_plaintext_file(plaintext_kr: Any) -> None:
        """
        On POSIX, set restrictive (0600) permissions on the PlaintextKeyring store
        file if it can be located. Best-effort: any failure is logged and ignored
        (e.g. Windows has no POSIX permissions, file may not exist yet).
        """
        if is_windows():
            return
        try:
            file_path = getattr(plaintext_kr, "file_path", None)
            if not file_path:
                return
            path = Path(file_path)
            if path.exists():
                os.chmod(path, 0o600)
                logger.debug("Restricted plaintext keyring file permissions to 0600", path=str(path))
        except Exception as e:
            logger.warning(f"Could not set restrictive permissions on plaintext keyring file: {e}")

    def save(self, group: str, token_data: dict[str, Any]) -> None:
        # Keyring stores strings - compress JSON to fit Windows Credential Manager limits
        try:
            json_data = json.dumps(token_data)
            compressed = _compress_data(json_data)
            self._keyring.set_password(_service_for(group), _ENTRY_USERNAME, compressed)
        except Exception as e:
            raise SakaError(f"Failed to save credentials to keyring: {e}") from e

        # When the insecure plaintext fallback is in use, re-enforce restrictive
        # permissions on the store file (it may have been (re)created by the write).
        if self._plaintext_kr is not None:
            self._secure_plaintext_file(self._plaintext_kr)

    def load(self, group: str) -> Optional[dict[str, Any]]:
        try:
            data = self._keyring.get_password(_service_for(group), _ENTRY_USERNAME)
            if data is None:
                # Fall back to the old shared-service layout and migrate it, so
                # users upgrading from a pre-fix version keep their credentials.
                data = self._migrate_legacy(group)
            if data:
                # Decompress (handles legacy uncompressed data automatically)
                json_data = _decompress_data(data)
                return json.loads(json_data)
        except Exception as e:
            # Greppable id so corrupt/undecodable stored data (a real problem) is
            # distinguishable in logs from the legitimate "never stored" case, which
            # returns None without logging here.
            logger.warning("saka.cred.load_failed", group=group, error=str(e))
        return None

    def load_strict(self, group: str) -> Optional[dict[str, Any]]:
        """See :meth:`CredentialStore.load_strict`. Reads the old shared-service
        entry too, but leaves its migration to :meth:`load`."""
        for service, username in self._entries(group):
            data = self._read_entry(service, username, group)
            if data is not None:
                break
        else:
            return None
        error_type: Optional[str] = None
        try:
            content = json.loads(_decompress_data(data))
            if isinstance(content, dict):
                return content
        except Exception as e:
            error_type = type(e).__name__
        # Raised outside the handler: a JSON error holds the whole entry, tokens included.
        logger.warning("saka.cred.strict_load_failed", group=group, reason="unreadable", error_type=error_type)
        raise CredentialStoreError("unreadable", error_type)

    @staticmethod
    def _entries(group: str) -> tuple[tuple[str, str], tuple[str, str]]:
        """Where a credential can be: its own service, then the old shared one."""
        return (_service_for(group), _ENTRY_USERNAME), (SERVICE_NAME, group)

    def _read_entry(self, service: str, username: str, group: str) -> Optional[str]:
        """One raw entry, None when absent; raises CredentialStoreError when the store fails."""
        try:
            data: Optional[str] = self._keyring.get_password(service, username)
            return data
        except Exception as e:
            error_type = type(e).__name__
        logger.warning("saka.cred.strict_read_failed", group=group, reason="unavailable", error_type=error_type)
        raise CredentialStoreError("unavailable", error_type)

    def _migrate_legacy(self, group: str) -> Optional[str]:
        """Read a credential written under the old shared-service layout
        (service=SERVICE_NAME, username=group) and move it to its own service."""
        legacy = self._keyring.get_password(SERVICE_NAME, group)
        if legacy is None:
            return None
        # Write the isolated copy FIRST. If this fails the migration did NOT happen:
        # surface it (raise) rather than returning the credential as if migrated, and
        # critically do NOT fall through to the delete below — deleting the legacy
        # entry after a failed write would destroy the only surviving copy. Raising
        # leaves the legacy entry intact so the next load retries the migration.
        try:
            self._keyring.set_password(_service_for(group), _ENTRY_USERNAME, legacy)
        except Exception as e:
            logger.error("saka.cred.migrate_write_failed", group=group, error=str(e))
            raise SakaError(f"Failed to migrate legacy credential for {group}: {e}") from e
        # Isolated copy is safely written; the legacy entry can now be removed.
        # delete_password's username guard only removes the matching entry, so this
        # never disturbs another group still on the shared service. A delete failure
        # only leaves harmless residue (the isolated copy is authoritative and new
        # saves never touch the shared service), so log it but don't fail the load.
        try:
            self._keyring.delete_password(SERVICE_NAME, group)
            logger.info("Migrated credential to isolated keyring service", group=group)
        except Exception as e:
            logger.warning("saka.cred.migrate_delete_failed", group=group, error=str(e))
        return legacy

    def delete(self, group: str) -> None:
        # Delete both the isolated credential and any legacy shared-service entry.
        for service, username in ((_service_for(group), _ENTRY_USERNAME), (SERVICE_NAME, group)):
            try:
                self._keyring.delete_password(service, username)
                logger.debug("Deleted credentials from keyring", service=service, group=group)
            except Exception as e:
                logger.debug("Keyring delete failed (may not exist)", service=service, group=group, error=str(e))

        self._delete_plaintext_residue(group)

    def delete_strict(self, group: str) -> bool:
        """See :meth:`CredentialStore.delete_strict`. Covers the old shared-service
        entry; residue in ``keyrings.alt`` is removed as in :meth:`delete`, unchecked."""
        deleted = False
        failure: Optional[CredentialStoreError] = None
        for service, username in self._entries(group):
            try:
                if self._read_entry(service, username, group) is None:
                    continue
            except CredentialStoreError:
                pass  # unknown: still try to delete; the read below decides
            error_type: Optional[str] = None
            try:
                self._keyring.delete_password(service, username)
            except Exception as e:
                error_type = type(e).__name__
            try:
                # Backends raise the same error for "absent" and "refused": only reading back tells.
                if self._read_entry(service, username, group) is None:
                    deleted = deleted or error_type is None
                    continue
                failure = CredentialStoreError("not_deleted", error_type)
            except CredentialStoreError as e:
                failure = e
        self._delete_plaintext_residue(group)
        if failure is not None:
            logger.warning(
                "saka.cred.strict_delete_failed", group=group, reason=failure.reason, error_type=failure.error_type
            )
            raise failure
        logger.debug("Credential known to be gone", group=group, deleted=deleted)
        return deleted

    @staticmethod
    def _delete_plaintext_residue(group: str) -> None:
        # Explicitly clean up keyrings.alt (Plaintext) residue for both layouts.
        # This handles cases where a user switched between Headless/GUI environments.
        try:
            import keyrings.alt.file

            alt_kr = keyrings.alt.file.PlaintextKeyring()
            for service, username in ((_service_for(group), _ENTRY_USERNAME), (SERVICE_NAME, group)):
                try:
                    alt_kr.delete_password(service, username)
                    logger.debug("Cleaned up residue from keyrings.alt", service=service, group=group)
                except Exception as e:
                    logger.debug(
                        "keyrings.alt delete failed (may not exist)", service=service, group=group, error=str(e)
                    )
        except ImportError:
            pass


class TokenManager:
    """
    Manages token storage using Keyring.
    Strictly requires a working keyring backend.
    """

    def __init__(self, allow_plaintext_fallback: bool = False):
        """
        Args:
            allow_plaintext_fallback: Passed to :class:`KeyringStore`. When that refuses
                with :class:`NoSecureKeyringError`, the error is logged at error level for
                the first failed backend test in a row and at debug for the repeats.
        """
        try:
            self.store = KeyringStore(allow_plaintext_fallback=allow_plaintext_fallback)
            logger.debug("Using KeyringStore")
        except NoSecureKeyringError as e:
            # Preserve the clear opt-in guidance instead of wrapping it in a
            # generic message (PY-I7/SEC-3).
            log_failed = logger.error if e._first_in_run else logger.debug
            log_failed("Keyring initialization failed: no secure backend available")
            raise
        except Exception as e:
            logger.error(f"Keyring initialization failed: {e}")
            raise SakaError(f"Secure storage (keyring) is required but failed to initialize: {e}") from e

    def save_session(
        self,
        group: str,
        access_token: str,
        refresh_token: Optional[str] = None,
        cookies: Optional[dict[Any, Any]] = None,
    ) -> None:
        data = {"access_token": access_token, "refresh_token": refresh_token, "cookies": cookies}
        self.store.save(group, data)
        logger.info(f"Session saved for {group}")

    def load_session(self, group: str) -> Optional[dict[str, Any]]:
        data = self.store.load(group)
        if data:
            logger.debug(
                "Session loaded",
                group=group,
                has_token=bool(data.get("access_token")),
                has_refresh=bool(data.get("refresh_token")),
            )
        else:
            logger.debug("No session found", group=group)
        return data

    def delete_session(self, group: str) -> None:
        self.store.delete(group)
        logger.info("Session deleted", group=group)

    def load_session_strict(self, group: str) -> Optional[dict[str, Any]]:
        """Like :meth:`load_session`, but None only when no session is stored.

        Raises:
            CredentialStoreError: If the store or the stored session could not be read.
        """
        return self.store.load_strict(group)

    def delete_session_strict(self, group: str) -> bool:
        """Like :meth:`delete_session`, but the session is known to be gone afterwards.

        Returns:
            True when the store accepted a delete and the session is gone when read back.
            False when no session was found, or when it is gone although the store reported
            the delete as failed. Nothing is stored afterwards in either case.

        Raises:
            CredentialStoreError: If the session is still stored or the store could not be asked.
        """
        deleted = self.store.delete_strict(group)
        logger.info("Session deleted", group=group, existed=deleted)
        return deleted


# Singleton instance
_token_manager: Optional[TokenManager] = None


def get_token_manager(allow_plaintext_fallback: bool = False) -> TokenManager:
    """
    Get the singleton TokenManager instance.

    This avoids repeated keyring probe operations and log spam
    when TokenManager is accessed from multiple modules.

    Args:
        allow_plaintext_fallback: Opt in to the insecure plaintext keyring
            fallback when no secure OS backend is available. Only applied when the
            singleton is first created (also honored via the
            ``PYSAKA_ALLOW_PLAINTEXT_KEYRING`` environment variable).
    """
    global _token_manager
    if _token_manager is None:
        _token_manager = TokenManager(allow_plaintext_fallback=allow_plaintext_fallback)
    return _token_manager
