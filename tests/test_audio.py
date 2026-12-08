"""Audio recovery for moov-less files: donor params, gap recording, ADTS
assembly, silence padding, and the video-only fallback."""

import os
import unittest
from unittest.mock import patch

from backend.audio import (
    _adts_header,
    _build_audio_track,
    _check_audio,
    _silence_packet,
)
from backend.h264 import _scan_mdat_for_nals, _write_annex_b_stream
from backend.mp4 import _extract_audio_params, _extract_avcc_params, _extract_moov
from backend.paths import _option_safe_path
from tests.fixtures import (
    CLIPS,
    FrayTestCase,
    decode_errors,
    drop_moov,
    needs_ffmpeg,
    needs_x264,
    probe,
    top_boxes,
)


def _donor_moov():
    return _extract_moov(CLIPS.get("donor", pattern="b"))


def _donor_params():
    return _extract_audio_params(_donor_moov())


def _scan(path):
    mdat = next(b for b in top_boxes(path) if b[0] == "mdat")
    return _scan_mdat_for_nals(path, mdat[1], mdat[2], 4, return_gaps=True)


@needs_ffmpeg
@needs_x264
class DonorParams(FrayTestCase):
    def test_audio_donor_params(self):
        params = _donor_params()
        self.assertEqual(params["sample_rate"], 44100)
        self.assertEqual(params["channels"], 1)
        self.assertEqual(params["frame_count"], 174)
        self.assertGreater(params["avg_frame_size"], 100)
        self.assertLess(params["avg_frame_size"], 300)
        self.assertGreaterEqual(params["min_frame_size"], 1)
        self.assertLessEqual(params["max_frame_size"], 300)

    def test_video_only_donor_has_no_audio_params(self):
        moov = _extract_moov(CLIPS.get("noaudio", audio=False))
        self.assertIsNone(_extract_audio_params(moov))

    def test_non_aac_object_type_rejected(self):
        with patch("backend.mp4._esds_object_type", return_value=0x6B):
            self.assertIsNone(_extract_audio_params(_donor_moov()))


class ADTSHeader(unittest.TestCase):
    def test_header_round_trips_length(self):
        header = _adts_header(100, 44100, 1)
        self.assertEqual(header[:2], b"\xff\xf1")
        length = ((header[3] & 0x03) << 11) | (header[4] << 3) | (header[5] >> 5)
        self.assertEqual(length, 100)
        self.assertEqual((header[2] >> 2) & 0x0F, 4)  # 44100 Hz index
        channels = ((header[2] & 0x01) << 2) | ((header[3] >> 6) & 0x03)
        self.assertEqual(channels, 1)

    def test_unknown_rate_or_channels_returns_none(self):
        self.assertIsNone(_adts_header(100, 12345, 1))
        self.assertIsNone(_adts_header(100, 44100, 6))

    def test_length_over_13_bits_returns_none(self):
        self.assertIsNotNone(_adts_header(8191, 44100, 1))
        self.assertIsNone(_adts_header(8192, 44100, 1))


@needs_ffmpeg
@needs_x264
class GapRecording(FrayTestCase):
    def test_spans_recorded_in_scan_order(self):
        path = drop_moov(CLIPS.get("base"), self.damaged("clip.mp4"))
        entries, spans = _scan(path)
        self.assertGreater(len(spans), 100)
        offsets = [off for off, _, _ in spans]
        self.assertEqual(offsets, sorted(offsets))
        preceding = [p for _, _, p in spans]
        self.assertEqual(preceding, sorted(preceding))
        self.assertEqual(preceding[0], -1)  # before the first NAL
        self.assertEqual(preceding[-1], len(entries) - 1)  # trailing audio
        self.assertGreater(sum(length for _, length, _ in spans), 10000)

    def test_video_only_recording_has_no_spans(self):
        path = drop_moov(CLIPS.get("noaudio", audio=False), self.damaged("clip.mp4"))
        _, spans = _scan(path)
        self.assertEqual(sum(length for _, length, _ in spans), 0)


