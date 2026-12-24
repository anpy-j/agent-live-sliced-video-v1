# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）二洗校验、三洗终审应用与连续子句自然合并。"""
from __future__ import annotations

import copy
from typing import Any

from ..pipeline.ai import ORDER_SECTION_ROLES
from ..pipeline.errors import AIReturnError
from .prompts import MAX_HOOK_SECONDS

DEFAULT_CONTIGUOUS_MERGE_GAP = 0.5


def _duration(item: dict[str, Any]) -> float:
    return max(0.0, float(item["end"]) - float(item["start"]))


def _normalize_sections(raw_sections: Any,
                        raw_ordered_ids: Any,
                        pool_by_id: dict[int, dict[str, Any]],
                        *,
                        fallback_section_map: dict[int, tuple[str, str]] | None = None
                        ) -> tuple[list[dict[str, Any]], list[int], list[Any]]:
    """严格校验 sections / ordered_ids，过滤所有非法/越界 ID 并全局去重保序。"""
    seen: set[int] = set()
    dropped_invalid: list[Any] = []
    sections: list[dict[str, Any]] = []

    if isinstance(raw_sections, list):
        for sec in raw_sections:
            if not isinstance(sec, dict):
                continue
            role = str(sec.get("role") or "").strip()
            if role not in ORDER_SECTION_ROLES:
                role = "selling_point"
            topic = str(sec.get("topic") or role).strip() or role
            raw_ids = sec.get("ids")
            if not isinstance(raw_ids, list):
                continue
            kept_ids: list[int] = []
            for cid in raw_ids:
                if not isinstance(cid, int) or isinstance(cid, bool) or cid not in pool_by_id:
                    dropped_invalid.append(cid)
                    continue
                if cid in seen:
                    continue
                seen.add(cid)
                kept_ids.append(cid)
            if kept_ids:
                sections.append({"role": role, "topic": topic, "ids": kept_ids})

    # 若 sections 为空但 ordered_ids 有效，按 ordered_ids 还原 sections
    if not sections and isinstance(raw_ordered_ids, list):
        kept_flat: list[int] = []
        for cid in raw_ordered_ids:
            if not isinstance(cid, int) or isinstance(cid, bool) or cid not in pool_by_id:
                dropped_invalid.append(cid)
                continue
            if cid in seen:
                continue
            seen.add(cid)
            kept_flat.append(cid)
        if kept_flat:
            if fallback_section_map:
                for cid in kept_flat:
                    role, topic = fallback_section_map.get(cid, ("selling_point", "增补卖点"))
                    if sections and sections[-1]["role"] == role and sections[-1]["topic"] == topic:
                        sections[-1]["ids"].append(cid)
                    else:
                        sections.append({"role": role, "topic": topic, "ids": [cid]})
            else:
                hook_ids: list[int] = [kept_flat[0]]
                acc = _duration(pool_by_id[kept_flat[0]])
                idx = 1
                if idx < len(kept_flat) and acc + _duration(pool_by_id[kept_flat[idx]]) <= MAX_HOOK_SECONDS + 1e-6:
                    hook_ids.append(kept_flat[idx])
                    idx += 1
                sections.append({"role": "hook", "topic": "王炸开头", "ids": hook_ids})
                if idx < len(kept_flat):
                    sections.append({"role": "selling_point", "topic": "核心卖点", "ids": kept_flat[idx:]})
    elif isinstance(raw_ordered_ids, list):
        # 仅记录 raw_ordered_ids 中出现的非法 ID 供审计
        for cid in raw_ordered_ids:
            if not isinstance(cid, int) or isinstance(cid, bool) or cid not in pool_by_id:
                if cid not in dropped_invalid:
                    dropped_invalid.append(cid)

    if not sections:
        return [], [], dropped_invalid

    # 确保第一个 section 为 hook，且 cta 若存在只出现在末尾
    if sections[0]["role"] != "hook":
        first_ids = sections[0]["ids"]
        if sum(_duration(pool_by_id[cid]) for cid in first_ids) <= MAX_HOOK_SECONDS + 2.0 or len(first_ids) <= 2:
            sections[0]["role"] = "hook"
        else:
            hook_ids = [first_ids[0]]
            rest_ids = first_ids[1:]
            sections[0]["ids"] = rest_ids
            sections.insert(0, {"role": "hook", "topic": "亮品开头", "ids": hook_ids})

    # 若中间混有额外 hook，规范为 selling_point；非末尾 cta 规范为 styling
    for idx in range(1, len(sections)):
        if sections[idx]["role"] == "hook":
            sections[idx]["role"] = "selling_point"
        if sections[idx]["role"] == "cta" and idx < len(sections) - 1:
            sections[idx]["role"] = "styling"

    ordered_ids = [cid for sec in sections for cid in sec["ids"]]
    return sections, ordered_ids, dropped_invalid


