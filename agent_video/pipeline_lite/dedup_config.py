# -*- coding: utf-8 -*-
"""pipeline_lite 直发成片去重配置中心：独立持久化、素材扫描、随机抽选与任务快照。"""
from __future__ import annotations

import copy
import json
import os
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEDUP_CONFIG_FILENAME = "pipeline_lite_dedup.json"
EXPORT_MODES = ("segments", "merged", "both")

PIP_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
PIP_VIDEO_EXTS = frozenset({".mp4", ".mov"})
STICKER_EXTS = frozenset({".png", ".gif", ".webp"})

BUNDLED_FONTS_DIR = Path(__file__).resolve().parent / "assets" / "fonts"
BUNDLED_FONT_PATH = BUNDLED_FONTS_DIR / "NotoSansSC-VF.ttf"
BUNDLED_FONT_FAMILY = "Noto Sans SC"
BUNDLED_FONT_LICENSE_PATH = BUNDLED_FONTS_DIR / "OFL-LICENSE.txt"

DEFAULT_DEDUP_CONFIG: dict[str, Any] = {
    "version": 1,
    "export_mode": "segments",
    "draft_use_dedup_segments": True,
    "burn_subtitles": False,
    "pip": {
        "enabled": True,
        "folder": "",
        "image_opacity": 0.01,
        "video_opacity": 0.01,
        "image_rotate_deg_per_sec": 8.0,
        "blend_mode": "screen",
    },
    "moving_signature": {
        "enabled": True,
        "text": "袁艺灵穿搭精选",
        "opacity": 0.10,
        "font_size": 20,
        "angle_deg": -15.0,
        "cycle_seconds": 32.0,
        "margin_ratio": 0.05,
    },
    "corner_stickers": {
        "enabled": True,
        "folder": "",
        "peek_ratio": 0.07,
        "opacity": 0.55,
        "random_rotate": True,
    },
    "basic_dedup": {
        "micro_zoom": True,
        "zoom_min": 1.02,
        "zoom_max": 1.05,
        "micro_color": True,
        "bgm_ducking": True,
        "bgm_volume": 0.14,
        "strip_metadata": True,
    },
}


def bundled_font_info() -> dict[str, Any]:
    """返回内置免费可商用开源字体元信息，供后端 API 与前端展示。"""
    exists = BUNDLED_FONT_PATH.is_file()
    return {
        "family": BUNDLED_FONT_FAMILY,
        "display_name": "思源黑体（Noto Sans SC）",
        "license": "SIL Open Font License 1.1（100% 免费可商用）",
        "file_name": BUNDLED_FONT_PATH.name,
        "path": str(BUNDLED_FONT_PATH),
        "fonts_dir": str(BUNDLED_FONTS_DIR),
        "license_path": str(BUNDLED_FONT_LICENSE_PATH),
        "available": exists,
        "size_bytes": BUNDLED_FONT_PATH.stat().st_size if exists else 0,
    }


def default_dedup_config() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_DEDUP_CONFIG)


def _as_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in {"1", "true", "yes", "on"}:
            return True
        if low in {"0", "false", "no", "off"}:
            return False
    return default


def _as_float(val: Any, default: float, *, low: float, high: float, digits: int = 4) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        num = default
    if num != num:  # NaN
        num = default
    return round(max(low, min(high, num)), digits)


def _as_int(val: Any, default: int, *, low: int, high: int) -> int:
    try:
        num = int(round(float(val)))
    except (TypeError, ValueError):
        num = default
    return max(low, min(high, num))


