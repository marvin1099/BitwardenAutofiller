import threading

import pytest

from bitwarden_autofiller.filling import workflow
from bitwarden_autofiller.filling.actions import parse_action_sequence
from bitwarden_autofiller.filling.execution import PartialFillError
from bitwarden_autofiller.filling.workflow import fill_for_app, fill_selected_login
from bitwarden_autofiller.vault.items import LoginCredentials, LoginSummary


class FakeService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.login_totp: str | None = None
        self.logins: tuple[LoginSummary, ...] = (
            LoginSummary("first", "First", "alice", ("pcprocess://app",)),
            LoginSummary("second", "Second", "bob", ("pcprocess://app",)),
        )

    def list_matches(self, app_id: str) -> tuple[LoginSummary, ...]:
        self.calls.append(("list", app_id))
        return self.logins

    def get_login(
        self,
        app_id: str,
        item_id: str,
        *,
        verified_summary: LoginSummary | None = None,
    ) -> LoginCredentials:
        self.calls.append(("get", item_id))
        return LoginCredentials(
            item_id,
            username=f"user-{item_id}",
            password=f"password-{item_id}",
            totp=self.login_totp,
        )

    def get_totp(self, app_id: str, item_id: str) -> str:
        self.calls.append(("totp", item_id))
        return "123456"


class FakeInput:
    def __init__(self) -> None:
        self.operations: list[tuple[str, str]] = []

    def type_text(self, text: str) -> None:
        self.operations.append(("type", text))

    def press_key(self, key: str) -> None:
        self.operations.append(("key", key))

    def copy_text(self, text: str) -> None:
        self.operations.append(("copy", text))


def test_workflow_fetches_only_the_items_selected_by_action_groups() -> None:
    service = FakeService()
    input_adapter = FakeInput()

    result = fill_for_app(
        service,
        "app",
        parse_action_sequence("14A24"),
        input_adapter,
    )

    assert result.matched_items == 2
    assert result.selected_items == 2
    assert result.input_operations == 2
    assert service.calls == [("list", "app"), ("get", "second")]
    assert input_adapter.operations == [
        ("type", "alice"),
        ("type", "password-second"),
    ]


def test_workflow_uses_summary_username_without_fetching_full_item() -> None:
    service = FakeService()
    input_adapter = FakeInput()

    result = fill_for_app(service, "app", parse_action_sequence("14"), input_adapter)

    assert result.input_operations == 1
    assert service.calls == [("list", "app")]
    assert input_adapter.operations == [("type", "alice")]


def test_workflow_respects_filtered_account_ids_and_their_display_order() -> None:
    service = FakeService()
    input_adapter = FakeInput()

    result = fill_for_app(
        service,
        "app",
        parse_action_sequence("14A24"),
        input_adapter,
        item_ids=("second", "stale", "first", "second"),
    )

    assert result.matched_items == 2
    assert result.selected_items == 2
    assert service.calls == [("list", "app"), ("get", "first")]
    assert input_adapter.operations == [
        ("type", "bob"),
        ("type", "password-first"),
    ]


def test_workflow_limits_fill_to_the_visible_account_ids() -> None:
    service = FakeService()
    input_adapter = FakeInput()

    result = fill_for_app(
        service,
        "app",
        parse_action_sequence("14"),
        input_adapter,
        item_ids=("second",),
    )

    assert result.matched_items == 1
    assert result.selected_items == 1
    assert input_adapter.operations == [("type", "bob")]


def test_account_hint_selects_one_matching_login() -> None:
    service = FakeService()
    input_adapter = FakeInput()

    result = fill_for_app(
        service,
        "app",
        parse_action_sequence("CE14"),
        input_adapter,
        account_hint="BOB",
    )

    assert result.matched_items == 2
    assert result.selected_items == 1
    assert service.calls == [("list", "app")]
    assert input_adapter.operations == [("type", "bob")]


@pytest.mark.parametrize(
    ("hint", "message"),
    (
        ("unknown", "No mapped login matches"),
        ("duplicate", "matches multiple mapped logins"),
    ),
)
def test_account_hint_rejects_unknown_or_ambiguous_matches(
    hint: str, message: str
) -> None:
    service = FakeService()
    if hint == "duplicate":
        service.logins = (
            LoginSummary("first", "duplicate", "alice", ("pcprocess://app",)),
            LoginSummary("second", "duplicate", "bob", ("pcprocess://app",)),
        )
    input_adapter = FakeInput()

    with pytest.raises(ValueError, match=message):
        fill_for_app(
            service,
            "app",
            parse_action_sequence("CE14"),
            input_adapter,
            account_hint=hint,
        )

    assert input_adapter.operations == []


def test_selected_login_workflow_fills_only_the_requested_match() -> None:
    service = FakeService()
    input_adapter = FakeInput()

    result = fill_selected_login(
        service,
        "app",
        "second",
        parse_action_sequence("24"),
        input_adapter,
    )

    assert result.matched_items == 2
    assert result.selected_items == 1
    assert service.calls == [("list", "app"), ("get", "second")]
    assert input_adapter.operations == [("type", "password-second")]


def test_selected_login_workflow_rejects_a_stale_or_unmapped_item() -> None:
    service = FakeService()

    with pytest.raises(ValueError, match="no longer mapped"):
        fill_selected_login(
            service,
            "app",
            "missing",
            parse_action_sequence("14"),
            FakeInput(),
        )


