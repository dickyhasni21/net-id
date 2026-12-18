"""Pure-Python SRT / VTT / ASS / TTML(Netflix) -> WebVTT converter & multi-language subtitle discovery.

Mendukung struktur input seperti:
  folder vid123/
    vid123.mp4
    vid123.srt
    vid123.id.srt
    vid123.en.srt
    vid123.<sembarang suffix>.srt
    (atau file .vtt yang sudah ada)

Tidak membutuhkan pip install; dilengkapi fallback otomatis FFmpeg bila format sangat eksotis.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".flv", ".wmv"}
SUBTITLE_EXTENSIONS = {".srt", ".vtt"}

# Karakter tak terlihat (BOM, zero-width, bidi LRM/RLM) yang sering muncul di SRT Netflix/Windows
_INVISIBLE_CHARS_RE = re.compile(r"[\ufeff\u200b\u200c\u200d\u200e\u200f\u202a-\u202e\u2066-\u2069]")

# Pemetaan kode/kata bahasa umum -> (ISO 639-1, Label ramah pengguna)
LANGUAGE_MAP: dict[str, tuple[str, str]] = {
    "id": ("id", "Indonesia"),
    "ind": ("id", "Indonesia"),
    "indo": ("id", "Indonesia"),
    "indonesia": ("id", "Indonesia"),
    "indonesian": ("id", "Indonesia"),
    "bahasa": ("id", "Indonesia"),
    "en": ("en", "English"),
    "eng": ("en", "English"),
    "english": ("en", "English"),
    "us": ("en", "English (US)"),
    "uk": ("en", "English (UK)"),
    "ja": ("ja", "Japanese"),
    "jp": ("ja", "Japanese"),
    "jpn": ("ja", "Japanese"),
    "japanese": ("ja", "Japanese"),
    "zh": ("zh", "Chinese"),
    "cn": ("zh", "Chinese"),
    "chi": ("zh", "Chinese"),
    "zho": ("zh", "Chinese"),
    "chs": ("zh", "Chinese (Simplified)"),
    "cht": ("zh", "Chinese (Traditional)"),
    "chinese": ("zh", "Chinese"),
    "mandarin": ("zh", "Chinese"),
    "ko": ("ko", "Korean"),
    "kr": ("ko", "Korean"),
    "kor": ("ko", "Korean"),
    "korean": ("ko", "Korean"),
    "ms": ("ms", "Malay"),
    "may": ("ms", "Malay"),
    "msa": ("ms", "Malay"),
    "malay": ("ms", "Malay"),
    "melayu": ("ms", "Malay"),
    "ar": ("ar", "Arabic"),
    "ara": ("ar", "Arabic"),
    "arabic": ("ar", "Arabic"),
    "fr": ("fr", "French"),
    "fre": ("fr", "French"),
    "fra": ("fr", "French"),
    "french": ("fr", "French"),
    "de": ("de", "German"),
    "ger": ("de", "German"),
    "deu": ("de", "German"),
    "german": ("de", "German"),
    "es": ("es", "Spanish"),
    "spa": ("es", "Spanish"),
    "spanish": ("es", "Spanish"),
    "pt": ("pt", "Portuguese"),
    "por": ("pt", "Portuguese"),
    "portuguese": ("pt", "Portuguese"),
    "ru": ("ru", "Russian"),
    "rus": ("ru", "Russian"),
    "russian": ("ru", "Russian"),
    "th": ("th", "Thai"),
    "tha": ("th", "Thai"),
    "thai": ("th", "Thai"),
    "vi": ("vi", "Vietnamese"),
    "vie": ("vi", "Vietnamese"),
    "vietnamese": ("vi", "Vietnamese"),
    "nl": ("nl", "Dutch"),
    "nld": ("nl", "Dutch"),
    "dut": ("nl", "Dutch"),
    "dutch": ("nl", "Dutch"),
    "it": ("it", "Italian"),
    "ita": ("it", "Italian"),
    "italian": ("it", "Italian"),
    "tr": ("tr", "Turkish"),
    "tur": ("tr", "Turkish"),
    "turkish": ("tr", "Turkish"),
    "hi": ("hi", "Hindi"),
    "hin": ("hi", "Hindi"),
    "hindi": ("hi", "Hindi"),
    "tl": ("tl", "Filipino"),
    "fil": ("tl", "Filipino"),
    "tagalog": ("tl", "Filipino"),
}

LANG_SORT_PRIORITY = {"id": 1, "en": 2, "ja": 3, "zh": 4, "ko": 5, "ms": 6}

# Regex timestamp SRT fleksibel:
# - Mendukung HH:MM:SS,mmm / HH:MM:SS.mmm / HH:MM:SS:mmm / MM:SS,mmm / MM:SS.mmm
# - Mendukung panah --> atau ->
_SRT_TIME_RE = re.compile(
    r"^\s*"
    r"(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})(?:[,.:\s](\d{1,3}))?"
    r"\s*-+>\s*"
    r"(?:(\d{1,3}):)?(\d{1,2}):(\d{1,2})(?:[,.:\s](\d{1,3}))?"
    r"(.*)$"
)

_ASS_DIALOGUE_RE = re.compile(
    r"^Dialogue\s*:\s*[^,]*,\s*(\d+:\d{1,2}:\d{1,2}[.,]\d{1,3})\s*,\s*(\d+:\d{1,2}:\d{1,2}[.,]\d{1,3})\s*,"
    r"(?:[^,]*,){6}(.*)$",
    re.IGNORECASE,
)


@dataclass
class DiscoveredSubtitle:
    source_path: Path
    suffix_raw: str
    lang: str
    label: str
    slug: str
    is_default: bool = False


def decode_subtitle_bytes(raw: bytes) -> str:
    """Decode bytes SRT/VTT/ASS/TTML termasuk UTF-16 (dengan atau tanpa BOM), UTF-8, & CP1252."""
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")

    # Deteksi UTF-16LE / UTF-16BE tanpa BOM (banyak byte 0x00 di posisi ganjil/genap)
    sample = raw[: min(len(raw), 4096)]
    if b"\x00" in sample:
        odd_nulls = sample[1::2].count(0)
        even_nulls = sample[0::2].count(0)
        half = max(1, len(sample) // 2)
        if odd_nulls / half > 0.3:
            return raw.decode("utf-16-le", errors="replace")
        if even_nulls / half > 0.3:
            return raw.decode("utf-16-be", errors="replace")

    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _fmt_vtt_ts(h: str | None, m: str, s: str, ms: str | None) -> str:
    hh = int(h) if h is not None else 0
    mm = int(m)
    ss = int(s)
    ms_clean = (ms or "000").ljust(3, "0")[:3]
    return f"{hh:02d}:{mm:02d}:{ss:02d}.{ms_clean}"


def _sec_to_vtt_ts(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    hrs, rem = divmod(total_ms, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}.{ms:03d}"


def _parse_ttml_time(val: str, tick_rate: float = 10_000_000.0) -> str | None:
    s = (val or "").strip()
    if not s:
        return None
    if s.endswith("t") and s[:-1].replace(".", "", 1).isdigit():
        return _sec_to_vtt_ts(float(s[:-1]) / tick_rate)
    if s.endswith("ms") and s[:-2].replace(".", "", 1).isdigit():
        return _sec_to_vtt_ts(float(s[:-2]) / 1000.0)
    if s.endswith("s") and s[:-1].replace(".", "", 1).isdigit():
        return _sec_to_vtt_ts(float(s[:-1]))
    m = re.match(r"^(\d{1,3}):(\d{1,2}):(\d{1,2})(?:[.,](\d{1,3}))?$", s)
    if m:
        return _fmt_vtt_ts(m.group(1), m.group(2), m.group(3), m.group(4))
    # SMPTE frames HH:MM:SS:FF
    m_f = re.match(r"^(\d{1,3}):(\d{1,2}):(\d{1,2}):(\d{1,2})$", s)
    if m_f:
        sec = int(m_f.group(1)) * 3600 + int(m_f.group(2)) * 60 + int(m_f.group(3)) + int(m_f.group(4)) / 24.0
        return _sec_to_vtt_ts(sec)
    return None


def _clean_srt_cue_text(lines: list[str]) -> tuple[str, str]:
    """Bersihkan tag ASS/SSA & HTML non-standar pada isi cue. Return (vtt_cue_settings, cleaned_text)."""
    cue_settings = ""
    cleaned_lines: list[str] = []

    for ln in lines:
        text = _INVISIBLE_CHARS_RE.sub("", ln).strip()
        if not text:
            continue

        if re.search(r"\{\\an[789]\}", text, re.IGNORECASE):
            cue_settings = "line:12%"

        text = re.sub(r"\{\\[^}]*\}", "", text)
        text = re.sub(r"</?font\b[^>]*>", "", text, flags=re.IGNORECASE)

        placeholders: list[str] = []

        def _hold_tag(m: re.Match[str]) -> str:
            placeholders.append(m.group(0).lower())
            return f"\x00TAG{len(placeholders) - 1}\x00"

        text = re.sub(r"</?[ibu]>", _hold_tag, text, flags=re.IGNORECASE)
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        for idx, tag in enumerate(placeholders):
            text = text.replace(f"\x00TAG{idx}\x00", tag)

        text = text.strip()
        if text:
            cleaned_lines.append(text)

    return cue_settings, "\n".join(cleaned_lines)


def _ttml_to_vtt(xml_text: str) -> str:
    """Konversi TTML/DFXP XML (sering ditemukan pada rip Netflix berekstensi .srt) ke WebVTT."""
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return "WEBVTT\n\n"

    tick_rate = 10_000_000.0
    for k, v in root.attrib.items():
        if k.endswith("tickRate") and str(v).isdigit():
            tick_rate = float(v)

    def _collect_text(elem: ET.Element) -> str:
        parts: list[str] = []
        if elem.text:
            parts.append(elem.text)
        for child in elem:
            tag = child.tag.rsplit("}", 1)[-1].lower()
            if tag == "br":
                parts.append("\n")
            else:
                parts.append(_collect_text(child))
            if child.tail:
                parts.append(child.tail)
        return "".join(parts)

    cues: list[str] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1].lower()
        if tag != "p":
            continue
        begin = elem.attrib.get("begin", "")
        end = elem.attrib.get("end", "")
        st = _parse_ttml_time(begin, tick_rate=tick_rate)
        en = _parse_ttml_time(end, tick_rate=tick_rate)
        if not st or not en:
            continue
        raw_txt = _collect_text(elem)
        lines = [ln.strip() for ln in raw_txt.splitlines() if ln.strip()]
        cue_settings, body = _clean_srt_cue_text(lines)
        if not body:
            continue
        hdr = f"{st} --> {en}" + (f" {cue_settings}" if cue_settings else "")
        cues.append(f"{hdr}\n{body}")

    return "WEBVTT\n\n" + ("\n\n".join(cues) + "\n" if cues else "")


def _ass_to_vtt(ass_text: str) -> str:
    """Konversi subtitle ASS/SSA ke WebVTT."""
    cues: list[str] = []
    for raw_ln in ass_text.splitlines():
        m = _ASS_DIALOGUE_RE.match(raw_ln.strip())
        if not m:
            continue
        st_parts = re.split(r"[:.,]", m.group(1))
        en_parts = re.split(r"[:.,]", m.group(2))
        if len(st_parts) != 4 or len(en_parts) != 4:
            continue
        st = _fmt_vtt_ts(st_parts[0], st_parts[1], st_parts[2], st_parts[3].ljust(3, "0"))
        en = _fmt_vtt_ts(en_parts[0], en_parts[1], en_parts[2], en_parts[3].ljust(3, "0"))
        raw_body = re.sub(r"\\[Nn]", "\n", m.group(3))
        cue_settings, body = _clean_srt_cue_text(raw_body.splitlines())
        if not body:
            continue
        hdr = f"{st} --> {en}" + (f" {cue_settings}" if cue_settings else "")
        cues.append(f"{hdr}\n{body}")
    return "WEBVTT\n\n" + ("\n\n".join(cues) + "\n" if cues else "")


def srt_text_to_vtt(srt_text: str) -> str:
    """Konversi string SRT/VTT/ASS/TTML menjadi WebVTT valid (tahan spasi kosong, tanpa blank line, dll.)."""
    normalized = srt_text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    stripped_head = _INVISIBLE_CHARS_RE.sub("", normalized).lstrip()

    # 1. Sudah WebVTT
    if stripped_head.startswith("WEBVTT"):
        return stripped_head.strip() + "\n"

    # 2. Ternyata TTML / DFXP XML (sering di rip Netflix berekstensi .srt!)
    if stripped_head.startswith("<?xml") or stripped_head.startswith("<tt"):
        vtt_xml = _ttml_to_vtt(stripped_head)
        if "-->" in vtt_xml:
            return vtt_xml

    # 3. Ternyata ASS / SSA
    if "[Script Info]" in stripped_head[:600] or "\nDialogue:" in normalized[:2000]:
        vtt_ass = _ass_to_vtt(normalized)
        if "-->" in vtt_ass:
            return vtt_ass

    # 4. Parser SRT state-machine per baris (tahan baris kosong berspasi, tanpa baris kosong, & karakter bidi!)
    lines = normalized.split("\n")
    vtt_cues: list[str] = []
    n = len(lines)
    i = 0

    while i < n:
        probe = _INVISIBLE_CHARS_RE.sub("", lines[i]).strip()
        m = _SRT_TIME_RE.match(probe)
        if not m:
            i += 1
            continue

        start_ts = _fmt_vtt_ts(m.group(1), m.group(2), m.group(3), m.group(4))
        end_ts = _fmt_vtt_ts(m.group(5), m.group(6), m.group(7), m.group(8))
        i += 1

        text_lines: list[str] = []
        while i < n:
            cur_clean = _INVISIBLE_CHARS_RE.sub("", lines[i]).strip()
            if not cur_clean:
                # Baris kosong mengakhiri cue
                i += 1
                break
            # Jika langsung ketemu baris timestamp cue berikutnya (tanpa blank line)
            if _SRT_TIME_RE.match(cur_clean):
                break
            # Jika baris ini hanya angka index dan baris berikutnya adalah timestamp cue berikutnya
            if cur_clean.isdigit() and (i + 1) < n:
                nxt_clean = _INVISIBLE_CHARS_RE.sub("", lines[i + 1]).strip()
                if _SRT_TIME_RE.match(nxt_clean):
                    i += 1
                    break
            text_lines.append(lines[i])
            i += 1

        if not text_lines:
            continue

        cue_settings, body = _clean_srt_cue_text(text_lines)
        if not body:
            continue

        header = f"{start_ts} --> {end_ts}"
        if cue_settings:
            header = f"{header} {cue_settings}"
        vtt_cues.append(f"{header}\n{body}")

    if not vtt_cues:
        return "WEBVTT\n\n"
    return "WEBVTT\n\n" + "\n\n".join(vtt_cues) + "\n"


def _ffmpeg_convert_sub_to_vtt(src_path: Path, dst_path: Path) -> int:
    """Fallback konversi subtitle ke WebVTT via FFmpeg bila format file non-standar."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return 0
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        [ffmpeg, "-y", "-v", "error", "-i", str(src_path), "-f", "webvtt", str(dst_path)],
        text=True,
        capture_output=True,
    )
    if res.returncode == 0 and dst_path.is_file():
        txt = dst_path.read_text(encoding="utf-8", errors="ignore")
        return txt.count("-->")
    return 0


