# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）独立管线入口（薄编排层，不修改原 V1 任何逻辑与默认配置）。"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, Callable

from ..pipeline.ai import DEFAULT_TIMEOUT, ai_call
from ..pipeline.errors import PipelineError
from ..pipeline.filter import activate_account_vocab
from ..pipeline.run import (
    DEFAULT_JUDGE_BATCH,
    _judge_concurrency,
    _judge_retries,
)
from ..pipeline.split import DEFAULT_MAX_DURATION, DEFAULT_MIN_DURATION
from ..pipeline.units import DEFAULT_MERGE_MAX, DEFAULT_MERGE_MIN
from ..pipeline_plugins import SEMANTIC_IDS
from . import cache
from .config import (
    DEFAULT_TARGET,
    StageCallback,
    consume_rerun_flags,
    dump_json,
    load_required,
    load_pro_cut_job_config,
    resolve_plugins,
)
from .stage_order import run_s4_order
from .stage_render import restore_order_clips, run_s6_render
from .stages_prepare import run_s1_with_cache, run_s2_filter, run_s3_judge


def _resolve_runtime_params(merge_min, merge_max, judge_batch, judge_concurrency, judge_retries):
    return (
        float(os.environ.get("PIPELINE_MERGE_MIN") or DEFAULT_MERGE_MIN) if merge_min is None else float(merge_min),
        float(os.environ.get("PIPELINE_MERGE_MAX") or DEFAULT_MERGE_MAX) if merge_max is None else float(merge_max),
        int(os.environ.get("PIPELINE_JUDGE_BATCH") or DEFAULT_JUDGE_BATCH) if judge_batch is None else int(judge_batch),
        _judge_concurrency(os.environ.get("PIPELINE_JUDGE_CONCURRENCY")) if judge_concurrency is None else int(judge_concurrency),
        _judge_retries(os.environ.get("PIPELINE_JUDGE_RETRIES")) if judge_retries is None else int(judge_retries),
    )


