"""Desktop input backends with a consent-based first-class Wayland path."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from ctypes import CDLL, RTLD_GLOBAL
from ctypes.util import find_library
from importlib import import_module
from typing import Any

from bitwarden_autofiller.desktop.wayland_session import (
    PortalRestoreTokenError,
    connect_portal_with_restore_token,
)
from bitwarden_autofiller.filling.execution import InputAdapter

_LOGGER = logging.getLogger(__name__)


class InputBackendError(RuntimeError):
    """A desktop input backend is unsupported or unavailable."""


class WaylandInputAdapter:
    """Type through eitype's XDG RemoteDesktop portal integration."""

    def __init__(
        self,
        *,
        clipboard_copy: Callable[[str], None] | None = None,
        clipboard_cleanup: Callable[[str], None] | None = None,
    ) -> None:
        eitype = _load_eitype()
        try:
            self._typer: Any | None = connect_portal_with_restore_token(
                eitype.EiType.connect_portal_with_token
            )
        except PortalRestoreTokenError as error:
            raise InputBackendError(
                "Could not securely reuse Wayland desktop permission"
            ) from error
        except Exception as error:
            raise InputBackendError(
                "Could not obtain Wayland input permission from the desktop portal"
            ) from error
        _LOGGER.info("Wayland Remote Desktop input session opened")
        self._clipboard_copy = clipboard_copy or _copy_to_system_clipboard
        self._clipboard_cleanup = clipboard_cleanup

    def type_text(self, text: str) -> None:
        typer = self._require_typer()
        for character in text:
            try:
                typer.type_text(character)
            except Exception as error:
                if not _is_character_missing_from_keymap(error):
                    raise InputBackendError("Wayland text input failed") from error
                # Paste only this character, then keep using eitype for the
                # remaining characters it can represent in the active keymap.
                self._paste_text(typer, character)

    def _paste_text(self, typer: Any, text: str) -> None:
        clipboard_process: subprocess.Popen[str] | None = None
        callback_clipboard = False
        cleanup_attempted = False
        try:
            clipboard_process = _copy_text_for_wayland_paste(text, self._clipboard_copy)
            callback_clipboard = (
                clipboard_process is None and self._clipboard_cleanup is not None
            )
            typer.hold_modifier("ctrl")
            try:
                # Use eitype's active-keymap mapping for the paste shortcut.
                typer.type_text("v")
            finally:
                typer.release_modifiers()
            if clipboard_process is not None:
                _finish_wl_copy_once(clipboard_process)
            elif callback_clipboard and self._clipboard_cleanup is not None:
                cleanup_attempted = True
                self._clipboard_cleanup(text)
        except InputBackendError:
            if clipboard_process is not None:
                _stop_wl_copy_once(clipboard_process)
            if callback_clipboard and not cleanup_attempted:
                self._best_effort_clipboard_cleanup(text)
            raise
        except Exception as error:
            if clipboard_process is not None:
                _stop_wl_copy_once(clipboard_process)
            if callback_clipboard and not cleanup_attempted:
                self._best_effort_clipboard_cleanup(text)
            raise InputBackendError("Wayland Unicode clipboard paste failed") from error

    def _best_effort_clipboard_cleanup(self, text: str) -> None:
        if self._clipboard_cleanup is None:
            return
        # Preserve the original input error; the callback only clears the
        # clipboard if its temporary ownership marker is still present.
        with contextlib.suppress(Exception):
            self._clipboard_cleanup(text)

    def press_key(self, key: str) -> None:
        try:
            self._require_typer().press_key(key)
        except Exception as error:
            raise InputBackendError("Wayland key input failed") from error

    def copy_text(self, text: str) -> None:
        self._clipboard_copy(text)

    def close(self) -> None:
        typer, self._typer = self._typer, None
        if typer is None:
            return
        close = getattr(typer, "close", None)
        if callable(close):
            try:
                close()
            except Exception as error:
                raise InputBackendError(
                    "Could not close the Wayland input session"
                ) from error
        _LOGGER.info("Wayland Remote Desktop input session closed")

    def _require_typer(self) -> Any:
        if self._typer is None:
            raise InputBackendError("Wayland input session is closed")
        return self._typer


def _load_eitype() -> Any:
    """Import eitype, retrying wheel symbol resolution with system xkbcommon."""
    try:
        return import_module("eitype")
    except ImportError as error:
        if isinstance(error, ModuleNotFoundError) and error.name == "eitype":
            raise InputBackendError(
                "Wayland input requires the optional 'wayland' extra (eitype)"
            ) from error
        # Some eitype manylinux wheels bundle libxkbcommon without making
        # it globally visible, although the extension expects its symbols
        # from the process namespace. Loading the system ABI globally first
        # lets the extension resolve that dependency without changing the
        # user's library installation.
        xkbcommon = find_library("xkbcommon")
        if xkbcommon:
            try:
                CDLL(xkbcommon, mode=RTLD_GLOBAL)
                return import_module("eitype")
            except (ImportError, OSError) as retry_error:
                raise InputBackendError(
                    "Wayland input could not load eitype with system libxkbcommon"
                ) from retry_error
        raise InputBackendError(
            "Wayland input requires the optional 'wayland' extra (eitype)"
        ) from error