def convert_srt_file_to_vtt(src_path: Path, dst_path: Path) -> int:
    """Konversi 1 file .srt/.vtt ke dst_path (pure-Python dulu, otomatis fallback FFmpeg). Return jumlah cue."""
    raw = src_path.read_bytes()
    text = decode_subtitle_bytes(raw)
    if src_path.suffix.lower() == ".vtt":
        vtt = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
        if not vtt.lstrip().startswith("WEBVTT"):
            vtt = "WEBVTT\n\n" + vtt.lstrip()
        vtt = vtt.strip() + "\n"
    else:
        vtt = srt_text_to_vtt(text)

    cues = vtt.count("-->")
    if cues > 0:
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        dst_path.write_text(vtt, encoding="utf-8")
        return cues

    # Fallback FFmpeg bila file tidak kosong tetapi parser teks belum mengenali formatnya
    if len(raw) > 0:
        ff_cues = _ffmpeg_convert_sub_to_vtt(src_path, dst_path)
        if ff_cues > 0:
            return ff_cues

    return 0


def _slugify(text: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "_", text.strip().lower()).strip("_")
    return s[:48] or "sub"


def _humanize_suffix(text: str) -> str:
    parts = [p for p in re.split(r"[._\-\s]+", text.strip()) if p]
    if not parts:
        return "Default"
    formatted: list[str] = []
    for p in parts:
        if len(p) <= 3 and p.isalpha():
            formatted.append(p.upper())
        else:
            formatted.append(p.capitalize())
    return " ".join(formatted)