def normalize_dedup_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """合并默认值并做安全范围钳制，确保任意缺省/脏字段都不会导致渲染异常。"""
    base = default_dedup_config()
    if not isinstance(raw, dict):
        return base

    raw_export_mode = str(raw.get("export_mode") or base["export_mode"]).strip().lower()
    if raw_export_mode == "merge":
        raw_export_mode = "merged"
    base["export_mode"] = raw_export_mode if raw_export_mode in EXPORT_MODES else "segments"
    base["draft_use_dedup_segments"] = _as_bool(
        raw.get("draft_use_dedup_segments"),
        base["draft_use_dedup_segments"],
    )
    base["burn_subtitles"] = _as_bool(raw.get("burn_subtitles"), base["burn_subtitles"])

    raw_pip = raw.get("pip") if isinstance(raw.get("pip"), dict) else {}
    pip = base["pip"]
    pip["enabled"] = _as_bool(raw_pip.get("enabled"), pip["enabled"])
    pip["folder"] = str(raw_pip.get("folder") or "").strip()
    pip["image_opacity"] = _as_float(raw_pip.get("image_opacity"), pip["image_opacity"], low=0.005, high=0.30)
    pip["video_opacity"] = _as_float(raw_pip.get("video_opacity"), pip["video_opacity"], low=0.005, high=0.30)
    pip["image_rotate_deg_per_sec"] = _as_float(
        raw_pip.get("image_rotate_deg_per_sec"),
        pip["image_rotate_deg_per_sec"],
        low=-60.0,
        high=60.0,
        digits=2,
    )
    blend = str(raw_pip.get("blend_mode") or "screen").strip().lower()
    pip["blend_mode"] = blend if blend in {"screen", "lighten", "addition"} else "screen"

    raw_sig = raw.get("moving_signature") if isinstance(raw.get("moving_signature"), dict) else {}
    sig = base["moving_signature"]
    sig["enabled"] = _as_bool(raw_sig.get("enabled"), sig["enabled"])
    text_val = str(raw_sig.get("text") if "text" in raw_sig else sig["text"]).strip()
    sig["text"] = text_val[:40] if text_val else DEFAULT_DEDUP_CONFIG["moving_signature"]["text"]
    sig["opacity"] = _as_float(raw_sig.get("opacity"), sig["opacity"], low=0.02, high=0.60)
    sig["font_size"] = _as_int(raw_sig.get("font_size"), sig["font_size"], low=12, high=48)
    sig["angle_deg"] = _as_float(raw_sig.get("angle_deg"), sig["angle_deg"], low=-45.0, high=45.0, digits=1)
    sig["cycle_seconds"] = _as_float(raw_sig.get("cycle_seconds"), sig["cycle_seconds"], low=8.0, high=120.0, digits=2)
    sig["margin_ratio"] = _as_float(raw_sig.get("margin_ratio"), sig["margin_ratio"], low=0.02, high=0.18, digits=3)

    raw_cs = raw.get("corner_stickers") if isinstance(raw.get("corner_stickers"), dict) else {}
    cs = base["corner_stickers"]
    cs["enabled"] = _as_bool(raw_cs.get("enabled"), cs["enabled"])
    cs["folder"] = str(raw_cs.get("folder") or "").strip()
    cs["peek_ratio"] = _as_float(raw_cs.get("peek_ratio"), cs["peek_ratio"], low=0.02, high=0.16, digits=3)
    cs["opacity"] = _as_float(raw_cs.get("opacity"), cs["opacity"], low=0.02, high=0.90)
    cs["random_rotate"] = _as_bool(raw_cs.get("random_rotate"), cs["random_rotate"])

    raw_basic = raw.get("basic_dedup") if isinstance(raw.get("basic_dedup"), dict) else {}
    basic = base["basic_dedup"]
    basic["micro_zoom"] = _as_bool(raw_basic.get("micro_zoom"), basic["micro_zoom"])
    z_min = _as_float(raw_basic.get("zoom_min"), basic["zoom_min"], low=1.00, high=1.12, digits=3)
    z_max = _as_float(raw_basic.get("zoom_max"), basic["zoom_max"], low=1.00, high=1.15, digits=3)
    if z_max < z_min:
        z_max = z_min
    basic["zoom_min"] = z_min
    basic["zoom_max"] = z_max
    basic["micro_color"] = _as_bool(raw_basic.get("micro_color"), basic["micro_color"])
    basic["bgm_ducking"] = _as_bool(raw_basic.get("bgm_ducking"), basic["bgm_ducking"])
    basic["bgm_volume"] = _as_float(raw_basic.get("bgm_volume"), basic["bgm_volume"], low=0.02, high=0.45, digits=3)
    basic["strip_metadata"] = _as_bool(raw_basic.get("strip_metadata"), basic["strip_metadata"])

    return base


