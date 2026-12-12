"""Chunk-by-chunk streaming parser for the radio-play XML script.

The script grammar is intentionally small::

    <?xml ...?>
    <play>
      <line role="甲">解码后的台词，实体如 &amp; &#20013;</line>
      ...
    </play>

The parser wraps :mod:`xml.parsers.expat`, which is itself an incremental
byte parser: feeding one byte at a time, splitting a multibyte UTF-8
sequence, or splitting a tag/entity reference across ``feed()`` calls yields
exactly the same events as feeding the whole document at once.

Domain rules enforced on top of well-formedness:

* the root element must be ``<play>``;
* every child of ``<play>`` must be a ``<line>`` carrying a non-empty
  ``role`` attribute;
* ``<line>`` may contain only character data plus empty ``<mark
  name="..."/>`` elements (sound-effect cue points);
* a ``<mark>`` must have a non-empty ``name`` and may not contain text or
  nested elements;
* non-whitespace text directly under ``<play>`` is rejected.

Sound-effect marks are reported to the sink as ``(name, character_offset)``
pairs, where the offset is a position in the *decoded* line text (the text
returned by ``/api/claim``).  Marks contribute no characters themselves, so
the line text is exactly the dialogue.

Completed ``<line>`` elements are handed to the sink exactly once, in
document order, with XML entities already decoded.  The parser keeps no
document tree and buffers only the token/current line text, so its working
set is bounded by the chunk size and the longest line.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

import xml.parsers.expat as expat

__all__ = ["PlayParseError", "LineSink", "PlayStreamParser"]


class PlayParseError(Exception):
    """Any XML well-formedness or script-grammar error."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "XML_PARSE_ERROR",
        line: int | None = None,
        column: int | None = None,
        offset: int | None = None,
        expat_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.line = line
        self.column = column
        self.offset = offset
        self.expat_code = expat_code

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "line": self.line,
            "column": self.column,
            "offset": self.offset,
        }


class LineSink(Protocol):
    def on_line_start(self, role: str) -> int:
        """Called when a ``<line role="...">`` start tag is parsed.

        Returns the original 1-based sequence number assigned to this line.
        """

    def on_line_closed(
        self,
        seq: int,
        role: str,
        text: str,
        marks: list[tuple[str, int]],
    ) -> None:
        """Called once when a ``</line>`` end tag is fully parsed.

        ``marks`` lists ``(name, character_offset)`` pairs in document order;
        ``character_offset`` indexes into the decoded ``text`` (a mark placed
        after the last character has offset ``len(text)``).
        """


@dataclass
class _ActiveLine:
    seq: int
    role: str
    parts: list[str]
    marks: list[tuple[str, int]]
    length: int = 0  # decoded characters accumulated so far

    def append(self, data: str) -> None:
        self.parts.append(data)
        self.length += len(data)


