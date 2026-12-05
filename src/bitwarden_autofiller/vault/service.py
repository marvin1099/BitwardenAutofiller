"""Application service for matching logins from a freshly synced vault cache."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Protocol

from bitwarden_autofiller.vault.credential_cache import EncryptedCredentialCache
from bitwarden_autofiller.vault.items import (
    LoginCredentials,
    LoginSummary,
    credentials_from_response,
    items_from_response,
    matching_logins,
    summaries_from_response,
)
from bitwarden_autofiller.vault.totp import generate_totp

_LOGGER = logging.getLogger(__name__)


class BitwardenCommandClient(Protocol):
    """The small subset of the CLI adapter used by the vault service."""

    def command(self, arguments: list[str], *, session_key: str) -> dict[str, Any]: ...

    def raw_command(self, arguments: list[str], *, session_key: str) -> str: ...


class ItemNotMatchedError(LookupError):
    """The requested login is not in the current app mapping."""


class VaultNotSyncedError(RuntimeError):
    """The service has not loaded a successful vault snapshot yet."""


class VaultService:
    """Use an encrypted in-memory snapshot between explicit vault syncs."""

    def __init__(self, cli: BitwardenCommandClient, session_key: str) -> None:
        if not session_key:
            raise ValueError("A Bitwarden session key is required")
        self._cli = cli
        self._session_key: str | None = session_key
        self._encrypted_credentials = EncryptedCredentialCache()
        self._summaries: tuple[LoginSummary, ...] = ()
        self._cache_ready = False
        self._lock = threading.RLock()

    def list_matches(self, app_id: str) -> tuple[LoginSummary, ...]:
        """Return app-matched summaries using only the current memory cache."""
        with self._lock:
            self._require_session()
            self._require_cache()
            matched = matching_logins(self._summaries, app_id)
            summaries: list[LoginSummary] = []
            for summary in matched:
                credentials = self._cached_login(summary)
                summaries.append(
                    LoginSummary(
                        summary.id,
                        credentials.name or "Unnamed login",
                        credentials.username or "",
                        summary.uris,
                        has_totp=summary.has_totp,
                    )
                )
            _LOGGER.info(
                "Vault cache lookup completed with %d matching login(s)",
                len(summaries),
            )
            return tuple(summaries)

    def get_login(
        self,
        app_id: str,
        item_id: str,
        *,
        verified_summary: LoginSummary | None = None,
    ) -> LoginCredentials:
        """Decrypt one selected login after validating its cached app mapping."""
        with self._lock:
            self._require_session()
            self._require_cache()
            summary = self._summary_for(item_id)
            if summary is None or not matching_logins((summary,), app_id):
                raise ItemNotMatchedError(
                    "The selected login is not mapped to the active application"
                )
            if verified_summary is not None and (
                verified_summary.id != item_id
                or not matching_logins((verified_summary,), app_id)
            ):
                raise ItemNotMatchedError(
                    "The selected login is not mapped to the active application"
                )
            credentials = self._cached_login(summary)
            if not matching_logins(
                (LoginSummary(item_id, "", "", credentials.uris),), app_id
            ):
                raise ItemNotMatchedError(
                    "The selected login is no longer mapped to the active application"
                )
            _LOGGER.debug("Decrypted one verified mapped login from the cache")
            return credentials

    def get_totp(self, app_id: str, item_id: str) -> str:
        """Generate the selected login's current TOTP from its cached seed.

        Seeds the local generator cannot handle, such as Steam TOTP, fall
        back to the official CLI's ``get totp`` command.
        """
        credentials = self.get_login(app_id, item_id)
        seed = credentials.totp
        if not seed:
            return ""
        try:
            return generate_totp(seed)
        except ValueError as error:
            return self._totp_from_cli(item_id, error)

    def _totp_from_cli(self, item_id: str, reason: ValueError) -> str:
        session_key = self._require_session()
        # generate_totp error messages never contain the seed itself.
        _LOGGER.info(
            "Local TOTP generation unavailable (%s); requesting the current "
            "code from the Bitwarden CLI",
            reason,
        )
        code = self._cli.raw_command(["get", "totp", item_id], session_key=session_key)
        return code.strip()

    def sync(self) -> None:
        """Synchronize Bitwarden and atomically refresh the in-memory snapshot."""
        with self._lock:
            session_key = self._require_session()
            # Never fall back to credentials from an older snapshot after a
            # failed manual refresh.
            self._cache_ready = False
            self._summaries = ()
            self._encrypted_credentials.clear()
            started_at = time.monotonic()
            try:
                self._cli.command(["sync"], session_key=session_key)
                response = self._cli.command(["list", "items"], session_key=session_key)
                items = items_from_response(response)
                parsed_summaries = summaries_from_response(
                    response, include_private_fields=False
                )
                summary_ids = {summary.id for summary in parsed_summaries}
                credential_records: list[LoginCredentials] = []
                for item in items:
                    item_id = item.get("id")
                    if isinstance(item_id, str) and item_id in summary_ids:
                        credential_records.append(
                            credentials_from_response({"success": True, "data": item})
                        )
                credentials = tuple(credential_records)
                credential_ids = {item.id for item in credentials}
                if credential_ids != summary_ids:
                    raise ValueError(
                        "Bitwarden CLI returned an incomplete login snapshot"
                    )

                self._encrypted_credentials.replace(credentials)
                del credential_ids, credentials, credential_records, items, response
                # Keep only IDs and app-matching URIs outside the encrypted
                # cache; names and credential fields are decrypted as needed.
                self._summaries = tuple(
                    LoginSummary(
                        summary.id,
                        "",
                        "",
                        summary.uris,
                        has_totp=summary.has_totp,
                    )
                    for summary in parsed_summaries
                )
                self._cache_ready = True
            except Exception:
                self._encrypted_credentials.clear()
                self._summaries = ()
                self._cache_ready = False
                raise

            _LOGGER.info(
                "Vault cache refresh completed with %d login(s) in %.3f second(s)",
                len(self._summaries),
                time.monotonic() - started_at,
            )

    def close(self) -> None:
        """Drop the session key, cached metadata, and encrypted credential key."""
        with self._lock:
            self._session_key = None
            self._cache_ready = False
            self._summaries = ()
            self._encrypted_credentials.close()

    def _summary_for(self, item_id: str) -> LoginSummary | None:
        return next(
            (summary for summary in self._summaries if summary.id == item_id), None
        )

    def _cached_login(self, summary: LoginSummary) -> LoginCredentials:
        try:
            credentials = self._encrypted_credentials.get(summary.id)
        except KeyError as error:
            raise ItemNotMatchedError(
                "The selected login is not present in the current vault cache"
            ) from error
        if credentials.id != summary.id:
            raise ItemNotMatchedError(
                "Bitwarden cache returned a different login than requested"
            )
        return LoginCredentials(
            credentials.id,
            username=credentials.username,
            password=credentials.password,
            totp=credentials.totp,
            uris=summary.uris,
            name=credentials.name,
        )

    def _require_session(self) -> str:
        if self._session_key is None:
            raise RuntimeError("Vault service is closed")
        return self._session_key

    def _require_cache(self) -> None:
        if not self._cache_ready:
            raise VaultNotSyncedError(
                "Synchronize the vault before looking up login credentials"
            )
