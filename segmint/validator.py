import os
import subprocess
import json
import re
import tempfile
from statistics import median
from bisect import bisect_left
from array import array
from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING
from urllib.parse import unquote
from colorama import Fore

from .utils import ProcessingError, compact_fields, print_colored, run_command


VTT_TIMING = re.compile(
    r"(?P<prefix>[ \t]*)(?P<start>(?:\d{2,}:)?\d{2}:\d{2}\.\d{3})"
    r"[ \t]+-->[ \t]+(?P<end>(?:\d{2,}:)?\d{2}:\d{2}\.\d{3})"
    r"(?P<settings>(?:[ \t]+[^\r\n]*)?)(?P<ending>\r?\n)?$")


def probe_source(path):
    result = run_command(["ffprobe", "-v", "error", "-print_format", "json",
                          "-show_streams", "-show_format", path])
    if result.returncode or result.stderr.strip():
        raise ProcessingError("Source probing failed.")
    return json.loads(result.stdout)


def summarize_packets(samples, time_base):
    samples.sort(key=lambda sample: sample[0])
    starts = [sample[0] for sample in samples]
    steps = [right - left for left, right in zip(starts, starts[1:]) if right > left]
    durations = [sample[1] for sample in samples if sample[1] > 0]
    cadence = median(durations or steps) if durations or steps else time_base
    intervals = []
    for index, (pts, duration, flags) in enumerate(samples):
        if duration <= 0:
            duration = starts[index + 1] - pts if index + 1 < len(starts) else cadence
        intervals.append((pts, pts + duration))
    start = intervals[0][0]
    end = start
    covered = Decimal(0)
    gaps = []
    for left, right in intervals:
        if left > end:
            gaps.append((end - start, left - start))
        covered += max(Decimal(0), right - max(left, end))
        end = max(end, right)
    return {"start": start, "end": end, "count": len(samples),
            "covered": covered, "gaps": gaps, "cadence": cadence,
            "min_step": min(steps) if steps else cadence,
            "max_duration": max(durations) if durations else cadence,
            "time_base": time_base, "duplicates": len(starts) != len(set(starts)),
            "last_pts": starts[-1], "keyframes": [pts for pts, _, flags in samples if "K" in flags]}


def probe_timeline(path, selector=None, wanted_indexes=None):
    args = ["ffprobe", "-v", "error"]
    if selector:
        args += ["-select_streams", selector]
    args += ["-show_packets", "-show_streams", "-show_entries",
             "packet=stream_index,pts,pts_time,dts,dts_time,duration,duration_time,flags:"
             "stream=index,time_base:stream_tags=:stream_disposition=",
             "-of", "compact=p=0", path]
    packets = {}
    time_bases = {}
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as diagnostics:
        try:
            proc = subprocess.Popen(args, shell=False, stdout=subprocess.PIPE,
                                    stderr=diagnostics, text=True, encoding="utf-8",
                                    errors="replace")
        except OSError as exc:
            raise ProcessingError(f"Cannot run ffprobe: {exc}") from exc
        try:
            for line in proc.stdout:
                fields = compact_fields(line.strip())
                if "time_base" in fields and "index" in fields:
                    numerator, denominator = fields["time_base"].split("/")
                    time_base = Decimal(numerator) / Decimal(denominator)
                    if not time_base.is_finite() or time_base <= 0:
                        raise ProcessingError(f"Invalid time base in {path}.")
                    time_bases[int(fields["index"])] = time_base
                if "stream_index" not in fields:
                    continue
                index = int(fields["stream_index"])
                if wanted_indexes is not None and index not in wanted_indexes:
                    continue
                if fields.get("pts", "N/A") == "N/A":
                    raise ProcessingError(f"Missing packet timestamps in {path}.")
                pts = int(fields["pts"])
                duration = fields.get("duration", "0")
                duration = int(duration) if duration != "N/A" else 0
                dts = fields.get("dts", "N/A")
                dts = int(dts) if dts != "N/A" else None
                if duration < 0 or "C" in fields.get("flags", ""):
                    raise ProcessingError(f"Invalid/corrupt packet in {path}.")
                if index not in packets:
                    packets[index] = {"pts": array("q"), "durations": array("q"), "keys": bytearray(),
                                      "last_dts": None, "dts_reversed": False}
                info = packets[index]
                if dts is not None and info["last_dts"] is not None and dts <= info["last_dts"]:
                    info["dts_reversed"] = True
                if dts is not None:
                    info["last_dts"] = dts
                info["pts"].append(pts)
                info["durations"].append(duration)
                info["keys"].append("K" in fields.get("flags", ""))
            returncode = proc.wait()
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        diagnostics.seek(0)
        errors = diagnostics.read().strip()
    if errors:
        print_colored(errors, Fore.LIGHTRED_EX)
    if returncode or errors:
        raise ProcessingError(f"Packet analysis failed: {path}")
    timelines = {}
    for index, info in packets.items():
        if index not in time_bases:
            raise ProcessingError(f"Missing time base for stream {index}: {path}")
        time_base = time_bases[index]
        samples = [(pts * time_base, duration * time_base, "K" if key else "")
                   for pts, duration, key in zip(info["pts"], info["durations"], info["keys"])]
        timelines[index] = summarize_packets(samples, time_base)
        timelines[index]["dts_reversed"] = info["dts_reversed"]
    return timelines


