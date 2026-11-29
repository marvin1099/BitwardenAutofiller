import pytest
from cryptography.exceptions import InvalidTag

from bitwarden_autofiller.vault.credential_cache import EncryptedCredentialCache
from bitwarden_autofiller.vault.items import LoginCredentials


def test_cache_encrypts_credentials_and_decrypts_one_requested_item() -> None:
    cache = EncryptedCredentialCache()
    cache.replace(
        (
            LoginCredentials(
                "one",
                username="private-user",
                password="private-password",
                totp="private-totp-seed",
                name="private-login-name",
            ),
            LoginCredentials("two", username="other-user", password="other-password"),
        )
    )

    stored = b"".join(cache._encrypted.values())
    assert b"private-user" not in stored
    assert b"private-login-name" not in stored
    assert b"private-password" not in stored
    assert b"private-totp-seed" not in stored
    assert cache.get("one") == LoginCredentials(
        "one",
        username="private-user",
        password="private-password",
        totp="private-totp-seed",
        name="private-login-name",
    )


def test_cache_authenticates_encrypted_records() -> None:
    cache = EncryptedCredentialCache()
    cache.replace((LoginCredentials("one", password="private-password"),))
    nonce_and_ciphertext = bytearray(cache._encrypted["one"])
    nonce_and_ciphertext[-1] ^= 0x01
    cache._encrypted["one"] = bytes(nonce_and_ciphertext)

    with pytest.raises(InvalidTag):
        cache.get("one")


def test_closed_cache_cannot_be_used() -> None:
    cache = EncryptedCredentialCache()
    cache.replace((LoginCredentials("one", password="private-password"),))

    cache.close()

    with pytest.raises(RuntimeError, match="closed"):
        cache.get("one")
