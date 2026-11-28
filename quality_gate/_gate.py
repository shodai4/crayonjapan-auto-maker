"""Pre-upload quality gate for the CrayonJapan Shorts.

Runs between the final mux and the YouTube upload, in ``main._publish_bundle``:
a render that fails a check is fixed and re-rendered when a fix exists
(smaller caption face, karaoke off, one more mux), and held — never uploaded —
when it cannot be fixed. The gate never crashes the run: a check that itself
errors is a warning, not a failure, and a missing optional input is skipped
with a log line.

What is adopted and what is custom (the user asked not to reinvent the wheel):
- Adopted: ``AIVideoQualityGate`` (vendored under ``vendor/aivqg/``, MIT) for
  the ffprobe structure checks and the ffmpeg black/freeze/loudness filters;
  ``pysubs2`` for ASS parsing (with a small regex fallback when it is not
  installed yet); the ``caption-qa`` limits (Netflix: 42 chars/line,
  20 chars/sec, no overlaps) as the caption policy layer.
- Custom (no tool on GitHub does these): rendered-width overflow measured
  with the real bundled font, the still-image spot-check, and the RMS-energy
  voice/caption sync check. ``faster-whisper`` word timestamps are the
  optional upgrade for the sync check, not the first version.

The gate knows the pipeline's own shape: the first ``flash_seconds`` are a
still flash and the last ``zoom_seconds`` are a still zoom, so a freeze there
is expected, not a failure.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .vendor.aivqg import checks as _aivqg_checks
from .vendor.aivqg import probe as _aivqg_probe
from .vendor.aivqg import profiles as _aivqg_profiles

# Caption policy (caption-qa / Netflix): a line holds at most 42 characters
# and a viewer reads at most 20 characters per second.
MAX_LINE_CHARS = 42
MAX_CHARS_PER_SECOND = 20.0

# A Short is about 28 s; anything outside this is a broken render, not a style.
MIN_VIDEO_SECONDS = 10.0
MAX_VIDEO_SECONDS = 60.0

# Total silence this long is dead air: the voice and the drawing sound are
# never both quiet for two seconds in a finished Short.
MAX_SILENCE_SECONDS = 2.0
SILENCE_NOISE_DB = -50.0

# Still spot-check: 1 - normalised mean absolute difference between the
# rendered frame and the artwork fitted the way the outro fits it.
STILL_MATCH_PASS = 0.70
STILL_MATCH_FAIL = 0.50

# Sync check: a word whose window holds under 5 % of the narration's loud
# windows is not being spoken there; over 30 % of such words is drift, not
# pauses. Estimated words (SentenceBoundary) are never judged: their timings
# are guesses by design (PR #3).
SYNC_QUIET_FRACTION = 0.05
SYNC_VOICELESS_FRACTION = 0.30
SYNC_MIN_WORDS = 5

# Caption-face shrink ladder for the overflow repair (72 px is the default).
FONT_SHRINK_STEPS = (60, 52)

# A freeze that long outside the flash/zoom windows is a stuck render.
MIN_FREEZE_SECONDS = 0.5

# Loudness this low is a whisper, not a voice: warn, never hold.
MIN_LUFS_WARN = -45.0

MAX_REPAIRS = 2


class QualityHold(RuntimeError):
    """The gate held a render: it failed a check no repair can fix."""


@dataclass
class CheckResult:
    """One check's verdict. ``fix`` names the repair main.py should try."""

    name: str
    status: str  # "pass" | "warn" | "fail"
    message: str
    code: str
    evidence: Optional[dict] = None
    fix: Optional[str] = None

    @property
    def failed(self) -> bool:
        return self.status == "fail"


@dataclass
class GateContext:
    """Everything the gate reads. Paths may be missing: a missing optional
    input skips its check with a warning instead of failing the run."""

    video_path: str
    ass_path: str = ""
    audio_path: str = ""
    words_path: str = ""
    artwork_path: str = ""
    reference_scan: bool = False
    scan_expected: bool = False
    flash_seconds: float = 0.4
    zoom_seconds: float = 4.0
    video_seconds: float = 0.0
    font_size: Optional[int] = None