def _extract_suffix(sub_stem: str, video_stem: str) -> str:
    low_sub = sub_stem.lower()
    low_vid = video_stem.lower()
    if low_sub == low_vid:
        return ""
    if low_sub.startswith(low_vid):
        rem = sub_stem[len(video_stem) :]
        if rem and rem[0] in {".", "_", "-", " "}:
            return rem.lstrip("._- ").strip()
    return sub_stem.strip()


def infer_subtitle_metadata(sub_path: Path, video_stem: str) -> tuple[str, str, str]:
    """Tebak (lang_code, display_label, suffix_raw) dari nama file subtitle & suffix sembarang."""
    suffix = _extract_suffix(sub_path.stem, video_stem)
    if not suffix:
        return "und", "Default", ""

    tokens = [t for t in re.split(r"[._\-\s()\[\]]+", suffix) if t]
    lang_code = "und"
    lang_label = ""
    lang_token_idx = -1

    for idx, tok in enumerate(tokens):
        hit = LANGUAGE_MAP.get(tok.lower())
        if hit:
            lang_code, lang_label = hit
            lang_token_idx = idx
            break

    if lang_label:
        rest = [t for i, t in enumerate(tokens) if i != lang_token_idx]
        if rest:
            extra = _humanize_suffix(" ".join(rest))
            label = f"{lang_label} ({extra})"
        else:
            label = lang_label
    else:
        label = _humanize_suffix(suffix)

    return lang_code, label, suffix


