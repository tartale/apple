"""Progress for long commands, written to stderr so that what a command prints on stdout stays clean."""
import shutil
import sys
import time
from typing import Optional


class Progress:
    """update() shows a status that is replaced by the next one; line() keeps a line.

    On a terminal the status is one line rewritten in place (at most five times a second). Anywhere else, such as a log file
    or a pipe, a status is written as a line at most once every interval seconds, so a long run shows it is alive without
    filling the file."""

    def __init__(self, stream=None, interval: float = 15.0):
        self.stream = stream or sys.stderr
        self.interval = interval
        self.terminal = bool(getattr(self.stream, "isatty", lambda: False)())
        self.last = 0.0
        self.width = 0
        self.two_lines = False

    def update(self, text: str, always: bool = False, detail: Optional[str] = None) -> None:
        """always shows the status on a terminal even if one was shown a moment ago, for a status that names what is being waited
        on: when that call does not return, the status shown is the one that names it. On a terminal detail is shown under the
        status (cut to fit the line); a log has the status alone."""
        now = time.monotonic()
        if now - self.last < (0 if always and self.terminal else 0.2 if self.terminal else self.interval):
            return
        self.last = now
        if self.terminal:
            self.stream.write("\r" + text.ljust(self.width))
            self.width = len(text)
            self.two_lines = detail is not None
            if detail is not None:
                self.stream.write("\n" + self.fit(detail) + "\x1b[K\x1b[A\r")  # the second line, then back to the start of the first
        else:
            self.stream.write(text + "\n")
        self.stream.flush()

    @staticmethod
    def fit(path: str) -> str:
        """path cut to fit a terminal line, with its start cut off (its end is the file name)."""
        room = shutil.get_terminal_size().columns - 1
        return path if len(path) <= room else "…" + path[-max(room - 1, 1):]

    def clear(self) -> None:
        """Takes the status off a terminal (both of its lines), so that what is written next is not mixed with it."""
        if self.terminal and self.width:
            self.stream.write("\r" + " " * self.width + ("\n\x1b[2K\x1b[A" if self.two_lines else "") + "\r")
            self.stream.flush()
            self.width = 0
            self.two_lines = False

    def line(self, text: str) -> None:
        self.clear()
        self.stream.write(text + "\n")
        self.stream.flush()
        self.last = time.monotonic()


def duration(seconds: float) -> str:
    """12s, 3m 05s, 1h 02m."""
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"
