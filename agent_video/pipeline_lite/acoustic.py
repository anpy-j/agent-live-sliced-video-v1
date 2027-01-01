# -*- coding: utf-8 -*-
"""多源连续片段合并 + 声学静音谷边界微调 + 逐子句目标时间精准映射。"""
from __future__ import annotations

import array
import copy
import math
import os
import subprocess
from pathlib import Path
from typing import Any

from .models import LiteClause, VideoSpan

SAMPLE_RATE = 8000
FRAME_MS = 20
SAFE_VALLEY_WINDOW = 0.20
FIRST_CLAUSE_SNAP_LIMIT = 0.30
LAST_CLAUSE_TAIL_EXTEND = 0.35
MIN_SPAN_DURATION = 0.15
SPEED_TOL = 1e-3
TIMELINE_CONTIGUOUS_TOL = 0.005
SOURCE_CONTIGUOUS_TOL = 0.06
SOURCE_CONTINUITY_TOL = 0.08


def _normalize_clause_source_range(clause: LiteClause) -> LiteClause:
    """若子句带有跨无损切刀的 timeline_slices，归一化为逻辑连续源区间再参与合并。"""
    slices = clause.timeline_slices or []
    if len(slices) <= 1:
        return clause
    ordered = sorted(
        (dict(s) for s in slices),
        key=lambda s: (float(s.get("timeline_start") or 0.0), float(s.get("timeline_end") or 0.0)),
    )
    merged: list[dict[str, Any]] = [ordered[0]]
    for sl in ordered[1:]:
        prev = merged[-1]
        same_src = _norm_path(str(prev.get("source_path") or "")) == _norm_path(str(sl.get("source_path") or ""))
        same_spd = abs(float(prev.get("speed") or 1.0) - float(sl.get("speed") or 1.0)) <= SPEED_TOL
        t_cont = abs(float(sl.get("timeline_start") or 0.0) - float(prev.get("timeline_end") or 0.0)) <= TIMELINE_CONTIGUOUS_TOL
        s_cont = abs(float(sl.get("source_start") or 0.0) - float(prev.get("source_end") or 0.0)) <= SOURCE_CONTIGUOUS_TOL
        if same_src and same_spd and t_cont and s_cont:
            prev["timeline_end"] = round(max(float(prev.get("timeline_end") or 0.0), float(sl.get("timeline_end") or 0.0)), 3)
            prev["source_end"] = round(max(float(prev.get("source_end") or 0.0), float(sl.get("source_end") or 0.0)), 3)
        else:
            merged.append(sl)
    best = max(
        merged,
        key=lambda s: max(0.0, float(s.get("timeline_end") or 0.0) - float(s.get("timeline_start") or 0.0)),
    )
    clause.source_path = str(best.get("source_path") or clause.source_path)
    clause.source_start = float(best.get("source_start") if best.get("source_start") is not None else clause.source_start)
    clause.source_end = float(best.get("source_end") if best.get("source_end") is not None else clause.source_end)
    clause.speed = float(best.get("speed") or clause.speed or 1.0)
    clause.timeline_slices = merged
    return clause


def _norm_path(path: str) -> str:
    raw = str(path or "").strip()
    return os.path.normcase(os.path.normpath(os.path.abspath(raw))) if raw else ""


def _read_pcm_rms_envelope(
    media_path: str,
    start_s: float,
    end_s: float,
) -> list[tuple[float, float]] | None:
    """用 ffmpeg 读取局部 8kHz mono s16le PCM 并按 20ms 帧计算 RMS 能量曲线。"""
    if not media_path or not Path(media_path).is_file():
        return None
    start_s = max(0.0, float(start_s))
    dur = float(end_s) - start_s
    if dur <= 0.02:
        return None
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-ss",
        f"{start_s:.6f}",
        "-t",
        f"{dur:.6f}",
        "-i",
        media_path,
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(SAMPLE_RATE),
        "-f",
        "s16le",
        "pipe:1",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or len(res.stdout) < 4:
        return None

    samples = array.array("h")
    usable_len = len(res.stdout) - (len(res.stdout) % 2)
    samples.frombytes(res.stdout[:usable_len])
    frame_size = max(1, int(SAMPLE_RATE * FRAME_MS / 1000))
    envelope: list[tuple[float, float]] = []
    total = len(samples)
    for offset in range(0, total, frame_size):
        chunk = samples[offset : offset + frame_size]
        if not chunk:
            continue
        rms = math.sqrt(sum(v * v for v in chunk) / len(chunk))
        t_center = start_s + (offset + len(chunk) * 0.5) / SAMPLE_RATE
        envelope.append((t_center, rms))
    return envelope or None