class PyAutoGuiInputAdapter:
    """Compatibility adapter for X11 and Windows desktop sessions."""

    def __init__(self, *, clipboard_copy: Callable[[str], None] | None = None) -> None:
        try:
            pyautogui = import_module("pyautogui")
        except ImportError as error:
            raise InputBackendError(
                "X11/Windows input requires the optional 'desktop' extra"
            ) from error
        self._pyautogui: Any = pyautogui
        self._clipboard_copy = clipboard_copy or _copy_to_system_clipboard

    def type_text(self, text: str) -> None:
        try:
            self._pyautogui.write(text)
        except Exception as error:
            raise InputBackendError("Desktop text input failed") from error

    def press_key(self, key: str) -> None:
        normalized = {"Return": "enter", "Tab": "tab"}.get(key, key.casefold())
        try:
            self._pyautogui.press(normalized)
        except Exception as error:
            raise InputBackendError("Desktop key input failed") from error

    def copy_text(self, text: str) -> None:
        self._clipboard_copy(text)


class LazyInputAdapter:
    """Defer desktop permissions and imports until input is actually needed."""

    def __init__(self, factory: Callable[[], InputAdapter]) -> None:
        self._factory = factory
        self._adapter: InputAdapter | None = None

    def _get_adapter(self) -> InputAdapter:
        if self._adapter is None:
            self._adapter = self._factory()
        return self._adapter

    def prepare(self) -> None:
        """Initialize permissions/backends before a focus-sensitive input check."""
        self._get_adapter()

    def type_text(self, text: str) -> None:
        self._get_adapter().type_text(text)

    def press_key(self, key: str) -> None:
        self._get_adapter().press_key(key)

    def copy_text(self, text: str) -> None:
        self._get_adapter().copy_text(text)

    def close(self) -> None:
        adapter, self._adapter = self._adapter, None
        if adapter is not None:
            close = getattr(adapter, "close", None)
            if callable(close):
                close()


def create_input_adapter(
    *,
    clipboard_copy: Callable[[str], None] | None = None,
    clipboard_cleanup: Callable[[str], None] | None = None,
) -> WaylandInputAdapter | PyAutoGuiInputAdapter:
    """Choose the current session backend without unsafe Wayland fallback."""
    if sys.platform == "linux":
        if (
            os.environ.get("WAYLAND_DISPLAY")
            or os.environ.get("XDG_SESSION_TYPE", "").casefold() == "wayland"
        ):
            return WaylandInputAdapter(
                clipboard_copy=clipboard_copy,
                clipboard_cleanup=clipboard_cleanup,
            )
        if os.environ.get("DISPLAY"):
            return PyAutoGuiInputAdapter(clipboard_copy=clipboard_copy)
        raise InputBackendError("No supported Linux desktop session was detected")
    if sys.platform == "win32":
        return PyAutoGuiInputAdapter(clipboard_copy=clipboard_copy)
    raise InputBackendError(f"Unsupported desktop platform: {sys.platform}")


def _copy_to_system_clipboard(text: str) -> None:
    if sys.platform == "linux" and _is_wayland_session():
        wl_copy = shutil.which("wl-copy")
        if wl_copy is not None:
            try:
                _run_wl_copy(wl_copy, text)
                return
            except (OSError, subprocess.SubprocessError):
                pass
    try:
        import_module("pyperclip").copy(text)
    except Exception as error:
        raise InputBackendError(
            "Could not access the clipboard; install wl-clipboard (wl-copy) "
            "or the optional desktop clipboard support"
        ) from error


def _copy_text_for_wayland_paste(
    text: str, clipboard_copy: Callable[[str], None]
) -> subprocess.Popen[str] | None:
    wl_copy = shutil.which("wl-copy") if sys.platform == "linux" else None
    if wl_copy is not None:
        try:
            return _start_wl_copy_once(wl_copy, text)
        except (OSError, subprocess.SubprocessError):
            # A GUI-provided clipboard callback can still work when wl-copy is
            # installed but its Wayland connection is unavailable.
            pass
    try:
        clipboard_copy(text)
    except InputBackendError:
        raise
    except Exception as error:
        raise InputBackendError(
            "Unicode text is not in the active keymap and clipboard paste "
            "is unavailable; install wl-clipboard or clipboard support"
        ) from error
    return None


def _start_wl_copy_once(executable: str, text: str) -> subprocess.Popen[str]:
    command = [executable, "--foreground", "--paste-once", "--sensitive"]
    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    try:
        if process.stdin is None:
            raise OSError("wl-copy did not provide a stdin pipe")
        process.stdin.write(text)
        process.stdin.close()
    except (OSError, ValueError):
        _stop_wl_copy_once(process)
        raise
    if process.poll() not in (None, 0):
        raise subprocess.CalledProcessError(process.returncode or 1, command)
    return process


def _finish_wl_copy_once(process: subprocess.Popen[str]) -> None:
    try:
        process.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        # If the target did not request clipboard data, don't leave a helper
        # process holding the user's clipboard indefinitely.
        _stop_wl_copy_once(process)


def _stop_wl_copy_once(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        return
    try:
        process.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
            process.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _run_wl_copy(executable: str, text: str) -> None:
    command = [executable, "--sensitive"]
    subprocess.run(
        command,
        input=text,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=5.0,
    )


def _is_wayland_session() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY")) or (
        os.environ.get("XDG_SESSION_TYPE", "").casefold() == "wayland"
    )


def _is_character_missing_from_keymap(error: Exception) -> bool:
    # eitype wraps its Rust CharNotFound error in RuntimeError. Do not log or
    # surface its message: it contains the character from the user's credential.
    return type(error) is RuntimeError and str(error).startswith(
        "Character not found in keymap:"
    )
