"""Pre-upload quality gate for the CrayonJapan Shorts.

``run_gate`` checks one finished render (structure, ffmpeg filters, silence,
caption width, still-image presence, voice/caption sync) and returns a
:class:`GateResult`. A failing check names its repair via
``GateResult.next_repair``; when nothing can fix it, the caller raises
:class:`QualityHold` and the render is never uploaded.
"""

from ._gate import (
    MAX_REPAIRS,
    CheckResult,
    GateContext,
    GateResult,
    QualityHold,
    next_font_size,
    run_gate,
)

__all__ = [
    "MAX_REPAIRS",
    "CheckResult",
    "GateContext",
    "GateResult",
    "QualityHold",
    "next_font_size",
    "run_gate",
]