def _snap_to_silence_valley(
    media_path: str,
    target_t: float,
    min_t: float,
    max_t: float,
) -> float:
    """在安全窗口 [min_t, max_t] 内寻找最低能量静音谷时间点；不可用时原样返回。"""
    lo = max(0.0, min(min_t, target_t))
    hi = max(target_t, max_t)
    if hi - lo < 0.04:
        return target_t
    envelope = _read_pcm_rms_envelope(media_path, lo, hi)
    if not envelope:
        return target_t
    best_t, _ = min(
        envelope,
        key=lambda item: (item[1], abs(item[0] - target_t) * 50.0),
    )
    return max(lo, min(hi, best_t))


def _find_tail_release(
    media_path: str,
    end_t: float,
    max_end_t: float,
) -> float:
    """末句为原片尾句时，温和延伸至人声自然衰减处。"""
    hi = max(end_t, max_end_t)
    if hi - end_t < 0.04:
        return end_t
    envelope = _read_pcm_rms_envelope(media_path, end_t, hi)
    if not envelope:
        return end_t
    peak = max((rms for _, rms in envelope), default=0.0)
    if peak <= 120.0:
        return min(hi, end_t + 0.08)
    threshold = max(120.0, peak * 0.12)
    last_voiced = end_t
    for t, rms in envelope:
        if rms >= threshold:
            last_voiced = t
    return min(hi, last_voiced + 0.06)


def _clauses_physically_contiguous(prev: LiteClause, curr: LiteClause) -> bool:
    if _norm_path(prev.source_path) != _norm_path(curr.source_path):
        return False
    if abs(prev.speed - curr.speed) > SPEED_TOL:
        return False
    # 允许无损切刀处的轻微帧舍入重叠（<= 60ms）
    if curr.source_start < prev.source_end - SOURCE_CONTIGUOUS_TOL:
        return False
    expected_src_gap = max(0.0, curr.start - prev.end) * prev.speed
    actual_src_gap = curr.source_start - prev.source_end
    return abs(actual_src_gap - expected_src_gap) <= SOURCE_CONTINUITY_TOL


