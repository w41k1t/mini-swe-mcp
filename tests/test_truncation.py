from __future__ import annotations

import os
from pathlib import Path

import pytest

from mini_swe_mcp.truncation import (
    CappedLogWriter,
    StreamingOutputCapture,
    build_truncation_marker,
    truncate_output,
)


def test_short_output_is_unchanged() -> None:
    result = truncate_output("hello\nworld", log_path="/tmp/mini-swe-logs/x.log")
    assert result.text == "hello\nworld"
    assert result.truncated is False
    assert result.omitted_chars == 0
    assert result.total_chars == 11


def test_exact_max_chars_is_not_truncated() -> None:
    text = "a" * 12000
    result = truncate_output(text)
    assert result.truncated is False
    assert result.text == text


def test_long_output_keeps_head_tail_and_omitted_count() -> None:
    head = "H" * 5000
    middle = "M" * 40000
    tail = "T" * 5000
    text = head + middle + tail
    result = truncate_output(text, log_path="/tmp/mini-swe-logs/job-1.log")

    assert result.truncated is True
    assert result.total_chars == 50000
    assert result.omitted_chars == 40000
    assert result.text.startswith(head)
    assert result.text.endswith(tail)
    assert "omitted 40000 of 50000 characters" in result.text
    assert "/tmp/mini-swe-logs/job-1.log" in result.text
    assert middle not in result.text


def test_marker_without_log_path() -> None:
    marker = build_truncation_marker(10, 20)
    assert "omitted 10 of 20 characters" in marker
    assert "full output" not in marker


def test_truncate_rejects_invalid_bounds() -> None:
    with pytest.raises(ValueError):
        truncate_output("x" * 100, max_chars=10, head_chars=6, tail_chars=6)


@pytest.mark.parametrize("chunk_size", [1, 7, 113, 5000, 99999])
def test_streaming_capture_matches_pure_truncation_for_chunks(chunk_size: int) -> None:
    text = "".join(chr(65 + (i % 26)) for i in range(50000))
    capture = StreamingOutputCapture()
    for start in range(0, len(text), chunk_size):
        capture.feed(text[start : start + chunk_size])

    assert capture.total_chars == 50000
    assert capture.truncated is True
    assert capture.render("log.log").text == truncate_output(text, log_path="log.log").text
    assert capture.render().omitted_chars == 40000


def test_streaming_capture_keeps_full_output_up_to_max() -> None:
    text = "".join(chr(65 + (i % 26)) for i in range(11000))
    capture = StreamingOutputCapture()
    for index in range(0, len(text), 13):
        capture.feed(text[index : index + 13])
    rendered = capture.render()
    assert rendered.truncated is False
    assert rendered.text == text


def test_streaming_capture_memory_is_bounded() -> None:
    capture = StreamingOutputCapture(max_chars=12000, head_chars=5000, tail_chars=5000)
    text = "x" * 1_000_000
    for index in range(0, len(text), 4096):
        capture.feed(text[index : index + 4096])
        assert len(capture._prefix) <= 12000  # noqa: SLF001
        assert len(capture._tail) <= 5000  # noqa: SLF001
    assert capture.total_chars == 1_000_000
    rendered = capture.render("big.log")
    assert rendered.truncated is True
    assert rendered.omitted_chars == 990_000


def test_tail_view_returns_last_n_chars() -> None:
    text = "".join(chr(65 + (i % 26)) for i in range(50000))
    capture = StreamingOutputCapture()
    capture.feed(text)
    assert capture.tail_view(2500) == text[-2500:]
    assert capture.tail_view(100000) == text[-5000:]


def test_capped_log_writer_stops_at_hard_cap(tmp_path: Path) -> None:
    path = tmp_path / "logs" / "job.log"
    writer = CappedLogWriter(path, cap_bytes=10)
    assert path.exists()
    writer.write(b"123456")
    assert writer.capped is False
    writer.write(b"abcdef")
    assert writer.capped is True
    assert writer.written_bytes == 10
    writer.write(b"ignored")
    writer.close()
    writer.close()

    assert path.read_bytes() == b"123456abcd"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_capped_log_writer_marks_capped_on_first_oversized_chunk(tmp_path: Path) -> None:
    path = tmp_path / "job.log"
    with CappedLogWriter(path, cap_bytes=4) as writer:
        writer.write(b"abcdef")
        assert writer.capped is True
    assert path.read_bytes() == b"abcd"


def test_capped_log_writer_rejects_bad_cap(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        CappedLogWriter(tmp_path / "x.log", cap_bytes=0)


def test_log_file_owner_matches_current_user(tmp_path: Path) -> None:
    path = tmp_path / "owner.log"
    with CappedLogWriter(path, cap_bytes=10) as writer:
        writer.write(b"x")
    assert path.stat().st_uid == os.getuid()
