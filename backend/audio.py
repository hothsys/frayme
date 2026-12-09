"""Audio recovery for moov-less files: pull AAC chunks out of the gaps
between video frames and mux them back with the donor's audio settings.

The scanner records every stretch of non-NAL data it steps over. In muxed
files those spans are the audio samples interleaved between video frames.
Each span is wrapped as one ADTS packet; ffmpeg's AAC decoder splits the
frames inside a packet, so a span holding two frames still yields both.
Spans that decode to nothing (foreign data in carved files, or audio the
damage destroyed) contribute silence instead, placed by video slot, so the
audio stays in sync with the pictures.

Only AAC-LC (1024 samples per frame) is supported. Anything the donor
doesn't describe, or that fails to decode, leaves the file video-only,
exactly as before.
"""

import contextlib
import os
import subprocess
import tempfile

from .decode import _decode_stats
from .h264 import _display_ranks
from .paths import _option_safe_path
from .tools import _ffmpeg_path, _ffprobe_path, has_ffmpeg, has_ffprobe

SAMPLES_PER_FRAME = 1024  # AAC-LC

# Largest ADTS packet ffmpeg's demuxer accepts. The frame_length field
# is 13 bits (max 8191 including the 7-byte header), so a bigger payload
# overflows it and the demuxer loses sync on the whole file. A span
# bigger than this (the leading zeros of a zeroed file, foreign data in
# a carved file, or a long trailing stretch of audio) is truncated to
# this size: the frames before the cut still decode, and at most one
# frame is lost at the cut.
MAX_ADTS_PACKET = 8184

_SAMPLE_RATE_INDEX = {
    96000: 0,
    88200: 1,
    64000: 2,
    48000: 3,
    44100: 4,
    32000: 5,
    24000: 6,
    22050: 7,
    16000: 8,
    12000: 9,
    11025: 10,
    8000: 11,
    7350: 12,
}


def _adts_header(frame_len, sample_rate, channels):
    """7-byte ADTS header for one AAC-LC frame; frame_len includes the
    header. Returns None when the rate or channel count has no ADTS form,
    or the length doesn't fit the 13-bit frame_length field."""
    idx = _SAMPLE_RATE_INDEX.get(sample_rate)
    if idx is None or channels not in (1, 2) or frame_len > 8191:
        return None
    h = bytearray(7)
    h[0] = 0xFF
    h[1] = 0xF1  # sync, MPEG-4, layer 0, protection absent
    h[2] = (1 << 6) | (idx << 2) | ((channels >> 2) & 0x01)
    h[3] = ((channels & 0x03) << 6) | ((frame_len >> 11) & 0x03)
    h[4] = (frame_len >> 3) & 0xFF
    h[5] = ((frame_len & 0x07) << 5) | 0x1F
    h[6] = 0xFC  # one raw data block
    return bytes(h)


_silence_cache = {}


def _aac_bitrate(params):
    """AAC bitrate in kbps for the donor's frame size and sample rate,
    clamped to 16..320. One helper so the silence packet and the mux
    can't drift apart."""
    return max(
        16, min(320, int(params["avg_frame_size"] * params["sample_rate"] * 8 / 1024 / 1000))
    )


def _silence_packet(params):
    """One raw AAC frame holding 1024 silent samples at the donor's rate
    and channels, encoded once with ffmpeg and reused. The caller wraps it
    in an ADTS header like any other span. None when ffmpeg can't make one
    (padding is then skipped, not faked)."""
    key = (params["sample_rate"], params["channels"])
    if key in _silence_cache:
        return _silence_cache[key]
    packet = None
    if has_ffmpeg():
        rate = params["sample_rate"]
        layout = "mono" if params["channels"] == 1 else "stereo"
        bitrate = _aac_bitrate(params)
        try:
            with tempfile.NamedTemporaryFile(suffix=".adts", delete=False) as tmp:
                tmp_path = tmp.name
            try:
                r = subprocess.run(
                    [
                        _ffmpeg_path,
                        "-y",
                        "-v",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"anullsrc=r={rate}:cl={layout}",
                        "-t",
                        "1",
                        "-c:a",
                        "aac",
                        "-b:a",
                        f"{bitrate}k",
                        "-f",
                        "adts",
                        tmp_path,
                    ],
                    capture_output=True,
                    timeout=60,
                )
                if r.returncode == 0:
                    with open(tmp_path, "rb") as f:
                        data = f.read(4096)
                    if len(data) >= 7:
                        flen = ((data[3] & 0x03) << 11) | (data[4] << 3) | (data[5] >> 5)
                        if 7 < flen <= len(data):
                            packet = data[7:flen]
            finally:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_path)
        except Exception:
            packet = None
    _silence_cache[key] = packet
    return packet


