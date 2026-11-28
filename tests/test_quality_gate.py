"""Pre-upload quality gate: caption width, still, sync, structure, filters."""

import json
import math
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave

import quality_gate
from quality_gate import _gate as gate
from unittest import mock

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = unittest.skipUnless(FFMPEG, "ffmpeg is not on PATH")


def write_ass(path, events, fontsize=72):
    """A minimal ASS with one Telop style and the given (start, end, text)."""
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
        "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
        "MarginL, MarginR, MarginV, Encoding",
        f"Style: Telop,DejaVu Sans,{fontsize},&H00FFFFFF&,&H000000FF&,&H00000000&,"
        f"&H00000000&,1,0,0,0,100,100,0,0,1,6,3,2,170,170,380,1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for start, end, text in events:
        lines.append(
            f"Dialogue: 0,{_ts(start)},{_ts(end)},Telop,,0,0,0,,{text}"
        )
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    return path


def _ts(seconds):
    minutes, secs = divmod(seconds, 60)
    return f"0:{int(minutes):02d}:{secs:05.2f}"


def write_words(path, words):
    with open(path, "w", encoding="utf-8") as handle:
        json.dump({"words": words}, handle)
    return path


def write_tone_wav(path, bursts, seconds=6.0, sample_rate=16000):
    """Mono WAV with a 440 Hz tone inside each (start, end) burst."""
    count = int(seconds * sample_rate)
    frames = bytearray()
    for index in range(count):
        moment = index / sample_rate
        loud = any(start <= moment < end for start, end in bursts)
        value = 0.5 * math.sin(2 * math.pi * 440 * moment) if loud else 0.0
        frames += struct.pack("<h", int(value * 32767))
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(bytes(frames))
    return path


def make_video(path, color="red", seconds=12, audio="sine", width=1080, height=1920,
               video_source=None):
    """A test video with a tone or silent audio track.

    ``video_source`` is a lavfi video input (default: one solid colour — which
    is frozen by definition, so a test that must pass the freeze check uses
    ``testsrc`` instead).
    """
    audio_input = (
        ["-f", "lavfi", "-i", f"sine=frequency=440:d={seconds}"]
        if audio == "sine"
        else ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"]
    )
    video_input = (
        ["-f", "lavfi", "-i", video_source]
        if video_source is not None
        else ["-f", "lavfi", "-i", f"color=c={color}:s={width}x{height}:d={seconds}"]
    )
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-nostats", "-y",
            *video_input,
            *audio_input,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-shortest", path,
        ],
        check=True, capture_output=True,
    )
    return path


class CaptionWidthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _ctx(self, events, fontsize=72):
        ass = write_ass(os.path.join(self.tmp.name, "telop.ass"), events, fontsize)
        return gate.GateContext(video_path="", ass_path=ass)

    def test_the_hokkaido_line_fails_with_shrink_font(self):
        result = gate.check_caption_width(self._ctx([
            (0.3, 4.0, "The original postcard link is in the description."),
        ]))
        self.assertEqual(result.status, "fail")
        self.assertEqual(result.code, "captions.overflow")
        self.assertEqual(result.fix, "shrink_font")
        self.assertIn("postcard", result.message)

    def test_a_short_line_passes(self):
        result = gate.check_caption_width(self._ctx([(0.3, 2.0, "Watch the cream")]))
        self.assertEqual(result.status, "pass")

    def test_a_fast_card_warns_on_chars_per_second(self):
        # 8 characters in 0.3 s is 27 chars/sec: readable width, unreadable speed.
        result = gate.check_caption_width(self._ctx([(0.3, 0.6, "Watch it")]))
        self.assertEqual(result.status, "warn")
        self.assertIn("chars/sec", result.message)

    def test_overlapping_cards_warn(self):
        result = gate.check_caption_width(self._ctx([
            (0.3, 2.0, "Watch the cream"),
            (1.5, 3.0, "into a postcard"),
        ]))
        self.assertEqual(result.status, "warn")
        self.assertIn("overlap", result.message)

    def test_a_missing_ass_file_warns_instead_of_failing(self):
        ctx = gate.GateContext(video_path="", ass_path=os.path.join(self.tmp.name, "no.ass"))
        result = gate.check_caption_width(ctx)
        self.assertEqual(result.status, "warn")

    def test_the_fallback_parser_reads_the_same_file(self):
        ass = write_ass(
            os.path.join(self.tmp.name, "telop.ass"),
            [(0.3, 4.0, "The original postcard link is in the description.")],
        )
        styles, events = gate._parse_ass_fallback(ass)
        self.assertEqual(styles["Telop"]["fontsize"], 72)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["style"], "Telop")
        self.assertIn("description", events[0]["text"])