def run_pipeline_stage(media: str, workdir: str, stage: str, *,
                       target_seconds: tuple[float, float] = DEFAULT_TARGET,
                       ai_model: str | None = None,
                       ai_timeout: int = DEFAULT_TIMEOUT,
                       min_duration: float = DEFAULT_MIN_DURATION,
                       merge_min: float | None = None,
                       merge_max: float | None = None,
                       judge_batch: int | None = None,
                       judge_concurrency: int | None = None,
                       judge_retries: int | None = None,
                       product_name: str | None = None,
                       output_stem: str | None = None,
                       render_size: tuple[int, int] | None = None,
                       preset: str | None = None,
                       select_visual_fn: Callable[[dict[str, Any]], tuple[float, float]] | None = None,
                       on_stage: StageCallback | None = None,
                       virtual_timeline: Any | None = None,
                       plugins: dict[str, bool] | None = None,
                       angle: str | None = None,
                       force_refresh_s3: bool | None = None,
                       shared_dir: str | Path | None = None,
                       project_root: str | Path | None = None,
                       strip_metadata: bool | None = None,
                       dedup_visual: bool | None = None,
                       postprocess_enabled: bool | None = None,
                       job_id: str | None = None) -> dict[str, Any]:
    """爆款精剪（pro_cut）单节点重跑（filter / judge / claim_extract / claim_group / order / render）。"""
    if stage not in {"filter", "judge", "order", "render"} | SEMANTIC_IDS:
        raise PipelineError(f"爆款精剪不支持单节点重跑：{stage}")

    media = os.path.abspath(media)
    workdir = os.path.abspath(workdir)
    activate_account_vocab()

    job_cfg = load_pro_cut_job_config(workdir)
    rerun_flags = consume_rerun_flags(workdir)
    resolved_plugins = resolve_plugins(job_cfg, plugins)
    shared = cache.resolve_shared_dir(workdir, shared_dir)
    model = ai_model or os.environ.get("PIPELINE_AI_MODEL") or "auto"
    m_min, m_max, j_batch, j_conc, j_ret = _resolve_runtime_params(
        merge_min, merge_max, judge_batch, judge_concurrency, judge_retries
    )
    source_name = virtual_timeline.title if virtual_timeline is not None else media

    if stage == "filter":
        base = load_required(os.path.join(workdir, "clauses.json"), "S1 子句数据")
        clauses = copy.deepcopy(base["clauses"])
        duration = float(base.get("duration") or 0.0)
        usable, _ = run_s2_filter(
            clauses, workdir, source_name, duration,
            min_duration=min_duration,
            pinyin_enabled=bool(resolved_plugins.get("pinyin", True)),
            on_stage=on_stage,
        )
        dump_json(os.path.join(workdir, "timeline.json"), {
            "source": source_name, "duration": duration,
            "clauses": copy.deepcopy(base["clauses"]),
        })
        return {"stage": stage, "pipeline_version": "pro_cut", "clauses": len(clauses), "usable": len(usable)}

    if stage == "judge":
        filtered = load_required(os.path.join(workdir, "clauses.filtered.json"), "S2 规则粗筛数据")
        clauses = copy.deepcopy(filtered["clauses"])
        duration = float(filtered.get("duration") or 0.0)
        pinyin_path = os.path.join(workdir, "pinyin-rules.snapshot.json")
        pinyin_snapshot = (
            json.loads(Path(pinyin_path).read_text(encoding="utf-8"))
            if os.path.isfile(pinyin_path) else {"revision": "unknown", "rules": []}
        )
        # 爆款精剪单节点重跑 judge 默认强制刷新：清 judge.checkpoint.json 并绕过 shared/s3/ 旧缓存
        refresh = True if force_refresh_s3 is None else bool(force_refresh_s3)
        if rerun_flags.get("force_refresh_s3"):
            refresh = True
        judged, units, judge_calls, s3_status = run_s3_judge(
            clauses, workdir, shared, source_name, duration, pinyin_snapshot,
            call_fn=ai_call, model=model, product_name=product_name,
            ai_timeout=ai_timeout, merge_min=m_min, merge_max=m_max,
            judge_batch=j_batch, judge_concurrency=j_conc, judge_retries=j_ret,
            force_refresh_s3=refresh, on_stage=on_stage,
        )
        return {
            "stage": stage, "pipeline_version": "pro_cut",
            "usable": len(judged), "units": len(units),
            "ai_calls": judge_calls, "s3_cache": s3_status,
        }

    if stage == "render":
        judged_data = load_required(os.path.join(workdir, "timeline.json"), "S3 AI 判定数据")
        clauses = copy.deepcopy(judged_data["clauses"])
        usable = [c for c in clauses if c.get("usable")]
        order_path = os.path.join(workdir, "order.json")
        if not os.path.isfile(order_path):
            raise PipelineError("爆款精剪 S4 排序结果不存在，请先执行 S4 编排")
        order_data = json.loads(Path(order_path).read_text(encoding="utf-8"))
        clips = restore_order_clips(order_data)
        post_cfg = job_cfg.get("postprocess")
        eff_post = (
            postprocess_enabled if postprocess_enabled is not None
            else (bool(post_cfg.get("enabled", True)) if isinstance(post_cfg, dict)
                  else (bool(post_cfg) if isinstance(post_cfg, bool) else True))
        )
        return run_s6_render(
            media, workdir, clips, order_data,
            source_name=source_name,
            duration=float(judged_data.get("duration") or 0.0),
            clauses_count=len(clauses), usable_clauses_count=len(usable),
            target_seconds=target_seconds, model=model, ai_calls=0,
            output_stem=output_stem, render_size=render_size, preset=preset,
            select_visual_fn=select_visual_fn, virtual_timeline=virtual_timeline,
            strip_metadata=bool(job_cfg.get("strip_metadata", True) if strip_metadata is None else strip_metadata),
            dedup_visual=bool(job_cfg.get("dedup_visual", True) if dedup_visual is None else dedup_visual),
            postprocess_enabled=eff_post,
            postprocess_overrides=post_cfg if isinstance(post_cfg, dict) else None,
            project_root=project_root, on_stage=on_stage,
        )

    # claim_extract / claim_group / order
    judged_data = load_required(os.path.join(workdir, "timeline.json"), "S3 AI 判定数据")
    clauses = copy.deepcopy(judged_data["clauses"])
    if stage in SEMANTIC_IDS and not resolved_plugins.get("semantic_groups", True):
        raise PipelineError("该任务已关闭语义归组插件，请重新执行 S4")
    return run_s4_order(
        clauses, workdir, shared, media, source_name,
        float(judged_data.get("duration") or 0.0),
        call_fn=ai_call, model=model, target_seconds=target_seconds,
        plugins=resolved_plugins, product_name=product_name,
        angle=angle or job_cfg.get("angle"),
        job_id=job_id or job_cfg.get("job_id") or Path(workdir).name,
        ai_timeout=ai_timeout, virtual_timeline=virtual_timeline,
        stop_after=stage if stage in SEMANTIC_IDS else None,
        on_stage=on_stage,
    )


