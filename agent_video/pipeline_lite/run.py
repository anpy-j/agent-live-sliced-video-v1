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
from .vision_broll import (
    VisionFn,
    plan_broll_overlays,
    remap_overlays_for_healed_spans,
    replan_broll_after_story_rewrite,
)

StageCallback = Callable[[str, str, str], None]
MIN_SELF_HEAL_DURATION = 30.0
MAX_SELF_HEAL_ROUNDS = 2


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
    target_seconds: str = "55-100",
    output_stem: str | None = None,
    draft_root: str | Path | None = None,
    shared_dir: str | Path | None = None,
    product_hint: str = "",
    force_render: bool = False,
    align_audio: bool = True,
    bgm_path: str | Path | None = None,
    postprocess_root: str | Path | None = None,
    export_mode: str | None = None,
    segments_dir: str | Path | None = None,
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
    max_heal_rounds: int = MAX_SELF_HEAL_ROUNDS,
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
    story_pool = story_res.get("distilled_clauses") or all_clauses
    story_hook_ids = list(story_res.get("hook_candidate_ids") or [])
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

    self_heal_meta: dict[str, Any] = {"triggered": False, "rounds": []}
    # 最多 2 轮真自愈闭环：
    # - 若问题出在 Hook 或五幕结构衔接（hook_ok=false / structure_flow_ok=false），携带质检官具体意见重新调用语义编导换开头+重排结构；
    # - 若仅存在具体违规/复读/截断子句（blocker_clause_ids），精准剔除并重对齐复检。
    if gate.status == "yellow" and max(0, int(max_heal_rounds)) > 0:
        round1_snapshot = gate.to_dict()
        heal_rounds_log: list[dict[str, Any]] = []
        accumulated_removed: list[int] = []
        hard_excluded_ids: set[int] = set()
        orig_dur = max((sp.target_end for sp in spans), default=0.0)
        max_rounds = max(1, min(2, int(max_heal_rounds)))

        for round_idx in range(1, max_rounds + 1):
            if gate.status != "yellow":
                break
            needs_rewrite = bool(gate.checks.get("needs_story_rewrite"))
            revision_advice = str(gate.checks.get("revision_advice") or "").strip()
            det_ids = set((gate.checks.get("deterministic") or {}).get("blocker_clause_ids") or [])
            hard_excluded_ids.update(det_ids)

            if needs_rewrite:
                # 若同时有合规/流畅度具体违规句，将其加入排除集（避免重写再次选入违禁/车轱辘句）
                ai_rev = gate.checks.get("ai_review") or {}
                if ai_rev.get("compliance_ok") is False or ai_rev.get("fluency_ok") is False or ai_rev.get("single_product_ok") is False:
                    hard_excluded_ids.update(gate.blocker_clause_ids)

                feedback_parts: list[str] = []
                if gate.checks.get("hook_ok") is False:
                    feedback_parts.append("【开头 Hook 不合格】前 3 秒开头偏平淡/连词起句/无头悬空，必须从候选池换用短平快 2-6s 王炸强 Hook 开场！")
                if gate.checks.get("structure_flow_ok") is False:
                    feedback_parts.append("【结构衔接不合格】必须按《塞纳回忆》五幕递进重排（Hook → 痛点+面料版型 → 工艺实证 → 穿搭配色 → 干脆收尾），消除跳题与超长唠嗑段！")
                if gate.blockers:
                    feedback_parts.append("阻塞项：" + "；".join(gate.blockers))
                if revision_advice:
                    feedback_parts.append(f"修改建议：{revision_advice}")
                feedback_text = "\n".join(feedback_parts)

                prev_ids = [c.id for c in selected]
                _emit(
                    on_stage,
                    "gate",
                    "running",
                    f"触发第 {round_idx} 轮语义编导重写自愈（更换 Hook / 重排五幕结构）",
                )
                rewritten_res = run_semantic_story(
                    all_clauses,
                    target_seconds=target_seconds,
                    product_hint=main_product,
                    prebuilt_pool=story_pool,
                    hook_candidate_ids=story_hook_ids,
                    revision_feedback=feedback_text,
                    previous_ordered_ids=prev_ids,
                    exclude_clause_ids=hard_excluded_ids,
                    llm_fn=llm_fn,
                    provider=provider,
                    model=model,
                    cwd=ws,
                )
                rewritten_selected = rewritten_res["selected_clauses"]
                if rewritten_selected:
                    rewrite_corr = proofread_subtitles(
                        rewritten_selected,
                        product_name=main_product,
                        llm_fn=llm_fn,
                        provider=provider,
                        model=model,
                        cwd=ws,
                    )
                    corrections.update(rewrite_corr)
                    post_det_rw = run_deterministic_gate(rewritten_selected)
                    if not post_det_rw["passed"]:
                        rw_drop = _expand_drop_ids_with_groups(
                            set(post_det_rw.get("blocker_clause_ids") or []),
                            rewritten_selected,
                        )
                        if rw_drop:
                            rewritten_selected = [c for c in rewritten_selected if c.id not in rw_drop]
                            for idx, c in enumerate(rewritten_selected):
                                c.order = idx
                new_ids = [c.id for c in rewritten_selected]
                if not rewritten_selected or new_ids == prev_ids:
                    heal_rounds_log.append(
                        {
                            "round": round_idx,
                            "strategy": "rewrite_story",
                            "applied": False,
                            "stopped_reason": "rewritten_order_unchanged" if new_ids == prev_ids else "empty_rewrite",
                        }
                    )
                    break

                healed_spans = build_aligned_spans(rewritten_selected, all_clauses, align_audio=align_audio)
                healed_dur = max((sp.target_end for sp in healed_spans), default=0.0)
                min_allowed_dur = min(float(min_heal_duration), orig_dur * 0.6) if orig_dur > 0 else 0.0
                if not healed_spans or healed_dur < min_allowed_dur:
                    heal_rounds_log.append(
                        {
                            "round": round_idx,
                            "strategy": "rewrite_story",
                            "applied": False,
                            "stopped_reason": f"重写后时长 {healed_dur:.1f}s < 最低阈值 {min_allowed_dur:.1f}s",
                        }
                    )
                    break

                old_spans = spans
                selected = rewritten_selected
                spans = healed_spans
                if not skip_vision:
                    overlays = remap_overlays_for_healed_spans(old_spans, spans, overlays, vision_meta)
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
                heal_rounds_log.append(
                    {
                        "round": round_idx,
                        "strategy": "rewrite_story",
                        "applied": True,
                        "previous_ordered_ids": prev_ids,
                        "new_ordered_ids": new_ids,
                        "duration_seconds": round(healed_dur, 3),
                        "after_status": gate.status,
                        "after_score": gate.score,
                        "after_blockers": list(gate.blockers),
                    }
                )
                continue

            if gate.blocker_clause_ids:
                selected_ids_set = {c.id for c in selected}
                candidate_drop = _expand_drop_ids_with_groups(
                    {cid for cid in gate.blocker_clause_ids if cid in selected_ids_set},
                    selected,
                )
                if not candidate_drop:
                    break
                healed_selected = [c for c in selected if c.id not in candidate_drop]
                for idx, c in enumerate(healed_selected):
                    c.order = idx
                healed_spans = build_aligned_spans(healed_selected, all_clauses, align_audio=align_audio)
                healed_dur = max((sp.target_end for sp in healed_spans), default=0.0)
                if not healed_spans or healed_dur < float(min_heal_duration):
                    self_heal_meta["skipped_reason"] = (
                        f"剔除后剩余时长 {healed_dur:.1f}s < {float(min_heal_duration):.1f}s 最低阈值"
                    )
                    self_heal_meta["candidate_drop_ids"] = sorted(candidate_drop & selected_ids_set)
                    break

                removed_ids = sorted(candidate_drop & selected_ids_set)
                accumulated_removed.extend(cid for cid in removed_ids if cid not in accumulated_removed)
                hard_excluded_ids.update(removed_ids)
                _emit(
                    on_stage,
                    "gate",
                    "running",
                    f"触发第 {round_idx} 轮自动自愈精修：剔除 {len(removed_ids)} 条违规/复读句（剩余 {healed_dur:.1f}s），重新对齐并复检",
                )
                old_spans = spans
                selected = healed_selected
                spans = healed_spans
                if not skip_vision:
                    overlays = remap_overlays_for_healed_spans(old_spans, spans, overlays, vision_meta)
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
                heal_rounds_log.append(
                    {
                        "round": round_idx,
                        "strategy": "drop_blockers",
                        "applied": True,
                        "removed_clause_ids": removed_ids,
                        "duration_seconds": round(healed_dur, 3),
                        "after_status": gate.status,
                        "after_score": gate.score,
                        "after_blockers": list(gate.blockers),
                    }
                )
                continue

            break

        applied_rounds = [r for r in heal_rounds_log if r.get("applied")]
        if applied_rounds:
            last_round = applied_rounds[-1]
            strategies = list(dict.fromkeys(str(r.get("strategy") or "") for r in applied_rounds))
            # 若重写自愈更换了定稿 span 且准备交付（绿灯或 force_render），对最终 span 重跑 A 轨体检与高清二审垫镜，确保不漏检、不跳二审、不串色
            if (
                "rewrite_story" in strategies
                and not skip_vision
                and (gate.status == "green" or force_render)
                and vision_meta.get("b_candidates")
            ):
                _emit(
                    on_stage,
                    "vision",
                    "running",
                    "重写自愈定稿后，对最终片段重跑 A 轨体检与高清二审垫镜",
                )
                overlays, vision_meta = replan_broll_after_story_rewrite(
                    spans,
                    vision_meta,
                    ws,
                    main_product=main_product,
                    vision_fn=vision_fn,
                )
                _emit(
                    on_stage,
                    "vision",
                    "done",
                    f"定稿复核垫镜完成：最终采纳 {len(overlays)} 段静音垫镜",
                )
            self_heal_meta = {
                "triggered": True,
                "strategy": "+".join(strategies),
                "rounds_executed": len(applied_rounds),
                "rounds": heal_rounds_log,
                "removed_clause_ids": accumulated_removed,
                "healed_duration_seconds": last_round.get("duration_seconds", 0.0),
                "round1_status": round1_snapshot["status"],
                "round1_score": round1_snapshot["score"],
                "round1_blockers": round1_snapshot["blockers"],
                "round2_status": gate.status,
                "round2_score": gate.score,
                "healed_to_green": gate.status == "green",
            }
            gate.checks["self_heal"] = self_heal_meta
            action_desc = (
                "语义编导重写/重排"
                if "rewrite_story" in strategies
                else f"剔除子句 {accumulated_removed}"
            )
            if gate.status == "green":
                warnings.append(
                    f"已触发 {len(applied_rounds)} 轮自动自愈精修（{action_desc}），复检转绿灯（{gate.score} 分）"
                )
            else:
                warnings.append(
                    f"已触发 {len(applied_rounds)} 轮自动自愈精修（{action_desc}），复检仍为黄灯（{gate.score} 分）"
                )
        elif heal_rounds_log:
            self_heal_meta["rounds"] = heal_rounds_log

    qc_path = ws / "qc_gate.json"
    qc_path.write_text(json.dumps(gate.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    _emit(on_stage, "gate", "done", f"质检结果：{gate.status}（{gate.score} 分，阻塞 {len(gate.blockers)} 项）")

    _emit(on_stage, "deliver", "running", "渲染直发成片/去重分段并生成剪映草稿")
    output_mp4: str | None = None
    output_segments_dir: str | None = None
    output_segments: list[dict[str, Any]] = []
    render_meta: dict[str, Any] | None = None
    srt_path: Path | None = None
    txt_path: Path | None = None
    target_segments_dir = (
        Path(segments_dir).expanduser().resolve()
        if segments_dir is not None
        else (ws / f"{stem}-分段")
    )

    # 先渲染带全部去重层的分段 MP4（确定真实路径），再写剪映草稿以支持直连已去重分段 MP4
    if gate.status == "green" or force_render:
        render_meta = render_direct_publish(
            spans,
            ws / f"{stem}.mp4",
            overlays=overlays,
            bgm_path=bgm_path,
            postprocess_root=postprocess_root,
            export_mode=effective_dedup["export_mode"],
            segments_dir=target_segments_dir,
            dedup_snapshot=dedup_snapshot,
        )
        dedup_snapshot = render_meta.get("dedup_snapshot") or dedup_snapshot
        write_dedup_snapshot(ws, dedup_snapshot)
        output_mp4 = render_meta.get("output_mp4")
        output_segments_dir = render_meta.get("output_segments_dir")
        output_segments = list(render_meta.get("output_segments") or [])
        srt_path = Path(render_meta["output_srt"]) if render_meta.get("output_srt") else None
        txt_path = Path(render_meta["output_txt"]) if render_meta.get("output_txt") else None
        final_status = "succeeded"
    else:
        srt_path, txt_path = export_srt_and_txt(spans, ws, stem)
        final_status = "yellow_blocked"
        warnings.append(f"质检门黄灯拦截（{gate.score} 分），已生成剪映草稿待人工复核，未放行直发 MP4")

    if srt_path is None or txt_path is None:
        srt_path, txt_path = export_srt_and_txt(spans, ws, stem)

    use_dedup_draft = (
        bool(effective_dedup.get("draft_use_dedup_segments", True))
        and bool(output_segments)
        and all(Path(str(seg.get("path") or "")).is_file() for seg in output_segments)
    )
    if use_dedup_draft:
        draft_info = write_jianying_draft(
            spans,
            overlays=[],
            dedup_segments=output_segments,
            draft_name=stem,
            draft_root=draft_root,
        )
    else:
        draft_info = write_jianying_draft(
            spans,
            overlays=overlays,
            draft_name=stem,
            draft_root=draft_root,
        )

    if final_status == "succeeded":
        draft_mode_tag = "（草稿直连去重分段）" if draft_info.get("source_mode") == "dedup_segments" else ""
        if output_mp4 and output_segments:
            _emit(on_stage, "deliver", "done", f"绿灯直发完成：{output_mp4} + {len(output_segments)} 个分段{draft_mode_tag}")
        elif output_segments_dir:
            _emit(on_stage, "deliver", "done", f"绿灯分段直发完成：{len(output_segments)} 个分段 → {output_segments_dir}{draft_mode_tag}")
        else:
            _emit(on_stage, "deliver", "done", f"绿灯直发完成：{output_mp4}")
    else:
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
            "story": {
                "two_stage": bool(story_res.get("two_stage")),
                "distill_batch_count": int(story_res.get("distill_batch_count") or 0),
                "distilled_count": int(story_res.get("distilled_count") or 0),
                "hook_candidate_count": len(story_hook_ids),
            },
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
