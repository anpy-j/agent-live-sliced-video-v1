# -*- coding: utf-8 -*-
"""pipeline_lite 顶层流水线入口：统一调度 AI 去杂底稿（draft_clean）与 AI 直发成片（direct_publish）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from agent_video.timeline import VirtualTimeline

from .acoustic import build_aligned_spans
from .audio_cache import AsrCallable, build_timeline_from_source, load_or_transcribe
from .draft_writer import write_jianying_draft
from .models import (
    LiteRunResult,
    VERSION_DIRECT_PUBLISH,
    VERSION_DRAFT_CLEAN,
)
from .publish_gate import evaluate_publish_gate
from .render import export_srt_and_txt, render_direct_publish
from .semantic import LlmJsonFn, proofread_subtitles, run_semantic_clean, run_semantic_story
from .vision_broll import VisionFn, plan_broll_overlays

StageCallback = Callable[[str, str, str], None]


def _emit(on_stage: StageCallback | None, stage: str, status: str, detail: str = "") -> None:
    if on_stage is not None:
        on_stage(stage, status, detail)


def run_lite_pipeline(
    source: str | Path | VirtualTimeline,
    workspace: str | Path,
    *,
    mode: str = VERSION_DIRECT_PUBLISH,
    target_seconds: str = "55-120",
    output_stem: str | None = None,
    draft_root: str | Path | None = None,
    shared_dir: str | Path | None = None,
    product_hint: str = "",
    force_render: bool = False,
    align_audio: bool = True,
    bgm_path: str | Path | None = None,
    postprocess_root: str | Path | None = None,
    on_stage: StageCallback | None = None,
    asr_fn: AsrCallable | None = None,
    llm_fn: LlmJsonFn | None = None,
    vision_fn: VisionFn | None = None,
    provider: str | None = None,
    model: str | None = None,
    skip_vision: bool = False,
    skip_ai_gate: bool = False,
) -> LiteRunResult:
    """运行 pipeline_lite 流水线。

    - ``mode="draft_clean"``：asr → clean → draft（写剪映明文草稿 + .srt/.txt，不渲染 MP4）
    - ``mode="direct_publish"``：asr → story → vision → gate → deliver（3 轨草稿 + qc_gate.json + .srt/.txt，绿灯或 force_render 渲染直发 MP4）
    """
    if mode not in (VERSION_DRAFT_CLEAN, VERSION_DIRECT_PUBLISH):
        raise ValueError(f"不支持的 mode: {mode!r}，仅支持 {VERSION_DRAFT_CLEAN!r} 或 {VERSION_DIRECT_PUBLISH!r}")

    ws = Path(workspace).expanduser().resolve()
    ws.mkdir(parents=True, exist_ok=True)
    shared = Path(shared_dir).expanduser().resolve() if shared_dir else ws / "_shared"

    # Stage 1: ASR & 归一化音频缓存
    _emit(on_stage, "asr", "running", "加载时间线与归一化音频缓存")
    timeline = build_timeline_from_source(source)
    all_clauses, _, cache_meta = load_or_transcribe(
        timeline,
        ws,
        shared_dir=shared,
        asr_fn=asr_fn,
    )
    stem = output_stem or f"{timeline.title}-{'去杂底稿' if mode == VERSION_DRAFT_CLEAN else 'AI直发'}"
    _emit(on_stage, "asr", "done", f"共 {len(all_clauses)} 条子句（来源：{cache_meta['cache_source']}）")

    # 分支 1：AI 去杂底稿（不乱排、不渲染 MP4）
    if mode == VERSION_DRAFT_CLEAN:
        _emit(on_stage, "clean", "running", "执行单轮语义去杂（保持原时间线顺序）")
        clean_res = run_semantic_clean(
            all_clauses,
            product_hint=product_hint,
            llm_fn=llm_fn,
            provider=provider,
            model=model,
            cwd=ws,
        )
        kept = clean_res["kept_clauses"]
        spans = build_aligned_spans(kept, all_clauses, align_audio=align_audio)
        _emit(on_stage, "clean", "done", f"保留 {len(kept)}/{len(all_clauses)} 条，合并为 {len(spans)} 段")

        _emit(on_stage, "draft", "running", "写入剪映明文草稿与字幕清单")
        draft_info = write_jianying_draft(
            spans,
            overlays=[],
            draft_name=stem,
            draft_root=draft_root,
        )
        srt_path, txt_path = export_srt_and_txt(spans, ws, stem)
        total_dur = max((sp.target_end for sp in spans), default=0.0)
        _emit(on_stage, "draft", "done", f"草稿已写入：{draft_info['draft_dir']}")

        result = LiteRunResult(
            mode=mode,
            status="succeeded",
            main_product=clean_res["main_product"],
            audio_key=cache_meta["audio_key"],
            cache_source=cache_meta["cache_source"],
            total_clauses=len(all_clauses),
            selected_clauses=len(kept),
            duration_seconds=total_dur,
            spans=spans,
            overlays=[],
            quality_gate=None,
            draft_info=draft_info,
            output_mp4=None,
            output_srt=str(srt_path),
            output_txt=str(txt_path),
            qc_report_path=None,
            warnings=[],
            metadata={"cache": cache_meta},
        )
        (ws / "lite_result.json").write_text(json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return result

    # 分支 2：AI 直发成片
    warnings: list[str] = []

    _emit(on_stage, "story", "running", "执行全局带货叙事重排与字幕错字校对")
    story_res = run_semantic_story(
        all_clauses,
        target_seconds=target_seconds,
        product_hint=product_hint,
        llm_fn=llm_fn,
        provider=provider,
        model=model,
        cwd=ws,
    )
    selected = story_res["selected_clauses"]
    main_product = story_res["main_product"]
    corrections = proofread_subtitles(
        selected,
        product_name=main_product,
        llm_fn=llm_fn,
        provider=provider,
        model=model,
        cwd=ws,
    )
    spans = build_aligned_spans(selected, all_clauses, align_audio=align_audio)
    _emit(on_stage, "story", "done", f"精选 {len(selected)} 条，纠错 {len(corrections)} 处，合并 {len(spans)} 段")

    _emit(on_stage, "vision", "running", "执行两段式画面抽帧与静音 B-Roll 规划")
    if skip_vision:
        overlays, vision_meta = [], {"engine": "skipped", "warnings": ["已跳过视觉 B-Roll"]}
    else:
        overlays, vision_meta = plan_broll_overlays(
            spans,
            all_clauses,
            ws,
            main_product=main_product,
            vision_fn=vision_fn,
        )
    warnings.extend(vision_meta.get("warnings") or [])
    _emit(on_stage, "vision", "done", f"规划 {len(overlays)} 段静音垫镜（引擎：{vision_meta.get('engine')}）")

    _emit(on_stage, "gate", "running", "执行双层发布质检门")
    aligned_clauses = [c for sp in spans for c in sp.clauses]
    gate = evaluate_publish_gate(
        aligned_clauses,
        main_product=main_product,
        llm_fn=llm_fn,
        provider=provider,
        model=model,
        cwd=ws,
        skip_ai_review=skip_ai_gate,
    )
    qc_path = ws / "qc_gate.json"
    qc_path.write_text(json.dumps(gate.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    _emit(on_stage, "gate", "done", f"质检结果：{gate.status}（{gate.score} 分，阻塞 {len(gate.blockers)} 项）")

    _emit(on_stage, "deliver", "running", "生成剪映 3 轨草稿与交付产物")
    draft_info = write_jianying_draft(
        spans,
        overlays=overlays,
        draft_name=stem,
        draft_root=draft_root,
    )
    srt_path, txt_path = export_srt_and_txt(spans, ws, stem)
    output_mp4: str | None = None
    render_meta: dict[str, Any] | None = None

    if gate.status == "green" or force_render:
        render_meta = render_direct_publish(
            spans,
            ws / f"{stem}.mp4",
            overlays=overlays,
            bgm_path=bgm_path,
            postprocess_root=postprocess_root,
        )
        output_mp4 = render_meta["output_mp4"]
        final_status = "succeeded"
        _emit(on_stage, "deliver", "done", f"绿灯直发完成：{output_mp4}")
    else:
        final_status = "yellow_blocked"
        warnings.append(f"质检门黄灯拦截（{gate.score} 分），已生成剪映草稿待人工复核，未放行直发 MP4")
        _emit(on_stage, "deliver", "done", "黄灯拦截：仅落剪映草稿与质检报告，未输出直发 MP4")

    total_dur = max((sp.target_end for sp in spans), default=0.0)
    result = LiteRunResult(
        mode=mode,
        status=final_status,
        main_product=main_product,
        audio_key=cache_meta["audio_key"],
        cache_source=cache_meta["cache_source"],
        total_clauses=len(all_clauses),
        selected_clauses=len(selected),
        duration_seconds=total_dur,
        spans=spans,
        overlays=overlays,
        quality_gate=gate,
        draft_info=draft_info,
        output_mp4=output_mp4,
        output_srt=str(srt_path),
        output_txt=str(txt_path),
        qc_report_path=str(qc_path),
        warnings=warnings,
        metadata={
            "cache": cache_meta,
            "corrections": corrections,
            "vision": vision_meta,
            "render": render_meta,
        },
    )
    (ws / "lite_result.json").write_text(json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return result
