"""Chunk-boundary-invariant UTF-8 byte stitcher with BOM stripping and recovery."""

from __future__ import annotations

from typing import Sequence

from auv_mission_fsm.utf8_seafloor_stitch.contracts import (
    CharByteSpan,
    FallbackMode,
    SeafloorDecoderSnapshot,
    StitchDiagnostic,
    StitchEventKind,
    StitchedChunkResult,
)

_UTF8_BOM = b"\xef\xbb\xbf"
_REPLACEMENT_CHAR = "\ufffd"


def _expected_utf8_length(lead: int) -> tuple[int, int, int]:
    """Return (expected_len, second_byte_min, second_byte_max) or (0, 0, 0) if invalid lead."""
    if lead <= 0x7F:
        return (1, 0, 0)
    if 0xC2 <= lead <= 0xDF:
        return (2, 0x80, 0xBF)
    if lead == 0xE0:
        return (3, 0xA0, 0xBF)
    if (0xE1 <= lead <= 0xEC) or (0xEE <= lead <= 0xEF):
        return (3, 0x80, 0xBF)
    if lead == 0xED:
        return (3, 0x80, 0x9F)
    if lead == 0xF0:
        return (4, 0x90, 0xBF)
    if 0xF1 <= lead <= 0xF3:
        return (4, 0x80, 0xBF)
    if lead == 0xF4:
        return (4, 0x80, 0x8F)
    return (0, 0, 0)


def slice_spans_text(
    spans: Sequence[CharByteSpan],
    char_start: int,
    char_end: int,
) -> tuple[str, int, int]:
    """Reconstruct exact substring and raw byte bounds from a CharByteSpan sequence."""
    selected = [s for s in spans if char_start <= s.char_index < char_end]
    if not selected:
        return ("", 0, 0)
    return (
        "".join(s.char for s in selected),
        selected[0].byte_start,
        selected[-1].byte_end,
    )


