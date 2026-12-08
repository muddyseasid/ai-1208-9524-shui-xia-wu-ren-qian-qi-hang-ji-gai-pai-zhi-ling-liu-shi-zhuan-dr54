"""Independent unit tests for incremental waypoint lexical scanning."""

from __future__ import annotations

import random
import unittest

from auv_mission_fsm.utf8_seafloor_stitch import SeafloorUtf8Stitcher
from auv_mission_fsm.waypoint_token_lexer import (
    IncrementalWaypointLexer,
    LexerConfig,
    WaypointTokenKind,
)


def _lex_stream(raw: bytes, chunk_sizes: list[int], config: LexerConfig | None = None):
    stitcher = SeafloorUtf8Stitcher()
    lexer = IncrementalWaypointLexer(config=config)
    tokens = []
    pos = 0
    idx = 0
    while pos < len(raw):
        step = chunk_sizes[idx % len(chunk_sizes)]
        idx += 1
        res = stitcher.feed(raw[pos : pos + step])
        tokens.extend(lexer.feed_spans(res.spans))
        pos += step
    eof_s = stitcher.flush_eof()
    tokens.extend(lexer.feed_spans(eof_s.spans))
    tokens.extend(lexer.flush_eof())
    return tokens


class TestWaypointTokenLexer(unittest.TestCase):
    def test_single_byte_random_and_whole_lex_tokens_identical(self) -> None:
        raw = (
            b"\xef\xbb\xbf"
            + (
                '$AUV[seq=42 auv=HADAL-07] '
                '<SONAR ping=12.4kHz floor="马里亚纳北坡 11°21′N"> '
                '<WP lat=11°21.5′N lon=142°14.0′E depth=3,850.5 phase=DIVE site="海脊🌊"> '
                '{note="避让\\"光缆\\"", nested={arr=[1, 2, true]}} $END'
            ).encode("utf-8")
        )
        rng = random.Random(2025)
        rand_sizes = [rng.randint(1, 17) for _ in range(128)]
        whole = _lex_stream(raw, [len(raw)])
        by_byte = _lex_stream(raw, [1])
        by_rand = _lex_stream(raw, rand_sizes)
        self.assertEqual([t.to_dict() for t in whole], [t.to_dict() for t in by_byte])
        self.assertEqual([t.to_dict() for t in whole], [t.to_dict() for t in by_rand])

    def test_escaped_quotes_and_cjk_string_spans_match_source(self) -> None:
        text = '$AUV[seq=1] <WP site="挑战者深渊🌊"> {note="避让\\"中继器\\""} $END'
        raw = text.encode("utf-8")
        tokens = _lex_stream(raw, [1])
        strings = [t for t in tokens if t.kind is WaypointTokenKind.STRING]
        self.assertEqual(len(strings), 2)
        site_tok, note_tok = strings
        self.assertEqual(site_tok.value, "挑战者深渊🌊")
        self.assertEqual(text[site_tok.char_start : site_tok.char_end], "挑战者深渊🌊")
        self.assertEqual(raw[site_tok.byte_start : site_tok.byte_end].decode("utf-8"), "挑战者深渊🌊")
        self.assertEqual(note_tok.value, '避让"中继器"')

    def test_thousand_separated_depth_and_dms_coords_kept_intact(self) -> None:
        raw = '<WP lat=11°21.5′N lon=142°12.0′E depth=3,850.75>'.encode("utf-8")
        tokens = _lex_stream(raw, [1])
        atoms = [t.value for t in tokens if t.kind is WaypointTokenKind.ATOM]
        self.assertIn("11°21.5′N", atoms)
        self.assertIn("142°12.0′E", atoms)
        self.assertIn("3,850.75", atoms)

    def test_midstream_bom_skipped_before_frame_marker(self) -> None:
        raw = b"$AUV[seq=1] $END\xef\xbb\xbf$AUV[seq=2] $END"
        tokens = _lex_stream(raw, [1])
        opens = [t for t in tokens if t.kind is WaypointTokenKind.FRAME_OPEN]
        ends = [t for t in tokens if t.kind is WaypointTokenKind.FRAME_END]
        self.assertEqual(len(opens), 2)
        self.assertEqual(len(ends), 2)

    def test_excessive_metadata_nesting_emits_lex_error_and_recovers(self) -> None:
        raw = b"$AUV[seq=1] {{{{{nested}}}}} $END $AUV[seq=2] $END"
        tokens = _lex_stream(raw, [1], config=LexerConfig(max_nesting_depth=3))
        errs = [t for t in tokens if t.kind is WaypointTokenKind.LEX_ERROR]
        self.assertTrue(any(e.error_code == "NESTING_DEPTH_EXCEEDED" for e in errs))
        opens = [t for t in tokens if t.kind is WaypointTokenKind.FRAME_OPEN]
        self.assertEqual(len(opens), 2)

    def test_unclosed_string_and_unclosed_tag_emit_errors_without_poisoning_next_frame(self) -> None:
        raw = b'$AUV[seq=1] <WP site="broken\n$AUV[seq=2] <WP depth=100> $END'
        tokens = _lex_stream(raw, [1])
        errs = [t for t in tokens if t.kind is WaypointTokenKind.LEX_ERROR]
        self.assertTrue(any(e.error_code == "UNCLOSED_STRING" for e in errs))
        opens = [t for t in tokens if t.kind is WaypointTokenKind.FRAME_OPEN]
        ends = [t for t in tokens if t.kind is WaypointTokenKind.FRAME_END]
        self.assertEqual(len(opens), 2)
        self.assertEqual(len(ends), 1)

    def test_flush_eof_reports_truncated_header_or_meta_structure(self) -> None:
        raw = b"$AUV[seq=9 auv=HADAL"
        tokens = _lex_stream(raw, [1])
        errs = [t for t in tokens if t.kind is WaypointTokenKind.LEX_ERROR]
        self.assertTrue(any(e.error_code == "TRUNCATED_IN_HEADER" for e in errs))
        self.assertEqual(tokens[-1].kind, WaypointTokenKind.EOF)


if __name__ == "__main__":
    unittest.main()
