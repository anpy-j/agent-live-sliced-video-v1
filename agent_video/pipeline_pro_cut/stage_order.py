# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）S3.5（语义归组）与 S4（黄金前 3 秒、防撞车、质量门禁、去水、口头词、句内气口快剪）。"""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any, Callable

from .. import breath as breath_mod
from .. import filler_rules, order_prune, semantic_groups
from ..ai_fallback import response_check
from ..pipeline.ai import ORDER_SCHEMA
from ..pipeline.errors import AIReturnError
from ..pipeline.run import _sanitize_order_ids
from . import history
from .config import StageCallback, dump_json, emit
from .prompts import MAX_HOOK_SECONDS, build_pro_cut_order_prompt
from .selection import (
    audit_order_quality,
    build_pro_cut_candidates,
    filter_non_standalone_candidates,
    rectify_body_errors,
    rectify_hook_from_pool,
    validate_pro_cut_order_structure,
)

MAX_QUALITY_REWRITES = 2


def _clean_pro_cut_fillers(selected: list[dict[str, Any]],
                           clauses: list[dict[str, Any]],
                           workdir: str,
                           enabled: bool,
                           media: str | None = None,
                           virtual_timeline: Any | None = None) -> dict[str, Any]:
    snapshot = filler_rules.load_rules() if enabled else {"revision": "disabled", "rules": []}
    words = filler_rules.load_words(workdir, clauses) if enabled else []
    report = filler_rules.clean_selection(selected, words, snapshot)
    if enabled and media is not None and os.path.isfile(str(media)):
        from ..filler_audio import refine_cleanup
        report = refine_cleanup(report, words, media, virtual_timeline)
    report["integration"] = {"version": "pro_cut", "stage": "S4", "enabled": bool(enabled)}
    dump_json(os.path.join(workdir, "filler-rules.snapshot.json"), report["rules"])
    return report


def _calibrate_pro_cut_breath(clips: list[dict[str, Any]],
                              media: str,
                              virtual_timeline: Any | None,
                              workdir: str,
                              enabled: bool,
                              interior_pause_min_sec: float = 0.35) -> dict[str, Any] | None:
    if not enabled:
        return None
    words = filler_rules.load_words(workdir, [])
    return breath_mod.calibrate(
        clips, media, virtual_timeline, words=words,
        trim_interior_pauses=True,
        interior_pause_min_sec=interior_pause_min_sec,
        adaptive_noise=True,
    )


