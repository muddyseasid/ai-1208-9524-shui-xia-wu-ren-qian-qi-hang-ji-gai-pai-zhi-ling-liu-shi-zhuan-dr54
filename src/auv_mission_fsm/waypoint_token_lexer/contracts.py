"""Contracts for incremental waypoint tag, delimiter, and metadata lexing."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class LexerMode(str, Enum):
    """Explicit state-machine modes for character-stepped lexical scanning."""

    OUTSIDE = "outside"
    DOLLAR_SCAN = "dollar_scan"
    IN_HEADER = "in_header"
    IN_TAG_NAME = "in_tag_name"
    IN_TAG_ATTRS = "in_tag_attrs"
    IN_META = "in_meta"
    IN_STRING = "in_string"


class WaypointTokenKind(str, Enum):
    """Token categories produced for AUV acoustic reassignment streams."""

    FRAME_OPEN = "frame_open"
    HEADER_CLOSE = "header_close"
    FRAME_END = "frame_end"
    TAG_OPEN = "tag_open"
    TAG_CLOSE = "tag_close"
    EQUALS = "equals"
    COLON = "colon"
    COMMA = "comma"
    BRACE_OPEN = "brace_open"
    BRACE_CLOSE = "brace_close"
    BRACKET_OPEN = "bracket_open"
    BRACKET_CLOSE = "bracket_close"
    ATOM = "atom"
    STRING = "string"
    TEXT_NOISE = "text_noise"
    LEX_ERROR = "lex_error"
    EOF = "eof"


@dataclass(frozen=True)
class LexerConfig:
    """Safety bounds preventing unbounded token accumulation or deep recursion."""

    max_nesting_depth: int = 8
    max_token_chars: int = 2048
    allow_midstream_bom_skip: bool = True


@dataclass(frozen=True, slots=True)
class WaypointLexToken:
    """One lexical token carrying exact decoded-character and raw-byte spans."""

    kind: WaypointTokenKind
    value: str
    char_start: int
    char_end: int
    byte_start: int
    byte_end: int
    nesting_depth: int = 0
    error_code: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "value": self.value,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "nesting_depth": self.nesting_depth,
            "error_code": self.error_code,
        }


@dataclass(frozen=True)
class LexerStats:
    """Diagnostic counters for an incremental waypoint lexer instance."""

    tokens_emitted: int
    lex_errors: int
    max_observed_depth: int
    mode: LexerMode
    open_nesting_depth: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "tokens_emitted": self.tokens_emitted,
            "lex_errors": self.lex_errors,
            "max_observed_depth": self.max_observed_depth,
            "mode": self.mode.value,
            "open_nesting_depth": self.open_nesting_depth,
        }
