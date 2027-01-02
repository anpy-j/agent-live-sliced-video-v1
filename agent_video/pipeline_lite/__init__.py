# -*- coding: utf-8 -*-
"""pipeline_lite: 自包含轻量化带货短视频精剪流水线。

提供两条核心输出模式：
- ``VERSION_DRAFT_CLEAN`` ("draft_clean"): AI 去杂底稿（保持原序，写剪映草稿 + 字幕/文案，不渲染 MP4）
- ``VERSION_DIRECT_PUBLISH`` ("direct_publish"): AI 直发成片（重排叙事 + 纠错字幕 + 视觉 B-Roll 垫镜 + 质检门 + 3 轨剪映草稿 + 绿灯直发 MP4）
"""
from __future__ import annotations

from .dedup_config import (
    DEFAULT_DEDUP_CONFIG,
    build_dedup_snapshot,
    bundled_font_info,
    load_dedup_config,
    normalize_dedup_config,
    reset_dedup_config,
    save_dedup_config,
    scan_dedup_folder,
)
from .models import (
    BRollOverlay,
    LiteClause,
    LiteRunResult,
    QualityGateReport,
    VERSION_DIRECT_PUBLISH,
    VERSION_DRAFT_CLEAN,
    VideoSpan,
)
from .run import run_lite_pipeline

__all__ = [
    "VERSION_DRAFT_CLEAN",
    "VERSION_DIRECT_PUBLISH",
    "DEFAULT_DEDUP_CONFIG",
    "LiteClause",
    "VideoSpan",
    "BRollOverlay",
    "QualityGateReport",
    "LiteRunResult",
    "run_lite_pipeline",
    "load_dedup_config",
    "save_dedup_config",
    "reset_dedup_config",
    "normalize_dedup_config",
    "scan_dedup_folder",
    "build_dedup_snapshot",
    "bundled_font_info",
]
