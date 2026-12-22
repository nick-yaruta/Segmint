import os
import re
import unicodedata
from types import MappingProxyType
from urllib.parse import quote

from . import VERSION
from .utils import ProcessingError, atomic_text_writer, get_system_name
from .validator import VTT_TIMING, vtt_seconds


LANG_ALIASES = MappingProxyType({
    "ukr": "uk", "bel": "be", "rus": "ru", "eng": "en",
    "ger": "de", "deu": "de", "fra": "fr", "spa": "es",
    "kaz": "kk", "zho": "zh", "chi": "zh", "und": "und"
})


LANG_NAMES_CAPITALIZED = MappingProxyType({
    "uk": "Ukrainian", "be": "Belarusian", "ru": "Russian",
    "en": "English", "de": "German", "fr": "French",
    "es": "Spanish", "kk": "Kazakh", "zh": "Chinese", "und": "Undetermined"
})


LANG_ORDER = ('uk', 'be', 'ru', 'de', 'en', 'fr', 'es', 'kk', 'zh')


TEXT_CODECS = frozenset({"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text",
                         "microdvd", "mpl2", "jacosub", "pjs", "realtext", "sami",
                         "stl", "subviewer", "subviewer1", "vplayer", "ttml", "eia_608"})


BITMAP_CODECS = frozenset({"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"})


def correct_hls_version(m3u8_path, target_version):
    try:
        if not os.path.exists(m3u8_path):
            return False

        with open(m3u8_path, 'r', encoding='utf-8') as f:
            content = f.read()

        if '#EXT-X-VERSION:' in content:
            new_content = re.sub(r'#EXT-X-VERSION:\d+', f'#EXT-X-VERSION:{target_version}', content, count=1)
        else:
            new_content = content.replace('#EXTM3U', f'#EXTM3U\n#EXT-X-VERSION:{target_version}', 1)

        with atomic_text_writer(m3u8_path) as f:
            f.write(new_content)
        return True
    except Exception:
        return False


def get_audio_rank(st):
    title = st.get("tags", {}).get("title", "").lower()
    if "original" in title or "оригинал" in title: return 1
    if "unofficial dub" in title or "неофициальный дубляж" in title: return 3
    if "official dub" in title or "официальный дубляж" in title or "дубляж" in title or "dub" in title: return 2
    if "multi" in title or "многоголосый" in title: return 4
    if "dual" in title or "двухголосый" in title: return 5
    if "single" in title or "одноголосый" in title or "voiceover" in title: return 6
    return 10


def get_subtitle_rank(st):
    title = st.get("tags", {}).get("title", "").lower()
    if "sdh" in title: return 1
    if "full" in title or "полн" in title or "повн" in title: return 2
    if "forced" in title or "форсир" in title or "форс" in title: return 3
    return 10


def get_lang_priority(st):
    l = st.get("tags", {}).get("language", "und")
    l = LANG_ALIASES.get(l, l)
    return LANG_ORDER.index(l) if l in LANG_ORDER else 999


def get_track_identity(stream, internal_idx):
    tags = stream.get("tags", {})
    lang = tags.get("language", "und")
    lang = LANG_ALIASES.get(lang, lang)
    title = tags.get("title", "").strip()
    prefix = LANG_NAMES_CAPITALIZED.get(lang, lang.capitalize())
    return lang, f"{prefix} {title}" if title else f"{prefix} Track {internal_idx}"


