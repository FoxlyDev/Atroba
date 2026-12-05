from __future__ import annotations

"""Shared control callbacks for long-running local GUI protocols.

The main application owns the live microphone stream. Protocols can wait for a
bounded cancellable delay, or pause at a user-confirmed checkpoint without
opening a second microphone stream or saving audio to disk.
"""

import time
from collections.abc import Callable


class OperationCancelled(Exception):
    """Raised when the user cancels an in-progress protocol by voice."""


_cancel_waiter: Callable[[float], bool] | None = None
_confirmation_waiter: Callable[[str], str] | None = None


def set_cancel_waiter(callback: Callable[[float], bool] | None) -> None:
    global _cancel_waiter
    _cancel_waiter = callback


def set_confirmation_waiter(callback: Callable[[str], str] | None) -> None:
    """Install the app-owned voice handler for Continue/Cancel confirmation prompts."""
    global _confirmation_waiter
    _confirmation_waiter = callback


def wait_for_confirmation(prompt: str) -> None:
    """Speak `prompt` and wait indefinitely for the user to say Continue or Cancel."""
    callback = _confirmation_waiter
    if callback is None:
        raise RuntimeError(
            "Голосовое подтверждение не настроено: основное приложение не установило callback."
        )
    action = callback(str(prompt))
    if action != "continue":
        raise OperationCancelled("Операция отменена голосовой командой.")


def wait_or_cancel(seconds: float) -> None:
    """Wait for `seconds`, raising OperationCancelled if voice cancellation is detected."""
    duration = max(0.0, float(seconds))
    if duration <= 0:
        return
    callback = _cancel_waiter
    if callback is None:
        time.sleep(duration)
        return
    if callback(duration):
        raise OperationCancelled("Операция отменена голосовой командой.")
