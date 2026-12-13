#!/usr/bin/env python3
"""
Reusable styled console logger.
Replicates the color scheme, timestamps, and glyph layout from the original client.
"""

from __future__ import annotations

import os
import re
import sys
import time
from typing import Optional


class Console:
    """Color console output utility."""

    RED = "\x1b[91m"
    ORANGE = "\x1b[38;5;208m"
    GREEN = "\x1b[92m"
    YELLOW = "\x1b[93m"
    WHITE = "\x1b[97m"
    GREY = "\x1b[90m"
    BLUE = "\x1b[94m"
    CYAN = "\x1b[96m"
    RESET = "\x1b[0m"

    # Tokens highlighted inside log lines: key=value, HTTP status, hex ids, URLs.
    _TOKEN = re.compile(
        r"(?P<kv>(?<![\w.-])(?P<k>[a-zA-Z_][\w.-]{0,24})=(?P<v>[^\s,;)]+))"
        r"|(?P<status>(?P<slabel>\b(?:HTTP|status))\s*(?P<code>[1-5]\d{2})\b)"
        r"|(?P<hex>\b[0-9a-f]{32}\b)"
        r"|(?P<url>https?://[^\s,;)\]]+)"
    )

    def __init__(self, rule_length: int = 44, stream=None, color: bool | None = None) -> None:
        self.rule_length = rule_length
        self.stream = stream or sys.stdout

        try:
            self.stream.reconfigure(encoding="utf-8")
        except Exception:
            pass

        if sys.platform == "win32":
            self._enable_ansi()

        # Auto: colour only on a real terminal and when NO_COLOR is unset, so
        # redirected log files stay clean.
        if color is None:
            color = self.stream.isatty() and os.environ.get("NO_COLOR") is None
        self.color = color
        if not color:
            for name in ("RED", "ORANGE", "GREEN", "YELLOW", "WHITE", "GREY",
                         "BLUE", "CYAN", "RESET"):
                setattr(self, name, "")

    @staticmethod
    def _enable_ansi() -> None:
        """Enable virtual terminal processing on Windows."""
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
        except Exception:
            pass

    def _stamp(self) -> str:
        """Return grey timestamp in HH:MM:SS format."""
        return f"{self.GREY}{time.strftime('%H:%M:%S')}{self.RESET}"

    def _line(self, glyph: str, target: str, detail: str, color: str) -> None:
        """Print formatted log line."""
        print(
            f"  {self._stamp()} {glyph} {self.WHITE}{target}{self.RESET} "
            f"{self.GREY}·{self.RESET} {color}{detail}{self.RESET}",
            file=self.stream, flush=True,
        )

    def _value_color(self, value: str) -> str:
        if re.fullmatch(r"\d+(?:\.\d+)?(?:s|ms|%)?", value):
            return self.ORANGE
        if value.lower() in ("ok", "success", "claimed", "registered", "created",
                             "yes", "true", "owned"):
            return self.GREEN
        if value.lower() in ("no", "none", "false", "null", "available"):
            return self.GREY
        if value.startswith(("http://", "https://")):
            return self.BLUE
        if re.fullmatch(r"[0-9a-f]{32}", value):
            return self.ORANGE
        return self.WHITE

    def _paint(self, m: "re.Match") -> str:
        if m.group("kv"):
            key, value = m.group("k"), m.group("v")
            return (f"{self.GREY}{key}={self.RESET}"
                    f"{self._value_color(value)}{value}{self.RESET}")
        if m.group("status"):
            code = m.group("code")
            color = (self.GREEN if code[0] == "2"
                     else self.YELLOW if code[0] == "3" else self.RED)
            return f"{self.GREY}{m.group('slabel')}{self.RESET} {color}{code}{self.RESET}"
        if m.group("hex"):
            return f"{self.ORANGE}{m.group('hex')}{self.RESET}"
        if m.group("url"):
            return f"{self.BLUE}{m.group('url')}{self.RESET}"
        return m.group(0)

    def fmt(self, text: str) -> str:
        """Highlight key=value pairs, status codes, ids and URLs in a line."""
        return self._TOKEN.sub(self._paint, text)

    def event(self, text: str, level: str = "info") -> None:
        """Single-span log line: glyph + text coloured by level."""
        glyph, color = {
            "info": (f"{self.GREY}·{self.RESET}", self.WHITE),
            "ok": (f"{self.GREEN}✓{self.RESET}", self.GREEN),
            "stage": (f"{self.ORANGE}»{self.RESET}", self.WHITE),
            "warn": (f"{self.YELLOW}!{self.RESET}", self.YELLOW),
            "err": (f"{self.RED}✗{self.RESET}", self.RED),
        }.get(level, (f"{self.GREY}·{self.RESET}", self.WHITE))
        body = text if level in ("warn", "err") else self.fmt(text)
        print(f"  {self._stamp()} {glyph} {color}{body}{self.RESET}",
              file=self.stream, flush=True)

    def ok(self, target: str, detail: str) -> None:
        """Log success with green checkmark."""
        self._line(f"{self.GREEN}✓{self.RESET}", target, detail, self.GREEN)

    def sent(self, target: str, detail: str) -> None:
        """Log sent status with green tag."""
        self._line(
            f"{self.GREY}·{self.RESET} {self.GREEN}sent{self.RESET}",
            target,
            detail,
            self.GREEN,
        )

    def warn(self, target: str, detail: str) -> None:
        """Log warning with yellow exclamation mark."""
        self._line(f"{self.YELLOW}!{self.RESET}", target, detail, self.YELLOW)

    def err(self, target: str, detail: str) -> None:
        """Log error with red cross."""
        self._line(f"{self.RED}✗{self.RESET}", target, detail, self.RED)

    def info(self, detail: str) -> None:
        """Log general info with white text."""
        print(f"  {self._stamp()} {self.GREY}·{self.RESET} {self.WHITE}{detail}{self.RESET}",
              file=self.stream, flush=True)

    def rule(self, length: Optional[int] = None) -> None:
        """Draw a horizontal divider line."""
        line_len = length or self.rule_length
        print(f"  {self.GREY}{'─' * line_len}{self.RESET}", file=self.stream)

    def clear(self) -> None:
        """Clear screen and move cursor to top-left."""
        print("\x1b[2J\x1b[3J\x1b[H", end="")

    def banner(
        self,
        title: str = "App Name",
        subtitle: Optional[str] = None,
        author: Optional[str] = None,
    ) -> None:
        """Clear terminal and display the banner."""
        self.clear()
        print()
        sub = f" {self.GREY}·{self.RESET} {self.WHITE}{subtitle}{self.RESET}" if subtitle else ""
        print(f"  {self.ORANGE}{title}{self.RESET}{sub}")
        if author:
            print(f"    {self.GREY}by {author}{self.RESET}")
        print()

    def prompt(self, label: str, default: str = "") -> str:
        """Prompt user for input with an optional default value."""
        default_hint = f" [{default}]" if default else ""
        entered = input(
            f"  {self.GREY}{label}{default_hint}:{self.RESET} "
        ).strip()
        return entered if entered else default

    def ask(self, prompt_char: str = "›", color: Optional[str] = None) -> str:
        """Menu selection prompt."""
        c = color or self.ORANGE
        return input(f"  {c}{prompt_char}{self.RESET} ").strip()


console = Console()


if __name__ == "__main__":
    c = Console()

    c.banner(title="Demo App", subtitle="System Manager", author="Revere Group")

    c.info("Initializing components...")
    time.sleep(0.3)

    c.ok("Auth", "Token verified successfully")
    c.ok("Database", f"{c.ORANGE}1,248{c.WHITE} records loaded")
    c.sent("Batch 1", "50/50 items sent")
    c.warn("Config", "Cache might be outdated")
    c.err("Network", "Connection timed out")

    print()
    c.rule()

    c.info(f"{c.ORANGE}1{c.RESET} · Start process")
    c.info(f"{c.ORANGE}2{c.RESET} · Change settings")
    c.info(f"{c.ORANGE}3{c.RESET} · Exit")
    c.rule()

    username = c.prompt("Username", default="guest")
    c.ok("Input", f"Selected user: {username}")

    choice = c.ask()
    c.info(f"Selected option: {choice}")