def discover_subtitles_for_video(
    video_path: Path,
    search_dir: Path | None = None,
) -> list[DiscoveredSubtitle]:
    """Temukan semua file .srt / .vtt yang terkait dengan video_path."""
    src = video_path.resolve()
    base_dir = (search_dir or src.parent).resolve()
    if not base_dir.is_dir():
        return []

    vid_stem = src.stem
    low_vid = vid_stem.lower()

    videos_in_dir = [
        p for p in base_dir.iterdir()
        if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
    ]
    is_dedicated_folder = len(videos_in_dir) <= 1

    candidates: list[Path] = []
    for p in sorted(base_dir.iterdir(), key=lambda x: x.name.lower()):
        if not p.is_file() or p.suffix.lower() not in SUBTITLE_EXTENSIONS:
            continue
        if is_dedicated_folder:
            candidates.append(p)
        else:
            low_s = p.stem.lower()
            if low_s == low_vid or (
                low_s.startswith(low_vid)
                and len(low_s) > len(low_vid)
                and low_s[len(low_vid)] in {".", "_", "-", " "}
            ):
                candidates.append(p)

    if is_dedicated_folder:
        for sub_dir_name in ("subs", "subtitles", "sub", "subtitle"):
            sd = base_dir / sub_dir_name
            if sd.is_dir():
                for p in sorted(sd.iterdir(), key=lambda x: x.name.lower()):
                    if p.is_file() and p.suffix.lower() in SUBTITLE_EXTENSIONS:
                        candidates.append(p)

    by_stem: dict[tuple[Path, str], Path] = {}
    for p in candidates:
        key = (p.parent, p.stem.lower())
        if key not in by_stem or p.suffix.lower() == ".srt":
            by_stem[key] = p
    unique_paths = list(by_stem.values())

    items: list[DiscoveredSubtitle] = []
    used_slugs: set[str] = set()

    for p in unique_paths:
        lang, label, suffix = infer_subtitle_metadata(p, vid_stem)
        base_slug = _slugify(suffix) if suffix else "default"
        slug = base_slug
        n = 2
        while slug in used_slugs:
            slug = f"{base_slug}_{n}"
            n += 1
        used_slugs.add(slug)

        items.append(
            DiscoveredSubtitle(
                source_path=p,
                suffix_raw=suffix,
                lang=lang,
                label=label,
                slug=slug,
                is_default=(suffix == ""),
            )
        )

    def _order_key(item: DiscoveredSubtitle) -> tuple[int, int, str]:
        prio = LANG_SORT_PRIORITY.get(item.lang, 50)
        if item.suffix_raw == "":
            return (0, 0, item.label.lower())
        return (1, prio, item.label.lower())

    items.sort(key=_order_key)

    seen_labels: dict[str, int] = {}
    for item in items:
        count = seen_labels.get(item.label, 0) + 1
        seen_labels[item.label] = count
        if count > 1:
            item.label = f"{item.label} #{count}"

    if items:
        for it in items:
            it.is_default = False
        id_track = next((it for it in items if it.lang == "id"), None)
        no_suffix_track = next((it for it in items if it.suffix_raw == ""), None)
        chosen = id_track or no_suffix_track or items[0]
        chosen.is_default = True

    return items


