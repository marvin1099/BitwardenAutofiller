"""Local RFC 6238 TOTP generation for cached Bitwarden TOTP seeds."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import struct
import time
from urllib.parse import parse_qs, urlsplit


def generate_totp(value: str, *, timestamp: float | None = None) -> str:
    """Generate a TOTP value from a Base32 seed or an ``otpauth://totp`` URI."""
    secret = value
    algorithm = "sha1"
    digits = 6
    period = 30
    if value.casefold().startswith("otpauth://"):
        parsed = urlsplit(value)
        if parsed.scheme.casefold() != "otpauth" or parsed.netloc.casefold() != "totp":
            raise ValueError("Unsupported Bitwarden TOTP format")
        parameters = parse_qs(parsed.query)
        secret = _parameter(parameters, "secret")
        algorithm = _parameter(parameters, "algorithm", "SHA1").casefold()
        digits = _integer_parameter(parameters, "digits", 6)
        period = _integer_parameter(parameters, "period", 30)

    if algorithm not in {"sha1", "sha256", "sha512"}:
        raise ValueError("Unsupported TOTP hashing algorithm")
    if not 6 <= digits <= 10:
        raise ValueError("Unsupported TOTP digit count")
    if period < 1:
        raise ValueError("TOTP period must be positive")

    normalized_secret = "".join(secret.split()).replace("-", "").upper()
    normalized_secret += "=" * (-len(normalized_secret) % 8)
    try:
        key = base64.b32decode(normalized_secret, casefold=True)
    except (ValueError, binascii.Error) as error:
        raise ValueError("Bitwarden returned an invalid TOTP secret") from error
    if not key:
        raise ValueError("Bitwarden returned an empty TOTP secret")

    current_time = time.time() if timestamp is None else timestamp
    if current_time < 0:
        raise ValueError("TOTP timestamp cannot be negative")
    counter = int(current_time // period)
    digest = hmac.new(
        key, struct.pack(">Q", counter), getattr(hashlib, algorithm)
    ).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10**digits)).zfill(digits)


def _parameter(parameters: dict[str, list[str]], name: str, default: str = "") -> str:
    values = parameters.get(name)
    value = values[0] if values else default
    if not value:
        raise ValueError(f"Bitwarden TOTP URI has no {name}")
    return value


def _integer_parameter(
    parameters: dict[str, list[str]], name: str, default: int
) -> int:
    value = _parameter(parameters, name, str(default))
    try:
        return int(value)
    except ValueError as error:
        raise ValueError(f"Bitwarden TOTP URI has an invalid {name}") from error
