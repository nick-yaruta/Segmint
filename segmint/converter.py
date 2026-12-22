import os
from decimal import Decimal, ROUND_CEILING
from colorama import Fore

from .hardware import detect_hdr_reason, supports_nvdec_vram
from .hls import (
    BITMAP_CODECS,
    TEXT_CODECS,
    correct_hls_version,
    get_audio_rank,
    get_lang_priority,
    get_subtitle_rank,
    get_track_identity,
    normalize_webvtt,
    write_master_playlist,
)
from .utils import (
    MODE_ENCODER_NAMES,
    ProcessingError,
    language_path_tag,
    print_colored,
    run_command,
)
from .validator import (
    output_snapshot,
    probe_source,
    probe_timeline,
    require_current_file,
    validate_hls,
    validate_rendition_alignment,
    validate_vtt,
)


STANDARD_RESOLUTIONS = (
    ('1080p', '1920:1080', 3500000),
    ('720p', '1280:720', 1750000),
    ('480p', '854:480', 700000),
    ('360p', '640:360', 350000),
)


def build_video_hls_options(rendition, omit_vbv=False):
    bitrate = rendition["bitrate"]
    rate_options = ["-b:v", str(bitrate)]
    if not omit_vbv:
        rate_options += [
            "-maxrate", str(int(bitrate * 1.1)),
            "-bufsize", str(int(bitrate * 2)),
        ]
    return rate_options + [
        "-g", "48",
        "-force_key_frames", "expr:gte(t,n_forced*2)",
        "-an", "-sn",
        "-hls_time", "2",
        "-hls_playlist_type", "vod",
        "-hls_flags", "independent_segments",
        "-hls_segment_type", "fmp4",
        "-hls_fmp4_init_filename", "init.mp4",
        "-hls_segment_filename", os.path.join(rendition["dir"], "%04d.m4s"),
        rendition["playlist"],
    ]


def build_video_command(mode, input_path, video_index, renditions, hardware=None):
    nvenc_options = [
        "-c:v", "h264_nvenc",
        "-gpu", "0",
        "-preset", "p4",
        "-rc", "vbr",
        "-multipass", "qres",
        "-spatial-aq", "1",
        "-profile:v", "high",
        "-level", "4.1",
    ]
    vt_options = (
        list(hardware.vt_options)
        if hardware is not None
        else ["-c:v", "h264_videotoolbox", "-profile:v", "high", "-level", "4.1",
              "-prio_speed", "0", "-power_efficient", "0", "-spatial_aq", "1"]
    )
    omit_vbv = False
    if mode == "nvenc_vram":
        input_options = [
            "-threads", "1",
            "-hwaccel", "cuda",
            "-hwaccel_device", "0",
            "-hwaccel_output_format", "cuda",
            "-extra_hw_frames", "6",
        ]
        pre_split = ""
        scale_filter = lambda sc: f"scale_cuda={sc}:interp_algo=lanczos:format=nv12"
        encoder_options = nvenc_options
    elif mode == "nvenc_hybrid":
        input_options = []
        pre_split = "format=nv12,hwupload_cuda=device=0"
        scale_filter = lambda sc: f"scale_cuda={sc}:interp_algo=lanczos:format=nv12"
        encoder_options = nvenc_options
    elif mode == "videotoolbox_hw":
        input_options = ["-hwaccel", "videotoolbox", "-hwaccel_output_format", "nv12"]
        pre_split = "sidedata=mode=delete"
        scale_filter = lambda sc: f"scale={sc},format=nv12"
        encoder_options = vt_options
        omit_vbv = True
    elif mode == "videotoolbox_sw":
        input_options = []
        pre_split = "sidedata=mode=delete"
        scale_filter = lambda sc: f"scale={sc},format=nv12"
        encoder_options = vt_options
        omit_vbv = True
    elif mode == "libx264":
        input_options = []
        pre_split = ""
        scale_filter = lambda sc: f"scale={sc},format=yuv420p"
        encoder_options = [
            "-c:v", "libx264",
            "-preset", "slow",
            "-profile:v", "high",
            "-level", "4.1",
            "-keyint_min", "48",
            "-sc_threshold", "0",
        ]
    else:
        raise ProcessingError(f"Unsupported video pipeline mode: {mode}")

    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"] + input_options + ["-i", input_path]

    if len(renditions) == 1:
        rendition = renditions[0]
        scaled = scale_filter(rendition["scale"])
        vf = f"{pre_split},{scaled}" if pre_split else scaled
        command += ["-map", f"0:{video_index}", "-vf", vf] + encoder_options + build_video_hls_options(rendition, omit_vbv)
        return command

    count = len(renditions)
    split_pads = "".join(f"[s{i}]" for i in range(count))
    head = (
        f"[0:{video_index}]{pre_split},split={count}{split_pads}"
        if pre_split
        else f"[0:{video_index}]split={count}{split_pads}"
    )
    branches = [f"[s{i}]{scale_filter(r['scale'])}[v{i}]" for i, r in enumerate(renditions)]
    command += ["-filter_complex", ";".join([head] + branches)]

    for i, rendition in enumerate(renditions):
        command += ["-map", f"[v{i}]"] + encoder_options + build_video_hls_options(rendition, omit_vbv)

    return command


