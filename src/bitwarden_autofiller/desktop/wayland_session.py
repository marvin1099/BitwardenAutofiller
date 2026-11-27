"""Securely reuse XDG RemoteDesktop portal authorization sessions."""

from __future__ import annotations

import contextlib
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path

from platformdirs import user_cache_path

_MAX_RESTORE_TOKEN_LENGTH = 4096


class PortalRestoreTokenError(RuntimeError):
    """The portal restore token could not be read or saved securely."""


def default_restore_token_path() -> Path:
    """Return the private cache path used for the portal restore token."""
    return (
        Path(user_cache_path("bitwarden-autofiller", appauthor=False))
        / "wayland-portal-token"
    )


def connect_portal_with_restore_token[Session](
    connector: Callable[[str | None], tuple[Session, str | None]],
    *,
    token_path: Path | None = None,
) -> Session:
    """Connect with a stored restore token and persist any token returned."""
    path = default_restore_token_path() if token_path is None else token_path
    restore_token = _read_restore_token(path)
    session, new_token = connector(restore_token)
    if new_token is not None:
        if not isinstance(new_token, str) or not new_token:
            _close_session(session)
            raise PortalRestoreTokenError(
                "The desktop portal returned an invalid restore token"
            )
        try:
            _write_restore_token(path, new_token)
        except PortalRestoreTokenError:
            _close_session(session)
            raise
    return session


def _close_session(session: object) -> None:
    close = getattr(session, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()


def _read_restore_token(path: Path) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise PortalRestoreTokenError(
            "Could not read the Wayland portal restore token"
        ) from error

    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise PortalRestoreTokenError(
                "The Wayland portal restore token must be a regular file"
            )
        if os.name == "posix" and stat.S_IMODE(metadata.st_mode) & 0o077:
            raise PortalRestoreTokenError(
                "The Wayland portal restore token must be owner-only (0600)"
            )
        get_uid = getattr(os, "getuid", None)
        if get_uid is not None and metadata.st_uid != get_uid():
            raise PortalRestoreTokenError(
                "The Wayland portal restore token must belong to the current user"
            )
        if metadata.st_size > _MAX_RESTORE_TOKEN_LENGTH:
            raise PortalRestoreTokenError(
                "The Wayland portal restore token has an invalid size"
            )
        with os.fdopen(descriptor, "r", encoding="utf-8") as token_file:
            descriptor = -1
            token = token_file.read(_MAX_RESTORE_TOKEN_LENGTH + 1)
    except PortalRestoreTokenError:
        raise
    except (OSError, UnicodeError) as error:
        raise PortalRestoreTokenError(
            "Could not read the Wayland portal restore token"
        ) from error
    finally:
        if descriptor >= 0:
            with contextlib.suppress(OSError):
                os.close(descriptor)

    token = token.strip()
    if not token or len(token) > _MAX_RESTORE_TOKEN_LENGTH:
        raise PortalRestoreTokenError(
            "The Wayland portal restore token has an invalid size"
        )
    return token


def _write_restore_token(path: Path, token: str) -> None:
    if (
        len(token) > _MAX_RESTORE_TOKEN_LENGTH
        or token.strip() != token
        or "\x00" in token
    ):
        raise PortalRestoreTokenError(
            "The desktop portal returned an invalid restore token"
        )

    temporary_path: Path | None = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix":
            path.parent.chmod(0o700)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".wayland-portal-token-",
            dir=path.parent,
        )
        temporary_path = Path(temporary_name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as token_file:
            if os.name == "posix":
                os.fchmod(token_file.fileno(), 0o600)
            token_file.write(token)
            token_file.flush()
            os.fsync(token_file.fileno())
        os.replace(temporary_path, path)
        temporary_path = None
    except OSError as error:
        raise PortalRestoreTokenError(
            "Could not securely save the Wayland portal restore token"
        ) from error
    finally:
        if temporary_path is not None:
            with contextlib.suppress(OSError):
                temporary_path.unlink(missing_ok=True)