def validate_wash2_response(data: dict[str, Any],
                            pool_by_id: dict[int, dict[str, Any]],
                            *,
                            product_name: str | None = None,
                            default_main_product: str = "") -> dict[str, Any]:
    """严格校验二洗导演精剪重排返回，过滤非法 ID、去重并计算真实时长。"""
    if not isinstance(data, dict):
        raise AIReturnError("二洗返回不是 JSON 对象")

    sections, ordered_ids, dropped_invalid = _normalize_sections(
        data.get("sections"),
        data.get("ordered_ids"),
        pool_by_id,
    )
    if not ordered_ids:
        raise AIReturnError("二洗未返回任何合法的干货池子句 ID")

    raw_product = str(data.get("main_product") or "").strip()
    main_product = (
        str(product_name).strip()
        if (product_name and str(product_name).strip())
        else (raw_product or str(default_main_product or "").strip())
    )
    if not main_product:
        raise AIReturnError("二洗返回缺少 main_product")

    hook_ids = sections[0]["ids"]
    hook_seconds = round(sum(_duration(pool_by_id[cid]) for cid in hook_ids), 3)
    total_seconds = round(sum(_duration(pool_by_id[cid]) for cid in ordered_ids), 3)

    return {
        "main_product": main_product,
        "hook_reason": str(data.get("hook_reason") or "").strip(),
        "sections": sections,
        "ordered_ids": ordered_ids,
        "hook_ids": list(hook_ids),
        "hook_seconds": hook_seconds,
        "total_seconds": total_seconds,
        "dropped_invalid_ids": dropped_invalid,
    }


def apply_wash3_review(data: dict[str, Any],
                       wash2_result: dict[str, Any],
                       pool_by_id: dict[int, dict[str, Any]]
                       ) -> tuple[list[dict[str, Any]], list[int], dict[str, Any]]:
    """应用三洗观众终审结果：approved=True 原样放行；approved=False 校验并应用精准替换。"""
    if not isinstance(data, dict) or not isinstance(data.get("approved"), bool):
        raise AIReturnError("三洗终审返回缺少合法的 approved 布尔字段")

    approved = bool(data["approved"])
    verdict_summary = str(data.get("verdict_summary") or "").strip()
    raw_issues = data.get("issues") if isinstance(data.get("issues"), list) else []
    issues = [
        {
            "type": str(item.get("type") or ""),
            "affected_ids": [int(x) for x in (item.get("affected_ids") or [])
                             if isinstance(x, int) and not isinstance(x, bool)],
            "reason": str(item.get("reason") or "").strip(),
        }
        for item in raw_issues
        if isinstance(item, dict)
    ]

    before_ids = list(wash2_result["ordered_ids"])
    before_seconds = float(wash2_result["total_seconds"])

    if approved:
        return (
            copy.deepcopy(wash2_result["sections"]),
            before_ids,
            {
                "status": "approved",
                "approved": True,
                "changed": False,
                "fallback": False,
                "verdict_summary": verdict_summary or "无明确硬伤，原样放行二洗成片",
                "issues": issues,
                "added_ids": [],
                "removed_ids": [],
                "dropped_invalid_ids": [],
                "before_count": len(before_ids),
                "after_count": len(before_ids),
                "before_seconds": round(before_seconds, 3),
                "after_seconds": round(before_seconds, 3),
            },
        )

    fallback_map: dict[int, tuple[str, str]] = {}
    for sec in wash2_result["sections"]:
        for cid in sec["ids"]:
            fallback_map[int(cid)] = (sec["role"], str(sec.get("topic") or sec["role"]))

    revised_sections, revised_ids, dropped_invalid = _normalize_sections(
        data.get("revised_sections"),
        data.get("revised_ordered_ids"),
        pool_by_id,
        fallback_section_map=fallback_map,
    )

    if not revised_ids:
        # 三洗给出 approved=False 但未给出合法修订序列：优雅回退二洗，不破坏成片
        return (
            copy.deepcopy(wash2_result["sections"]),
            before_ids,
            {
                "status": "fallback",
                "approved": True,
                "changed": False,
                "fallback": True,
                "verdict_summary": (verdict_summary + "（三洗修订序列为空，已安全回退二洗成片）").strip(),
                "issues": issues,
                "added_ids": [],
                "removed_ids": [],
                "dropped_invalid_ids": dropped_invalid,
                "before_count": len(before_ids),
                "after_count": len(before_ids),
                "before_seconds": round(before_seconds, 3),
                "after_seconds": round(before_seconds, 3),
            },
        )

    after_seconds = round(sum(_duration(pool_by_id[cid]) for cid in revised_ids), 3)
    before_set = set(before_ids)
    after_set = set(revised_ids)
    added_ids = [cid for cid in revised_ids if cid not in before_set]
    removed_ids = [cid for cid in before_ids if cid not in after_set]
    changed = revised_ids != before_ids

    return (
        revised_sections,
        revised_ids,
        {
            "status": "revised" if changed else "approved",
            "approved": not changed,
            "changed": changed,
            "fallback": False,
            "verdict_summary": verdict_summary or f"三洗精准修正 {len(issues)} 处硬伤",
            "issues": issues,
            "added_ids": added_ids,
            "removed_ids": removed_ids,
            "dropped_invalid_ids": dropped_invalid,
            "before_count": len(before_ids),
            "after_count": len(revised_ids),
            "before_seconds": round(before_seconds, 3),
            "after_seconds": after_seconds,
        },
    )


