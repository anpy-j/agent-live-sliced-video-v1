# -*- coding: utf-8 -*-
"""pipeline_lite: 自包含轻量化带货短视频精剪流水线。

提供两条核心输出模式：
- ``VERSION_DRAFT_CLEAN`` ("draft_clean"): AI 去杂底稿（保持原序，写剪映草稿 + 字幕/文案，不渲染 MP4）
- ``VERSION_DIRECT_PUBLISH`` ("direct_publish"): AI 直发成片（重排叙事 + 纠错字幕 + 视觉 B-Roll 垫镜 + 质检门 + 3 轨剪映草稿 + 绿灯直发 MP4）
"""
from __future__ import annotations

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
    "LiteClause",
    "VideoSpan",
    "BRollOverlay",
    "QualityGateReport",
    "LiteRunResult",
    "run_lite_pipeline",
]
