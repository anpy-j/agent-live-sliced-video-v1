# -*- coding: utf-8 -*-
"""剪映重构草稿时间线对齐与声学边界微调辅助模块。

零新增第三方依赖：纯 Python + ``ffmpeg`` 只读管道提取 8kHz mono PCM 短时 RMS。
核心职责：
1. 合并原片时间线连续且中间无被删句的相邻 clips 为单个视频 span（字幕仍按各自精确相对偏移独立生成）。
2. 原片首句前导微间隙（0 < start <= 300ms）自动吸附至 0ms，同步补偿字幕偏移。
3. 原片末句（后无被删句）基于尾端活跃人声 RMS 自然延展至完整收尾并同步延展末条字幕；删尾绝不越界。
4. 仅对真正发生删句/重排的物理刀口在安全窗口（±200ms，严禁侵入相邻被删句发声区）内寻找静音谷微调。
"""
from __future__ import annotations

import array
from dataclasses import dataclass
from itertools import accumulate
import math
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

MIN_CLIP_MS = 50
CONTIGUOUS_GAP_MAX_MS = 300
HEAD_SNAP_MAX_MS = 300
TAIL_SNAP_NEAR_END_MS = 350
TAIL_VOICE_MARGIN_MS = 200
CUT_SEARCH_WINDOW_MS = 200
SILENCE_DB_THRESHOLD = -42.0
CUT_MIN_IMPROVE_DB = 2.0
DELETED_SPEECH_GUARD_DB = -30.0
DELETED_SPEECH_RISE_DB = 4.0

AUDIO_SAMPLE_RATE = 8000
AUDIO_WIN_MS = 20
AUDIO_HOP_MS = 10
AUDIO_MAX_DECODE_MS = 180_000


