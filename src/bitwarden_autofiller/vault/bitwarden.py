"""Least-privilege adapter around Bitwarden's supported password-manager CLI."""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

PASSWORD_ENVIRONMENT_VARIABLE = "BW_AUTOFILLER_MASTER_PASSWORD"
_LOGGER = logging.getLogger(__name__)


class BitwardenCLIError(RuntimeError):
    """Sanitized Bitwarden CLI failure; never contains raw CLI output."""


class BitwardenCLI:
    """Call the official ``bw`` CLI without placing secrets in argv.

    The official Python ``bitwarden-sdk`` package is for Secrets Manager, not
    the personal Password Manager vault. This adapter deliberately uses the
    supported Password Manager CLI protocol instead.
    """

    def __init__(
        self,
        executable: str | Path | Sequence[str] = "bw",
        *,
        timeout: float = 30.0,
        use_system_ca: bool = True,
        ca_certificate: str | Path | None = None,
    ) -> None:
        self.executable = (
            (str(executable),)
            if isinstance(executable, (str, Path))
            else tuple(str(part) for part in executable)
        )
        if not self.executable:
            raise ValueError("Bitwarden CLI executable cannot be empty")
        self.timeout = timeout
        self.use_system_ca = use_system_ca
        if ca_certificate is None or not str(ca_certificate).strip():
            self.ca_certificate: Path | None = None
        else:
            certificate_path = Path(ca_certificate).expanduser()
            if not certificate_path.is_file():
                raise ValueError("Bitwarden CA certificate file was not found")
            self.ca_certificate = certificate_path.resolve()

    def status(self) -> dict[str, Any]:
        """Return a parsed, response-mode status object."""
        return self.command(["status"])

    def login(self, email: str, password: str) -> str:
        """Authenticate, supplying the master password via a child env var."""
        response = self._invoke(
            ["login", email, "--passwordenv", PASSWORD_ENVIRONMENT_VARIABLE],
            password=password,
            clear_session=True,
        )
        return _session_key(cast(dict[str, Any], response))

    def unlock(self, password: str) -> str:
        """Unlock the existing account without exposing its password in argv."""
        response = self._invoke(
            ["unlock", "--passwordenv", PASSWORD_ENVIRONMENT_VARIABLE],
            password=password,
            clear_session=True,
        )
        return _session_key(cast(dict[str, Any], response))

    def command(
        self,
        arguments: Sequence[str],
        *,
        session_key: str | None = None,
    ) -> dict[str, Any]:
        """Execute a non-interactive CLI command using ``BW_SESSION``."""
        if not arguments:
            raise ValueError("Bitwarden CLI command cannot be empty")
        return cast(
            dict[str, Any], self._invoke(list(arguments), session_key=session_key)
        )

    def raw_command(
        self,
        arguments: Sequence[str],
        *,
        session_key: str | None = None,
    ) -> str:
        """Execute a CLI command whose output is plain text, not JSON."""
        if not arguments:
            raise ValueError("Bitwarden CLI command cannot be empty")
        return cast(
            str, self._invoke(list(arguments), session_key=session_key, as_json=False)
        )

    def _invoke(
        self,
        arguments: list[str],
        *,
        password: str | None = None,
        session_key: str | None = None,
        clear_session: bool = False,
        as_json: bool = True,
    ) -> dict[str, Any] | str:
        argv = [*self.executable, *arguments]
        operation = _safe_operation(arguments)
        _LOGGER.debug("Executing Bitwarden CLI operation %s", operation)
        if as_json and "--response" not in argv:
            argv.append("--response")

        environment = os.environ.copy()
        environment["BW_NOINTERACTION"] = "true"
        if self.use_system_ca:
            environment["NODE_OPTIONS"] = _append_node_option(
                environment.get("NODE_OPTIONS", ""), "--use-system-ca"
            )
        if self.ca_certificate is not None:
            environment["NODE_EXTRA_CA_CERTS"] = str(self.ca_certificate)
        environment.pop(PASSWORD_ENVIRONMENT_VARIABLE, None)
        if clear_session:
            environment.pop("BW_SESSION", None)
        if password is not None:
            environment[PASSWORD_ENVIRONMENT_VARIABLE] = password
        if session_key is not None:
            environment["BW_SESSION"] = session_key

        try:
            result = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                check=False,
                env=environment,
            )
        except FileNotFoundError as error:
            _LOGGER.error("Bitwarden CLI executable was not found")
            raise BitwardenCLIError("Bitwarden CLI executable was not found") from error
        except subprocess.TimeoutExpired as error:
            _LOGGER.warning("Bitwarden CLI operation %s timed out", operation)
            raise BitwardenCLIError("Bitwarden CLI command timed out") from error
        finally:
            environment.pop(PASSWORD_ENVIRONMENT_VARIABLE, None)
            environment.pop("BW_SESSION", None)

        if result.returncode != 0:
            _LOGGER.warning("Bitwarden CLI operation %s failed", operation)
            raise BitwardenCLIError(
                "Bitwarden CLI command failed; inspect `bw` directly for details"
            )
        if not as_json:
            text = result.stdout.strip()
            if not text:
                _LOGGER.warning(
                    "Bitwarden CLI operation %s returned no output", operation
                )
                raise BitwardenCLIError("Bitwarden CLI returned no output")
            _LOGGER.debug("Bitwarden CLI operation %s completed", operation)
            return text
        try:
            response = json.loads(result.stdout)
        except json.JSONDecodeError as error:
            _LOGGER.warning(
                "Bitwarden CLI operation %s returned invalid JSON", operation
            )
            raise BitwardenCLIError(
                "Bitwarden CLI returned an invalid JSON response"
            ) from error
        if not isinstance(response, dict):
            _LOGGER.warning(
                "Bitwarden CLI operation %s returned an invalid response", operation
            )
            raise BitwardenCLIError("Bitwarden CLI returned an unexpected response")
        if response.get("success") is False:
            _LOGGER.warning("Bitwarden CLI operation %s was rejected", operation)
            raise BitwardenCLIError("Bitwarden CLI rejected the requested operation")
        _LOGGER.debug("Bitwarden CLI operation %s completed", operation)
        return response


def _session_key(response: dict[str, Any]) -> str:
    data = response.get("data")
    raw_key = data.get("raw") if isinstance(data, dict) else None
    if not isinstance(raw_key, str) or not raw_key:
        raise BitwardenCLIError("Bitwarden CLI response did not include a session key")
    return raw_key


def _append_node_option(options: str, option: str) -> str:
    """Append a Node option without discarding or duplicating user options."""
    try:
        existing_options = shlex.split(options)
    except ValueError:
        # Preserve even a malformed user value; Node will report its own syntax
        # error, but this process must not silently replace their configuration.
        existing_options = options.split()
    if option in existing_options:
        return options
    return f"{options.rstrip()} {option}".strip()


def _safe_operation(arguments: Sequence[str]) -> str:
    """Return only an allowlisted operation name for use in log messages."""
    if arguments and arguments[0] in {
        "status",
        "login",
        "unlock",
        "list",
        "get",
        "sync",
    }:
        return arguments[0]
    return "other"
