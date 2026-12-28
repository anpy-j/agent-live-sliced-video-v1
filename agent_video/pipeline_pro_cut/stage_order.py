# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）S4 编排阶段：二洗导演精剪重排 → 三洗观众终审把关 → 连续子句自然合并 → 口头词/气口快剪。"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, Callable

from .. import breath as breath_mod
from .. import filler_rules
from ..ai_fallback import response_check
from ..pipeline.errors import AIReturnError
from . import history
from .cache import WASH1_SCHEMA_VERSION
from .compliance import filter_compliant_clauses, is_livestream_transition_opening
from .config import StageCallback, dump_json, emit
from .prompts import (
    OVERLONG_SLIM_SCHEMA,
    WASH2_SCHEMA,
    WASH3_SCHEMA,
    build_overlong_slim_prompt,
    build_wash2_prompt,
    build_wash3_prompt,
)
from .selection import (
    DEFAULT_CONTIGUOUS_MERGE_GAP,
    OVERLONG_HARD_CAP_SECONDS,
    apply_overlong_slim_response,
    apply_wash3_review,
    build_wash3_precheck_hints,
    cleanup_isolated_micro_fragments,
    enforce_clip_duration_cap,
    find_bad_opening_connector,
    find_boundary_completions,
    find_overlong_clips,
    is_manual_spec_opening,
    is_redundant_replenish_candidate,
    is_weak_or_dangling_opening,
    merge_contiguous_clauses,
    normalize_section_boundaries,
    repair_bad_opening_connector,
    repair_severe_repetitions,
    repair_truncated_run_tails,
    restore_local_chronology,
    validate_wash2_response,
)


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


def _load_wash1_meta_from_workdir(workdir: str) -> dict[str, Any]:
    for filename in ("clauses.judged.json", "timeline.json"):
        path = Path(workdir) / filename
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            meta = data.get("wash1")
            if isinstance(meta, dict):
                return meta
        except (OSError, ValueError, TypeError):
            continue
    return {}


