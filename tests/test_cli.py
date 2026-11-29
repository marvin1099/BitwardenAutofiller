from collections.abc import Sequence
from pathlib import Path

import pytest

from bitwarden_autofiller import cli
from bitwarden_autofiller.desktop import app_identity
from bitwarden_autofiller.desktop.app_identity import (
    ActiveApplicationUnavailable,
    ActiveWindowIdentity,
)
from bitwarden_autofiller.desktop.diagnostics import DiagnosticItem
from bitwarden_autofiller.desktop.platforms import InputBackendError
from bitwarden_autofiller.filling.actions import Action
from bitwarden_autofiller.filling.execution import InputAdapter, PartialFillError
from bitwarden_autofiller.filling.workflow import FillResult
from bitwarden_autofiller.vault.bitwarden import BitwardenCLIError
from bitwarden_autofiller.vault.items import LoginSummary


class FakeService:
    def __init__(self, matches: tuple[LoginSummary, ...] | None = None) -> None:
        self.matches = (
            matches
            if matches is not None
            else (LoginSummary("one", "First", "alice", ("pcprocess://steam",)),)
        )
        self.synced = False
        self.closed = False
        self.requested_app_ids: list[str] = []

    def sync(self) -> None:
        self.synced = True

    def list_matches(self, app_id: str) -> tuple[LoginSummary, ...]:
        self.requested_app_ids.append(app_id)
        return self.matches

    def close(self) -> None:
        self.closed = True


class FakeInput:
    def __init__(self) -> None:
        self.closed = False
        self.operations: list[tuple[str, str]] = []

    def close(self) -> None:
        self.closed = True

    def type_text(self, text: str) -> None:
        self.operations.append(("type", text))

    def press_key(self, key: str) -> None:
        self.operations.append(("key", key))

    def copy_text(self, text: str) -> None:
        self.operations.append(("copy", text))


