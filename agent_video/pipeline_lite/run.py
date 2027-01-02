# -*- coding: utf-8 -*-
"""pipeline_lite 顶层流水线入口：统一调度 AI 去杂底稿（draft_clean）与 AI 直发成片（direct_publish）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from agent_video.timeline import VirtualTimeline

from .acoustic import build_aligned_spans
from .audio_cache import AsrCallable, build_timeline_from_source, load_or_transcribe
from .dedup_config import (
    build_dedup_snapshot,
    load_dedup_config,
    normalize_dedup_config,
    resolve_dedup_config_path,
    write_dedup_snapshot,
)
from .draft_writer import write_jianying_draft
from .models import (
    LiteRunResult,
    VERSION_DIRECT_PUBLISH,
    VERSION_DRAFT_CLEAN,
)
from .publish_gate import evaluate_publish_gate, run_deterministic_gate
from .render import export_srt_and_txt, render_direct_publish
from .semantic import LlmJsonFn, proofread_subtitles, run_semantic_clean, run_semantic_story
from .vision_broll import VisionFn, plan_broll_overlays, remap_overlays_for_healed_spans

StageCallback = Callable[[str, str, str], None]
MIN_SELF_HEAL_DURATION = 30.0


def _expand_drop_ids_with_groups(drop_ids: set[int], clauses: list[Any]) -> set[int]:
    """删除违规/复读子句时联动删除同 split_from 句组，防止产生残缺半句。"""
    if not drop_ids:
        return set()
    expanded = set(drop_ids)
    groups: dict[int, list[int]] = {}
    for c in clauses:
        if c.split_from is not None:
            groups.setdefault(c.split_from, []).append(c.id)
    for members in groups.values():
        if any(cid in expanded for cid in members):
            expanded.update(members)
    return expanded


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
    export_mode: str | None = None,
    dedup_config: dict[str, Any] | None = None,
    dedup_config_path: str | Path | None = None,
    on_stage: StageCallback | None = None,
    asr_fn: AsrCallable | None = None,
    llm_fn: LlmJsonFn | None = None,
    vision_fn: VisionFn | None = None,
    provider: str | None = None,
    model: str | None = None,
    skip_vision: bool = False,
    skip_ai_gate: bool = False,
    min_heal_duration: float = MIN_SELF_HEAL_DURATION,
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

    # 任务启动时加载并冻结本次去重配置与随机抽中的素材快照（写入 workspace/dedup_snapshot.json）
    if dedup_config is not None:
        effective_dedup = normalize_dedup_config(dedup_config)
    else:
        cfg_path = (
            Path(dedup_config_path).expanduser().resolve()
            if dedup_config_path is not None
            else resolve_dedup_config_path(project_root=postprocess_root)
        )
        effective_dedup = load_dedup_config(cfg_path)
    if export_mode is not None:
        effective_dedup = normalize_dedup_config({**effective_dedup, "export_mode": export_mode})
    dedup_snapshot = build_dedup_snapshot(effective_dedup)
    dedup_snapshot_path = write_dedup_snapshot(ws, dedup_snapshot)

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
    # 校对后复核确定性硬合规（防止错字纠回原字后暴露原版/大货等硬禁词）
    post_det = run_deterministic_gate(selected)
    if not post_det["passed"]:
        post_drop = _expand_drop_ids_with_groups(set(post_det.get("blocker_clause_ids") or []), selected)
        if post_drop:
            selected = [c for c in selected if c.id not in post_drop]
            for idx, c in enumerate(selected):
                c.order = idx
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

    self_heal_meta: dict[str, Any] = {"triggered": False}
    # 1 轮自动自愈精修闭环：首轮黄灯且定位到具体 blocker_clause_ids，剔除后剩余 >= 30s 则自动重对齐、同步 B-Roll 并重检 1 次
    if gate.status == "yellow" and gate.blocker_clause_ids:
        selected_ids_set = {c.id for c in selected}
        candidate_drop = _expand_drop_ids_with_groups(
            {cid for cid in gate.blocker_clause_ids if cid in selected_ids_set},
            selected,
        )
        if candidate_drop:
            healed_selected = [c for c in selected if c.id not in candidate_drop]
            for idx, c in enumerate(healed_selected):
                c.order = idx
            healed_spans = build_aligned_spans(healed_selected, all_clauses, align_audio=align_audio)
            healed_dur = max((sp.target_end for sp in healed_spans), default=0.0)
            if healed_spans and healed_dur >= float(min_heal_duration):
                removed_ids = sorted(candidate_drop & selected_ids_set)
                _emit(
                    on_stage,
                    "gate",
                    "running",
                    f"触发 1 轮自动自愈精修：剔除 {len(removed_ids)} 条违规/复读句（剩余 {healed_dur:.1f}s），重新对齐并复检",
                )
                old_spans = spans
                selected = healed_selected
                spans = healed_spans
                if not skip_vision:
                    overlays = remap_overlays_for_healed_spans(old_spans, spans, overlays, vision_meta)
                gate_r1_dict = gate.to_dict()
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
                self_heal_meta = {
                    "triggered": True,
                    "removed_clause_ids": removed_ids,
                    "healed_duration_seconds": round(healed_dur, 3),
                    "round1_status": gate_r1_dict["status"],
                    "round1_score": gate_r1_dict["score"],
                    "round1_blockers": gate_r1_dict["blockers"],
                    "round2_status": gate.status,
                    "round2_score": gate.score,
                    "healed_to_green": gate.status == "green",
                }
                gate.checks["self_heal"] = self_heal_meta
                if gate.status == "green":
                    warnings.append(
                        f"已触发 1 轮自动自愈精修（剔除子句 {removed_ids}），复检转绿灯（{gate.score} 分）"
                    )
                else:
                    warnings.append(
                        f"已触发 1 轮自动自愈精修（剔除子句 {removed_ids}），复检仍为黄灯（{gate.score} 分）"
                    )
            else:
                self_heal_meta = {
                    "triggered": False,
                    "skipped_reason": f"剔除后剩余时长 {healed_dur:.1f}s < {float(min_heal_duration):.1f}s 最低阈值",
                    "candidate_drop_ids": sorted(candidate_drop & selected_ids_set),
                }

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
    output_segments_dir: str | None = None
    output_segments: list[dict[str, Any]] = []
    render_meta: dict[str, Any] | None = None

    if gate.status == "green" or force_render:
        render_meta = render_direct_publish(
            spans,
            ws / f"{stem}.mp4",
            overlays=overlays,
            bgm_path=bgm_path,
            postprocess_root=postprocess_root,
            export_mode=effective_dedup["export_mode"],
            dedup_snapshot=dedup_snapshot,
        )
        dedup_snapshot = render_meta.get("dedup_snapshot") or dedup_snapshot
        write_dedup_snapshot(ws, dedup_snapshot)
        output_mp4 = render_meta.get("output_mp4")
        output_segments_dir = render_meta.get("output_segments_dir")
        output_segments = list(render_meta.get("output_segments") or [])
        final_status = "succeeded"
        if output_mp4 and output_segments:
            _emit(on_stage, "deliver", "done", f"绿灯直发完成：{output_mp4} + {len(output_segments)} 个分段")
        elif output_segments_dir:
            _emit(on_stage, "deliver", "done", f"绿灯分段直发完成：{len(output_segments)} 个分段 → {output_segments_dir}")
        else:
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
        output_segments_dir=output_segments_dir,
        output_segments=output_segments,
        output_srt=str(srt_path),
        output_txt=str(txt_path),
        qc_report_path=str(qc_path),
        warnings=warnings,
        metadata={
            "cache": cache_meta,
            "corrections": corrections,
            "vision": vision_meta,
            "self_heal": self_heal_meta,
            "dedup_snapshot": dedup_snapshot,
            "dedup_snapshot_path": str(dedup_snapshot_path),
            "render": render_meta,
        },
    )
    (ws / "lite_result.json").write_text(json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return result
