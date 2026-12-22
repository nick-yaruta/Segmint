import re
import platform
from types import MappingProxyType
from colorama import Fore

from .utils import ProcessingError, print_colored, query_ffmpeg_version, run_command


HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67", "smpte428"})

NVDEC_CAPABILITIES = MappingProxyType({
    "h264": (frozenset({"yuv420p", "yuvj420p", "nv12"}), 4096, 4096),
    "hevc": (frozenset({"yuv420p", "yuvj420p", "nv12", "yuv420p10le", "p010le",
                        "yuv420p12le", "yuv444p", "yuvj444p", "yuv444p10le", "yuv444p12le"}), 8192, 8192),
    "av1": (frozenset({"yuv420p", "yuvj420p", "nv12", "yuv420p10le", "p010le"}), 8192, 8192),
    "vp9": (frozenset({"yuv420p", "yuvj420p", "nv12", "yuv420p10le", "p010le", "yuv420p12le"}), 8192, 8192),
    "vp8": (frozenset({"yuv420p", "yuvj420p", "nv12"}), 4096, 4096),
    "mpeg2video": (frozenset({"yuv420p", "yuvj420p", "nv12"}), 4080, 4080),
    "vc1": (frozenset({"yuv420p", "yuvj420p", "nv12"}), 2048, 2048),
})


def detect_hdr_reason(video_stream):
    transfer = (video_stream.get("color_transfer") or "").strip().lower()
    if transfer in HDR_TRANSFERS:
        return f"color_transfer={transfer}"
    for side_data in video_stream.get("side_data_list") or ():
        sd_type = (side_data.get("side_data_type") or "").lower()
        if "dovi configuration record" in sd_type:
            if side_data.get("dv_bl_signal_compatibility_id") != 2:
                return "Dolby Vision"
        if "mastering display metadata" in sd_type or "content light level metadata" in sd_type:
            return sd_type
    return None


def supports_nvdec_vram(video_stream):
    codec = (video_stream.get("codec_name") or "").strip().lower()
    pix_fmt = (video_stream.get("pix_fmt") or "").strip().lower()
    width = int(video_stream.get("width", 0) or 0)
    height = int(video_stream.get("height", 0) or 0)
    capability = NVDEC_CAPABILITIES.get(codec)
    if capability is None:
        return False
    allowed_formats, max_w, max_h = capability
    return (pix_fmt in allowed_formats
            and 48 <= width <= max_w
            and 48 <= height <= max_h)


class HardwareBackend:
    def __init__(self, requested_encoder="auto"):
        self.requested_encoder = requested_encoder
        self.forced = requested_encoder != "auto"

        if requested_encoder == "auto":
            self.encoder = (
                "h264_videotoolbox"
                if platform.system() == "Darwin"
                else "h264_nvenc"
            )
        else:
            self.encoder = requested_encoder

        self.disabled_reason = None
        self.probed = False
        self.probe_ok = False
        self.vt_options = ["-c:v", "h264_videotoolbox", "-profile:v", "high", "-level", "4.1"]
        self.vt_omit_vbv = True
        self.ffmpeg_version = query_ffmpeg_version()

        result = run_command(["ffmpeg", "-hide_banner", "-encoders"])
        if result.returncode:
            raise ProcessingError("Cannot query FFmpeg encoders.")

        if not re.search(r"\b" + re.escape(self.encoder) + r"\b", result.stdout):
            self.disabled_reason = (
                f"Encoder {self.encoder} is absent from this FFmpeg build."
            )
            return

        if self.encoder == "h264_nvenc":
            filters_result = run_command(["ffmpeg", "-hide_banner", "-filters"])
            if filters_result.returncode:
                raise ProcessingError("Cannot query FFmpeg filters.")
            for required_filter in ("scale_cuda", "hwupload_cuda"):
                if not re.search(r"\b" + re.escape(required_filter) + r"\b", filters_result.stdout):
                    self.disabled_reason = (
                        f"Filter {required_filter} is absent from this FFmpeg build."
                    )
                    return

    def record_failure(self, result):
        permanent_errors = (
            "cannot load libcuda",
            "cannot load nvcuda",
            "cannot load libnvidia-encode",
            "cannot load nvencodeapi",
            "no nvenc capable devices found",
            "no cuda capable device is detected",
            "cuda_error_no_device",
            "cuda_error_no_binary_for_gpu",
            "driver does not support the required nvenc api",
            "cannot create compression session",
        )

        if any(message in result.stderr.lower() for message in permanent_errors):
            self.disabled_reason = result.stderr.strip()
            self.probe_ok = False

    def probe(self):
        if self.disabled_reason:
            print_colored(
                f"Hardware unavailable: {self.disabled_reason}",
                Fore.LIGHTYELLOW_EX
            )
            return False

        if self.probed:
            return self.probe_ok

        if self.encoder == "h264_nvenc":
            probe_cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=640x360:r=24:d=0.1",
                "-vf", "format=nv12,hwupload_cuda=device=0,scale_cuda=320:180:interp_algo=lanczos:format=nv12",
                "-frames:v", "1", "-c:v", "h264_nvenc", "-gpu", "0",
                "-preset", "p4", "-rc", "vbr", "-multipass", "qres", "-spatial-aq", "1",
                "-profile:v", "high", "-level", "4.1",
                "-b:v", "1000000", "-maxrate", "1100000", "-bufsize", "2000000",
                "-f", "null", "-",
            ]
            result = run_command(probe_cmd, timeout=30)
            self.probed = True
            self.probe_ok = result.returncode == 0 and not result.stderr.strip()
        elif self.encoder == "h264_videotoolbox":
            def vt_probe(options):
                probe_cmd = (
                    [
                        "ffmpeg", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "color=c=black:s=640x360:r=24:d=0.1",
                        "-vf", "format=nv12,sidedata=mode=delete,scale=320:180,format=nv12",
                        "-frames:v", "1",
                    ]
                    + options
                    + ["-b:v", "1000000", "-f", "null", "-"]
                )
                return run_command(probe_cmd, timeout=30, quiet=True)

            result = None
            base_options = None
            for candidate in (
                ["-c:v", "h264_videotoolbox", "-profile:v", "high", "-level", "4.1"],
                ["-c:v", "h264_videotoolbox", "-profile:v", "high"],
            ):
                result = vt_probe(candidate)
                if result.returncode == 0 and not result.stderr.strip():
                    base_options = candidate
                    break

            if base_options is not None:
                options = list(base_options)
                skipped = []
                for flag in (["-prio_speed", "0"], ["-power_efficient", "0"], ["-spatial_aq", "1"]):
                    flag_result = vt_probe(options + flag)
                    if flag_result.returncode == 0 and not flag_result.stderr.strip():
                        options += flag
                    else:
                        skipped.append(" ".join(flag))
                if skipped:
                    print_colored(
                        f"VideoToolbox quality options unsupported here and skipped: {', '.join(skipped)}.",
                        Fore.LIGHTYELLOW_EX
                    )
                self.vt_options = options
                self.vt_omit_vbv = True
                self.probe_ok = True
            self.probed = True
            if not self.probe_ok and result is not None and result.stderr.strip():
                print_colored(result.stderr.rstrip(), Fore.LIGHTRED_EX)
        else:
            self.probed = True
            self.probe_ok = True
            return True

        if not self.probe_ok:
            self.disabled_reason = (
                (result.stderr.strip() if result is not None else "")
                or f"Hardware probe failed for {self.encoder}."
            )

        return self.probe_ok
