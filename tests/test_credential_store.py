import pytest

from engine.communication import credential_store as cs


class PasswordDeleteError(Exception):
    pass


class FakeKeyring:
    class errors:
        PasswordDeleteError = PasswordDeleteError

    def __init__(self):
        self.items = {}

    def set_password(self, service, entry, secret):
        self.items[(service, entry)] = secret

    def get_password(self, service, entry):
        return self.items.get((service, entry))

    def delete_password(self, service, entry):
        if (service, entry) not in self.items:
            raise PasswordDeleteError()
        del self.items[(service, entry)]


@pytest.fixture
def fake(monkeypatch):
    keyring = FakeKeyring()
    monkeypatch.setattr(cs, "_backend", lambda: keyring)
    return keyring


def test_module_functions_keep_communication_behaviour(fake):
    ref = cs.set_credential(account="gmail", key="email_address", secret="me@example.com")
    assert ref.to_dict() == {
        "service": "data-platform.communication",
        "account": "gmail",
        "key": "email_address",
        "source": "keyring",
    }
    assert cs.get_credential(account="gmail", key="EMAIL_ADDRESS") == "me@example.com"
    assert cs.stored_keys(account="gmail") == ("email_address",)
    status = cs.credential_status(account="gmail")
    assert status["missing_keys"] == ["email_password"]
    assert status["keyring_available"] is True
    assert cs.delete_credential(account="gmail", key="email_address") is True
    assert cs.delete_credential(account="gmail", key="email_address") is False


def test_unknown_key_empty_secret_and_missing_value(fake):
    with pytest.raises(ValueError):
        cs.set_credential(account="gmail", key="one_time_code_secret", secret="x")
    with pytest.raises(ValueError):
        cs.set_credential(account="gmail", key="email_password", secret="")
    with pytest.raises(ValueError):
        cs.get_credential(account=" ", key="email_password")
    with pytest.raises(cs.CredentialNotFoundError):
        cs.get_credential(account="gmail", key="email_password")


def test_separate_store_has_its_own_service_and_keys(fake):
    accounts = cs.KeyringCredentialStore(
        service="data-platform.accounts",
        keys=frozenset({"one_time_code_secret"}),
    )
    accounts.set(account="dataworc-accounts", key="one_time_code_secret", secret="abc")
    assert accounts.get(account="dataworc-accounts", key="one_time_code_secret") == "abc"
    assert ("data-platform.accounts", "dataworc-accounts:one_time_code_secret") in fake.items
    assert cs.credential_status(account="dataworc-accounts")["missing_keys"] == ["email_address", "email_password"]
    with pytest.raises(ValueError):
        accounts.set(account="dataworc-accounts", key="email_password", secret="x")


def test_store_requires_service_and_keys():
    with pytest.raises(ValueError):
        cs.KeyringCredentialStore(service=" ", keys=frozenset({"k"}))
    with pytest.raises(ValueError):
        cs.KeyringCredentialStore(service="s", keys=frozenset())


def test_keyring_failure_is_reported_as_unavailable(monkeypatch):
    class Broken(FakeKeyring):
        def get_password(self, service, entry):
            raise RuntimeError("locked")

    monkeypatch.setattr(cs, "_backend", lambda: Broken())
    with pytest.raises(cs.CredentialStoreUnavailableError):
        cs.get_credential(account="gmail", key="email_password")
    assert cs.credential_status(account="gmail")["keyring_available"] is False
