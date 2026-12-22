import os
import argparse
import runpy
from colorama import Fore

from .converter import process_file
from .hardware import HardwareBackend
from .utils import ProcessingError, natural_sort_key, print_colored


def find_autorenamer_path():
    candidate = os.path.join(os.path.dirname(os.path.abspath(__file__)), "autorenamer.py")
    return candidate if os.path.isfile(candidate) else None


def build_parser():
    parser = argparse.ArgumentParser(
        description="Convert MKV files to HLS.",
        usage="%(prog)s [encoder] [--delete-source | --keep-source]",
    )

    parser.add_argument(
        "encoder",
        nargs="?",
        default="auto",
        choices=[
            "auto",
            "libx264",
            "h264_nvenc",
            "h264_videotoolbox",
        ],
        help="Video encoder to use. Default: auto."
    )

    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument(
        "--delete-source",
        action="store_true",
        dest="delete_source",
        help="Delete source .mkv files after successful conversion."
    )
    source_group.add_argument(
        "--keep-source",
        action="store_false",
        dest="delete_source",
        help="Keep source .mkv files after conversion (default)."
    )
    parser.set_defaults(delete_source=False)

    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)

    current_dir = os.path.abspath(".")

    autorenamer_path = find_autorenamer_path()
    if autorenamer_path is not None:
        try:
            runpy.run_path(autorenamer_path)["rename_files_in_folder"](current_dir)
        except (Exception, KeyboardInterrupt) as exc:
            print_colored(
                f"Autorenamer failed: {exc or 'cancelled'}. Processing stopped.",
                Fore.LIGHTRED_EX
            )
            return 1

    with os.scandir(current_dir) as entries:
        mkv_files = [
            entry.path
            for entry in entries
            if entry.name.lower().endswith(".mkv")
            and entry.is_file(follow_symlinks=False)
        ]
    mkv_files.sort(key=natural_sort_key)

    if not mkv_files:
        print_colored(
            "All .mkv files processed.",
            Fore.LIGHTGREEN_EX
        )
        return 0

    try:
        hardware = HardwareBackend(args.encoder)
    except (ProcessingError, OSError, ValueError) as exc:
        print_colored(str(exc), Fore.LIGHTRED_EX)
        return 1

    print_colored(
        f"Selected encoder: {hardware.encoder}",
        Fore.LIGHTMAGENTA_EX
    )

    all_ok = True

    for mkv_file in mkv_files:
        success = False

        try:
            success = process_file(mkv_file, hardware)
        except (
            ProcessingError,
            OSError,
            ValueError,
            ArithmeticError
        ) as exc:
            print_colored(
                f"Failed: {os.path.basename(mkv_file)} — {exc}. "
                "Source file retained.",
                Fore.LIGHTRED_EX
            )

        if success:
            if args.delete_source:
                try:
                    os.remove(mkv_file)
                    print_colored(
                        f"Source file deleted: {mkv_file}...",
                        Fore.LIGHTRED_EX
                    )
                except OSError as exc:
                    success = False
                    print_colored(
                        f"Cannot delete source file "
                        f"{os.path.basename(mkv_file)}: {exc}",
                        Fore.LIGHTRED_EX
                    )
            else:
                print_colored(
                    f"Source file kept: {mkv_file}...",
                    Fore.LIGHTCYAN_EX
                )

        all_ok = all_ok and success

    print_colored(
        "All .mkv files processed."
        if all_ok
        else "Processing finished with errors; failed sources retained.",
        Fore.LIGHTGREEN_EX if all_ok else Fore.LIGHTRED_EX
    )

    return 0 if all_ok else 1