def _virtual_range_contiguous(virtual_timeline: Any, start: float, end: float) -> bool:
    """确认虚拟时间线上 [start, end] 区间连续可完整映射，避免合并跨空档片段导致渲染报错。"""
    if virtual_timeline is None:
        return True
    try:
        slices = virtual_timeline.map_timeline_range(start, end)
    except Exception:
        return False
    if not slices:
        return False
    cursor = float(start)
    for piece in slices:
        if abs(float(piece["timeline_start"]) - cursor) > 0.002:
            return False
        cursor = float(piece["timeline_end"])
    return abs(cursor - float(end)) <= 0.002


def merge_contiguous_clauses(ordered_ids: list[int],
                             all_clauses: list[dict[str, Any]],
                             *,
                             max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP,
                             virtual_timeline: Any | None = None
                             ) -> list[dict[str, Any]]:
    """连续子句自然合并：将源时间轴紧邻连续（原序紧邻递增、中间无未选/违禁句、间隔 ≤ max_gap）的相邻选中子句合并为一个自然播放段。

    - 绝不跨越 S2 违禁词剔除句或未入选子句，避免漏放违禁词或夹带废话；
    - 生成的每个播放段兼容 filler_rules、breath、restore_order_clips 与 merge/segments 渲染。
    """
    if not ordered_ids:
        return []

    sorted_all = sorted(
        all_clauses,
        key=lambda c: (float(c["start"]), float(c["end"]), int(c["id"])),
    )
    by_id: dict[int, dict[str, Any]] = {}
    rank_by_id: dict[int, int] = {}
    for idx, clause in enumerate(sorted_all):
        cid = int(clause["id"])
        by_id[cid] = clause
        rank_by_id[cid] = idx

    groups: list[list[dict[str, Any]]] = []
    for raw_cid in ordered_ids:
        cid = int(raw_cid)
        clause = by_id.get(cid)
        if clause is None:
            continue
        if not groups:
            groups.append([clause])
            continue

        prev_group = groups[-1]
        prev_clause = prev_group[-1]
        prev_cid = int(prev_clause["id"])
        prev_rank = rank_by_id[prev_cid]
        curr_rank = rank_by_id[cid]
        gap = float(clause["start"]) - float(prev_clause["end"])

        # 必须满足：
        # 1) 在源子句时间轴上紧邻递增（curr_rank == prev_rank + 1，绝不跨越任何 S2 剔除句或未选句）
        # 2) 时间间隔在 [-1e-6, max_gap] 之间
        # 3) 若存在虚拟时间线，合并后的区间必须可连续完整映射
        can_merge = (
            curr_rank == prev_rank + 1
            and (-1e-6 <= gap <= max_gap + 1e-9)
            and _virtual_range_contiguous(
                virtual_timeline,
                float(prev_group[0]["start"]),
                float(clause["end"]),
            )
        )
        if can_merge:
            prev_group.append(clause)
        else:
            groups.append([clause])

    merged: list[dict[str, Any]] = []
    for group in groups:
        first = group[0]
        last = group[-1]
        merged.append({
            "id": int(first["id"]),
            "start": round(float(first["start"]), 3),
            "end": round(float(last["end"]), 3),
            "text": "".join(str(c.get("text") or "").strip() for c in group),
            "usable": True,
            "members": [int(c["id"]) for c in group],
        })
    return merged
