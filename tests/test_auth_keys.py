"""Kite key storage: whitespace trimmed, status reports where key/secret come from, bad checksum explained."""

import pytest

from mmm.broker import auth


class FakeKeyring:
    def __init__(self):
        self.d = {}

    def get_password(self, svc, name):
        return self.d.get((svc, name))

    def set_password(self, svc, name, value):
        self.d[(svc, name)] = value


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("MMM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("KITE_API_KEY", raising=False)
    monkeypatch.delenv("KITE_API_SECRET", raising=False)
    from mmm import settings

    settings.get_secrets.cache_clear()
    s = auth.TokenStore()
    s._keyring = FakeKeyring()
    monkeypatch.setattr(auth, "TokenStore", lambda: s)
    yield s
    settings.get_secrets.cache_clear()


def test_set_keys_trims_and_status_needs_secret(store):
    store._write_session(api_key="abc")              # key copied over from the old PC, secret not
    st = auth.auth_status()
    assert st["api_key_configured"] is False and st["api_secret_source"] == "missing" and st["api_key_source"] == "session_file"
    store.set_keys("  abc \n", " s3cret\t")
    assert store.api_key() == "abc" and store.api_secret() == "s3cret"
    st = auth.auth_status()
    assert st["api_key_configured"] is True and st["api_secret_source"] == "credential_manager"
    with pytest.raises(ValueError):
        store.set_keys("abc", "  ")


def test_invalid_checksum_gets_a_plain_explanation(store, monkeypatch):
    store.set_keys("abc", "wrong")

    class Boom:
        def __init__(self, *_a, **_k):
            pass

        def generate_session(self, *_a, **_k):
            raise RuntimeError("Invalid `checksum`.")

    monkeypatch.setattr(auth, "ReadOnlyKite", Boom)
    monkeypatch.setattr(auth, "_make_kite", lambda key: object())
    with pytest.raises(RuntimeError, match="set-keys"):
        auth.exchange_request_token("rt")