def _request_pro_cut_order(call_fn: Callable,
                           model: str,
                           base_prompt: str,
                           all_by_id: dict[int, dict[str, Any]],
                           active_hook_pool: list[dict[str, Any]],
                           target_seconds: tuple[float, float],
                           grouping: dict[str, Any] | None,
                           history_sigs: dict[str, Any],
                           history_exhausted: bool,
                           product_name: str | None,
                           workdir: str,
                           on_stage: StageCallback | None,
                           ai_timeout: int) -> tuple[dict[str, Any], tuple, dict[str, Any], int]:
    """带 Hook ≤5s、防撞车、global_quality 质量门禁（最多 2 轮自动重写）与时长上限拦截的 S4 请求。"""
    all_candidates_list = list(all_by_id.values())
    _, high = target_seconds
    attempts: list[dict[str, Any]] = []
    feedback = ""
    last_good: tuple[dict[str, Any], tuple, dict[str, Any]] | None = None
    calls = 0

    def _structural_validate(raw_data: dict[str, Any]) -> tuple[dict[str, Any], tuple]:
        normalized, _ = _sanitize_order_ids(raw_data, all_candidates_list)
        validated = validate_pro_cut_order_structure(
            normalized,
            all_by_id,
            excluded_hook_first_ids=history_sigs["first_ids"] if not history_exhausted else None,
            excluded_hook_first_members=history_sigs["first_members"] if not history_exhausted else None,
            excluded_hook_combos=history_sigs["combos"] if not history_exhausted else None,
            excluded_hook_member_combos=history_sigs["member_combos"] if not history_exhausted else None,
            max_hook_seconds=MAX_HOOK_SECONDS,
            enforce_hook_history=not history_exhausted,
            enforce_max_hook=True,
        )
        semantic_groups.validate_order(normalized, grouping)
        return normalized, validated

    # 最多 1 次初试 + MAX_QUALITY_REWRITES (2) 轮自动重写纠偏
    max_attempts = 1 + MAX_QUALITY_REWRITES
    for attempt in range(max_attempts):
        calls += 1
        try:
            with response_check(_structural_validate):
                raw = call_fn(model, base_prompt + feedback, ORDER_SCHEMA, ai_timeout)
            normalized, validated = _structural_validate(raw)
        except AIReturnError as exc:
            attempts.append({"attempt": attempt + 1, "stage": "structure", "error": str(exc)})
            dump_json(os.path.join(workdir, "order.recovery.json"), {"attempts": attempts})
            if attempt + 1 < max_attempts:
                emit(on_stage, "order", "start", f"爆款精剪 S4 校验未通过，第 {attempt + 1} 次自动重写：{exc}")
                feedback = (
                    f"\n【上次编排未通过硬性校验】{exc}。\n"
                    f"请严格遵守：hook 总时长 ≤ {MAX_HOOK_SECONDS:g}s、总时长 ≤ {high:g}s、"
                    "不使用历史已用 Hook、不出现子句重叠、sections 与 ordered_ids 一致。"
                )
                continue
            # 最后一轮若是 Hook 超长或结构尚可纠偏：尝试宽容校验 + 候选池 Hook 纠偏
            if last_good is not None:
                break
            raise

        main_product, ordered_ids, total_dur, sections, hook_dur = validated
        resolved_product = product_name or main_product
        quality = audit_order_quality(sections, all_by_id, resolved_product)
        over_cap = total_dur > high + 1e-6
        attempts.append({
            "attempt": attempt + 1,
            "hook_seconds": hook_dur,
            "total_seconds": total_dur,
            "opening_errors": quality["opening_errors"],
            "body_errors": quality.get("body_errors") or [],
            "over_cap": over_cap,
            "opening_score": quality["review"].get("opening_score"),
        })
        dump_json(os.path.join(workdir, "order.recovery.json"), {"attempts": attempts})
        last_good = (normalized, validated, quality)

        issues_for_retry: list[str] = []
        if not quality["ok"]:
            issues_for_retry.extend(err["detail"] for err in quality["opening_errors"])
            issues_for_retry.extend(err["detail"] for err in quality.get("body_errors") or [])
        if over_cap:
            issues_for_retry.append(
                f"成片总时长 {total_dur:.2f}s 超过硬上限 {high:g}s，请删减次要段落至 {high:g}s 以内"
            )
        if not issues_for_retry:
            return normalized, validated, quality, calls

        if attempt + 1 < max_attempts:
            reason_text = "；".join(issues_for_retry)
            emit(on_stage, "order", "start", f"爆款精剪 质量/时长门禁触发第 {attempt + 1} 轮重写：{reason_text}")
            feedback = (
                f"\n【上次编排未通过质量/时长门禁】{reason_text}。\n"
                "请更换强身材痛点/显瘦反差/场景痛点开头（严禁寒暄、空泛夸赞、叫卖或悬空指代），"
                "并移除或替换正文中的悬空条件句（unfinished_condition）、悬空指代（dangling_reference）或未说完的断句，"
                f"确保 Hook ≤ {MAX_HOOK_SECONDS:g}s 且成片总时长 ≤ {high:g}s。"
            )
            continue

    assert last_good is not None
    normalized, validated, quality = last_good
    return normalized, validated, quality, calls


