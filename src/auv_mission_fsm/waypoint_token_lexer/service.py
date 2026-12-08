"""Character-stepped incremental lexer preserving exact source spans across splits."""

from __future__ import annotations

from typing import Sequence

from auv_mission_fsm.utf8_seafloor_stitch.contracts import CharByteSpan
from auv_mission_fsm.waypoint_token_lexer.contracts import (
    LexerConfig,
    LexerMode,
    LexerStats,
    WaypointLexToken,
    WaypointTokenKind,
)

_FRAME_OPEN_MARKER = "$AUV["
_FRAME_END_MARKER = "$END"
_WHITESPACE = frozenset((" ", "\t", "\r", "\n"))
_HEADER_DELIMS = frozenset((" ", "\t", "\r", ",", "=", "]", '"', "\n", "$", "<"))
_TAG_ATTR_DELIMS = frozenset((" ", "\t", "\r", "=", ">", '"', "\n", "$", "<"))
_META_DELIMS = frozenset((" ", "\t", "\r", "\n", "{", "}", "[", "]", ":", "=", ",", '"', "$"))
_STRING_SPECIAL = frozenset(('\\', '"', "\n"))
_ESCAPE_MAP = {
    '"': '"',
    "\\": "\\",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "/": "/",
}


class IncrementalWaypointLexer:
    """Strictly 1-char-stepped incremental scanner for $AUV[...]<WP ...>{meta}$END streams."""

    def __init__(self, config: LexerConfig | None = None) -> None:
        self._cfg = config or LexerConfig()
        self._mode = LexerMode.OUTSIDE
        self._return_mode = LexerMode.OUTSIDE
        self._nesting_stack: list[str] = []
        self._dollar_spans: list[CharByteSpan] = []
        self._atom_spans: list[CharByteSpan] = []
        self._noise_spans: list[CharByteSpan] = []
        self._tag_spans: list[CharByteSpan] = []
        self._str_chars: list[str] = []
        self._str_content_start_char = -1
        self._str_content_start_byte = -1
        self._str_last_end_char = -1
        self._str_last_end_byte = -1
        self._str_open_span: CharByteSpan | None = None
        self._str_escape = False
        self._last_char_end = 0
        self._last_byte_end = 0
        self._tokens_emitted = 0
        self._lex_errors = 0
        self._max_observed_depth = 0

    def reset(self) -> None:
        self._mode = LexerMode.OUTSIDE
        self._return_mode = LexerMode.OUTSIDE
        self._nesting_stack.clear()
        self._dollar_spans.clear()
        self._atom_spans.clear()
        self._noise_spans.clear()
        self._tag_spans.clear()
        self._str_chars.clear()
        self._str_content_start_char = -1
        self._str_content_start_byte = -1
        self._str_last_end_char = -1
        self._str_last_end_byte = -1
        self._str_open_span = None
        self._str_escape = False

    def stats(self) -> LexerStats:
        return LexerStats(
            tokens_emitted=self._tokens_emitted,
            lex_errors=self._lex_errors,
            max_observed_depth=self._max_observed_depth,
            mode=self._mode,
            open_nesting_depth=len(self._nesting_stack),
        )

    def feed_spans(self, spans: Sequence[CharByteSpan]) -> list[WaypointLexToken]:
        out: list[WaypointLexToken] = []
        max_tok = self._cfg.max_token_chars
        atom_append = self._atom_spans.append
        str_append = self._str_chars.append
        for span in spans:
            self._last_char_end = span.char_index + 1
            self._last_byte_end = span.byte_end
            mode = self._mode
            ch = span.char
            if mode is LexerMode.IN_TAG_ATTRS and ch not in _TAG_ATTR_DELIMS:
                atom_append(span)
                if len(self._atom_spans) >= max_tok:
                    self._flush_oversized_atom(span, out)
                continue
            if mode is LexerMode.IN_STRING and not self._str_escape and ch not in _STRING_SPECIAL:
                if len(self._str_chars) < max_tok:
                    str_append(ch)
                    self._str_last_end_char = span.char_index + 1
                    self._str_last_end_byte = span.byte_end
                    continue
            if mode is LexerMode.IN_HEADER and ch not in _HEADER_DELIMS:
                atom_append(span)
                if len(self._atom_spans) >= max_tok:
                    self._flush_oversized_atom(span, out)
                continue
            if mode is LexerMode.IN_META and ch not in _META_DELIMS:
                atom_append(span)
                if len(self._atom_spans) >= max_tok:
                    self._flush_oversized_atom(span, out)
                continue
            self._step_span(span, out)
        return out

    def flush_eof(self) -> list[WaypointLexToken]:
        out: list[WaypointLexToken] = []
        self._flush_noise(out)
        self._flush_atom(out)
        if self._dollar_spans:
            self._emit_spans(WaypointTokenKind.TEXT_NOISE, self._dollar_spans, out)
            self._dollar_spans.clear()
            self._mode = LexerMode.OUTSIDE
        if self._mode is LexerMode.IN_STRING:
            open_sp = self._str_open_span
            c_start = open_sp.char_index if open_sp else self._last_char_end
            b_start = open_sp.byte_start if open_sp else self._last_byte_end
            self._emit_error("UNCLOSED_STRING", "".join(self._str_chars), c_start, self._last_char_end, b_start, self._last_byte_end, out)
            self._clear_string_state()
            self._mode = LexerMode.OUTSIDE
        elif self._mode is LexerMode.IN_TAG_NAME:
            c_start = self._tag_spans[0].char_index if self._tag_spans else self._last_char_end
            b_start = self._tag_spans[0].byte_start if self._tag_spans else self._last_byte_end
            val = "".join(s.char for s in self._tag_spans)
            self._tag_spans.clear()
            self._emit_error("TRUNCATED_TAG_NAME", val, c_start, self._last_char_end, b_start, self._last_byte_end, out)
            self._mode = LexerMode.OUTSIDE
        elif self._mode in (LexerMode.IN_HEADER, LexerMode.IN_TAG_ATTRS, LexerMode.IN_META):
            err = f"TRUNCATED_{self._mode.value.upper()}"
            self._emit_error(err, "", self._last_char_end, self._last_char_end, self._last_byte_end, self._last_byte_end, out)
            self._nesting_stack.clear()
            self._mode = LexerMode.OUTSIDE
        self._emit(
            WaypointLexToken(
                kind=WaypointTokenKind.EOF,
                value="",
                char_start=self._last_char_end,
                char_end=self._last_char_end,
                byte_start=self._last_byte_end,
                byte_end=self._last_byte_end,
                nesting_depth=0,
            ),
            out,
        )
        return out

    def _emit(self, token: WaypointLexToken, out: list[WaypointLexToken]) -> None:
        self._tokens_emitted += 1
        if token.kind is WaypointTokenKind.LEX_ERROR:
            self._lex_errors += 1
        out.append(token)

    def _emit_single(self, kind: WaypointTokenKind, span: CharByteSpan, out: list[WaypointLexToken]) -> None:
        self._emit(
            WaypointLexToken(
                kind=kind,
                value=span.char,
                char_start=span.char_index,
                char_end=span.char_index + 1,
                byte_start=span.byte_start,
                byte_end=span.byte_end,
                nesting_depth=len(self._nesting_stack),
            ),
            out,
        )

    def _emit_spans(
        self,
        kind: WaypointTokenKind,
        spans: Sequence[CharByteSpan],
        out: list[WaypointLexToken],
        override_value: str | None = None,
    ) -> None:
        if not spans:
            return
        val = override_value if override_value is not None else "".join(s.char for s in spans)
        self._emit(
            WaypointLexToken(
                kind=kind,
                value=val,
                char_start=spans[0].char_index,
                char_end=spans[-1].char_index + 1,
                byte_start=spans[0].byte_start,
                byte_end=spans[-1].byte_end,
                nesting_depth=len(self._nesting_stack),
            ),
            out,
        )

    def _emit_error(
        self,
        code: str,
        value: str,
        char_start: int,
        char_end: int,
        byte_start: int,
        byte_end: int,
        out: list[WaypointLexToken],
    ) -> None:
        self._emit(
            WaypointLexToken(
                kind=WaypointTokenKind.LEX_ERROR,
                value=value,
                char_start=char_start,
                char_end=char_end,
                byte_start=byte_start,
                byte_end=byte_end,
                nesting_depth=len(self._nesting_stack),
                error_code=code,
            ),
            out,
        )

    def _flush_atom(self, out: list[WaypointLexToken]) -> None:
        if self._atom_spans:
            self._emit_spans(WaypointTokenKind.ATOM, self._atom_spans, out)
            self._atom_spans.clear()

    def _flush_noise(self, out: list[WaypointLexToken]) -> None:
        if self._noise_spans:
            self._emit_spans(WaypointTokenKind.TEXT_NOISE, self._noise_spans, out)
            self._noise_spans.clear()

    def _clear_string_state(self) -> None:
        self._str_chars.clear()
        self._str_content_start_char = -1
        self._str_content_start_byte = -1
        self._str_last_end_char = -1
        self._str_last_end_byte = -1
        self._str_open_span = None
        self._str_escape = False

    def _step_span(self, span: CharByteSpan, out: list[WaypointLexToken]) -> None:
        reprocess = True
        while reprocess:
            reprocess = False
            mode = self._mode
            ch = span.char

            if mode is LexerMode.IN_STRING:
                reprocess = self._step_string(span, out)
                continue

            if mode is LexerMode.DOLLAR_SCAN:
                reprocess = self._step_dollar(span, out)
                continue

            if mode is LexerMode.OUTSIDE:
                if ch in _WHITESPACE or (self._cfg.allow_midstream_bom_skip and ch == "\ufeff"):
                    self._flush_noise(out)
                    return
                if ch == "$":
                    self._flush_noise(out)
                    self._dollar_spans = [span]
                    self._mode = LexerMode.DOLLAR_SCAN
                    return
                if ch == "<":
                    self._flush_noise(out)
                    self._tag_spans = []
                    self._mode = LexerMode.IN_TAG_NAME
                    return
                if ch == "{":
                    self._flush_noise(out)
                    self._push_nesting("{", span, WaypointTokenKind.BRACE_OPEN, out)
                    if self._nesting_stack:
                        self._mode = LexerMode.IN_META
                    return
                self._noise_spans.append(span)
                if len(self._noise_spans) >= self._cfg.max_token_chars:
                    self._flush_noise(out)
                return

            if mode is LexerMode.IN_HEADER:
                if ch in (" ", "\t", "\r", ","):
                    self._flush_atom(out)
                    return
                if ch == "=":
                    self._flush_atom(out)
                    self._emit_single(WaypointTokenKind.EQUALS, span, out)
                    return
                if ch == "]":
                    self._flush_atom(out)
                    self._emit_single(WaypointTokenKind.HEADER_CLOSE, span, out)
                    self._mode = LexerMode.OUTSIDE
                    return
                if ch == '"':
                    self._flush_atom(out)
                    self._begin_string(span, LexerMode.IN_HEADER)
                    return
                if ch in ("\n", "$", "<"):
                    self._flush_atom(out)
                    self._emit_error("UNCLOSED_HEADER", ch, span.char_index, span.char_index + 1, span.byte_start, span.byte_end, out)
                    self._mode = LexerMode.OUTSIDE
                    reprocess = ch in ("$", "<")
                    continue
                self._append_atom(span, out)
                return

            if mode is LexerMode.IN_TAG_NAME:
                if ch.isascii() and (ch.isalpha() or ch == "_" or (self._tag_spans and ch.isdigit())):
                    self._tag_spans.append(span)
                    if len(self._tag_spans) > 32:
                        val = "".join(s.char for s in self._tag_spans)
                        c0, b0 = self._tag_spans[0].char_index, self._tag_spans[0].byte_start
                        self._tag_spans.clear()
                        self._emit_error("TAG_NAME_TOO_LONG", val, c0, span.char_index + 1, b0, span.byte_end, out)
                        self._mode = LexerMode.OUTSIDE
                    return
                if ch in _WHITESPACE and self._tag_spans:
                    name = "".join(s.char for s in self._tag_spans).upper()
                    self._emit_spans(WaypointTokenKind.TAG_OPEN, self._tag_spans, out, override_value=name)
                    self._tag_spans.clear()
                    self._mode = LexerMode.IN_TAG_ATTRS
                    return
                if ch == ">" and self._tag_spans:
                    name = "".join(s.char for s in self._tag_spans).upper()
                    self._emit_spans(WaypointTokenKind.TAG_OPEN, self._tag_spans, out, override_value=name)
                    self._tag_spans.clear()
                    self._emit_single(WaypointTokenKind.TAG_CLOSE, span, out)
                    self._mode = LexerMode.OUTSIDE
                    return
                val = "".join(s.char for s in self._tag_spans) + ch
                c0 = self._tag_spans[0].char_index if self._tag_spans else span.char_index
                b0 = self._tag_spans[0].byte_start if self._tag_spans else span.byte_start
                self._tag_spans.clear()
                self._emit_error("MALFORMED_TAG_NAME", val, c0, span.char_index + 1, b0, span.byte_end, out)
                self._mode = LexerMode.OUTSIDE
                reprocess = ch == "$"
                continue

            if mode is LexerMode.IN_TAG_ATTRS:
                if ch in (" ", "\t", "\r"):
                    self._flush_atom(out)
                    return
                if ch == "=":
                    self._flush_atom(out)
                    self._emit_single(WaypointTokenKind.EQUALS, span, out)
                    return
                if ch == ">":
                    self._flush_atom(out)
                    self._emit_single(WaypointTokenKind.TAG_CLOSE, span, out)
                    self._mode = LexerMode.OUTSIDE
                    return
                if ch == '"':
                    self._flush_atom(out)
                    self._begin_string(span, LexerMode.IN_TAG_ATTRS)
                    return
                if ch in ("\n", "$", "<"):
                    self._flush_atom(out)
                    self._emit_error("UNCLOSED_TAG", ch, span.char_index, span.char_index + 1, span.byte_start, span.byte_end, out)
                    self._mode = LexerMode.OUTSIDE
                    reprocess = ch in ("$", "<")
                    continue
                self._append_atom(span, out)
                return

            if mode is LexerMode.IN_META:
                if ch in _WHITESPACE:
                    self._flush_atom(out)
                    return
                if ch == "{":
                    self._flush_atom(out)
                    self._push_nesting("{", span, WaypointTokenKind.BRACE_OPEN, out)
                    return
                if ch == "}":
                    self._flush_atom(out)
                    self._pop_nesting("{", span, WaypointTokenKind.BRACE_CLOSE, "MISMATCHED_BRACE", out)
                    return
                if ch == "[":
                    self._flush_atom(out)
                    self._push_nesting("[", span, WaypointTokenKind.BRACKET_OPEN, out)
                    return
                if ch == "]":
                    self._flush_atom(out)
                    self._pop_nesting("[", span, WaypointTokenKind.BRACKET_CLOSE, "MISMATCHED_BRACKET", out)
                    return
                if ch == ":":
                    self._flush_atom(out)
                    self._emit_single(WaypointTokenKind.COLON, span, out)
                    return
                if ch == "=":
                    self._flush_atom(out)
                    self._emit_single(WaypointTokenKind.EQUALS, span, out)
                    return
                if ch == ",":
                    self._flush_atom(out)
                    self._emit_single(WaypointTokenKind.COMMA, span, out)
                    return
                if ch == '"':
                    self._flush_atom(out)
                    self._begin_string(span, LexerMode.IN_META)
                    return
                if ch == "$":
                    self._flush_atom(out)
                    self._emit_error("UNCLOSED_META_BLOCK", ch, span.char_index, span.char_index + 1, span.byte_start, span.byte_end, out)
                    self._nesting_stack.clear()
                    self._mode = LexerMode.OUTSIDE
                    reprocess = True
                    continue
                self._append_atom(span, out)
                return

    def _step_dollar(self, span: CharByteSpan, out: list[WaypointLexToken]) -> bool:
        candidate = "".join(s.char for s in self._dollar_spans) + span.char
        if candidate == _FRAME_OPEN_MARKER:
            self._dollar_spans.append(span)
            self._emit_spans(WaypointTokenKind.FRAME_OPEN, self._dollar_spans, out)
            self._dollar_spans.clear()
            self._mode = LexerMode.IN_HEADER
            return False
        if candidate == _FRAME_END_MARKER:
            self._dollar_spans.append(span)
            self._emit_spans(WaypointTokenKind.FRAME_END, self._dollar_spans, out)
            self._dollar_spans.clear()
            self._mode = LexerMode.OUTSIDE
            return False
        if _FRAME_OPEN_MARKER.startswith(candidate) or _FRAME_END_MARKER.startswith(candidate):
            self._dollar_spans.append(span)
            return False
        self._emit_spans(WaypointTokenKind.TEXT_NOISE, self._dollar_spans, out)
        self._dollar_spans.clear()
        self._mode = LexerMode.OUTSIDE
        return True

    def _begin_string(self, quote_span: CharByteSpan, return_mode: LexerMode) -> None:
        self._str_open_span = quote_span
        self._str_chars.clear()
        self._str_content_start_char = quote_span.char_index + 1
        self._str_content_start_byte = quote_span.byte_end
        self._str_last_end_char = quote_span.char_index + 1
        self._str_last_end_byte = quote_span.byte_end
        self._str_escape = False
        self._return_mode = return_mode
        self._mode = LexerMode.IN_STRING

    def _step_string(self, span: CharByteSpan, out: list[WaypointLexToken]) -> bool:
        ch = span.char
        if self._str_escape:
            self._str_escape = False
            self._str_chars.append(_ESCAPE_MAP.get(ch, ch))
            self._str_last_end_char = span.char_index + 1
            self._str_last_end_byte = span.byte_end
            return False
        if ch == "\\":
            self._str_escape = True
            self._str_last_end_char = span.char_index + 1
            self._str_last_end_byte = span.byte_end
            return False
        if ch == '"':
            self._emit(
                WaypointLexToken(
                    kind=WaypointTokenKind.STRING,
                    value="".join(self._str_chars),
                    char_start=self._str_content_start_char,
                    char_end=span.char_index,
                    byte_start=self._str_content_start_byte,
                    byte_end=span.byte_start,
                    nesting_depth=len(self._nesting_stack),
                ),
                out,
            )
            ret = self._return_mode
            self._clear_string_state()
            self._mode = ret
            return False
        if ch == "\n" or len(self._str_chars) >= self._cfg.max_token_chars:
            code = "UNCLOSED_STRING" if ch == "\n" else "STRING_TOO_LONG"
            open_sp = self._str_open_span
            c0 = open_sp.char_index if open_sp else span.char_index
            b0 = open_sp.byte_start if open_sp else span.byte_start
            self._emit_error(code, "".join(self._str_chars), c0, span.char_index + 1, b0, span.byte_end, out)
            self._clear_string_state()
            self._nesting_stack.clear()
            self._mode = LexerMode.OUTSIDE
            return False
        self._str_chars.append(ch)
        self._str_last_end_char = span.char_index + 1
        self._str_last_end_byte = span.byte_end
        return False

    def _flush_oversized_atom(self, span: CharByteSpan, out: list[WaypointLexToken]) -> None:
        c0, b0 = self._atom_spans[0].char_index, self._atom_spans[0].byte_start
        val = "".join(s.char for s in self._atom_spans)
        self._atom_spans.clear()
        self._emit_error("TOKEN_TOO_LONG", val[:64], c0, span.char_index + 1, b0, span.byte_end, out)
        self._nesting_stack.clear()
        self._mode = LexerMode.OUTSIDE

    def _append_atom(self, span: CharByteSpan, out: list[WaypointLexToken]) -> None:
        self._atom_spans.append(span)
        if len(self._atom_spans) >= self._cfg.max_token_chars:
            self._flush_oversized_atom(span, out)

    def _push_nesting(
        self,
        opener: str,
        span: CharByteSpan,
        kind: WaypointTokenKind,
        out: list[WaypointLexToken],
    ) -> None:
        if len(self._nesting_stack) + 1 > self._cfg.max_nesting_depth:
            self._emit_error(
                "NESTING_DEPTH_EXCEEDED",
                opener,
                span.char_index,
                span.char_index + 1,
                span.byte_start,
                span.byte_end,
                out,
            )
            self._nesting_stack.clear()
            self._mode = LexerMode.OUTSIDE
            return
        self._nesting_stack.append(opener)
        if len(self._nesting_stack) > self._max_observed_depth:
            self._max_observed_depth = len(self._nesting_stack)
        self._emit_single(kind, span, out)

    def _pop_nesting(
        self,
        expected: str,
        span: CharByteSpan,
        kind: WaypointTokenKind,
        err_code: str,
        out: list[WaypointLexToken],
    ) -> None:
        if not self._nesting_stack or self._nesting_stack[-1] != expected:
            self._emit_error(err_code, span.char, span.char_index, span.char_index + 1, span.byte_start, span.byte_end, out)
            self._nesting_stack.clear()
            self._mode = LexerMode.OUTSIDE
            return
        self._nesting_stack.pop()
        self._emit_single(kind, span, out)
        if not self._nesting_stack:
            self._mode = LexerMode.OUTSIDE
