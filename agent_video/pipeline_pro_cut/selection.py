# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）二洗校验、三洗终审应用、半截残句修补与连续子句自然合并（<=1.0s）。"""
from __future__ import annotations

import copy
import re
from typing import Any

from ..engine.scripts.textnorm import incomplete_ending
from ..pipeline.ai import ORDER_SECTION_ROLES
from ..pipeline.errors import AIReturnError
from .compliance import check_pro_cut_compliance
from .prompts import MAX_HOOK_SECONDS

DEFAULT_CONTIGUOUS_MERGE_GAP = 1.0
WASH1_REJECT_REASON = "一洗剔除（非核心卖点/答疑/场控/水话）"

_TRAILING_DANGLING_TAIL_RE = re.compile(
    r"(?:产自于|来自于|来自|属于|包括|比如|譬如|比如像|就是说|特别是|尤其是|尤其是像|"
    r"高奢给不了你的原材料|给不了你的原材料|你像这个|像这种的话)$"
)
_UNFINISHED_RHETORICAL_RE = re.compile(
    r"^所以(?:你说|你看|你想)[\u4e00-\u9fff]{3,16}(?:的[\u4e00-\u9fff]{1,6})$"
)
_PUNCT_STRIP_RE = re.compile(r"[\s。！？!?…，,；;：:、\"'“”‘’（）()]+")


def _duration(item: dict[str, Any]) -> float:
    return max(0.0, float(item["end"]) - float(item["start"]))