def run_s4_order(clauses: list[dict[str, Any]],
                 workdir: str,
                 shared_dir: Path,
                 media: str,
                 source_name: str,
                 duration: float,
                 *,
                 call_fn: Callable,
                 model: str,
                 target_seconds: tuple[float, float],
                 plugins: dict[str, bool],
                 product_name: str | None = None,
                 angle: str | None = None,
                 job_id: str | None = None,
                 ai_timeout: int = 300,
                 virtual_timeline: Any | None = None,
                 timeline_extra: dict[str, Any] | None = None,
                 stop_after: str | None = None,
                 on_stage: StageCallback | None = None) -> dict[str, Any]:
    """执行爆款精剪（pro_cut）S3.5（语义归组）与 S4（黄金前 3 秒编排、去水、口头词、句内气口快剪）。"""
    all_by_id, body_candidates, hook_candidates = build_pro_cut_candidates(clauses)
    if not body_candidates:
        raise AIReturnError("爆款精剪没有可供 S4 编排的候选句单元")

    # S3.5 语义归组（爆款精剪默认开启，启用无商品名/未知主体按核心卖点归组，不依赖 data/rule_pipeline.json）
    sg_config = {"version": "pro_cut", "stage": "S3–S4", "enabled": bool(plugins.get("semantic_groups", True))}
    grouping = semantic_groups.prepare(
        body_candidates, workdir, model, ai_timeout, call_fn,
        lambda sid, status, msg: emit(on_stage, sid, status, msg),
        sg_config, product_name,
        stop_after=stop_after if stop_after in {"claim_extract", "claim_group"} else None,
        allow_unknown_subject_grouping=True,
    )
    if stop_after in {"claim_extract", "claim_group"}:
        return {"stage": stop_after, **(grouping or {})}

    ai_calls = int((grouping or {}).get("ai_calls") or 0)

    # 消费 claim_extract 的 standalone 字段，过滤孤立 standalone=False 残句候选
    extracted_items = (grouping or {}).get("items")
    body_candidates, hook_candidates, filtered_non_standalone_ids = filter_non_standalone_candidates(
        body_candidates, hook_candidates, extracted_items,
    )
    if filtered_non_standalone_ids:
        all_by_id = {int(c["id"]): c for c in body_candidates}
        for hook_cand in hook_candidates:
            all_by_id[int(hook_cand["id"])] = hook_cand
        if grouping is not None:
            remaining_body_ids = {int(c["id"]) for c in body_candidates}
            pruned_groups: list[dict[str, Any]] = []
            for grp in grouping.get("groups") or []:
                kept_gids = [int(gid) for gid in grp.get("ids") or [] if int(gid) in remaining_body_ids]
                if len(kept_gids) >= 2:
                    pruned_groups.append({**grp, "ids": kept_gids})
            grouping = {
                **grouping,
                "groups": pruned_groups,
                "filtered_non_standalone_ids": filtered_non_standalone_ids,
            }

    # 读取同素材防撞车历史并决定本轮切入角度
    entries = history.load_edit_history(shared_dir)
    chosen_angle = history.choose_angle(entries, explicit_angle=angle)
    history_sigs = history.used_hook_signatures(entries)
    active_hooks, hook_history_info = history.filter_hooks_against_history(hook_candidates, entries)
    body_usage = history.body_usage_counts(body_candidates, entries)

    available = sum(float(c["end"]) - float(c["start"]) for c in body_candidates)
    emit(
        on_stage, "order", "start",
        f"爆款精剪 黄金钩子编排（角度：{chosen_angle}，目标 {target_seconds[0]:g}~{target_seconds[1]:g}s，"
        f"Hook 候选 {len(active_hooks)} 条）",
    )

    prompt = (
        build_pro_cut_order_prompt(
            active_hooks, body_candidates, target_seconds,
            angle=chosen_angle, product_name=product_name,
            available=available, body_usage=body_usage,
        )
        + semantic_groups.order_suffix(grouping)
    )

    _, validated, quality, order_calls = _request_pro_cut_order(
        call_fn, model, prompt, all_by_id, active_hooks, target_seconds,
        grouping, history_sigs, bool(hook_history_info.get("exhausted")),
        product_name, workdir, on_stage, ai_timeout,
    )
    ai_calls += order_calls
    main_product, ordered_ids, _, sections, _ = validated
    main_product = product_name or main_product

    # 若重试后 Hook 仍超时或命中严重开头问题，从候选池安全纠偏
    sections, ordered_ids, hook_rectified, rectify_note = rectify_hook_from_pool(
        sections, all_by_id, active_hooks, main_product, max_hook_seconds=MAX_HOOK_SECONDS,
    )
    if hook_rectified:
        emit(on_stage, "order", "start", rectify_note)

    # 若重试后正文仍残留明确断裂错误（如 unfinished_condition / dangling_reference），确定性剔除兜底
    sections, ordered_ids, body_errors_rectified, body_rectify_note = rectify_body_errors(
        sections, all_by_id, main_product,
    )
    if body_errors_rectified:
        emit(on_stage, "order", "start", body_rectify_note)

    # order_prune：先接通 LLM 纯减法去水（异常时优雅降级回退），再执行规则级 prune_order 硬上限与同卖点冗余兜底
    llm_prune_report: dict[str, Any] | None = None
    dedup_groups = (grouping or {}).get("groups") if grouping is not None else None
    if plugins.get("order_prune", True):
        llm_min_seconds = max(
            order_prune.MIN_SECONDS_BOUNDS[0],
            min(60, int(round(float(target_seconds[0])))),
        )
        order_prune.save_s4_original(workdir, {
            "main_product": main_product,
            "sections": copy.deepcopy(sections),
            "ordered_ids": list(ordered_ids),
        })
        try:
            llm_prune_report = order_prune.prune(
                list(all_by_id.values()),
                ordered_ids,
                sections,
                main_product,
                workdir,
                model,
                ai_timeout,
                call_fn,
                lambda sid, status, msg: emit(on_stage, sid, status, msg),
                {"enabled": True, "min_seconds": llm_min_seconds},
            )
        except Exception as exc:
            emit(on_stage, "order_prune", "done", f"爆款精剪 LLM 去水审校异常，已降级回退规则裁剪：{exc}")
            llm_prune_report = {
                "enabled": True,
                "fallback": True,
                "error": str(exc),
                "min_seconds": llm_min_seconds,
                "ai_calls": 0,
                "removed": [],
                "protected": [],
            }
        else:
            if llm_prune_report is not None:
                ai_calls += int(llm_prune_report.get("ai_calls") or 0)
                if llm_prune_report.get("kept_sections") and llm_prune_report.get("kept_ids"):
                    sections = llm_prune_report["kept_sections"]
                    ordered_ids = llm_prune_report["kept_ids"]

        prune_report = order_prune.prune_order(
            sections, all_by_id,
            protect_hook=False,
            max_hook_seconds=MAX_HOOK_SECONDS,
            max_total_seconds=target_seconds[1],
            body_usage=body_usage,
            dedup_groups=dedup_groups,
        )
        sections = prune_report["sections"]
        ordered_ids = prune_report["ordered_ids"]
        llm_removed = (llm_prune_report or {}).get("removed") or []
        prune_report["llm_prune"] = llm_prune_report
        prune_report["llm_removed_count"] = len(llm_removed)
        prune_report["total_removed_count"] = int(prune_report.get("removed_count") or 0) + len(llm_removed)
    else:
        # 即使手动关闭 order_prune，仍执行总时长硬上限保护
        prune_report = order_prune.prune_order(
            sections, all_by_id,
            protect_hook=True,
            max_hook_seconds=MAX_HOOK_SECONDS,
            max_total_seconds=target_seconds[1],
            body_usage=body_usage,
        )
        sections = prune_report["sections"]
        ordered_ids = prune_report["ordered_ids"]

    # 重新执行一次最终质量快照
    final_quality = audit_order_quality(sections, all_by_id, main_product)
    hook_ids = sections[0]["ids"] if sections and sections[0]["role"] == "hook" else []
    hook_duration = round(sum(float(all_by_id[cid]["end"]) - float(all_by_id[cid]["start"]) for cid in hook_ids), 3)

    # 更新 timeline.json 上的子句 order 序号
    position = {cid: idx for idx, cid in enumerate(ordered_ids)}
    member_to_pos: dict[int, int] = {}
    for cid in ordered_ids:
        for mid in all_by_id[cid].get("members") or [cid]:
            member_to_pos[int(mid)] = position[cid]
    for clause in clauses:
        clause["order"] = member_to_pos.get(int(clause["id"]))
    timeline_data = {"source": source_name, "duration": duration, "clauses": clauses, **(timeline_extra or {})}
    dump_json(os.path.join(workdir, "timeline.json"), timeline_data)

    # S4 后置：口头词清理 + 气口快剪（含句内停顿 Jump Cut）
    selected_candidates = [copy.deepcopy(all_by_id[cid]) for cid in ordered_ids]
    cleanup = _clean_pro_cut_fillers(
        selected_candidates, clauses, workdir,
        enabled=bool(plugins.get("filler", True)),
        media=media, virtual_timeline=virtual_timeline,
    )
    cleaned_clips = cleanup["cleaned_candidates"]
    breath_report = _calibrate_pro_cut_breath(
        cleaned_clips, media, virtual_timeline, workdir,
        enabled=bool(plugins.get("breath", True)),
        interior_pause_min_sec=0.35,
    )
    final_clips = breath_report["cleaned_candidates"] if breath_report is not None else cleaned_clips
    total_seconds = round(
        breath_report["total_seconds"] if breath_report is not None else cleanup["total_seconds"], 3
    )

    # 原子写入同素材防撞车历史 shared/edit_history.json
    hook_member_ids = [int(m) for cid in hook_ids for m in (all_by_id[cid].get("members") or [cid])]
    ordered_member_ids = [int(m) for cid in ordered_ids for m in (all_by_id[cid].get("members") or [cid])]
    history_entry = history.record_edit_history(
        shared_dir,
        job_id=job_id or Path(workdir).name,
        angle=chosen_angle,
        hook_ids=hook_ids,
        ordered_ids=ordered_ids,
        hook_member_ids=hook_member_ids,
        ordered_member_ids=ordered_member_ids,
    )

    result = {
        "stage": "order",
        "pipeline_version": "pro_cut",
        "main_product": main_product,
        "angle": chosen_angle,
        "sections": sections,
        "ordered_ids": ordered_ids,
        "selected_candidates": selected_candidates,
        "hook_seconds": hook_duration,
        "hook_rectified": hook_rectified,
        "hook_rectify_note": rectify_note,
        "body_errors_rectified": body_errors_rectified,
        "body_rectify_note": body_rectify_note,
        "filtered_non_standalone_ids": filtered_non_standalone_ids,
        "total_seconds": total_seconds,
        "ai_calls": ai_calls,
        "plugins": plugins,
        "quality_gate": final_quality,
        "order_prune": prune_report,
        "filler_cleanup": cleanup,
        "edit_history": {
            "entry": history_entry,
            "previous_count": len(entries),
            **hook_history_info,
        },
        "final_clips": final_clips,
        **({"semantic_groups": grouping} if grouping is not None else {}),
        **({"breath_detection": breath_report} if breath_report is not None else {}),
    }
    dump_json(os.path.join(workdir, "order.json"), result)
    emit(
        on_stage, "order", "done",
        f"爆款精剪编排完成（角度：{chosen_angle}，Hook {hook_duration:.2f}s，共 {len(final_clips)} 段 / {total_seconds:.2f}s）",
    )
    return result