def build_audio_output_args(job):
    return [
        "-map", f"0:{job['stream']['index']}", "-vn", "-sn",
        "-c:a", "aac", "-b:a", "192k", "-ac", "2",
        "-avoid_negative_ts", "make_zero", "-flush_packets", "1", "-fflags", "+genpts",
        "-hls_time", "2", "-hls_playlist_type", "vod", "-hls_flags", "split_by_time",
        "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
        "-hls_segment_filename", os.path.join(job["folder"], "%04d.m4s"), job["playlist_path"],
    ]


def build_subtitle_output_args(job):
    return [
        "-map", f"0:{job['stream']['index']}", "-vn", "-an",
        "-c:s", "webvtt", "-f", "webvtt", job["temp_vtt_path"],
    ]


def restore_folder_snapshot(folder, initial_snapshot):
    if not os.path.isdir(folder):
        return
    for entry in os.scandir(folder):
        if not entry.is_file():
            continue
        abs_path = os.path.abspath(entry.path)
        if abs_path not in initial_snapshot:
            try:
                os.remove(abs_path)
            except OSError:
                pass


def select_video_modes(video_stream, hardware):
    encoder = hardware.encoder
    if encoder == "libx264":
        return [("libx264", MODE_ENCODER_NAMES["libx264"])]

    if not hardware.probe():
        if hardware.forced:
            raise ProcessingError(f"Requested encoder {encoder} is unavailable.")
        print_colored(
            f"{encoder} unavailable. Falling back to libx264...",
            Fore.LIGHTYELLOW_EX
        )
        return [("libx264", MODE_ENCODER_NAMES["libx264"])]

    modes = []
    if encoder == "h264_nvenc":
        if supports_nvdec_vram(video_stream):
            modes.append(("nvenc_vram", MODE_ENCODER_NAMES["nvenc_vram"]))
            modes.append(("nvenc_hybrid", MODE_ENCODER_NAMES["nvenc_hybrid"]))
        else:
            codec = video_stream.get("codec_name", "unknown")
            pix_fmt = video_stream.get("pix_fmt", "unknown")
            print_colored(
                f"Source {codec}/{pix_fmt} is not supported by NVDEC; switching to {MODE_ENCODER_NAMES['nvenc_hybrid']}...",
                Fore.LIGHTYELLOW_EX
            )
            modes.append(("nvenc_hybrid", MODE_ENCODER_NAMES["nvenc_hybrid"]))
    elif encoder == "h264_videotoolbox":
        modes.append(("videotoolbox_hw", MODE_ENCODER_NAMES["videotoolbox_hw"]))
        modes.append(("videotoolbox_sw", MODE_ENCODER_NAMES["videotoolbox_sw"]))
    else:
        raise ProcessingError(f"Unsupported video encoder: {encoder}")

    if not hardware.forced:
        modes.append(("libx264", MODE_ENCODER_NAMES["libx264"]))

    return modes