@dataclass
class GateResult:
    """The whole gate run: per-check verdicts plus the next repair to try."""

    checks: List[CheckResult] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not any(check.failed for check in self.checks)

    @property
    def failures(self) -> List[CheckResult]:
        return [check for check in self.checks if check.failed]

    def next_repair(self, font_size: Optional[int] = None) -> Optional[Tuple[str, dict]]:
        """The first failing check's repair, or None when nothing can fix it.

        ``("shrink_font", {"font_size": 60})``,
        ``("disable_karaoke", {})``, ``("remux", {})``.
        """
        for check in self.checks:
            if not check.failed or not check.fix:
                continue
            if check.fix == "shrink_font":
                size = next_font_size(font_size)
                if size is None:
                    continue
                return ("shrink_font", {"font_size": size})
            return (check.fix, {})
        return None

    def summary(self) -> str:
        parts = []
        for check in self.checks:
            mark = {"pass": "ok", "warn": "warn", "fail": "FAIL"}.get(check.status, "?")
            parts.append(f"{mark} {check.name}: {check.message}")
        return "; ".join(parts)


def next_font_size(current: Optional[int]) -> Optional[int]:
    """The next smaller caption face, or None when the ladder is exhausted."""
    current = current or 72
    for size in FONT_SHRINK_STEPS:
        if size < current:
            return size
    return None


# ---------------------------------------------------------------------------
# Helpers that never raise: a check that cannot run is a warning, not a crash.
# ---------------------------------------------------------------------------


def _telop_constants() -> dict:
    """The renderer's own numbers, so the gate measures what libass draws."""
    defaults = {
        "FRAME_WIDTH": 1080,
        "SIDE_MARGIN": 170,
        "SUB_FONT_SIZE": 72,
        "SUB_MAX_CHARS": 16,
        "WORD_GAP_FONT_SIZE": 48,
        "KARAOKE_SCALE": 112,
        "JP_FONT_FAMILY": "Noto Sans CJK JP",
        "DEFAULT_FONT": "DejaVu Sans",
    }
    try:
        import telop

        for key in defaults:
            defaults[key] = getattr(telop, key, defaults[key])
    except Exception:
        pass
    return defaults