class PlayStreamParser:
    """Incremental parser; feed arbitrary byte chunks via :meth:`feed`."""

    def __init__(self, sink: LineSink) -> None:
        self._sink = sink
        self._parser = expat.ParserCreate()
        # Expat default encoding when no encoding declaration is present is
        # UTF-8, matching the wire contract.  Chunk boundaries inside
        # multibyte sequences are buffered internally by expat.
        self._parser.StartElementHandler = self._on_start
        self._parser.EndElementHandler = self._on_end
        self._parser.CharacterDataHandler = self._on_char
        self._parser.ProcessingInstructionHandler = self._on_pi
        self._parser.CommentHandler = self._on_comment

        self._root_seen = False
        self._play_seen = False
        self._play_ended = False
        self._depth = 0  # element nesting depth inside the document
        self._active: _ActiveLine | None = None
        self._mark: tuple[str, int] | None = None  # open <mark> start pending close
        self._error: PlayParseError | None = None

    # -- public API ---------------------------------------------------------

    def feed(self, chunk: bytes) -> None:
        """Feed one raw byte chunk.  May be a single byte or a split token."""
        if self._error is not None:
            raise self._error
        if not isinstance(chunk, (bytes, bytearray)):
            err = PlayParseError("parser expects bytes chunks")
            self._error = err
            raise err
        try:
            self._parser.Parse(bytes(chunk), False)
        except expat.ExpatError as exc:
            raise self._wrap_expat(exc) from exc
        except PlayParseError as exc:
            self._error = exc
            raise
        except Exception as exc:  # pragma: no cover - defensive
            err = PlayParseError(f"XML parser failure: {exc}")
            self._error = err
            raise err from exc

    def finish(self) -> None:
        """Signal end of input and flush expat.

        Raises :class:`PlayParseError` when the document is truncated or the
        final state is otherwise invalid.
        """
        if self._error is not None:
            raise self._error
        try:
            self._parser.Parse(b"", True)
        except expat.ExpatError as exc:
            raise self._wrap_expat(exc) from exc
        except PlayParseError as exc:
            self._error = exc
            raise

        if not self._play_seen:
            err = PlayParseError("缺少根元素 <play>：输入为空或未包含剧本根节点")
            self._error = err
            raise err
        if self._active is not None:
            # Defensive: expat would already raise mismatched/no-element.
            err = PlayParseError(
                f"第 {self._active.seq} 句 <line> 未闭合（截断）",
                code="XML_TRUNCATED",
            )
            self._error = err
            raise err

    @property
    def play_ended(self) -> bool:
        return self._play_ended

    # -- expat callbacks ----------------------------------------------------

    def _wrap_expat(self, exc: expat.ExpatError) -> PlayParseError:
        message = str(exc)
        no_element_code = getattr(
            expat.errors, "XML_ERROR_NO_ELEMENT_FOUND", 3
        )
        code = "XML_TRUNCATED" if getattr(exc, "code", None) == no_element_code else "XML_PARSE_ERROR"
        err = PlayParseError(
            message,
            code=code,
            line=getattr(exc, "lineno", None),
            column=getattr(exc, "offset", None),
            expat_code=getattr(exc, "code", None),
        )
        self._error = err
        return err

    def _on_pi(self, target: str, data: str) -> None:
        # XML declarations and processing instructions are tolerated; the
        # <?xml ...?> declaration is consumed by expat before start events.
        return None

    def _on_comment(self, data: str) -> None:
        return None

    def _on_start(self, name: str, attrs: dict[str, str]) -> None:
        self._depth += 1

        if self._depth == 1:
            if self._root_seen:
                raise PlayParseError(f"存在多个根元素：<{name}>")
            self._root_seen = True
            if name != "play":
                raise PlayParseError(
                    f"剧本根元素必须是 <play>，实际得到 <{name}>",
                    code="SCRIPT_GRAMMAR_ERROR",
                )
            self._play_seen = True
            return

        if self._play_ended:
            raise PlayParseError(
                f"</play> 之后不允许出现元素 <{name}>",
                code="SCRIPT_GRAMMAR_ERROR",
            )

        if self._depth == 2:
            if name != "line":
                raise PlayParseError(
                    f"<play> 下只允许 <line>，遇到 <{name}>",
                    code="SCRIPT_GRAMMAR_ERROR",
                )
            role = (attrs.get("role") or "").strip()
            if not role:
                raise PlayParseError(
                    "<line> 缺少非空 role 属性",
                    code="SCRIPT_GRAMMAR_ERROR",
                )
            seq = self._sink.on_line_start(role)
            self._active = _ActiveLine(seq=seq, role=role, parts=[], marks=[])
            return

        if self._active is not None and self._mark is None and name == "mark":
            raw_name = attrs.get("name")
            if raw_name is None or not raw_name.strip():
                raise PlayParseError(
                    f"第 {self._active.seq} 句内的 <mark> 缺少非空 name 属性",
                    code="SCRIPT_GRAMMAR_ERROR",
                )
            self._mark = (raw_name.strip(), self._active.length)
            return

        # depth >= 3: nested markup inside a line (or inside anything else).
        if self._active is not None:
            where = "内不允许嵌套元素"
            if self._mark is not None:
                where = "的 <mark> 内不允许嵌套元素"
            raise PlayParseError(
                f"第 {self._active.seq} 句（role={self._active.role}）{where} <{name}>",
                code="SCRIPT_GRAMMAR_ERROR",
            )
        raise PlayParseError(
            f"意外的嵌套元素 <{name}>", code="SCRIPT_GRAMMAR_ERROR"
        )

    def _on_char(self, data: str) -> None:
        if self._active is not None:
            if self._mark is not None:
                # A cue marker is an empty element; whitespace between its
                # tags (pretty-printing) is tolerated but contributes no text,
                # and any real content is a grammar error.
                if data.strip():
                    name, _ = self._mark
                    raise PlayParseError(
                        f"第 {self._active.seq} 句内的 <mark name={name!r}> 不能包含文本",
                        code="SCRIPT_GRAMMAR_ERROR",
                    )
                return
            if data:
                self._active.append(data)
            return

        # Text outside a <line>.  Whitespace (indentation/newlines) is fine.
        if data and data.strip():
            snippet = data.strip()[:20]
            raise PlayParseError(
                f"<play> 下的非空白文本必须放在 <line> 中，遇到：{snippet!r}",
                code="SCRIPT_GRAMMAR_ERROR",
            )

    def _on_end(self, name: str) -> None:
        if name == "mark":
            if self._mark is None or self._active is None:
                raise PlayParseError("遇到多余的 </mark>", code="SCRIPT_GRAMMAR_ERROR")
            mark = self._mark
            self._mark = None
            self._active.marks.append(mark)
            self._depth -= 1
            return

        if name == "line":
            if self._active is None:
                raise PlayParseError("遇到多余的 </line>", code="SCRIPT_GRAMMAR_ERROR")
            if self._mark is not None:
                raise PlayParseError("第 <line> 内的 <mark> 未闭合（截断）",
                                     code="XML_TRUNCATED")
            active = self._active
            self._active = None
            text = "".join(active.parts)
            # Entity decoding and UTF-8 decoding have already happened in
            # expat; normalise nothing else — the decoded台词 is exact.
            self._sink.on_line_closed(active.seq, active.role, text, active.marks)
            self._depth -= 1
            return

        if name == "play":
            if not self._play_seen:
                raise PlayParseError("意外的 </play>", code="SCRIPT_GRAMMAR_ERROR")
            self._play_ended = True
            self._depth -= 1
            return

        # Any other end tag: expat guarantees matching with start tags; the
        # corresponding start would already have been rejected.
        self._depth -= 1
