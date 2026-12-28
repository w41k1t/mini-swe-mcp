from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TruncationResult:
    text: str
    truncated: bool
    total_chars: int
    omitted_chars: int


def build_truncation_marker(omitted_chars: int, total_chars: int, log_path: str | None = None) -> str:
    location = f"; full output: {log_path}" if log_path else ""
    return (
        f"\n\n... [output truncated: omitted {omitted_chars} of {total_chars} characters{location}. "
        "Read omitted sections from the log file with nl -ba | sed -n] ...\n\n"
    )


def truncate_output(
    text: str,
    *,
    max_chars: int = 12000,
    head_chars: int = 5000,
    tail_chars: int = 5000,
    log_path: str | None = None,
) -> TruncationResult:
    """Keep the full output up to max_chars; otherwise keep a fixed head and tail."""
    if head_chars < 1 or tail_chars < 1:
        raise ValueError("head_chars and tail_chars must be positive")
    if max_chars < head_chars + tail_chars:
        raise ValueError("max_chars must be at least head_chars + tail_chars")
    total = len(text)
    if total <= max_chars:
        return TruncationResult(text=text, truncated=False, total_chars=total, omitted_chars=0)
    omitted = max(0, total - head_chars - tail_chars)
    marker = build_truncation_marker(omitted, total, log_path)
    rendered = text[:head_chars] + marker + text[-tail_chars:]
    return TruncationResult(text=rendered, truncated=True, total_chars=total, omitted_chars=omitted)


class StreamingOutputCapture:
    """Bounded incremental capture: fixed head, rolling tail, and a small prefix window.

    Memory is bounded by max_chars + tail_chars regardless of how much output the process emits.
    The full stream (up to the log cap) is written separately to disk by CappedLogWriter.
    """

    def __init__(
        self,
        *,
        max_chars: int = 12000,
        head_chars: int = 5000,
        tail_chars: int = 5000,
    ) -> None:
        if head_chars < 1 or tail_chars < 1:
            raise ValueError("head_chars and tail_chars must be positive")
        if max_chars < head_chars + tail_chars:
            raise ValueError("max_chars must be at least head_chars + tail_chars")
        self.max_chars = max_chars
        self.head_chars = head_chars
        self.tail_chars = tail_chars
        self.total_chars = 0
        self._prefix = ""
        self._tail = ""

    def feed(self, text: str) -> None:
        if not text:
            return
        self.total_chars += len(text)
        if len(self._prefix) < self.max_chars:
            remaining = self.max_chars - len(self._prefix)
            self._prefix += text[:remaining]
        if len(text) >= self.tail_chars:
            self._tail = text[-self.tail_chars :]
        else:
            self._tail = (self._tail + text)[-self.tail_chars :]

    @property
    def truncated(self) -> bool:
        return self.total_chars > self.max_chars

    @property
    def head_text(self) -> str:
        if self.total_chars <= self.max_chars:
            return self._prefix
        return self._prefix[: self.head_chars]

    @property
    def tail_text(self) -> str:
        if self.total_chars <= self.max_chars:
            return self._prefix
        return self._tail

    def render(self, log_path: str | None = None) -> TruncationResult:
        if self.total_chars <= self.max_chars:
            return TruncationResult(
                text=self._prefix,
                truncated=False,
                total_chars=self.total_chars,
                omitted_chars=0,
            )
        omitted = max(0, self.total_chars - self.head_chars - self.tail_chars)
        marker = build_truncation_marker(omitted, self.total_chars, log_path)
        return TruncationResult(
            text=self._prefix[: self.head_chars] + marker + self._tail,
            truncated=True,
            total_chars=self.total_chars,
            omitted_chars=omitted,
        )

    def tail_view(self, max_chars: int) -> str:
        if max_chars < 1:
            return ""
        if self.total_chars <= self.max_chars:
            return self._prefix[-max_chars:]
        if max_chars <= self.tail_chars:
            return self._tail[-max_chars:]
        return self._tail


class CappedLogWriter:
    """Write raw bytes to a host-side log file, stopping at a hard byte cap."""

    def __init__(self, path: Path, cap_bytes: int) -> None:
        if cap_bytes < 1:
            raise ValueError("cap_bytes must be positive")
        self.path = Path(path)
        self.cap_bytes = cap_bytes
        self.written_bytes = 0
        self.capped = False
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        self._file = os.fdopen(fd, "wb")

    def write(self, data: bytes) -> None:
        if self.capped or not data:
            return
        remaining = self.cap_bytes - self.written_bytes
        if len(data) > remaining:
            if remaining > 0:
                self._file.write(data[:remaining])
                self.written_bytes += remaining
                self._file.flush()
            self.capped = True
            return
        self._file.write(data)
        self.written_bytes += len(data)
        self._file.flush()

    def close(self) -> None:
        if not self._file.closed:
            self._file.flush()
            self._file.close()

    def __enter__(self) -> CappedLogWriter:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
