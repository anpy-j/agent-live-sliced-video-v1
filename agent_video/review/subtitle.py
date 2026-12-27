# -*- coding: utf-8 -*-
"""成品终审字幕解析与同名音视频匹配模块。

支持直接读取剪映导出的 `.srt` / `.vtt` / `.ass` / `.ssa` / `.txt` 字幕文件，
自动兼容 `utf-8-sig` / `utf-8` / `gb18030` 编码，输出统一句段结构。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

SUBTITLE_PRIORITY: tuple[str, ...] = (".srt", ".vtt", ".ass", ".ssa", ".txt")
SUBTITLE_EXTENSIONS: frozenset[str] = frozenset(SUBTITLE_PRIORITY)

VIDEO_PRIORITY: tuple[str, ...] = (".mp4", ".mov", ".mkv", ".m4v")
VIDEO_EXTENSIONS: frozenset[str] = frozenset(VIDEO_PRIORITY)

_TEMP_SUFFIXES: tuple[str, ...] = (".tmp", ".part", ".crdownload", ".partial")

# Common timestamp building blocks
_TS_CORE = r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:[.,](\d{1,3}))?"
_SRT_ARROW_RE = re.compile(
    rf"^\s*{_TS_CORE}\s*-->\s*{_TS_CORE}(?:\s+(.*))?$"
)
_TXT_RANGE_RE = re.compile(
    rf"^\s*[\[\(【]?\s*{_TS_CORE}\s*(?:-->|->|~|～|—|–|-)\s*{_TS_CORE}\s*[\]\)】]?\s*(?:[:：\-—|]\s*)?(.*)$"
)
_TXT_SINGLE_RE = re.compile(
    rf"^\s*[\[\(【]?\s*{_TS_CORE}\s*[\]\)】]?(?:\s+|[:：]\s*)(.+)$"
)
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_VTT_INLINE_TS_RE = re.compile(r"<\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3}>")
_ASS_TAG_RE = re.compile(r"\{[^}]*\}")
_WHITESPACE_RE = re.compile(r"\s+")


def _is_normal_file(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
    except OSError:
        return False
    name = path.name
    if not name or name.startswith(".") or name.startswith("~"):
        return False
    lower = name.lower()
    if any(lower.endswith(suffix) for suffix in _TEMP_SUFFIXES):
        return False
    return True


def is_supported_subtitle(path: Path | str) -> bool:
    """判断路径是否为受支持的字幕文件（过滤隐藏与临时文件）。"""
    p = Path(path)
    return _is_normal_file(p) and p.suffix.lower() in SUBTITLE_EXTENSIONS


def is_supported_video(path: Path | str) -> bool:
    """判断路径是否为受支持的成品视频文件（过滤隐藏与临时文件）。"""
    p = Path(path)
    return _is_normal_file(p) and p.suffix.lower() in VIDEO_EXTENSIONS


def read_subtitle_text(path: str | Path) -> str:
    """读取字幕文本，依次兼容 utf-8-sig / utf-8 / gb18030。"""
    raw = Path(path).read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw.decode(encoding)
            return text.lstrip("\ufeff")
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace").lstrip("\ufeff")


def _parts_to_ms(hours: str | None, minutes: str, seconds: str, frac: str | None) -> int:
    h = int(hours or 0)
    m = int(minutes or 0)
    s = int(seconds or 0)
    if frac:
        # 1 digit -> tenths, 2 digits -> centiseconds (ASS), 3 digits -> milliseconds
        ms = int(frac.ljust(3, "0")[:3])
    else:
        ms = 0
    return max(0, ((h * 3600) + (m * 60) + s) * 1000 + ms)


def _clean_cue_text(raw: str, *, is_ass: bool = False) -> str:
    text = raw
    if is_ass:
        text = text.replace(r"\N", " ").replace(r"\n", " ").replace(r"\h", " ")
        text = _ASS_TAG_RE.sub("", text)
    else:
        text = _VTT_INLINE_TS_RE.sub("", text)
        text = _HTML_TAG_RE.sub("", text)
        text = _ASS_TAG_RE.sub("", text)
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text


def _parse_srt_or_vtt(content: str, *, is_vtt: bool = False) -> list[dict[str, Any]]:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n\s*\n+", normalized.strip())
    segments: list[dict[str, Any]] = []

    for block in blocks:
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        if is_vtt:
            head_upper = lines[0].upper()
            if head_upper.startswith("WEBVTT") or head_upper.startswith("NOTE") or head_upper in {"STYLE", "REGION"}:
                # Could still have cues if no blank line after WEBVTT; check if any arrow line exists
                if not any(_SRT_ARROW_RE.match(line) for line in lines):
                    continue

        # Support blocks that contain one or multiple timestamp arrows (in case blank lines were omitted)
        arrow_indices = [idx for idx, line in enumerate(lines) if _SRT_ARROW_RE.match(line)]
        if not arrow_indices:
            continue

        for pos, arrow_idx in enumerate(arrow_indices):
            match = _SRT_ARROW_RE.match(lines[arrow_idx])
            if not match:
                continue
            start_ms = _parts_to_ms(match.group(1), match.group(2), match.group(3), match.group(4))
            end_ms = _parts_to_ms(match.group(5), match.group(6), match.group(7), match.group(8))
            end_ms = max(start_ms, end_ms)

            next_arrow_idx = arrow_indices[pos + 1] if pos + 1 < len(arrow_indices) else len(lines)
            cue_lines = lines[arrow_idx + 1 : next_arrow_idx]
            # If another cue immediately follows without blank line, its numeric cue index sits at the tail
            if pos + 1 < len(arrow_indices) and cue_lines and cue_lines[-1].isdigit():
                cue_lines = cue_lines[:-1]

            text = _clean_cue_text(" ".join(cue_lines), is_ass=False)
            if not text:
                continue
            segments.append({
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": text,
            })

    return segments


def _parse_ass_time(raw: str) -> int | None:
    match = re.match(rf"^\s*{_TS_CORE}\s*$", str(raw or "").strip())
    if not match:
        return None
    return _parts_to_ms(match.group(1), match.group(2), match.group(3), match.group(4))


def _parse_ass(content: str) -> list[dict[str, Any]]:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    in_events = False
    format_fields: list[str] = [
        "layer", "start", "end", "style", "name",
        "marginl", "marginr", "marginv", "effect", "text",
    ]
    segments: list[dict[str, Any]] = []

    for raw_line in normalized.split("\n"):
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_events = line.lower() == "[events]"
            continue
        if in_events and line.lower().startswith("format:"):
            raw_fields = line.split(":", 1)[1]
            parsed_fields = [f.strip().lower() for f in raw_fields.split(",") if f.strip()]
            if parsed_fields:
                format_fields = parsed_fields
            continue
        if not line.lower().startswith("dialogue:"):
            continue

        body = line.split(":", 1)[1].lstrip()
        max_splits = max(1, len(format_fields) - 1)
        parts = body.split(",", max_splits)
        if len(parts) < 3:
            continue

        field_map = {
            format_fields[i]: parts[i].strip()
            for i in range(min(len(format_fields), len(parts)))
        }
        start_str = field_map.get("start") or (parts[1].strip() if len(parts) > 1 else "")
        end_str = field_map.get("end") or (parts[2].strip() if len(parts) > 2 else "")
        text_raw = field_map.get("text") if "text" in field_map else parts[-1]

        start_ms = _parse_ass_time(start_str)
        end_ms = _parse_ass_time(end_str)
        if start_ms is None:
            continue
        if end_ms is None or end_ms < start_ms:
            end_ms = start_ms

        text = _clean_cue_text(text_raw, is_ass=True)
        if not text:
            continue
        segments.append({
            "start_ms": start_ms,
            "end_ms": end_ms,
            "text": text,
        })

    return segments


def _parse_txt(content: str) -> tuple[list[dict[str, Any]], bool]:
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = [line.strip() for line in normalized.split("\n")]

    # First check if the TXT file actually contains timestamped entries
    timed_entries: list[dict[str, Any]] = []
    idx = 0
    total = len(raw_lines)
    while idx < total:
        line = raw_lines[idx]
        if not line:
            idx += 1
            continue

        # 1) SRT-like arrow line (`00:01.000 --> 00:05.000` with text on same line or following lines)
        arrow_match = _SRT_ARROW_RE.match(line)
        if arrow_match:
            start_ms = _parts_to_ms(arrow_match.group(1), arrow_match.group(2), arrow_match.group(3), arrow_match.group(4))
            end_ms = max(start_ms, _parts_to_ms(arrow_match.group(5), arrow_match.group(6), arrow_match.group(7), arrow_match.group(8)))
            inline_text = (arrow_match.group(9) or "").strip()
            if inline_text:
                text = _clean_cue_text(inline_text)
                if text:
                    timed_entries.append({"start_ms": start_ms, "end_ms": end_ms, "text": text, "explicit_end": True})
                idx += 1
                continue
            # Collect subsequent non-empty lines until blank line or next timestamp line
            collected: list[str] = []
            idx += 1
            while idx < total and raw_lines[idx]:
                nxt = raw_lines[idx]
                if _SRT_ARROW_RE.match(nxt) or _TXT_RANGE_RE.match(nxt) or _TXT_SINGLE_RE.match(nxt):
                    break
                collected.append(nxt)
                idx += 1
            text = _clean_cue_text(" ".join(collected))
            if text:
                timed_entries.append({"start_ms": start_ms, "end_ms": end_ms, "text": text, "explicit_end": True})
            continue

        # 2) Bracketed or bare time range on same line (`[00:01-00:05] 文本`, `00:01-00:05 文本`)
        range_match = _TXT_RANGE_RE.match(line)
        if range_match:
            start_ms = _parts_to_ms(range_match.group(1), range_match.group(2), range_match.group(3), range_match.group(4))
            end_ms = max(start_ms, _parts_to_ms(range_match.group(5), range_match.group(6), range_match.group(7), range_match.group(8)))
            text = _clean_cue_text(range_match.group(9) or "")
            if text:
                timed_entries.append({"start_ms": start_ms, "end_ms": end_ms, "text": text, "explicit_end": True})
            idx += 1
            continue

        # 3) Single timestamp prefix (`00:01 文本`, `[00:01] 文本`, `00:00:01 文本`)
        single_match = _TXT_SINGLE_RE.match(line)
        if single_match:
            start_ms = _parts_to_ms(single_match.group(1), single_match.group(2), single_match.group(3), single_match.group(4))
            text = _clean_cue_text(single_match.group(5) or "")
            if text:
                timed_entries.append({"start_ms": start_ms, "end_ms": start_ms, "text": text, "explicit_end": False})
            idx += 1
            continue

        idx += 1

    if timed_entries:
        # Infer end_ms for single-timestamp entries from next entry's start_ms
        segments: list[dict[str, Any]] = []
        for i, entry in enumerate(timed_entries):
            start_ms = int(entry["start_ms"])
            end_ms = int(entry["end_ms"])
            if not entry["explicit_end"] and i + 1 < len(timed_entries):
                nxt_start = int(timed_entries[i + 1]["start_ms"])
                if nxt_start >= start_ms:
                    end_ms = nxt_start
            segments.append({
                "start_ms": start_ms,
                "end_ms": max(start_ms, end_ms),
                "text": entry["text"],
            })
        return segments, True

    # Pure line-by-line plain text without timestamps
    plain_segments: list[dict[str, Any]] = []
    for line in raw_lines:
        text = _clean_cue_text(line)
        if text:
            plain_segments.append({
                "start_ms": 0,
                "end_ms": 0,
                "text": text,
            })
    return plain_segments, False


def parse_subtitle_text(content: str, subtitle_format: str) -> dict[str, Any]:
    """按指定格式解析字幕文本，返回统一句段结构与元信息。"""
    fmt = str(subtitle_format or "").strip().lstrip(".").lower()
    if fmt == "srt":
        segments = _parse_srt_or_vtt(content, is_vtt=False)
        has_timestamps = True
    elif fmt == "vtt":
        segments = _parse_srt_or_vtt(content, is_vtt=True)
        has_timestamps = True
    elif fmt in {"ass", "ssa"}:
        segments = _parse_ass(content)
        has_timestamps = True
    elif fmt == "txt":
        segments, has_timestamps = _parse_txt(content)
    else:
        raise ValueError(f"不支持的字幕格式：.{fmt or 'unknown'}")

    duration_sec = (
        round(max((seg["end_ms"] for seg in segments), default=0) / 1000.0, 2)
        if has_timestamps and segments
        else 0.0
    )
    return {
        "segments": segments,
        "has_timestamps": bool(has_timestamps and segments),
        "subtitle_format": fmt,
        "duration_sec": duration_sec,
    }


def parse_subtitle_file(path: str | Path) -> dict[str, Any]:
    """读取并解析本地字幕文件（.srt / .vtt / .ass / .ssa / .txt）。"""
    file_path = Path(path).expanduser()
    if not file_path.is_file():
        raise FileNotFoundError(f"字幕文件不存在：{file_path}")
    suffix = file_path.suffix.lower()
    if suffix not in SUBTITLE_EXTENSIONS:
        raise ValueError("仅支持 .srt / .vtt / .ass / .ssa / .txt 字幕文件")
    content = read_subtitle_text(file_path)
    return parse_subtitle_text(content, suffix.lstrip("."))


def _find_matching_sibling(
    source_path: str | Path,
    priorities: tuple[str, ...],
) -> Path | None:
    target = Path(source_path).expanduser()
    folder = target.parent
    if not folder.is_dir():
        return None
    stem_key = target.stem.lower()
    priority_rank = {ext: idx for idx, ext in enumerate(priorities)}
    best_rank: int | None = None
    best_path: Path | None = None
    try:
        entries = list(folder.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not _is_normal_file(entry):
            continue
        if entry.stem.lower() != stem_key:
            continue
        ext = entry.suffix.lower()
        rank = priority_rank.get(ext)
        if rank is None:
            continue
        if best_rank is None or rank < best_rank:
            best_rank = rank
            best_path = entry.resolve()
    return best_path


def find_matching_subtitle(video_path: str | Path) -> Path | None:
    """在同目录查找同名 `.srt > .vtt > .ass > .ssa > .txt` 字幕文件（大小写不敏感）。"""
    return _find_matching_sibling(video_path, SUBTITLE_PRIORITY)


def find_matching_video(subtitle_path: str | Path) -> Path | None:
    """在同目录查找同名 `.mp4 > .mov > .mkv > .m4v` 视频文件（大小写不敏感）。"""
    return _find_matching_sibling(subtitle_path, VIDEO_PRIORITY)
