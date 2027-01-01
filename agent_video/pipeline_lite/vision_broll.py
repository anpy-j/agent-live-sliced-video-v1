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

DEFAULT_VISION_MODELS = ("hy4.1-flash", "glm-5.3-flash")
MIN_BROLL_DURATION = 1.2
MAX_BROLL_DURATION = 8.0
MAX_A_SLOTS = 12
MAX_B_CANDIDATES = 12
MIN_BROLL_SPEED = 0.90
MAX_BROLL_SPEED = 1.15
MIN_OVERLAY_COVER = 0.50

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


def collect_broll_candidates(
    all_clauses: list[LiteClause],
    selected_spans: list[VideoSpan],
    workdir: Path,
    *,
    max_candidates: int = MAX_B_CANDIDATES,
) -> list[_BCandidate]:
    """从未入选子句中合并连续片段并抽取高质量 B-Roll 候选池。"""
    selected_ids = {c.id for sp in selected_spans for c in sp.clauses}
    unselected = [c for c in sorted(all_clauses, key=lambda x: (x.start, x.id)) if c.id not in selected_ids]

    raw_intervals: list[tuple[str, float, float]] = []
    for c in unselected:
        if not c.source_path or c.source_end <= c.source_start:
            continue
        if (
            raw_intervals
            and os.path.normcase(raw_intervals[-1][0]) == os.path.normcase(c.source_path)
            and 0.0 <= c.source_start - raw_intervals[-1][2] <= 0.4
            and (c.source_end - raw_intervals[-1][1]) <= MAX_BROLL_DURATION
        ):
            raw_intervals[-1] = (raw_intervals[-1][0], raw_intervals[-1][1], c.source_end)
        else:
            raw_intervals.append((c.source_path, c.source_start, c.source_end))

    candidates: list[_BCandidate] = []
    seen_sigs: list[np.ndarray] = []
    for src, s0, s1 in raw_intervals:
        if len(candidates) >= max_candidates:
            break
        dur = s1 - s0
        if dur < MIN_BROLL_DURATION:
            continue
        if dur > MAX_BROLL_DURATION:
            s1 = s0 + MAX_BROLL_DURATION
        frames = extract_three_frames(src, s0, s1, workdir)
        if not frames:
            continue
        ok, sig = _is_usable_broll_frames(frames, seen_sigs)
        if not ok or sig is None:
            continue
        seen_sigs.append(sig)
        candidates.append(
            _BCandidate(
                bid=f"B{len(candidates) + 1}",
                source_path=src,
                source_start=round(s0, 3),
                source_end=round(s1, 3),
                frames=frames,
                signature=sig,
            )
        )
    return candidates


