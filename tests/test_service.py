from __future__ import annotations

import re
from typing import Any

import pytest

from bitwarden_autofiller.vault.items import LoginCredentials, LoginSummary
from bitwarden_autofiller.vault.service import (
    ItemNotMatchedError,
    VaultNotSyncedError,
    VaultService,
)


class FakeBitwardenCLI:
    def __init__(self) -> None:
        self.calls: list[tuple[list[str], str]] = []
        self.items: list[dict[str, Any]] = [
            {
                "id": "steam-login",
                "type": 1,
                "name": "Steam personal",
                "login": {
                    "username": "alice",
                    "password": "selected-cache-password",
                    "totp": "otpauth://totp/example?secret=JBSWY3DPEHPK3PXP",
                    "uris": [{"uri": "pcprocess://steam"}],
                },
            },
            {
                "id": "mail-login",
                "type": 1,
                "name": "Mail",
                "login": {
                    "username": "alice@example.test",
                    "password": "unrelated-secret",
                    "uris": [{"uri": "pcprocess://mail"}],
                },
            },
        ]

    def command(self, arguments: list[str], *, session_key: str) -> dict[str, Any]:
        self.calls.append((arguments, session_key))
        if arguments == ["list", "items"]:
            return {"success": True, "data": {"data": self.items}}
        if arguments == ["sync"]:
            return {"success": True}
        raise AssertionError(f"Unexpected CLI call: {arguments!r}")

    def raw_command(self, arguments: list[str], *, session_key: str) -> str:
        self.calls.append((arguments, session_key))
        if arguments == ["get", "totp", "steam-login"]:
            return "987654\n"
        raise AssertionError(f"Unexpected CLI call: {arguments!r}")


def test_listing_uses_safe_summaries_and_encrypted_credential_cache() -> None:
    cli = FakeBitwardenCLI()
    service = VaultService(cli, "session-key-for-tests")
    service.sync()

    assert service.list_matches("steam") == (
        LoginSummary(
            "steam-login",
            "Steam personal",
            "alice",
            ("pcprocess://steam",),
            has_totp=True,
        ),
    )
    assert "unrelated-secret" not in repr(service.list_matches("steam"))
    assert "alice" not in repr(service._summaries)
    assert "Steam personal" not in repr(service._summaries)
    ciphertext = b"".join(service._encrypted_credentials._encrypted.values())
    assert b"alice" not in ciphertext
    assert b"Steam personal" not in ciphertext
    assert b"selected-cache-password" not in ciphertext
    assert b"JBSWY3DPEHPK3PXP" not in ciphertext


def test_service_decrypts_only_the_selected_cached_login() -> None:
    cli = FakeBitwardenCLI()
    service = VaultService(cli, "session-key-for-tests")
    service.sync()
    cli.calls.clear()

    credentials = service.get_login("steam", "steam-login")

    assert credentials == LoginCredentials(
        "steam-login",
        username="alice",
        password="selected-cache-password",
        totp="otpauth://totp/example?secret=JBSWY3DPEHPK3PXP",
        uris=("pcprocess://steam",),
        name="Steam personal",
    )
    assert cli.calls == []


def test_verified_match_uses_only_the_cached_snapshot() -> None:
    cli = FakeBitwardenCLI()
    service = VaultService(cli, "session-key-for-tests")
    service.sync()
    summary = service.list_matches("steam")[0]
    cli.calls.clear()

    credentials = service.get_login(
        "steam",
        "steam-login",
        verified_summary=summary,
    )

    assert credentials.id == "steam-login"
    assert cli.calls == []


def test_manual_sync_refreshes_cached_credentials() -> None:
    cli = FakeBitwardenCLI()
    service = VaultService(cli, "session-key-for-tests")
    service.sync()
    cli.items[0]["login"]["password"] = "newly-synced-password"

    service.sync()
    cli.calls.clear()

    assert service.get_login("steam", "steam-login").password == "newly-synced-password"
    assert cli.calls == []