def run_pipeline(media: str, workdir: str, *,
                 target_seconds: tuple[float, float] = DEFAULT_TARGET,
                 ai_model: str | None = None,
                 ai_timeout: int = DEFAULT_TIMEOUT,
                 max_duration: float = DEFAULT_MAX_DURATION,
                 min_duration: float = DEFAULT_MIN_DURATION,
                 merge_min: float | None = None,
                 merge_max: float | None = None,
                 judge_batch: int | None = None,
                 judge_concurrency: int | None = None,
                 judge_retries: int | None = None,
                 asr_backend: str | None = None,
                 asr_model: str | None = None,
                 transcript: tuple[list[dict], list[dict]] | None = None,
                 asr_fn: Callable[..., tuple[list[dict], list[dict], float]] | None = None,
                 select_visual_fn: Callable[[dict[str, Any]], tuple[float, float]] | None = None,
                 render_size: tuple[int, int] | None = None,
                 preset: str | None = None,
                 output_stem: str | None = None,
                 product_name: str | None = None,
                 on_stage: StageCallback | None = None,
                 virtual_timeline: Any | None = None,
                 plugins: dict[str, bool] | None = None,
                 angle: str | None = None,
                 force_refresh: bool = False,
                 force_refresh_s1: bool = False,
                 force_refresh_s3: bool = False,
                 shared_dir: str | Path | None = None,
                 project_root: str | Path | None = None,
                 strip_metadata: bool | None = None,
                 dedup_visual: bool | None = None,
                 postprocess_enabled: bool | None = None,
                 job_id: str | None = None) -> dict[str, Any]:
    """执行完整爆款精剪（pro_cut）管线：S1(共享缓存) → S2 → S3(共享缓存) → S3.5 → S4(黄金3秒/防撞车/去水/气口) → S6(去重渲染+后处理)。"""
    media = os.path.abspath(media)
    workdir = os.path.abspath(workdir)
    os.makedirs(workdir, exist_ok=True)
    activate_account_vocab()

    job_cfg = load_pro_cut_job_config(workdir)
    rerun_flags = consume_rerun_flags(workdir)
    resolved_plugins = resolve_plugins(job_cfg, plugins)
    shared = cache.resolve_shared_dir(workdir, shared_dir)
    model = ai_model or os.environ.get("PIPELINE_AI_MODEL") or "auto"
    m_min, m_max, j_batch, j_conc, j_ret = _resolve_runtime_params(
        merge_min, merge_max, judge_batch, judge_concurrency, judge_retries
    )
    source_name = virtual_timeline.title if virtual_timeline is not None else media

    refresh_s1 = bool(force_refresh or force_refresh_s1 or job_cfg.get("force_refresh") or job_cfg.get("force_refresh_s1"))
    refresh_s3 = bool(
        force_refresh or force_refresh_s3 or job_cfg.get("force_refresh")
        or job_cfg.get("force_refresh_s3") or rerun_flags.get("force_refresh_s3")
    )

    timeline, clauses, words, s1_status = run_s1_with_cache(
        media, workdir, shared,
        max_duration=max_duration, min_duration=min_duration,
        asr_backend=asr_backend, asr_model=asr_model,
        transcript=transcript, asr_fn=asr_fn,
        virtual_timeline=virtual_timeline,
        force_refresh_s1=refresh_s1, on_stage=on_stage,
    )
    duration = float(timeline.get("duration") or 0.0)
    timeline_extra = {k: v for k, v in timeline.items() if k not in {"source", "duration", "clauses"}}

    _, pinyin_snapshot = run_s2_filter(
        clauses, workdir, source_name, duration,
        min_duration=min_duration,
        pinyin_enabled=bool(resolved_plugins.get("pinyin", True)),
        on_stage=on_stage,
    )

    judged, units, judge_calls, s3_status = run_s3_judge(
        clauses, workdir, shared, source_name, duration, pinyin_snapshot,
        call_fn=ai_call, model=model, product_name=product_name,
        ai_timeout=ai_timeout, merge_min=m_min, merge_max=m_max,
        judge_batch=j_batch, judge_concurrency=j_conc, judge_retries=j_ret,
        force_refresh_s3=refresh_s3, timeline_extra=timeline_extra,
        on_stage=on_stage,
    )

    order_result = run_s4_order(
        clauses, workdir, shared, media, source_name, duration,
        call_fn=ai_call, model=model, target_seconds=target_seconds,
        plugins=resolved_plugins, product_name=product_name,
        angle=angle or job_cfg.get("angle"),
        job_id=job_id or job_cfg.get("job_id") or Path(workdir).name,
        ai_timeout=ai_timeout, virtual_timeline=virtual_timeline,
        timeline_extra=timeline_extra, on_stage=on_stage,
    )

    post_cfg = job_cfg.get("postprocess")
    eff_post = (
        postprocess_enabled if postprocess_enabled is not None
        else (bool(post_cfg.get("enabled", True)) if isinstance(post_cfg, dict)
              else (bool(post_cfg) if isinstance(post_cfg, bool) else True))
    )
    eff_strip = bool(job_cfg.get("strip_metadata", True) if strip_metadata is None else strip_metadata)
    eff_dedup = bool(job_cfg.get("dedup_visual", True) if dedup_visual is None else dedup_visual)

    return run_s6_render(
        media, workdir, order_result["final_clips"], order_result,
        source_name=source_name, duration=duration,
        clauses_count=len(clauses), usable_clauses_count=len(judged),
        target_seconds=target_seconds, model=model,
        ai_calls=judge_calls + int(order_result.get("ai_calls") or 0),
        output_stem=output_stem, render_size=render_size, preset=preset,
        select_visual_fn=select_visual_fn, virtual_timeline=virtual_timeline,
        strip_metadata=eff_strip, dedup_visual=eff_dedup,
        postprocess_enabled=eff_post,
        postprocess_overrides=post_cfg if isinstance(post_cfg, dict) else None,
        project_root=project_root,
        cache_status={"s1": s1_status, "s3": s3_status},
        extra_manifest={
            "sentence_units": len(units),
            "merge_seconds": {"min": m_min, "max": m_max},
            "judge_batch": j_batch,
            "judge_concurrency": j_conc,
            "judge_retries": j_ret,
            "transcript_words": len(words) if words is not None else sum(len(c.get("text", "")) for c in clauses),
        },
        on_stage=on_stage,
    )