def _run_wash2(call_fn: Callable,
               model: str,
               pool_clauses: list[dict[str, Any]],
               pool_by_id: dict[int, dict[str, Any]],
               target_seconds: tuple[float, float],
               *,
               main_product: str,
               core_selling_points: list[str],
               used_hook_ids: list[int],
               used_clause_ids: list[int] | None = None,
               history_exhausted: bool = False,
               product_name: str | None = None,
               angle: str | None = None,
               ai_timeout: int = 300,
               on_stage: StageCallback | None = None) -> tuple[dict[str, Any], int]:
    """执行二洗导演精剪重排；若非耗尽池状态下开头撞车/弱开头或二剪正文重合度过高，自动带反馈纠偏 1 次。"""
    base_prompt = build_wash2_prompt(
        pool_clauses,
        target_seconds,
        main_product=main_product,
        core_selling_points=core_selling_points,
        used_hook_ids=used_hook_ids,
        used_clause_ids=used_clause_ids,
        angle=angle,
    )

    used_set = set(used_hook_ids)
    used_clause_set = {int(x) for x in (used_clause_ids or [])}
    calls = 0
    feedback = ""
    last_result: dict[str, Any] | None = None
    max_attempts = 2

    for attempt in range(max_attempts):
        calls += 1
        with response_check(
            lambda data: validate_wash2_response(
                data, pool_by_id, product_name=product_name, default_main_product=main_product,
            )
        ):
            raw = call_fn(model, base_prompt + feedback, WASH2_SCHEMA, ai_timeout)
        result = validate_wash2_response(
            raw, pool_by_id, product_name=product_name, default_main_product=main_product,
        )
        last_result = result
        first_hook_id = result["hook_ids"][0] if result["hook_ids"] else None
        first_hook_clause = pool_by_id.get(first_hook_id) if first_hook_id is not None else None
        first_hook_text = str(first_hook_clause.get("text") or "") if first_hook_clause else ""
        first_hook_dur = (
            max(0.0, float(first_hook_clause["end"]) - float(first_hook_clause["start"]))
            if first_hook_clause else None
        )

        hook_collision = bool(used_set and not history_exhausted and first_hook_id in used_set)
        bad_live_hook = is_livestream_transition_opening(first_hook_text)
        bad_connector = find_bad_opening_connector(first_hook_text)
        weak_hook = is_weak_or_dangling_opening(first_hook_text, duration=first_hook_dur)
        hook_text_all = "".join(str(pool_by_id[cid].get("text") or "").strip() for cid in result["hook_ids"] if cid in pool_by_id)
        manual_spec_hook = is_manual_spec_opening(hook_text_all)
        body_ids = [cid for cid in result["ordered_ids"] if cid not in set(result["hook_ids"])]
        body_overlap_ratio = (
            len(set(body_ids) & used_clause_set) / max(1, len(body_ids))
            if (used_clause_set and body_ids) else 0.0
        )
        high_body_overlap = bool(used_clause_set and len(body_ids) >= 4 and body_overlap_ratio > 0.60)
        if not hook_collision and not bad_live_hook and not bad_connector and not weak_hook and not manual_spec_hook and not high_body_overlap:
            return result, calls
        if attempt + 1 < max_attempts:
            reasons: list[str] = []
            if hook_collision:
                reasons.append(f"开头 ID {first_hook_id} 已在同素材历史成片使用过，请严格避开 {sorted(used_set)} 并换一条全新种草切入角度")
            if bad_live_hook:
                reasons.append(f"开头「{first_hook_text[:20]}」属于直播间串场开场白，抖音路人听不懂")
            if bad_connector:
                reasons.append(f"开头首句「{first_hook_text[:20]}」以残缺承接词「{bad_connector}」开头（硬禁）")
            if weak_hook:
                reasons.append(f"开头属于悬空/平淡弱开头（{weak_hook}）")
            if manual_spec_hook:
                reasons.append(f"开头属于平铺直叙的材质/版型说明书式伪 Hook（{manual_spec_hook}），应放正文而非开头")
            if high_body_overlap:
                reasons.append(
                    f"与同素材上一剪正文重合率过高（{body_overlap_ratio:.0%} > 50%），请优先改选标注为 [新] 的卖点块并将重合率压到 50% 以下"
                )
            reason_msg = "；".join(reasons)
            emit(on_stage, "order", "start", f"二洗触发自动纠偏：{reason_msg}")
            feedback = (
                f"\n【二洗纠正】{reason_msg}。"
                "请从自然语段块另选 1–2 句 100% 合规、无承接残头、非说明书/弱反问的真王炸开头"
                "（强痛点/反差击穿 > 情绪/场景画面冲击 > 震撼视觉/稀缺/硬核实测），并优先用 [新] 卖点块拉开差异化。"
            )

    assert last_result is not None
    return last_result, calls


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
                 wash1_meta: dict[str, Any] | None = None,
                 contiguous_merge_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP,
                 on_stage: StageCallback | None = None) -> dict[str, Any]:
    """执行爆款精剪（pro_cut）S4：二洗导演精剪重排 → 三洗观众终审把关 → 连续子句合并 → 口头词/气口快剪。"""
    raw_pool_clauses = sorted(
        [c for c in clauses if c.get("usable")],
        key=lambda c: (float(c["start"]), float(c["end"]), int(c["id"])),
    )
    pool_clauses, order_compliance_blocked = filter_compliant_clauses(raw_pool_clauses)
    if not pool_clauses:
        raise AIReturnError("爆款精剪一洗干货池为空（或全部命中合规拦截），没有可供二洗编排的子句")

    pool_by_id = {int(c["id"]): c for c in pool_clauses}
    pool_seconds = round(
        sum(max(0.0, float(c["end"]) - float(c["start"])) for c in pool_clauses), 3,
    )

    resolved_wash1 = dict(wash1_meta) if isinstance(wash1_meta, dict) else _load_wash1_meta_from_workdir(workdir)
    wash1_product = (
        str(product_name).strip()
        if (product_name and str(product_name).strip())
        else str(resolved_wash1.get("main_product") or "").strip()
    )
    core_selling_points = [
        str(x).strip() for x in (resolved_wash1.get("core_selling_points") or []) if str(x).strip()
    ]

    # 同素材多剪防撞车历史（按当前 Wash1 schema 隔离并排除当前 job_id 自身防重启自撞车）
    current_job_id = str(job_id or Path(workdir).name).strip()
    active_schema = str(resolved_wash1.get("schema_version") or WASH1_SCHEMA_VERSION).strip() or WASH1_SCHEMA_VERSION
    entries = history.load_edit_history(shared_dir)
    scoped_entries = history.filter_entries_excluding_job(
        history.filter_entries_by_schema(entries, active_schema),
        current_job_id,
    )
    used_hook_ids, history_info = history.resolve_used_hook_ids(
        entries, pool_clauses, schema_version=active_schema, max_recent=5,
        exclude_job_id=current_job_id,
    )
    used_clause_ids, clause_history_info = history.resolve_used_clause_ids(
        entries,
        pool_clauses,
        target_min=min(float(target_seconds[0]), float(target_seconds[1])),
        schema_version=active_schema,
        exclude_job_id=current_job_id,
    )
    active_used_clause_ids = used_clause_ids if clause_history_info.get("sufficient_fresh_pool") else []
    explicit_angle = str(angle).strip() if (angle and str(angle).strip()) else ""
    recorded_angle = explicit_angle or "自动选优"

    emit(
        on_stage, "order", "start",
        f"爆款精剪 二洗导演精剪重排（干货池 {len(pool_clauses)} 句 / {pool_seconds:.1f}s，"
        f"目标 {target_seconds[0]:g}~{target_seconds[1]:g}s）",
    )

    wash2_result, wash2_calls = _run_wash2(
        call_fn,
        model,
        pool_clauses,
        pool_by_id,
        target_seconds,
        main_product=wash1_product,
        core_selling_points=core_selling_points,
        used_hook_ids=used_hook_ids,
        used_clause_ids=active_used_clause_ids,
        history_exhausted=bool(history_info.get("exhausted")),
        product_name=product_name,
        angle=explicit_angle or None,
        ai_timeout=ai_timeout,
        on_stage=on_stage,
    )
    ai_calls = wash2_calls
    main_product = wash2_result["main_product"]

    # 先对二洗结果执行一次确定性局部顺排（修复同讲解块 <=25s 倒序），让三洗看到自然顺畅的成片
    w2_secs_fixed, w2_ids_fixed, w2_chrono_fixes = restore_local_chronology(
        wash2_result["sections"], clauses,
    )
    if w2_chrono_fixes:
        wash2_result = {
            **wash2_result,
            "sections": w2_secs_fixed,
            "ordered_ids": w2_ids_fixed,
            "hook_ids": list(w2_secs_fixed[0]["ids"]),
            "chronology_fixes": w2_chrono_fixes,
        }

    # 三洗｜观众终审把关（注入客观预检提示，查合规/开头品类词/半截残句/碎段/准废话/复读，异常优雅回退二洗）
    selected_w2_set = set(wash2_result["ordered_ids"])
    remaining_pool = [c for c in pool_clauses if int(c["id"]) not in selected_w2_set]
    boundary_completions = find_boundary_completions(
        wash2_result["ordered_ids"], clauses, max_gap=contiguous_merge_gap,
    )
    wash3_legal_by_id = dict(pool_by_id)
    for item in boundary_completions:
        comp_clause = item["clause"]
        wash3_legal_by_id[int(comp_clause["id"])] = comp_clause

    precheck_hints = build_wash3_precheck_hints(
        wash2_result,
        clauses,
        pool_clauses,
        used_hook_ids=used_hook_ids,
        max_gap=contiguous_merge_gap,
        target_seconds=target_seconds,
    )

    emit(
        on_stage, "order", "start",
        f"爆款精剪 三洗观众终审把关（二洗 {len(wash2_result['ordered_ids'])} 句 / "
        f"{wash2_result['total_seconds']:.1f}s，剩余池 {len(remaining_pool)} 句，预检提示 {len(precheck_hints)} 项）",
    )

    wash3_prompt = build_wash3_prompt(
        wash2_result,
        pool_by_id,
        remaining_pool,
        target_seconds,
        core_selling_points=core_selling_points,
        used_hook_ids=used_hook_ids,
        boundary_completions=boundary_completions,
        precheck_hints=precheck_hints,
        all_clauses=clauses,
        max_gap=contiguous_merge_gap,
    )

    try:
        with response_check(
            lambda data: apply_wash3_review(
                data, wash2_result, wash3_legal_by_id,
                target_seconds=target_seconds,
                all_clauses=clauses,
                pool_clauses=pool_clauses,
                used_hook_ids=used_hook_ids,
                max_gap=contiguous_merge_gap,
            )
        ):
            raw_wash3 = call_fn(model, wash3_prompt, WASH3_SCHEMA, ai_timeout)
        ai_calls += 1
        final_sections, final_ordered_ids, wash3_report = apply_wash3_review(
            raw_wash3, wash2_result, wash3_legal_by_id,
            target_seconds=target_seconds,
            all_clauses=clauses,
            pool_clauses=pool_clauses,
            used_hook_ids=used_hook_ids,
            max_gap=contiguous_merge_gap,
        )
    except Exception as exc:
        final_sections = copy.deepcopy(wash2_result["sections"])
        final_ordered_ids = list(wash2_result["ordered_ids"])
        wash3_report = {
            "status": "fallback",
            "approved": True,
            "changed": False,
            "fallback": True,
            "p0_guard_triggered": False,
            "p0_guard_reasons": [],
            "p0_guard_actions": [],
            "error": str(exc),
            "verdict_summary": f"三洗终审异常，已优雅回退使用二洗结果：{exc}",
            "issues": [],
            "added_ids": [],
            "removed_ids": [],
            "dropped_invalid_ids": [],
            "dropped_compliance_ids": [],
            "before_count": len(final_ordered_ids),
            "after_count": len(final_ordered_ids),
            "before_seconds": wash2_result["total_seconds"],
            "after_seconds": wash2_result["total_seconds"],
        }
        emit(on_stage, "order", "start", f"三洗观众终审异常，已回退二洗结果：{exc}")

    # 终版确定性后护栏：局部顺排 + 半截残句修补兜底 + 首句承接残头硬禁兜底 + 严重同义复读兜底
    final_sections, final_ordered_ids, final_chrono_fixes = restore_local_chronology(
        final_sections, clauses,
    )
    final_sections, final_ordered_ids, tail_repairs = repair_truncated_run_tails(
        final_sections, clauses, max_gap=contiguous_merge_gap,
    )
    final_sections, final_ordered_ids, opening_guard_actions = repair_bad_opening_connector(
        final_sections, clauses, pool_clauses=pool_clauses, used_hook_ids=used_hook_ids,
    )
    if opening_guard_actions:
        wash3_report.setdefault("p0_guard_actions", []).extend(opening_guard_actions)
    final_sections, final_ordered_ids, rep_guard_actions = repair_severe_repetitions(
        final_sections, clauses, main_product=main_product, max_gap=contiguous_merge_gap,
    )
    if rep_guard_actions:
        wash3_report.setdefault("p0_guard_actions", []).extend(rep_guard_actions)
    wash1_pool_ids = set(pool_by_id.keys())
    explicitly_removed_ids: set[int] = {int(x) for x in (wash3_report.get("removed_ids") or [])}
    protected_micro_ids: set[int] = {int(x) for x in (wash3_report.get("added_ids") or [])}
    final_sections, final_ordered_ids, micro_fragment_repairs = cleanup_isolated_micro_fragments(
        final_sections,
        clauses,
        target_seconds=target_seconds,
        max_gap=contiguous_merge_gap,
        pool_ids=wash1_pool_ids,
        removed_ids=explicitly_removed_ids,
        protected_ids=protected_micro_ids,
    )
    if micro_fragment_repairs:
        wash3_report.setdefault("p0_guard_actions", []).extend(micro_fragment_repairs)
    all_by_id = {int(c["id"]): c for c in clauses}

    # 超长段二次聚焦瘦身（仅当三洗后仍残留 >9.5s 超长段时触发，最多 1 次聚焦 LLM 瘦身 + 确定性硬上限兜底）
    overlong_slim_report: dict[str, Any] | None = None
    preview_clips = merge_contiguous_clauses(
        final_ordered_ids, clauses, max_gap=contiguous_merge_gap, virtual_timeline=virtual_timeline,
    )
    residual_overlong = [
        item for item in find_overlong_clips(
            preview_clips,
            max_seconds=OVERLONG_HARD_CAP_SECONDS,
            max_clauses_at_soft_cap=999,
            soft_cap_seconds=OVERLONG_HARD_CAP_SECONDS,
        )
        if len(item["members"]) >= 2
    ]
    if residual_overlong:
        emit(
            on_stage, "order", "start",
            f"检测到 {len(residual_overlong)} 个超过 {OVERLONG_HARD_CAP_SECONDS:g}s 的超长段，触发聚焦段内削废瘦身",
        )
        used_after_w3 = set(final_ordered_ids)
        rem_for_slim = [
            c for c in pool_clauses
            if int(c["id"]) not in used_after_w3
            and not is_redundant_replenish_candidate(
                str(c.get("text") or ""), preview_clips, main_product=main_product,
            )
        ]
        cur_sec = sum(max(0.0, float(all_by_id[cid]["end"]) - float(all_by_id[cid]["start"])) for cid in final_ordered_ids)
        slim_prompt = build_overlong_slim_prompt(
            residual_overlong,
            all_by_id,
            rem_for_slim,
            main_product=main_product,
            current_total_seconds=cur_sec,
            target_seconds=target_seconds,
        )
        try:
            with response_check(
                lambda data: apply_overlong_slim_response(
                    data, final_sections, residual_overlong, pool_by_id, clauses,
                    main_product=main_product, max_gap=contiguous_merge_gap,
                )
            ):
                raw_slim = call_fn(model, slim_prompt, OVERLONG_SLIM_SCHEMA, ai_timeout)
            ai_calls += 1
            final_sections, final_ordered_ids, overlong_slim_report = apply_overlong_slim_response(
                raw_slim, final_sections, residual_overlong, pool_by_id, clauses,
                main_product=main_product, max_gap=contiguous_merge_gap,
            )
            final_sections, final_ordered_ids, slim_chrono = restore_local_chronology(final_sections, clauses)
            final_chrono_fixes.extend(slim_chrono)
            final_sections, final_ordered_ids, slim_tail = repair_truncated_run_tails(
                final_sections, clauses, max_gap=contiguous_merge_gap,
            )
            tail_repairs.extend(slim_tail)
        except Exception as exc:
            overlong_slim_report = {"fallback": True, "error": str(exc), "slimmed_clips": [], "dropped_ids": [], "added_ids": []}
            emit(on_stage, "order", "start", f"超长段聚焦瘦身 LLM 异常，将由确定性规则兜底压时长：{exc}")

    # 确定性单段硬上限兜底：确保终版 0 个 >9.5s 多子句超长唠嗑段
    final_sections, final_ordered_ids, hard_cap_actions = enforce_clip_duration_cap(
        final_sections, clauses,
        hard_max_seconds=OVERLONG_HARD_CAP_SECONDS,
        target_cap_seconds=8.5,
        max_gap=contiguous_merge_gap,
    )

    # 终审后二次微碎段收口（严禁拉回三洗/瘦身/硬上限已删句或非 Wash1 句）+ hook/cta 区块边界保护性归一化
    if isinstance(overlong_slim_report, dict):
        explicitly_removed_ids.update(int(x) for x in (overlong_slim_report.get("dropped_ids") or []))
        protected_micro_ids.update(int(x) for x in (overlong_slim_report.get("added_ids") or []))
    for act in hard_cap_actions:
        explicitly_removed_ids.update(int(x) for x in (act.get("removed_ids") or []))
    final_sections, final_ordered_ids, post_cap_micro = cleanup_isolated_micro_fragments(
        final_sections,
        clauses,
        target_seconds=target_seconds,
        max_gap=contiguous_merge_gap,
        pool_ids=wash1_pool_ids,
        removed_ids=explicitly_removed_ids,
        protected_ids=protected_micro_ids,
    )
    if post_cap_micro:
        micro_fragment_repairs.extend(post_cap_micro)
        wash3_report.setdefault("p0_guard_actions", []).extend(post_cap_micro)

    final_sections, final_ordered_ids, section_boundary_repairs = normalize_section_boundaries(
        final_sections, clauses, max_gap=contiguous_merge_gap,
    )

    hook_ids = list(final_sections[0]["ids"]) if final_sections else []
    hook_duration = round(
        sum(max(0.0, float(all_by_id[cid]["end"]) - float(all_by_id[cid]["start"])) for cid in hook_ids),
        3,
    )
    raw_selected_seconds = round(
        sum(max(0.0, float(all_by_id[cid]["end"]) - float(all_by_id[cid]["start"])) for cid in final_ordered_ids),
        3,
    )

    # 连续子句自然合并：源时间轴紧邻连续且间隔 <= 0.5s 的选中子句合为自然播放段
    selected_candidates = merge_contiguous_clauses(
        final_ordered_ids,
        clauses,
        max_gap=contiguous_merge_gap,
        virtual_timeline=virtual_timeline,
    )

    # 更新 timeline.json 上的子句 order 序号
    member_to_pos: dict[int, int] = {}
    for clip_idx, clip in enumerate(selected_candidates):
        for mid in clip.get("members") or [clip["id"]]:
            member_to_pos[int(mid)] = clip_idx
    for clause in clauses:
        clause["order"] = member_to_pos.get(int(clause["id"]))
    timeline_data = {
        "source": source_name,
        "duration": duration,
        "clauses": clauses,
        **({"wash1": resolved_wash1} if resolved_wash1 else {}),
        **(timeline_extra or {}),
    }
    dump_json(os.path.join(workdir, "timeline.json"), timeline_data)

    # S4 后置：口头词清理 + 气口快剪（含句内停顿 Jump Cut）
    cleanup = _clean_pro_cut_fillers(
        copy.deepcopy(selected_candidates), clauses, workdir,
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
        breath_report["total_seconds"] if breath_report is not None else cleanup["total_seconds"], 3,
    )

    # 原子写入同素材防撞车历史 shared/edit_history.json（按 job_id 幂等覆盖 + 当前 schema_version）
    history_entry = history.record_edit_history(
        shared_dir,
        job_id=current_job_id,
        angle=recorded_angle,
        hook_ids=hook_ids,
        ordered_ids=final_ordered_ids,
        hook_member_ids=hook_ids,
        ordered_member_ids=final_ordered_ids,
        schema_version=active_schema,
    )

    result = {
        "stage": "order",
        "pipeline_version": "pro_cut",
        "architecture": "3wash-funnel-v1",
        "main_product": main_product,
        "core_selling_points": core_selling_points,
        "angle": recorded_angle,
        "sections": final_sections,
        "ordered_ids": final_ordered_ids,
        "selected_candidates": selected_candidates,
        "hook_seconds": hook_duration,
        "raw_selected_seconds": raw_selected_seconds,
        "total_seconds": total_seconds,
        "clause_count": len(final_ordered_ids),
        "merged_clip_count": len(selected_candidates),
        "ai_calls": ai_calls,
        "plugins": plugins,
        "wash1": resolved_wash1,
        "wash2": wash2_result,
        "wash3": wash3_report,
        "wash3_precheck_hints": precheck_hints,
        "overlong_slim": overlong_slim_report,
        "hard_cap_actions": hard_cap_actions,
        "chronology_fixes": w2_chrono_fixes + final_chrono_fixes,
        "truncated_tail_repairs": tail_repairs,
        "micro_fragment_repairs": micro_fragment_repairs,
        "section_boundary_repairs": section_boundary_repairs,
        "order_compliance_blocked": order_compliance_blocked,
        "filler_cleanup": cleanup,
        "edit_history": {
            "entry": history_entry,
            "schema_version": active_schema,
            "previous_count": len(scoped_entries),
            **history_info,
            **clause_history_info,
        },
        "final_clips": final_clips,
        **({"breath_detection": breath_report} if breath_report is not None else {}),
    }
    dump_json(os.path.join(workdir, "order.json"), result)
    wash3_label = (
        "原样放行" if wash3_report["status"] == "approved"
        else ("P0门禁兜底" if wash3_report["status"] == "p0_guarded"
              else ("回退二洗" if wash3_report["status"] == "fallback" else f"精修 {len(wash3_report['issues'])} 处"))
    )
    emit(
        on_stage, "order", "done",
        f"爆款精剪三洗编排完成（主品：{main_product}，开头 {hook_duration:.1f}s，"
        f"{len(final_ordered_ids)} 句合并为 {len(selected_candidates)} 段 / {total_seconds:.1f}s，三洗：{wash3_label}）",
    )
    return result
