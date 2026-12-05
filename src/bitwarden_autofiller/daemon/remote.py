"""Validated client-side facade for the authenticated daemon protocol."""

from __future__ import annotations

from typing import Any, ClassVar, Protocol

from bitwarden_autofiller.daemon.daemon import DaemonClient, DaemonRequestError
from bitwarden_autofiller.vault.items import LoginCredentials, LoginSummary


class RequestClient(Protocol):
    def request(
        self, command: str, *, timeout: float | None = None, **arguments: Any
    ) -> Any: ...


class RemoteVaultService:
    """Adapt daemon requests to the same interface used by local filling."""

    # Vault operations backed by sequential `bw` subprocesses (a full sync,
    # or a CLI TOTP fallback) can outlast the interactive default.
    _REQUEST_TIMEOUTS: ClassVar[dict[str, float]] = {"sync": 90.0, "get_totp": 40.0}

    def __init__(self, client: RequestClient | DaemonClient) -> None:
        self._client = client

    def _request(self, command: str, **arguments: Any) -> Any:
        return self._client.request(
            command, timeout=self._REQUEST_TIMEOUTS.get(command), **arguments
        )

    def list_matches(self, app_id: str) -> tuple[LoginSummary, ...]:
        response = self._request("list_matches", app_id=app_id)
        if not isinstance(response, list):
            raise DaemonRequestError("Daemon returned an invalid match list")

        summaries: list[LoginSummary] = []
        for item in response:
            if not isinstance(item, dict):
                raise DaemonRequestError("Daemon returned an invalid match record")
            item_id = item.get("id")
            name = item.get("name")
            username = item.get("username", "")
            uris = item.get("uris", ())
            has_totp = item.get("has_totp")
            if (
                not isinstance(item_id, str)
                or not isinstance(name, str)
                or not isinstance(username, str)
                or not isinstance(uris, (tuple, list))
                or not all(isinstance(uri, str) for uri in uris)
                or (has_totp is not None and not isinstance(has_totp, bool))
            ):
                raise DaemonRequestError("Daemon returned an invalid match record")
            summaries.append(
                LoginSummary(
                    item_id,
                    name,
                    username,
                    tuple(uris),
                    has_totp=has_totp,
                )
            )
        return tuple(summaries)

    def get_login(
        self,
        app_id: str,
        item_id: str,
        *,
        verified_summary: LoginSummary | None = None,
    ) -> LoginCredentials:
        # The daemon validates mappings against its own current vault state.
        # Do not trust client-provided summaries as an authorization shortcut.
        del verified_summary
        response = self._request("get_login", app_id=app_id, item_id=item_id)
        if not isinstance(response, dict):
            raise DaemonRequestError("Daemon returned an invalid login record")
        if response.get("id") != item_id:
            raise DaemonRequestError("Daemon returned a different login than requested")
        return LoginCredentials(
            id=item_id,
            username=_optional_string(response.get("username")),
            password=_optional_string(response.get("password")),
            totp=_optional_string(response.get("totp")),
            uris=_uri_values(response.get("uris", ())),
        )

    def get_totp(self, app_id: str, item_id: str) -> str:
        response = self._request("get_totp", app_id=app_id, item_id=item_id)
        if not isinstance(response, str):
            raise DaemonRequestError("Daemon returned no TOTP for the selected login")
        return response

    def sync(self) -> None:
        self._request("sync")

    def close(self) -> None:
        """Drop no local vault state; credentials stay on the daemon host."""


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value or None
    raise DaemonRequestError("Daemon returned an invalid login record")


def _uri_values(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(uri, str) for uri in value
    ):
        raise DaemonRequestError("Daemon returned an invalid login record")
    return tuple(value)
