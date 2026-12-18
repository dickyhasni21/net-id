"""Pure-Python SRT -> WebVTT converter & multi-language subtitle discovery.

Mendukung struktur input seperti:
  folder vid123/
    vid123.mp4
    vid123.srt
    vid123.id.srt
    vid123.en.srt
    vid123.<sembarang suffix>.srt
    (atau file .vtt yang sudah ada)

Tidak membutuhkan pip install maupun FFmpeg.
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".flv", ".wmv"}
SUBTITLE_EXTENSIONS = {".srt", ".vtt"}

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

# Prioritas urutan track di dropdown player
LANG_SORT_PRIORITY = {"id": 1, "en": 2, "ja": 3, "zh": 4, "ko": 5, "ms": 6}

# Regex timestamp SRT: 00:01:23,456 --> 00:01:25,789 (juga tahan titik, 1 digit jam, spasi ekstra)
_SRT_TIME_RE = re.compile(
    r"^\s*"
    r"(\d{1,2}):(\d{1,2}):(\d{1,2})(?:[,.](\d{1,3}))?"
    r"\s*-->\s*"
    r"(\d{1,2}):(\d{1,2}):(\d{1,2})(?:[,.](\d{1,3}))?"
    r"(.*)$"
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
    """Decode bytes SRT/VTT dengan fallback encoding yang umum di Windows & subtitle fansub."""
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _fmt_vtt_ts(h: str, m: str, s: str, ms: str | None) -> str:
    hh = int(h)
    mm = int(m)
    ss = int(s)
    ms_clean = (ms or "000").ljust(3, "0")[:3]
    return f"{hh:02d}:{mm:02d}:{ss:02d}.{ms_clean}"


def _clean_srt_cue_text(lines: list[str]) -> tuple[str, str]:
    """Bersihkan tag ASS/SSA pada isi cue SRT. Return (vtt_cue_settings, cleaned_text)."""
    cue_settings = ""
    cleaned_lines: list[str] = []

    for ln in lines:
        text = ln.strip()
        if not text:
            continue

        # Konversi posisi atas {\an8} / {\an7} / {\an9} ke setting WebVTT line:12%
        if re.search(r"\{\\an[789]\}", text, re.IGNORECASE):
            cue_settings = "line:12%"

        # Hapus tag override ASS/SSA seperti {\an8}, {\pos(x,y)}, {\fn...}, {\c&H...&}
        text = re.sub(r"\{\\[^}]*\}", "", text)

        # Ubah <font ...> menjadi teks polos (HTML5 WebVTT tidak mendukung <font>)
        text = re.sub(r"</?font\b[^>]*>", "", text, flags=re.IGNORECASE)

        # Pertahankan tag format standar WebVTT (<i>, <b>, <u>) sambil mengamankan < > liar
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


def srt_text_to_vtt(srt_text: str) -> str:
    """Konversi string SRT menjadi WebVTT valid (UTF-8, standard RFC 8216 & HTML5)."""
    normalized = srt_text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")

    # Jika ternyata sudah berbentuk WebVTT
    if normalized.lstrip().startswith("WEBVTT"):
        return normalized.strip() + "\n"

    blocks = re.split(r"\n{2,}", normalized.strip())
    vtt_cues: list[str] = []

    for block in blocks:
        raw_lines = [ln for ln in block.split("\n") if ln.strip() != ""]
        if not raw_lines:
            continue

        # Cari baris timestamp (bisa baris ke-0 jika tanpa nomor cue, atau baris ke-1 setelah nomor)
        ts_idx = -1
        ts_match: re.Match[str] | None = None
        for idx, ln in enumerate(raw_lines[:3]):
            m = _SRT_TIME_RE.match(ln)
            if m:
                ts_idx = idx
                ts_match = m
                break

        if ts_match is None or ts_idx < 0:
            continue

        start_ts = _fmt_vtt_ts(ts_match.group(1), ts_match.group(2), ts_match.group(3), ts_match.group(4))
        end_ts = _fmt_vtt_ts(ts_match.group(5), ts_match.group(6), ts_match.group(7), ts_match.group(8))
        text_lines = raw_lines[ts_idx + 1 :]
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


def convert_srt_file_to_vtt(src_path: Path, dst_path: Path) -> int:
    """Konversi 1 file .srt (atau salin/rapikan .vtt) ke dst_path. Return jumlah cue."""
    raw = src_path.read_bytes()
    text = decode_subtitle_bytes(raw)
    if src_path.suffix.lower() == ".vtt":
        vtt = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
        if not vtt.lstrip().startswith("WEBVTT"):
            vtt = "WEBVTT\n\n" + vtt.lstrip()
        vtt = vtt.strip() + "\n"
    else:
        vtt = srt_text_to_vtt(text)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    dst_path.write_text(vtt, encoding="utf-8")
    return vtt.count("-->")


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
    """Ambil bagian suffix setelah nama video (case-insensitive).

    Contoh:
      vid123.srt            -> ""
      vid123.id.srt         -> "id"
      vid123.en.sdh.srt     -> "en.sdh"
      vid123_indonesia.srt  -> "indonesia"
      Indonesia.srt         -> "Indonesia" (untuk file di dalam folder khusus 1 video)
    """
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
    """Temukan semua file .srt / .vtt yang terkait dengan video_path.

    Aturan pintar:
    - Jika folder tempat video berada HANYA berisi 1 file video (pola `folder vid123/`):
      ambil SEMUA file `.srt`/`.vtt` di folder tersebut (termasuk `vid123.srt`,
      `vid123.*sembarang suffix*.srt`, maupun nama bebas lainnya & subfolder `subs/`/`subtitles/`).
    - Jika folder berisi BANYAK video (folder datar):
      ambil hanya `.srt`/`.vtt` yang namanya diawali `video_stem`
      (`vid123.srt`, `vid123.*.srt`, `vid123_*.srt`, `vid123-*.srt`).
    """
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

    # Jika dedicated folder, cek juga subfolder subs/ atau subtitles/ jika ada
    if is_dedicated_folder:
        for sub_dir_name in ("subs", "subtitles", "sub", "subtitle"):
            sd = base_dir / sub_dir_name
            if sd.is_dir():
                for p in sorted(sd.iterdir(), key=lambda x: x.name.lower()):
                    if p.is_file() and p.suffix.lower() in SUBTITLE_EXTENSIONS:
                        candidates.append(p)

    # Deduplikasi: jika ada pasangan foo.srt & foo.vtt dengan stem sama di folder sama, utamakan .srt sumber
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

    # Urutkan rapi: Default (tanpa suffix) atau Indonesia dulu, lalu English, lalu bahasa lain / alfabet
    def _order_key(item: DiscoveredSubtitle) -> tuple[int, int, str]:
        prio = LANG_SORT_PRIORITY.get(item.lang, 50)
        if item.suffix_raw == "":
            return (0, 0, item.label.lower())
        return (1, prio, item.label.lower())

    items.sort(key=_order_key)

    # Pastikan label unik jika ada 2 file dengan label identik
    seen_labels: dict[str, int] = {}
    for item in items:
        count = seen_labels.get(item.label, 0) + 1
        seen_labels[item.label] = count
        if count > 1:
            item.label = f"{item.label} #{count}"

    # Tandai 1 track default (prioritaskan Indonesia, lalu file default tanpa suffix, lalu urutan pertama)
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
    """Konversi semua subtitle terkait video_path ke <out_dir>/subs/*.vtt.

    Return daftar metadata subtitle (relatif terhadap out_dir) untuk disimpan di meta.json.
    """
    discovered = discover_subtitles_for_video(video_path, search_dir=search_dir)
    subs_dir = out_dir / "subs"

    # Bersihkan folder subs lama agar tidak menyisakan .vtt usang saat konversi ulang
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
            # Skip file kosong / corrupt agar tidak mengganggu player
            try:
                dst_vtt.unlink()
            except OSError:
                pass
            print(f"[Subtitle] Lewati '{item.source_path.name}' (0 cue valid).", flush=True)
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
