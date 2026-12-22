import os
import subprocess
import datetime
import re
import platform
import tempfile
import stat
from contextlib import contextmanager
from types import MappingProxyType
from colorama import Fore, Style


SYSTEM_NAMES = MappingProxyType({
    "Darwin": "macOS",
    "Linux": "Linux",
    "Windows": "Windows",
})

MODE_ENCODER_NAMES = MappingProxyType({
    "nvenc_vram": "h264_nvenc_(vram)",
    "nvenc_hybrid": "h264_nvenc_(hybrid)",
    "videotoolbox_hw": "h264_videotoolbox_(hw)",
    "videotoolbox_sw": "h264_videotoolbox_(sw)",
    "libx264": "libx264",
})


class ProcessingError(RuntimeError):
    pass


def print_colored(text, color=Fore.LIGHTWHITE_EX):
    current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{Style.NORMAL}{color}{current_time} - {text}{Style.RESET_ALL}")


@contextmanager
def atomic_text_writer(path):
    path = os.path.abspath(path)
    try:
        mode = stat.S_IMODE(os.stat(path).st_mode)
    except FileNotFoundError:
        mode = None
    with tempfile.TemporaryDirectory(prefix=".segmint-", dir=os.path.dirname(path)) as temp_dir:
        temporary_path = os.path.join(temp_dir, "playlist.m3u8")
        with open(temporary_path, "w", encoding="utf-8") as output:
            yield output
        if mode is not None:
            os.chmod(temporary_path, mode)
        os.replace(temporary_path, path)


def run_command(args, timeout=None, quiet=False):
    try:
        result = subprocess.run(args, shell=False, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        stderr = exc.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        result = subprocess.CompletedProcess(args, 124, "", f"{stderr}\nHardware probe timed out.")
    except OSError as exc:
        raise ProcessingError(f"Cannot run {args[0]}: {exc}") from exc
    if not quiet and result.stderr.strip():
        print_colored(result.stderr.rstrip(), Fore.LIGHTRED_EX if result.returncode else Fore.LIGHTYELLOW_EX)
    return result


def get_system_name():
    system = platform.system()
    return SYSTEM_NAMES.get(system, system or "unknown")


def query_ffmpeg_version():
    try:
        result = run_command(["ffmpeg", "-hide_banner", "-version"], quiet=True)
    except ProcessingError:
        return "unknown"
    if result.returncode:
        return "unknown"
    first_line = next((line.strip() for line in result.stdout.splitlines() if line.strip()), "")
    match = re.match(r"ffmpeg\s+version\s+([^\s,|]+)", first_line, re.IGNORECASE)
    return match.group(1) if match else "unknown"


def compact_fields(line):
    return dict(part.split("=", 1) for part in line.split("|") if "=" in part)


def language_path_tag(language):
    if len(language) <= 128 and re.fullmatch(
            r"(?:[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8})*|[ixIX](?:-[A-Za-z0-9]{1,8})+)", language):
        return language
    return "und"


def natural_sort_key(path):
    return [
        int(part) if part.isdigit() else part.casefold()
        for part in re.split(r"([0-9]+)", os.path.basename(path))
    ]
