# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）抖音去重与配乐后处理接通（复用 agent_video/postprocess/，无素材时优雅降级）。"""
from __future__ import annotations

import hashlib
import os
import random
from pathlib import Path
from typing import Any

from ..pipeline.run import next_available_output

SETUP_HINT = (
    "补配方法：在「视频后处理」页面（#/postprocess）生成或扫描画中画视频/图片素材文件夹，"
    "并导入或生成配乐（BGM）音频后，爆款精剪将自动叠加画中画、旋转图、进度条、贴纸与低音量 BGM。"
)

_BUILTIN_STICKER_NAMES = {"闪烁星星.gif", "呼吸光环.gif"}


def _asset_valid(asset: dict[str, Any]) -> bool:
    try:
        path = Path(str(asset.get("path") or ""))
        if not path.is_file():
            return False
        stat = path.stat()
        return stat.st_size == asset.get("size") and stat.st_mtime_ns == asset.get("mtime_ns")
    except OSError:
        return False


def _deterministic_rng(seed_key: str) -> random.Random:
    digest = hashlib.sha256(seed_key.encode("utf-8")).hexdigest()
    return random.Random(int(digest[:16], 16))


def _discover_options(service: Any, *, seed_key: str,
                      overrides: dict[str, Any] | None = None
                      ) -> tuple[dict[str, Any] | None, list[str], list[str]]:
    """探测后处理素材库、保存方案与监控目录，组装去重 + 配乐选项。

    返回 ``(options_or_none, applied_effects, missing_pools)``。
    当画中画视频池与配乐池均未就绪（且无有效自定义 recipe）时，返回 ``options=None`` 触发优雅降级。
    """
    lib = service.library()
    all_assets = [a for a in (lib.get("assets") or []) if _asset_valid(a)]
    by_id = {a["id"]: a for a in all_assets}
    progress_ids = [pid for pid in (lib.get("progress_ids") or []) if pid in by_id]
    progress_modes = lib.get("progress_modes") or {}
    progress_set = set(progress_ids)

    settings = service.settings() or {}
    recipe = settings.get("postprocess_recipe") if isinstance(settings.get("postprocess_recipe"), dict) else {}
    watch_cfg = getattr(getattr(service, "watcher", None), "config", None) or {}

    # 若监控目录已配置且库里还没有对应素材，轻量扫描目录（只读已有文件）
    for kind, key in (("video", "video_dir"), ("image", "image_dir")):
        folder = str(watch_cfg.get(key) or "").strip()
        if folder and Path(folder).is_dir():
            has_kind = any(
                a["kind"] == kind and Path(a["path"]).parent.resolve() == Path(folder).resolve()
                for a in all_assets
            )
            if not has_kind:
                try:
                    scanned = service.scan_folder({"path": folder, "kind": kind})
                    for asset in scanned.get("assets") or []:
                        if _asset_valid(asset) and asset["id"] not in by_id:
                            by_id[asset["id"]] = asset
                            all_assets.append(asset)
                except Exception:
                    pass

    rng = _deterministic_rng(seed_key)

    video_pool = [a["id"] for a in all_assets if a["kind"] == "video"]
    # 排除进度条与贴纸 GIF，保留用户图片或纹理图作为旋转叠加图池
    image_pool = [
        a["id"] for a in all_assets
        if a["kind"] == "image"
        and a["id"] not in progress_set
        and a.get("name") not in _BUILTIN_STICKER_NAMES
    ]
    sticker_pool = [
        a["id"] for a in all_assets
        if a["kind"] == "image" and a.get("name") in _BUILTIN_STICKER_NAMES
    ]
    audio_pool = [a["id"] for a in all_assets if a["kind"] == "audio"]

    # 优先尊重用户保存的 postprocess_recipe 中仍然有效的素材配置
    recipe_videos = [x for x in (recipe.get("pip_video_pool") or []) if x in by_id and by_id[x]["kind"] == "video"]
    recipe_images = [x for x in (recipe.get("pip_image_pool") or []) if x in by_id and by_id[x]["kind"] == "image"]
    if recipe_videos:
        video_pool = recipe_videos
    if recipe_images:
        image_pool = recipe_images

    has_pip_pair = bool(video_pool and image_pool)
    has_audio = bool(audio_pool)
    recipe_pip_asset = recipe.get("pip_asset") if recipe.get("pip_asset") in by_id else None

    missing: list[str] = []
    if not has_pip_pair and not recipe_pip_asset:
        if not video_pool:
            missing.append("画中画视频素材池")
        if not image_pool:
            missing.append("画中画图片素材池")
    if not has_audio:
        missing.append("配乐(BGM)素材池")

    # 既没有画中画素材（无视频池也无自定义 pip_asset），也没有任何配乐池 -> 视为素材池未就绪，优雅降级
    if not has_pip_pair and not recipe_pip_asset and not has_audio:
        return None, [], missing

    options: dict[str, Any] = {
        "original_volume": 1.0,
        "progress": True,
        "pip_opacity": float(recipe.get("pip_opacity", 0.01)),
        "pip_rotation": float(recipe.get("pip_rotation", 15)),
        "pip_rotation_end": float(recipe.get("pip_rotation_end", 999)),
        "sticker_visible": float(recipe.get("sticker_visible", 0.02)),
        "progress_height": int(recipe.get("progress_height", 10)),
    }
    applied: list[str] = []

    if has_pip_pair:
        options["pip_enabled"] = True
        options["pip_video_pool"] = [rng.choice(video_pool)]
        options["pip_image_pool"] = [rng.choice(image_pool)]
        applied.extend(["pip_video", "pip_image_rotate"])
    elif recipe_pip_asset:
        options["pip_asset"] = recipe_pip_asset
        applied.append("pip_asset")

    # 动态进度条（优先 recipe，否则用素材库内置动态进度条，最后回退 solid）
    chosen_progress = recipe.get("progress_asset") if recipe.get("progress_asset") in by_id else None
    if not chosen_progress and progress_ids:
        chosen_progress = rng.choice(progress_ids)
    if chosen_progress:
        options["progress_asset"] = chosen_progress
        options["progress_style"] = progress_modes.get(chosen_progress, "animated")
        applied.append("progress_bar_animated")
    else:
        options["progress_style"] = str(recipe.get("progress_style") or "solid")
        applied.append("progress_bar")

    # 边角微显贴纸
    chosen_sticker = recipe.get("sticker_asset") if recipe.get("sticker_asset") in by_id else None
    if not chosen_sticker and sticker_pool:
        chosen_sticker = rng.choice(sticker_pool)
    if chosen_sticker:
        options["sticker_asset"] = chosen_sticker
        applied.append("sticker")

    # 低音量循环 BGM 混音
    chosen_music = recipe.get("music_asset") if recipe.get("music_asset") in by_id else None
    if not chosen_music and audio_pool:
        chosen_music = rng.choice(audio_pool)
    if chosen_music:
        options["music_asset"] = chosen_music
        options["music_volume"] = float(recipe.get("music_volume", 0.08))
        options["music_loop"] = bool(recipe.get("music_loop", True))
        applied.append("bgm_mix")

    if isinstance(overrides, dict):
        for k, v in overrides.items():
            if k not in {"enabled"} and v is not None:
                options[k] = v

    return options, applied, missing


