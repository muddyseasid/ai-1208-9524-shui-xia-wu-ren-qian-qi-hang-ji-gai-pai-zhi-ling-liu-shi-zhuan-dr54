"""Public exports for incremental UTF-8 seafloor text stitching and offset mapping."""

from auv_mission_fsm.utf8_seafloor_stitch.contracts import (
    CharByteSpan,
    FallbackMode,
    SeafloorDecoderSnapshot,
    StitchDiagnostic,
    StitchEventKind,
    StitchedChunkResult,
)
from auv_mission_fsm.utf8_seafloor_stitch.service import (
    SeafloorUtf8Stitcher,
    slice_spans_text,
)

__all__ = [
    "CharByteSpan",
    "FallbackMode",
    "SeafloorDecoderSnapshot",
    "SeafloorUtf8Stitcher",
    "StitchDiagnostic",
    "StitchEventKind",
    "StitchedChunkResult",
    "slice_spans_text",
]
