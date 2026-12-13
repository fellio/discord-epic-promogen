"""One exception hierarchy for everything browser raises."""

from __future__ import annotations

from typing import Any


class BrowserError(Exception):
    """Base error for agent-facing failures."""


class NavigationError(BrowserError):
    pass


class ElementError(BrowserError):
    pass


class WaitTimeout(BrowserError):
    pass


class IdentityError(BrowserError):
    """The identity (UA, locale, timezone, ...) could not be applied: never run un-spoofed silently."""


class ProtocolError(BrowserError):
    """A protocol command failed on the browser side."""

    def __init__(self, method: str, message: str, data: Any = None) -> None:
        super().__init__(f"{method}: {message}")
        self.method = method
        self.message = message
        self.data = data


class ConnectionClosed(ProtocolError):
    """The browser (or the target) went away while a command was pending."""

    def __init__(self, reason: str = "browser connection closed") -> None:
        super().__init__("connection", reason)
