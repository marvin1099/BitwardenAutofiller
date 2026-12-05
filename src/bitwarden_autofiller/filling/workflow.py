"""Orchestrate app matching, selected-item retrieval, and fill execution."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Protocol, cast

from bitwarden_autofiller.filling.actions import Action, group_account_actions
from bitwarden_autofiller.filling.execution import (
    InputAdapter,
    TotpProvider,
    execute_fill_actions,
)
from bitwarden_autofiller.vault.items import (
    LoginCredentials,
    LoginSummary,
)

_LOGGER = logging.getLogger(__name__)


class _BackgroundTotpFetch:
    """Fetch a TOTP on a daemon thread, in parallel with earlier actions.

    Errors are only surfaced through :meth:`result`; a fill that aborts
    before consuming the fetch leaves no thread that could block interpreter
    exit.
    """

    def __init__(self, fetch: Callable[[], str]) -> None:
        self.completed = threading.Event()
        self._result: str | None = None
        self._error: Exception | None = None
        threading.Thread(
            target=self._run,
            args=(fetch,),
            daemon=True,
            name="bitwarden-totp",
        ).start()

    def _run(self, fetch: Callable[[], str]) -> None:
        try:
            self._result = fetch()
        except Exception as error:
            self._error = error
        finally:
            self.completed.set()

    def result(self) -> str:
        """Wait for the fetch and return its code, re-raising any failure."""
        self.completed.wait()
        error = self._error
        if error is not None:
            raise error
        return cast(str, self._result)


class FillService(Protocol):
    """The vault operations required by one fill workflow."""

    def list_matches(self, app_id: str) -> Sequence[LoginSummary]: ...

    def get_login(
        self,
        app_id: str,
        item_id: str,
        *,
        verified_summary: LoginSummary | None = None,
    ) -> LoginCredentials: ...

    def get_totp(self, app_id: str, item_id: str) -> str: ...


@dataclass(frozen=True, slots=True)
class FillResult:
    """Secret-free summary of a fill attempt."""

    matched_items: int
    selected_items: int
    input_operations: int


def fill_for_app(
    service: FillService,
    app_id: str,
    actions: Sequence[Action],
    input_adapter: InputAdapter,
    *,
    item_ids: Sequence[str] | None = None,
    account_hint: str | None = None,
    before_input: Callable[[], None] | None = None,
) -> FillResult:
    """Fill mapped items, optionally narrowed, ordered, or selected by a hint."""
    all_matches = tuple(service.list_matches(app_id))
    if item_ids is None:
        matches = all_matches
    else:
        matches_by_id = {summary.id: summary for summary in all_matches}
        matches = tuple(
            matches_by_id[item_id]
            for item_id in dict.fromkeys(item_ids)
            if item_id in matches_by_id
        )
    return _fill_matches(
        service,
        app_id,
        matches,
        actions,
        input_adapter,
        matched_items=len(matches),
        account_hint=account_hint,
        before_input=before_input,
    )


def fill_selected_login(
    service: FillService,
    app_id: str,
    item_id: str,
    actions: Sequence[Action],
    input_adapter: InputAdapter,
    *,
    account_hint: str | None = None,
    before_input: Callable[[], None] | None = None,
) -> FillResult:
    """Fill one still-mapped login; its ID can resolve the E action."""
    matches = tuple(service.list_matches(app_id))
    summary = next((item for item in matches if item.id == item_id), None)
    if summary is None:
        raise ValueError("The selected login is no longer mapped to this application")
    return _fill_matches(
        service,
        app_id,
        (summary,),
        actions,
        input_adapter,
        matched_items=len(matches),
        account_hint=account_hint,
        before_input=before_input,
    )


def _fill_matches(
    service: FillService,
    app_id: str,
    matches: tuple[LoginSummary, ...],
    actions: Sequence[Action],
    input_adapter: InputAdapter,
    *,
    matched_items: int,
    account_hint: str | None,
    before_input: Callable[[], None] | None,
) -> FillResult:
    hinted_account_index = (
        _resolve_account_hint(matches, account_hint)
        if account_hint is not None and account_hint.strip() and Action.HINT in actions
        else None
    )
    groups = group_account_actions(
        actions,
        len(matches),
        hinted_account_index=hinted_account_index,
    )
    selected_items = 0
    input_operations = 0

    for group in groups:
        summary = matches[group.account_index]
        needs_password = _needs_password(group.actions)
        credentials = (
            service.get_login(app_id, summary.id, verified_summary=summary)
            if needs_password
            else LoginCredentials(summary.id, username=summary.username)
        )

        has_totp = (
            bool(credentials.totp and credentials.totp.strip())
            if needs_password
            else summary.has_totp is not False
        )
        # The service resolves unknown TOTP protocols (for example Steam)
        # through the official CLI. Start that request in the background so
        # actions before the TOTP action are not delayed by it; later actions
        # wait until the TOTP action has its code.
        totp_fetch: _BackgroundTotpFetch | None = None
        totp_provider: TotpProvider | None = None
        if has_totp and any(action is Action.TOTP for action in group.actions):
            totp_fetch = _BackgroundTotpFetch(
                partial(service.get_totp, app_id, summary.id)
            )
            totp_provider = totp_fetch.result
        try:
            input_operations += execute_fill_actions(
                credentials,
                group.actions,
                input_adapter,
                totp_provider=totp_provider,
                before_input=before_input,
            )
            selected_items += 1
        finally:
            del credentials

    result = FillResult(
        matched_items=matched_items,
        selected_items=selected_items,
        input_operations=input_operations,
    )
    _LOGGER.info(
        "Autofill completed for %d selected login(s) with %d input operation(s)",
        result.selected_items,
        result.input_operations,
    )
    return result


def _resolve_account_hint(matches: Sequence[LoginSummary], account_hint: str) -> int:
    """Resolve an explicit account name, username, or item ID without guessing."""
    normalized_hint = account_hint.strip().casefold()
    candidates = [
        index
        for index, summary in enumerate(matches)
        if normalized_hint
        in {
            summary.id.casefold(),
            summary.name.strip().casefold(),
            summary.username.strip().casefold(),
        }
    ]
    if not candidates:
        raise ValueError("No mapped login matches the account hint")
    if len(candidates) > 1:
        raise ValueError("The account hint matches multiple mapped logins")
    return candidates[0]


def _needs_password(actions: Sequence[Action]) -> bool:
    """Decrypt a full login only if a selected password will be emitted."""
    selected_password = False
    for action in actions:
        if action is Action.PASSWORD:
            selected_password = True
        elif action in (Action.USERNAME, Action.TOTP):
            selected_password = False
        elif action in (Action.TYPE, Action.COPY) and selected_password:
            return True
    return False