def has_truncated_ending(text: str) -> str | None:
    """判断自然段末尾是否存在明显半截残句截断；无截断返回 None，有则返回截断特征。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    ending = incomplete_ending(raw)
    if ending is not None:
        return f"悬空连词/助词「{ending}」"
    cleaned = _PUNCT_STRIP_RE.sub("", raw)
    m = _TRAILING_DANGLING_TAIL_RE.search(cleaned)
    if m:
        return f"未说完短语「{m.group(0)}」"
    if _UNFINISHED_RHETORICAL_RE.match(cleaned):
        return f"未说完反问/从句「{cleaned[-10:]}」"
    return None


def _is_s2_usable_and_compliant(clause: dict[str, Any]) -> bool:
    """判断某条子句是否来自 S2 合法可用池（包括一洗未选但 S2 合法的邻句）且通过合规二次过滤。"""
    if check_pro_cut_compliance(str(clause.get("text") or "")) is not None:
        return False
    if clause.get("usable"):
        return True
    return str(clause.get("reason") or "").strip() == WASH1_REJECT_REASON


def find_boundary_completions(ordered_ids: list[int],
                              all_clauses: list[dict[str, Any]],
                              *,
                              max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP
                              ) -> list[dict[str, Any]]:
    """为二洗各非连续段末尾找出紧邻的合规 S2 下句，供三洗在发现半截残句时直接补全。"""
    if not ordered_ids or not all_clauses:
        return []
    sorted_all = sorted(
        all_clauses,
        key=lambda c: (float(c["start"]), float(c["end"]), int(c["id"])),
    )
    rank_by_id = {int(c["id"]): idx for idx, c in enumerate(sorted_all)}
    selected_set = {int(cid) for cid in ordered_ids}

    completions: list[dict[str, Any]] = []
    seen_next_ids: set[int] = set()
    for pos, raw_cid in enumerate(ordered_ids):
        cid = int(raw_cid)
        rank = rank_by_id.get(cid)
        if rank is None or rank + 1 >= len(sorted_all):
            continue
        # 若下一句已被紧接着选入，则无需补全
        next_clause = sorted_all[rank + 1]
        next_cid = int(next_clause["id"])
        if pos + 1 < len(ordered_ids) and int(ordered_ids[pos + 1]) == next_cid:
            continue
        if next_cid in selected_set or next_cid in seen_next_ids:
            continue
        curr_clause = sorted_all[rank]
        gap = float(next_clause["start"]) - float(curr_clause["end"])
        if not (-1e-6 <= gap <= max_gap + 1e-9):
            continue
        if not _is_s2_usable_and_compliant(next_clause):
            continue
        seen_next_ids.add(next_cid)
        completions.append({"after_id": cid, "clause": next_clause})
    return completions


def _normalize_sections(raw_sections: Any,
                        raw_ordered_ids: Any,
                        pool_by_id: dict[int, dict[str, Any]],
                        *,
                        fallback_section_map: dict[int, tuple[str, str]] | None = None
                        ) -> tuple[list[dict[str, Any]], list[int], list[Any], list[int]]:
    """严格校验 sections / ordered_ids，过滤所有非法/越界 ID 与合规违规 ID，并全局去重保序。"""
    seen: set[int] = set()
    dropped_invalid: list[Any] = []
    dropped_compliance: list[int] = []
    sections: list[dict[str, Any]] = []

    def _accept(cid: Any) -> bool:
        if not isinstance(cid, int) or isinstance(cid, bool) or cid not in pool_by_id:
            dropped_invalid.append(cid)
            return False
        if cid in seen:
            return False
        if check_pro_cut_compliance(str(pool_by_id[cid].get("text") or "")) is not None:
            dropped_compliance.append(cid)
            return False
        seen.add(cid)
        return True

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
            kept_ids = [cid for cid in raw_ids if _accept(cid)]
            if kept_ids:
                sections.append({"role": role, "topic": topic, "ids": kept_ids})

    if not sections and isinstance(raw_ordered_ids, list):
        kept_flat = [cid for cid in raw_ordered_ids if _accept(cid)]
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
        for cid in raw_ordered_ids:
            if not isinstance(cid, int) or isinstance(cid, bool) or cid not in pool_by_id:
                if cid not in dropped_invalid:
                    dropped_invalid.append(cid)

    if not sections:
        return [], [], dropped_invalid, dropped_compliance

    if sections[0]["role"] != "hook":
        first_ids = sections[0]["ids"]
        if sum(_duration(pool_by_id[cid]) for cid in first_ids) <= MAX_HOOK_SECONDS + 2.0 or len(first_ids) <= 2:
            sections[0]["role"] = "hook"
        else:
            sections[0]["ids"] = first_ids[1:]
            sections.insert(0, {"role": "hook", "topic": "亮品开头", "ids": [first_ids[0]]})

    for idx in range(1, len(sections)):
        if sections[idx]["role"] == "hook":
            sections[idx]["role"] = "selling_point"
        if sections[idx]["role"] == "cta" and idx < len(sections) - 1:
            sections[idx]["role"] = "styling"

    ordered_ids = [cid for sec in sections for cid in sec["ids"]]
    return sections, ordered_ids, dropped_invalid, dropped_compliance


def validate_wash2_response(data: dict[str, Any],
                            pool_by_id: dict[int, dict[str, Any]],
                            *,
                            product_name: str | None = None,
                            default_main_product: str = "") -> dict[str, Any]:
    """严格校验二洗导演精剪重排返回，过滤非法/不合规 ID、去重并计算真实时长。"""
    if not isinstance(data, dict):
        raise AIReturnError("二洗返回不是 JSON 对象")

    sections, ordered_ids, dropped_invalid, dropped_compliance = _normalize_sections(
        data.get("sections"),
        data.get("ordered_ids"),
        pool_by_id,
    )
    if not ordered_ids:
        raise AIReturnError("二洗未返回任何合法且合规的干货池子句 ID")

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
        "dropped_compliance_ids": dropped_compliance,
    }


def apply_wash3_review(data: dict[str, Any],
                       wash2_result: dict[str, Any],
                       legal_by_id: dict[int, dict[str, Any]],
                       *,
                       target_seconds: tuple[float, float] = (80.0, 100.0)
                       ) -> tuple[list[dict[str, Any]], list[int], dict[str, Any]]:
    """应用三洗观众终审结果：approved=True 原样放行；approved=False 校验并应用精准替换/补全。"""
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
                "dropped_compliance_ids": [],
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

    revised_sections, revised_ids, dropped_invalid, dropped_compliance = _normalize_sections(
        data.get("revised_sections"),
        data.get("revised_ordered_ids"),
        legal_by_id,
        fallback_section_map=fallback_map,
    )

    if not revised_ids:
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
                "dropped_compliance_ids": dropped_compliance,
                "before_count": len(before_ids),
                "after_count": len(before_ids),
                "before_seconds": round(before_seconds, 3),
                "after_seconds": round(before_seconds, 3),
            },
        )

    after_seconds = round(sum(_duration(legal_by_id[cid]) for cid in revised_ids), 3)
    target_min = float(target_seconds[0])
    # 保护门禁：若三洗修订出现大量非法 ID（如误把行号当 ID）或导致健康成片异常大幅缩水（跌破 65% 且远低于下限），安全回退二洗
    excessive_invalid = len(dropped_invalid) >= max(4, len(revised_ids) // 3)
    abnormal_shrink = (
        before_seconds >= target_min * 0.85
        and after_seconds < before_seconds * 0.65
        and after_seconds < target_min - 10.0
    )
    if excessive_invalid or abnormal_shrink:
        reason_tag = "含大量非法ID" if excessive_invalid else f"异常缩水({before_seconds:.1f}s→{after_seconds:.1f}s)"
        return (
            copy.deepcopy(wash2_result["sections"]),
            before_ids,
            {
                "status": "fallback",
                "approved": True,
                "changed": False,
                "fallback": True,
                "verdict_summary": f"三洗修订{reason_tag}，已安全回退保留二洗完整成片",
                "issues": issues,
                "added_ids": [],
                "removed_ids": [],
                "dropped_invalid_ids": dropped_invalid,
                "dropped_compliance_ids": dropped_compliance,
                "before_count": len(before_ids),
                "after_count": len(before_ids),
                "before_seconds": round(before_seconds, 3),
                "after_seconds": round(before_seconds, 3),
            },
        )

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
            "dropped_compliance_ids": dropped_compliance,
            "before_count": len(before_ids),
            "after_count": len(revised_ids),
            "before_seconds": round(before_seconds, 3),
            "after_seconds": after_seconds,
        },
    )


def repair_truncated_run_tails(sections: list[dict[str, Any]],
                               all_clauses: list[dict[str, Any]],
                               *,
                               max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP
                               ) -> tuple[list[dict[str, Any]], list[int], list[dict[str, Any]]]:
    """确定性半截残句兜底：检查每个非连续段末句是否明显截断。

    - 若紧邻下一句在 S2 合法池且合规（间隔 <= max_gap 且未被使用），自动补入下一句把话说完；
    - 否则若该截断句并非整片唯一子句，果断删掉该残句避免听感戛然而止。
    """
    if not sections or not all_clauses:
        return copy.deepcopy(sections), [cid for s in sections for cid in s["ids"]], []

    sorted_all = sorted(
        all_clauses,
        key=lambda c: (float(c["start"]), float(c["end"]), int(c["id"])),
    )
    by_id = {int(c["id"]): c for c in sorted_all}
    rank_by_id = {int(c["id"]): idx for idx, c in enumerate(sorted_all)}

    working = copy.deepcopy(sections)
    actions: list[dict[str, Any]] = []

    def _flat_ids(secs: list[dict[str, Any]]) -> list[int]:
        return [int(cid) for s in secs for cid in s["ids"]]

    def _is_followed_contiguously(cid: int, next_selected_cid: int | None) -> bool:
        if next_selected_cid is None:
            return False
        r1 = rank_by_id.get(cid)
        r2 = rank_by_id.get(next_selected_cid)
        if r1 is None or r2 != r1 + 1:
            return False
        gap = float(sorted_all[r2]["start"]) - float(sorted_all[r1]["end"])
        return -1e-6 <= gap <= max_gap + 1e-9

    # 最多跑 2 轮（防止补入或删尾后新暴露一个截断句）
    for _ in range(2):
        flat = _flat_ids(working)
        used = set(flat)
        changed = False
        flat_cursor = 0
        new_sections: list[dict[str, Any]] = []
        for sec in working:
            ids = list(sec["ids"])
            sec_len = len(ids)
            next_after_sec = flat[flat_cursor + sec_len] if (flat_cursor + sec_len) < len(flat) else None
            flat_cursor += sec_len

            new_ids: list[int] = []
            for idx_in_sec, cid in enumerate(ids):
                next_cid = ids[idx_in_sec + 1] if (idx_in_sec + 1) < len(ids) else next_after_sec
                if _is_followed_contiguously(cid, next_cid):
                    new_ids.append(cid)
                    continue
                clause = by_id.get(cid)
                if clause is None:
                    continue
                trunc_reason = has_truncated_ending(str(clause.get("text") or ""))
                if trunc_reason is None:
                    new_ids.append(cid)
                    continue

                # 尝试向后补全 1 句紧邻合规 S2 下句
                rank = rank_by_id.get(cid)
                completed = False
                if rank is not None and rank + 1 < len(sorted_all):
                    nxt = sorted_all[rank + 1]
                    nxt_id = int(nxt["id"])
                    gap = float(nxt["start"]) - float(clause["end"])
                    if (nxt_id not in used
                            and (-1e-6 <= gap <= max_gap + 1e-9)
                            and _is_s2_usable_and_compliant(nxt)):
                        new_ids.append(cid)
                        new_ids.append(nxt_id)
                        used.add(nxt_id)
                        actions.append({
                            "action": "completed",
                            "id": cid,
                            "added_id": nxt_id,
                            "reason": trunc_reason,
                        })
                        completed = True
                        changed = True
                if not completed:
                    # 无法合规补全：只要不会把整片清空，且不把 hook 清空（或后面有其他句可接替），删除残句
                    if len(flat) > 1 and not (sec["role"] == "hook" and len(ids) == 1):
                        actions.append({
                            "action": "dropped",
                            "id": cid,
                            "reason": trunc_reason,
                        })
                        changed = True
                    else:
                        new_ids.append(cid)
            if new_ids:
                new_sections.append({**sec, "ids": new_ids})
        working = new_sections
        if not changed:
            break

    return working, _flat_ids(working), actions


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
    """连续子句自然合并：将源时间轴紧邻连续（原序紧邻递增、中间无未选/违禁句、间隔 ≤ max_gap，默认 1.0s）的相邻选中子句合并为一个自然播放段。

    - 绝不跨越 S2 违禁词剔除句、合规二次拦截句或未入选子句；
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
