# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）S6 渲染（元数据清洗 + 轻微防重画面微调）与抖音去重配乐后处理。"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any, Callable

from .. import breath as breath_mod
from ..pipeline.errors import PipelineError
from ..pipeline.render import build_segments, build_virtual_segments, render_video
from ..pipeline.run import _next_render_output, _restore_s4_cleaning
from .config import StageCallback, dump_json, emit
from .postprocess import apply_pro_cut_postprocess


def _deterministic_seed(value: str) -> int:
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()
    return int(digest[:8], 16)


def restore_order_clips(order_data: dict[str, Any]) -> list[dict[str, Any]]:
    """从 order.json 严格恢复已通过口头词清理 + 气口快剪的最终片段列表。"""
    selected = order_data.get("selected_candidates")
    if not isinstance(selected, list) or not selected:
        raise PipelineError("爆款精剪 S4 排序结果缺少 selected_candidates，请重新执行 S4")
    clips = _restore_s4_cleaning(order_data, selected)
    clips = breath_mod.restore(order_data.get("breath_detection"), clips)
    if not clips:
        raise PipelineError("爆款精剪 S4 排序结果为空，无法渲染成片")
    return clips


def run_s6_render(media: str,
                  workdir: str,
                  ordered_clips: list[dict[str, Any]],
                  order_data: dict[str, Any],
                  *,
                  source_name: str,
                  duration: float,
                  clauses_count: int,
                  usable_clauses_count: int,
                  target_seconds: tuple[float, float],
                  model: str,
                  ai_calls: int = 0,
                  output_stem: str | None = None,
                  render_size: tuple[int, int] | None = None,
                  preset: str | None = None,
                  select_visual_fn: Callable[[dict[str, Any]], tuple[float, float]] | None = None,
                  virtual_timeline: Any | None = None,
                  strip_metadata: bool = True,
                  dedup_visual: bool = True,
                  postprocess_enabled: bool = True,
                  postprocess_overrides: dict[str, Any] | None = None,
                  project_root: str | Path | None = None,
                  cache_status: dict[str, Any] | None = None,
                  extra_manifest: dict[str, Any] | None = None,
                  on_stage: StageCallback | None = None) -> dict[str, Any]:
    """执行爆款精剪基础去重渲染 + 自动后处理（无素材时优雅降级），落盘 manifest.json。"""
    emit(on_stage, "render", "start", "爆款精剪 渲染基础去重成片（清洗元数据 + 轻微防重缩放调色）")

    base_output = _next_render_output(workdir, output_stem)
    seed = _deterministic_seed(f"{Path(workdir).name}:{base_output}")

    if virtual_timeline is not None:
        segments = build_virtual_segments(ordered_clips, virtual_timeline)
        render_video(
            media, segments, base_output, workdir,
            width=render_size[0] if render_size else None,
            height=render_size[1] if render_size else None,
            preset=preset, virtual_timeline=virtual_timeline,
            strip_metadata=strip_metadata,
            dedup_visual=dedup_visual,
            dedup_seed=seed,
        )
    else:
        segments = build_segments(ordered_clips, select_visual_fn)
        render_video(
            media, segments, base_output, workdir,
            width=render_size[0] if render_size else None,
            height=render_size[1] if render_size else None,
            preset=preset,
            strip_metadata=strip_metadata,
            dedup_visual=dedup_visual,
            dedup_seed=seed,
        )

    post_info = apply_pro_cut_postprocess(
        base_output, workdir, project_root=project_root,
        enabled=postprocess_enabled,
        seed_key=f"{Path(workdir).name}:{Path(base_output).name}",
        overrides=postprocess_overrides,
    )

    final_output_rel = post_info["final_output"]
    base_output_rel = post_info["base_output"]
    post_output_rel = post_info["postprocessed_output"]

    manifest: dict[str, Any] = {
        "pipeline_version": "pro_cut",
        "source": source_name,
        "timeline_id": virtual_timeline.timeline_id if virtual_timeline else None,
        "virtual_timeline": virtual_timeline.to_dict() if virtual_timeline else None,
        "duration": duration,
        "main_product": order_data.get("main_product") or "",
        "angle": order_data.get("angle") or "",
        "order_sections": order_data.get("sections") or [],
        "hook_seconds": order_data.get("hook_seconds"),
        "quality_gate": order_data.get("quality_gate"),
        "order_prune": order_data.get("order_prune"),
        "filler_cleanup": order_data.get("filler_cleanup"),
        **({"breath_detection": order_data["breath_detection"]} if "breath_detection" in order_data else {}),
        **({"semantic_groups": order_data["semantic_groups"]} if "semantic_groups" in order_data else {}),
        "edit_history": order_data.get("edit_history"),
        "plugins": order_data.get("plugins"),
        "cache": cache_status or {},
        "render_options": {
            "strip_metadata": bool(strip_metadata),
            "dedup_visual": bool(dedup_visual),
            "dedup_seed": seed,
        },
        "base_output": base_output_rel,
        "postprocessed_output": post_output_rel,
        "postprocess": post_info,
        "output": final_output_rel,
        "ai_calls": ai_calls,
        "ai_engine": os.environ.get("PIPELINE_AI_ENGINE") or "llm",
        "ai_provider": os.environ.get("PIPELINE_AI_PROVIDER") or "auto",
        "ai_model": model,
        "target_seconds": {"min": target_seconds[0], "max": target_seconds[1]},
        "total_seconds": round(float(order_data.get("total_seconds") or 0.0), 3),
        "clauses": clauses_count,
        "usable_clauses": usable_clauses_count,
        "segments": segments,
        **(extra_manifest or {}),
    }
    dump_json(os.path.join(workdir, "manifest.json"), manifest)
    emit(
        on_stage, "render", "done",
        f"成片已生成：{final_output_rel}（{manifest['total_seconds']}s）· {post_info['reason']}",
    )
    return manifest
