"""Short-lived authenticated encryption for the in-memory vault credential cache."""

from __future__ import annotations

import json
import os
from collections.abc import Iterable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bitwarden_autofiller.vault.items import LoginCredentials

_NONCE_SIZE = 12


class EncryptedCredentialCache:
    """Keep credential values encrypted while they are cached in this process."""

    def __init__(self) -> None:
        self._key: bytearray | None = bytearray(AESGCM.generate_key(bit_length=256))
        self._encrypted: dict[str, bytes] = {}

    def replace(self, credentials: Iterable[LoginCredentials]) -> None:
        """Encrypt a complete replacement snapshot before publishing it."""
        key = self._require_key()
        cipher = AESGCM(bytes(key))
        encrypted: dict[str, bytes] = {}
        for item in credentials:
            nonce = os.urandom(_NONCE_SIZE)
            payload = json.dumps(
                {
                    "name": item.name,
                    "username": item.username,
                    "password": item.password,
                    "totp": item.totp,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
            encrypted[item.id] = nonce + cipher.encrypt(
                nonce, payload, item.id.encode("utf-8")
            )
        self._encrypted = encrypted

    def get(self, item_id: str) -> LoginCredentials:
        """Decrypt one selected credential record."""
        key = self._require_key()
        encrypted = self._encrypted.get(item_id)
        if encrypted is None:
            raise KeyError(item_id)
        cipher = AESGCM(bytes(key))
        nonce, ciphertext = encrypted[:_NONCE_SIZE], encrypted[_NONCE_SIZE:]
        payload = cipher.decrypt(nonce, ciphertext, item_id.encode("utf-8"))
        values = json.loads(payload)
        if not isinstance(values, dict):
            raise ValueError("Encrypted credential cache entry is invalid")
        return LoginCredentials(
            id=item_id,
            username=_optional_string(values.get("username")),
            password=_optional_string(values.get("password")),
            totp=_optional_string(values.get("totp")),
            name=_optional_string(values.get("name")),
        )

    def clear(self) -> None:
        """Discard every encrypted record without discarding the cache key."""
        self._encrypted.clear()

    def close(self) -> None:
        """Discard records and overwrite the mutable reference to the key."""
        self.clear()
        if self._key is not None:
            self._key[:] = b"\0" * len(self._key)
            self._key = None

    def __len__(self) -> int:
        return len(self._encrypted)

    def _require_key(self) -> bytearray:
        if self._key is None:
            raise RuntimeError("Encrypted credential cache is closed")
        return self._key


def _optional_string(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value or None
    raise ValueError("Encrypted credential cache entry is invalid")