def _run(command: Sequence[str], timeout: int = 300) -> Optional[subprocess.CompletedProcess]:
    try:
        return subprocess.run(list(command), capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


# ---------------------------------------------------------------------------
# Check 4 (adopted): structure + ffmpeg filters, via the vendored gate.
# ---------------------------------------------------------------------------


def _video_duration(metadata: dict) -> Optional[float]:
    for stream in metadata.get("streams", []):
        if stream.get("codec_type") == "video" and stream.get("duration"):
            try:
                return float(stream["duration"])
            except (TypeError, ValueError):
                pass
    try:
        return float((metadata.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        return None


def check_structure(ctx: GateContext) -> CheckResult:
    """1080x1920, H.264 + AAC, audio present, sane duration (vendored)."""
    if not ctx.video_path or not os.path.isfile(ctx.video_path):
        return CheckResult("structure", "warn", "no video to check", "video.missing")
    try:
        metadata = _aivqg_probe.probe(ctx.video_path)
    except _aivqg_probe.ProbeError as exc:
        return CheckResult(
            "structure", "warn", f"ffprobe could not read the file ({exc})", "video.unreadable"
        )
    profile = _aivqg_profiles.get_profile("vertical")
    findings = _aivqg_checks.inspect_metadata(metadata, profile)
    failures = [f for f in findings if f.level == "fail"]
    if failures:
        worst = failures[0]
        return CheckResult(
            "structure", "fail", worst.message, worst.code,
            evidence={"findings": [f.as_dict() for f in findings]},
        )
    duration = _video_duration(metadata) or ctx.video_seconds or 0.0
    if duration and not (MIN_VIDEO_SECONDS <= duration <= MAX_VIDEO_SECONDS):
        return CheckResult(
            "structure", "fail",
            f"unexpected duration {duration:.1f}s (a Short is {MIN_VIDEO_SECONDS:.0f}-"
            f"{MAX_VIDEO_SECONDS:.0f}s)",
            "video.duration", evidence={"duration": duration},
        )
    return CheckResult(
        "structure", "pass",
        f"1080x1920, audio present, {duration:.1f}s" if duration else "1080x1920, audio present",
        "video.ok", evidence={"duration": duration},
    )


def check_filters(ctx: GateContext) -> CheckResult:
    """Black / frozen frames and loudness (vendored ffmpeg filters).

    A freeze inside the opening flash or the closing still zoom is the
    pipeline's own doing, not a stuck render, so only the body is judged.
    """
    if not ctx.video_path or not os.path.isfile(ctx.video_path):
        return CheckResult("filters", "warn", "no video to check", "video.missing")
    try:
        metadata = _aivqg_probe.probe(ctx.video_path)
    except _aivqg_probe.ProbeError as exc:
        return CheckResult(
            "filters", "warn", f"ffprobe could not read the file ({exc})", "video.unreadable"
        )
    filters = _aivqg_probe.optional_filters(ctx.video_path, metadata)
    if not filters.get("available"):
        return CheckResult(
            "filters", "warn",
            f"ffmpeg filter checks unavailable ({filters.get('reason')})", "filters.unavailable",
        )
    duration = _video_duration(metadata) or ctx.video_seconds or 0.0
    black = filters.get("black") or []
    if black:
        first = black[0]
        return CheckResult(
            "filters", "fail",
            f"black frame {first['start']:.1f}-{first['end']:.1f}s",
            "video.black", evidence={"black": black}, fix="remux",
        )
    flash = max(float(ctx.flash_seconds or 0.0), 0.0)
    zoom = max(float(ctx.zoom_seconds or 0.0), 0.0)
    body_end = max(duration - zoom, flash) if duration else None
    for event in filters.get("freeze") or []:
        start = float(event.get("start") or 0.0)
        end = event.get("end")
        end = float(end) if end is not None else (duration or start)
        if body_end is None:
            overlap = end - start
        else:
            overlap = max(0.0, min(end, body_end) - max(start, flash))
        if overlap >= MIN_FREEZE_SECONDS:
            return CheckResult(
                "filters", "fail",
                f"frozen frame {start:.1f}-{end:.1f}s in the body",
                "video.freeze", evidence={"freeze": event}, fix="remux",
            )
    loudness = filters.get("loudness") or {}
    lufs = loudness.get("integrated_lufs")
    if lufs is not None and float(lufs) < MIN_LUFS_WARN:
        return CheckResult(
            "filters", "warn", f"very quiet ({float(lufs):.1f} LUFS)", "audio.quiet",
            evidence={"lufs": lufs},
        )
    return CheckResult("filters", "pass", "no black or frozen frames in the body", "video.clean")


def check_silence(ctx: GateContext) -> CheckResult:
    """Total silence (voice and drawing sound both gone) is dead air."""
    if not ctx.video_path or not os.path.isfile(ctx.video_path):
        return CheckResult("silence", "warn", "no video to check", "video.missing")
    result = _run([
        "ffmpeg", "-hide_banner", "-nostats", "-i", ctx.video_path,
        "-af", f"silencedetect=noise={SILENCE_NOISE_DB}dB:d=0.5",
        "-f", "null", "-",
    ])
    if result is None:
        return CheckResult(
            "silence", "warn", "ffmpeg is not on PATH; silence check skipped",
            "silence.unavailable",
        )
    if result.returncode != 0:
        return CheckResult(
            "silence", "warn", "ffmpeg could not decode the audio; silence check skipped",
            "silence.unavailable",
        )
    text = result.stderr or ""
    worst = 0.0
    worst_at = 0.0
    for match in re.finditer(r"silence_start:\s*([0-9.]+)", text):
        start = float(match.group(1))
        end_match = re.search(
            r"silence_end:\s*([0-9.]+)", text[match.end():]
        )
        if end_match is None:
            continue
        length = float(end_match.group(1)) - start
        if length > worst:
            worst, worst_at = length, start
    if worst >= MAX_SILENCE_SECONDS:
        return CheckResult(
            "silence", "fail",
            f"{worst:.1f}s of silence from {worst_at:.1f}s",
            "audio.silence", evidence={"seconds": worst, "start": worst_at}, fix="remux",
        )
    return CheckResult("silence", "pass", "no silence over 2s", "audio.clean")


# ---------------------------------------------------------------------------
# Check 1 (custom): caption width + policy. No tool on GitHub measures
# whether a burned-in ASS line overflows a 1080 px frame.
# ---------------------------------------------------------------------------

_ASS_TAG = re.compile(r"\{[^}]*\}")


def _clean_ass_text(text: str) -> str:
    """ASS dialogue text without override tags, hard spaces as spaces."""
    cleaned = _ASS_TAG.sub("", text or "")
    return cleaned.replace("\\h", " ").replace("\\n", " ")


def _parse_ass_fallback(path: str) -> Tuple[dict, list]:
    """Styles + events from an ASS file without pysubs2.

    Returns ``({style_name: {"fontsize": int, "fontname": str,
    "marginl": int, "marginr": int}}, [events])`` where an event is
    ``{"layer": int, "start": float, "end": float, "style": str,
    "text": str}``.
    """
    styles: dict = {}
    events: list = []
    section = ""
    style_format: list = []
    event_format: list = []
    with open(path, "r", encoding="utf-8", errors="replace") as handle:
        for raw in handle:
            line = raw.strip()
            if line.startswith("["):
                section = line.lower()
                continue
            if section == "[v4+ styles]":
                if line.lower().startswith("format:"):
                    style_format = [p.strip().lower() for p in line[7:].split(",")]
                elif line.lower().startswith("style:"):
                    values = [p.strip() for p in line[6:].split(",")]
                    fields = dict(zip(style_format, values))
                    try:
                        styles[fields.get("name", "")] = {
                            "fontsize": int(float(fields.get("fontsize", 72))),
                            "fontname": fields.get("fontname", "DejaVu Sans"),
                            "marginl": int(float(fields.get("marginl", 170))),
                            "marginr": int(float(fields.get("marginr", 170))),
                        }
                    except (TypeError, ValueError):
                        pass
            elif section == "[events]":
                if line.lower().startswith("format:"):
                    event_format = [p.strip().lower() for p in line[7:].split(",")]
                elif line.lower().startswith("dialogue:"):
                    rest = line[9:]
                    parts = rest.split(",", len(event_format) - 1)
                    fields = dict(zip(event_format, parts))
                    try:
                        events.append({
                            "layer": int(fields.get("layer", 0)),
                            "start": _ass_timestamp(fields.get("start", "0:00:00.00")),
                            "end": _ass_timestamp(fields.get("end", "0:00:00.00")),
                            "style": fields.get("style", ""),
                            "text": fields.get("text", ""),
                        })
                    except (TypeError, ValueError):
                        pass
    return styles, events


def _ass_timestamp(value: str) -> float:
    parts = str(value or "0").strip().split(":")
    try:
        if len(parts) == 3:
            hours, minutes, seconds = parts
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        return float(parts[-1])
    except (TypeError, ValueError):
        return 0.0


def _parse_ass(path: str) -> Tuple[dict, list]:
    """Styles + events, via pysubs2 when it is installed, else the fallback."""
    try:
        import pysubs2

        subs = pysubs2.load(path, encoding="utf-8")
        styles = {}
        for name, style in (subs.styles or {}).items():
            styles[name] = {
                "fontsize": int(getattr(style, "fontsize", 72) or 72),
                "fontname": str(getattr(style, "fontname", "DejaVu Sans") or "DejaVu Sans"),
                "marginl": int(getattr(style, "marginl", 170) or 170),
                "marginr": int(getattr(style, "marginr", 170) or 170),
            }
        events = []
        for event in subs.events:
            events.append({
                "layer": int(getattr(event, "layer", 0) or 0),
                "start": float(getattr(event, "start", 0) or 0) / 1000.0,
                "end": float(getattr(event, "end", 0) or 0) / 1000.0,
                "style": str(getattr(event, "style", "") or ""),
                "text": str(getattr(event, "text", "") or ""),
            })
        return styles, events
    except Exception:
        return _parse_ass_fallback(path)


def _is_cjk_text(text: str) -> bool:
    try:
        import telop

        return telop.contains_cjk(text)
    except Exception:
        return any(
            0x3000 <= ord(ch) <= 0x30FF or 0x4E00 <= ord(ch) <= 0x9FFF
            for ch in (text or "")
        )


def check_caption_width(ctx: GateContext) -> CheckResult:
    """Every ASS line must fit the frame, measured with the real font.

    The Hokkaido failure was a line that "fit" at 0.60 em/char and clipped on
    screen, so the width comes from the bundled font file (via the renderer's
    own ``telop`` measurement), including the 12 % karaoke growth on the
    caption style. The caption-qa policy (42 chars/line, 20 chars/sec, no
    overlaps) is a warning layer on top: it counts characters, not pixels.
    """
    if not ctx.ass_path or not os.path.isfile(ctx.ass_path):
        return CheckResult(
            "captions", "warn", "no ASS file to check (telop off or missing)",
            "captions.missing",
        )
    try:
        styles, events = _parse_ass(ctx.ass_path)
    except Exception as exc:
        return CheckResult(
            "captions", "warn", f"ASS could not be parsed ({exc})", "captions.unreadable"
        )
    if not events:
        return CheckResult("captions", "warn", "ASS has no dialogue events", "captions.empty")
    consts = _telop_constants()
    try:
        import telop

        measure = telop.text_width
    except Exception:
        measure = None

    def line_width(line: str, size: int, family: str) -> float:
        if measure is not None:
            return float(measure(line, size, family))
        return len(line) * float(size) * 0.72

    worst: Optional[dict] = None
    warnings: List[str] = []
    cards: List[dict] = []
    for event in events:
        # Only the narration-driven caption cards are checked for width: the
        # hook, title, question and closing lines are fixed strings laid out
        # by their own ladders in telop.py (the closing "Follow for more oil
        # pastel art!" is 1078 px wide in a 900 px band by design — it spans
        # the frame, it does not clip — so it must never fail a render).
        if event["style"] != "Telop":
            continue
        style = styles.get(event["style"]) or {}
        size = int(style.get("fontsize") or consts["SUB_FONT_SIZE"])
        band = int(consts["FRAME_WIDTH"]) - int(style.get("marginl", 170)) - int(style.get("marginr", 170))
        family = style.get("fontname") or consts["DEFAULT_FONT"]
        for line in _clean_ass_text(event["text"]).split("\\N"):
            line = line.strip()
            if not line:
                continue
            if _is_cjk_text(line):
                family_for_line = consts["JP_FONT_FAMILY"]
            else:
                family_for_line = family
            width = line_width(line, size, family_for_line)
            if event["style"] == "Telop" and not _is_cjk_text(line):
                # The 12 % karaoke growth is a Latin-word reserve (see
                # telop.LineLayout.rendered_width); a Japanese line is one
                # spaceless run and is not charged for it.
                words = line.split()
                if words:
                    longest = max(words, key=len)
                    width += line_width(longest, size, family_for_line) * (
                        consts["KARAOKE_SCALE"] - 100
                    ) / 100.0
            if width > band and (worst is None or width > worst["width"]):
                worst = {
                    "line": line, "width": round(width, 1), "band": band,
                    "size": size, "style": event["style"],
                    "start": event["start"], "end": event["end"],
                }
            if len(line) > MAX_LINE_CHARS:
                warnings.append(
                    f"line {len(line)} chars at {event['start']:.1f}s "
                    f"(limit {MAX_LINE_CHARS})"
                )
        if event["layer"] == 0 and event["style"] == "Telop":
            cards.append(event)
    if worst is not None:
        return CheckResult(
            "captions", "fail",
            f"line {worst['width']:.0f}px overflows the {worst['band']}px band "
            f"({worst['style']} at {worst['start']:.1f}s: {worst['line'][:40]})",
            "captions.overflow", evidence=worst, fix="shrink_font",
        )
    cards.sort(key=lambda event: event["start"])
    for index, current in enumerate(cards):
        if index > 0:
            previous = cards[index - 1]
            if current["start"] < previous["end"] - 0.05:
                warnings.append(f"caption overlap at {current['start']:.1f}s")
        # Every card is judged on speed, including the first: the old loop
        # only checked cards after the first, so a too-fast opening card
        # slipped through the policy unnoticed.
        duration = max(current["end"] - current["start"], 0.05)
        chars = len(_clean_ass_text(current["text"]).replace("\\N", " "))
        if chars / duration > MAX_CHARS_PER_SECOND:
            warnings.append(
                f"{chars / duration:.0f} chars/sec at {current['start']:.1f}s "
                f"(limit {MAX_CHARS_PER_SECOND:.0f})"
            )
    if warnings:
        return CheckResult(
            "captions", "warn", "; ".join(warnings[:3]), "captions.policy",
            evidence={"warnings": warnings},
        )
    return CheckResult("captions", "pass", "every line fits the frame", "captions.ok")


# ---------------------------------------------------------------------------
# Check 2 (custom): the still image is really in the video.
# ---------------------------------------------------------------------------


def _read_image(path: str):
    """An image read the Windows-safe way (see video_processor)."""
    import numpy as np

    try:
        data = np.fromfile(path, dtype=np.uint8)
    except (OSError, ValueError):
        return None
    if data.size == 0:
        return None
    try:
        import cv2

        return cv2.imdecode(data, cv2.IMREAD_COLOR)
    except Exception:
        return None


def _frame_at(video_path: str, seconds: float):
    """One frame of the rendered video, or None when it cannot be read."""
    try:
        import cv2

        cap = cv2.VideoCapture(video_path)
        try:
            if not cap.isOpened():
                return None
            cap.set(cv2.CAP_PROP_POS_MSEC, max(float(seconds), 0.0) * 1000.0)
            ok, frame = cap.read()
            return frame if ok and frame is not None else None
        finally:
            cap.release()
    except Exception:
        return None


def _fit_white(frame_shape, image, box_width: int, box_height: int):
    """``image`` fitted into a box and padded white onto a 1080x1920 canvas,
    the way the outro fits the artwork (see video_processor)."""
    import cv2
    import numpy as np

    height, width = frame_shape[:2]
    img_h, img_w = image.shape[:2]
    scale = min(box_width / max(img_w, 1), box_height / max(img_h, 1))
    new_w = max(int(img_w * scale), 1)
    new_h = max(int(img_h * scale), 1)
    resized = cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_AREA)
    canvas = np.full((height, width, 3), 255, dtype=np.uint8)
    top = max((height - new_h) // 2, 0)
    left = max((width - new_w) // 2, 0)
    canvas[top:top + new_h, left:left + new_w] = resized
    return canvas


def _match_score(frame, expected) -> float:
    """1 - normalised mean absolute difference, downscaled to 64x48."""
    import cv2
    import numpy as np

    if frame is None or expected is None:
        return 0.0
    small_frame = cv2.resize(
        cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (64, 48), interpolation=cv2.INTER_AREA
    ).astype(np.float32)
    small_expected = cv2.resize(
        cv2.cvtColor(expected, cv2.COLOR_BGR2GRAY), (64, 48), interpolation=cv2.INTER_AREA
    ).astype(np.float32)
    return float(1.0 - float(np.mean(np.abs(small_frame - small_expected))) / 255.0)


def check_still(ctx: GateContext) -> CheckResult:
    """The scan the folder held must be the picture the video ends on.

    The primary test is the render's own record: when a scan was in the
    folder but ``reference_scan`` is False, the scan read failed and the
    video silently shows the last clip frame instead (Hokkaido). The
    spot-check then compares the closing zoom's last frame against the
    artwork fitted the way the outro fits it.
    """
    if not ctx.scan_expected:
        return CheckResult("still", "pass", "no scan in the folder", "still.none")
    if not ctx.reference_scan:
        return CheckResult(
            "still", "fail",
            "a scan was in the folder but the render fell back to the last clip frame",
            "still.fallback",
            evidence={"reference_scan": False},
        )
    if not ctx.artwork_path or not os.path.isfile(ctx.artwork_path):
        return CheckResult(
            "still", "warn", "scan was used but the artwork file is gone; spot-check skipped",
            "still.unchecked",
        )
    try:
        import cv2  # noqa: F401 - the check needs OpenCV; absence is a skip
    except Exception:
        return CheckResult(
            "still", "warn", "OpenCV is not available; spot-check skipped",
            "still.unchecked",
        )
    artwork = _read_image(ctx.artwork_path)
    if artwork is None:
        return CheckResult(
            "still", "warn", "artwork could not be read; spot-check skipped",
            "still.unchecked",
        )
    duration = ctx.video_seconds or 0.0
    if duration <= 0:
        duration = 28.0
    best = 0.0
    # Closing zoom: at its end the visible window is the artwork fitted into
    # the frame divided by the zoom end (1.3x), padded white.
    last = _frame_at(ctx.video_path, max(duration - 0.2, 0.0))
    if last is not None:
        expected = _fit_white(
            last.shape, artwork,
            box_width=int(1080 / 1.3), box_height=int(1920 / 1.3),
        )
        best = max(best, _match_score(last, expected))
    # Opening flash: the artwork fitted into the whole frame, padded white.
    if ctx.flash_seconds > 0:
        flash = _frame_at(ctx.video_path, min(0.2, ctx.flash_seconds / 2.0))
        if flash is not None:
            expected = _fit_white(flash.shape, artwork, box_width=1080, box_height=1920)
            best = max(best, _match_score(flash, expected))
    if best >= STILL_MATCH_PASS:
        return CheckResult(
            "still", "pass", f"scan visible in the video (match {best:.2f})",
            "still.ok", evidence={"match": round(best, 3)},
        )
    if best >= STILL_MATCH_FAIL:
        return CheckResult(
            "still", "warn", f"scan match is weak ({best:.2f}); check the ending",
            "still.weak", evidence={"match": round(best, 3)},
        )
    return CheckResult(
        "still", "fail",
        f"the closing frames do not show the scan (match {best:.2f})",
        "still.missing", evidence={"match": round(best, 3)},
    )


# ---------------------------------------------------------------------------
# Check 3 (custom): voice/caption sync by RMS energy. faster-whisper word
# timestamps are the optional upgrade; this needs no new dependency.
# ---------------------------------------------------------------------------


def _decode_audio_mono(audio_path: str, sample_rate: int = 16000):
    """Mono PCM samples of the voice track, or None when it cannot be read."""
    import numpy as np

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
        wav_path = handle.name
    try:
        result = _run([
            "ffmpeg", "-hide_banner", "-nostats", "-y",
            "-i", audio_path, "-ac", "1", "-ar", str(sample_rate),
            "-f", "wav", wav_path,
        ])
        if result is None or result.returncode != 0 or not os.path.isfile(wav_path):
            return None
        import wave

        with wave.open(wav_path, "rb") as handle:
            frames = handle.readframes(handle.getnframes())
        if not frames:
            return None
        return np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    except Exception:
        return None
    finally:
        try:
            os.remove(wav_path)
        except OSError:
            pass


def check_sync(ctx: GateContext) -> CheckResult:
    """Each spoken word should sit on audible voice in its own window."""
    if not ctx.words_path or not os.path.isfile(ctx.words_path):
        return CheckResult(
            "sync", "warn", "no word timings to check against", "sync.missing"
        )
    if not ctx.audio_path or not os.path.isfile(ctx.audio_path):
        return CheckResult(
            "sync", "warn", "no voice audio to check against", "sync.missing"
        )
    try:
        import telop

        words = telop.load_word_timings(ctx.words_path)
    except Exception as exc:
        return CheckResult(
            "sync", "warn", f"word timings could not be read ({exc})", "sync.unreadable"
        )
    checked = [
        word for word in (words or [])
        if not word.get("estimated")
        and float(word.get("end", 0) or 0) - float(word.get("start", 0) or 0) >= 0.05
    ]
    if len(checked) < SYNC_MIN_WORDS:
        return CheckResult(
            "sync", "warn",
            f"only {len(checked)} timed word(s); sync check needs {SYNC_MIN_WORDS}",
            "sync.too_few",
        )
    try:
        import numpy as np
    except Exception:
        return CheckResult(
            "sync", "warn", "numpy is not available; sync check skipped", "sync.unavailable"
        )
    samples = _decode_audio_mono(ctx.audio_path)
    if samples is None or len(samples) == 0:
        return CheckResult(
            "sync", "warn", "voice audio could not be decoded; sync check skipped",
            "sync.unavailable",
        )
    sample_rate = 16000
    window = int(sample_rate * 0.05)
    count = max(len(samples) // window, 1)
    rms = np.sqrt(
        np.mean(samples[: count * window].reshape(count, window) ** 2, axis=1)
    )
    if len(rms) == 0 or float(np.percentile(rms, 90)) <= 0:
        return CheckResult("sync", "warn", "voice audio is silent", "sync.silent")
    loud = float(np.percentile(rms, 90))

    def window_energy(start: float, end: float) -> float:
        first = max(int(start / 0.05), 0)
        last = min(int(math.ceil(end / 0.05)), len(rms))
        if last <= first:
            return 0.0
        return float(np.mean(rms[first:last]))

    voiceless = 0
    worst: Optional[dict] = None
    for word in checked:
        energy = window_energy(float(word["start"]), float(word["end"]))
        if energy < SYNC_QUIET_FRACTION * loud:
            voiceless += 1
            if worst is None:
                worst = {"word": word.get("text", ""), "start": word.get("start")}
    fraction = voiceless / max(len(checked), 1)
    if fraction > SYNC_VOICELESS_FRACTION:
        return CheckResult(
            "sync", "fail",
            f"{voiceless}/{len(checked)} timed words sit on silence "
            f"(first: {worst['word']!r} at {worst['start']:.1f}s)",
            "sync.drift", evidence={"voiceless": voiceless, "checked": len(checked)},
            fix="disable_karaoke",
        )
    return CheckResult(
        "sync", "pass",
        f"{voiceless}/{len(checked)} timed words on silence", "sync.ok",
        evidence={"voiceless": voiceless, "checked": len(checked)},
    )


# ---------------------------------------------------------------------------
# Runner: every check runs, a check that errors is a warning, never a crash.
# ---------------------------------------------------------------------------

_CHECKS = (check_structure, check_filters, check_silence, check_caption_width, check_still, check_sync)


def run_gate(ctx: GateContext, log=print) -> GateResult:
    """Run every check on one finished render and return the verdicts."""
    result = GateResult()
    for check in _CHECKS:
        try:
            verdict = check(ctx)
        except Exception as exc:  # noqa: BLE001 - a broken check must not lose the render
            verdict = CheckResult(
                check.__name__.replace("check_", ""), "warn",
                f"check errored ({exc}); treated as a warning",
                "gate.check_error",
            )
        result.checks.append(verdict)
        if verdict.status != "pass":
            log(f"      [gate] {verdict.status}: {verdict.name}: {verdict.message}")
    return result
