"""Read the sample tables of each track in a moov atom and work out which chunks are damaged."""

import os
import struct


def find_box_in(data, target, base):
    """Find absolute offset and size of a box, recursing into containers."""
    pos = 0
    while pos < len(data) - 8:
        sz = struct.unpack(">I", data[pos : pos + 4])[0]
        bt = data[pos + 4 : pos + 8]
        if sz < 8 or pos + sz > len(data):
            break
        if bt == target:
            return (base + pos, sz)
        if bt in (b"mdia", b"minf", b"stbl", b"edts", b"udta", b"dinf"):
            found = find_box_in(data[pos + 8 : pos + sz], target, base + pos + 8)
            if found:
                return found
        pos += sz
    return None


def find_traks(data, base):
    """Find all trak boxes in moov. Returns list of (abs_offset, size)."""
    traks = []
    pos = 0
    while pos < len(data) - 8:
        sz = struct.unpack(">I", data[pos : pos + 4])[0]
        bt = data[pos + 4 : pos + 8]
        if sz < 8 or pos + sz > len(data):
            break
        if bt == b"trak":
            traks.append((base + pos, sz))
        pos += sz
    return traks


def analyze_trak(result, trak_off, trak_sz, zero_end, filepath=None):
    """Analyze a trak, determine which chunks are damaged.

    Returns a dict with analysis results, or None if nothing to do.
    """
    trak_data = result[trak_off + 8 : trak_off + trak_sz]
    trak_base = trak_off + 8

    stco_loc = find_box_in(trak_data, b"stco", trak_base)
    if not stco_loc:
        return None
    stco_off, _ = stco_loc

    chunk_count = struct.unpack(">I", result[stco_off + 12 : stco_off + 16])[0]
    if chunk_count == 0:
        return None
    chunk_offsets = [
        struct.unpack(">I", result[stco_off + 16 + i * 4 : stco_off + 20 + i * 4])[0]
        for i in range(chunk_count)
    ]

    # Probe every chunk — build a good/bad bitmap
    good_mask = [True] * chunk_count
    if filepath and os.path.exists(filepath):
        with open(filepath, "rb") as fh:
            for i, off in enumerate(chunk_offsets):
                fh.seek(off)
                probe = fh.read(8)
                if len(probe) < 8 or all(b == 0 for b in probe):
                    good_mask[i] = False
    else:
        for i, off in enumerate(chunk_offsets):
            if off < zero_end:
                good_mask[i] = False

    # --- Parse stsc to build per-chunk sample counts ---
    stsc_loc = find_box_in(trak_data, b"stsc", trak_base)
    if not stsc_loc:
        return None
    stsc_off, _ = stsc_loc
    stsc_count = struct.unpack(">I", result[stsc_off + 12 : stsc_off + 16])[0]
    stsc_entries = []
    for i in range(stsc_count):
        base = stsc_off + 16 + i * 12
        fc = struct.unpack(">I", result[base : base + 4])[0]
        spc = struct.unpack(">I", result[base + 4 : base + 8])[0]
        sdi = struct.unpack(">I", result[base + 8 : base + 12])[0]
        stsc_entries.append((fc, spc, sdi))

    # Build per-chunk sample count array
    samples_per_chunk = [0] * chunk_count
    spc_idx = 0
    for c in range(chunk_count):
        chunk_1idx = c + 1
        while spc_idx + 1 < len(stsc_entries) and stsc_entries[spc_idx + 1][0] <= chunk_1idx:
            spc_idx += 1
        samples_per_chunk[c] = stsc_entries[spc_idx][1]

    # Build sample index ranges per chunk
    sample_starts = []
    s = 0
    for c in range(chunk_count):
        sample_starts.append(s)
        s += samples_per_chunk[c]
    total_samples = s

    # Refine good_mask with sample-level probing
    if filepath and os.path.exists(filepath):
        stsz_loc = find_box_in(trak_data, b"stsz", trak_base)
        if stsz_loc:
            stsz_off_tmp, _ = stsz_loc
            uniform_tmp = struct.unpack(">I", result[stsz_off_tmp + 12 : stsz_off_tmp + 16])[0]
            sc_tmp = struct.unpack(">I", result[stsz_off_tmp + 16 : stsz_off_tmp + 20])[0]
            if uniform_tmp == 0:
                ssizes = [
                    struct.unpack(
                        ">I", result[stsz_off_tmp + 20 + i * 4 : stsz_off_tmp + 24 + i * 4]
                    )[0]
                    for i in range(sc_tmp)
                ]
            else:
                ssizes = [uniform_tmp] * sc_tmp

            with open(filepath, "rb") as fh:
                for c in range(chunk_count):
                    if not good_mask[c]:
                        continue
                    off = chunk_offsets[c]
                    for j in range(samples_per_chunk[c]):
                        sidx = sample_starts[c] + j
                        if sidx >= len(ssizes):
                            break
                        fh.seek(off)
                        probe = fh.read(4)
                        if len(probe) < 4 or all(b == 0 for b in probe):
                            good_mask[c] = False
                            break
                        off += ssizes[sidx]

    # Keyframe-aware filtering for video tracks
    stss_loc = find_box_in(trak_data, b"stss", trak_base)
    if stss_loc:
        stss_off_tmp, _ = stss_loc
        kf_count_tmp = struct.unpack(">I", result[stss_off_tmp + 12 : stss_off_tmp + 16])[0]
        keyframe_set = set()
        for i in range(kf_count_tmp):
            kf = struct.unpack(">I", result[stss_off_tmp + 16 + i * 4 : stss_off_tmp + 20 + i * 4])[
                0
            ]
            keyframe_set.add(kf)  # 1-indexed

        need_keyframe = True
        for c in range(chunk_count):
            if not good_mask[c]:
                need_keyframe = True
                continue
            if need_keyframe:
                has_kf = False
                for j in range(samples_per_chunk[c]):
                    if (sample_starts[c] + j + 1) in keyframe_set:
                        has_kf = True
                        break
                if not has_kf:
                    good_mask[c] = False
                else:
                    need_keyframe = False

    # --- Get stts to calculate trim time ---
    stts_loc = find_box_in(trak_data, b"stts", trak_base)
    stts_per_sample = []
    if stts_loc:
        stts_off_tmp, _ = stts_loc
        stts_count_tmp = struct.unpack(">I", result[stts_off_tmp + 12 : stts_off_tmp + 16])[0]
        for i in range(stts_count_tmp):
            b = stts_off_tmp + 16 + i * 8
            cnt = struct.unpack(">I", result[b : b + 4])[0]
            val = struct.unpack(">I", result[b + 4 : b + 8])[0]
            stts_per_sample.extend([val] * cnt)

    # --- Get timescale from mdhd ---
    mdhd_loc = find_box_in(trak_data, b"mdhd", trak_base)
    timescale = 600  # fallback
    if mdhd_loc:
        mdhd_off, _ = mdhd_loc
        version = result[mdhd_off + 8]
        if version == 0:
            timescale = struct.unpack(">I", result[mdhd_off + 20 : mdhd_off + 24])[0]
        else:
            timescale = struct.unpack(">I", result[mdhd_off + 28 : mdhd_off + 32])[0]

    # Calculate the original time of trimmed leading samples
    # (time from track start to the first surviving sample)
    first_good = next((i for i in range(chunk_count) if good_mask[i]), chunk_count)
    trimmed_leading_samples = 0
    if first_good < chunk_count:
        trimmed_leading_samples = sample_starts[first_good]
    trim_time_ticks = sum(stts_per_sample[:trimmed_leading_samples])
    trim_time_seconds = trim_time_ticks / timescale if timescale else 0

    return {
        "trak_off": trak_off,
        "trak_sz": trak_sz,
        "trak_base": trak_base,
        "trak_data": trak_data,
        "stco_off": stco_off,
        "stsc_off": stsc_off,
        "chunk_count": chunk_count,
        "chunk_offsets": chunk_offsets,
        "good_mask": good_mask,
        "stsc_entries": stsc_entries,
        "samples_per_chunk": samples_per_chunk,
        "sample_starts": sample_starts,
        "total_samples": total_samples,
        "stts_per_sample": stts_per_sample,
        "timescale": timescale,
        "trim_time_ticks": trim_time_ticks,
        "trim_time_seconds": trim_time_seconds,
    }