def resolve_dedup_config_path(data_dir: str | Path | None = None, *, project_root: str | Path | None = None) -> Path:
    if data_dir is not None:
        return Path(data_dir).expanduser().resolve() / DEDUP_CONFIG_FILENAME
    if project_root is not None:
        return Path(project_root).expanduser().resolve() / "data" / DEDUP_CONFIG_FILENAME
    env_root = os.environ.get("LIVECUT_PROJECT_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser().resolve() / "data" / DEDUP_CONFIG_FILENAME
    return Path.cwd() / "data" / DEDUP_CONFIG_FILENAME


def load_dedup_config(path: str | Path | None = None) -> dict[str, Any]:
    """从 data/pipeline_lite_dedup.json 读取并规范化配置；文件不存在或损坏时安全回落默认配置。"""
    target = Path(path).expanduser().resolve() if path is not None else resolve_dedup_config_path()
    if not target.is_file():
        return default_dedup_config()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default_dedup_config()
    return normalize_dedup_config(raw if isinstance(raw, dict) else None)


def save_dedup_config(path: str | Path, config: dict[str, Any]) -> dict[str, Any]:
    """原子持久化去重配置到指定 JSON 路径并返回规范化后的配置。"""
    target = Path(path).expanduser().resolve()
    normalized = normalize_dedup_config(config)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(json.dumps(normalized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return normalized


def reset_dedup_config(path: str | Path) -> dict[str, Any]:
    """将去重配置恢复为默认值并持久化。"""
    return save_dedup_config(path, default_dedup_config())


def _iter_visible_files(root: Path) -> list[Path]:
    files: list[Path] = []
    if not root.is_dir():
        return files
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fname in sorted(filenames):
            if fname.startswith("."):
                continue
            files.append(Path(dirpath) / fname)
    return files


def scan_dedup_folder(folder: str | Path | None, *, kind: str = "pip", sample_limit: int = 8) -> dict[str, Any]:
    """扫描本机素材目录，统计图片、视频或贴纸数量与示例文件名。"""
    folder_str = str(folder or "").strip()
    if not folder_str:
        return {
            "folder": "",
            "kind": kind,
            "exists": False,
            "image_count": 0,
            "video_count": 0,
            "sticker_count": 0,
            "total_count": 0,
            "image_samples": [],
            "video_samples": [],
            "sticker_samples": [],
            "message": "未填写文件夹路径",
        }
    root = Path(folder_str).expanduser()
    if not root.is_dir():
        return {
            "folder": folder_str,
            "kind": kind,
            "exists": False,
            "image_count": 0,
            "video_count": 0,
            "sticker_count": 0,
            "total_count": 0,
            "image_samples": [],
            "video_samples": [],
            "sticker_samples": [],
            "message": "文件夹不存在或无法访问",
        }

    images: list[Path] = []
    videos: list[Path] = []
    stickers: list[Path] = []
    for p in _iter_visible_files(root):
        ext = p.suffix.lower()
        if ext in PIP_IMAGE_EXTS:
            images.append(p)
        if ext in PIP_VIDEO_EXTS:
            videos.append(p)
        if ext in STICKER_EXTS:
            stickers.append(p)

    if kind == "stickers":
        total = len(stickers)
        msg = (
            f"检测到 {len(stickers)} 个贴纸素材（.png/.gif/.webp）"
            if stickers
            else "目录存在但未检测到 .png/.gif/.webp 贴纸，将自动使用内置零版权柔光星光角标兜底"
        )
    else:
        total = len(images) + len(videos)
        if images and videos:
            msg = f"检测到 {len(images)} 张图片 + {len(videos)} 个视频，每次剪辑随机抽取 1 图 + 1 视频组合叠加"
        elif images:
            msg = f"检测到 {len(images)} 张图片（0 个视频），将优雅降级为仅叠加旋转图片层"
        elif videos:
            msg = f"检测到 {len(videos)} 个视频（0 张图片），将优雅降级为仅叠加静音视频层"
        else:
            msg = "目录存在但未检测到 .png/.jpg/.jpeg/.webp 图片或 .mp4/.mov 视频，渲染时将自动跳过"

    return {
        "folder": str(root.resolve()),
        "kind": kind,
        "exists": True,
        "image_count": len(images),
        "video_count": len(videos),
        "sticker_count": len(stickers),
        "total_count": total,
        "image_samples": [p.name for p in images[:sample_limit]],
        "video_samples": [p.name for p in videos[:sample_limit]],
        "sticker_samples": [p.name for p in stickers[:sample_limit]],
        "message": msg,
    }


def pick_pip_materials(
    folder: str | Path | None,
    *,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """从指定本机画中画文件夹随机抽取 1 张图片 + 1 个视频；缺任一类型优雅降级，空/不存在跳过不报错。"""
    folder_str = str(folder or "").strip()
    if not folder_str:
        return {"image": None, "video": None, "image_name": None, "video_name": None, "skipped_reason": "empty_folder_config"}
    root = Path(folder_str).expanduser()
    if not root.is_dir():
        return {"image": None, "video": None, "image_name": None, "video_name": None, "skipped_reason": "folder_not_found"}

    images: list[Path] = []
    videos: list[Path] = []
    for p in _iter_visible_files(root):
        ext = p.suffix.lower()
        if ext in PIP_IMAGE_EXTS:
            images.append(p)
        elif ext in PIP_VIDEO_EXTS:
            videos.append(p)

    if not images and not videos:
        return {"image": None, "video": None, "image_name": None, "video_name": None, "skipped_reason": "no_supported_media"}

    chooser = rng or random.Random()
    picked_img = chooser.choice(images) if images else None
    picked_vid = chooser.choice(videos) if videos else None
    return {
        "image": str(picked_img.resolve()) if picked_img else None,
        "video": str(picked_vid.resolve()) if picked_vid else None,
        "image_name": picked_img.name if picked_img else None,
        "video_name": picked_vid.name if picked_vid else None,
        "skipped_reason": None,
    }


def pick_corner_stickers(
    folder: str | Path | None,
    *,
    count: int = 4,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """为四角抽选贴纸素材；目录为空或无素材时返回 source='procedural' 指示程序化零版权兜底。"""
    folder_str = str(folder or "").strip()
    if not folder_str:
        return {"source": "procedural", "files": [], "names": []}
    root = Path(folder_str).expanduser()
    if not root.is_dir():
        return {"source": "procedural", "files": [], "names": []}

    stickers = [p for p in _iter_visible_files(root) if p.suffix.lower() in STICKER_EXTS]
    if not stickers:
        return {"source": "procedural", "files": [], "names": []}

    chooser = rng or random.Random()
    if len(stickers) >= count:
        chosen = chooser.sample(stickers, count)
    else:
        chosen = [chooser.choice(stickers) for _ in range(count)]
    return {
        "source": "folder",
        "files": [str(p.resolve()) for p in chosen],
        "names": [p.name for p in chosen],
    }


def build_dedup_snapshot(
    config: dict[str, Any],
    *,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """在任务启动时冻结本次生效的去重配置与随机抽中的素材清单。"""
    effective = normalize_dedup_config(config)
    chooser = rng or random.Random()

    pip_cfg = effective["pip"]
    pip_pick = (
        pick_pip_materials(pip_cfg.get("folder"), rng=chooser)
        if pip_cfg.get("enabled")
        else {"image": None, "video": None, "image_name": None, "video_name": None, "skipped_reason": "disabled"}
    )

    cs_cfg = effective["corner_stickers"]
    sticker_pick = (
        pick_corner_stickers(cs_cfg.get("folder"), count=4, rng=chooser)
        if cs_cfg.get("enabled")
        else {"source": "disabled", "files": [], "names": []}
    )

    return {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "effective_config": effective,
        "selected_assets": {
            "pip_image": pip_pick["image"],
            "pip_image_name": pip_pick["image_name"],
            "pip_video": pip_pick["video"],
            "pip_video_name": pip_pick["video_name"],
            "pip_skipped_reason": pip_pick["skipped_reason"],
            "corner_sticker_source": sticker_pick["source"],
            "corner_stickers": sticker_pick["files"],
            "corner_sticker_names": sticker_pick["names"],
            "signature_font": BUNDLED_FONT_PATH.name,
            "signature_font_family": BUNDLED_FONT_FAMILY,
        },
    }


def write_dedup_snapshot(workspace: str | Path, snapshot: dict[str, Any]) -> Path:
    ws = Path(workspace).expanduser().resolve()
    ws.mkdir(parents=True, exist_ok=True)
    snap_path = ws / "dedup_snapshot.json"
    snap_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return snap_path