def setup_cli(
    monkeypatch: pytest.MonkeyPatch,
    *,
    service: FakeService | None = None,
    input_adapter: FakeInput | None = None,
) -> tuple[FakeService, FakeInput]:
    fake_service = service or FakeService()
    fake_input = input_adapter or FakeInput()
    monkeypatch.setattr(cli, "BitwardenCLI", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(
        cli, "authenticate_vault", lambda _client, *, email=None: fake_service
    )
    monkeypatch.setattr(cli, "create_input_adapter", lambda: fake_input)

    def resolve(explicit_app_id: str | None = None, **_: object) -> str:
        return explicit_app_id or "steam"

    monkeypatch.setattr(cli, "resolve_app_id", resolve)
    monkeypatch.setattr(app_identity, "resolve_app_id", resolve)
    monkeypatch.setattr(
        app_identity,
        "resolve_active_window_identity",
        lambda **_: ActiveWindowIdentity("steam", "test-window", "test"),
    )

    def fake_fill(
        _service: object,
        _app_id: str,
        _actions: Sequence[Action],
        input_adapter: InputAdapter,
        *,
        account_hint: str | None = None,
        before_input: object = None,
    ) -> FillResult:
        del account_hint
        if callable(before_input):
            before_input()
        input_adapter.type_text("test")
        return FillResult(matched_items=1, selected_items=1, input_operations=3)

    monkeypatch.setattr(cli, "fill_for_app", fake_fill)
    return fake_service, fake_input


def test_cli_exposes_only_nonsecret_authentication_options() -> None:
    parser = cli.build_parser()

    with pytest.raises(SystemExit) as raised:
        parser.parse_args(["--password", "must-not-be-accepted"])

    assert raised.value.code == 2


def test_cli_diagnostics_do_not_connect_to_vault_or_create_input(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    checked_commands: list[str | None] = []

    def collect(*, active_app_command: str | None = None) -> tuple[DiagnosticItem, ...]:
        checked_commands.append(active_app_command)
        return (DiagnosticItem("Clipboard", "available", "No contents read."),)

    def unexpected(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("Diagnostics must not access the vault or send input")

    monkeypatch.setattr(cli, "collect_diagnostics", collect)
    monkeypatch.setattr(cli, "BitwardenCLI", unexpected)
    monkeypatch.setattr(cli, "authenticate_vault", unexpected)
    monkeypatch.setattr(cli, "create_input_adapter", unexpected)

    assert (
        cli.main(["--diagnose", "--active-app-command", "trusted-active-pid-command"])
        == 0
    )

    assert checked_commands == ["trusted-active-pid-command"]
    output = capsys.readouterr().out
    assert "Desktop diagnostics (no input was sent)" in output
    assert "Clipboard: available" in output


def test_cli_can_generate_a_profile_uri_without_vault_access(
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = cli.main(["--generate-uri", "--app-id", "steam", "--actions", "147"])

    assert result == 0
    assert capsys.readouterr().out.strip() == "pcprocess://steam?actions=147"


def test_cli_forwards_account_hint_for_the_hint_action(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_cli(monkeypatch)
    hints: list[str | None] = []

    def fill_with_hint(
        _service: object,
        _app_id: str,
        _actions: Sequence[Action],
        input_adapter: InputAdapter,
        *,
        account_hint: str | None = None,
        before_input: object = None,
    ) -> FillResult:
        hints.append(account_hint)
        if callable(before_input):
            before_input()
        input_adapter.type_text("test")
        return FillResult(matched_items=1, selected_items=1, input_operations=1)

    monkeypatch.setattr(cli, "fill_for_app", fill_with_hint)

    assert (
        cli.main(
            [
                "--app-id",
                "steam",
                "--actions",
                "CE14",
                "--account-hint",
                "alice",
                "--delay",
                "0",
            ]
        )
        == 0
    )

    assert hints == ["alice"]
    assert "Completed 1 selected login" in capsys.readouterr().out


def test_cli_fills_and_closes_service_and_input_adapter(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    service, input_adapter = setup_cli(monkeypatch)

    result = cli.main(
        [
            "--app-id",
            "steam",
            "--delay",
            "0",
            "--email",
            "alice@example.test",
        ]
    )

    assert result == 0
    assert service.synced
    assert service.closed
    assert input_adapter.closed
    assert "3 input operation(s)" in capsys.readouterr().out


def test_cli_passes_bitwarden_ca_options_to_local_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup_cli(monkeypatch)
    certificate = Path("/tmp/test-bw-ca.pem")
    created: list[tuple[Path, bool, Path | None]] = []

    def fake_bw(
        executable: Path,
        *,
        use_system_ca: bool,
        ca_certificate: Path | None,
    ) -> object:
        created.append((executable, use_system_ca, ca_certificate))
        return object()

    monkeypatch.setattr(cli, "BitwardenCLI", fake_bw)

    assert (
        cli.main(
            [
                "--app-id",
                "steam",
                "--delay",
                "0",
                "--no-bw-system-ca",
                "--bw-ca-certificate",
                str(certificate),
            ]
        )
        == 0
    )

    assert created == [(Path("bw"), False, certificate)]


def test_cli_detects_active_app_after_the_focus_countdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _ = setup_cli(monkeypatch)
    events: list[str] = []
    monkeypatch.setattr(
        "bitwarden_autofiller.cli.time.sleep", lambda _: events.append("countdown")
    )

    def detect(*_args: str | None, active_app_command: str | None = None) -> str:
        events.append(f"detect:{active_app_command}")
        return "steam"

    monkeypatch.setattr(cli, "resolve_app_id", detect)
    monkeypatch.setattr(app_identity, "resolve_app_id", detect)

    def detect_identity(
        *, active_app_command: str | None = None
    ) -> ActiveWindowIdentity:
        events.append(f"detect:{active_app_command}")
        return ActiveWindowIdentity("steam", "test-window", "test")

    monkeypatch.setattr(app_identity, "resolve_active_window_identity", detect_identity)

    assert (
        cli.main(["--delay", "3", "--active-app-command", "get-active-window-pid"]) == 0
    )

    assert events == [
        "countdown",
        "detect:get-active-window-pid",
        "detect:get-active-window-pid",
    ]
    assert service.requested_app_ids == ["steam"]


def test_cli_uses_the_first_match_uri_profile_when_actions_are_not_overridden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = FakeService(
        (LoginSummary("one", "First", "alice", ("pcprocess://steam?actions=14",)),)
    )
    input_adapter = FakeInput()
    monkeypatch.setattr(cli, "BitwardenCLI", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(
        cli, "authenticate_vault", lambda _client, *, email=None: service
    )

    def resolve(explicit_app_id: str | None = None, **_: object) -> str:
        return explicit_app_id or "steam"

    monkeypatch.setattr(cli, "resolve_app_id", resolve)
    monkeypatch.setattr(app_identity, "resolve_app_id", resolve)
    monkeypatch.setattr(
        app_identity,
        "resolve_active_window_identity",
        lambda **_: ActiveWindowIdentity("steam", "test-window", "test"),
    )
    monkeypatch.setattr(cli, "create_input_adapter", lambda: input_adapter)

    assert cli.main(["--app-id", "steam", "--delay", "0"]) == 0

    assert input_adapter.closed


def test_cli_reports_unmapped_app_without_opening_input_backend(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    service, input_adapter = setup_cli(monkeypatch, service=FakeService(matches=()))

    assert cli.main(["--app-id", "unknown", "--delay", "0"]) == 1

    assert service.closed
    assert not input_adapter.closed
    assert "No Bitwarden login" in capsys.readouterr().err


def test_cli_aborts_when_focused_app_does_not_match_selected_app(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    service, input_adapter = setup_cli(monkeypatch)
    monkeypatch.setattr(
        cli,
        "resolve_app_id",
        lambda explicit_app_id=None, **_: explicit_app_id or "browser",
    )
    monkeypatch.setattr(
        app_identity,
        "resolve_app_id",
        lambda explicit_app_id=None, **_: explicit_app_id or "browser",
    )
    monkeypatch.setattr(
        app_identity,
        "resolve_active_window_identity",
        lambda **_: ActiveWindowIdentity("browser", "test-window", "test"),
    )

    assert cli.main(["--app-id", "steam", "--delay", "0"]) == 1

    assert input_adapter.operations == []
    assert service.closed
    assert "focused application does not match" in capsys.readouterr().err


def test_cli_requires_explicit_opt_in_for_an_unverified_target(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    service, input_adapter = setup_cli(monkeypatch)

    def unavailable(explicit_app_id: str | None = None, **_: object) -> str:
        if explicit_app_id:
            return explicit_app_id
        raise ActiveApplicationUnavailable("detector unavailable")

    monkeypatch.setattr(cli, "resolve_app_id", unavailable)
    monkeypatch.setattr(app_identity, "resolve_app_id", unavailable)
    monkeypatch.setattr(
        app_identity,
        "resolve_active_window_identity",
        lambda **_: (_ for _ in ()).throw(
            ActiveApplicationUnavailable("detector unavailable")
        ),
    )

    assert cli.main(["--app-id", "steam", "--delay", "0"]) == 1

    assert input_adapter.operations == []
    assert service.closed
    assert "explicitly allow an unverified target" in capsys.readouterr().err


def test_cli_warns_when_unverified_target_is_explicitly_allowed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _service, input_adapter = setup_cli(monkeypatch)

    def unavailable(explicit_app_id: str | None = None, **_: object) -> str:
        if explicit_app_id:
            return explicit_app_id
        raise ActiveApplicationUnavailable("detector unavailable")

    monkeypatch.setattr(cli, "resolve_app_id", unavailable)
    monkeypatch.setattr(app_identity, "resolve_app_id", unavailable)
    monkeypatch.setattr(
        app_identity,
        "resolve_active_window_identity",
        lambda **_: (_ for _ in ()).throw(
            ActiveApplicationUnavailable("detector unavailable")
        ),
    )

    assert (
        cli.main(
            [
                "--app-id",
                "steam",
                "--delay",
                "0",
                "--allow-unverified-target",
            ]
        )
        == 0
    )

    assert input_adapter.operations == [("type", "test")]
    assert "could not be verified" in capsys.readouterr().err


def test_cli_reports_when_a_fill_may_be_partial(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    service, _input_adapter = setup_cli(monkeypatch)

    def partial_fill(
        _service: object,
        _app_id: str,
        _actions: Sequence[Action],
        _adapter: InputAdapter,
        *,
        account_hint: str | None = None,
        before_input: object = None,
    ) -> FillResult:
        del account_hint, before_input
        raise PartialFillError(1, 1)

    monkeypatch.setattr(cli, "fill_for_app", partial_fill)

    assert cli.main(["--app-id", "steam", "--delay", "0"]) == 1

    assert service.closed
    assert "Earlier fields or clipboard contents may have changed" in (
        capsys.readouterr().err
    )


def test_cli_handles_unsafe_or_unavailable_input_without_echoing_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    service = FakeService()
    monkeypatch.setattr(cli, "BitwardenCLI", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(
        cli, "authenticate_vault", lambda _client, *, email=None: service
    )

    def resolve(explicit_app_id: str | None = None, **_: object) -> str:
        return explicit_app_id or "steam"

    monkeypatch.setattr(cli, "resolve_app_id", resolve)
    monkeypatch.setattr(app_identity, "resolve_app_id", resolve)
    monkeypatch.setattr(
        app_identity,
        "resolve_active_window_identity",
        lambda **_: ActiveWindowIdentity("steam", "test-window", "test"),
    )
    monkeypatch.setattr(
        cli,
        "create_input_adapter",
        lambda: (_ for _ in ()).throw(InputBackendError("Wayland permission denied")),
    )

    def fail_input(
        _service: object,
        _app_id: str,
        _actions: Sequence[Action],
        adapter: InputAdapter,
        *,
        account_hint: str | None = None,
        before_input: object = None,
    ) -> FillResult:
        del account_hint
        if callable(before_input):
            before_input()
        adapter.type_text("trigger")
        raise AssertionError("Input adapter should have raised an error")

    monkeypatch.setattr(cli, "fill_for_app", fail_input)

    assert cli.main(["--app-id", "steam", "--delay", "0"]) == 1

    assert service.closed
    assert "Wayland permission denied" in capsys.readouterr().err


def test_cli_sanitizes_cli_failures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_resolve(_: str, **_kwargs: object) -> str:
        raise BitwardenCLIError("safe failure")

    monkeypatch.setattr(
        cli,
        "resolve_app_id",
        fail_resolve,
    )

    assert cli.main(["--app-id", "steam"]) == 1
    assert "safe failure" in capsys.readouterr().err


def test_cli_can_use_authenticated_remote_daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, input_adapter = setup_cli(monkeypatch)
    daemon_client = object()
    monkeypatch.setattr(cli, "read_auth_token", lambda _: "private-token")
    monkeypatch.setattr(
        cli,
        "DaemonClient",
        lambda host, port, token, *, ca_certificate=None: daemon_client,
    )
    monkeypatch.setattr(cli, "RemoteVaultService", lambda client: service)

    result = cli.main(
        [
            "--app-id",
            "steam",
            "--delay",
            "0",
            "--daemon-host",
            "127.0.0.1",
            "--token-file",
            "/tmp/fake-token",
        ]
    )

    assert result == 0
    assert service.closed
    assert not service.synced
    assert input_adapter.closed