@needs_ffmpeg
@needs_x264
class AudioAssembly(FrayTestCase):
    def assemble(self, path, out_name="track.wav"):
        """Scan path, write the Annex-B stream, build the audio track."""
        entries, spans = _scan(path)
        avcc = _extract_avcc_params(_donor_moov())
        raw_path = os.path.join(self.work, "test.h264")
        pictures, pic_entries = [], []
        _write_annex_b_stream(
            path,
            entries,
            avcc["sps_list"],
            avcc["pps_list"],
            raw_path,
            pictures=pictures,
            picture_entries=pic_entries,
        )
        out_path = os.path.join(self.work, out_name)
        info = _build_audio_track(
            path, spans, pic_entries, pictures, "30", _donor_params(), out_path
        )
        return info, out_path

    def test_happy_path(self):
        path = drop_moov(CLIPS.get("base"), self.damaged("clip.mp4"))
        info, out_path = self.assemble(path)
        self.assertIsNotNone(info)
        self.assertGreaterEqual(info["frames"], 150)
        self.assertEqual(info["silence"], 0)
        self.assertEqual(decode_errors(out_path), [])
        duration = float(probe(out_path, "duration", "a:0")["duration"])
        self.assertAlmostEqual(duration, 4.0, delta=0.2)

    def test_corrupted_audio_padded_with_silence(self):
        # Corrupt one audio span's bytes only, leaving the video frames
        # around it intact: that slot's audio is gone but its picture
        # survives, so the assembly must fill the slot with silence. The
        # span has to hold two frames: losing one frame stays inside the
        # half-frame sync tolerance and needs no padding.
        path = drop_moov(CLIPS.get("base"), self.damaged("clip.mp4"))
        _, spans = _scan(path)
        middle = range(len(spans) // 3, 2 * len(spans) // 3)
        idx = max(middle, key=lambda i: spans[i][1])
        off, length, _ = spans[idx]
        import random

        junk = bytes(random.Random(7).getrandbits(8) for _ in range(length))
        with open(path, "r+b") as f:
            f.seek(off)
            f.write(junk)
        info, out_path = self.assemble(path)
        self.assertIsNotNone(info)
        self.assertGreater(info["silence"], 0)
        self.assertEqual(decode_errors(out_path), [])
        duration = float(probe(out_path, "duration", "a:0")["duration"])
        self.assertAlmostEqual(duration, 4.0, delta=0.5)

    def test_no_audio_file_builds_nothing(self):
        path = drop_moov(CLIPS.get("noaudio", audio=False), self.damaged("clip.mp4"))
        _, spans = _scan(path)
        out_path = os.path.join(self.work, "track.wav")
        info = _build_audio_track(path, spans, [], [], "30", _donor_params(), out_path)
        self.assertIsNone(info)
        self.assertFalse(os.path.exists(out_path))

    def test_silence_packet_decodes_to_silence(self):
        from backend.audio import _samples_per_packet

        packet = _silence_packet(_donor_params())
        self.assertIsNotNone(packet)
        header = _adts_header(len(packet) + 7, 44100, 1)
        adts_path = os.path.join(self.work, "silence.adts")
        with open(adts_path, "wb") as f:
            f.write(header + packet)
        self.assertEqual(_samples_per_packet(adts_path, [0]), [1024])


@needs_ffmpeg
@needs_x264
class CheckAudio(FrayTestCase):
    def test_check_audio(self):
        donor = CLIPS.get("donor", pattern="b")
        self.assertTrue(_check_audio(donor, 4.0))
        self.assertFalse(_check_audio(donor, 100.0))
        self.assertFalse(_check_audio(CLIPS.get("noaudio", audio=False), 4.0))


class PathValidation(unittest.TestCase):
    def test_option_safe_path_accepts_normal_paths(self):
        self.assertEqual(_option_safe_path("clip.mp4"), "clip.mp4")
        self.assertEqual(_option_safe_path("/tmp/clip.mp4"), "/tmp/clip.mp4")

    def test_option_safe_path_rejects_leading_dash(self):
        for bad in ("-clip.mp4", "/tmp/-clip.mp4", "-", ""):
            with self.assertRaises(ValueError, msg=bad):
                _option_safe_path(bad)

    def test_check_audio_rejects_leading_dash_path(self):
        self.assertFalse(_check_audio("-clip.mp4", 4.0))
        self.assertFalse(_check_audio("/tmp/-clip.mp4", 4.0))

    def test_build_audio_track_rejects_leading_dash_input(self):
        with self.assertRaises(ValueError):
            _build_audio_track("-clip.mp4", [], [], [], "30", None, "track.wav")
        self.assertIsNone(_build_audio_track("clip.mp4", [], [], [], "30", None, "track.wav"))


if __name__ == "__main__":
    unittest.main()
