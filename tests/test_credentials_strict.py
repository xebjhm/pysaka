"""The strict calls tell "no entry" from "the store did not answer"; load and delete stay as they were."""

from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from pysaka.credentials import SERVICE_NAME, CredentialStoreError, KeyringStore, TokenManager, _service_for
from pysaka.exceptions import SakaError

TOKEN = "SECRET-TOKEN-秘密"
SESSION = {"access_token": TOKEN, "refresh_token": None, "cookies": {}}
GROUP = "hinatazaka46"


class FakeKeyring:
    """In-memory keyring whose reads and deletes can be made to fail."""

    def __init__(self):
        self.entries: dict[tuple[str, str], str] = {}
        self.fail_read = self.fail_delete = self.ignore_delete = False

    def get_password(self, service, username):
        if self.fail_read:
            raise OSError(f"locked {TOKEN}")
        return self.entries.get((service, username))

    def set_password(self, service, username, password):
        self.entries[service, username] = password

    def delete_password(self, service, username):
        if self.fail_delete:
            raise PermissionError(f"refused {TOKEN}")
        if (service, username) not in self.entries:
            raise KeyError(service)
        if not self.ignore_delete:
            del self.entries[service, username]


@pytest.fixture
def keyring(monkeypatch):
    # The plaintext residue lives in the real home directory: keep the tests away from it.
    monkeypatch.setattr(KeyringStore, "_delete_plaintext_residue", MagicMock())
    return FakeKeyring()


@pytest.fixture
def tokens(keyring):
    store = KeyringStore.__new__(KeyringStore)
    store._keyring = keyring
    manager = TokenManager.__new__(TokenManager)
    manager.store = store
    return manager


def _assert_no_secret(raised, logs):
    error = raised.value
    assert isinstance(error, SakaError)
    assert TOKEN not in str(error) and TOKEN not in repr(error.__dict__) and TOKEN not in repr(logs)
    assert error.__cause__ is None and error.__context__ is None  # they could quote the entry


def test_no_entry_is_none_and_nothing_to_delete(tokens):
    assert tokens.load_session_strict(GROUP) is None
    assert tokens.delete_session_strict(GROUP) is False


def test_stored_session_is_read_deleted_and_gone(tokens):
    tokens.save_session(GROUP, TOKEN, cookies={})
    assert tokens.load_session_strict(GROUP) == SESSION
    assert tokens.delete_session_strict(GROUP) is True
    assert tokens.load_session_strict(GROUP) is None
    KeyringStore._delete_plaintext_residue.assert_called_with(GROUP)


def test_entry_of_the_old_layout_is_seen_and_deleted_too(tokens, keyring):
    tokens.save_session(GROUP, TOKEN, cookies={})
    old = keyring.entries.pop((_service_for(GROUP), "credential"))
    keyring.entries[SERVICE_NAME, GROUP] = old

    assert tokens.load_session_strict(GROUP) == SESSION
    assert list(keyring.entries) == [(SERVICE_NAME, GROUP)]  # a strict read changes nothing
    assert tokens.delete_session_strict(GROUP) is True
    assert keyring.entries == {}


def test_store_that_fails_on_read_is_not_no_entry(tokens, keyring):
    tokens.save_session(GROUP, TOKEN)
    keyring.fail_read = True
    for call in (tokens.load_session_strict, tokens.delete_session_strict):
        with capture_logs() as logs, pytest.raises(CredentialStoreError) as raised:
            call(GROUP)
        assert (raised.value.reason, raised.value.error_type) == ("unavailable", "OSError")
        _assert_no_secret(raised, logs)
    assert keyring.entries == {}  # the delete was still tried


def test_store_that_refuses_the_delete_is_reported(tokens, keyring):
    tokens.save_session(GROUP, TOKEN, cookies={})
    keyring.fail_delete = True
    with capture_logs() as logs, pytest.raises(CredentialStoreError) as raised:
        tokens.delete_session_strict(GROUP)
    assert (raised.value.reason, raised.value.error_type) == ("not_deleted", "PermissionError")
    _assert_no_secret(raised, logs)
    assert tokens.load_session_strict(GROUP) == SESSION


def test_delete_that_only_claims_to_work_is_reported(tokens, keyring):
    tokens.save_session(GROUP, TOKEN)
    keyring.ignore_delete = True
    with pytest.raises(CredentialStoreError) as raised:
        tokens.delete_session_strict(GROUP)
    assert (raised.value.reason, raised.value.error_type) == ("not_deleted", None)


def test_entry_that_is_gone_after_a_delete_reported_as_failed_answers_false(tokens, keyring, monkeypatch):
    tokens.save_session(GROUP, TOKEN)

    def delete_and_fail(service, username):
        keyring.entries.pop((service, username), None)
        raise OSError("late")

    monkeypatch.setattr(keyring, "delete_password", delete_and_fail)
    assert tokens.delete_session_strict(GROUP) is False
    assert keyring.entries == {}


def test_store_that_fails_on_read_and_delete_is_reported(tokens, keyring):
    tokens.save_session(GROUP, TOKEN)
    keyring.fail_read = keyring.fail_delete = True
    with capture_logs() as logs, pytest.raises(CredentialStoreError) as raised:
        tokens.delete_session_strict(GROUP)
    assert raised.value.reason == "unavailable"
    _assert_no_secret(raised, logs)


@pytest.mark.parametrize("damaged", [f'{{"access_token": "{TOKEN}"', "", "[]", "null"])
def test_damaged_entry_is_an_error_not_no_entry(tokens, keyring, damaged):
    keyring.entries[_service_for(GROUP), "credential"] = damaged
    with capture_logs() as logs, pytest.raises(CredentialStoreError) as raised:
        tokens.load_session_strict(GROUP)
    assert raised.value.reason == "unreadable"
    _assert_no_secret(raised, logs)


def test_load_and_delete_still_never_raise(tokens, keyring):
    tokens.save_session(GROUP, TOKEN)
    keyring.fail_read = keyring.fail_delete = True
    assert tokens.load_session(GROUP) is None
    assert tokens.delete_session(GROUP) is None
