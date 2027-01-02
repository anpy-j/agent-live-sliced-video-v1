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
from .publish_gate import (
    DIRECT_PUBLISH_HARD_MIN_SECONDS,
    compute_effective_hard_min_duration,
    compute_eligible_total_duration,
    evaluate_publish_gate,
    run_deterministic_gate,
)
from .render import export_srt_and_txt, render_direct_publish
from .semantic import (
    DEFAULT_STORY_TARGET_SECONDS,
    LlmJsonFn,
    proofread_subtitles,
    run_semantic_clean,
    run_semantic_story,
)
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


def _spans_changed_significantly(old_spans: list[Any], new_spans: list[Any]) -> bool:
    """判断自愈/扩充后定稿 span 是否发生显著变化，决定是否需要重跑定稿 B-Roll 体检与高清二审。"""
    if not old_spans or not new_spans:
        return bool(old_spans) != bool(new_spans)
    old_dur = max((sp.target_end for sp in old_spans), default=0.0)
    new_dur = max((sp.target_end for sp in new_spans), default=0.0)
    if abs(new_dur - old_dur) >= 10.0:
        return True
    if old_dur > 0 and abs(new_dur - old_dur) / old_dur >= 0.15:
        return True
    old_ids = {c.id for sp in old_spans for c in sp.clauses}
    new_ids = {c.id for sp in new_spans for c in sp.clauses}
    union = old_ids | new_ids
    if union:
        overlap_ratio = len(old_ids & new_ids) / len(union)
        if overlap_ratio < 0.80:
            return True
    return abs(len(new_spans) - len(old_spans)) >= 3