def convert_and_bundle_subtitles(
    video_path: Path,
    out_dir: Path,
    search_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Konversi semua subtitle terkait video_path ke <out_dir>/subs/*.vtt."""
    discovered = discover_subtitles_for_video(video_path, search_dir=search_dir)
    subs_dir = out_dir / "subs"

    if subs_dir.exists():
        shutil.rmtree(subs_dir)

    if not discovered:
        return []

    subs_dir.mkdir(parents=True, exist_ok=True)
    bundled: list[dict[str, Any]] = []

    for item in discovered:
        vtt_filename = f"{item.slug}.vtt"
        dst_vtt = subs_dir / vtt_filename
        cues = convert_srt_file_to_vtt(item.source_path, dst_vtt)
        if cues == 0:
            try:
                if dst_vtt.exists():
                    dst_vtt.unlink()
            except OSError:
                pass
            raw_sz = item.source_path.stat().st_size if item.source_path.is_file() else 0
            preview = ""
            if raw_sz > 0:
                sample_txt = decode_subtitle_bytes(item.source_path.read_bytes()[:240])
                preview = " | preview=" + repr(sample_txt[:90])
            print(
                f"[Subtitle] Lewati '{item.source_path.name}' (0 cue valid, {raw_sz} bytes{preview}).",
                flush=True,
            )
            continue

        bundled.append(
            {
                "id": item.slug,
                "lang": item.lang,
                "label": item.label,
                "file": f"subs/{vtt_filename}",
                "sourceFile": item.source_path.name,
                "cues": cues,
                "default": item.is_default,
            }
        )
        print(
            f"[Subtitle] {item.source_path.name} -> subs/{vtt_filename} "
            f"({item.label} | lang={item.lang} | {cues} baris)",
            flush=True,
        )

    if not bundled and subs_dir.exists():
        shutil.rmtree(subs_dir)

    return bundled