def file_signature(path):
    stat = os.stat(path)
    return (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino)


def output_snapshot(folder):
    return {os.path.abspath(entry.path): file_signature(entry.path)
            for entry in os.scandir(folder) if entry.is_file()}


def require_current_file(path, before):
    signature = file_signature(path)
    if signature[0] == 0 or before.get(os.path.abspath(path)) == signature:
        raise ProcessingError(f"Missing, empty or stale output: {path}")


def validate_packet_coverage(actual, expected, source_origin):
    if not actual or not expected:
        raise ProcessingError("No media packets available for coverage validation.")
    tolerance = 2 * (max(actual["cadence"], expected["cadence"])
                     + actual["time_base"] + expected["time_base"])
    actual_duration = actual["end"] - actual["start"]
    expected_duration = expected["end"] - expected["start"]
    if abs(actual_duration - expected_duration) > tolerance:
        raise ProcessingError(f"Duration mismatch: expected {expected_duration}s, got {actual_duration}s "
                              f"(frame/time-base tolerance {tolerance}s).")
    if expected["covered"] - actual["covered"] > tolerance:
        raise ProcessingError("Substantial packet coverage loss inside the presentation.")
    if actual["duplicates"] or actual["dts_reversed"]:
        raise ProcessingError("Duplicate PTS or non-increasing DTS in the output.")
    for left, right in actual["gaps"]:
        if right - left > tolerance and not any(
                left >= old_left - tolerance and right <= old_right + tolerance
                for old_left, old_right in expected["gaps"]):
            raise ProcessingError(f"New packet timeline gap: {left}s to {right}s.")
    offset = actual["start"] - (expected["start"] - source_origin)
    return offset, tolerance


def validate_rendition_alignment(current, reference):
    if reference is not None:
        tolerance = max(current["tolerance"], reference["tolerance"])
        if abs(current["offset"] - reference["offset"]) > tolerance:
            raise ProcessingError("Video renditions have inconsistent presentation offsets.")


def validate_decode_samples(path, media_type, durations, timeline, segments):
    selector = "v:0" if media_type == "video" else "a:0"
    starts = []
    position = timeline["start"]
    for duration in durations:
        starts.append(position)
        position += duration
    tail_start = (timeline["keyframes"][-1] if media_type == "video" and timeline["keyframes"]
                  else max(timeline["start"], timeline["last_pts"] - 8 * timeline["cadence"]))
    decoded = []
    with tempfile.TemporaryDirectory(prefix="segmint-validation-") as temp_dir:
        manifest = os.path.join(temp_dir, "fragments.txt")
        for offset in range(0, len(segments), 128):
            batch = segments[offset:offset + 128]
            init_path = batch[0][0]
            if any(init != init_path for init, _ in batch):
                raise ProcessingError(f"Changing initialization sections are not supported by this validator: {path}")
            with open(manifest, "w", encoding="utf-8") as listing:
                for resource in [init_path] + [segment for _, segment in batch]:
                    resource = "file:" + os.path.abspath(resource)
                    if "\n" in resource or "\r" in resource:
                        raise ProcessingError("A validation resource path contains a line break.")
                    listing.write("'" + resource.replace("'", "'\\''") + "'\n")
            intervals = [f"{start:f}%+#8" for start in starts[offset:offset + len(batch)]]
            if offset + len(batch) == len(segments):
                intervals.append(f"{tail_start:f}%{timeline['end'] + timeline['time_base']:f}")
            result = run_command(["ffprobe", "-v", "error", "-protocol_whitelist", "file,concatf",
                                  "-select_streams", selector, "-read_intervals", ",".join(intervals),
                                  "-show_frames", "-show_entries",
                                  "frame=best_effort_timestamp_time:frame_side_data=",
                                  "-of", "compact=p=0", "concatf:" + manifest])
            if result.returncode or result.stderr.strip():
                raise ProcessingError(f"Sample decoding failed: {path}")
            for line in result.stdout.splitlines():
                fields = compact_fields(line)
                value = fields.get("best_effort_timestamp_time")
                if value and value != "N/A":
                    pts = Decimal(value)
                    if not pts.is_finite():
                        raise ProcessingError(f"Invalid decoded sample timestamp: {path}")
                    decoded.append(pts)
    decoded.sort()
    rounding = timeline["time_base"] + Decimal("0.000001")
    if not decoded or not any(abs(pts - timeline["start"]) <= rounding for pts in decoded):
        raise ProcessingError(f"The beginning of the presentation could not be decoded: {path}")
    if not any(abs(pts - timeline["last_pts"]) <= rounding for pts in decoded):
        raise ProcessingError(f"The end of the presentation could not be decoded: {path}")
    for start, duration in zip(starts, durations):
        sample_index = bisect_left(decoded, start - rounding)
        if sample_index == len(decoded) or decoded[sample_index] >= start + duration + rounding:
            raise ProcessingError(f"No decoded sample for the segment at {start}s: {path}")


