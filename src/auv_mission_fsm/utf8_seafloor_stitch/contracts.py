"""Contracts for incremental UTF-8 byte stitching, BOM handling, and offset tracking."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class FallbackMode(str, Enum):
    """Strategy when encountering invalid UTF-8 bytes in acoustic relays."""

    REPLACE = "replace"
    GB18030 = "gb18030"


class StitchEventKind(str, Enum):
    """Diagnostic event categories emitted during incremental byte decoding."""

    BOM_STRIPPED = "bom_stripped"
    INVALID_UTF8_REPLACED = "invalid_utf8_replaced"
    LEGACY_GB18030_RECOVERED = "legacy_gb18030_recovered"
    TRUNCATED_UTF8_EOF = "truncated_utf8_eof"


@dataclass(frozen=True, slots=True)
class CharByteSpan:
    """Exact mapping between one decoded Unicode code point and its raw byte range."""

    char: str
    char_index: int
    byte_start: int
    byte_end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "char": self.char,
            "char_index": self.char_index,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
        }


@dataclass(frozen=True)
class StitchDiagnostic:
    """Audit diagnostic produced for BOM removal or invalid byte recovery."""

    kind: StitchEventKind
    byte_start: int
    byte_end: int
    char_index: int
    raw_hex: str
    replacement: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "byte_start": self.byte_start,
            "byte_end": self.byte_end,
            "char_index": self.char_index,
            "raw_hex": self.raw_hex,
            "replacement": self.replacement,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class StitchedChunkResult:
    """Output of feeding one raw byte chunk (or EOF flush) into the stitcher."""

    text: str
    spans: tuple[CharByteSpan, ...]
    diagnostics: tuple[StitchDiagnostic, ...]
    bytes_fed: int
    pending_carry_bytes: int
    bom_stripped: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "span_count": len(self.spans),
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "bytes_fed": self.bytes_fed,
            "pending_carry_bytes": self.pending_carry_bytes,
            "bom_stripped": self.bom_stripped,
        }


@dataclass(frozen=True)
class SeafloorDecoderSnapshot:
    """Point-in-time health counters for an incremental UTF-8 stitcher instance."""

    total_bytes_in: int
    total_chars_out: int
    bom_stripped: bool
    invalid_sequences: int
    gb18030_recoveries: int
    pending_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_bytes_in": self.total_bytes_in,
            "total_chars_out": self.total_chars_out,
            "bom_stripped": self.bom_stripped,
            "invalid_sequences": self.invalid_sequences,
            "gb18030_recoveries": self.gb18030_recoveries,
            "pending_bytes": self.pending_bytes,
        }
