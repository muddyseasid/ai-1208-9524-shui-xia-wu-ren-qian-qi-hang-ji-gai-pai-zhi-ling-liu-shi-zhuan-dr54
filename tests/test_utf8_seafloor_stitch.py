"""Independent unit tests for incremental UTF-8 seafloor stitching and offset fidelity."""

from __future__ import annotations

import random
import unittest

from auv_mission_fsm.utf8_seafloor_stitch import (
    FallbackMode,
    SeafloorUtf8Stitcher,
    StitchEventKind,
    slice_spans_text,
)


class TestUtf8SeafloorStitch(unittest.TestCase):
    def test_leading_bom_stripped_across_single_byte_splits(self) -> None:
        raw = b"\xef\xbb\xbf$AUV[seq=1]"
        stitcher = SeafloorUtf8Stitcher(strip_leading_bom=True)
        out_text: list[str] = []
        diags = []
        spans = []
        for idx in range(len(raw)):
            res = stitcher.feed(raw[idx : idx + 1])
            out_text.append(res.text)
            diags.extend(res.diagnostics)
            spans.extend(res.spans)
        eof_res = stitcher.flush_eof()
        self.assertEqual(eof_res.text, "")
        self.assertEqual("".join(out_text), "$AUV[seq=1]")
        self.assertTrue(stitcher.snapshot().bom_stripped)
        self.assertEqual(diags[0].kind, StitchEventKind.BOM_STRIPPED)
        self.assertEqual(spans[0].char, "$")
        self.assertEqual(spans[0].char_index, 0)
        self.assertEqual(spans[0].byte_start, 3)

    def test_cjk_degree_minute_emoji_combining_offsets_preserved_across_splits(self) -> None:
        sample = '马里亚纳海沟 11°21.5′N 挑战者深渊🌊 Re\u0301seau'
        raw = sample.encode("utf-8")
        stitcher = SeafloorUtf8Stitcher()
        all_spans = []
        for idx in range(len(raw)):
            all_spans.extend(stitcher.feed(raw[idx : idx + 1]).spans)
        all_spans.extend(stitcher.flush_eof().spans)
        reconstructed = "".join(s.char for s in all_spans)
        self.assertEqual(reconstructed, sample)
        target = "挑战者深渊🌊"
        start = sample.index(target)
        end = start + len(target)
        sub, b_start, b_end = slice_spans_text(all_spans, start, end)
        self.assertEqual(sub, target)
        self.assertEqual(raw[b_start:b_end].decode("utf-8"), target)

    def test_mixed_utf8_and_gb18030_legacy_beacon_recovery(self) -> None:
        payload = (
            "马里亚纳:".encode("utf-8")
            + "海沟".encode("gb18030")
            + ":$END".encode("utf-8")
        )
        one_byte = SeafloorUtf8Stitcher(fallback_mode=FallbackMode.GB18030)
        whole = SeafloorUtf8Stitcher(fallback_mode=FallbackMode.GB18030)
        chars_1b = []
        for idx in range(len(payload)):
            chars_1b.append(one_byte.feed(payload[idx : idx + 1]).text)
        chars_1b.append(one_byte.flush_eof().text)
        text_whole = whole.feed(payload).text + whole.flush_eof().text
        self.assertEqual("".join(chars_1b), "马里亚纳:海沟:$END")
        self.assertEqual(text_whole, "马里亚纳:海沟:$END")
        self.assertEqual(one_byte.snapshot().gb18030_recoveries, 2)

    def test_invalid_utf8_continuation_and_overlong_bytes_recovered(self) -> None:
        raw = b"$AUV[\x80\xff\xc0\xaf\xed\xa0\x80]OK"
        stitcher = SeafloorUtf8Stitcher(fallback_mode=FallbackMode.REPLACE)
        parts = [stitcher.feed(raw[i : i + 1]).text for i in range(len(raw))]
        parts.append(stitcher.flush_eof().text)
        decoded = "".join(parts)
        self.assertTrue(decoded.startswith("$AUV["))
        self.assertTrue(decoded.endswith("]OK"))
        self.assertIn("\ufffd", decoded)
        self.assertGreaterEqual(stitcher.snapshot().invalid_sequences, 4)

    def test_truncated_multibyte_sequence_flushed_at_eof(self) -> None:
        raw = "海沟".encode("utf-8")[:-1]
        stitcher = SeafloorUtf8Stitcher()
        r1 = stitcher.feed(raw)
        self.assertEqual(r1.text, "海")
        self.assertEqual(r1.pending_carry_bytes, 2)
        r2 = stitcher.flush_eof()
        self.assertEqual(r2.text, "\ufffd")
        self.assertEqual(r2.diagnostics[0].kind, StitchEventKind.TRUNCATED_UTF8_EOF)

    def test_non_bom_0xef_chinese_punctuation_not_corrupted(self) -> None:
        raw = "，海沟".encode("utf-8")
        self.assertEqual(raw[0], 0xEF)
        stitcher = SeafloorUtf8Stitcher(strip_leading_bom=True)
        out = "".join(stitcher.feed(raw[i : i + 1]).text for i in range(len(raw)))
        out += stitcher.flush_eof().text
        self.assertEqual(out, "，海沟")
        self.assertFalse(stitcher.snapshot().bom_stripped)

    def test_one_byte_random_and_whole_decode_strictly_identical(self) -> None:
        raw = (
            b"\xef\xbb\xbf"
            + '$AUV[seq=7] <WP site="冲绳海槽 25°18′N 🐋">\x80\xfe$END'.encode("utf-8")
        )
        rng = random.Random(101)

        def decode_with_chunks(chunks: list[bytes]) -> list[tuple[str, int, int, int]]:
            st = SeafloorUtf8Stitcher()
            spans = []
            for ch in chunks:
                spans.extend(st.feed(ch).spans)
            spans.extend(st.flush_eof().spans)
            return [(s.char, s.char_index, s.byte_start, s.byte_end) for s in spans]

        rand_chunks: list[bytes] = []
        pos = 0
        while pos < len(raw):
            step = rng.randint(1, 7)
            rand_chunks.append(raw[pos : pos + step])
            pos += step

        whole = decode_with_chunks([raw])
        by_byte = decode_with_chunks([raw[i : i + 1] for i in range(len(raw))])
        by_rand = decode_with_chunks(rand_chunks)
        self.assertEqual(whole, by_byte)
        self.assertEqual(whole, by_rand)


if __name__ == "__main__":
    unittest.main()