def apply_pro_cut_postprocess(base_video: str | Path,
                              workdir: str | Path,
                              project_root: str | Path | None = None,
                              *,
                              enabled: bool = True,
                              seed_key: str = "",
                              overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """在爆款精剪基础去重成片完成后自动执行抖音去重 + 配乐后处理。

    - 若后处理素材池未就绪或执行出错，绝不抛出异常中断任务，优雅降级输出基础去重成片；
    - 成功时同时保留基础成片 ``base_output`` 与后处理成片 ``final_output``，方便对比。
    """
    base_path = Path(base_video).resolve()
    ws = Path(workdir).resolve()
    base_rel = os.path.relpath(str(base_path), str(ws))

    if not enabled:
        return {
            "status": "disabled",
            "applied_effects": [],
            "missing": [],
            "reason": "任务配置已关闭自动后处理，直接输出基础去重成片",
            "setup_hint": "",
            "base_output": base_rel,
            "final_output": base_rel,
            "postprocessed_output": None,
        }

    root = Path(
        project_root
        or os.environ.get("LIVECUT_PROJECT_ROOT")
        or Path(__file__).resolve().parents[2]
    ).resolve()

    from ..editor import render as editor_render
    from ..postprocess.service import PostprocessService

    service = None
    try:
        service = PostprocessService(root)
        options, applied_effects, missing = _discover_options(
            service,
            seed_key=seed_key or base_path.name,
            overrides=overrides,
        )
        if options is None:
            return {
                "status": "degraded",
                "applied_effects": [],
                "missing": missing,
                "reason": "后处理素材池未就绪，已降级输出基础去重成片",
                "setup_hint": SETUP_HINT,
                "base_output": base_rel,
                "final_output": base_rel,
                "postprocessed_output": None,
            }

        project = service.prepare(str(base_path), options)
        project["strip_metadata"] = True
        post_output = Path(
            next_available_output(
                str(ws / "deliverables"),
                f"{base_path.stem}-post",
            )
        )
        editor_render.render(project, post_output, strip_metadata=True)
        post_rel = os.path.relpath(str(post_output), str(ws))
        note = "已完成抖音去重与配乐后处理"
        if missing:
            note += f"（部分素材池未配置：{', '.join(missing)}，已跳过对应项）"
        return {
            "status": "applied",
            "applied_effects": applied_effects,
            "missing": missing,
            "reason": note,
            "setup_hint": SETUP_HINT if missing else "",
            "base_output": base_rel,
            "final_output": post_rel,
            "postprocessed_output": post_rel,
        }
    except Exception as exc:  # noqa: BLE001 - 后处理异常必须优雅降级，不得导致爆款精剪任务失败
        return {
            "status": "degraded",
            "applied_effects": [],
            "missing": [],
            "reason": f"后处理素材池未就绪或处理异常（{exc}），已降级输出基础去重成片",
            "setup_hint": SETUP_HINT,
            "base_output": base_rel,
            "final_output": base_rel,
            "postprocessed_output": None,
            "error": str(exc),
        }
    finally:
        if service is not None:
            try:
                service.close()
            except Exception:
                pass