def process_file(mkv_file, hardware):
    input_path = os.path.abspath(mkv_file)
    output_dir = os.path.splitext(input_path)[0]
    print_colored(f"Source file usage: {mkv_file}...", Fore.LIGHTYELLOW_EX)

    streams_info = probe_source(input_path)
    video_stream = next((stream for stream in streams_info.get("streams", [])
                         if stream.get("codec_type") == "video"
                         and not stream.get("disposition", {}).get("attached_pic")), None)
    if video_stream is None:
        raise ProcessingError("No main video stream found.")

    audio_streams = []
    subtitle_streams = []
    for stream in streams_info.get("streams", []):
        if stream.get("codec_type") == "audio":
            audio_streams.append(stream)
        elif stream.get("codec_type") == "subtitle":
            subtitle_streams.append(stream)

    early_reject = False
    hdr_reason = detect_hdr_reason(video_stream)
    if hdr_reason:
        early_reject = True
        print_colored(
            f"Unsupported HDR video stream ({hdr_reason}); source will be retained. "
            "No tone mapping is performed.",
            Fore.LIGHTRED_EX
        )

    for stream in subtitle_streams:
        subtitle_codec = stream.get("codec_name", "unknown")
        if subtitle_codec in BITMAP_CODECS:
            early_reject = True
            print_colored(
                f"Unsupported subtitle codec {subtitle_codec} (stream {stream['index']}); "
                "source will be retained. No OCR is performed.",
                Fore.LIGHTRED_EX
            )

    if early_reject:
        print_colored(
            "Conversion incomplete; master.m3u8 was not updated and the source is retained.",
            Fore.LIGHTRED_EX
        )
        return False

    video_index = video_stream["index"]
    src_w = int(video_stream.get("width", 0) or 0)
    src_h = int(video_stream.get("height", 0) or 0)

    if src_w > 0 and src_h > 0:
        resolutions = []
        for res_label, base_scale, base_bitrate in STANDARD_RESOLUTIONS:
            base_w, base_h = map(int, base_scale.split(":"))
            if src_w * base_h >= src_h * base_w:
                target_w = base_w
                target_h = max(2, 2 * ((base_w * src_h + src_w) // (2 * src_w)))
            else:
                target_h = base_h
                target_w = max(2, 2 * ((base_h * src_w + src_h) // (2 * src_h)))
            base_pixels = base_w * base_h
            bitrate = (base_bitrate * target_w * target_h + base_pixels // 2) // base_pixels
            resolutions.append((res_label, f"{target_w}:{target_h}", bitrate))
    else:
        resolutions = list(STANDARD_RESOLUTIONS)

    target_renditions = []
    for res_label, scale, bitrate in resolutions:
        w_target, h_target = map(int, scale.split(":"))
        if src_w and src_h and (w_target > src_w or h_target > src_h):
            print_colored(f"Skipping {res_label}: resolution higher than source.", Fore.LIGHTYELLOW_EX)
            continue
        rendition_dir = os.path.join(output_dir, res_label)
        target_renditions.append({
            "label": res_label,
            "width": w_target,
            "height": h_target,
            "scale": scale,
            "bitrate": bitrate,
            "dir": rendition_dir,
            "playlist": os.path.join(rendition_dir, f"{res_label}.m3u8"),
        })

    if not target_renditions:
        print_colored(
            "No target renditions match source dimensions; master.m3u8 was not updated and the source is retained.",
            Fore.LIGHTRED_EX
        )
        return False

    wanted_indexes = {stream["index"] for stream in audio_streams + subtitle_streams}
    wanted_indexes.add(video_index)
    source_times = probe_timeline(input_path, wanted_indexes=wanted_indexes)
    if video_index not in source_times:
        raise ProcessingError("The selected video stream has no timed packets.")
    origin = streams_info.get("format", {}).get("start_time")
    source_origin = Decimal(origin) if origin not in (None, "N/A") else min(
        info["start"] for info in source_times.values())
    if not source_origin.is_finite():
        raise ProcessingError("Invalid source start time.")

    os.makedirs(output_dir, exist_ok=True)
    for rendition in target_renditions:
        os.makedirs(rendition["dir"], exist_ok=True)

    file_ok = True
    available_renditions = []
    presentation_duration = Decimal(0)
    reference_rendition = None

    initial_video_snapshots = {
        r["label"]: output_snapshot(r["dir"]) for r in target_renditions
    }
    candidate_modes = select_video_modes(video_stream, hardware)
    video_snapshots = dict(initial_video_snapshots)
    used_mode_label = None
    video_encoded = False

    for attempt_idx, (mode, mode_label) in enumerate(candidate_modes):
        if attempt_idx > 0:
            for r in target_renditions:
                restore_folder_snapshot(r["dir"], initial_video_snapshots[r["label"]])
            video_snapshots = {
                r["label"]: output_snapshot(r["dir"]) for r in target_renditions
            }

        ffmpeg_command = build_video_command(
            mode,
            input_path,
            video_index,
            target_renditions,
            hardware
        )
        result = run_command(ffmpeg_command)

        if result.returncode == 0 and not result.stderr.strip():
            used_mode_label = mode_label
            video_encoded = True
            break

        if mode != "libx264":
            hardware.record_failure(result)

        if attempt_idx + 1 < len(candidate_modes):
            next_label = candidate_modes[attempt_idx + 1][1]
            if next_label != mode_label:
                print_colored(
                    f"{mode_label} failed. Falling back to {next_label}...",
                    Fore.LIGHTYELLOW_EX
                )

    if not video_encoded:
        file_ok = False
        labels_str = ", ".join(r["label"] for r in target_renditions)
        print_colored(
            f"Video encoding failed ({labels_str}); source will be retained.",
            Fore.LIGHTRED_EX
        )
    else:
        for rendition in target_renditions:
            res_label = rendition["label"]
            output_path = rendition["playlist"]
            before = video_snapshots[res_label]
            try:
                validated = validate_hls(output_path, before, source_times[video_index], source_origin, "video")
                validate_rendition_alignment(validated, reference_rendition)
                if not correct_hls_version(output_path, 6):
                    raise ProcessingError(f"Cannot set the existing .hls version: {output_path}")
            except (ProcessingError, OSError, ValueError, ArithmeticError) as exc:
                file_ok = False
                print_colored(f"Video validation failed ({res_label}): {exc}", Fore.LIGHTRED_EX)
                continue
            if reference_rendition is None:
                reference_rendition = validated
            available_renditions.append((
                res_label,
                rendition["width"],
                rendition["height"],
                validated["peak_bitrate"],
                validated["avg_bitrate"],
                validated["frame_rate"],
            ))
            presentation_duration = max(presentation_duration, validated["duration"])
            print_colored(
                f"Video: {used_mode_label} encoding successfully ({res_label}).",
                Fore.LIGHTBLUE_EX
            )

    audio_streams.sort(key=lambda s: (get_lang_priority(s), get_audio_rank(s)))
    subtitle_streams.sort(key=lambda s: (get_lang_priority(s), get_subtitle_rank(s)))

    audio_tracks_processed = []
    subtitle_tracks_processed = []

    audio_jobs = []
    for internal_idx, stream in enumerate(audio_streams, start=1):
        lang, final_name = get_track_identity(stream, internal_idx)
        path_lang = language_path_tag(lang)
        folder_name = f"audio_{path_lang}_{internal_idx}"
        folder = os.path.join(output_dir, folder_name)
        playlist_name = f"audio_{path_lang}_{internal_idx}.m3u8"
        playlist_path = os.path.join(folder, playlist_name)
        os.makedirs(folder, exist_ok=True)
        audio_jobs.append({
            "stream": stream,
            "lang": lang,
            "final_name": final_name,
            "folder_name": folder_name,
            "folder": folder,
            "playlist_name": playlist_name,
            "playlist_path": playlist_path,
            "before": output_snapshot(folder),
            "ok": False,
        })

    subtitle_jobs = []
    for internal_idx, stream in enumerate(subtitle_streams, start=1):
        subtitle_codec = stream.get("codec_name", "unknown")
        if subtitle_codec not in TEXT_CODECS:
            print_colored(f"Subtitle codec {subtitle_codec} is not classified; the existing "
                          "WebVTT conversion will be attempted and validated.", Fore.LIGHTYELLOW_EX)
        if subtitle_codec in {"ass", "ssa", "mov_text", "ttml"}:
            print_colored(f"Subtitle stream {stream['index']}: conversion to WebVTT may lose "
                          "format-specific styling/effects.", Fore.LIGHTYELLOW_EX)
        lang, final_name = get_track_identity(stream, internal_idx)
        path_lang = language_path_tag(lang)
        folder_name = f"subtitles_{path_lang}_{internal_idx}"
        folder = os.path.join(output_dir, folder_name)
        os.makedirs(folder, exist_ok=True)
        vtt_filename = f"subtitles_{path_lang}_{internal_idx}.vtt"
        vtt_path = os.path.join(folder, vtt_filename)
        playlist_name = f"subtitles_{path_lang}_{internal_idx}.m3u8"
        playlist_path = os.path.join(folder, playlist_name)
        temp_vtt_path = os.path.join(folder, f"temp_{path_lang}_{internal_idx}.vtt")
        subtitle_jobs.append({
            "stream": stream,
            "lang": lang,
            "final_name": final_name,
            "folder_name": folder_name,
            "folder": folder,
            "vtt_filename": vtt_filename,
            "vtt_path": vtt_path,
            "playlist_name": playlist_name,
            "playlist_path": playlist_path,
            "temp_vtt_path": temp_vtt_path,
            "before": output_snapshot(folder),
            "ok": False,
        })

    if audio_jobs or subtitle_jobs:
        combined_cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", input_path]
        for job in audio_jobs:
            combined_cmd += build_audio_output_args(job)
        for job in subtitle_jobs:
            combined_cmd += build_subtitle_output_args(job)

        combined_result = run_command(combined_cmd)
        if combined_result.returncode == 0 and not combined_result.stderr.strip():
            for job in audio_jobs:
                job["ok"] = True
            for job in subtitle_jobs:
                job["ok"] = True
        elif len(audio_jobs) + len(subtitle_jobs) == 1:
            if audio_jobs:
                file_ok = False
                print_colored(f"Audio validation failed ({audio_jobs[0]['final_name']}): Audio encoder failed.", Fore.LIGHTRED_EX)
            else:
                file_ok = False
                print_colored(f"Subtitle validation failed (stream {subtitle_jobs[0]['stream']['index']}): Subtitle conversion failed.", Fore.LIGHTRED_EX)
        else:
            print_colored(
                "Combined audio/subtitle extraction encountered an error; retrying tracks individually to isolate the failure...",
                Fore.LIGHTYELLOW_EX
            )
            for job in audio_jobs:
                restore_folder_snapshot(job["folder"], job["before"])
                job["before"] = output_snapshot(job["folder"])
                single_cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", input_path] + build_audio_output_args(job)
                res = run_command(single_cmd)
                if res.returncode == 0 and not res.stderr.strip():
                    job["ok"] = True
                else:
                    file_ok = False
                    print_colored(f"Audio validation failed ({job['final_name']}): Audio encoder failed.", Fore.LIGHTRED_EX)
            for job in subtitle_jobs:
                restore_folder_snapshot(job["folder"], job["before"])
                job["before"] = output_snapshot(job["folder"])
                single_cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", input_path] + build_subtitle_output_args(job)
                res = run_command(single_cmd)
                if res.returncode == 0 and not res.stderr.strip():
                    job["ok"] = True
                else:
                    file_ok = False
                    print_colored(f"Subtitle validation failed (stream {job['stream']['index']}): Subtitle conversion failed.", Fore.LIGHTRED_EX)

    for job in audio_jobs:
        if not job["ok"]:
            continue
        stream = job["stream"]
        final_name = job["final_name"]
        playlist_path = job["playlist_path"]
        try:
            expected = source_times.get(stream["index"])
            if not expected:
                raise ProcessingError("The source audio stream has no timed packets.")
            validated = validate_hls(playlist_path, job["before"], expected, source_origin, "audio")
            if not correct_hls_version(playlist_path, 6):
                raise ProcessingError(f"Cannot set the existing .hls version: {playlist_path}")
        except (ProcessingError, OSError, ValueError, ArithmeticError) as exc:
            file_ok = False
            print_colored(f"Audio validation failed ({final_name}): {exc}", Fore.LIGHTRED_EX)
            continue
        presentation_duration = max(presentation_duration, validated["duration"])
        audio_tracks_processed.append({
            "lang": job["lang"],
            "name": final_name,
            "playlist_uri": f"{job['folder_name']}/{job['playlist_name']}",
            "peak_bitrate": validated["peak_bitrate"],
            "avg_bitrate": validated["avg_bitrate"],
        })
        print_colored(f"Audio: {final_name} processed successfully.", Fore.LIGHTGREEN_EX)

    for job in subtitle_jobs:
        if not job["ok"]:
            if os.path.exists(job["temp_vtt_path"]):
                try:
                    os.remove(job["temp_vtt_path"])
                except OSError:
                    pass
            continue
        stream = job["stream"]
        final_name = job["final_name"]
        temp_vtt_path = job["temp_vtt_path"]
        vtt_path = job["vtt_path"]
        playlist_path = job["playlist_path"]
        try:
            require_current_file(temp_vtt_path, job["before"])
            if presentation_duration <= 0:
                raise ProcessingError("No validated presentation duration is available.")
            expected = source_times.get(stream["index"])
            visible_expected = validate_vtt(
                temp_vtt_path, expected, source_origin, presentation_duration, allow_empty_cues=True
            )
            normalize_webvtt(temp_vtt_path, vtt_path)
            validate_vtt(
                vtt_path, visible_expected, source_origin, presentation_duration, allow_empty_cues=False
            )
            os.remove(temp_vtt_path)

            with open(playlist_path, "w", encoding="utf-8") as m3u:
                m3u.write("#EXTM3U\n")
                m3u.write("#EXT-X-VERSION:3\n")
                m3u.write(f"#EXT-X-TARGETDURATION:{presentation_duration.to_integral_value(rounding=ROUND_CEILING)}\n")
                m3u.write("#EXT-X-MEDIA-SEQUENCE:0\n")
                m3u.write(f"#EXTINF:{presentation_duration:f},\n")
                m3u.write(f"{job['vtt_filename']}\n")
                m3u.write("#EXT-X-ENDLIST\n")

            subtitle_tracks_processed.append({
                "lang": job["lang"],
                "name": final_name,
                "playlist_uri": f"{job['folder_name']}/{job['playlist_name']}"
            })
            print_colored(f"Subtitles: {final_name} processed successfully.", Fore.LIGHTYELLOW_EX)
        except (ProcessingError, OSError, ValueError, ArithmeticError) as exc:
            file_ok = False
            if os.path.exists(temp_vtt_path):
                try:
                    os.remove(temp_vtt_path)
                except OSError:
                    pass
            print_colored(f"Subtitle validation failed (stream {stream['index']}): {exc}", Fore.LIGHTRED_EX)

    if not file_ok or not available_renditions:
        print_colored("Conversion incomplete; master.m3u8 was not updated and the source is retained.", Fore.LIGHTRED_EX)
        return False
    write_master_playlist(output_dir, available_renditions,
                          audio_tracks_processed, subtitle_tracks_processed,
                          encoder_name=used_mode_label or hardware.encoder,
                          ffmpeg_version=hardware.ffmpeg_version)

    print_colored("Master: created successfully.", Fore.LIGHTGREEN_EX)

    return True