def validate_coverage(actual, expected, source_origin, tolerance):
    if not actual or not expected:
        raise ProcessingError("No media samples available for coverage validation.")
    for edge in ("start", "end"):
        wanted = expected[edge] - source_origin
        if abs(actual[edge] - wanted) > tolerance:
            raise ProcessingError(
                f"Time coverage mismatch ({edge}): expected {wanted}s, got {actual[edge]}s "
                f"(tolerance {tolerance}s). Timestamps have not been changed.")


def validate_hls_files(path, before):
    require_current_file(path, before)
    with open(path, encoding="utf-8") as playlist:
        lines = [line.strip() for line in playlist if line.strip()]
    if not lines or lines[0] != "#EXTM3U" or lines[-1] != "#EXT-X-ENDLIST":
        raise ProcessingError(f"Incomplete .hls playlist: {path}")
    durations = []
    pending = None
    target = None
    init_seen = False
    init_path = None
    segments = []
    folder = os.path.dirname(path)
    for line in lines[1:]:
        if line.startswith("#EXT-X-MAP:"):
            match = re.search(r'(?:^|,)URI="([^"]+)"', line.split(":", 1)[1])
            if not match:
                raise ProcessingError(f"Invalid init reference: {path}")
            init_path = os.path.join(folder, unquote(match.group(1)))
            require_current_file(init_path, before)
            init_seen = True
        elif line.startswith("#EXT-X-TARGETDURATION:"):
            target = Decimal(line.split(":", 1)[1])
        elif line.startswith("#EXTINF:"):
            if pending is not None:
                raise ProcessingError(f"Missing segment URI: {path}")
            pending = Decimal(line.split(":", 1)[1].split(",", 1)[0])
            if not pending.is_finite() or pending <= 0:
                raise ProcessingError(f"Invalid segment duration: {path}")
        elif not line.startswith("#"):
            if pending is None or not init_seen:
                raise ProcessingError(f"Missing duration/init: {path}")
            segment_path = os.path.join(folder, unquote(line))
            require_current_file(segment_path, before)
            segments.append((init_path, segment_path))
            durations.append(pending)
            pending = None
    if not durations or pending is not None or target is None or not target.is_finite() or target <= 0:
        raise ProcessingError(f"Invalid .hls playlist: {path}")
    if any(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP) > target for d in durations):
        raise ProcessingError(f"Segment exceeds target duration: {path}")
    return durations, segments, target


def measure_playlist_bitrates(durations, segments, target):
    segment_bits = [Decimal(os.path.getsize(segment_path) * 8) for _, segment_path in segments]
    total_bits = sum(segment_bits, Decimal(0))
    total_duration = sum(durations, Decimal(0))
    if total_duration <= 0 or total_bits <= 0:
        raise ProcessingError("Cannot compute playlist bitrates from empty segments.")

    avg_rate = total_bits / total_duration
    min_window = target * Decimal("0.5")
    max_window = target * Decimal("1.5")
    peak_rate = Decimal(0)
    count = len(durations)

    for start_idx in range(count):
        window_duration = Decimal(0)
        window_bits = Decimal(0)
        for end_idx in range(start_idx, count):
            window_duration += durations[end_idx]
            window_bits += segment_bits[end_idx]
            if window_duration > max_window:
                break
            if window_duration >= min_window:
                rate = window_bits / window_duration
                if rate > peak_rate:
                    peak_rate = rate

    if peak_rate <= 0:
        peak_rate = avg_rate
    peak_rate = max(peak_rate, avg_rate)

    avg_bitrate = max(1, int(avg_rate.to_integral_value(rounding=ROUND_HALF_UP)))
    peak_bitrate = max(avg_bitrate, int(peak_rate.to_integral_value(rounding=ROUND_CEILING)))
    return peak_bitrate, avg_bitrate