def _build_expanded_candidate_pool(
    story_pool: list[Any],
    all_clauses: list[Any],
    hard_excluded_ids: set[int],
    *,
    min_pool_seconds: float,
) -> list[Any]:
    """当扩充自愈发现阶段 A 精华池偏窄时，从全片合规子句中补充完整句组，防止因池子过小扩不到 95s。"""
    pool_avail = [c for c in story_pool if c.id not in hard_excluded_ids]
    pool_dur = sum(max(0.0, c.end - c.start) for c in pool_avail)
    if pool_dur >= min_pool_seconds or len(all_clauses) <= len(story_pool):
        return story_pool

    det_all = run_deterministic_gate(all_clauses)
    blocked = _expand_drop_ids_with_groups(set(det_all.get("blocker_clause_ids") or []), all_clauses)
    blocked |= _expand_drop_ids_with_groups(set(hard_excluded_ids), all_clauses)
    eligible_all = [c for c in all_clauses if c.id not in blocked]
    if len(eligible_all) <= 600:
        return eligible_all

    # 超长素材：在保留现有 story_pool 的基础上按均匀步长补充完整句组至约 260s
    target_pool_dur = max(260.0, min_pool_seconds + 80.0)
    picked_ids = {c.id for c in pool_avail}
    groups: dict[int, list[int]] = {}
    for c in eligible_all:
        if c.split_from is not None:
            groups.setdefault(c.split_from, []).append(c.id)
    by_id = {c.id: c for c in eligible_all}
    remaining = [c for c in eligible_all if c.id not in picked_ids and len(c.display_text.strip()) >= 6]
    if remaining:
        need = target_pool_dur - pool_dur
        avg_dur = max(1.5, sum(max(0.5, c.end - c.start) for c in remaining) / len(remaining))
        step = max(1, len(remaining) // max(1, int(need / avg_dur) + 8))
        cur_dur = pool_dur
        for idx in range(0, len(remaining), step):
            if cur_dur >= target_pool_dur:
                break
            cand = remaining[idx]
            add_ids = groups.get(cand.split_from, [cand.id]) if cand.split_from is not None else [cand.id]
            for cid in add_ids:
                if cid not in picked_ids and cid in by_id:
                    picked_ids.add(cid)
                    cur_dur += max(0.0, by_id[cid].end - by_id[cid].start)
    return [c for c in eligible_all if c.id in picked_ids]


def run_lite_pipeline(
    source: str | Path | VirtualTimeline,
    workspace: str | Path,
    *,
    mode: str = VERSION_DIRECT_PUBLISH,
    target_seconds: str = DEFAULT_STORY_TARGET_SECONDS,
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
    hard_min_duration: float = DIRECT_PUBLISH_HARD_MIN_SECONDS,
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

    # 智能短素材保护：预先计算全片非拦截合规子句总时长 eligible_total_dur 及生效硬下限
    eligible_total_dur, eligible_clause_count = compute_eligible_total_duration(all_clauses)
    effective_hard_min, short_source_relaxed = compute_effective_hard_min_duration(
        eligible_total_dur,
        hard_min_seconds=hard_min_duration,
    )

    _emit(on_stage, "story", "running", "执行全局带货叙事重排与字幕错字校对")
    story_res = run_semantic_story(
        all_clauses,
        target_seconds=target_seconds,
        product_hint=product_hint,
        hard_min_seconds=effective_hard_min,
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
    initial_spans = list(spans)
    cur_dur = max((sp.target_end for sp in spans), default=0.0)
    gate = evaluate_publish_gate(
        aligned_clauses,
        main_product=main_product,
        eligible_total_duration=eligible_total_dur,
        actual_duration_seconds=cur_dur,
        hard_min_seconds=hard_min_duration,
        llm_fn=llm_fn,
        provider=provider,
        model=model,
        cwd=ws,
        skip_ai_review=skip_ai_gate,
    )

    self_heal_meta: dict[str, Any] = {"triggered": False, "rounds": []}
    # 最多 2 轮真自愈闭环：
    # - 若仅时长不足（duration_too_short=true 且 Hook/结构已达标），保住现有优质 Hook 与主干，触发扩充自愈补齐高价值干货至 >= 95s；
    # - 若问题出在 Hook 或五幕结构衔接（hook_ok=false / structure_flow_ok=false），携带质检官具体意见重写重排（若同时偏短一并拉升时长）；
    # - 若仅存在具体违规/复读/截断子句（blocker_clause_ids），精准剔除并重对齐复检（剔除后若掉下 90s，下一轮自动扩充自愈）。
    if gate.status == "yellow" and max(0, int(max_heal_rounds)) > 0:
        round1_snapshot = gate.to_dict()
        heal_rounds_log: list[dict[str, Any]] = []
        accumulated_removed: list[int] = []
        hard_excluded_ids: set[int] = set()
        orig_dur = cur_dur
        max_rounds = max(1, min(2, int(max_heal_rounds)))

        for round_idx in range(1, max_rounds + 1):
            if gate.status != "yellow":
                break
            needs_rewrite = bool(gate.checks.get("needs_story_rewrite"))
            duration_too_short = bool(gate.checks.get("duration_too_short"))
            revision_advice = str(gate.checks.get("revision_advice") or "").strip()
            det_ids = set((gate.checks.get("deterministic") or {}).get("blocker_clause_ids") or [])
            hard_excluded_ids.update(det_ids)
            cur_dur = max((sp.target_end for sp in spans), default=0.0)

            if needs_rewrite or duration_too_short:
                expand_only = duration_too_short and not needs_rewrite
                strategy_name = (
                    "expand_duration"
                    if expand_only
                    else ("rewrite_and_expand" if duration_too_short else "rewrite_story")
                )
                # 若同时有合规/流畅度/串品具体违规句，将其加入排除集（避免重写/扩充再次选入）
                ai_rev = gate.checks.get("ai_review") or {}
                if (
                    det_ids
                    or ai_rev.get("compliance_ok") is False
                    or ai_rev.get("fluency_ok") is False
                    or ai_rev.get("single_product_ok") is False
                ):
                    hard_excluded_ids.update(gate.blocker_clause_ids)

                feedback_parts: list[str] = []
                if expand_only:
                    deficit = max(0.0, max(95.0, effective_hard_min + 5.0) - cur_dur)
                    feedback_parts.append(
                        f"【时长不足扩充】当前成片仅 {cur_dur:.1f}s（低于硬下限 {effective_hard_min:.1f}s），"
                        f"Hook 与五幕主干已过关，请原样保住优质开头与核心主干，"
                        f"从高价值候选池补充至少 {deficit:.1f}s 遗漏的卖点/工艺实测/多色穿搭干货，使总时长稳超 95-125s！"
                    )
                else:
                    if gate.checks.get("hook_ok") is False:
                        feedback_parts.append("【开头 Hook 不合格】前 3 秒开头偏平淡/连词起句/无头悬空，必须从候选池换用短平快 3-6s 王炸强 Hook 开场！")
                    if gate.checks.get("structure_flow_ok") is False:
                        feedback_parts.append("【结构衔接不合格】必须按《塞纳回忆》五幕递进重排（Hook → 痛点+面料版型 → 工艺实证 → 穿搭配色 → 干脆收尾），消除跳题与超长唠嗑段！")
                    if duration_too_short:
                        feedback_parts.append(
                            f"【同步扩充时长】当前成片仅 {cur_dur:.1f}s < 硬下限 {effective_hard_min:.1f}s，"
                            "请充分保留高价值卖点/工艺/穿搭金句（约 45-65 句），确保最终时长稳达 95-125s！"
                        )
                if gate.blockers:
                    feedback_parts.append("阻塞项：" + "；".join(gate.blockers))
                if revision_advice:
                    feedback_parts.append(f"修改建议：{revision_advice}")
                feedback_text = "\n".join(feedback_parts)

                prev_ids = [c.id for c in selected]
                backbone_ids = [cid for cid in prev_ids if cid not in hard_excluded_ids]
                candidate_pool = (
                    _build_expanded_candidate_pool(
                        story_pool,
                        all_clauses,
                        hard_excluded_ids,
                        min_pool_seconds=max(160.0, effective_hard_min * 1.65),
                    )
                    if duration_too_short
                    else story_pool
                )
                stage_msg = (
                    f"触发第 {round_idx} 轮时长扩充自愈（当前 {cur_dur:.1f}s < {effective_hard_min:.1f}s，保主干补充高价值干货至 95-125s）"
                    if expand_only
                    else f"触发第 {round_idx} 轮语义编导重写自愈（更换 Hook / 重排五幕结构）"
                )
                _emit(on_stage, "gate", "running", stage_msg)
                rewritten_res = run_semantic_story(
                    all_clauses,
                    target_seconds=target_seconds,
                    product_hint=main_product,
                    prebuilt_pool=candidate_pool,
                    hook_candidate_ids=story_hook_ids,
                    revision_feedback=feedback_text,
                    previous_ordered_ids=backbone_ids,
                    exclude_clause_ids=hard_excluded_ids,
                    expand_duration_only=expand_only,
                    current_duration_seconds=cur_dur,
                    hard_min_seconds=effective_hard_min,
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
                            "strategy": strategy_name,
                            "applied": False,
                            "stopped_reason": "rewritten_order_unchanged" if new_ids == prev_ids else "empty_rewrite",
                        }
                    )
                    break

                healed_spans = build_aligned_spans(rewritten_selected, all_clauses, align_audio=align_audio)
                healed_dur = max((sp.target_end for sp in healed_spans), default=0.0)
                if expand_only:
                    if not healed_spans or (healed_dur <= cur_dur + 0.5 and healed_dur < effective_hard_min):
                        heal_rounds_log.append(
                            {
                                "round": round_idx,
                                "strategy": strategy_name,
                                "applied": False,
                                "stopped_reason": f"扩充后时长未有效提升（{healed_dur:.1f}s vs 原 {cur_dur:.1f}s）",
                            }
                        )
                        break
                else:
                    min_allowed_dur = min(float(min_heal_duration), orig_dur * 0.6) if orig_dur > 0 else 0.0
                    if not healed_spans or healed_dur < min_allowed_dur:
                        heal_rounds_log.append(
                            {
                                "round": round_idx,
                                "strategy": strategy_name,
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
                    eligible_total_duration=eligible_total_dur,
                    actual_duration_seconds=healed_dur,
                    hard_min_seconds=hard_min_duration,
                    llm_fn=llm_fn,
                    provider=provider,
                    model=model,
                    cwd=ws,
                    skip_ai_review=skip_ai_gate,
                )
                heal_rounds_log.append(
                    {
                        "round": round_idx,
                        "strategy": strategy_name,
                        "applied": True,
                        "previous_ordered_ids": prev_ids,
                        "new_ordered_ids": new_ids,
                        "previous_duration_seconds": round(cur_dur, 3),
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
                    eligible_total_duration=eligible_total_dur,
                    actual_duration_seconds=healed_dur,
                    hard_min_seconds=hard_min_duration,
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
            story_changed = any(
                s in strategies for s in ("rewrite_story", "expand_duration", "rewrite_and_expand")
            ) or _spans_changed_significantly(initial_spans, spans)
            # 若重写/扩充自愈导致定稿 span 变动较大且准备交付（绿灯或 force_render），对最终 span 重跑 A 轨体检与高清二审垫镜
            if (
                story_changed
                and not skip_vision
                and (gate.status == "green" or force_render)
            ):
                _emit(
                    on_stage,
                    "vision",
                    "running",
                    "扩充/重写自愈定稿后，对最终片段重跑 A 轨体检与高清二审垫镜",
                )
                if vision_meta.get("b_candidates"):
                    overlays, vision_meta = replan_broll_after_story_rewrite(
                        spans,
                        vision_meta,
                        ws,
                        main_product=main_product,
                        vision_fn=vision_fn,
                    )
                else:
                    overlays, vision_meta = plan_broll_overlays(
                        spans,
                        all_clauses,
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
            if "expand_duration" in strategies and "rewrite_story" not in strategies and "rewrite_and_expand" not in strategies:
                action_desc = "时长不足保主干扩充自愈"
            elif any(s in strategies for s in ("rewrite_story", "rewrite_and_expand")):
                action_desc = "语义编导重写/扩充重排"
            else:
                action_desc = f"剔除子句 {accumulated_removed}"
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
            "duration_gate": {
                "eligible_total_seconds": round(eligible_total_dur, 3),
                "eligible_clause_count": eligible_clause_count,
                "hard_min_seconds": round(float(hard_min_duration), 3),
                "effective_hard_min_seconds": round(effective_hard_min, 3),
                "short_source_relaxed": short_source_relaxed,
                "final_duration_seconds": round(total_dur, 3),
            },
            "dedup_snapshot": dedup_snapshot,
            "dedup_snapshot_path": str(dedup_snapshot_path),
            "render": render_meta,
        },
    )
    (ws / "lite_result.json").write_text(json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    return result
