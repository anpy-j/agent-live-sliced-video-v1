# -*- coding: utf-8 -*-
"""本机剪映重构草稿直写模块（方式 1：人工确认后一键生成标准明文剪映草稿）。

零新增第三方依赖：纯 Python + ``ffprobe`` 探测视频元信息，复用
``agent_video.jianying.default_draft_root`` 与 ``next_available_title``。
兼容剪映专业版 12.1.0.15067：不生成 ``crypto_key_store.dat``，写入标准明文
``draft_content.json``、``draft_meta_info.json`` 与 ``draft_virtual_store.json``，
且绝不覆写任何已有草稿。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from agent_video.jianying import default_draft_root, next_available_title
from .rebuild_align import plan_aligned_spans
from .store import utc_now_iso

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
DEFAULT_FPS = 30.0
MIN_CLIP_US = 50_000  # 50ms minimum valid segment duration
MIN_SUBTITLE_MS = 20


def _new_uuid() -> str:
    return str(uuid.uuid4()).upper()


def _posix_path(path: Path) -> str:
    return str(path).replace("\\", "/")


def _sanitize_draft_name(raw: str) -> str:
    cleaned = re.sub(r"[\\/:*?\"<>|]+", "", str(raw or "")).strip(" .")
    return cleaned or "AI重构草稿"


def probe_video_metadata(video_path: str | Path) -> dict[str, Any]:
    """通过 ffprobe 探测成品视频宽高、帧率与总时长（微秒）；失败时安全降级默认值。"""
    result = {
        "width": DEFAULT_WIDTH,
        "height": DEFAULT_HEIGHT,
        "fps": DEFAULT_FPS,
        "duration_us": 0,
    }
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return result

    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    cmd = [
        ffprobe,
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            creationflags=flags,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return result
        payload = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return result

    streams = payload.get("streams") if isinstance(payload, dict) else None
    if isinstance(streams, list):
        for stream in streams:
            if not isinstance(stream, dict) or stream.get("codec_type") != "video":
                continue
            try:
                w = int(stream.get("width") or 0)
                h = int(stream.get("height") or 0)
                if w > 0 and h > 0:
                    result["width"] = w
                    result["height"] = h
            except (TypeError, ValueError):
                pass
            rate_str = str(stream.get("avg_frame_rate") or stream.get("r_frame_rate") or "")
            if "/" in rate_str:
                num_s, den_s = rate_str.split("/", 1)
                try:
                    num, den = float(num_s), float(den_s)
                    if num > 0 and den > 0:
                        fps = round(num / den, 3)
                        if 5.0 <= fps <= 120.0:
                            result["fps"] = fps
                except ValueError:
                    pass
            if stream.get("duration"):
                try:
                    dur_s = float(stream["duration"])
                    if dur_s > 0:
                        result["duration_us"] = int(round(dur_s * 1_000_000))
                except (TypeError, ValueError):
                    pass
            break

    fmt = payload.get("format") if isinstance(payload, dict) else None
    if isinstance(fmt, dict) and fmt.get("duration") and result["duration_us"] <= 0:
        try:
            dur_s = float(fmt["duration"])
            if dur_s > 0:
                result["duration_us"] = int(round(dur_s * 1_000_000))
        except (TypeError, ValueError):
            pass

    return result


def _collect_existing_draft_names(draft_root: Path) -> set[str]:
    names: set[str] = set()
    if draft_root.is_dir():
        try:
            for entry in draft_root.iterdir():
                names.add(entry.name)
        except OSError:
            pass
    registry = draft_root / "root_meta_info.json"
    if registry.is_file():
        try:
            data = json.loads(registry.read_text(encoding="utf-8-sig"))
            stores = data.get("all_draft_store") if isinstance(data, dict) else []
            if isinstance(stores, str):
                stores = json.loads(stores)
            if isinstance(stores, list):
                for item in stores:
                    if isinstance(item, dict):
                        name = str(item.get("draft_name") or "").strip()
                        if name:
                            names.add(name)
        except (OSError, ValueError):
            pass
    return names


def allocate_draft_dir(
    draft_root: Path,
    *,
    video_stem: str,
    requested_name: str | None = None,
) -> tuple[str, Path]:
    """在剪映草稿根目录分配绝不重名的新草稿目录名与路径。"""
    draft_root.mkdir(parents=True, exist_ok=True)
    existing = _collect_existing_draft_names(draft_root)
    existing_lower = {name.casefold() for name in existing}

    if requested_name and str(requested_name).strip():
        base = _sanitize_draft_name(requested_name)
        candidate = base
        idx = 1
        while candidate.casefold() in existing_lower or (draft_root / candidate).exists():
            candidate = f"{base}-{idx}"
            idx += 1
        return candidate, draft_root / candidate

    # 默认命名：<原片名>-AI重构；若已存在冲突则借助 next_available_title 保证唯一
    default_base = _sanitize_draft_name(f"{video_stem}-AI重构")
    if default_base.casefold() not in existing_lower and not (draft_root / default_base).exists():
        return default_base, draft_root / default_base

    candidate = next_available_title(default_base, existing, export_dir=draft_root)
    idx = 1
    while (draft_root / candidate).exists():
        candidate = f"{default_base}-{idx}"
        idx += 1
    return candidate, draft_root / candidate


def _build_subtitle_material(text_id: str, text: str) -> dict[str, Any]:
    clean_text = str(text or "").strip()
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
        "background_height": 0.14,
        "background_horizontal_offset": 0.0,
        "background_round_radius": 0.0,
        "background_style": 0,
        "background_vertical_offset": 0.0,
        "background_width": 0.14,
        "bold_width": 0.0,
        "border_alpha": 1.0,
        "border_color": "#000000",
        "border_width": 0.08,
        "check_flag": 7,
        "content": rich_content,
        "font_category_id": "",
        "font_category_name": "",
        "font_id": "",
        "font_name": "",
        "font_path": "",
        "font_resource_id": "",
        "font_size": 7.0,
        "font_title": "none",
        "global_alpha": 1.0,
        "group_id": "",
        "has_shadow": False,
        "is_rich_text": False,
        "italic_degree": 0,
        "letter_spacing": 0.0,
        "line_feed": 1,
        "line_max_width": 0.82,
        "line_spacing": 0.02,
        "recognize_task_id": "",
        "recognize_type": 0,
        "shadow_alpha": 0.9,
        "shadow_angle": -45.0,
        "shadow_color": "",
        "shadow_distance": 5.0,
        "shadow_point": {"x": 0.6363961030678928, "y": -0.6363961030678928},
        "shadow_smoothing": 0.45,
        "style_name": "",
        "sub_type": 0,
        "text_alpha": 1.0,
        "text_color": "#FFFFFF",
        "text_size": 30,
        "underline": False,
        "underline_offset": 0.22,
        "underline_width": 0.05,
    }


def _build_draft_content(
    *,
    draft_id: str,
    video_path: Path,
    meta: dict[str, Any],
    clips: list[dict[str, Any]],
    source_clauses: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], int, int, int]:
    """构建标准明文 ``draft_content.json``，返回 ``(content_dict, clip_count, video_segment_count, total_us)``。"""
    width = int(meta.get("width") or DEFAULT_WIDTH)
    height = int(meta.get("height") or DEFAULT_HEIGHT)
    fps = float(meta.get("fps") or DEFAULT_FPS)
    probed_dur_us = int(meta.get("duration_us") or 0)
    probed_dur_ms = int(probed_dur_us // 1000) if probed_dur_us > 0 else 0

    spans, clip_count = plan_aligned_spans(
        video_path=video_path,
        clips=clips,
        probed_dur_ms=probed_dur_ms,
        source_clauses=source_clauses,
    )

    max_span_end_us = max((span["src_end_ms"] * 1000 for span in spans), default=0)
    source_duration_us = probed_dur_us if probed_dur_us > 0 else max(max_span_end_us, 1_000_000)

    video_materials: list[dict[str, Any]] = []
    speed_materials: list[dict[str, Any]] = []
    canvas_materials: list[dict[str, Any]] = []
    scm_materials: list[dict[str, Any]] = []
    vocal_materials: list[dict[str, Any]] = []
    text_materials: list[dict[str, Any]] = []
    anim_materials: list[dict[str, Any]] = []

    video_segments: list[dict[str, Any]] = []
    text_segments: list[dict[str, Any]] = []

    video_path_str = _posix_path(video_path)
    video_name = video_path.name
    cursor_us = 0

    for span in spans:
        src_start_ms = int(span["src_start_ms"])
        src_end_ms = int(span["src_end_ms"])
        src_start_us = src_start_ms * 1000
        src_end_us = src_end_ms * 1000
        if probed_dur_us > 0:
            if src_start_us >= probed_dur_us:
                continue
            src_end_us = min(src_end_us, probed_dur_us)

        dur_us = src_end_us - src_start_us
        if dur_us < MIN_CLIP_US:
            continue

        mat_id = _new_uuid()
        speed_id = _new_uuid()
        canvas_id = _new_uuid()
        scm_id = _new_uuid()
        vocal_id = _new_uuid()

        video_materials.append({
            "id": mat_id,
            "type": "video",
            "path": video_path_str,
            "material_name": video_name,
            "material_id": "",
            "category_name": "local",
            "duration": source_duration_us,
            "width": width,
            "height": height,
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
            "local_material_id": "",
            "media_path": "",
            "source_platform": 0,
            "stable": {"matrix_path": "", "stable_level": 0, "time_range": {"duration": 0, "start": 0}},
            "matting": {"flag": 0, "has_use_quick_brush": False, "has_use_quick_eraser": False, "interactiveTime": [], "path": "", "strokes": []},
            "video_algorithm": {"algorithms": [], "deflicker": None, "motion_blur_config": None, "noise_reduction": None, "path": "", "quality_enhance": None, "time_range": None},
        })
        speed_materials.append({"id": speed_id, "type": "speed", "mode": 0, "speed": 1.0, "curve_speed": None})
        canvas_materials.append({
            "id": canvas_id,
            "type": "canvas_color",
            "album_image": "",
            "blur": 0.0,
            "color": "",
            "image": "",
            "image_id": "",
            "image_name": "",
            "source_platform": 0,
            "team_id": "",
        })
        scm_materials.append({"id": scm_id, "type": "none", "audio_channel_mapping": 0, "is_config_open": False})
        vocal_materials.append({"id": vocal_id, "type": "vocal_separation", "choice": 0, "production_path": "", "removed_sounds": [], "time_range": None})

        seg_target = {"start": cursor_us, "duration": dur_us}
        video_segments.append({
            "id": _new_uuid(),
            "material_id": mat_id,
            "source_timerange": {"start": src_start_us, "duration": dur_us},
            "target_timerange": dict(seg_target),
            "render_timerange": {"start": 0, "duration": 0},
            "speed": 1.0,
            "volume": 1.0,
            "last_nonzero_volume": 1.0,
            "visible": True,
            "reverse": False,
            "intensifies_audio": False,
            "is_tone_modify": False,
            "cartoon": False,
            "render_index": 0,
            "track_render_index": 0,
            "track_attribute": 0,
            "clip": {
                "alpha": 1.0,
                "flip": {"horizontal": False, "vertical": False},
                "rotation": 0.0,
                "scale": {"x": 1.0, "y": 1.0},
                "transform": {"x": 0.0, "y": 0.0},
            },
            "uniform_scale": {"on": True, "value": 1.0},
            "hdr_settings": {"intensity": 1.0, "mode": 1, "nits": 1000},
            "extra_material_refs": [speed_id, canvas_id, scm_id, vocal_id],
            "common_keyframes": [],
            "keyframe_refs": [],
            "enable_adjust": True,
            "enable_color_correct_adjust": False,
            "enable_color_curves": True,
            "enable_color_match_adjust": False,
            "enable_color_wheels": True,
            "enable_hsl": False,
            "enable_lut": True,
            "enable_smart_color_adjust": False,
            "source": "segmentsourcenormal",
        })

        # 字幕轨按每条 clip 相对于 span 起点的精确偏移独立生成，严禁重叠或超出视频段终点
        span_end_clamped_ms = int(src_end_us // 1000)
        span_target_end_us = cursor_us + dur_us
        prev_sub_src_end_ms = src_start_ms
        for clip in span["clips"]:
            text = str(clip.get("text") or "").strip()
            if not text:
                continue
            sub_start_ms = max(src_start_ms, prev_sub_src_end_ms, int(clip["start_ms"]))
            sub_end_ms = min(span_end_clamped_ms, int(clip["end_ms"]))
            if sub_end_ms - sub_start_ms < MIN_SUBTITLE_MS:
                continue
            sub_start_us = cursor_us + (sub_start_ms - src_start_ms) * 1000
            sub_end_us = min(span_target_end_us, cursor_us + (sub_end_ms - src_start_ms) * 1000)
            if sub_end_us - sub_start_us < MIN_SUBTITLE_MS * 1000:
                continue
            prev_sub_src_end_ms = sub_end_ms
            sub_target = {
                "start": sub_start_us,
                "duration": sub_end_us - sub_start_us,
            }
            text_id = _new_uuid()
            anim_id = _new_uuid()
            text_materials.append(_build_subtitle_material(text_id, text))
            anim_materials.append({"id": anim_id, "type": "sticker_animation", "animations": []})
            text_segments.append({
                "id": _new_uuid(),
                "material_id": text_id,
                "target_timerange": sub_target,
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
                "extra_material_refs": [anim_id],
                "common_keyframes": [],
                "keyframe_refs": [],
                "enable_adjust": False,
                "source": "segmentsourcenormal",
            })

        cursor_us += dur_us

    tracks: list[dict[str, Any]] = [
        {
            "id": _new_uuid(),
            "type": "video",
            "attribute": 0,
            "flag": 0,
            "is_default_name": True,
            "name": "",
            "segments": video_segments,
        }
    ]
    if text_segments:
        tracks.append({
            "id": _new_uuid(),
            "type": "text",
            "attribute": 0,
            "flag": 1,
            "is_default_name": True,
            "name": "",
            "segments": text_segments,
        })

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

    content: dict[str, Any] = {
        "id": draft_id,
        "version": 360000,
        "new_version": "110.0.0",
        "fps": fps,
        "duration": cursor_us,
        "canvas_config": {
            "width": width,
            "height": height,
            "ratio": "original",
        },
        "color_space": 0,
        "config": {
            "adjust_max_index": 1,
            "attachment_info": [],
            "combination_max_index": 1,
            "export_range": None,
            "extract_audio_last_index": 1,
            "lyrics_recognition_id": "",
            "lyrics_sync": True,
            "lyrics_taskinfo": [],
            "maintrack_adsorb": True,
            "material_save_mode": 0,
            "original_sound_last_index": 1,
            "record_audio_last_index": 1,
            "sticker_max_index": 1,
            "subtitle_recognition_id": "",
            "subtitle_sync": True,
            "subtitle_taskinfo": [],
            "system_font_list": [],
            "video_mute": False,
            "zoom_info_params": None,
        },
        "create_time": 0,
        "update_time": 0,
        "path": "",
        "platform": platform_info,
        "last_modified_platform": dict(platform_info),
        "keyframes": {
            "adjusts": [],
            "audios": [],
            "effects": [],
            "filters": [],
            "handwrites": [],
            "stickers": [],
            "texts": [],
            "videos": [],
        },
        "materials": {
            "ai_translates": [],
            "audio_balances": [],
            "audio_effects": [],
            "audio_fades": [],
            "audio_track_indexes": [],
            "audios": [],
            "beats": [],
            "canvases": canvas_materials,
            "chromas": [],
            "color_curves": [],
            "digital_humans": [],
            "drafts": [],
            "effects": [],
            "flowers": [],
            "green_screens": [],
            "handwrites": [],
            "hsl": [],
            "images": [],
            "log_color_wheels": [],
            "loudnesses": [],
            "manual_deformations": [],
            "masks": [],
            "material_animations": anim_materials,
            "material_colors": [],
            "multi_language_refs": [],
            "placeholder_infos": [],
            "placeholders": [],
            "plugin_effects": [],
            "primary_color_wheels": [],
            "realtime_denoises": [],
            "shapes": [],
            "smart_crops": [],
            "smart_relights": [],
            "sound_channel_mappings": scm_materials,
            "speeds": speed_materials,
            "stickers": [],
            "tail_leaders": [],
            "text_templates": [],
            "texts": text_materials,
            "time_marks": [],
            "transitions": [],
            "video_effects": [],
            "video_trackings": [],
            "videos": video_materials,
            "vocal_beautifys": [],
            "vocal_separations": vocal_materials,
        },
        "tracks": tracks,
        "mixed_track_mode_on": False,
        "render_index_track_mode_on": False,
        "function_assistant_info": {},
        "smart_ads_info": {},
        "uneven_animation_template_info": {},
    }
    return content, clip_count, len(video_segments), cursor_us


def _build_draft_meta_info(
    *,
    draft_id: str,
    draft_name: str,
    draft_dir: Path,
    draft_root: Path,
    total_us: int,
    video_path: Path,
    video_meta: dict[str, Any],
) -> dict[str, Any]:
    now_us = int(time.time() * 1_000_000)
    try:
        file_size = int(video_path.stat().st_size)
    except OSError:
        file_size = 0
    return {
        "cloud_draft_cover": False,
        "cloud_draft_sync": False,
        "cloud_package_completed_time": "",
        "draft_cloud_capcut_purchase_info": "",
        "draft_cloud_last_action_download": False,
        "draft_cloud_package_type": "",
        "draft_cloud_purchase_info": "",
        "draft_cloud_template_id": "",
        "draft_cloud_tutorial_info": "",
        "draft_cloud_videocut_purchase_info": "",
        "draft_cover": "",
        "draft_deeplink_url": "",
        "draft_enterprise_info": {
            "draft_enterprise_extra": "",
            "draft_enterprise_id": "",
            "draft_enterprise_name": "",
            "enterprise_material": [],
        },
        "draft_fold_path": _posix_path(draft_dir),
        "draft_has_unfinished_aigc_video_effect": False,
        "draft_id": draft_id,
        "draft_is_ae_produce": False,
        "draft_is_ai_packaging_used": False,
        "draft_is_ai_shorts": False,
        "draft_is_ai_translate": False,
        "draft_is_article_video_draft": False,
        "draft_is_cloud_temp_draft": False,
        "draft_is_from_deeplink": "false",
        "draft_is_infinite_canvas_draft": False,
        "draft_is_invisible": False,
        "draft_is_pippit_draft": False,
        "draft_is_web_article_video": False,
        "draft_materials": [
            {"type": 0, "value": [
                {
                    "create_time": int(now_us // 1_000_000),
                    "duration": int(video_meta.get("duration_us") or total_us),
                    "extra_info": video_path.name,
                    "file_Path": _posix_path(video_path),
                    "height": int(video_meta.get("height") or DEFAULT_HEIGHT),
                    "id": _new_uuid(),
                    "import_time": int(now_us // 1_000_000),
                    "import_time_ms": int(now_us // 1000),
                    "metetype": "video",
                    "roughcut_time_range": {"duration": -1, "start": -1},
                    "sub_time_range": {"duration": -1, "start": -1},
                    "type": 0,
                    "width": int(video_meta.get("width") or DEFAULT_WIDTH),
                }
            ]},
            {"type": 1, "value": []},
            {"type": 2, "value": []},
            {"type": 3, "value": []},
            {"type": 6, "value": []},
            {"type": 7, "value": []},
            {"type": 8, "value": []},
        ],
        "draft_materials_copied_info": [],
        "draft_name": draft_name,
        "draft_need_rename_folder": False,
        "draft_new_version": "",
        "draft_removable_storage_device": "",
        "draft_root_path": _posix_path(draft_root),
        "draft_segment_extra_info": [],
        "draft_timeline_materials_size_": file_size,
        "draft_type": "",
        "tm_draft_cloud_completed": "",
        "tm_draft_cloud_entry_id": -1,
        "tm_draft_cloud_modified": 0,
        "tm_draft_cloud_parent_entry_id": -1,
        "tm_draft_cloud_space_id": -1,
        "tm_draft_cloud_user_id": -1,
        "tm_draft_create": now_us,
        "tm_draft_modified": now_us,
        "tm_draft_removed": 0,
        "tm_duration": total_us,
    }


def _build_draft_virtual_store() -> dict[str, Any]:
    return {
        "draft_materials": [],
        "draft_virtual_store": [
            {
                "type": 0,
                "value": [
                    {
                        "creation_time": 0,
                        "display_name": "",
                        "filter_type": 0,
                        "id": "",
                        "import_time": 0,
                        "import_time_us": 0,
                        "material_color_tag": "",
                        "sort_sub_type": 0,
                        "sort_type": 0,
                        "subdraft_filter_type": 0,
                    }
                ],
            },
            {"type": 1, "value": []},
        ],
    }


def _write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def build_jianying_rebuild_draft(
    *,
    video_path: str | Path,
    clips: list[dict[str, Any]],
    draft_name: str | None = None,
    draft_root: str | Path | None = None,
    video_meta: dict[str, Any] | None = None,
    source_clauses: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """根据人工确认后的片段列表，在本机剪映草稿目录新建标准明文重构草稿。

    绝不修改原草稿、不生成 ``crypto_key_store.dat``，直接打开剪映刷新草稿箱即可继续精修。
    """
    src_video = Path(video_path).expanduser().resolve()
    if not src_video.is_file():
        raise FileNotFoundError(f"成品视频文件不存在：{src_video}")
    if not clips:
        raise ValueError("至少需要保留 1 个有效片段才能生成剪映重构草稿")

    root = Path(draft_root).expanduser().resolve() if draft_root else default_draft_root().resolve()
    final_name, draft_dir = allocate_draft_dir(
        root,
        video_stem=src_video.stem,
        requested_name=draft_name,
    )
    meta = dict(video_meta) if isinstance(video_meta, dict) else probe_video_metadata(src_video)
    draft_id = _new_uuid()

    content, clip_count, video_segment_count, total_us = _build_draft_content(
        draft_id=draft_id,
        video_path=src_video,
        meta=meta,
        clips=clips,
        source_clauses=source_clauses,
    )
    if video_segment_count <= 0 or total_us <= 0:
        raise ValueError("所选片段没有有效的时间戳区间（需包含 start_ms/end_ms 且时长大于 0），无法生成草稿")

    meta_info = _build_draft_meta_info(
        draft_id=draft_id,
        draft_name=final_name,
        draft_dir=draft_dir,
        draft_root=root,
        total_us=total_us,
        video_path=src_video,
        video_meta=meta,
    )
    virtual_store = _build_draft_virtual_store()

    draft_dir.mkdir(parents=True, exist_ok=False)
    _write_json(draft_dir / "draft_content.json", content)
    _write_json(draft_dir / "draft_meta_info.json", meta_info)
    _write_json(draft_dir / "draft_virtual_store.json", virtual_store)

    return {
        "draft_id": draft_id,
        "draft_name": final_name,
        "draft_dir": str(draft_dir),
        "clip_count": clip_count,
        "video_segment_count": video_segment_count,
        "duration_ms": int(round(total_us / 1000.0)),
        "video_path": str(src_video),
        "created_at": utc_now_iso(),
    }