def validate_hls(path, before, expected, source_origin, media_type):
    durations, segments, target = validate_hls_files(path, before)
    timelines = probe_timeline(path, "v:0" if media_type == "video" else "a:0")
    if len(timelines) != 1:
        raise ProcessingError(f"Expected exactly one {media_type} stream: {path}")
    actual = next(iter(timelines.values()))
    offset, tolerance = validate_packet_coverage(actual, expected, source_origin)
    duration = sum(durations, Decimal(0))
    if abs(duration - (actual["end"] - actual["start"])) > tolerance:
        raise ProcessingError(f"Playlist duration does not match packet timeline: {path}")
    validate_decode_samples(path, media_type, durations, actual, segments)
    peak_bitrate, avg_bitrate = measure_playlist_bitrates(durations, segments, target)
    validation_name = os.path.basename(os.path.dirname(path))
    print_colored(
        f"Validated {validation_name}: offset {offset:+.3f}s, duration {duration:.3f}s, "
        f"avg {avg_bitrate // 1000} kbps, peak {peak_bitrate // 1000} kbps.",
        Fore.LIGHTMAGENTA_EX
    )
    step = actual["min_step"]
    frame_rate = f"{Decimal(1) / step:.3f}" if step and media_type == "video" else None
    return {
        "duration": duration,
        "frame_rate": frame_rate,
        "offset": offset,
        "tolerance": tolerance,
        "peak_bitrate": peak_bitrate,
        "avg_bitrate": avg_bitrate,
    }


def vtt_seconds(timestamp):
    parts = timestamp.split(":")
    hours, minutes, seconds = parts if len(parts) == 3 else ("0", *parts)
    if int(minutes) >= 60 or Decimal(seconds) >= 60:
        raise ProcessingError(f"Invalid WebVTT timestamp: {timestamp}")
    return Decimal(hours) * 3600 + Decimal(minutes) * 60 + Decimal(seconds)


def validate_vtt(path, expected, source_origin, presentation_duration, allow_empty_cues=False):
    with open(path, encoding="utf-8-sig") as source:
        content = source.read()
    blocks = re.split(r"\r?\n(?:[ \t]*\r?\n)+", content.strip())
    if not blocks or not blocks[0] or not re.fullmatch(r"WEBVTT(?:[ \t].*)?", blocks[0].splitlines()[0]):
        raise ProcessingError(f"Invalid WebVTT header: {path}")
    raw_cues = []
    visible_cues = []
    for block in blocks[1:]:
        lines = block.splitlines()
        if not lines:
            continue
        if re.match(r"NOTE(?:[ \t]|$)", lines[0]) or lines[0] in ("STYLE", "REGION"):
            continue
        timing_index = 0 if VTT_TIMING.fullmatch(lines[0]) else 1
        match = VTT_TIMING.fullmatch(lines[timing_index]) if len(lines) > timing_index else None
        if not match:
            raise ProcessingError(f"Malformed WebVTT cue: {path}")
        payload_lines = lines[timing_index + 1:]
        has_text = any(line.strip() for line in payload_lines)
        start, end = vtt_seconds(match["start"]), vtt_seconds(match["end"])
        if end < start:
            raise ProcessingError(f"Invalid WebVTT cue interval: {path}")
        if end > presentation_duration + Decimal("0.010"):
            raise ProcessingError(f"WebVTT cue exceeds presentation duration: {path}")
        if not allow_empty_cues:
            if not has_text:
                raise ProcessingError(f"Empty WebVTT cue payload: {path}")
            if end <= start or (visible_cues and start < visible_cues[-1][0]):
                raise ProcessingError(f"Invalid WebVTT cue interval: {path}")
        raw_cues.append((start, end))
        if has_text and end > start:
            visible_cues.append((start, end))
    checked_cues = raw_cues if allow_empty_cues else visible_cues
    if expected:
        actual = (
            {"start": min(s for s, _ in checked_cues), "end": max(e for _, e in checked_cues)}
            if checked_cues else None
        )
        validate_coverage(actual, expected, source_origin, Decimal("0.010"))
    elif checked_cues:
        raise ProcessingError(f"Unexpected WebVTT cues: {path}")
    visible_expected = (
        {
            "start": min(s for s, _ in visible_cues) + source_origin,
            "end": max(e for _, e in visible_cues) + source_origin,
        }
        if visible_cues else None
    )
    return visible_expected