def test_workflow_skips_totp_for_login_without_configured_totp() -> None:
    service = FakeService()
    service.logins = (
        LoginSummary("first", "First", "alice", ("pcprocess://app",), has_totp=False),
    )
    input_adapter = FakeInput()

    fill_for_app(
        service,
        "app",
        parse_action_sequence("C14724635"),
        input_adapter,
    )

    assert service.calls == [("list", "app"), ("get", "first")]
    assert input_adapter.operations == [
        ("type", "user-first"),
        ("key", "Tab"),
        ("type", "password-first"),
        ("key", "Return"),
    ]


def test_workflow_fetches_totp_when_configured_on_the_selected_login() -> None:
    service = FakeService()
    service.login_totp = "otpauth://totp/example"
    service.logins = (
        LoginSummary("first", "First", "alice", ("pcprocess://app",), has_totp=True),
    )
    input_adapter = FakeInput()

    fill_for_app(
        service,
        "app",
        parse_action_sequence("C14724635"),
        input_adapter,
    )

    assert service.calls == [
        ("list", "app"),
        ("get", "first"),
        ("totp", "first"),
    ]
    assert input_adapter.operations[-1] == ("copy", "123456")


def test_totp_fetch_starts_in_background_and_delays_only_later_actions() -> None:
    service = FakeService()
    service.login_totp = "otpauth://totp/example"
    fetch_started = threading.Event()
    release_fetch = threading.Event()

    def slow_get_totp(app_id: str, item_id: str) -> str:
        assert (app_id, item_id) == ("app", "first")
        fetch_started.set()
        assert release_fetch.wait(timeout=5)
        return "654321"

    service.get_totp = slow_get_totp  # type: ignore[method-assign]

    class GatedInput(FakeInput):
        def __init__(self) -> None:
            super().__init__()
            self.typed = False

        def type_text(self, text: str) -> None:
            if not self.typed:
                # The fetch must have been started before the first input.
                assert fetch_started.wait(timeout=5)
                self.typed = True
            super().type_text(text)

        def press_key(self, key: str) -> None:
            super().press_key(key)
            if key == "Return":
                release_fetch.set()

    input_adapter = GatedInput()

    result = fill_for_app(
        service,
        "app",
        parse_action_sequence("14724635"),
        input_adapter,
    )

    assert result.selected_items == 1
    assert result.input_operations == 5
    assert input_adapter.operations == [
        ("type", "user-first"),
        ("key", "Tab"),
        ("type", "password-first"),
        ("key", "Return"),
        ("copy", "654321"),
    ]


def test_totp_fetch_failure_propagates_from_the_totp_action() -> None:
    service = FakeService()
    service.login_totp = "otpauth://totp/example"

    def failing_get_totp(app_id: str, item_id: str) -> str:
        del app_id, item_id
        raise ValueError("totp fetch failed")

    service.get_totp = failing_get_totp  # type: ignore[method-assign]
    input_adapter = FakeInput()

    with pytest.raises(PartialFillError, match="may have changed") as raised:
        fill_for_app(service, "app", parse_action_sequence("14365"), input_adapter)

    assert isinstance(raised.value.__cause__, ValueError)
    assert input_adapter.operations == [("type", "alice")]


def test_background_totp_fetch_blocks_only_when_consumed() -> None:
    release = threading.Event()

    def slow_fetch() -> str:
        assert release.wait(timeout=5)
        return "654321"

    fetch = workflow._BackgroundTotpFetch(slow_fetch)

    assert not fetch.completed.wait(timeout=0.1)
    release.set()
    assert fetch.result() == "654321"
    assert fetch.completed.is_set()


def test_background_totp_fetch_replays_errors_from_result() -> None:
    fetch = workflow._BackgroundTotpFetch(
        lambda: (_ for _ in ()).throw(ValueError("totp fetch failed"))
    )

    assert fetch.completed.wait(timeout=5)
    with pytest.raises(ValueError, match="totp fetch failed"):
        fetch.result()


def test_unobserved_background_totp_fetch_never_hits_threading_excepthook() -> None:
    recorded: list[object] = []
    original_excepthook = threading.excepthook
    threading.excepthook = lambda args: recorded.append(args)
    try:
        fetch = workflow._BackgroundTotpFetch(
            lambda: (_ for _ in ()).throw(ValueError("unobserved failure"))
        )
        assert fetch.completed.wait(timeout=5)
    finally:
        threading.excepthook = original_excepthook

    assert recorded == []


def test_workflow_skips_totp_only_profile_when_summary_says_it_is_missing() -> None:
    service = FakeService()
    service.logins = (
        LoginSummary("first", "First", "alice", ("pcprocess://app",), has_totp=False),
    )
    input_adapter = FakeInput()

    fill_for_app(
        service,
        "app",
        parse_action_sequence("C35"),
        input_adapter,
    )

    assert service.calls == [("list", "app")]
    assert input_adapter.operations == []


def test_workflow_has_no_side_effects_when_no_items_match() -> None:
    service = FakeService()
    service.logins = ()
    input_adapter = FakeInput()

    result = fill_for_app(service, "app", parse_action_sequence("147"), input_adapter)

    assert result.matched_items == 0
    assert result.selected_items == 0
    assert input_adapter.operations == []