def _samples_per_packet(adts_path, packet_offsets):
    """Decoded audio samples per ADTS packet, via ffprobe frame entries.

    packet_offsets are the byte offsets of each packet's header in the
    file; frames report the pkt_pos of the packet they came from, so a
    packet holding two frames counts both. Returns a list aligned with
    packet_offsets, or None when ffprobe can't read the file at all.
    """
    if not has_ffprobe():
        return None
    try:
        r = subprocess.run(
            [
                _ffprobe_path,
                "-v",
                "error",
                "-f",
                "aac",
                "-show_entries",
                "frame=pkt_pos,nb_samples",
                "-of",
                "csv=p=0",
                adts_path,
            ],
            capture_output=True,
            timeout=120,
        )
    except Exception:
        return None
    counts = [0] * len(packet_offsets)
    index_by_pos = {off: i for i, off in enumerate(packet_offsets)}
    any_frame = False
    for line in r.stdout.decode(errors="replace").splitlines():
        parts = line.strip().split(",")
        if len(parts) != 2:
            continue
        try:
            pos, samples = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        idx = index_by_pos.get(pos)
        if idx is None:
            continue
        counts[idx] += samples
        any_frame = True
    return counts if any_frame else None


def _build_audio_track(filepath, spans, picture_entries, pictures, fps, params, out_path):
    """Assemble the audio ADTS track for a raw NAL extraction.

    filepath: damaged file the spans were scanned from. spans: (offset,
    length, preceding_index) from _scan_mdat_for_nals. picture_entries:
    nal_entries index of each written picture, in decode order, aligned
    with pictures. fps: the framerate the video is muxed at (float or
    "num/den" string). params: donor audio params from
    _extract_audio_params. out_path: where to write the WAV file.

    Returns dict with frames (real audio frames), silence (silence frames
    inserted) and samples, or None when there is no usable audio. out_path
    is written as a WAV file (decoded from the assembled ADTS, so the
    timing is sample-exact); the caller muxes it with the video and
    deletes it afterwards.
    """
    _option_safe_path(filepath)
    _option_safe_path(out_path)
    # The input stays in its own directory after resolving links: the
    # check sits here, in the function that opens the file, so it covers
    # the read below.
    in_dir = os.path.realpath(os.path.dirname(filepath) or ".")
    filepath = os.path.realpath(filepath)
    if not filepath.startswith(in_dir.rstrip(os.sep) + os.sep):
        raise ValueError("input path escapes its directory")
    if not params or not spans or not pictures or not fps:
        return None
    try:
        fps_value = (
            float(fps)
            if "/" not in str(fps)
            else (float(str(fps).split("/")[0]) / float(str(fps).split("/")[1]))
        )
    except (ValueError, ZeroDivisionError):
        return None
    if fps_value <= 0:
        return None
    sample_rate = params["sample_rate"]
    frame_duration = SAMPLES_PER_FRAME / sample_rate

    ranks = _display_ranks(pictures) or list(range(len(pictures)))
    # Slot of each span: presentation rank of the latest written picture
    # at or before the span's preceding NAL entry, or -1 before the first
    # picture. Spans are in file order and picture_entries increases, so
    # one walk assigns them all.
    slots = {}
    pic = 0
    for span_idx, (_off, _length, preceding) in enumerate(spans):
        while pic < len(picture_entries) and picture_entries[pic] <= preceding:
            pic += 1
        slots[span_idx] = ranks[pic - 1] if pic else -1

    with open(filepath, "rb") as f:
        span_data = []
        for off, length, _ in spans:
            f.seek(off)
            span_data.append(f.read(length))

    def write_packets(path, packets):
        """packets: list of raw AAC bytes; returns their header offsets."""
        offsets = []
        with open(path, "wb") as out:
            pos = 0
            for payload in packets:
                payload = payload[:MAX_ADTS_PACKET]
                header = _adts_header(len(payload) + 7, sample_rate, params["channels"])
                if header is None:
                    return None
                offsets.append(pos)
                out.write(header)
                out.write(payload)
                pos += len(payload) + 7
        return offsets

    # Pass 1: one packet per span, probe which packets hold real frames.
    tmp_path = out_path + ".probe"
    offsets = write_packets(tmp_path, span_data)
    if offsets is None:
        return None
    try:
        samples = _samples_per_packet(tmp_path, offsets)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
    if samples is None:
        return None
    if sum(samples) == 0:
        return None  # no audio in the spans; stay video-only

    # Pass 2: rebuild in presentation order, padding silence where the
    # audio falls behind the video. Audio time is cumulative, so a span
    # holding two frames covers a later empty slot on its own.
    by_slot = {}
    for span_idx, slot in slots.items():
        by_slot.setdefault(slot, []).append(span_idx)
    silence = _silence_packet(params)
    packets = []
    audio_samples = 0
    silence_frames = 0
    audio_time = 0.0

    def append_span(span_idx):
        nonlocal audio_samples, audio_time
        packets.append(span_data[span_idx])
        audio_samples += samples[span_idx]
        audio_time += samples[span_idx] / sample_rate

    def pad_until(target):
        nonlocal audio_time, silence_frames
        if silence is None:
            return
        while audio_time + frame_duration / 2 < target:
            packets.append(None)  # placeholder: silence packet
            silence_frames += 1
            audio_time += frame_duration

    for span_idx in by_slot.get(-1, []):
        append_span(span_idx)
    for slot in range(len(pictures)):
        for span_idx in by_slot.get(slot, []):
            append_span(span_idx)
        pad_until((slot + 1) / fps_value)
    # Trailing audio belongs to the last slot; pad only if the track ends
    # short of the video.
    pad_until(len(pictures) / fps_value)

    # Write the final ADTS, swapping placeholders for the silence packet.
    final = []
    for payload in packets:
        if payload is None:
            final.append(silence)
        else:
            final.append(payload)
    try:
        if write_packets(tmp_path, final) is None:
            return None

        # Decode the ADTS to WAV. The ADTS file is only a carrier: a span
        # holding two frames is one ADTS packet, and the demuxer would time
        # that packet as a single frame, so muxing the ADTS directly packs
        # the audio into too little time. Decoding to PCM first makes the
        # timing sample-exact, which the mux then preserves.
        total_samples = audio_samples + silence_frames * SAMPLES_PER_FRAME
        r = subprocess.run(
            [
                _ffmpeg_path,
                "-y",
                "-v",
                "error",
                "-i",
                tmp_path,
                "-f",
                "wav",
                "-ac",
                str(params["channels"]),
                "-ar",
                str(sample_rate),
                out_path,
            ],
            capture_output=True,
            timeout=120,
        )
        if r.returncode != 0 or not os.path.exists(out_path):
            return None
    except Exception:
        return None
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
    return {
        "frames": audio_samples // SAMPLES_PER_FRAME,
        "silence": silence_frames,
        "samples": total_samples,
    }


def _check_audio(path, expected_seconds, timeout=120):
    """True when path's audio stream decodes cleanly and lasts at least
    80% of the expected seconds. _decode_stats can't count audio frames
    (ffmpeg's progress line has no frame= for audio-only decodes), so the
    length check uses the stream duration from ffprobe instead."""
    try:
        _option_safe_path(path)
    except ValueError:
        return False
    # Same confinement as the callers, repeated here: the check must sit
    # in the function that hands the path to ffmpeg and ffprobe.
    in_dir = os.path.realpath(os.path.dirname(path) or ".")
    path = os.path.realpath(path)
    if not path.startswith(in_dir.rstrip(os.sep) + os.sep):
        return False
    if not has_ffmpeg() or not has_ffprobe() or expected_seconds <= 0:
        return False
    try:
        problems, _frames = _decode_stats(["-i", path, "-map", "0:a"], timeout)
    except Exception:
        return False
    if problems:
        return False
    try:
        r = subprocess.run(
            [
                _ffprobe_path,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=duration",
                "-of",
                "csv=p=0",
                path,
            ],
            capture_output=True,
            timeout=30,
        )
        duration = float(r.stdout.decode().strip() or 0)
    except Exception:
        return False
    return duration >= expected_seconds * 0.8
