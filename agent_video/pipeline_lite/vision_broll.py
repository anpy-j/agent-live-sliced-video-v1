# -*- coding: utf-8 -*-
"""两段式视觉“眼睛” + 未选段静音垫镜（B-Roll）规划模块。

第一段：本地 CPU 极速抽帧（优先 PyAV / OpenCV，失败降级 FFmpeg）并筛掉黑屏/过曝/模糊/切镜/重复候选，
       拼成 1 张上下合并带编号缩略图（上半区 A1..An，下半区 B1..Bm）。
第二段：调用 WorkBuddy 原生视觉模型（默认 hy4.1-flash -> 回退 glm-5.3-flash -> 回退 Codex --image），
       不传会破坏内置工具的 stripped runtime_environment，显式 --tools Read，
       并对模型结果执行代码层硬校验（严禁清晰张嘴、严禁串品、严禁复用同一 B-Roll）。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import numpy as np
from PIL import Image, ImageDraw

from agent_video.ai import _workbuddy_cli_entries, _workbuddy_node

from .models import BRollOverlay, LiteClause, VideoSpan

VisionFn = Callable[[Path, str, list[dict[str, Any]], list[dict[str, Any]]], dict[str, Any]]
VerifyFn = Callable[[Path, str, dict[str, Any]], dict[str, Any]]

DEFAULT_VISION_MODELS = ("hy4.1-flash", "glm-5.3-flash")
MIN_BROLL_DURATION = 1.2
PREFERRED_BROLL_MIN_DURATION = 3.0
MAX_BROLL_DURATION = 8.0
MAX_A_SLOTS = 12
MAX_B_CANDIDATES = 16
MAX_HD_VERIFY_ATTEMPTS_PER_SLOT = 3
HD_FACE_HEIGHT_RATIO_LIMIT = 0.24
HD_FACE_AREA_RATIO_LIMIT = 0.095
MIN_BROLL_SPEED = 0.90
MAX_BROLL_SPEED = 1.15
MIN_OVERLAY_COVER = 0.50
LONG_STATIC_TALK_SECONDS = 15.0
ALLOWED_BROLL_POSTURES = ("standing_full", "standing_upper")
VALID_BROLL_POSTURES = (
    "standing_full",
    "standing_upper",
    "sitting",
    "chatting_or_phone",
    "holding_only",
    "occluded",
    "other",
)
_POSTURE_RANK = {"standing_full": 0, "standing_upper": 1}
_POSTURE_LABELS = {
    "standing_full": "站立全身展示",
    "standing_upper": "站立上身展示",
    "sitting": "坐姿画面",
    "chatting_or_phone": "聊天/看手机",
    "holding_only": "仅手持/衣架展示",
    "occluded": "画面遮挡",
    "other": "其他非站立展示",
}
_VALID_SAFE_MOUTH = ("none", "side", "partial")
_SHOWCASE_TOPIC_RE = re.compile(
    r"(?:版型|面料|材质|质感|显瘦|上身|垂感|工艺|细节|蕾丝|羊毛|插肩|肩|领|袖|腰|背|侧面|走动|搭配|穿|内搭|外套|颜色|克重|密度|门幅|纱线|钻|显白|显贵|修身|宽松|线条|廓形)"
)

_STRIPPED_OVERLAY_ENV_KEYS = (
    "ACC_PRODUCT_CONFIG_PATH",
    "ACC_PRODUCT_CONFIG_V3",
    "ACC_PRODUCT_CONFIG_V2",
    "ACC_PRODUCT_CONFIG",
)


@dataclass
class _BCandidate:
    bid: str
    source_path: str
    source_start: float
    source_end: float
    frames: list[Image.Image]
    signature: np.ndarray
    timeline_start: float = 0.0
    timeline_end: float = 0.0


def _extract_frames_pyav(video_path: str, timestamps: list[float]) -> list[Image.Image] | None:
    try:
        import av  # type: ignore
    except ImportError:
        return None
    frames: list[Image.Image] = []
    try:
        with av.open(video_path) as container:
            stream = next((s for s in container.streams if s.type == "video"), None)
            if stream is None or stream.time_base is None:
                return None
            tb = float(stream.time_base)
            for ts in timestamps:
                seek_pts = max(0, int(ts / tb))
                container.seek(seek_pts, stream=stream, backward=True, any_frame=False)
                picked = None
                for frame in container.decode(stream):
                    ft = float(frame.pts * tb) if frame.pts is not None else ts
                    picked = frame.to_image().convert("RGB")
                    if ft >= ts - 0.15:
                        break
                if picked is None:
                    return None
                frames.append(picked)
    except Exception:
        return None
    return frames if len(frames) == len(timestamps) else None


def _extract_frames_cv2(video_path: str, timestamps: list[float]) -> list[Image.Image] | None:
    try:
        import cv2  # type: ignore
    except ImportError:
        return None
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return None
    frames: list[Image.Image] = []
    try:
        for ts in timestamps:
            cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, ts * 1000.0))
            ok, bgr = cap.read()
            if not ok or bgr is None:
                return None
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            frames.append(Image.fromarray(rgb))
    finally:
        cap.release()
    return frames if len(frames) == len(timestamps) else None


def _extract_frames_ffmpeg(video_path: str, timestamps: list[float], workdir: Path) -> list[Image.Image] | None:
    frames: list[Image.Image] = []
    tmp_dir = workdir / "_ff_frames"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    for idx, ts in enumerate(timestamps):
        out = tmp_dir / f"f_{idx}_{int(ts * 1000)}.jpg"
        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{max(0.0, ts):.3f}",
            "-i",
            video_path,
            "-frames:v",
            "1",
            "-q:v",
            "4",
            str(out),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=15)
            if res.returncode != 0 or not out.is_file():
                return None
            with Image.open(out) as im:
                frames.append(im.convert("RGB"))
        except Exception:
            return None
        finally:
            out.unlink(missing_ok=True)
    return frames if len(frames) == len(timestamps) else None


def extract_three_frames(
    video_path: str,
    start_s: float,
    end_s: float,
    workdir: Path,
) -> list[Image.Image] | None:
    """抽取片段首/中/尾 3 帧：优先 PyAV，其次 OpenCV，最后降级 FFmpeg。"""
    if not video_path or not Path(video_path).is_file() or end_s <= start_s:
        return None
    dur = end_s - start_s
    timestamps = [
        start_s + dur * 0.15,
        start_s + dur * 0.50,
        start_s + dur * 0.85,
    ]
    for fn in (_extract_frames_pyav, _extract_frames_cv2):
        res = fn(video_path, timestamps)
        if res:
            return res
    return _extract_frames_ffmpeg(video_path, timestamps, workdir)


def _frame_metrics(image: Image.Image) -> tuple[float, float, np.ndarray]:
    small = image.convert("L").resize((64, 64))
    arr = np.asarray(small, dtype=np.float32)
    mean_luma = float(arr.mean())
    # 二阶差分近似拉普拉斯方差，检测严重模糊
    gx = np.diff(arr, axis=1)
    gy = np.diff(arr, axis=0)
    sharpness = float(gx.var() + gy.var())
    sig = np.asarray(image.convert("RGB").resize((24, 24)), dtype=np.float32)
    return mean_luma, sharpness, sig


def _is_usable_broll_frames(
    frames: list[Image.Image],
    seen_signatures: list[np.ndarray],
) -> tuple[bool, np.ndarray | None]:
    """过滤黑屏/过曝/严重模糊/跨切镜和近似重复 B-Roll 候选。"""
    if len(frames) < 3:
        return False, None
    sigs: list[np.ndarray] = []
    for img in frames:
        luma, sharp, sig = _frame_metrics(img)
        if luma < 18.0 or luma > 242.0:
            return False, None
        if sharp < 35.0:
            return False, None
        sigs.append(sig)
    # 跨切镜检测：首中尾帧间平均像素差过大说明包含硬切镜
    diff_01 = float(np.abs(sigs[0] - sigs[1]).mean())
    diff_12 = float(np.abs(sigs[1] - sigs[2]).mean())
    if diff_01 > 58.0 or diff_12 > 58.0:
        return False, None
    mid_sig = sigs[1]
    for prev_sig in seen_signatures:
        if float(np.abs(mid_sig - prev_sig).mean()) < 10.0:
            return False, None
    return True, mid_sig


def _interval_speech_stats(
    t0: float,
    t1: float,
    all_clauses: list[LiteClause],
) -> tuple[float, float]:
    """计算时间线区间 [t0, t1] 内的 ASR 语音时间占比与平均字速（字/秒）。"""
    dur = max(1e-3, t1 - t0)
    covered = 0.0
    chars = 0.0
    for c in all_clauses:
        if c.end <= t0:
            continue
        if c.start >= t1:
            break
        ov = min(t1, c.end) - max(t0, c.start)
        if ov <= 0:
            continue
        covered += ov
        c_dur = max(0.05, c.end - c.start)
        txt = "".join(ch for ch in (c.display_text or c.text) if not ch.isspace())
        chars += len(txt) * min(1.0, ov / c_dur)
    return min(1.0, covered / dur), chars / dur


def _interval_priority(
    interval: tuple[str, float, float, float, float],
    selected_timeline_ranges: list[tuple[float, float]],
    total_timeline_span: float,
    *,
    speech_ratio: float = 0.8,
    chars_per_sec: float = 4.0,
) -> float:
    """为未选区间打分：优先低语音/走秀空隙、3.0-8.0s、靠近高光口播时段，避免全挤在开头串品区。"""
    _, s0, s1, t0, t1 = interval
    dur = max(0.0, s1 - s0)
    t_mid = 0.5 * (t0 + t1)

    if PREFERRED_BROLL_MIN_DURATION <= dur <= MAX_BROLL_DURATION:
        dur_score = 3.0 - abs(dur - 5.2) * 0.12
    elif 2.0 <= dur < PREFERRED_BROLL_MIN_DURATION:
        dur_score = 1.5
    else:
        dur_score = 0.5

    prox_score = 0.0
    if selected_timeline_ranges:
        min_dist = min(
            0.0 if a <= t_mid <= b else min(abs(t_mid - a), abs(t_mid - b))
            for a, b in selected_timeline_ranges
        )
        prox_score = 2.0 / (1.0 + min_dist / 45.0)

    # 低语音占比 / 无密集口播加权（优先转身、走动、静音展示空隙）
    if speech_ratio < 0.15:
        speech_score = 2.2
    elif speech_ratio < 0.55 or chars_per_sec < 2.2:
        speech_score = 1.2
    elif chars_per_sec < 4.0:
        speech_score = 0.4
    elif speech_ratio > 0.85 and chars_per_sec >= 5.5:
        speech_score = -0.8
    else:
        speech_score = 0.0

    # 长素材（> 3 分钟）开头 20 秒常含切品/暖场，略降优先级（若靠近高光则无碍）
    intro_penalty = -0.8 if (total_timeline_span > 180.0 and t0 < 20.0 and prox_score < 1.2) else 0.0
    return dur_score + prox_score + speech_score + intro_penalty


def select_stratified_broll_intervals(
    all_clauses: list[LiteClause],
    selected_spans: list[VideoSpan],
    *,
    num_buckets: int = MAX_B_CANDIDATES,
) -> list[list[tuple[str, float, float, float, float]]]:
    """将全时间线未入选片段及无口播空隙合并并按全长均匀分层到 N 个时间桶，桶内优先低语音占比片段。"""
    ordered_all = sorted(all_clauses, key=lambda x: (x.start, x.id))
    selected_ids = {c.id for sp in selected_spans for c in sp.clauses}
    unselected = [c for c in ordered_all if c.id not in selected_ids]

    raw_intervals: list[tuple[str, float, float, float, float]] = []
    # 1. 优先收集子句之间的静音/走秀空隙（同源、同速、>= MIN_BROLL_DURATION）
    for prev_c, next_c in zip(ordered_all, ordered_all[1:]):
        if not prev_c.source_path or not next_c.source_path:
            continue
        if os.path.normcase(prev_c.source_path) != os.path.normcase(next_c.source_path):
            continue
        if abs(float(prev_c.speed or 1.0) - float(next_c.speed or 1.0)) > 1e-3:
            continue
        src_gap = next_c.source_start - prev_c.source_end
        tl_gap = next_c.start - prev_c.end
        if src_gap >= MIN_BROLL_DURATION and tl_gap >= MIN_BROLL_DURATION and src_gap <= 30.0:
            g_s0 = prev_c.source_end + 0.05
            g_s1 = min(next_c.source_start - 0.05, g_s0 + MAX_BROLL_DURATION)
            g_t0 = prev_c.end + 0.05
            g_t1 = min(next_c.start - 0.05, g_t0 + (g_s1 - g_s0) / max(float(prev_c.speed or 1.0), 1e-3))
            if g_s1 - g_s0 >= MIN_BROLL_DURATION and g_t1 > g_t0:
                raw_intervals.append((prev_c.source_path, g_s0, g_s1, g_t0, g_t1))

    # 2. 合并未入选口播子句区间
    clause_intervals: list[tuple[str, float, float, float, float]] = []
    for c in unselected:
        if not c.source_path or c.source_end <= c.source_start:
            continue
        if (
            clause_intervals
            and os.path.normcase(clause_intervals[-1][0]) == os.path.normcase(c.source_path)
            and -0.06 <= c.source_start - clause_intervals[-1][2] <= 0.4
            and (max(clause_intervals[-1][2], c.source_end) - clause_intervals[-1][1]) <= MAX_BROLL_DURATION
        ):
            clause_intervals[-1] = (
                clause_intervals[-1][0],
                clause_intervals[-1][1],
                max(clause_intervals[-1][2], c.source_end),
                clause_intervals[-1][3],
                max(clause_intervals[-1][4], c.end),
            )
        else:
            clause_intervals.append((c.source_path, c.source_start, c.source_end, c.start, c.end))

    raw_intervals.extend(clause_intervals)

    valid_intervals: list[tuple[str, float, float, float, float]] = []
    for src, s0, s1, t0, t1 in raw_intervals:
        dur = s1 - s0
        if dur < MIN_BROLL_DURATION:
            continue
        if dur > MAX_BROLL_DURATION:
            s1 = s0 + MAX_BROLL_DURATION
            t1 = min(t1, t0 + MAX_BROLL_DURATION)
        valid_intervals.append((src, s0, s1, t0, t1))

    if not valid_intervals:
        return []

    selected_tl_ranges = [(sp.timeline_start, sp.timeline_end) for sp in selected_spans]
    t_min = min(iv[3] for iv in valid_intervals)
    t_max = max(iv[4] for iv in valid_intervals)
    total_span = max(0.0, t_max - t_min)

    n_buckets = max(1, min(int(num_buckets), len(valid_intervals)))
    buckets: list[list[tuple[str, float, float, float, float]]] = [[] for _ in range(n_buckets)]
    if total_span <= 1e-3 or n_buckets == 1:
        buckets[0].extend(valid_intervals)
    else:
        for iv in valid_intervals:
            t_mid = 0.5 * (iv[3] + iv[4])
            b_idx = int(((t_mid - t_min) / total_span) * n_buckets)
            b_idx = max(0, min(n_buckets - 1, b_idx))
            buckets[b_idx].append(iv)

    def _score(iv: tuple[str, float, float, float, float]) -> float:
        sp_ratio, cps = _interval_speech_stats(iv[3], iv[4], ordered_all)
        return _interval_priority(
            iv,
            selected_tl_ranges,
            total_span,
            speech_ratio=sp_ratio,
            chars_per_sec=cps,
        )

    for bucket in buckets:
        bucket.sort(key=_score, reverse=True)
    return buckets


def collect_broll_candidates(
    all_clauses: list[LiteClause],
    selected_spans: list[VideoSpan],
    workdir: Path,
    *,
    max_candidates: int = MAX_B_CANDIDATES,
) -> list[_BCandidate]:
    """全时间线均匀分层采样未入选片段并抽取高质量 B-Roll 候选池（B1..B16）。"""
    buckets = select_stratified_broll_intervals(
        all_clauses,
        selected_spans,
        num_buckets=max_candidates,
    )
    if not buckets:
        return []

    picked_raw: list[tuple[tuple[str, float, float, float, float], list[Image.Image], np.ndarray]] = []
    seen_sigs: list[np.ndarray] = []
    tried_keys: set[tuple[str, float, float]] = set()
    max_tries_per_bucket_pass1 = 5

    def _try_interval(iv: tuple[str, float, float, float, float]) -> bool:
        src, s0, s1, _, _ = iv
        key = (os.path.normcase(src), round(s0, 3), round(s1, 3))
        if key in tried_keys:
            return False
        tried_keys.add(key)
        frames = extract_three_frames(src, s0, s1, workdir)
        if not frames:
            return False
        ok, sig = _is_usable_broll_frames(frames, seen_sigs)
        if not ok or sig is None:
            return False
        seen_sigs.append(sig)
        picked_raw.append((iv, frames, sig))
        return True

    # Pass 1：每个时间桶均匀抽 1 条最优清晰候选，保证覆盖 35-57 分钟全长
    for bucket in buckets:
        if len(picked_raw) >= max_candidates:
            break
        tries = 0
        for iv in bucket:
            if tries >= max_tries_per_bucket_pass1:
                break
            tries += 1
            if _try_interval(iv):
                break

    # Pass 2：若部分桶为空或未通过画质筛查，按时间桶轮询补齐至 max_candidates
    if len(picked_raw) < max_candidates:
        bucket_ptrs = [0] * len(buckets)
        while len(picked_raw) < max_candidates:
            progressed = False
            for b_idx, bucket in enumerate(buckets):
                if len(picked_raw) >= max_candidates:
                    break
                while bucket_ptrs[b_idx] < len(bucket):
                    iv = bucket[bucket_ptrs[b_idx]]
                    bucket_ptrs[b_idx] += 1
                    progressed = True
                    if _try_interval(iv):
                        break
            if not progressed:
                break

    # 按时间线顺序编号 B1..Bm，方便模型与人工审查
    picked_raw.sort(key=lambda item: (item[0][3], item[0][1]))
    candidates: list[_BCandidate] = []
    for idx, (iv, frames, sig) in enumerate(picked_raw, start=1):
        src, s0, s1, t0, t1 = iv
        candidates.append(
            _BCandidate(
                bid=f"B{idx}",
                source_path=src,
                source_start=round(s0, 3),
                source_end=round(s1, 3),
                frames=frames,
                signature=sig,
                timeline_start=round(t0, 3),
                timeline_end=round(t1, 3),
            )
        )
    return candidates


def build_broll_hd_strip(
    frames: list[Image.Image],
    output_path: Path,
    *,
    label: str = "",
    frame_size: tuple[int, int] = (360, 640),
) -> Path:
    """将单条拟采纳 B-Roll 的首/中/尾 3 帧横拼为高清 3 联大图（默认 1080x640），供单条严审嘴型与全身姿态。"""
    fw, fh = frame_size
    header_h = 34
    canvas_w = fw * 3
    canvas_h = header_h + fh
    canvas = Image.new("RGB", (canvas_w, canvas_h), (20, 22, 28))
    draw = ImageDraw.Draw(canvas)
    resample = getattr(Image, "Resampling", Image).LANCZOS

    draw.rectangle([0, 0, canvas_w, header_h], fill=(38, 62, 108))
    title = f"HD VERIFY {label} | LEFT: START(15%)  |  CENTER: MID(50%)  |  RIGHT: END(85%)".strip()
    draw.text((14, 10), title, fill=(255, 255, 255))

    for idx, frame in enumerate(frames[:3]):
        resized = frame.convert("RGB").resize((fw, fh), resample)
        canvas.paste(resized, (idx * fw, header_h))
        if idx > 0:
            draw.line([(idx * fw, header_h), (idx * fw, canvas_h)], fill=(235, 195, 70), width=2)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path, format="JPEG", quality=92)
    return output_path


def detect_closeup_face_guard(
    frames: list[Image.Image],
    *,
    max_height_ratio: float = HD_FACE_HEIGHT_RATIO_LIMIT,
    max_area_ratio: float = HD_FACE_AREA_RATIO_LIMIT,
) -> dict[str, Any]:
    """轻量可选的物理近景大头正脸防线：依赖 OpenCV Haar 级联，缺失或异常时优雅跳过不报错。"""
    result: dict[str, Any] = {
        "available": False,
        "flagged": False,
        "max_face_height_ratio": 0.0,
        "max_face_area_ratio": 0.0,
        "detected_frames": 0,
        "reason": "",
    }
    try:
        import cv2  # type: ignore
    except ImportError:
        return result

    try:
        cascade_path = os.path.join(cv2.data.haarcascades, "haarcascade_frontalface_default.xml")
        if not os.path.isfile(cascade_path):
            return result
        detector = cv2.CascadeClassifier(cascade_path)
        if detector.empty():
            return result
        result["available"] = True
    except Exception:
        return result

    max_h = 0.0
    max_a = 0.0
    det_frames = 0
    for img in frames[:3]:
        try:
            rgb = np.asarray(img.convert("RGB"))
            ih, iw = rgb.shape[:2]
            if ih <= 0 or iw <= 0:
                continue
            scale = min(1.0, 480.0 / float(max(ih, iw)))
            gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
            if scale < 1.0:
                gray = cv2.resize(gray, (max(32, int(iw * scale)), max(32, int(ih * scale))))
            gh, gw = gray.shape[:2]
            faces = detector.detectMultiScale(
                gray,
                scaleFactor=1.12,
                minNeighbors=5,
                minSize=(max(24, int(gw * 0.12)), max(24, int(gw * 0.12))),
            )
            if len(faces) == 0:
                continue
            det_frames += 1
            for (_, _, fw_box, fh_box) in faces:
                hr = float(fh_box) / float(gh)
                ar = float(fw_box * fh_box) / float(gw * gh)
                if hr > max_h:
                    max_h = hr
                if ar > max_a:
                    max_a = ar
        except Exception:
            continue

    result["max_face_height_ratio"] = round(max_h, 4)
    result["max_face_area_ratio"] = round(max_a, 4)
    result["detected_frames"] = det_frames
    if max_h >= max_height_ratio or max_a >= max_area_ratio:
        result["flagged"] = True
        result["reason"] = (
            f"物理近景正脸拦截（正脸高度占比 {max_h:.1%} / 面积占比 {max_a:.1%}，"
            "属近景大头口播镜头，非站立展示空镜）"
        )
    return result


def build_ab_collage(
    a_rows: list[tuple[str, list[Image.Image]]],
    b_rows: list[tuple[str, list[Image.Image]]],
    output_path: Path,
    *,
    thumb_size: tuple[int, int] = (180, 320),
) -> Path:
    """将 A 区（上半区）与 B 区（下半区）拼成 1 张高清晰度上下合并带编号缩略图。"""
    tw, th = thumb_size
    pad = 10
    label_w = 62
    banner_h = 34
    row_h = th + pad
    cols = 3
    canvas_w = label_w + cols * (tw + pad) + pad
    a_height = banner_h + max(1, len(a_rows)) * row_h
    b_height = banner_h + max(1, len(b_rows)) * row_h
    divider_h = 14
    canvas_h = a_height + divider_h + b_height + pad

    canvas = Image.new("RGB", (canvas_w, canvas_h), (24, 24, 28))
    draw = ImageDraw.Draw(canvas)
    resample = getattr(Image, "Resampling", Image).LANCZOS

    def _draw_section(title: str, rows: list[tuple[str, list[Image.Image]]], y_offset: int, accent: tuple[int, int, int]) -> None:
        draw.rectangle([0, y_offset, canvas_w, y_offset + banner_h], fill=accent)
        draw.text((12, y_offset + 10), title, fill=(255, 255, 255))
        cur_y = y_offset + banner_h + 4
        for slot_id, frames in rows:
            draw.rectangle([4, cur_y, label_w - 4, cur_y + th], fill=(42, 42, 48))
            draw.text((14, cur_y + th // 2 - 6), slot_id, fill=(255, 230, 120))
            for idx, frame in enumerate(frames[:3]):
                resized = frame.resize((tw, th), resample)
                x = label_w + idx * (tw + pad)
                canvas.paste(resized, (x, cur_y))
            cur_y += row_h

    _draw_section("TOP: A-ROLL (SPEAKING SEGMENTS A1..An)", a_rows, 0, (48, 86, 148))
    draw.rectangle([0, a_height, canvas_w, a_height + divider_h], fill=(220, 180, 50))
    _draw_section("BOTTOM: B-ROLL CANDIDATES (CHECK WEARING MAIN GARMENT + STANDING POSTURE)", b_rows, a_height + divider_h, (46, 125, 92))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path, format="JPEG", quality=88)
    return output_path


def build_workbuddy_vision_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """构造 WorkBuddy 视觉调用环境：绝不传会破坏内置 Read 工具的 stripped runtime overlay！"""
    env = dict(os.environ if base_env is None else base_env)
    for key in _STRIPPED_OVERLAY_ENV_KEYS:
        env.pop(key, None)
    env["NO_COLOR"] = "1"
    return env


def build_workbuddy_vision_command(
    executable: Path,
    *,
    model: str,
    image_dir: Path,
) -> list[str]:
    """构造显式启用 Read 工具的 WorkBuddy CLI 视觉命令。"""
    if sys.platform == "win32" and not executable.suffix:
        prefix = [
            _workbuddy_node(),
            "-e",
            "setInterval(() => {}, 1000); require(process.argv[1]);",
            str(executable),
        ]
    else:
        prefix = [str(executable)]
    return [
        *prefix,
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "-p",
        "--output-format",
        "json",
        "--model",
        model,
        "--max-turns",
        "4",
        "--tools",
        "Read",
        "--add-dir",
        str(image_dir.resolve()),
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
    ]


def _extract_json_from_text(
    raw: str,
    *,
    required_any_keys: tuple[str, ...] = ("a_slots", "b_candidates"),
) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict) and any(k in parsed for k in required_any_keys):
            return parsed
        if isinstance(parsed, dict):
            # 递归查找 WorkBuddy JSON envelope 中的 result 文本
            for key in ("result", "content", "message", "text", "output"):
                val = parsed.get(key)
                if isinstance(val, str):
                    inner = _extract_json_from_text(val, required_any_keys=required_any_keys)
                    if inner:
                        return inner
                elif isinstance(val, list):
                    for item in reversed(val):
                        if isinstance(item, dict):
                            inner = _extract_json_from_text(
                                json.dumps(item, ensure_ascii=False),
                                required_any_keys=required_any_keys,
                            )
                            if inner:
                                return inner
        elif isinstance(parsed, list):
            for item in reversed(parsed):
                inner = _extract_json_from_text(
                    json.dumps(item, ensure_ascii=False),
                    required_any_keys=required_any_keys,
                )
                if inner:
                    return inner
    except ValueError:
        pass
    for key in required_any_keys:
        match = re.search(rf"\{{[\s\S]*\"{re.escape(key)}\"[\s\S]*\}}", text)
        if match:
            try:
                obj = json.loads(match.group(0))
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue
    return None


def _call_workbuddy_vision(
    collage_path: Path,
    prompt: str,
    *,
    models: tuple[str, ...] = DEFAULT_VISION_MODELS,
    timeout: int = 180,
    required_any_keys: tuple[str, ...] = ("a_slots", "b_candidates"),
) -> tuple[dict[str, Any] | None, str]:
    entry = next((p for p in _workbuddy_cli_entries() if p.is_file()), None)
    if entry is None:
        return None, "未找到 WorkBuddy CLI"
    env = build_workbuddy_vision_env()
    stdin_text = f"{prompt}\n\n请先使用 Read 工具查看该图片文件（仅需读 1 次）：\n{collage_path.resolve()}"
    last_err = ""
    for model in models:
        cmd = build_workbuddy_vision_command(entry, model=model, image_dir=collage_path.parent)
        try:
            res = subprocess.run(
                cmd,
                input=stdin_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(collage_path.parent),
                env=env,
                timeout=timeout,
            )
            if res.returncode == 0:
                parsed = _extract_json_from_text(res.stdout, required_any_keys=required_any_keys)
                if parsed:
                    return parsed, f"workbuddy:{model}"
            last_err = f"{model} 返回码 {res.returncode}: {(res.stderr or res.stdout)[-240:]}"
        except (OSError, subprocess.SubprocessError) as exc:
            last_err = f"{model} 异常: {exc}"
    return None, last_err


def _call_codex_vision(
    collage_path: Path,
    prompt: str,
    *,
    timeout: int = 180,
    required_any_keys: tuple[str, ...] = ("a_slots", "b_candidates"),
) -> tuple[dict[str, Any] | None, str]:
    codex = shutil.which("codex")
    if not codex:
        return None, "未找到 Codex CLI"
    cmd = [codex, "exec", "--image", str(collage_path.resolve()), prompt]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(collage_path.parent),
            timeout=timeout,
        )
        if res.returncode == 0:
            parsed = _extract_json_from_text(res.stdout, required_any_keys=required_any_keys)
            if parsed:
                return parsed, "codex"
        return None, f"codex 返回码 {res.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"codex 异常: {exc}"


def _span_talks_about_showcase(sp: VideoSpan) -> bool:
    text = "".join(c.display_text for c in sp.clauses)
    return bool(_SHOWCASE_TOPIC_RE.search(text))


def _find_long_static_showcase_slots(
    a_spans: list[VideoSpan],
    bad_a: dict[str, str],
) -> dict[str, str]:
    """识别单调静态纯口播 >15s 且正在讲版型/面料/上身效果的可垫镜槽位。"""
    eligible: dict[str, str] = {}
    run_dur = 0.0
    run_spans: list[VideoSpan] = []

    def _flush_run() -> None:
        nonlocal run_dur, run_spans
        if run_dur > LONG_STATIC_TALK_SECONDS and run_spans:
            # 优先挑单段 >15s 的讲版型/面料/上身效果槽位；否则挑该长连续口播中最长且讲展示卖点的槽位（>=4s）
            direct_long = [
                sp for sp in run_spans
                if sp.target_duration > LONG_STATIC_TALK_SECONDS and _span_talks_about_showcase(sp)
            ]
            if direct_long:
                for sp in direct_long:
                    eligible[sp.span_id] = f"单调静态纯口播超{sp.target_duration:.1f}s，插入同款无口型展示空镜提节奏"
            else:
                showcase_cands = [
                    sp for sp in run_spans
                    if sp.target_duration >= 4.0 and _span_talks_about_showcase(sp)
                ]
                if showcase_cands:
                    best = max(showcase_cands, key=lambda sp: sp.target_duration)
                    eligible[best.span_id] = f"连续静态口播超{run_dur:.1f}s，于卖点展示段插入同款无口型空镜"
        run_dur = 0.0
        run_spans = []

    for sp in a_spans:
        if sp.span_id in bad_a:
            _flush_run()
            continue
        run_dur += sp.target_duration
        run_spans.append(sp)
    _flush_run()
    return eligible


def _collect_approved_b_candidates(
    vision_result: dict[str, Any],
    b_candidates: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """解析一审视觉结果并执行四重硬门禁，返回 (approved_b_by_id, warnings)。"""
    warnings: list[str] = []
    b_by_id = {b["id"]: b for b in b_candidates}
    approved_b: dict[str, dict[str, Any]] = {}
    for item in vision_result.get("b_candidates") or []:
        if not isinstance(item, dict):
            continue
        bid = str(item.get("id") or "")
        if bid not in b_by_id:
            continue
        wearing_main = item.get("wearing_main_garment") is True
        same_prod = item.get("same_product_same_color") is True
        posture = str(item.get("posture") or "other").strip().lower()
        mouth = str(item.get("mouth_visibility") or "clear").strip().lower()
        if not wearing_main:
            warnings.append(f"拒绝垫镜 {bid}：主播未上身穿着主品衣服")
            continue
        if not same_prod:
            warnings.append(f"拒绝垫镜 {bid}：非同款同色（防串品）")
            continue
        if posture not in ALLOWED_BROLL_POSTURES:
            label = _POSTURE_LABELS.get(posture, posture or "unknown")
            warnings.append(f"拒绝垫镜 {bid}：姿态不合格（{posture}/{label}，仅允许站立全身或站立上身展示）")
            continue
        if mouth not in _VALID_SAFE_MOUTH:
            warnings.append(f"拒绝垫镜 {bid}：嘴部清晰可见（防假口型）")
            continue
        approved_b[bid] = {
            **b_by_id[bid],
            "wearing_main_garment": True,
            "posture": posture,
            "mouth_visibility": mouth,
            "visual_tag": str(item.get("visual_tag") or "站立上身展示"),
        }
    return approved_b, warnings


def _build_overlay_for_pair(
    sp: VideoSpan,
    cand: dict[str, Any],
    *,
    overlay_id: str,
    reason: str,
    is_static_cutaway: bool,
) -> BRollOverlay | None:
    """根据目标 A 槽位与合格 B 候选计算精确时长/倍速对齐并构造 BRollOverlay。"""
    b_src = cand["source_path"]
    b_start = float(cand["source_start"])
    b_end = float(cand["source_end"])
    b_dur = b_end - b_start
    a_dur = sp.target_duration
    if a_dur < MIN_OVERLAY_COVER or b_dur < MIN_OVERLAY_COVER:
        return None

    if is_static_cutaway and a_dur > b_dur * 1.35:
        speed = 1.0
        cov_dur = min(b_dur, MAX_BROLL_DURATION, max(3.0, a_dur * 0.42))
        use_end = min(b_end, b_start + cov_dur)
        cov_dur = use_end - b_start
        if cov_dur < MIN_OVERLAY_COVER:
            return None
        offset = min(3.0, max(0.5, (a_dur - cov_dur) * 0.5))
        cov_start = sp.target_start + offset
        cov_end = min(sp.target_end, cov_start + cov_dur)
    else:
        cov_start = sp.target_start
        ratio = b_dur / a_dur
        if MIN_BROLL_SPEED <= ratio <= MAX_BROLL_SPEED:
            speed = round(ratio, 4)
            use_end = b_end
            cov_end = sp.target_end
        elif b_dur > a_dur * MAX_BROLL_SPEED:
            speed = 1.0
            use_end = b_start + a_dur
            cov_end = sp.target_end
        else:
            speed = MIN_BROLL_SPEED
            cov_dur = b_dur / speed
            if cov_dur < MIN_OVERLAY_COVER:
                return None
            use_end = b_end
            cov_end = min(sp.target_end, sp.target_start + cov_dur)

    return BRollOverlay(
        overlay_id=overlay_id,
        target_start=round(cov_start, 3),
        target_end=round(cov_end, 3),
        source_path=b_src,
        source_start=round(b_start, 3),
        source_end=round(use_end, 3),
        speed=speed,
        reason=reason,
        visual_tag=str(cand.get("visual_tag") or "站立上身展示"),
        a_slot_id=sp.span_id,
        b_candidate_id=str(cand["id"]),
    )


def verify_broll_candidate_hd(
    cand: dict[str, Any],
    workdir: Path,
    *,
    main_product: str = "",
    frames: list[Image.Image] | None = None,
    verify_fn: VerifyFn | None = None,
    models: tuple[str, ...] = DEFAULT_VISION_MODELS,
    use_face_guard: bool = True,
) -> dict[str, Any]:
    """对单条拟采纳 B-Roll 抽取高清 3 联大图（1080x640）并执行严格单条二审。"""
    bid = str(cand.get("id") or "B?")
    hd_dir = Path(workdir) / "hd_verify"
    hd_dir.mkdir(parents=True, exist_ok=True)

    use_frames = frames
    if not use_frames or len(use_frames) < 3:
        use_frames = extract_three_frames(
            str(cand.get("source_path") or ""),
            float(cand.get("source_start") or 0.0),
            float(cand.get("source_end") or 0.0),
            hd_dir,
        )
    if not use_frames or len(use_frames) < 3:
        return {
            "b_id": bid,
            "passed": False,
            "engine": "frame_extract_failed",
            "strip_path": None,
            "face_guard": {"available": False, "flagged": False},
            "rejected_reason": "高清二审抽帧失败，宁缺毋滥放弃该候选",
            "raw_result": None,
        }

    strip_path = build_broll_hd_strip(use_frames, hd_dir / f"hd_{bid}.jpg", label=bid)
    face_guard = detect_closeup_face_guard(use_frames) if use_face_guard else {"available": False, "flagged": False}
    if face_guard.get("flagged"):
        return {
            "b_id": bid,
            "passed": False,
            "engine": "face_guard",
            "strip_path": str(strip_path),
            "face_guard": face_guard,
            "rejected_reason": str(face_guard.get("reason") or "物理近景大头正脸拦截"),
            "raw_result": None,
        }

    prompt = (
        f"你是女装短视频静音空镜（B-Roll）高清复审质检员（当前主品：{main_product or '主推女装'}）。\n"
        f"请仔细查看候选 {bid} 的高清 3 联大图（从左到右依次为该片段 15% 开头 / 50% 中段 / 85% 结尾，单帧 360x640，清晰可见脸部嘴型与人物姿态），"
        "严格逐项核验并仅返回严格 JSON：\n"
        '{"passed":true|false,"wearing_main_garment":true|false,"same_product_same_color":true|false,'
        '"posture":"standing_full"|"standing_upper"|"closeup_face"|"leaning_or_crouching"|"sitting"|"chatting_or_phone"|"holding_only"|"occluded"|"other",'
        '"mouth_visibility":"none"|"side"|"partial"|"clear",'
        '"mouth_open_talking":true|false,"extra_garment_or_hanger":true|false,"reason":"简短具体视觉依据"}\n'
        "【三条一票否决硬标准（只要任意 1 帧违反，passed 必须为 false）】\n"
        "1. 姿态必须为站立全身（standing_full）或清晰站立上身展示（standing_upper）：\n"
        "   - 若出现近景大头特写（头部占画面明显比例、仅见肩膀以上，请标 closeup_face）、俯身/弯腰/抬腿搭凳凑近镜头（请标 leaning_or_crouching）、坐姿（sitting）、看手机闲聊（chatting_or_phone）、仅手持衣架（holding_only）或遮挡，一律不通过！\n"
        "2. 3 帧全程必须穿着同一件主品（wearing_main_garment=true 且 same_product_same_color=true），且画面中不得举起衣架或其他衣服干扰主体（若有，extra_garment_or_hanger 必须为 true）。\n"
        "3. 静音空镜严禁中近景正面清晰开口讲话：请区分景别严格判断——\n"
        "   - 若为中近景/上半身（脸部较大、清晰可见五官与唇齿），任意 1 帧嘴巴张开/露齿说话，必须标 mouth_visibility=\"clear\"、mouth_open_talking=true、passed=false！\n"
        "   - 若为远景站立全身展示（standing_full，主播从头到脚或大腿以下完整入镜、脸部在整幅画面中占比极小，主要展示整体穿搭廓形与走动转身），且无俯身/坐姿/衣架串品干扰，轻微远景嘴部微动不会造成明显假口型违和，可标 mouth_visibility=\"partial\"（或 \"side\"/\"none\"）、mouth_open_talking=false、passed=true。"
    )

    hd_keys = ("passed", "posture", "mouth_visibility", "mouth_open_talking")
    raw: dict[str, Any] | None = None
    engine = "none"
    if verify_fn is not None:
        raw = verify_fn(strip_path, prompt, cand)
        engine = "injected"
    else:
        raw, info = _call_workbuddy_vision(strip_path, prompt, models=models, required_any_keys=hd_keys)
        if raw is not None:
            engine = info
        else:
            raw, codex_info = _call_codex_vision(strip_path, prompt, required_any_keys=hd_keys)
            if raw is not None:
                engine = codex_info
            else:
                return {
                    "b_id": bid,
                    "passed": False,
                    "engine": "unavailable",
                    "strip_path": str(strip_path),
                    "face_guard": face_guard,
                    "rejected_reason": f"高清二审视觉模型不可用（{info} / {codex_info}），宁缺毋滥放弃",
                    "raw_result": None,
                }

    if not isinstance(raw, dict):
        return {
            "b_id": bid,
            "passed": False,
            "engine": engine,
            "strip_path": str(strip_path),
            "face_guard": face_guard,
            "rejected_reason": "高清二审返回非 JSON 结果，宁缺毋滥放弃",
            "raw_result": None,
        }

    reasons: list[str] = []
    wearing_ok = raw.get("wearing_main_garment") is True
    same_ok = raw.get("same_product_same_color") is True
    posture = str(raw.get("posture") or "other").strip().lower()
    mouth = str(raw.get("mouth_visibility") or "clear").strip().lower()
    mouth_talking = raw.get("mouth_open_talking") is True
    extra_hanger = raw.get("extra_garment_or_hanger") is True
    model_passed = raw.get("passed") is True
    model_reason = str(raw.get("reason") or "").strip()

    if not wearing_ok:
        reasons.append("未全程穿着主品")
    if not same_ok:
        reasons.append("非同款同色")
    if posture not in ALLOWED_BROLL_POSTURES:
        reasons.append(f"姿态不合格({posture})")
    if mouth not in _VALID_SAFE_MOUTH:
        reasons.append("嘴部清晰可见(clear)")
    if mouth_talking:
        reasons.append("检测到明显张嘴说话")
    if extra_hanger:
        reasons.append("画面出现衣架或其他衣服干扰")
    if not model_passed and not reasons:
        reasons.append(model_reason or "模型综合复审不通过")

    passed = len(reasons) == 0
    rejected_reason = ""
    if not passed:
        rejected_reason = "；".join(reasons)
        if model_reason and model_reason not in rejected_reason:
            rejected_reason = f"{rejected_reason}（{model_reason}）"

    return {
        "b_id": bid,
        "passed": passed,
        "engine": engine,
        "strip_path": str(strip_path),
        "face_guard": face_guard,
        "posture": posture,
        "mouth_visibility": mouth,
        "mouth_open_talking": mouth_talking,
        "extra_garment_or_hanger": extra_hanger,
        "rejected_reason": rejected_reason,
        "raw_result": raw,
    }


def verify_and_refine_overlays(
    proposed_overlays: list[BRollOverlay],
    vision_result: dict[str, Any],
    a_spans: list[VideoSpan],
    b_candidates: list[dict[str, Any]],
    workdir: Path,
    *,
    main_product: str = "",
    frames_by_bid: dict[str, list[Image.Image]] | None = None,
    verify_fn: VerifyFn | None = None,
    models: tuple[str, ...] = DEFAULT_VISION_MODELS,
    max_attempts_per_slot: int = MAX_HD_VERIFY_ATTEMPTS_PER_SLOT,
    use_face_guard: bool = True,
) -> tuple[list[BRollOverlay], list[dict[str, Any]], list[str], list[str]]:
    """对一审拟采纳的 B-Roll 逐条执行高清 3 联帧二审，失败自动按优先级顺延替补，全败则宁缺毋滥放弃。"""
    if not proposed_overlays:
        return [], [], [], []

    span_by_id = {sp.span_id: sp for sp in a_spans}
    approved_b, _ = _collect_approved_b_candidates(vision_result, b_candidates)
    bad_a_ids = {
        str(item.get("id") or "")
        for item in (vision_result.get("a_slots") or [])
        if isinstance(item, dict) and str(item.get("quality") or "good").strip().lower() == "bad"
    }
    mouth_rank = {"none": 0, "side": 1, "partial": 2}
    ordered_pool = sorted(
        approved_b.keys(),
        key=lambda bid: (
            _POSTURE_RANK.get(approved_b[bid]["posture"], 9),
            mouth_rank.get(approved_b[bid]["mouth_visibility"], 9),
            bid,
        ),
    )

    accepted_b: set[str] = set()
    rejected_b: set[str] = set()
    used_ranges: list[tuple[str, float, float]] = []
    final_overlays: list[BRollOverlay] = []
    diagnostics: list[dict[str, Any]] = []
    warnings: list[str] = []

    def _overlaps_used(src: str, s0: float, s1: float) -> bool:
        norm = os.path.normcase(src)
        return any(
            os.path.normcase(u_src) == norm and not (s1 <= u0 or s0 >= u1)
            for u_src, u0, u1 in used_ranges
        )

    for ov in proposed_overlays:
        aid = ov.a_slot_id
        orig_bid = ov.b_candidate_id
        sp = span_by_id.get(aid)
        if sp is None:
            continue
        is_static_cutaway = aid not in bad_a_ids

        # 构建本槽位的候选尝试队列：首选一审拟采纳项，随后按 standing_full > standing_upper、none > side 顺延替补
        # 注意：本地零成本 face_guard 拦截不消耗视觉模型复检配额，最多调用 max_attempts_per_slot 次视觉模型
        fallback_bids = [
            bid for bid in ordered_pool
            if bid != orig_bid
            and bid not in accepted_b
            and bid not in rejected_b
            and (not is_static_cutaway or approved_b[bid]["mouth_visibility"] in ("none", "side"))
        ]
        try_queue: list[str] = []
        if orig_bid in approved_b and orig_bid not in accepted_b and orig_bid not in rejected_b:
            try_queue.append(orig_bid)
        try_queue.extend(fallback_bids)

        slot_diag: dict[str, Any] = {
            "a_slot_id": aid,
            "original_b_id": orig_bid,
            "passed": False,
            "final_b_id": None,
            "swapped_to": None,
            "rejected_reason": None,
            "attempts": [],
        }

        vision_calls = 0
        max_vision_calls = max(1, int(max_attempts_per_slot))
        for cand_bid in try_queue:
            if vision_calls >= max_vision_calls:
                break
            cand = approved_b[cand_bid]
            candidate_ov = (
                ov
                if cand_bid == orig_bid
                else _build_overlay_for_pair(
                    sp,
                    cand,
                    overlay_id=ov.overlay_id,
                    reason=ov.reason,
                    is_static_cutaway=is_static_cutaway,
                )
            )
            if candidate_ov is None:
                continue
            if _overlaps_used(candidate_ov.source_path, candidate_ov.source_start, candidate_ov.source_end):
                continue

            # 复用已抽帧（若完整区间一致）或按实际裁切区间抽取高清帧
            cand_frames = (frames_by_bid or {}).get(cand_bid)
            if (
                cand_frames is None
                or abs(candidate_ov.source_end - float(cand["source_end"])) > 0.25
            ):
                fresh_frames = extract_three_frames(
                    candidate_ov.source_path,
                    candidate_ov.source_start,
                    candidate_ov.source_end,
                    Path(workdir) / "hd_verify",
                )
                if fresh_frames:
                    cand_frames = fresh_frames

            verify_cand = {
                **cand,
                "source_start": candidate_ov.source_start,
                "source_end": candidate_ov.source_end,
            }
            vres = verify_broll_candidate_hd(
                verify_cand,
                workdir,
                main_product=main_product,
                frames=cand_frames,
                verify_fn=verify_fn,
                models=models,
                use_face_guard=use_face_guard,
            )
            if vres["engine"] != "face_guard":
                vision_calls += 1
            slot_diag["attempts"].append(
                {
                    "b_id": cand_bid,
                    "passed": vres["passed"],
                    "engine": vres["engine"],
                    "posture": vres.get("posture"),
                    "mouth_visibility": vres.get("mouth_visibility"),
                    "rejected_reason": vres.get("rejected_reason") or None,
                    "strip_path": vres.get("strip_path"),
                    "face_guard": vres.get("face_guard"),
                }
            )
            if vres["passed"]:
                final_overlays.append(candidate_ov)
                accepted_b.add(cand_bid)
                used_ranges.append((candidate_ov.source_path, candidate_ov.source_start, candidate_ov.source_end))
                slot_diag["passed"] = True
                slot_diag["final_b_id"] = cand_bid
                if cand_bid != orig_bid:
                    slot_diag["swapped_to"] = cand_bid
                    warnings.append(
                        f"高清二审替补成功（{aid}）：原候选 {orig_bid} 未通过，已自动顺延替换为 {cand_bid}"
                    )
                break
            else:
                rejected_b.add(cand_bid)
                reason_txt = vres.get("rejected_reason") or "未通过高清二审"
                if slot_diag["rejected_reason"] is None:
                    slot_diag["rejected_reason"] = reason_txt
                warnings.append(f"高清二审拒绝 {cand_bid}（槽位 {aid}）：{reason_txt}")

        if not slot_diag["passed"]:
            warnings.append(f"槽位 {aid} 拟采纳垫镜均未通过高清二审，宁缺毋滥保留原 A 镜头")
        diagnostics.append(slot_diag)

    final_overlays.sort(key=lambda o: o.target_start)
    for idx, item in enumerate(final_overlays, start=1):
        item.overlay_id = f"BR{idx}"
    return final_overlays, diagnostics, warnings, sorted(rejected_b)


def validate_and_build_overlays(
    vision_result: dict[str, Any],
    a_spans: list[VideoSpan],
    b_candidates: list[dict[str, Any]],
) -> tuple[list[BRollOverlay], list[str]]:
    """对视觉模型输出执行严格防翻车硬校验，生成合法静音 B-Roll 覆画列表。"""
    span_by_id = {sp.span_id: sp for sp in a_spans}

    # 1. 解析并硬校验 B-Roll 候选（四重铁律硬拒：未上身穿着主品必拒、非同款同色必拒、非站立姿态必拒、嘴部清晰可见必拒）
    approved_b, warnings = _collect_approved_b_candidates(vision_result, b_candidates)

    # 2. 筛选画面评为 bad 的 A 槽位 + 单调静态纯口播 >15s 且讲版型/面料/上身效果的槽位
    bad_a: dict[str, str] = {}
    for item in vision_result.get("a_slots") or []:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("id") or "")
        if aid not in span_by_id:
            continue
        quality = str(item.get("quality") or "good").strip().lower()
        if quality == "bad":
            bad_a[aid] = str(item.get("reason") or "画面不佳")

    long_static_a = _find_long_static_showcase_slots(a_spans, bad_a)
    eligible_a = {**long_static_a, **bad_a}

    # 宁缺毋滥：若无严格合格候选，直接保留原 A 镜头，绝不强塞不合格画面
    if not eligible_a or not approved_b:
        if eligible_a and not approved_b:
            warnings.append("无严格合格的站立主品上身 B-Roll 候选，宁缺毋滥保留原 A 镜头")
        return [], warnings

    # 3. 优先尊重模型明确指定的 assignments（仅限已通过全部硬门禁的 approved_b），兜底仅从严格合格候选中按 standing_full > standing_upper 及 mouth_visibility 排序补配
    preferred_bad_pairs: list[tuple[str, str, str]] = []
    preferred_static_pairs: list[tuple[str, str, str]] = []
    for item in vision_result.get("assignments") or []:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("a_id") or "")
        bid = str(item.get("b_id") or "")
        if bid not in approved_b:
            continue
        if aid in bad_a:
            preferred_bad_pairs.append((aid, bid, str(item.get("reason") or bad_a[aid])))
        elif aid in long_static_a:
            preferred_static_pairs.append((aid, bid, str(item.get("reason") or long_static_a[aid])))

    mouth_rank = {"none": 0, "side": 1, "partial": 2}
    remaining_b = sorted(
        approved_b.keys(),
        key=lambda bid: (
            _POSTURE_RANK.get(approved_b[bid]["posture"], 9),
            mouth_rank.get(approved_b[bid]["mouth_visibility"], 9),
            bid,
        ),
    )

    used_a: set[str] = set()
    used_b: set[str] = set()
    used_ranges: list[tuple[str, float, float]] = []
    overlays: list[BRollOverlay] = []

    def _overlaps_used(src: str, s0: float, s1: float) -> bool:
        norm = os.path.normcase(src)
        return any(
            os.path.normcase(u_src) == norm and not (s1 <= u0 or s0 >= u1)
            for u_src, u0, u1 in used_ranges
        )

    def _try_assign(aid: str, bid: str, reason: str, *, is_static_cutaway: bool = False) -> bool:
        if aid in used_a or bid in used_b:
            return False
        sp = span_by_id[aid]
        cand = approved_b[bid]
        b_src = cand["source_path"]
        b_start = float(cand["source_start"])
        b_end = float(cand["source_end"])
        if _overlaps_used(b_src, b_start, b_end):
            return False
        b_dur = b_end - b_start
        a_dur = sp.target_duration
        if a_dur < MIN_OVERLAY_COVER or b_dur < MIN_OVERLAY_COVER:
            return False

        # 时长对齐：bad 槽位优先从头覆盖；长静态纯口播 >15s 居中/错开开头自然插空镜
        if is_static_cutaway and a_dur > b_dur * 1.35:
            speed = 1.0
            cov_dur = min(b_dur, MAX_BROLL_DURATION, max(3.0, a_dur * 0.42))
            use_end = min(b_end, b_start + cov_dur)
            cov_dur = use_end - b_start
            if cov_dur < MIN_OVERLAY_COVER:
                return False
            offset = min(3.0, max(0.5, (a_dur - cov_dur) * 0.5))
            cov_start = sp.target_start + offset
            cov_end = min(sp.target_end, cov_start + cov_dur)
        else:
            cov_start = sp.target_start
            ratio = b_dur / a_dur
            if MIN_BROLL_SPEED <= ratio <= MAX_BROLL_SPEED:
                speed = round(ratio, 4)
                use_end = b_end
                cov_end = sp.target_end
            elif b_dur > a_dur * MAX_BROLL_SPEED:
                speed = 1.0
                use_end = b_start + a_dur
                cov_end = sp.target_end
            else:
                speed = MIN_BROLL_SPEED
                cov_dur = b_dur / speed
                if cov_dur < MIN_OVERLAY_COVER:
                    return False
                use_end = b_end
                cov_end = min(sp.target_end, sp.target_start + cov_dur)

        overlays.append(
            BRollOverlay(
                overlay_id=f"BR{len(overlays) + 1}",
                target_start=round(cov_start, 3),
                target_end=round(cov_end, 3),
                source_path=b_src,
                source_start=round(b_start, 3),
                source_end=round(use_end, 3),
                speed=speed,
                reason=reason,
                visual_tag=cand["visual_tag"],
                a_slot_id=aid,
                b_candidate_id=bid,
            )
        )
        used_a.add(aid)
        used_b.add(bid)
        used_ranges.append((b_src, b_start, use_end))
        return True

    # 优先解决 bad 槽位
    for aid, bid, reason in preferred_bad_pairs:
        _try_assign(aid, bid, reason, is_static_cutaway=False)
    for aid, reason in bad_a.items():
        if aid in used_a:
            continue
        for bid in remaining_b:
            if _try_assign(aid, bid, reason, is_static_cutaway=False):
                break

    # 其次为单调静态纯口播 >15s 且讲版型/面料/上身效果的槽位安排同款无口型风险展示空镜
    for aid, bid, reason in preferred_static_pairs:
        _try_assign(aid, bid, reason, is_static_cutaway=True)
    safe_static_b = [
        bid for bid in remaining_b
        if approved_b[bid]["mouth_visibility"] in ("none", "side")
    ]
    for aid, reason in long_static_a.items():
        if aid in used_a:
            continue
        for bid in safe_static_b:
            if _try_assign(aid, bid, reason, is_static_cutaway=True):
                break

    overlays.sort(key=lambda o: o.target_start)
    for idx, ov in enumerate(overlays, start=1):
        ov.overlay_id = f"BR{idx}"
    return overlays, warnings


def remap_overlays_for_healed_spans(
    old_spans: list[VideoSpan],
    new_spans: list[VideoSpan],
    old_overlays: list[BRollOverlay],
    vision_meta: dict[str, Any] | None = None,
) -> list[BRollOverlay]:
    """自愈剔句重新对齐后，按源区间重映射视觉评估与 B-Roll 覆画，确保时间坐标 100% 精确。"""
    if not new_spans:
        return []

    def _find_matching_new_span(old_sp: VideoSpan) -> VideoSpan | None:
        old_norm = os.path.normcase(old_sp.source_path)
        best_sp: VideoSpan | None = None
        best_ov = 0.0
        for nsp in new_spans:
            if os.path.normcase(nsp.source_path) != old_norm:
                continue
            ov = min(old_sp.source_end, nsp.source_end) - max(old_sp.source_start, nsp.source_start)
            if ov > best_ov:
                best_ov = ov
                best_sp = nsp
        if best_sp is not None and best_ov >= MIN_OVERLAY_COVER * max(old_sp.speed, 1e-4):
            return best_sp
        return None

    # 优先利用已缓存的 vision_result + b_candidates 在新 span 上重跑严格校验（零额外模型耗时）
    if vision_meta and isinstance(vision_meta.get("vision_result"), dict) and vision_meta.get("b_candidates"):
        old_to_new: dict[str, str] = {}
        for osp in old_spans:
            nsp = _find_matching_new_span(osp)
            if nsp is not None:
                old_to_new[osp.span_id] = nsp.span_id
        orig_vr = vision_meta["vision_result"]
        hd_rejected = set(vision_meta.get("hd_rejected_b_ids") or [])
        remapped_vr = {
            "a_slots": [
                {**slot, "id": old_to_new[str(slot.get("id") or "")]}
                for slot in (orig_vr.get("a_slots") or [])
                if isinstance(slot, dict) and str(slot.get("id") or "") in old_to_new
            ],
            "b_candidates": [
                cand for cand in (orig_vr.get("b_candidates") or [])
                if not (isinstance(cand, dict) and str(cand.get("id") or "") in hd_rejected)
            ],
            "assignments": [
                {**asgn, "a_id": old_to_new[str(asgn.get("a_id") or "")]}
                for asgn in (orig_vr.get("assignments") or [])
                if isinstance(asgn, dict)
                and str(asgn.get("a_id") or "") in old_to_new
                and str(asgn.get("b_id") or "") not in hd_rejected
            ],
        }
        rebuilt, _ = validate_and_build_overlays(remapped_vr, new_spans, list(vision_meta["b_candidates"]))
        return rebuilt

    # 兜底：无 vision_result 时按原 overlay 对应 span 做坐标平移与边界裁剪
    old_by_id = {sp.span_id: sp for sp in old_spans}
    remapped: list[BRollOverlay] = []
    for ov in old_overlays:
        osp = old_by_id.get(ov.a_slot_id)
        if osp is None:
            continue
        nsp = _find_matching_new_span(osp)
        if nsp is None:
            continue
        offset = max(0.0, ov.target_start - osp.target_start)
        new_start = min(nsp.target_end, nsp.target_start + offset)
        new_end = min(nsp.target_end, new_start + ov.target_duration)
        if new_end - new_start < MIN_OVERLAY_COVER:
            continue
        new_src_end = min(ov.source_end, ov.source_start + (new_end - new_start) * ov.speed)
        remapped.append(
            BRollOverlay(
                overlay_id=f"BR{len(remapped) + 1}",
                target_start=round(new_start, 3),
                target_end=round(new_end, 3),
                source_path=ov.source_path,
                source_start=round(ov.source_start, 3),
                source_end=round(new_src_end, 3),
                speed=ov.speed,
                reason=ov.reason,
                visual_tag=ov.visual_tag,
                a_slot_id=nsp.span_id,
                b_candidate_id=ov.b_candidate_id,
            )
        )
    remapped.sort(key=lambda o: o.target_start)
    return remapped


def plan_broll_overlays(
    spans: list[VideoSpan],
    all_clauses: list[LiteClause],
    workspace: Path,
    *,
    main_product: str = "",
    vision_fn: VisionFn | None = None,
    verify_fn: VerifyFn | None = None,
    enable_hd_verify: bool | None = None,
    models: tuple[str, ...] = DEFAULT_VISION_MODELS,
) -> tuple[list[BRollOverlay], dict[str, Any]]:
    """执行两段式视觉检查 + 拟采纳垫镜高清 3 联帧二审；视觉不可用时优雅降级为 0 垫镜。"""
    work = Path(workspace).expanduser().resolve() / "vision"
    work.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {"engine": "none", "collage_path": None, "warnings": [], "a_count": 0, "b_count": 0}

    a_rows: list[tuple[str, list[Image.Image]]] = []
    a_meta: list[dict[str, Any]] = []
    for sp in spans[:MAX_A_SLOTS]:
        frames = extract_three_frames(sp.source_path, sp.source_start, sp.source_end, work)
        if frames:
            snippet = "".join(c.display_text for c in sp.clauses)[:40]
            a_rows.append((sp.span_id, frames))
            a_meta.append(
                {
                    "id": sp.span_id,
                    "target_start": sp.target_start,
                    "target_end": sp.target_end,
                    "duration": round(sp.target_duration, 2),
                    "text": snippet,
                }
            )

    b_cands = collect_broll_candidates(all_clauses, spans, work, max_candidates=MAX_B_CANDIDATES)
    b_rows = [(c.bid, c.frames) for c in b_cands]
    b_meta = [
        {
            "id": c.bid,
            "source_path": c.source_path,
            "source_start": c.source_start,
            "source_end": c.source_end,
            "timeline_start": c.timeline_start,
            "timeline_end": c.timeline_end,
        }
        for c in b_cands
    ]
    meta["a_count"] = len(a_rows)
    meta["b_count"] = len(b_rows)
    meta["b_candidates"] = b_meta

    if not a_rows or not b_rows:
        meta["warnings"].append("缺少可比对的 A/B 抽帧样本，跳过静音垫镜（0 垫镜）")
        return [], meta

    collage_path = build_ab_collage(a_rows, b_rows, work / "ab_collage.jpg")
    meta["collage_path"] = str(collage_path)

    a_brief_lines = "\n".join(
        f"- {a['id']}（{a['duration']:.1f}s）：{a['text']}" for a in a_meta
    )
    prompt = (
        f"你是女装短视频画面质检与空镜导演（当前主品：{main_product or '主推女装'}）。\n"
        "请仔细查看高清晰度上下合并缩略图（上半区 A1..An 为口播原画面，下半区 B1..Bm 为全时间线均匀采样的未选候选静音空镜；每行 3 帧为该片段首/中/尾），"
        "一次性返回严格 JSON：\n"
        '{"a_slots":[{"id":"A1","quality":"good"|"bad","reason":"简短原因"}],'
        '"b_candidates":[{"id":"B1","wearing_main_garment":true,"same_product_same_color":true,'
        '"posture":"standing_full"|"standing_upper"|"sitting"|"chatting_or_phone"|"holding_only"|"occluded"|"other",'
        '"mouth_visibility":"none"|"side"|"partial"|"clear","visual_tag":"站立全身显瘦/转身走动/站立上身版型/面料细节"}],'
        '"assignments":[{"a_id":"A2","b_id":"B1","reason":"替换原因"}]}\n'
        f"各口播段参考时长与主题：\n{a_brief_lines}\n"
        "【选镜硬标准（严格执行，宁缺毋滥）】\n"
        "1. 仅当 A 画面出现严重遮挡/背身离镜/糊掉/乱入干扰时才标 bad，正常自然口播标 good。\n"
        "2. 每个 B 候选必须如实填写全部必填字段：\n"
        "   - wearing_main_garment（bool）：主播是否已经把主品衣服真正穿在自己身上（若只是手拎、挂衣架、叠在桌上或穿了别件衣服，必须填 false）。\n"
        "   - same_product_same_color（bool）：与上半区 A-Roll 主推款式及颜色完全一致才填 true，串品/换色必须填 false。\n"
        "   - posture（7 选 1 枚举，看清首中尾 3 帧人物姿态与背景高度）：\n"
        "     * standing_full：主播站立展示全身或大半身（含走动/转身/整体穿搭廓形）——最高优先级；\n"
        "     * standing_upper：主播站立展示上半身/腰身/领口/袖口上身效果——次高优先级；\n"
        "     * sitting：主播坐在椅子/凳子/桌前；\n"
        "     * chatting_or_phone：闲聊互动、低头看手机/看屏幕/看提词器/和助理对话；\n"
        "     * holding_only：仅手持衣服/挂衣架展示/未上身；\n"
        "     * occluded：镜头严重遮挡、失焦糊屏、人员穿帮；\n"
        "     * other：其他不符合站立上身展示的画面。\n"
        "   - mouth_visibility：正脸清晰说话必须标 clear；背身/转身/纯身形或服装特写标 none；侧脸/低头标 side 或 partial。\n"
        "3. 四重铁律硬拒：仅允许同时满足 wearing_main_garment==true、same_product_same_color==true、posture 为 standing_full 或 standing_upper、且 mouth_visibility!=clear 的 B 候选参与分配；严禁选用坐着、聊天、看手机、仅手持/衣架、未穿主品、遮挡或正脸清晰说话的画面；每个 B 候选最多使用 1 次。\n"
        "4. 优先用 standing_full 其次 standing_upper 的合格候选替换 bad 槽位或 >15s 单调静态纯口播的版型/面料卖点段；若无严格合格候选，assignments 必须返回空数组 []，绝不强塞不合格画面。"
    )

    vision_data: dict[str, Any] | None = None
    if vision_fn is not None:
        vision_data = vision_fn(collage_path, prompt, a_meta, b_meta)
        meta["engine"] = "injected"
    else:
        vision_data, info = _call_workbuddy_vision(collage_path, prompt, models=models)
        if vision_data is not None:
            meta["engine"] = info
        else:
            meta["warnings"].append(f"WorkBuddy 视觉降级：{info}")
            vision_data, codex_info = _call_codex_vision(collage_path, prompt)
            if vision_data is not None:
                meta["engine"] = codex_info
            else:
                meta["warnings"].append(f"Codex 视觉不可用，优雅降级 0 垫镜：{codex_info}")
                return [], meta

    meta["vision_result"] = vision_data
    overlays, val_warnings = validate_and_build_overlays(vision_data, spans, b_meta)
    meta["warnings"].extend(val_warnings)

    should_hd_verify = (
        bool(enable_hd_verify)
        if enable_hd_verify is not None
        else (verify_fn is not None or vision_fn is None)
    )
    if overlays and should_hd_verify:
        frames_by_bid = {c.bid: c.frames for c in b_cands}
        overlays, hd_diags, hd_warnings, hd_rejected = verify_and_refine_overlays(
            overlays,
            vision_data,
            spans,
            b_meta,
            work,
            main_product=main_product,
            frames_by_bid=frames_by_bid,
            verify_fn=verify_fn,
            models=models,
        )
        meta["hd_verify"] = hd_diags
        meta["hd_rejected_b_ids"] = hd_rejected
        meta["warnings"].extend(hd_warnings)
    else:
        meta["hd_verify"] = []
        meta["hd_rejected_b_ids"] = []
    return overlays, meta
