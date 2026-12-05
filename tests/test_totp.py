import pytest

from bitwarden_autofiller.vault.totp import generate_totp


def test_totp_generates_rfc_6238_sha1_vector() -> None:
    assert (
        generate_totp(
            "otpauth://totp/example?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
            "&algorithm=SHA1&digits=8&period=30",
            timestamp=59,
        )
        == "94287082"
    )


def test_totp_generates_rfc_6238_sha256_vector() -> None:
    assert (
        generate_totp(
            "otpauth://totp/example?secret=GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
            "GEZDGNBVGY3TQOJQGEZA"
            "&algorithm=SHA256&digits=8&period=30",
            timestamp=59,
        )
        == "46119246"
    )


def test_totp_accepts_a_raw_base32_secret() -> None:
    assert generate_totp("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", timestamp=59) == "287082"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "otpauth://hotp/example?secret=JBSWY3DPEHPK3PXP",
        "otpauth://totp/example",
        "invalid-secret-000",
    ],
)
def test_totp_rejects_invalid_secrets(value: str) -> None:
    with pytest.raises(ValueError):
        generate_totp(value, timestamp=59)
