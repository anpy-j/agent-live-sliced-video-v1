# -*- coding: utf-8 -*-
"""剪映 12.1 标准明文 3 轨草稿写入器（支持多物理源 MP4、真实倍速与第 2 轨静音 B-Roll）。

绝不生成 crypto_key_store.dat；原子写入 draft_content.json / draft_meta_info.json / draft_virtual_store.json。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from agent_video.jianying import default_draft_root

from .models import BRollOverlay, LiteClause, VideoSpan
from .publish_gate import to_simplified

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30.0
MIN_DRAFT_FPS = 25.0
MIN_SEGMENT_US = 40_000


def _normalize_draft_fps(raw_fps: float | None) -> float:
    """当源视频为 VFR 导致探测 fps < 25（如 21.999）时，统一规范为 30.0。"""
    try:
        val = float(raw_fps or 0.0)
    except (TypeError, ValueError):
        return DEFAULT_FPS
    if val < MIN_DRAFT_FPS:
        return DEFAULT_FPS
    return round(val, 3)


def _new_uuid() -> str:
    return str(uuid.uuid4()).upper()


def _posix_path(path: Path) -> str:
    return str(path.resolve()).replace("\\", "/")


def _sanitize_draft_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(name or "").strip())
    cleaned = cleaned.strip(". ")
    return cleaned or "AI切片草稿"


def _allocate_draft_dir(draft_root: Path, requested_name: str) -> tuple[str, Path]:
    draft_root.mkdir(parents=True, exist_ok=True)
    base = _sanitize_draft_name(requested_name)
    candidate = base
    idx = 1
    while (draft_root / candidate).exists():
        candidate = f"{base}-{idx}"
        idx += 1
    return candidate, draft_root / candidate


def _probe_video_meta(path: Path) -> dict[str, Any]:
    meta = {
        "width": DEFAULT_WIDTH,
        "height": DEFAULT_HEIGHT,
        "fps": DEFAULT_FPS,
        "duration_us": 0,
    }
    if not path.is_file():
        return meta
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,avg_frame_rate,r_frame_rate:format=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        if res.returncode != 0:
            return meta
        info = json.loads(res.stdout or "{}")
        streams = info.get("streams") or []
        if streams:
            st = streams[0]
            if int(st.get("width") or 0) > 0:
                meta["width"] = int(st["width"])
            if int(st.get("height") or 0) > 0:
                meta["height"] = int(st["height"])
            for field in ("avg_frame_rate", "r_frame_rate"):
                raw_fps = str(st.get(field) or "")
                if "/" in raw_fps:
                    num, den = raw_fps.split("/", 1)
                    if float(den) > 0 and float(num) > 0:
                        meta["fps"] = round(float(num) / float(den), 3)
                        break
        fmt_dur = float((info.get("format") or {}).get("duration") or 0.0)
        if fmt_dur > 0:
            meta["duration_us"] = int(round(fmt_dur * 1_000_000))
    except Exception:
        pass
    return meta


def _build_subtitle_material(text_id: str, text: str) -> dict[str, Any]:
    clean_text = to_simplified(str(text or "")).strip()
    rich_content = json.dumps(
        {
            "styles": [
                {
                    "fill": {
                        "alpha": 1.0,
                        "content": {
                            "render_type": "solid",
                            "solid": {"alpha": 1.0, "color": [1.0, 1.0, 1.0]},
                        },
                    },
                    "font": {"id": "", "path": ""},
                    "range": [0, len(clean_text)],
                    "size": 7.0,
                    "strokes": [
                        {
                            "content": {"solid": {"alpha": 1.0, "color": [0.0, 0.0, 0.0]}},
                            "width": 0.08,
                        }
                    ],
                }
            ],
            "text": clean_text,
        },
        ensure_ascii=False,
    )
    return {
        "id": text_id,
        "type": "subtitle",
        "add_type": 2,
        "alignment": 1,
        "background_alpha": 1.0,
        "background_color": "",
        "border_alpha": 1.0,
        "border_color": "#000000",
        "border_width": 0.08,
        "check_flag": 7,
        "content": rich_content,
        "font_id": "",
        "font_name": "",
        "font_path": "",
        "font_size": 7.0,
        "global_alpha": 1.0,
        "has_shadow": False,
        "is_rich_text": False,
        "line_feed": 1,
        "line_max_width": 0.82,
        "text_alpha": 1.0,
        "text_color": "#FFFFFF",
        "text_size": 30,
    }


def _make_video_bundle(
    *,
    source_path: Path,
    meta: dict[str, Any],
    source_start_us: int,
    target_start_us: int,
    target_dur_us: int,
    speed: float,
    volume: float,
    render_index: int,
    track_render_index: int,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    mat_id = _new_uuid()
    speed_id = _new_uuid()
    canvas_id = _new_uuid()
    scm_id = _new_uuid()
    vocal_id = _new_uuid()

    safe_speed = max(0.125, min(8.0, round(float(speed or 1.0), 4)))
    source_dur_us = int(round(target_dur_us * safe_speed))
    mat_duration_us = max(int(meta.get("duration_us") or 0), source_start_us + source_dur_us, 1_000_000)

    video_mat = {
        "id": mat_id,
        "type": "video",
        "path": _posix_path(source_path),
        "material_name": source_path.name,
        "material_id": "",
        "category_name": "local",
        "duration": mat_duration_us,
        "width": int(meta.get("width") or DEFAULT_WIDTH),
        "height": int(meta.get("height") or DEFAULT_HEIGHT),
        "has_audio": True,
        "check_flag": 62978047,
        "crop": {
            "lower_left_x": 0.0, "lower_left_y": 1.0,
            "lower_right_x": 1.0, "lower_right_y": 1.0,
            "upper_left_x": 0.0, "upper_left_y": 0.0,
            "upper_right_x": 1.0, "upper_right_y": 0.0,
        },
        "crop_ratio": "free",
        "crop_scale": 1.0,
        "source_platform": 0,
    }
    speed_mat = {"id": speed_id, "type": "speed", "mode": 0, "speed": safe_speed, "curve_speed": None}
    canvas_mat = {"id": canvas_id, "type": "canvas_color", "blur": 0.0, "color": "", "image": ""}
    scm_mat = {"id": scm_id, "type": "none", "audio_channel_mapping": 0, "is_config_open": False}
    vocal_mat = {"id": vocal_id, "type": "vocal_separation", "choice": 0, "production_path": "", "removed_sounds": [], "time_range": None}

    seg = {
        "id": _new_uuid(),
        "material_id": mat_id,
        "source_timerange": {"start": source_start_us, "duration": source_dur_us},
        "target_timerange": {"start": target_start_us, "duration": target_dur_us},
        "render_timerange": {"start": 0, "duration": 0},
        "speed": safe_speed,
        "volume": float(volume),
        "last_nonzero_volume": 1.0,
        "visible": True,
        "reverse": False,
        "intensifies_audio": False,
        "is_tone_modify": False,
        "cartoon": False,
        "render_index": render_index,
        "track_render_index": track_render_index,
        "track_attribute": 0,
        "clip": {
            "alpha": 1.0,
            "flip": {"horizontal": False, "vertical": False},
            "rotation": 0.0,
            "scale": {"x": 1.0, "y": 1.0},
            "transform": {"x": 0.0, "y": 0.0},
        },
        "uniform_scale": {"on": True, "value": 1.0},
        "extra_material_refs": [speed_id, canvas_id, scm_id, vocal_id],
        "common_keyframes": [],
        "keyframe_refs": [],
        "source": "segmentsourcenormal",
    }
    return video_mat, speed_mat, canvas_mat, scm_mat, vocal_mat, seg


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def _pair_spans_with_dedup_segments(
    spans: list[VideoSpan],
    dedup_segments: list[dict[str, Any]],
) -> list[tuple[VideoSpan, dict[str, Any]]]:
    """将 VideoSpan 与已渲染的去重分段 MP4 精确配对（优先按 span_id，其次按顺序对齐）。"""
    span_by_id = {sp.span_id: sp for sp in spans}
    pairs: list[tuple[VideoSpan, dict[str, Any]]] = []
    used_span_ids: set[str] = set()
    for idx, seg_item in enumerate(dedup_segments):
        if not isinstance(seg_item, dict):
            continue
        raw_path = str(seg_item.get("path") or "").strip()
        if not raw_path:
            continue
        sid = str(seg_item.get("span_id") or "").strip()
        matched_span: VideoSpan | None = None
        if sid and sid in span_by_id and sid not in used_span_ids:
            matched_span = span_by_id[sid]
        elif idx < len(spans) and spans[idx].span_id not in used_span_ids:
            matched_span = spans[idx]
        if matched_span is None:
            continue
        used_span_ids.add(matched_span.span_id)
        pairs.append((matched_span, seg_item))
    return pairs


def retarget_jianying_draft_sources(
    draft_dir: str | Path,
    path_mapping: dict[str, str],
) -> int:
    """将剪映草稿中引用的视频文件路径原子重定向到最终导出目录（保证草稿永远指向真实存在的最终分段文件）。"""
    if not path_mapping:
        return 0
    ddir = Path(draft_dir).expanduser().resolve()
    content_path = ddir / "draft_content.json"
    meta_path = ddir / "draft_meta_info.json"
    if not content_path.is_file():
        return 0

    norm_map: dict[str, Path] = {}
    for old_raw, new_raw in path_mapping.items():
        if not old_raw or not new_raw:
            continue
        old_posix = _posix_path(Path(old_raw))
        new_p = Path(new_raw).expanduser().resolve()
        norm_map[os.path.normcase(old_posix)] = new_p
        norm_map[os.path.normcase(str(Path(old_raw).expanduser().resolve()))] = new_p

    if not norm_map:
        return 0

    def _lookup_new(raw_val: str) -> Path | None:
        if not raw_val:
            return None
        key1 = os.path.normcase(raw_val.replace("\\", "/"))
        if key1 in norm_map:
            return norm_map[key1]
        try:
            key2 = os.path.normcase(_posix_path(Path(raw_val)))
            return norm_map.get(key2)
        except Exception:
            return None

    updated = 0
    content = json.loads(content_path.read_text(encoding="utf-8"))
    for vid in (content.get("materials") or {}).get("videos") or []:
        if not isinstance(vid, dict):
            continue
        new_p = _lookup_new(str(vid.get("path") or ""))
        if new_p is not None:
            vid["path"] = _posix_path(new_p)
            vid["material_name"] = new_p.name
            updated += 1
    if updated > 0:
        _atomic_write_json(content_path, content)

    if meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta_changed = False
        for group in meta.get("draft_materials") or []:
            if not isinstance(group, dict) or group.get("type") != 0:
                continue
            for entry in group.get("value") or []:
                if not isinstance(entry, dict):
                    continue
                new_p = _lookup_new(str(entry.get("file_Path") or ""))
                if new_p is not None:
                    entry["file_Path"] = _posix_path(new_p)
                    entry["extra_info"] = new_p.name
                    meta_changed = True
        if meta_changed:
            _atomic_write_json(meta_path, meta)

    return updated


def write_jianying_draft(
    spans: list[VideoSpan],
    *,
    overlays: list[BRollOverlay] | None = None,
    dedup_segments: list[dict[str, Any]] | None = None,
    draft_name: str,
    draft_root: str | Path | None = None,
    video_meta_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """写入剪映 12.1 标准明文草稿：
    - 若传入 ``dedup_segments``（直连已去重分段 MP4 模式）：主视频轨直接按顺序引用已去重的分段 MP4（所见即所得，含画中画/贴纸/签名/B-Roll），
      可编辑字幕轨严格按每个分段 MP4 的实测精确时长累加偏移同步对齐；
    - 否则（传统 3 轨模式）：主口播原素材切片轨 + 可选静音 B-Roll 轨 + 纠错字幕轨。
    """
    if not spans:
        raise ValueError("至少需要 1 个有效主轨片段才能写入剪映草稿")

    root = Path(draft_root).expanduser().resolve() if draft_root else default_draft_root().resolve()
    final_name, draft_dir = _allocate_draft_dir(root, draft_name)
    draft_id = _new_uuid()

    meta_cache: dict[str, dict[str, Any]] = {}
    unique_sources: dict[str, Path] = {}

    def _get_meta(raw_path: str) -> tuple[Path, dict[str, Any]]:
        p = Path(raw_path).expanduser().resolve()
        key = os.path.normcase(str(p))
        if key not in unique_sources:
            unique_sources[key] = p
        if key not in meta_cache:
            if video_meta_map and (raw_path in video_meta_map or str(p) in video_meta_map):
                meta_cache[key] = dict(video_meta_map.get(raw_path) or video_meta_map[str(p)])
            else:
                meta_cache[key] = _probe_video_meta(p)
        return p, meta_cache[key]

    dedup_pairs = _pair_spans_with_dedup_segments(spans, dedup_segments) if dedup_segments else []
    use_dedup_mode = bool(dedup_pairs) and all(
        Path(str(seg_item["path"])).expanduser().is_file()
        or (
            video_meta_map is not None
            and (
                str(seg_item["path"]) in video_meta_map
                or str(Path(str(seg_item["path"])).expanduser().resolve()) in video_meta_map
            )
        )
        for _, seg_item in dedup_pairs
    )

    first_probe_path = str(dedup_pairs[0][1]["path"]) if use_dedup_mode else spans[0].source_path
    first_src, first_meta = _get_meta(first_probe_path)
    width = int(first_meta.get("width") or DEFAULT_WIDTH)
    height = int(first_meta.get("height") or DEFAULT_HEIGHT)
    fps = _normalize_draft_fps(first_meta.get("fps"))

    video_materials: list[dict[str, Any]] = []
    speed_materials: list[dict[str, Any]] = []
    canvas_materials: list[dict[str, Any]] = []
    scm_materials: list[dict[str, Any]] = []
    vocal_materials: list[dict[str, Any]] = []
    text_materials: list[dict[str, Any]] = []
    anim_materials: list[dict[str, Any]] = []

    main_segments: list[dict[str, Any]] = []
    broll_segments: list[dict[str, Any]] = []
    text_segments: list[dict[str, Any]] = []
    dedup_segment_paths: list[str] = []

    cursor_us = 0

    if use_dedup_mode:
        # 直连已去重分段 MP4 模式：主视频轨按顺序引用去重分段，字幕按每段实测精确时长累加偏移对齐
        prev_sub_end_us = 0
        for sp, seg_item in dedup_pairs:
            seg_p, meta = _get_meta(str(seg_item["path"]))
            probed_dur_us = int(meta.get("duration_us") or 0)
            fallback_dur_s = float(seg_item.get("duration_seconds") or sp.target_duration or 0.0)
            actual_dur_us = probed_dur_us if probed_dur_us >= MIN_SEGMENT_US else int(round(fallback_dur_s * 1_000_000))
            if actual_dur_us < MIN_SEGMENT_US:
                continue

            vm, sm, cm, scmm, vocm, seg = _make_video_bundle(
                source_path=seg_p,
                meta={**meta, "duration_us": max(probed_dur_us, actual_dur_us)},
                source_start_us=0,
                target_start_us=cursor_us,
                target_dur_us=actual_dur_us,
                speed=1.0,
                volume=1.0,
                render_index=0,
                track_render_index=0,
            )
            video_materials.append(vm)
            speed_materials.append(sm)
            canvas_materials.append(cm)
            scm_materials.append(scmm)
            vocal_materials.append(vocm)
            main_segments.append(seg)
            dedup_segment_paths.append(str(seg_p))

            # 按当前分段 MP4 实测精确时长映射该段内所有可编辑字幕
            span_t0 = float(sp.target_start)
            span_t1 = float(sp.target_end) if sp.target_end > sp.target_start else (span_t0 + max(0.05, sp.target_duration))
            span_orig_dur = max(0.05, span_t1 - span_t0)
            actual_dur_s = actual_dur_us / 1_000_000.0
            dur_scale = max(0.5, min(2.0, actual_dur_s / span_orig_dur))
            seg_end_us = cursor_us + actual_dur_us

            for clause in sp.clauses:
                txt = to_simplified(clause.display_text).strip()
                if not txt:
                    continue
                if clause.target_start is not None and clause.target_end is not None:
                    local_s = max(0.0, min(span_orig_dur, float(clause.target_start) - span_t0))
                    local_e = max(local_s, min(span_orig_dur, float(clause.target_end) - span_t0))
                else:
                    local_s = 0.0
                    local_e = min(span_orig_dur, max(0.05, clause.duration))
                s_us = max(prev_sub_end_us, cursor_us + int(round(local_s * dur_scale * 1_000_000)))
                e_us = min(seg_end_us, cursor_us + int(round(local_e * dur_scale * 1_000_000)))
                if e_us - s_us < MIN_SEGMENT_US:
                    continue
                prev_sub_end_us = e_us
                tid = _new_uuid()
                aid = _new_uuid()
                text_materials.append(_build_subtitle_material(tid, txt))
                anim_materials.append({"id": aid, "type": "sticker_animation", "animations": []})
                text_segments.append(
                    {
                        "id": _new_uuid(),
                        "material_id": tid,
                        "target_timerange": {"start": s_us, "duration": e_us - s_us},
                        "render_timerange": {"start": 0, "duration": 0},
                        "speed": 1.0,
                        "volume": 1.0,
                        "last_nonzero_volume": 1.0,
                        "visible": True,
                        "render_index": 14000,
                        "track_render_index": 1,
                        "track_attribute": 0,
                        "clip": {
                            "alpha": 1.0,
                            "flip": {"horizontal": False, "vertical": False},
                            "rotation": 0.0,
                            "scale": {"x": 1.0, "y": 1.0},
                            "transform": {"x": 0.0, "y": -0.78},
                        },
                        "uniform_scale": {"on": True, "value": 1.0},
                        "extra_material_refs": [aid],
                        "common_keyframes": [],
                        "keyframe_refs": [],
                        "source": "segmentsourcenormal",
                    }
                )
            cursor_us = seg_end_us
        has_broll = False
    else:
        # 1. tracks[0]: 主口播轨 (volume=1.0, render_index=0, track_render_index=0)
        all_clauses: list[LiteClause] = []
        for sp in spans:
            src_p, meta = _get_meta(sp.source_path)
            t_start_us = int(round(sp.target_start * 1_000_000)) if sp.target_end > sp.target_start else cursor_us
            t_dur_us = int(round(sp.target_duration * 1_000_000))
            if t_dur_us < MIN_SEGMENT_US:
                continue
            s_start_us = max(0, int(round(sp.source_start * 1_000_000)))
            vm, sm, cm, scmm, vocm, seg = _make_video_bundle(
                source_path=src_p,
                meta=meta,
                source_start_us=s_start_us,
                target_start_us=t_start_us,
                target_dur_us=t_dur_us,
                speed=sp.speed,
                volume=1.0,
                render_index=0,
                track_render_index=0,
            )
            video_materials.append(vm)
            speed_materials.append(sm)
            canvas_materials.append(cm)
            scm_materials.append(scmm)
            vocal_materials.append(vocm)
            main_segments.append(seg)
            cursor_us = max(cursor_us, t_start_us + t_dur_us)
            all_clauses.extend(sp.clauses)

        # 2. tracks[1]: 静音 B-Roll 覆画轨（仅当有垫镜时写入）
        for ov in sorted(overlays or [], key=lambda x: x.target_start):
            t_start_us = max(0, int(round(ov.target_start * 1_000_000)))
            t_dur_us = int(round(ov.target_duration * 1_000_000))
            if t_dur_us < MIN_SEGMENT_US:
                continue
            src_p, meta = _get_meta(ov.source_path)
            s_start_us = max(0, int(round(ov.source_start * 1_000_000)))
            vm, sm, cm, scmm, vocm, seg = _make_video_bundle(
                source_path=src_p,
                meta=meta,
                source_start_us=s_start_us,
                target_start_us=t_start_us,
                target_dur_us=t_dur_us,
                speed=ov.speed,
                volume=0.0,
                render_index=1,
                track_render_index=1,
            )
            video_materials.append(vm)
            speed_materials.append(sm)
            canvas_materials.append(cm)
            scm_materials.append(scmm)
            vocal_materials.append(vocm)
            broll_segments.append(seg)

        has_broll = bool(broll_segments)
        text_track_render_index = 2 if has_broll else 1

        # 3. 纠错字幕轨 (render_index=14000, track_render_index=2 或 1)
        prev_sub_end_us = 0
        for clause in all_clauses:
            txt = to_simplified(clause.display_text).strip()
            if not txt or clause.target_start is None or clause.target_end is None:
                continue
            s_us = max(prev_sub_end_us, int(round(clause.target_start * 1_000_000)))
            e_us = min(cursor_us, int(round(clause.target_end * 1_000_000)))
            if e_us - s_us < MIN_SEGMENT_US:
                continue
            prev_sub_end_us = e_us
            tid = _new_uuid()
            aid = _new_uuid()
            text_materials.append(_build_subtitle_material(tid, txt))
            anim_materials.append({"id": aid, "type": "sticker_animation", "animations": []})
            text_segments.append(
                {
                    "id": _new_uuid(),
                    "material_id": tid,
                    "target_timerange": {"start": s_us, "duration": e_us - s_us},
                    "render_timerange": {"start": 0, "duration": 0},
                    "speed": 1.0,
                    "volume": 1.0,
                    "last_nonzero_volume": 1.0,
                    "visible": True,
                    "render_index": 14000,
                    "track_render_index": text_track_render_index,
                    "track_attribute": 0,
                    "clip": {
                        "alpha": 1.0,
                        "flip": {"horizontal": False, "vertical": False},
                        "rotation": 0.0,
                        "scale": {"x": 1.0, "y": 1.0},
                        "transform": {"x": 0.0, "y": -0.78},
                    },
                    "uniform_scale": {"on": True, "value": 1.0},
                    "extra_material_refs": [aid],
                    "common_keyframes": [],
                    "keyframe_refs": [],
                    "source": "segmentsourcenormal",
                }
            )

    tracks: list[dict[str, Any]] = [
        {
            "id": _new_uuid(),
            "type": "video",
            "attribute": 0,
            "flag": 0,
            "is_default_name": True,
            "name": "",
            "segments": main_segments,
        }
    ]
    if has_broll:
        tracks.append(
            {
                "id": _new_uuid(),
                "type": "video",
                "attribute": 0,
                "flag": 0,
                "is_default_name": False,
                "name": "B-Roll",
                "segments": broll_segments,
            }
        )
    if text_segments:
        tracks.append(
            {
                "id": _new_uuid(),
                "type": "text",
                "attribute": 0,
                "flag": 1,
                "is_default_name": True,
                "name": "",
                "segments": text_segments,
            }
        )

    platform_info = {
        "app_id": 3704,
        "app_source": "lv",
        "app_version": "5.9.0",
        "device_id": "",
        "hard_disk_id": "",
        "mac_address": "",
        "os": "mac" if sys.platform == "darwin" else "windows",
        "os_version": "",
    }
    draft_content = {
        "id": draft_id,
        "version": 360000,
        "new_version": "110.0.0",
        "fps": fps,
        "duration": cursor_us,
        "canvas_config": {"width": width, "height": height, "ratio": "original"},
        "color_space": 0,
        "config": {
            "maintrack_adsorb": True,
            "material_save_mode": 0,
            "subtitle_sync": True,
            "video_mute": False,
        },
        "create_time": 0,
        "update_time": 0,
        "path": "",
        "platform": platform_info,
        "last_modified_platform": dict(platform_info),
        "keyframes": {"adjusts": [], "audios": [], "effects": [], "filters": [], "stickers": [], "texts": [], "videos": []},
        "materials": {
            "audios": [],
            "canvases": canvas_materials,
            "drafts": [],
            "images": [],
            "material_animations": anim_materials,
            "sound_channel_mappings": scm_materials,
            "speeds": speed_materials,
            "texts": text_materials,
            "videos": video_materials,
            "vocal_separations": vocal_materials,
        },
        "tracks": tracks,
        "mixed_track_mode_on": False,
        "render_index_track_mode_on": False,
    }

    now_us = int(time.time() * 1_000_000)
    meta_video_entries: list[dict[str, Any]] = []
    total_bytes = 0
    for key, src_path in unique_sources.items():
        m = meta_cache[key]
        try:
            total_bytes += int(src_path.stat().st_size)
        except OSError:
            pass
        meta_video_entries.append(
            {
                "create_time": int(now_us // 1_000_000),
                "duration": int(m.get("duration_us") or cursor_us),
                "extra_info": src_path.name,
                "file_Path": _posix_path(src_path),
                "height": int(m.get("height") or height),
                "id": _new_uuid(),
                "import_time": int(now_us // 1_000_000),
                "import_time_ms": int(now_us // 1000),
                "metetype": "video",
                "roughcut_time_range": {"duration": -1, "start": -1},
                "sub_time_range": {"duration": -1, "start": -1},
                "type": 0,
                "width": int(m.get("width") or width),
            }
        )

    draft_meta_info = {
        "draft_cover": "",
        "draft_fold_path": _posix_path(draft_dir),
        "draft_id": draft_id,
        "draft_materials": [
            {"type": 0, "value": meta_video_entries},
            {"type": 1, "value": []},
            {"type": 2, "value": []},
            {"type": 3, "value": []},
            {"type": 6, "value": []},
            {"type": 7, "value": []},
            {"type": 8, "value": []},
        ],
        "draft_name": final_name,
        "draft_root_path": _posix_path(root),
        "draft_timeline_materials_size_": total_bytes,
        "tm_draft_create": now_us,
        "tm_draft_modified": now_us,
        "tm_draft_removed": 0,
        "tm_duration": cursor_us,
    }
    draft_virtual_store = {
        "draft_materials": [],
        "draft_virtual_store": [
            {"type": 0, "value": [{"creation_time": 0, "display_name": "", "filter_type": 0, "id": ""}]},
            {"type": 1, "value": []},
        ],
    }

    draft_dir.mkdir(parents=True, exist_ok=False)
    _atomic_write_json(draft_dir / "draft_content.json", draft_content)
    _atomic_write_json(draft_dir / "draft_meta_info.json", draft_meta_info)
    _atomic_write_json(draft_dir / "draft_virtual_store.json", draft_virtual_store)

    return {
        "draft_id": draft_id,
        "draft_name": final_name,
        "draft_dir": str(draft_dir),
        "source_mode": "dedup_segments" if use_dedup_mode else "raw_source",
        "dedup_segment_paths": dedup_segment_paths,
        "track_count": len(tracks),
        "main_segment_count": len(main_segments),
        "broll_segment_count": len(broll_segments),
        "subtitle_count": len(text_segments),
        "source_count": len(unique_sources),
        "duration_ms": int(round(cursor_us / 1000.0)),
    }


def write_jianying_draft_from_dedup_segments(
    spans: list[VideoSpan],
    dedup_segments: list[dict[str, Any]],
    *,
    draft_name: str,
    draft_root: str | Path | None = None,
    video_meta_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """显式入口：直接基于已渲染的去重分段 MP4 写入所见即所得剪映草稿（主视频轨 + 实测时长精准对齐字幕轨）。"""
    return write_jianying_draft(
        spans,
        overlays=[],
        dedup_segments=dedup_segments,
        draft_name=draft_name,
        draft_root=draft_root,
        video_meta_map=video_meta_map,
    )