def build_aligned_spans(
    selected_clauses: list[LiteClause],
    all_clauses: list[LiteClause],
    *,
    align_audio: bool = True,
    source_durations: dict[str, float] | None = None,
) -> list[VideoSpan]:
    """合并连续入选子句为 VideoSpan，执行声学静音谷边界微调并映射精准字幕目标时间。"""
    if not selected_clauses:
        return []

    orig_ordered = sorted((_normalize_clause_source_range(copy.deepcopy(c)) for c in all_clauses), key=lambda c: (c.start, c.id))
    orig_index_by_id = {c.id: idx for idx, c in enumerate(orig_ordered)}
    n_orig = len(orig_ordered)
    src_durs = source_durations or {}

    # 1. 相邻入选子句若在原时间线顺序连续且无被删子句、物理源连续且倍速一致 -> 合并为同一 VideoSpan
    grouped: list[list[LiteClause]] = []
    for clause in selected_clauses:
        cloned = _normalize_clause_source_range(copy.deepcopy(clause))
        if grouped:
            prev = grouped[-1][-1]
            prev_idx = orig_index_by_id.get(prev.id)
            curr_idx = orig_index_by_id.get(cloned.id)
            adjacent_in_orig = (
                prev_idx is not None and curr_idx is not None and curr_idx == prev_idx + 1
            )
            if adjacent_in_orig and _clauses_physically_contiguous(prev, cloned):
                grouped[-1].append(cloned)
                continue
        grouped.append([cloned])

    # 2. 对每个合并后的 VideoSpan 计算安全边界并执行声学静音谷对齐
    spans: list[VideoSpan] = []
    target_cursor = 0.0

    for span_idx, members in enumerate(grouped):
        first = members[0]
        last = members[-1]
        speed = float(first.speed or 1.0)
        src_path = first.source_path
        src_start = min(float(m.source_start) for m in members)
        src_end = max(float(m.source_end) for m in members)

        first_orig_idx = orig_index_by_id.get(first.id)
        last_orig_idx = orig_index_by_id.get(last.id)

        # 左边界：首段为原片首句且距 0 <= 300ms 吸附至 0；否则真实刀口在安全窗口内吸静音谷
        if span_idx == 0 and first_orig_idx == 0 and src_start <= FIRST_CLAUSE_SNAP_LIMIT:
            src_start = 0.0
        elif align_audio and src_path:
            prev_neighbor_end = 0.0
            if first_orig_idx is not None and first_orig_idx > 0:
                neighbor = orig_ordered[first_orig_idx - 1]
                if _norm_path(neighbor.source_path) == _norm_path(src_path):
                    prev_neighbor_end = min(src_start, float(neighbor.source_end))
            win_lo = max(0.0, prev_neighbor_end, src_start - SAFE_VALLEY_WINDOW * speed)
            win_hi = min(src_end - MIN_SPAN_DURATION * speed, src_start + 0.04 * speed)
            if win_hi > win_lo:
                src_start = _snap_to_silence_valley(src_path, src_start, win_lo, win_hi)

        # 右边界：末段为原片末句（后无删句）自然收尾；否则真实刀口在安全窗口内吸静音谷
        max_media_end = src_durs.get(src_path) or src_durs.get(_norm_path(src_path))
        if last_orig_idx is not None and last_orig_idx == n_orig - 1:
            tail_limit = src_end + LAST_CLAUSE_TAIL_EXTEND * speed
            if max_media_end is not None:
                tail_limit = min(tail_limit, float(max_media_end))
            if align_audio and src_path:
                src_end = _find_tail_release(src_path, src_end, tail_limit)
        elif align_audio and src_path:
            next_neighbor_start = src_end + SAFE_VALLEY_WINDOW * speed
            if last_orig_idx is not None and last_orig_idx + 1 < n_orig:
                neighbor = orig_ordered[last_orig_idx + 1]
                if _norm_path(neighbor.source_path) == _norm_path(src_path) and neighbor.source_start >= src_end:
                    next_neighbor_start = min(next_neighbor_start, float(neighbor.source_start))
            if max_media_end is not None:
                next_neighbor_start = min(next_neighbor_start, float(max_media_end))
            win_lo = max(src_start + MIN_SPAN_DURATION * speed, src_end - 0.04 * speed)
            win_hi = max(win_lo, next_neighbor_start)
            if win_hi > win_lo:
                src_end = _snap_to_silence_valley(src_path, src_end, win_lo, win_hi)

        if src_end <= src_start:
            src_end = src_start + max(MIN_SPAN_DURATION * speed, 0.05)

        target_dur = (src_end - src_start) / speed
        target_start = target_cursor
        target_end = target_cursor + target_dur

        # 3. 精准投影每条子句相对目标时间偏移，严格单调不重叠、不越出 span
        prev_sub_end = target_start
        for member in members:
            rel_s = max(0.0, (float(member.source_start) - src_start) / speed)
            rel_e = max(rel_s, (float(member.source_end) - src_start) / speed)
            c_start = max(prev_sub_end, min(target_end, target_start + rel_s))
            c_end = max(c_start, min(target_end, target_start + rel_e))
            member.target_start = round(c_start, 3)
            member.target_end = round(c_end, 3)
            prev_sub_end = c_end

        spans.append(
            VideoSpan(
                span_id=f"A{span_idx + 1}",
                source_path=src_path,
                source_start=round(src_start, 3),
                source_end=round(src_end, 3),
                speed=round(speed, 4),
                timeline_start=round(float(first.start), 3),
                timeline_end=round(float(last.end), 3),
                target_start=round(target_start, 3),
                target_end=round(target_end, 3),
                clauses=members,
                segment_id=first.segment_id,
            )
        )
        target_cursor = target_end

    return spans