class SeafloorUtf8Stitcher:
    """Byte-stepped UTF-8 decoder invariant across 1-byte, random-chunk, and whole splits."""

    def __init__(
        self,
        *,
        fallback_mode: FallbackMode = FallbackMode.REPLACE,
        strip_leading_bom: bool = True,
    ) -> None:
        self._fallback_mode = fallback_mode
        self._strip_leading_bom = strip_leading_bom
        self._bom_checked = not strip_leading_bom
        self._bom_stripped = False
        self._bom_buf = bytearray()
        self._utf8_buf = bytearray()
        self._utf8_start_byte = 0
        self._utf8_needed = 0
        self._utf8_second_min = 0x80
        self._utf8_second_max = 0xBF
        self._gb_buf = bytearray()
        self._gb_start_byte = 0
        self._total_bytes_in = 0
        self._total_chars_out = 0
        self._invalid_sequences = 0
        self._gb18030_recoveries = 0

    def reset(self) -> None:
        self._bom_checked = not self._strip_leading_bom
        self._bom_stripped = False
        self._bom_buf.clear()
        self._utf8_buf.clear()
        self._utf8_start_byte = 0
        self._utf8_needed = 0
        self._gb_buf.clear()
        self._gb_start_byte = 0
        self._total_bytes_in = 0
        self._total_chars_out = 0
        self._invalid_sequences = 0
        self._gb18030_recoveries = 0

    def snapshot(self) -> SeafloorDecoderSnapshot:
        pending = len(self._bom_buf) + len(self._utf8_buf) + len(self._gb_buf)
        return SeafloorDecoderSnapshot(
            total_bytes_in=self._total_bytes_in,
            total_chars_out=self._total_chars_out,
            bom_stripped=self._bom_stripped,
            invalid_sequences=self._invalid_sequences,
            gb18030_recoveries=self._gb18030_recoveries,
            pending_bytes=pending,
        )

    def feed(self, chunk: bytes | bytearray | memoryview) -> StitchedChunkResult:
        raw = bytes(chunk)
        spans: list[CharByteSpan] = []
        diagnostics: list[StitchDiagnostic] = []
        bom_stripped_now = False
        base_byte = self._total_bytes_in
        spans_append = spans.append
        span_cls = CharByteSpan
        to_chr = chr

        for offset, byte_val in enumerate(raw):
            abs_pos = base_byte + offset
            if (
                byte_val <= 0x7F
                and self._bom_checked
                and self._utf8_needed == 0
                and not self._gb_buf
            ):
                c_idx = self._total_chars_out
                spans_append(span_cls(to_chr(byte_val), c_idx, abs_pos, abs_pos + 1))
                self._total_chars_out = c_idx + 1
                continue
            if not self._bom_checked:
                self._bom_buf.append(byte_val)
                idx = len(self._bom_buf) - 1
                if byte_val == _UTF8_BOM[idx]:
                    if len(self._bom_buf) == 3:
                        self._bom_checked = True
                        self._bom_stripped = True
                        bom_stripped_now = True
                        diagnostics.append(
                            StitchDiagnostic(
                                kind=StitchEventKind.BOM_STRIPPED,
                                byte_start=0,
                                byte_end=3,
                                char_index=self._total_chars_out,
                                raw_hex=_UTF8_BOM.hex(),
                                replacement="",
                                detail="stripped leading UTF-8 BOM at stream head",
                            )
                        )
                        self._bom_buf.clear()
                    continue
                self._bom_checked = True
                replay = bytes(self._bom_buf)
                self._bom_buf.clear()
                start_pos = abs_pos - len(replay) + 1
                for r_idx, r_byte in enumerate(replay):
                    self._step_byte(r_byte, start_pos + r_idx, spans, diagnostics)
                continue
            self._step_byte(byte_val, abs_pos, spans, diagnostics)

        self._total_bytes_in += len(raw)
        pending = len(self._bom_buf) + len(self._utf8_buf) + len(self._gb_buf)
        return StitchedChunkResult(
            text="".join(s.char for s in spans),
            spans=tuple(spans),
            diagnostics=tuple(diagnostics),
            bytes_fed=len(raw),
            pending_carry_bytes=pending,
            bom_stripped=bom_stripped_now,
        )

    def flush_eof(self) -> StitchedChunkResult:
        spans: list[CharByteSpan] = []
        diagnostics: list[StitchDiagnostic] = []

        if not self._bom_checked and self._bom_buf:
            self._bom_checked = True
            replay = bytes(self._bom_buf)
            self._bom_buf.clear()
            start_pos = self._total_bytes_in - len(replay)
            for idx, bval in enumerate(replay):
                self._step_byte(bval, start_pos + idx, spans, diagnostics)

        if self._gb_buf:
            raw_gb = bytes(self._gb_buf)
            start_b = self._gb_start_byte
            self._gb_buf.clear()
            self._emit_replacement(
                raw_gb,
                start_b,
                start_b + len(raw_gb),
                StitchEventKind.TRUNCATED_UTF8_EOF,
                "truncated legacy byte sequence at EOF",
                spans,
                diagnostics,
            )

        if self._utf8_buf:
            raw_u8 = bytes(self._utf8_buf)
            start_b = self._utf8_start_byte
            self._utf8_buf.clear()
            self._utf8_needed = 0
            self._emit_replacement(
                raw_u8,
                start_b,
                start_b + len(raw_u8),
                StitchEventKind.TRUNCATED_UTF8_EOF,
                "truncated multi-byte UTF-8 sequence at EOF",
                spans,
                diagnostics,
            )

        return StitchedChunkResult(
            text="".join(s.char for s in spans),
            spans=tuple(spans),
            diagnostics=tuple(diagnostics),
            bytes_fed=0,
            pending_carry_bytes=0,
            bom_stripped=False,
        )

    def _emit_char(
        self,
        ch: str,
        byte_start: int,
        byte_end: int,
        spans: list[CharByteSpan],
    ) -> None:
        spans.append(
            CharByteSpan(
                char=ch,
                char_index=self._total_chars_out,
                byte_start=byte_start,
                byte_end=byte_end,
            )
        )
        self._total_chars_out += 1

    def _emit_replacement(
        self,
        raw_bad: bytes,
        byte_start: int,
        byte_end: int,
        kind: StitchEventKind,
        detail: str,
        spans: list[CharByteSpan],
        diagnostics: list[StitchDiagnostic],
    ) -> None:
        self._invalid_sequences += 1
        diagnostics.append(
            StitchDiagnostic(
                kind=kind,
                byte_start=byte_start,
                byte_end=byte_end,
                char_index=self._total_chars_out,
                raw_hex=raw_bad.hex(),
                replacement=_REPLACEMENT_CHAR,
                detail=detail,
            )
        )
        self._emit_char(_REPLACEMENT_CHAR, byte_start, byte_end, spans)

    def _step_byte(
        self,
        byte_val: int,
        abs_pos: int,
        spans: list[CharByteSpan],
        diagnostics: list[StitchDiagnostic],
    ) -> None:
        if self._gb_buf:
            lead = self._gb_buf[0]
            lead_pos = self._gb_start_byte
            self._gb_buf.clear()
            pair = bytes((lead, byte_val))
            if 0x40 <= byte_val <= 0xFE and byte_val != 0x7F:
                try:
                    decoded = pair.decode("gb18030")
                    if len(decoded) == 1:
                        self._gb18030_recoveries += 1
                        diagnostics.append(
                            StitchDiagnostic(
                                kind=StitchEventKind.LEGACY_GB18030_RECOVERED,
                                byte_start=lead_pos,
                                byte_end=abs_pos + 1,
                                char_index=self._total_chars_out,
                                raw_hex=pair.hex(),
                                replacement=decoded,
                                detail="recovered legacy GB18030 beacon glyph",
                            )
                        )
                        self._emit_char(decoded, lead_pos, abs_pos + 1, spans)
                        return
                except UnicodeDecodeError:
                    pass
            self._emit_replacement(
                bytes((lead,)),
                lead_pos,
                lead_pos + 1,
                StitchEventKind.INVALID_UTF8_REPLACED,
                "unrecoverable non-UTF8 byte in legacy fallback",
                spans,
                diagnostics,
            )

        if self._utf8_needed > 0:
            cur_len = len(self._utf8_buf)
            lo = self._utf8_second_min if cur_len == 1 else 0x80
            hi = self._utf8_second_max if cur_len == 1 else 0xBF
            if lo <= byte_val <= hi:
                self._utf8_buf.append(byte_val)
                if len(self._utf8_buf) == self._utf8_needed:
                    seq = bytes(self._utf8_buf)
                    start_b = self._utf8_start_byte
                    self._utf8_buf.clear()
                    self._utf8_needed = 0
                    ch = seq.decode("utf-8")
                    self._emit_char(ch, start_b, abs_pos + 1, spans)
                return

            failed_prefix = bytes(self._utf8_buf)
            start_b = self._utf8_start_byte
            self._utf8_buf.clear()
            self._utf8_needed = 0
            if (
                self._fallback_mode is FallbackMode.GB18030
                and len(failed_prefix) == 1
                and 0x81 <= failed_prefix[0] <= 0xFE
                and 0x40 <= byte_val <= 0xFE
                and byte_val != 0x7F
            ):
                pair = bytes((failed_prefix[0], byte_val))
                try:
                    decoded = pair.decode("gb18030")
                    if len(decoded) == 1:
                        self._gb18030_recoveries += 1
                        diagnostics.append(
                            StitchDiagnostic(
                                kind=StitchEventKind.LEGACY_GB18030_RECOVERED,
                                byte_start=start_b,
                                byte_end=abs_pos + 1,
                                char_index=self._total_chars_out,
                                raw_hex=pair.hex(),
                                replacement=decoded,
                                detail="recovered legacy GB18030 beacon glyph after UTF-8 mismatch",
                            )
                        )
                        self._emit_char(decoded, start_b, abs_pos + 1, spans)
                        return
                except UnicodeDecodeError:
                    pass
            self._emit_replacement(
                failed_prefix,
                start_b,
                start_b + len(failed_prefix),
                StitchEventKind.INVALID_UTF8_REPLACED,
                "invalid UTF-8 continuation sequence",
                spans,
                diagnostics,
            )

        needed, sec_min, sec_max = _expected_utf8_length(byte_val)
        if needed == 1:
            self._emit_char(chr(byte_val), abs_pos, abs_pos + 1, spans)
            return
        if needed > 1:
            self._utf8_buf.append(byte_val)
            self._utf8_start_byte = abs_pos
            self._utf8_needed = needed
            self._utf8_second_min = sec_min
            self._utf8_second_max = sec_max
            return

        if self._fallback_mode is FallbackMode.GB18030 and 0x81 <= byte_val <= 0xFE:
            self._gb_buf.append(byte_val)
            self._gb_start_byte = abs_pos
            return

        self._emit_replacement(
            bytes((byte_val,)),
            abs_pos,
            abs_pos + 1,
            StitchEventKind.INVALID_UTF8_REPLACED,
            f"invalid UTF-8 lead byte 0x{byte_val:02x}",
            spans,
            diagnostics,
        )
