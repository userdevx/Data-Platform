import pytest

from engine.accounts import code_secret
from engine.communication.credential_store import CredentialNotFoundError


class Store:
    def __init__(self, value=None):
        self.value = value
        self.writes = 0

    def get(self, *, account, key):
        assert (account, key) == (code_secret.ACCOUNT, code_secret.KEY)
        if self.value is None:
            raise CredentialNotFoundError("missing")
        return self.value

    def set(self, *, account, key, secret):
        self.value = secret
        self.writes += 1


def test_created_once_then_reused():
    store = Store()
    first = code_secret.load_or_create_code_secret(store)
    second = code_secret.load_or_create_code_secret(store)
    assert first == second and len(first) == 32 and store.writes == 1


@pytest.mark.parametrize("value", ["not-hex", "ab" * 8])
def test_invalid_or_short_secret_fails_closed(value):
    with pytest.raises(ValueError):
        code_secret.load_or_create_code_secret(Store(value))


def test_account_store_uses_its_own_service_and_key():
    store = code_secret.account_secret_store()
    assert store.service == "data-platform.accounts"
    assert store.keys == frozenset({"one_time_code_secret"})
