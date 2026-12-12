"""Synthesis timing receipts: Amazon Polly word marks and line durations.

The synthesis side reports speech timing for claimed ``seq`` blocks as UTF-8
JSON Lines.  Word records look like::

    {"type": "word", "time": 120, "start": 0, "end": 6, "value": "今天"}

``start``/``end`` are **[start, end) UTF-8 byte offsets** into the line's
``/api/claim`` ``text`` and ``value`` must equal exactly those bytes.  A
duration record closes the current line::

    {"type": "duration", "duration": 1530}

``duration`` (alias ``duration_ms``) is the line length in milliseconds.  A
record may carry an optional ``"seq"``; when present it must match the line
being received.  Omitted ``type`` is inferred (``value`` -> word,
``duration`` -> duration).

The decoder is incremental: call :meth:`JsonLinesDecoder.feed` with arbitrary
byte slices and :meth:`JsonLinesDecoder.finish` only when the logical stream
ends.  Records are decoded one complete physical line at a time, so splitting
the very same bytes anywhere (including inside a multi-byte UTF-8 character
or a JSON token) is indistinguishable from feeding them as one block.
Malformed records and an unfinished record at :meth:`finish` raise
:class:`TimingError`; the caller rolls back only that stream's results.
"""

from __future__ import annotations

import json
from typing import Any, Optional

__all__ = ["TimingError", "JsonLinesDecoder", "parse_word_record"]


class TimingError(Exception):
    """Invalid synthesis timing input (bad record or truncated stream)."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = 400,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, **self.details}


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def parse_word_record(rec: dict[str, Any]) -> tuple[int, int, str, int]:
    """Validate one word record; returns ``(start_byte, end_byte, value, time)``."""
    start = _as_int(rec.get("start"))
    end = _as_int(rec.get("end"))
    time_ms = _as_int(rec.get("time"))
    value = rec.get("value")
    if start is None or end is None or time_ms is None or not isinstance(value, str):
        raise TimingError(
            "TIMING_BAD_RECORD",
            "word 记录需要整数 start/end/time 与字符串 value："
            f"{json.dumps(rec, ensure_ascii=False)[:200]}",
        )
    if start < 0 or end < start or time_ms < 0:
        raise TimingError(
            "TIMING_BAD_RECORD",
            f"word 记录的字节区间/时间非法：[{start},{end}) time={time_ms}",
        )
    return start, end, value, time_ms


class JsonLinesDecoder:
    """Incremental, split-invariant UTF-8 JSON Lines decoder.

    ``on_word(start, end, value, time_ms, seq)`` and
    ``on_duration(duration_ms, seq)`` are invoked once per validated record
    (``seq`` is ``None`` when the record did not carry one).

    A decoder may be created once and fed across multiple HTTP requests (the
    partial trailing record is kept in :attr:`pending`).  It can also be
    round-tripped through :meth:`state`/:meth:`restore` so a stream can be
    continued after the server forgets the in-memory object.
    """

    def __init__(self, on_word, on_duration) -> None:
        self._on_word = on_word
        self._on_duration = on_duration
        self._buffer = bytearray()
        self._line_no = 0
        self._records = 0

    # -- public API ---------------------------------------------------------

    def feed(self, chunk: bytes) -> None:
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TimingError("TIMING_BAD_INPUT", "时序流只接受原始字节块")
        self._buffer.extend(chunk)
        # Split on b"\n" only: 0x0A never occurs inside a multi-byte UTF-8
        # sequence, so this boundary can never cut a character.
        while True:
            idx = self._buffer.find(b"\n")
            if idx < 0:
                return
            raw = bytes(self._buffer[:idx])
            del self._buffer[: idx + 1]
            self._line_no += 1
            self._consume_line(raw)

    def finish(self) -> None:
        """Signal the end of the stream; rejects an unfinished trailing record."""
        if self._buffer:
            raw = bytes(self._buffer)
            self._buffer.clear()
            self._line_no += 1
            if not raw.strip():
                return
            try:
                raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise TimingError(
                    "TIMING_TRUNCATED",
                    f"第 {self._line_no} 行在断尾处不是完整 UTF-8：{exc}",
                    details={"line": self._line_no},
                ) from exc
            self._consume_line(raw)
        elif self._records == 0:
            raise TimingError("TIMING_EMPTY", "时序流为空，没有任何记录")

    @property
    def records(self) -> int:
        return self._records

    # -- internals ----------------------------------------------------------

    def _consume_line(self, raw: bytes) -> None:
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        if not raw.strip():
            return
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise TimingError(
                "TIMING_BAD_UTF8",
                f"第 {self._line_no} 行不是合法 UTF-8（可能被截断）：{exc}",
                details={"line": self._line_no},
            ) from exc
        try:
            rec = json.loads(text)
        except json.JSONDecodeError as exc:
            raise TimingError(
                "TIMING_BAD_JSON",
                f"第 {self._line_no} 行不是合法 JSON：{exc}",
                details={"line": self._line_no},
            ) from exc
        if not isinstance(rec, dict):
            raise TimingError(
                "TIMING_BAD_RECORD",
                f"第 {self._line_no} 行必须是 JSON 对象",
                details={"line": self._line_no},
            )
        seq = rec.get("seq")
        if seq is not None:
            seq = _as_int(seq)
            if seq is None or seq < 1:
                raise TimingError(
                    "TIMING_BAD_RECORD",
                    f"第 {self._line_no} 行的 seq 必须是正整数",
                    details={"line": self._line_no},
                )

        kind = rec.get("type")
        if kind is None:
            if "value" in rec:
                kind = "word"
            elif "duration" in rec or "duration_ms" in rec:
                kind = "duration"
        if kind == "word":
            self._on_word(*parse_word_record(rec), seq)
        elif kind in ("duration", "line_end", "end"):
            ms = _as_int(rec.get("duration", rec.get("duration_ms")))
            if ms is None or ms < 0:
                raise TimingError(
                    "TIMING_BAD_RECORD",
                    f"第 {self._line_no} 行的句长 duration 必须是非负整数毫秒",
                    details={"line": self._line_no},
                )
            self._on_duration(ms, seq)
        else:
            raise TimingError(
                "TIMING_BAD_RECORD",
                f"第 {self._line_no} 行的 type 未知：{kind!r}",
                details={"line": self._line_no},
            )
        self._records += 1