def build_ab_collage(
    a_rows: list[tuple[str, list[Image.Image]]],
    b_rows: list[tuple[str, list[Image.Image]]],
    output_path: Path,
    *,
    thumb_size: tuple[int, int] = (144, 216),
) -> Path:
    """将 A 区（上半区）与 B 区（下半区）拼成 1 张上下合并带编号缩略图。"""
    tw, th = thumb_size
    pad = 8
    label_w = 54
    banner_h = 30
    row_h = th + pad
    cols = 3
    canvas_w = label_w + cols * (tw + pad) + pad
    a_height = banner_h + max(1, len(a_rows)) * row_h
    b_height = banner_h + max(1, len(b_rows)) * row_h
    divider_h = 12
    canvas_h = a_height + divider_h + b_height + pad

    canvas = Image.new("RGB", (canvas_w, canvas_h), (24, 24, 28))
    draw = ImageDraw.Draw(canvas)

    def _draw_section(title: str, rows: list[tuple[str, list[Image.Image]]], y_offset: int, accent: tuple[int, int, int]) -> None:
        draw.rectangle([0, y_offset, canvas_w, y_offset + banner_h], fill=accent)
        draw.text((10, y_offset + 8), title, fill=(255, 255, 255))
        cur_y = y_offset + banner_h + 4
        for slot_id, frames in rows:
            draw.rectangle([4, cur_y, label_w - 4, cur_y + th], fill=(42, 42, 48))
            draw.text((12, cur_y + th // 2 - 6), slot_id, fill=(255, 230, 120))
            for idx, frame in enumerate(frames[:3]):
                resized = frame.resize((tw, th))
                x = label_w + idx * (tw + pad)
                canvas.paste(resized, (x, cur_y))
            cur_y += row_h

    _draw_section("TOP: A-ROLL (SPEAKING SEGMENTS A1..An)", a_rows, 0, (48, 86, 148))
    draw.rectangle([0, a_height, canvas_w, a_height + divider_h], fill=(220, 180, 50))
    _draw_section("BOTTOM: B-ROLL CANDIDATES (MUTED CUTAWAYS B1..Bm)", b_rows, a_height + divider_h, (46, 125, 92))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path, format="JPEG", quality=85)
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


def _extract_json_from_text(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict) and ("a_slots" in parsed or "b_candidates" in parsed):
            return parsed
        if isinstance(parsed, dict):
            # 递归查找 WorkBuddy JSON envelope 中的 result 文本
            for key in ("result", "content", "message", "text", "output"):
                val = parsed.get(key)
                if isinstance(val, str):
                    inner = _extract_json_from_text(val)
                    if inner:
                        return inner
                elif isinstance(val, list):
                    for item in reversed(val):
                        if isinstance(item, dict):
                            inner = _extract_json_from_text(json.dumps(item, ensure_ascii=False))
                            if inner:
                                return inner
        elif isinstance(parsed, list):
            for item in reversed(parsed):
                inner = _extract_json_from_text(json.dumps(item, ensure_ascii=False))
                if inner:
                    return inner
    except ValueError:
        pass
    match = re.search(r"\{[\s\S]*\"a_slots\"[\s\S]*\}", text)
    if match:
        try:
            obj = json.loads(match.group(0))
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
    return None


def _call_workbuddy_vision(
    collage_path: Path,
    prompt: str,
    *,
    models: tuple[str, ...] = DEFAULT_VISION_MODELS,
    timeout: int = 180,
) -> tuple[dict[str, Any] | None, str]:
    entry = next((p for p in _workbuddy_cli_entries() if p.is_file()), None)
    if entry is None:
        return None, "未找到 WorkBuddy CLI"
    env = build_workbuddy_vision_env()
    stdin_text = f"{prompt}\n\n请先使用 Read 工具查看该拼图文件（仅需读 1 次）：\n{collage_path.resolve()}"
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
                parsed = _extract_json_from_text(res.stdout)
                if parsed:
                    return parsed, f"workbuddy:{model}"
            last_err = f"{model} 返回码 {res.returncode}: {(res.stderr or res.stdout)[-240:]}"
        except (OSError, subprocess.SubprocessError) as exc:
            last_err = f"{model} 异常: {exc}"
    return None, last_err


def _call_codex_vision(collage_path: Path, prompt: str, *, timeout: int = 180) -> tuple[dict[str, Any] | None, str]:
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
            parsed = _extract_json_from_text(res.stdout)
            if parsed:
                return parsed, "codex"
        return None, f"codex 返回码 {res.returncode}"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"codex 异常: {exc}"


def validate_and_build_overlays(
    vision_result: dict[str, Any],
    a_spans: list[VideoSpan],
    b_candidates: list[dict[str, Any]],
) -> tuple[list[BRollOverlay], list[str]]:
    """对视觉模型输出执行严格防翻车硬校验，生成合法静音 B-Roll 覆画列表。"""
    warnings: list[str] = []
    span_by_id = {sp.span_id: sp for sp in a_spans}
    b_by_id = {b["id"]: b for b in b_candidates}

    # 1. 解析并硬校验 B-Roll 候选
    approved_b: dict[str, dict[str, Any]] = {}
    for item in vision_result.get("b_candidates") or []:
        if not isinstance(item, dict):
            continue
        bid = str(item.get("id") or "")
        if bid not in b_by_id:
            continue
        same_prod = item.get("same_product_same_color") is True
        mouth = str(item.get("mouth_visibility") or "clear").strip().lower()
        # 硬拒绝：清晰可见张嘴（假口型）或非同款同色（串品）
        if not same_prod:
            warnings.append(f"拒绝垫镜 {bid}：非同款同色（防串品）")
            continue
        if mouth == "clear":
            warnings.append(f"拒绝垫镜 {bid}：嘴部清晰可见（防假口型）")
            continue
        approved_b[bid] = {
            **b_by_id[bid],
            "mouth_visibility": mouth,
            "visual_tag": str(item.get("visual_tag") or "服装展示"),
        }

    # 2. 筛选画面评为 bad 的 A 槽位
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

    if not bad_a or not approved_b:
        return [], warnings

    # 3. 优先尊重模型明确指定的 assignments，否则按 mouth 优先级 (none > side > partial) 自动匹配
    preferred_pairs: list[tuple[str, str, str]] = []
    for item in vision_result.get("assignments") or []:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("a_id") or "")
        bid = str(item.get("b_id") or "")
        if aid in bad_a and bid in approved_b:
            preferred_pairs.append((aid, bid, str(item.get("reason") or bad_a[aid])))

    mouth_rank = {"none": 0, "side": 1, "partial": 2}
    remaining_b = sorted(
        approved_b.keys(),
        key=lambda bid: (mouth_rank.get(approved_b[bid]["mouth_visibility"], 9), bid),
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

    def _try_assign(aid: str, bid: str, reason: str) -> bool:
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

        # 时长对齐：优先微调倍速 [0.90, 1.15] 或自然裁剪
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
                target_start=round(sp.target_start, 3),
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

    for aid, bid, reason in preferred_pairs:
        _try_assign(aid, bid, reason)
    for aid, reason in bad_a.items():
        if aid in used_a:
            continue
        for bid in remaining_b:
            if _try_assign(aid, bid, reason):
                break

    overlays.sort(key=lambda o: o.target_start)
    return overlays, warnings


def plan_broll_overlays(
    spans: list[VideoSpan],
    all_clauses: list[LiteClause],
    workspace: Path,
    *,
    main_product: str = "",
    vision_fn: VisionFn | None = None,
    models: tuple[str, ...] = DEFAULT_VISION_MODELS,
) -> tuple[list[BRollOverlay], dict[str, Any]]:
    """执行两段式视觉检查与静音 B-Roll 垫镜规划；视觉不可用时优雅降级为 0 垫镜。"""
    work = Path(workspace).expanduser().resolve() / "vision"
    work.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {"engine": "none", "collage_path": None, "warnings": [], "a_count": 0, "b_count": 0}

    a_rows: list[tuple[str, list[Image.Image]]] = []
    a_meta: list[dict[str, Any]] = []
    for sp in spans[:MAX_A_SLOTS]:
        frames = extract_three_frames(sp.source_path, sp.source_start, sp.source_end, work)
        if frames:
            a_rows.append((sp.span_id, frames))
            a_meta.append({"id": sp.span_id, "target_start": sp.target_start, "target_end": sp.target_end})

    b_cands = collect_broll_candidates(all_clauses, spans, work, max_candidates=MAX_B_CANDIDATES)
    b_rows = [(c.bid, c.frames) for c in b_cands]
    b_meta = [
        {"id": c.bid, "source_path": c.source_path, "source_start": c.source_start, "source_end": c.source_end}
        for c in b_cands
    ]
    meta["a_count"] = len(a_rows)
    meta["b_count"] = len(b_rows)

    if not a_rows or not b_rows:
        meta["warnings"].append("缺少可比对的 A/B 抽帧样本，跳过静音垫镜（0 垫镜）")
        return [], meta

    collage_path = build_ab_collage(a_rows, b_rows, work / "ab_collage.jpg")
    meta["collage_path"] = str(collage_path)

    prompt = (
        f"你是女装短视频画面质检与空镜导演（当前主品：{main_product or '主推女装'}）。\n"
        "请查看上下合并缩略图（上半区 A1..An 为口播原画面，下半区 B1..Bm 为未选候选静音空镜），"
        "一次性返回严格 JSON：\n"
        '{"a_slots":[{"id":"A1","quality":"good"|"bad","reason":"简短原因"}],'
        '"b_candidates":[{"id":"B1","same_product_same_color":true,"mouth_visibility":"none"|"side"|"partial"|"clear","visual_tag":"全身显瘦/转身走动/版型细节/面料特写"}],'
        '"assignments":[{"a_id":"A2","b_id":"B1","reason":"替换原因"}]}\n'
        "【硬标准】\n"
        "1. 仅当 A 画面出现严重遮挡/背身离镜/糊掉/乱入干扰时才标 bad，正常自然口播标 good。\n"
        "2. B 候选必须如实标注 same_product_same_color 与 mouth_visibility（正脸清晰说话必须标 clear）。\n"
        "3. 每个 B 候选最多使用一次，严禁串品与假口型。"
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

    overlays, val_warnings = validate_and_build_overlays(vision_data, spans, b_meta)
    meta["warnings"].extend(val_warnings)
    return overlays, meta