@dataclass(frozen=True)
class AudioRms:
    """8kHz mono PCM 短时 RMS（dBFS）包络。"""

    db_frames: list[float]
    hop_ms: int = AUDIO_HOP_MS
    win_ms: int = AUDIO_WIN_MS
    duration_ms: int = 0

    def db_at(self, ms: int) -> float:
        if not self.db_frames:
            return -96.0
        idx = int(round(max(0, ms) / self.hop_ms))
        idx = max(0, min(idx, len(self.db_frames) - 1))
        return self.db_frames[idx]

    def percentile_db(self, start_ms: int, end_ms: int, q: float = 0.75) -> float:
        if not self.db_frames:
            return -96.0
        i0 = max(0, int(start_ms // self.hop_ms))
        i1 = min(len(self.db_frames), max(i0 + 1, int(end_ms // self.hop_ms) + 1))
        vals = sorted(self.db_frames[i0:i1])
        if not vals:
            return -96.0
        pos = max(0, min(len(vals) - 1, int(round(q * (len(vals) - 1)))))
        return vals[pos]


def compute_rms_from_pcm(
    pcm_bytes: bytes,
    *,
    sample_rate: int = AUDIO_SAMPLE_RATE,
    win_ms: int = AUDIO_WIN_MS,
    hop_ms: int = AUDIO_HOP_MS,
) -> AudioRms | None:
    """将 s16le mono PCM 字节流转为 20ms 窗 / 10ms 步长的 dBFS 序列。"""
    n_bytes = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if n_bytes <= 0 or sample_rate <= 0:
        return None
    samples = array.array("h")
    samples.frombytes(pcm_bytes[:n_bytes])
    if sys.byteorder != "little":
        samples.byteswap()

    win_samples = max(1, int(round(sample_rate * win_ms / 1000.0)))
    hop_samples = max(1, int(round(sample_rate * hop_ms / 1000.0)))
    total_samples = len(samples)
    if total_samples < win_samples:
        return None

    # 前缀和加速窗口平方均值计算：60s 8kHz 音频约 20ms 内完成
    sq_prefix = [0]
    sq_prefix.extend(accumulate(s * s for s in samples))

    frames: list[float] = []
    inv_norm = 1.0 / (win_samples * (32768.0 * 32768.0))
    for pos in range(0, total_samples - win_samples + 1, hop_samples):
        mean_sq = (sq_prefix[pos + win_samples] - sq_prefix[pos]) * inv_norm
        if mean_sq <= 1e-12:
            frames.append(-96.0)
        else:
            db = 10.0 * math.log10(mean_sq)
            frames.append(max(-96.0, min(0.0, db)))

    if not frames:
        return None
    dur_ms = int(round(total_samples * 1000.0 / sample_rate))
    return AudioRms(db_frames=frames, hop_ms=hop_ms, win_ms=win_ms, duration_ms=dur_ms)


def extract_audio_rms(
    video_path: str | Path,
    *,
    duration_ms: int = 0,
) -> AudioRms | None:
    """用 ffmpeg 只读管道解码 8kHz mono s16le 并计算 dBFS；超 180s 或无 ffmpeg/无音轨时返回 None。"""
    if duration_ms > AUDIO_MAX_DECODE_MS:
        return None
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return None

    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    cmd = [
        ffmpeg,
        "-v", "error",
        "-nostdin",
        "-i", str(video_path),
        "-vn",
        "-ac", "1",
        "-ar", str(AUDIO_SAMPLE_RATE),
        "-f", "s16le",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=20,
            creationflags=flags,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if proc.returncode != 0 or not proc.stdout:
        return None
    rms = compute_rms_from_pcm(proc.stdout)
    if rms is None or rms.duration_ms > AUDIO_MAX_DECODE_MS:
        return None
    return rms


def _to_int_index(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        idx = int(val)
    except (TypeError, ValueError):
        return None
    return idx if idx > 0 else None


def _normalize_source_clauses(
    source_clauses: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if not source_clauses:
        return []
    out: list[dict[str, Any]] = []
    for pos, raw in enumerate(source_clauses, start=1):
        if not isinstance(raw, dict):
            continue
        try:
            start_ms = max(0, int(round(float(raw.get("start_ms") or 0))))
            end_ms = max(start_ms, int(round(float(raw.get("end_ms") or start_ms))))
        except (TypeError, ValueError):
            continue
        idx = _to_int_index(raw.get("clause_index")) or pos
        out.append({"clause_index": idx, "start_ms": start_ms, "end_ms": end_ms})
    out.sort(key=lambda c: (c["clause_index"], c["start_ms"]))
    return out


def _normalize_clips(
    clips: list[dict[str, Any]],
    *,
    probed_dur_ms: int,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for raw in clips:
        if not isinstance(raw, dict):
            continue
        try:
            start_ms = max(0, int(round(float(raw.get("start_ms") or 0))))
            end_ms = max(start_ms, int(round(float(raw.get("end_ms") or start_ms))))
        except (TypeError, ValueError):
            continue
        if probed_dur_ms > 0:
            if start_ms >= probed_dur_ms:
                continue
            end_ms = min(end_ms, probed_dur_ms)
        if end_ms - start_ms < MIN_CLIP_MS:
            continue
        out.append({
            "start_ms": start_ms,
            "end_ms": end_ms,
            "clause_index": _to_int_index(raw.get("clause_index")),
            "text": str(raw.get("text") or "").strip(),
        })
    return out


def _has_intervening_clause(
    prev_end_ms: int,
    next_start_ms: int,
    norm_clauses: list[dict[str, Any]],
) -> bool:
    for c in norm_clauses:
        if c["end_ms"] - c["start_ms"] < 20:
            continue
        if c["start_ms"] >= prev_end_ms - 10 and c["end_ms"] <= next_start_ms + 10:
            if c["start_ms"] < next_start_ms and c["end_ms"] > prev_end_ms:
                return True
    return False


def _can_merge_clips(
    prev: dict[str, Any],
    curr: dict[str, Any],
    norm_clauses: list[dict[str, Any]],
) -> bool:
    p_idx, c_idx = prev["clause_index"], curr["clause_index"]
    if p_idx is not None and c_idx is not None:
        return (
            c_idx == p_idx + 1
            and curr["start_ms"] >= prev["start_ms"]
            and curr["end_ms"] >= prev["end_ms"]
        )
    gap = curr["start_ms"] - prev["end_ms"]
    if not (0 <= gap <= CONTIGUOUS_GAP_MAX_MS):
        return False
    return not _has_intervening_clause(prev["end_ms"], curr["start_ms"], norm_clauses)


def _is_first_source_clause(
    clip: dict[str, Any],
    norm_clauses: list[dict[str, Any]],
) -> bool:
    if norm_clauses:
        first_idx = norm_clauses[0]["clause_index"]
        if clip["clause_index"] is not None:
            return clip["clause_index"] == first_idx
        return not any(c["end_ms"] <= clip["start_ms"] and c["end_ms"] > c["start_ms"] for c in norm_clauses)
    if clip["clause_index"] is not None:
        return clip["clause_index"] == 1
    return True


def _is_last_source_clause(
    clip: dict[str, Any],
    norm_clauses: list[dict[str, Any]],
    all_clips: list[dict[str, Any]],
) -> bool:
    if norm_clauses:
        last_idx = norm_clauses[-1]["clause_index"]
        if clip["clause_index"] is not None:
            return clip["clause_index"] == last_idx
        max_src_end = max(c["end_ms"] for c in norm_clauses)
        has_after = any(
            c["start_ms"] >= clip["end_ms"] - 20 and c["end_ms"] > clip["end_ms"] + 20
            for c in norm_clauses
        )
        return (not has_after) and abs(clip["end_ms"] - max_src_end) <= 50
    max_kept_end = max(c["end_ms"] for c in all_clips)
    return clip["end_ms"] >= max_kept_end


def _merge_contiguous_spans(
    norm_clips: list[dict[str, Any]],
    norm_clauses: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = []
    for clip in norm_clips:
        if spans and _can_merge_clips(spans[-1]["clips"][-1], clip, norm_clauses):
            spans[-1]["clips"].append(dict(clip))
            spans[-1]["src_end_ms"] = max(spans[-1]["src_end_ms"], clip["end_ms"])
        else:
            spans.append({
                "src_start_ms": clip["start_ms"],
                "src_end_ms": clip["end_ms"],
                "clips": [dict(clip)],
            })
    for span in spans:
        span["is_source_first"] = _is_first_source_clause(span["clips"][0], norm_clauses)
        span["is_source_last"] = _is_last_source_clause(span["clips"][-1], norm_clauses, norm_clips)
    return spans


def _apply_head_snap(spans: list[dict[str, Any]]) -> None:
    if not spans:
        return
    first = spans[0]
    if first["is_source_first"] and 0 < first["src_start_ms"] <= HEAD_SNAP_MAX_MS:
        first["src_start_ms"] = 0


def _apply_tail_snap(
    spans: list[dict[str, Any]],
    *,
    probed_dur_ms: int,
    audio_rms: AudioRms | None,
) -> None:
    if not spans or probed_dur_ms <= 0:
        return
    last = spans[-1]
    cur_end = last["src_end_ms"]
    if not last["is_source_last"] or probed_dur_ms <= cur_end:
        return

    target_end = cur_end
    if audio_rms is not None:
        ref_start = max(last["src_start_ms"], cur_end - 8000)
        speech_ref = audio_rms.percentile_db(ref_start, cur_end, 0.75)
        active_thresh = max(speech_ref - 24.0, SILENCE_DB_THRESHOLD)
        last_active_ms: int | None = None
        for t in range(cur_end, probed_dur_ms + 1, audio_rms.hop_ms):
            if audio_rms.db_at(t) >= active_thresh:
                last_active_ms = t
        if last_active_ms is not None:
            target_end = min(probed_dur_ms, last_active_ms + TAIL_VOICE_MARGIN_MS)
            if probed_dur_ms - target_end <= TAIL_SNAP_NEAR_END_MS:
                target_end = probed_dur_ms
        elif probed_dur_ms - cur_end <= TAIL_SNAP_NEAR_END_MS:
            target_end = probed_dur_ms
    elif probed_dur_ms - cur_end <= TAIL_SNAP_NEAR_END_MS:
        target_end = probed_dur_ms

    if target_end > cur_end:
        last["src_end_ms"] = target_end
        last["clips"][-1]["end_ms"] = max(last["clips"][-1]["end_ms"], target_end)


def _find_adjacent_clause(
    clip: dict[str, Any],
    norm_clauses: list[dict[str, Any]],
    *,
    direction: int,
) -> dict[str, Any] | None:
    if not norm_clauses:
        return None
    idx = clip["clause_index"]
    if idx is not None:
        target = idx + direction
        for c in norm_clauses:
            if c["clause_index"] == target:
                return c
        return None
    if direction < 0:
        before = [c for c in norm_clauses if c["end_ms"] <= clip["start_ms"] + 50 and c["start_ms"] < clip["start_ms"]]
        return max(before, key=lambda c: c["end_ms"]) if before else None
    after = [c for c in norm_clauses if c["start_ms"] >= clip["end_ms"] - 50 and c["end_ms"] > clip["end_ms"]]
    return min(after, key=lambda c: c["start_ms"]) if after else None


def _search_silence_valley(
    audio_rms: AudioRms,
    orig_ms: int,
    *,
    lo_ms: int,
    hi_ms: int,
    deleted_side: str,
    deleted_edge_ms: int | None,
) -> int:
    orig_db = audio_rms.db_at(orig_ms)
    if orig_db <= SILENCE_DB_THRESHOLD or lo_ms >= hi_ms:
        return orig_ms

    step = audio_rms.hop_ms
    eff_lo, eff_hi = lo_ms, hi_ms

    # 向被删句方向扫描时，一旦能量爬升进入被删句发声区立即停止，绝不跨越被删音节
    if deleted_side == "left" and deleted_edge_ms is not None:
        min_seen = orig_db
        t = orig_ms - step
        while t >= eff_lo:
            db = audio_rms.db_at(t)
            if t < deleted_edge_ms and db > DELETED_SPEECH_GUARD_DB and db > min_seen + DELETED_SPEECH_RISE_DB:
                eff_lo = t + step
                break
            min_seen = min(min_seen, db)
            t -= step
    elif deleted_side == "right" and deleted_edge_ms is not None:
        min_seen = orig_db
        t = orig_ms + step
        while t <= eff_hi:
            db = audio_rms.db_at(t)
            if t > deleted_edge_ms and db > DELETED_SPEECH_GUARD_DB and db > min_seen + DELETED_SPEECH_RISE_DB:
                eff_hi = t - step
                break
            min_seen = min(min_seen, db)
            t += step

    best_ms, best_db = orig_ms, orig_db
    for t in range(eff_lo, eff_hi + 1, step):
        db = audio_rms.db_at(t)
        if db < best_db:
            best_db = db
            best_ms = t
    return best_ms if best_db <= orig_db - CUT_MIN_IMPROVE_DB else orig_ms


def _refine_cut_boundaries(
    spans: list[dict[str, Any]],
    norm_clauses: list[dict[str, Any]],
    *,
    probed_dur_ms: int,
    audio_rms: AudioRms | None,
) -> None:
    if audio_rms is None or not spans:
        return
    max_ms = probed_dur_ms if probed_dur_ms > 0 else audio_rms.duration_ms
    orig_ranges = [(s["src_start_ms"], s["src_end_ms"]) for s in spans]

    for i, span in enumerate(spans):
        orig_start, orig_end = orig_ranges[i]
        first_clip, last_clip = span["clips"][0], span["clips"][-1]

        # 左侧真实刀口微调（非原片首句起点）
        if not (i == 0 and span["is_source_first"]) and orig_start > 0:
            first_dur = first_clip["end_ms"] - first_clip["start_ms"]
            lo = max(0, orig_start - CUT_SEARCH_WINDOW_MS)
            hi = min(orig_start + CUT_SEARCH_WINDOW_MS, span["src_end_ms"] - MIN_CLIP_MS)
            hi = min(hi, first_clip["start_ms"] + max(MIN_CLIP_MS, first_dur // 3))
            # 不侵入源时间线中紧邻的前置保留段
            for j, (_, other_end) in enumerate(orig_ranges):
                if j != i and other_end <= orig_start:
                    lo = max(lo, other_end)
            prev_src = _find_adjacent_clause(first_clip, norm_clauses, direction=-1)
            deleted_edge = prev_src["end_ms"] if prev_src else orig_start
            if prev_src is not None:
                lo = max(lo, (prev_src["start_ms"] + prev_src["end_ms"]) // 2)
            new_start = _search_silence_valley(
                audio_rms,
                orig_start,
                lo_ms=lo,
                hi_ms=hi,
                deleted_side="left",
                deleted_edge_ms=deleted_edge,
            )
            if span["src_end_ms"] - new_start >= MIN_CLIP_MS:
                span["src_start_ms"] = new_start

        # 右侧真实刀口微调（非原片末句终点）
        if not (i == len(spans) - 1 and span["is_source_last"]) and (max_ms <= 0 or orig_end < max_ms):
            last_dur = last_clip["end_ms"] - last_clip["start_ms"]
            lo = max(span["src_start_ms"] + MIN_CLIP_MS, orig_end - CUT_SEARCH_WINDOW_MS)
            lo = max(lo, last_clip["end_ms"] - max(MIN_CLIP_MS, last_dur // 3))
            hi = min(max_ms, orig_end + CUT_SEARCH_WINDOW_MS) if max_ms > 0 else orig_end + CUT_SEARCH_WINDOW_MS
            for j, (other_start, _) in enumerate(orig_ranges):
                if j != i and other_start >= orig_end:
                    hi = min(hi, other_start)
            next_src = _find_adjacent_clause(last_clip, norm_clauses, direction=1)
            deleted_edge = next_src["start_ms"] if next_src else orig_end
            if next_src is not None:
                hi = min(hi, (next_src["start_ms"] + next_src["end_ms"]) // 2)
            new_end = _search_silence_valley(
                audio_rms,
                orig_end,
                lo_ms=lo,
                hi_ms=hi,
                deleted_side="right",
                deleted_edge_ms=deleted_edge,
            )
            if new_end - span["src_start_ms"] >= MIN_CLIP_MS:
                span["src_end_ms"] = new_end


def plan_aligned_spans(
    *,
    video_path: str | Path | None,
    clips: list[dict[str, Any]],
    probed_dur_ms: int,
    source_clauses: list[dict[str, Any]] | None = None,
    audio_rms: AudioRms | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """将保留片段规划为合并并边界对齐后的视频 spans，返回 ``(spans, valid_clip_count)``。"""
    norm_clauses = _normalize_source_clauses(source_clauses)
    norm_clips = _normalize_clips(clips, probed_dur_ms=probed_dur_ms)
    if not norm_clips:
        return [], 0

    spans = _merge_contiguous_spans(norm_clips, norm_clauses)
    needs_tail = spans[-1]["is_source_last"] and probed_dur_ms > spans[-1]["src_end_ms"]
    has_real_cuts = (
        len(spans) > 1
        or not spans[0]["is_source_first"]
        or not spans[-1]["is_source_last"]
    )
    if audio_rms is None and (needs_tail or has_real_cuts) and video_path is not None:
        audio_rms = extract_audio_rms(video_path, duration_ms=probed_dur_ms)

    _apply_head_snap(spans)
    _apply_tail_snap(spans, probed_dur_ms=probed_dur_ms, audio_rms=audio_rms)
    _refine_cut_boundaries(spans, norm_clauses, probed_dur_ms=probed_dur_ms, audio_rms=audio_rms)
    return spans, len(norm_clips)