def test_vault_logs_include_match_counts_but_not_account_data(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cli = FakeBitwardenCLI()
    service = VaultService(cli, "session-key-for-tests")
    service.sync()

    with caplog.at_level("DEBUG", logger="bitwarden_autofiller"):
        service.list_matches("steam")

    assert "1 matching login(s)" in caplog.text
    assert "steam-login" not in caplog.text
    assert "alice" not in caplog.text
    assert "steam" not in caplog.text


def test_service_refuses_to_return_an_item_mapped_to_another_app() -> None:
    cli = FakeBitwardenCLI()
    service = VaultService(cli, "session-key-for-tests")
    service.sync()

    with pytest.raises(ItemNotMatchedError):
        service.get_login("steam", "mail-login")

    assert [arguments for arguments, _ in cli.calls] == [["sync"], ["list", "items"]]


def test_service_rejects_a_mapping_that_changed_after_refresh() -> None:
    cli = FakeBitwardenCLI()
    service = VaultService(cli, "session-key-for-tests")
    service.sync()
    summary = LoginSummary(
        "steam-login", "Steam personal", "alice", ("pcprocess://steam",)
    )
    cli.items[0]["login"]["uris"] = [{"uri": "pcprocess://mail"}]
    service.sync()

    with pytest.raises(ItemNotMatchedError, match="not mapped"):
        service.get_login("steam", "steam-login", verified_summary=summary)


def test_totp_is_generated_from_the_encrypted_cache_without_cli_calls() -> None:
    cli = FakeBitwardenCLI()
    service = VaultService(cli, "session-key-for-tests")
    service.sync()
    cli.calls.clear()

    assert re.fullmatch(r"\d{6}", service.get_totp("steam", "steam-login"))
    assert cli.calls == []


def test_totp_lookup_returns_empty_when_none_is_configured() -> None:
    cli = FakeBitwardenCLI()
    cli.items[0]["login"]["totp"] = None
    service = VaultService(cli, "session-key-for-tests")
    service.sync()
    cli.calls.clear()

    assert service.get_totp("steam", "steam-login") == ""
    assert cli.calls == []


@pytest.mark.parametrize(
    "seed",
    [
        "steam://sensitive-steam-seed",
        "otpauth://hotp/example?secret=JBSWY3DPEHPK3PXP",
        "invalid-secret-000",
    ],
)
def test_totp_with_unsupported_format_requests_the_code_from_the_cli(
    seed: str,
) -> None:
    cli = FakeBitwardenCLI()
    cli.items[0]["login"]["totp"] = seed
    service = VaultService(cli, "session-key-for-tests")
    service.sync()
    cli.calls.clear()

    assert service.get_totp("steam", "steam-login") == "987654"

    assert [arguments for arguments, _ in cli.calls] == [["get", "totp", "steam-login"]]
    assert [session_key for _, session_key in cli.calls] == ["session-key-for-tests"]


def test_totp_fallback_logs_the_reason_without_seed_or_code(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cli = FakeBitwardenCLI()
    cli.items[0]["login"]["totp"] = "steam://sensitive-steam-seed"
    service = VaultService(cli, "session-key-for-tests")
    service.sync()

    with caplog.at_level("DEBUG", logger="bitwarden_autofiller"):
        assert service.get_totp("steam", "steam-login") == "987654"

    assert "requesting the current code" in caplog.text
    assert "sensitive-steam-seed" not in caplog.text
    assert "987654" not in caplog.text


def test_service_requires_a_successful_sync_before_lookups() -> None:
    service = VaultService(FakeBitwardenCLI(), "session-key-for-tests")

    with pytest.raises(VaultNotSyncedError, match="Synchronize the vault"):
        service.list_matches("steam")


def test_failed_sync_discards_the_old_cache() -> None:
    cli = FakeBitwardenCLI()
    service = VaultService(cli, "session-key-for-tests")
    service.sync()

    def fail_list(arguments: list[str], *, session_key: str) -> dict[str, Any]:
        if arguments == ["sync"]:
            return {"success": True}
        raise ValueError("mock list failure")

    cli.command = fail_list  # type: ignore[method-assign]
    with pytest.raises(ValueError, match="mock list failure"):
        service.sync()
    with pytest.raises(VaultNotSyncedError):
        service.list_matches("steam")


def test_close_clears_the_held_session_key_and_encrypted_cache() -> None:
    service = VaultService(FakeBitwardenCLI(), "session-key-for-tests")
    service.sync()

    service.close()

    assert len(service._encrypted_credentials) == 0
    with pytest.raises(RuntimeError, match="closed"):
        service.list_matches("steam")