def normalize_webvtt(input_path, output_path):
    def timestamp(value):
        parts = value.split(":")
        hours, minutes, seconds = parts if len(parts) == 3 else ("0", *parts)
        seconds, milliseconds = seconds.split(".")
        return f"{int(hours):02}:{int(minutes):02}:{int(seconds):02}.{int(milliseconds):03}"

    with open(input_path, encoding="utf-8-sig") as source:
        content = source.read()
    blocks = re.split(r"\r?\n(?:[ \t]*\r?\n)+", content.strip())
    header_block = blocks[0].strip() if blocks and blocks[0].strip() else "WEBVTT"
    meta_blocks = []
    parsed_cues = []

    for order_idx, block in enumerate(blocks[1:]):
        lines = block.splitlines()
        if not lines:
            continue
        if re.match(r"NOTE(?:[ \t]|$)", lines[0]) or lines[0] in ("STYLE", "REGION"):
            meta_blocks.append("\n".join(lines))
            continue
        timing_index = 0 if VTT_TIMING.fullmatch(lines[0]) else 1
        match = VTT_TIMING.fullmatch(lines[timing_index]) if len(lines) > timing_index else None
        if not match:
            raise ProcessingError(f"Malformed WebVTT cue: {input_path}")
        start_sec = vtt_seconds(match["start"])
        end_sec = vtt_seconds(match["end"])
        payload_lines = lines[timing_index + 1:]
        while payload_lines and not payload_lines[-1].strip():
            payload_lines.pop()
        while payload_lines and not payload_lines[0].strip():
            payload_lines.pop(0)
        if not payload_lines or end_sec <= start_sec:
            continue
        cue_lines = []
        if timing_index == 1:
            cue_lines.append(lines[0])
        cue_lines.append(
            f"{match['prefix']}{timestamp(match['start'])} --> {timestamp(match['end'])}"
            f"{match['settings']}"
        )
        cue_lines.extend(payload_lines)
        parsed_cues.append((start_sec, order_idx, "\n".join(cue_lines)))

    parsed_cues.sort(key=lambda item: (item[0], item[1]))
    sections = [header_block] + meta_blocks + [cue_text for _, _, cue_text in parsed_cues]
    with open(output_path, "w", encoding="utf-8") as output:
        output.write("\n\n".join(sections) + "\n")


def hls_attribute(value):
    value = unicodedata.normalize("NFC", str(value))
    return "".join(" " if ord(char) < 32 or 127 <= ord(char) <= 159 else
                   "’" if char == '"' else char for char in value)


def prepare_hls_tracks(tracks):
    names = set()
    for track in tracks:
        base = hls_attribute(track["name"])
        name = base
        suffix = 2
        while name in names:
            name = f"{base} ({suffix})"
            suffix += 1
        names.add(name)
        track["hls_name"] = name
        track["hls_lang"] = hls_attribute(track["lang"])
        track["hls_uri"] = quote(track["playlist_uri"], safe="/-._~")


def write_master_playlist(output_dir, available_renditions,
                          audio_tracks_processed, subtitle_tracks_processed,
                          encoder_name="unknown", ffmpeg_version="unknown"):
    prepare_hls_tracks(audio_tracks_processed)
    prepare_hls_tracks(subtitle_tracks_processed)

    max_audio_peak = max((t["peak_bitrate"] for t in audio_tracks_processed), default=0)
    max_audio_avg = max((t["avg_bitrate"] for t in audio_tracks_processed), default=0)

    stamp = (
        f"# Segmint v{hls_attribute(VERSION)} | "
        f"encoder={hls_attribute(encoder_name)} | "
        f"ffmpeg={hls_attribute(ffmpeg_version)} | "
        f"os={hls_attribute(get_system_name())}"
    )

    with atomic_text_writer(os.path.join(output_dir, "master.m3u8")) as master:
        master.write(f"#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-INDEPENDENT-SEGMENTS\n{stamp}\n\n")
        master.write("# Video streams\n")

        for res_label, w, h, peak_bitrate, avg_bitrate, frame_rate in available_renditions:
            total_peak = peak_bitrate + max_audio_peak
            total_avg = avg_bitrate + max_audio_avg
            master.write(
                f"#EXT-X-STREAM-INF:BANDWIDTH={total_peak},AVERAGE-BANDWIDTH={total_avg},"
                f"RESOLUTION={w}x{h}"
                f"{',FRAME-RATE=' + frame_rate if frame_rate else ''}"
                f"{',AUDIO=\"audio\"' if audio_tracks_processed else ''}"
                f"{',SUBTITLES=\"subs\"' if subtitle_tracks_processed else ',CLOSED-CAPTIONS=NONE'}\n"
                f"{res_label}/{res_label}.m3u8\n"
            )

        master.write("\n# Audio streams\n")
        for i, track in enumerate(audio_tracks_processed):
            master.write(
                f"#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID=\"audio\",NAME=\"{track['hls_name']}\",LANGUAGE=\"{track['hls_lang']}\","
                f"AUTOSELECT={'YES' if i == 0 else 'NO'},DEFAULT={'YES' if i == 0 else 'NO'},"
                f"URI=\"{track['hls_uri']}\"\n"
            )

        if subtitle_tracks_processed:
            master.write("\n# Subtitle streams\n")
            for track in subtitle_tracks_processed:
                master.write(
                    f"#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID=\"subs\",NAME=\"{track['hls_name']}\",LANGUAGE=\"{track['hls_lang']}\","
                    f"DEFAULT=NO,AUTOSELECT=NO,FORCED=NO,"
                    f"URI=\"{track['hls_uri']}\"\n"
                )