class RepairLadderTests(unittest.TestCase):
    def test_the_font_ladder_steps_down_then_stops(self):
        self.assertEqual(gate.next_font_size(None), 60)
        self.assertEqual(gate.next_font_size(72), 60)
        self.assertEqual(gate.next_font_size(60), 52)
        self.assertIsNone(gate.next_font_size(52))
        self.assertIsNone(gate.next_font_size(40))

    def test_next_repair_prefers_the_first_fixable_failure(self):
        result = gate.GateResult(checks=[
            gate.CheckResult("captions", "fail", "overflow", "captions.overflow", fix="shrink_font"),
            gate.CheckResult("still", "fail", "fallback", "still.fallback"),
        ])
        self.assertEqual(result.next_repair(), ("shrink_font", {"font_size": 60}))
        self.assertEqual(result.next_repair(60), ("shrink_font", {"font_size": 52}))
        self.assertIsNone(result.next_repair(52))

    def test_an_unfixable_failure_has_no_repair(self):
        result = gate.GateResult(checks=[
            gate.CheckResult("still", "fail", "fallback", "still.fallback"),
        ])
        self.assertIsNone(result.next_repair())
        self.assertFalse(result.passed)


class StillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _artwork(self, name="artwork.jpg", color=(40, 120, 200)):
        import cv2
        import numpy as np

        path = os.path.join(self.tmp.name, name)
        canvas = np.full((600, 800, 3), color, dtype=np.uint8)
        canvas[100:500, 100:700] = (200, 60, 60)
        cv2.imwrite(path, canvas)
        return path

    def test_a_scan_that_fell_back_is_a_failure(self):
        ctx = gate.GateContext(
            video_path="", artwork_path=self._artwork(),
            reference_scan=False, scan_expected=True,
        )
        result = gate.check_still(ctx)
        self.assertEqual(result.status, "fail")
        self.assertEqual(result.code, "still.fallback")

    def test_no_scan_in_the_folder_passes(self):
        ctx = gate.GateContext(video_path="", reference_scan=False, scan_expected=False)
        self.assertEqual(gate.check_still(ctx).status, "pass")

    def test_identical_frames_match_and_different_ones_do_not(self):
        import cv2
        import numpy as np

        art = gate._read_image(self._artwork())
        same = art.copy()
        other = np.full(art.shape, 255, dtype=np.uint8)
        self.assertGreater(gate._match_score(art, same), 0.99)
        self.assertLess(gate._match_score(art, other), 0.50)

    def test_the_fitted_canvas_is_the_frame_size(self):
        import numpy as np

        art = np.full((600, 800, 3), 120, dtype=np.uint8)
        fitted = gate._fit_white((1920, 1080, 3), art, box_width=831, box_height=1476)
        self.assertEqual(fitted.shape, (1920, 1080, 3))

    @needs_ffmpeg
    def test_a_video_ending_on_the_scan_passes(self):
        import cv2
        import numpy as np

        artwork_path = self._artwork()
        art = gate._read_image(artwork_path)
        frame = gate._fit_white((1920, 1080, 3), art, box_width=int(1080 / 1.3), box_height=int(1920 / 1.3))
        video = os.path.join(self.tmp.name, "still.mp4")
        writer = cv2.VideoWriter(video, cv2.VideoWriter_fourcc(*"mp4v"), 10, (1080, 1920))
        for _ in range(120):
            writer.write(frame)
        writer.release()
        ctx = gate.GateContext(
            video_path=video, artwork_path=artwork_path,
            reference_scan=True, scan_expected=True, video_seconds=12.0,
        )
        result = gate.check_still(ctx)
        self.assertEqual(result.status, "pass", result.message)

    @needs_ffmpeg
    def test_a_video_ending_on_something_else_fails(self):
        import cv2
        import numpy as np

        artwork_path = self._artwork()
        video = os.path.join(self.tmp.name, "other.mp4")
        writer = cv2.VideoWriter(video, cv2.VideoWriter_fourcc(*"mp4v"), 10, (1080, 1920))
        for _ in range(120):
            writer.write(np.full((1920, 1080, 3), (255, 0, 0), dtype=np.uint8))
        writer.release()
        ctx = gate.GateContext(
            video_path=video, artwork_path=artwork_path,
            reference_scan=True, scan_expected=True, video_seconds=12.0,
        )
        result = gate.check_still(ctx)
        self.assertEqual(result.status, "fail")
        self.assertEqual(result.code, "still.missing")


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _words(self, starts):
        return [
            {"text": f"word{i}", "start": start, "end": start + 0.4}
            for i, start in enumerate(starts)
        ]

    @needs_ffmpeg
    def test_aligned_words_pass(self):
        starts = [0.3, 0.9, 1.5, 2.1, 2.7, 3.3]
        audio = write_tone_wav(
            os.path.join(self.tmp.name, "voice.wav"),
            [(start, start + 0.4) for start in starts],
        )
        words = write_words(os.path.join(self.tmp.name, "words.json"), self._words(starts))
        ctx = gate.GateContext(video_path="", audio_path=audio, words_path=words)
        result = gate.check_sync(ctx)
        self.assertEqual(result.status, "pass", result.message)

    @needs_ffmpeg
    def test_words_shifted_off_the_voice_fail(self):
        # The Ichimi drift: the voice is 1.4 s later than the timings say.
        starts = [0.3, 0.9, 1.5, 2.1, 2.7, 3.3]
        audio = write_tone_wav(
            os.path.join(self.tmp.name, "voice.wav"),
            [(start + 1.4, start + 1.8) for start in starts],
        )
        words = write_words(os.path.join(self.tmp.name, "words.json"), self._words(starts))
        ctx = gate.GateContext(video_path="", audio_path=audio, words_path=words)
        result = gate.check_sync(ctx)
        self.assertEqual(result.status, "fail")
        self.assertEqual(result.code, "sync.drift")
        self.assertEqual(result.fix, "disable_karaoke")

    @needs_ffmpeg
    def test_estimated_words_are_never_judged(self):
        starts = [0.3, 0.9, 1.5, 2.1, 2.7, 3.3]
        words = self._words(starts)
        words.append({"text": "guess", "start": 5.0, "end": 5.4, "estimated": True})
        audio = write_tone_wav(
            os.path.join(self.tmp.name, "voice.wav"),
            [(start, start + 0.4) for start in starts],
        )
        words_path = write_words(os.path.join(self.tmp.name, "words.json"), words)
        ctx = gate.GateContext(video_path="", audio_path=audio, words_path=words_path)
        self.assertEqual(gate.check_sync(ctx).status, "pass")

    def test_missing_timings_warn_instead_of_failing(self):
        ctx = gate.GateContext(video_path="", audio_path="", words_path="")
        result = gate.check_sync(ctx)
        self.assertEqual(result.status, "warn")


class StructureAndFilterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_missing_video_warns_instead_of_failing(self):
        ctx = gate.GateContext(video_path=os.path.join(self.tmp.name, "no.mp4"))
        self.assertEqual(gate.check_structure(ctx).status, "warn")
        self.assertEqual(gate.check_filters(ctx).status, "warn")
        self.assertEqual(gate.check_silence(ctx).status, "warn")

    @needs_ffmpeg
    def test_a_vertical_short_with_sound_passes_structure(self):
        video = make_video(os.path.join(self.tmp.name, "good.mp4"), seconds=12)
        ctx = gate.GateContext(video_path=video, video_seconds=12.0)
        result = gate.check_structure(ctx)
        self.assertEqual(result.status, "pass", result.message)

    @needs_ffmpeg
    def test_a_landscape_video_fails_structure(self):
        video = make_video(
            os.path.join(self.tmp.name, "wide.mp4"), seconds=12, width=640, height=360
        )
        ctx = gate.GateContext(video_path=video, video_seconds=12.0)
        result = gate.check_structure(ctx)
        self.assertEqual(result.status, "fail", result.message)

    @needs_ffmpeg
    def test_a_black_video_fails_the_filters(self):
        video = make_video(os.path.join(self.tmp.name, "black.mp4"), color="black", seconds=6)
        ctx = gate.GateContext(video_path=video, video_seconds=6.0)
        result = gate.check_filters(ctx)
        self.assertEqual(result.status, "fail")
        self.assertEqual(result.code, "video.black")
        self.assertEqual(result.fix, "remux")

    @needs_ffmpeg
    def test_a_clean_video_passes_the_filters(self):
        # A solid colour is frozen by definition, so the clean video is a
        # moving test pattern instead.
        video = make_video(
            os.path.join(self.tmp.name, "clean.mp4"), seconds=6,
            video_source="testsrc=s=1080x1920:d=6",
        )
        ctx = gate.GateContext(video_path=video, video_seconds=6.0)
        result = gate.check_filters(ctx)
        self.assertEqual(result.status, "pass", result.message)

    @needs_ffmpeg
    def test_total_silence_fails(self):
        video = make_video(
            os.path.join(self.tmp.name, "silent.mp4"), seconds=6, audio="silent"
        )
        ctx = gate.GateContext(video_path=video, video_seconds=6.0)
        result = gate.check_silence(ctx)
        self.assertEqual(result.status, "fail")
        self.assertEqual(result.code, "audio.silence")
        self.assertEqual(result.fix, "remux")

    @needs_ffmpeg
    def test_a_voiced_video_passes_silence(self):
        video = make_video(os.path.join(self.tmp.name, "voiced.mp4"), seconds=6)
        ctx = gate.GateContext(video_path=video, video_seconds=6.0)
        self.assertEqual(gate.check_silence(ctx).status, "pass")


class RunnerTests(unittest.TestCase):
    def test_a_missing_render_passes_with_warnings_only(self):
        ctx = gate.GateContext(video_path="/nonexistent.mp4")
        result = gate.run_gate(ctx, log=lambda *a: None)
        self.assertTrue(result.passed)
        self.assertEqual(len(result.checks), 6)
        self.assertFalse(any(check.status == "fail" for check in result.checks))

    def test_a_check_that_raises_becomes_a_warning(self):
        ctx = gate.GateContext(video_path="/nonexistent.mp4")
        with mock.patch.object(
            gate, "check_structure", side_effect=RuntimeError("boom")
        ):
            result = gate.run_gate(ctx, log=lambda *a: None)
        failed = [check for check in result.checks if check.status == "fail"]
        self.assertEqual(failed, [])
        warned = [check for check in result.checks if check.name == "structure"]
        self.assertEqual(warned[0].status, "warn")


if __name__ == "__main__":
    unittest.main()
