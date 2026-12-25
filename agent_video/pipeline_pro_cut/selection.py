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


# ------------------------------------------------------ 品类词提取、局部顺排与三洗客观预检

_CATEGORY_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("大衣", "风衣", "外套", "呢大衣", "双面尼"),
    ("半身裙", "连衣裙", "长裙", "短裙", "半裙", "裙子", "裙"),
    ("马甲", "背心", "坎肩", "马夹", "满假", "骂甲"),
    ("阔腿裤", "直筒裤", "西装裤", "牛仔裤", "休闲裤", "裤子", "长裤", "短裤", "裤"),
    ("羽绒服", "羽绒", "棉服", "棉衣"),
    ("西装", "西服", "小西装"),
    ("毛衣", "针织衫", "针织", "羊绒衫", "打底衫", "开衫", "卫衣"),
    ("衬衫", "衬衣", "白衬衫", "上衣", "T恤", "小衫"),
    ("套装", "两件套", "三件套"),
    ("皮衣", "皮草", "皮毛一体"),
    ("旗袍", "唐装"),
)

_STUMBLE_SELF_CORRECT_RE = re.compile(r"不是[\u4e00-\u9fff]{1,4}不是[\u4e00-\u9fff]{1,4}是[\u4e00-\u9fff]{1,4}")
_QA_CHATTER_RE = re.compile(r"(?:一样的呀对呀|对呀它|怎么穿上去的.{0,8}对|对呀姐妹们)")
_CARE_INSTRUCTION_RE = re.compile(r"(?:专用洗液|不[机激]洗|不能机洗|手洗|干洗|冷水洗|洗涤方式|怎么洗|护理方式)")
_DANGLING_LEAD_RE = re.compile(r"^(?:是同一种|这个位置|这一块|这里整个位置|那种粘毛|其实这个|它整个就是)")
_BLOATED_OR_LIVE_FILLER_RE = re.compile(
    r"(?:"
    r"来.{0,4}给我一下|拿给我一下|披在肩膀上|帮我拿一下|"
    r"漂不漂亮|咱单从.{0,6}的角度来说|肯定是不多的|这一辈子.{0,8}只有|能明白吗|懂我的意思吗|"
    r"(?:搭|配)[\u4e00-\u9fffA-Za-z]{1,4}(?:搭|配)[\u4e00-\u9fffA-Za-z]{1,4}(?:搭|配)[\u4e00-\u9fffA-Za-z]{1,4}(?:搭|配)|"
    r"([\u4e00-\u9fff0-9]{3,7})\1"
    r")"
)

OVERLONG_PRECHECK_SECONDS = 9.5
OVERLONG_SOFT_CLAUSE_COUNT = 5
OVERLONG_SOFT_SECONDS = 8.5
OVERLONG_HARD_CAP_SECONDS = 10.0


def find_overlong_clips(merged_clips: list[dict[str, Any]],
                        *,
                        max_seconds: float = OVERLONG_PRECHECK_SECONDS,
                        max_clauses_at_soft_cap: int = OVERLONG_SOFT_CLAUSE_COUNT,
                        soft_cap_seconds: float = OVERLONG_SOFT_SECONDS) -> list[dict[str, Any]]:
    """找出合并后超过短平快时长红线的超长段。"""
    result: list[dict[str, Any]] = []
    for idx, clip in enumerate(merged_clips, start=1):
        dur = round(_duration(clip), 2)
        members = [int(m) for m in (clip.get("members") or [clip["id"]])]
        if dur > max_seconds + 1e-6 or (len(members) >= max_clauses_at_soft_cap and dur > soft_cap_seconds + 1e-6):
            result.append({
                "clip_index": idx,
                "clip_id": int(clip["id"]),
                "duration": dur,
                "members": members,
                "text": str(clip.get("text") or ""),
            })
    return result


def is_bloated_or_live_filler(text: str) -> str | None:
    """检测单句是否属于直播间喊助理调度、绕弯科普废话、自我复述或 4+ 报菜名。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    m = _BLOATED_OR_LIVE_FILLER_RE.search(raw)
    if m:
        snippet = m.group(0)[:14]
        return f"段内废话/调度/复述「{snippet}」"
    return None


def extract_category_keywords(main_product: str) -> list[str]:
    """从主商品名提取通用女装品类词族，用于检测前 5 秒是否明确亮出品类。"""
    product = str(main_product or "").strip()
    if not product:
        return []
    matched: list[str] = []
    seen: set[str] = set()
    for family in _CATEGORY_FAMILIES:
        if any(term in product for term in family):
            for term in family:
                if term not in seen:
                    seen.add(term)
                    matched.append(term)
    if matched:
        return matched
    # 兜底：取商品名末尾 2 个汉字作为品类词
    cjk = re.findall(r"[\u4e00-\u9fff]+", product)
    if cjk:
        tail = cjk[-1]
        if len(tail) >= 2:
            return [tail[-2:]]
        return [tail]
    return []


def opening_mentions_category(ordered_ids: list[int],
                              by_id: dict[int, dict[str, Any]],
                              main_product: str,
                              *,
                              hook_ids: list[int] | None = None,
                              window_seconds: float = 5.5
                              ) -> tuple[bool, list[str], str]:
    """检查前 5 秒（或 Hook 句）是否明确包含商品品类词。"""
    keywords = extract_category_keywords(main_product)
    if not keywords or not ordered_ids:
        return True, keywords, ""

    opening_ids: list[int] = []
    seen: set[int] = set()
    for cid in (hook_ids or []):
        if cid in by_id and cid not in seen:
            seen.add(cid)
            opening_ids.append(cid)
    acc = sum(_duration(by_id[cid]) for cid in opening_ids)
    for cid in ordered_ids:
        if cid in seen or cid not in by_id:
            continue
        if opening_ids and acc >= window_seconds:
            break
        seen.add(cid)
        opening_ids.append(cid)
        acc += _duration(by_id[cid])
        if len(opening_ids) >= 2 and acc >= 3.5:
            break

    opening_text = "".join(str(by_id[cid].get("text") or "").strip() for cid in opening_ids)
    hit = any(kw in opening_text for kw in keywords)
    return hit, keywords, opening_text


def restore_local_chronology(sections: list[dict[str, Any]],
                             all_clauses: list[dict[str, Any]],
                             *,
                             max_time_span: float = 25.0,
                             max_index_gap: int = 2
                             ) -> tuple[list[dict[str, Any]], list[int], list[dict[str, Any]]]:
    """确定性局部顺排：修正同一讲解块（源时间差 <= 25s、间距 <= max_index_gap）被 AI 倒序乱拆的片段。

    - 不破坏跨大段的方案 B 带货主线重排（源时间相距 > 25s 保持 AI 编排顺序）；
    - 先做 section 内局部顺排（含 hook，修复如 [553, 552] -> [552, 553]），再做正文跨相邻 section 局部顺排
      （修复如 [404, 405] -> [25] -> [403] -> [403, 404, 405] -> [25]）。
    """
    if not sections or not all_clauses:
        return copy.deepcopy(sections), [cid for s in sections for cid in s["ids"]], []

    by_id = {int(c["id"]): c for c in all_clauses}
    working = copy.deepcopy(sections)
    fixes: list[dict[str, Any]] = []

    def _start(cid: int) -> float:
        return float(by_id[cid]["start"])

    # 1) Section 内部局部顺排（支持 hook 与各卖点 section）
    for sec in working:
        ids = [int(cid) for cid in sec["ids"] if int(cid) in by_id]
        for _ in range(len(ids)):
            moved = False
            for j in range(1, len(ids)):
                cj = ids[j]
                sj = _start(cj)
                target_i: int | None = None
                low_i = max(0, j - (max_index_gap + 1))
                for i in range(low_i, j):
                    si = _start(ids[i])
                    if 0.0 < (si - sj) <= max_time_span + 1e-6:
                        target_i = i
                        break
                if target_i is not None:
                    before_id = ids[target_i]
                    ids.pop(j)
                    ids.insert(target_i, cj)
                    fixes.append({
                        "scope": "intra_section",
                        "role": sec["role"],
                        "moved_id": cj,
                        "before_id": before_id,
                    })
                    moved = True
                    break
            if not moved:
                break
        sec["ids"] = ids

    # 2) 正文跨相邻 section 局部顺排（不跨入 hook section[0]，保持 Hook 独立性）
    if len(working) > 1:
        # 将正文 section 拆为按源时间连续递增的局部块，便于跨 1-2 个间隔块把倒序句拉回前位
        blocks: list[dict[str, Any]] = []
        for sec_idx in range(1, len(working)):
            sec = working[sec_idx]
            for cid in sec["ids"]:
                if (blocks
                        and blocks[-1]["sec_idx"] == sec_idx
                        and -1e-6 <= (_start(cid) - float(by_id[blocks[-1]["ids"][-1]]["end"])) <= 3.0):
                    blocks[-1]["ids"].append(cid)
                else:
                    blocks.append({"sec_idx": sec_idx, "ids": [cid]})

        for _ in range(len(blocks)):
            moved = False
            for j in range(1, len(blocks)):
                bj = blocks[j]
                sj = _start(bj["ids"][0])
                target_i: int | None = None
                low_i = max(0, j - (max_index_gap + 1))
                for i in range(low_i, j):
                    bi = blocks[i]
                    si = _start(bi["ids"][0])
                    if 0.0 < (si - sj) <= max_time_span + 1e-6:
                        target_i = i
                        break
                if target_i is not None:
                    bi = blocks[target_i]
                    bj_moved = blocks.pop(j)
                    bj_moved["sec_idx"] = bi["sec_idx"]
                    blocks.insert(target_i, bj_moved)
                    fixes.append({
                        "scope": "cross_section",
                        "moved_ids": list(bj_moved["ids"]),
                        "before_id": bi["ids"][0],
                    })
                    moved = True
                    break
            if not moved:
                break

        # 按重排后的 blocks 重建正文 sections（保留各 section 原始 role/topic，清空变空的 section）
        rebuilt_body: list[dict[str, Any]] = []
        for blk in blocks:
            meta = working[blk["sec_idx"]]
            if (rebuilt_body
                    and rebuilt_body[-1]["_orig_idx"] == blk["sec_idx"]):
                rebuilt_body[-1]["ids"].extend(blk["ids"])
            else:
                rebuilt_body.append({
                    "_orig_idx": blk["sec_idx"],
                    "role": meta["role"],
                    "topic": meta.get("topic") or meta["role"],
                    "ids": list(blk["ids"]),
                })
        working = [working[0]] + [
            {"role": s["role"], "topic": s["topic"], "ids": s["ids"]}
            for s in rebuilt_body
            if s["ids"]
        ]

    ordered = [cid for sec in working for cid in sec["ids"]]
    return working, ordered, fixes


_CONTENT_STOP_CHARS = frozenset(
    "的了啊呀呢吧嘛就是这个那个我们你们大家姐妹宝贝宝宝衣服件条非常特别真的其实因为所以然后如果可以这种那种一个一下这里那里它她他我你都也就会还有跟和很太更最"
)

# 通用技术/量化参数特征提取（绝不写死任何具体商品名）
_UNIT_SPEC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("细度参数对比", re.compile(r"(?:\d+(?:\.\d+)?\s*(?:微米|毂米|维米)|细度|直径|\d+\s*米(?:左右|区间|到\d+米))")),
    ("成分配比", re.compile(r"(?:配比|成分|\d+\s*(?:跟|和|\/)\s*\d+)")),
    ("年产稀缺度", re.compile(r"(?:年产量|产量|1\s*%?\s*到\s*5\s*%|1\s*到\s*5\s*头)")),
    ("片数切缝剪裁", re.compile(r"(?:切缝|\d+\s*张?片)")),
    ("织法重纬工艺", re.compile(r"(?:[三四]重[纬位]|高支高密|重[锦景紧])")),
    ("刺绣钉珠工序", re.compile(r"(?:珠管绣|钻绣|双工序|两个工序)")),
    ("保暖温标", re.compile(r"(?:零下\s*\d+|保暖)")),
    ("抗起球实测", re.compile(r"(?:起球|不起球)")),
    ("不粘毛顺滑", re.compile(r"(?:不[黏粘]毛|打滑梯)")),
)
_GENERIC_NUM_UNIT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(微米|毂米|维米|厘米|公分|片|工序|重[纬位]|年|度)")


def _char_bigrams(text: str) -> set[str]:
    cleaned = _PUNCT_STRIP_RE.sub("", str(text or ""))
    if len(cleaned) < 2:
        return set()
    return {cleaned[i:i + 2] for i in range(len(cleaned) - 1)}


def _content_bigrams(text: str) -> set[str]:
    cleaned = "".join(ch for ch in _PUNCT_STRIP_RE.sub("", str(text or "")) if ch not in _CONTENT_STOP_CHARS)
    if len(cleaned) < 2:
        return set()
    return {cleaned[i:i + 2] for i in range(len(cleaned) - 1)}


def _extract_spec_topics(text: str) -> set[str]:
    raw = str(text or "")
    topics: set[str] = set()
    for label, pat in _UNIT_SPEC_PATTERNS:
        if pat.search(raw):
            topics.add(label)
    for num, unit in _GENERIC_NUM_UNIT_RE.findall(raw):
        norm_unit = "微米" if unit in {"微米", "毂米", "维米"} else ("重纬" if unit.startswith("重") else ("厘米" if unit == "公分" else unit))
        topics.add(f"{num}{norm_unit}")
    return topics


def detect_cross_segment_repetitions(merged_clips: list[dict[str, Any]],
                                     *,
                                     min_cluster_clips: int = 3,
                                     max_topic_seconds: float = 28.0) -> list[dict[str, Any]]:
    """通用全片跨段同卖点复读检测（支持非相邻段落聚类，不写死任何商品名）。

    触发条件（满足任一即告警）：
    1) 全片 >= min_cluster_clips (默认 3) 个合并段落落入同一细分卖点聚类；
    2) 同一细分卖点聚类跨段累计总时长 > max_topic_seconds (默认 28.0s)；
    3) 相邻两段词面 2-gram Jaccard >= 0.35（相邻复读）。
    """
    n = len(merged_clips)
    if n < 2:
        return []

    raw_bgs = [_char_bigrams(c.get("text") or "") for c in merged_clips]
    content_bgs = [_content_bigrams(c.get("text") or "") for c in merged_clips]
    spec_sets = [_extract_spec_topics(c.get("text") or "") for c in merged_clips]

    # 构建相似边（支持全片任意两段非相邻连边）
    adj: list[set[int]] = [set() for _ in range(n)]
    pair_labels: dict[tuple[int, int], set[str]] = {}
    adjacent_pairs: list[tuple[int, int]] = []

    for i in range(n):
        for j in range(i + 1, n):
            shared_specs = spec_sets[i].intersection(spec_sets[j])
            c_inter = len(content_bgs[i].intersection(content_bgs[j]))
            c_union = len(content_bgs[i].union(content_bgs[j]))
            c_jaccard = c_inter / max(1, c_union)
            c_overlap = c_inter / max(1, min(len(content_bgs[i]), len(content_bgs[j]))) if (content_bgs[i] and content_bgs[j]) else 0.0

            r_inter = len(raw_bgs[i].intersection(raw_bgs[j]))
            r_union = len(raw_bgs[i].union(raw_bgs[j]))
            r_jaccard = r_inter / max(1, r_union)

            # 判定是否属于同一细分卖点：
            # - 共享明确技术/参数维度（如“细度参数对比”）且具备语义关联，或共享 >=2 个量化规格特征
            # - 或去停用词后 2-gram 高度重合（Jaccard >= 0.25 或 overlap >= 0.45 且共享 >= 4 个词元）
            named_specs = {s for s in shared_specs if not s[0].isdigit()}
            same_subtopic = (
                bool(named_specs and (c_inter >= 2 or len(shared_specs) >= 2))
                or len(shared_specs) >= 2
                or c_jaccard >= 0.25
                or (c_overlap >= 0.45 and c_inter >= 4)
            )
            if same_subtopic:
                adj[i].add(j)
                adj[j].add(i)
                pair_labels[(i, j)] = named_specs or shared_specs
            if j == i + 1 and (r_jaccard >= 0.35 or same_subtopic):
                adjacent_pairs.append((i, j))

    # 连通分量聚类
    visited: set[int] = set()
    alerts: list[dict[str, Any]] = []
    clustered_indices: set[int] = set()
    for start in range(n):
        if start in visited or not adj[start]:
            continue
        stack = [start]
        comp: list[int] = []
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            comp.append(cur)
            stack.extend(adj[cur] - visited)
        comp.sort()
        total_dur = round(sum(_duration(merged_clips[k]) for k in comp), 1)
        if len(comp) >= min_cluster_clips or total_dur > max_topic_seconds + 1e-6:
            labels: set[str] = set()
            for a_idx in range(len(comp)):
                for b_idx in range(a_idx + 1, len(comp)):
                    labels.update(pair_labels.get((comp[a_idx], comp[b_idx]), set()))
            topic_desc = "/".join(sorted(labels)[:2]) or "同一细分卖点"
            clip_ids = [int(merged_clips[k]["id"]) for k in comp]
            seg_nums = [k + 1 for k in comp]
            alerts.append({
                "kind": "cross_segment",
                "topic": topic_desc,
                "clip_ids": clip_ids,
                "seg_nums": seg_nums,
                "total_seconds": total_dur,
                "count": len(comp),
            })
            clustered_indices.update(comp)

    # 若未触发大聚类，但存在相邻两段高重合复读，仍保留相邻提示
    for i, j in adjacent_pairs:
        if i in clustered_indices and j in clustered_indices:
            continue
        dur = round(_duration(merged_clips[i]) + _duration(merged_clips[j]), 1)
        alerts.append({
            "kind": "adjacent",
            "topic": "相邻卖点重合",
            "clip_ids": [int(merged_clips[i]["id"]), int(merged_clips[j]["id"])],
            "seg_nums": [i + 1, j + 1],
            "total_seconds": dur,
            "count": 2,
        })

    return alerts


def build_wash3_precheck_hints(wash2_result: dict[str, Any],
                               all_clauses: list[dict[str, Any]],
                               pool_clauses: list[dict[str, Any]],
                               *,
                               used_hook_ids: list[int] | None = None,
                               max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP
                               ) -> list[dict[str, Any]]:
    """为三洗生成客观预检提示（仅做事实提醒，交由三洗 AI 审慎决策，绝不盲改好片）。"""
    from .compliance import is_livestream_transition_opening

    hints: list[dict[str, Any]] = []
    ordered_ids = list(wash2_result.get("ordered_ids") or [])
    if not ordered_ids:
        return hints

    by_id = {int(c["id"]): c for c in all_clauses}
    main_product = str(wash2_result.get("main_product") or "")
    hook_ids = list(wash2_result.get("hook_ids") or (wash2_result["sections"][0]["ids"] if wash2_result.get("sections") else []))
    used_hooks = set(used_hook_ids or [])

    # 1) P0 预检：前 5 秒是否明确包含主商品品类词
    has_cat, keywords, opening_text = opening_mentions_category(
        ordered_ids, by_id, main_product, hook_ids=hook_ids, window_seconds=5.5,
    )
    if not has_cat and keywords:
        cand_refs: list[str] = []
        for clause in pool_clauses:
            cid = int(clause["id"])
            if cid in used_hooks:
                continue
            txt = str(clause.get("text") or "").strip()
            dur = _duration(clause)
            if 1.5 <= dur <= 5.5 and any(kw in txt for kw in keywords) and not is_livestream_transition_opening(txt):
                cand_refs.append(f"[{cid}|{dur:.1f}s]{txt[:22]}")
                if len(cand_refs) >= 5:
                    break
        cand_tip = f"；干货池中含品类词候选参考：{' / '.join(cand_refs)}" if cand_refs else ""
        hints.append({
            "severity": "P0",
            "type": "missing_product_in_opening",
            "affected_ids": hook_ids,
            "message": f"前 5 秒开头「{opening_text[:30]}」未出现主商品品类词（{keywords[:4]}），请替换为含品类词且自带王炸钩子的开头{cand_tip}",
        })

    # 2) 模拟合并后检查 P0 超长啰嗦段（>9.5s 或 >=5 句且 >8.5s）
    merged_clips = merge_contiguous_clauses(ordered_ids, all_clauses, max_gap=max_gap)
    overlong_items = find_overlong_clips(
        merged_clips,
        max_seconds=OVERLONG_PRECHECK_SECONDS,
        max_clauses_at_soft_cap=OVERLONG_SOFT_CLAUSE_COUNT,
        soft_cap_seconds=OVERLONG_SOFT_SECONDS,
    )
    for item in overlong_items:
        members = item["members"]
        breakdown = " / ".join(
            f"[{m}|{_duration(by_id[m]):.1f}s]{str(by_id[m].get('text') or '').strip()[:16]}"
            for m in members if m in by_id
        )
        hints.append({
            "severity": "P0",
            "type": "overlong_segment",
            "affected_ids": members,
            "message": (
                f"段{item['clip_index']}（{item['duration']:.1f}s，含 {len(members)} 句）超过 9.5s 短平快红线，"
                f"必须削掉段内铺垫/绕弯/复述子句压至 ≤8.5s，并从剩余干货池补入 2–7s 硬核实测/卖点金句：{breakdown}"
            ),
        })

    # 2b) 仅当出现连续 >=3 个 <1.6s 的断头碎句才报过碎（16-26 个 2-8s 短平快金句段完全正常，绝不误报！）
    stutter_run: list[int] = []
    stutter_runs: list[list[int]] = []
    for clip in merged_clips:
        if len(clip.get("members") or [clip["id"]]) == 1 and _duration(clip) < 1.6:
            stutter_run.append(int(clip["id"]))
        else:
            if len(stutter_run) >= 3:
                stutter_runs.append(stutter_run)
            stutter_run = []
    if len(stutter_run) >= 3:
        stutter_runs.append(stutter_run)
    if stutter_runs:
        flat_stutter = [cid for run in stutter_runs for cid in run]
        hints.append({
            "severity": "WARN",
            "type": "fragmented_or_disordered",
            "affected_ids": flat_stutter,
            "message": f"检测到连续 ≥3 个 <1.6s 断头极短碎句 {flat_stutter}，请删掉无实质卖点的碎句或替换为完整 2–7s 金句",
        })

    # 3) 逐子句精准检查：直播调度/绕弯废话/报菜名 + 口误自纠/问答口水/洗护说明书/段首悬空指代
    bloated_hits: list[str] = []
    bloated_ids: list[int] = []
    fluff_hits: list[str] = []
    fluff_ids: list[int] = []
    for clip in merged_clips:
        clip_members = [int(m) for m in (clip.get("members") or [clip["id"]])]
        clip_txt = str(clip.get("text") or "").strip()
        if _DANGLING_LEAD_RE.match(clip_txt):
            fluff_ids.append(clip_members[0])
            fluff_hits.append(f"[{clip_members[0]}](段首悬空指代：{clip_txt[:16]})")
        for m_id in clip_members:
            if m_id not in by_id:
                continue
            m_txt = str(by_id[m_id].get("text") or "").strip()
            bloat_reason = is_bloated_or_live_filler(m_txt)
            if bloat_reason:
                bloated_ids.append(m_id)
                bloated_hits.append(f"[{m_id}]({bloat_reason})")
            reasons: list[str] = []
            if _STUMBLE_SELF_CORRECT_RE.search(m_txt):
                reasons.append("口误自纠")
            if _QA_CHATTER_RE.search(m_txt):
                reasons.append("答疑口水")
            if _CARE_INSTRUCTION_RE.search(m_txt):
                reasons.append("洗护说明书")
            if reasons:
                fluff_ids.append(m_id)
                fluff_hits.append(f"[{m_id}]({'/'.join(reasons)}：{m_txt[:16]})")
    if bloated_hits:
        hints.append({
            "severity": "WARN",
            "type": "bloated_or_live_filler",
            "affected_ids": sorted(set(bloated_ids)),
            "message": f"检测到段内直播调度/绕弯废话/复述/报菜名子句：{'、'.join(bloated_hits[:6])}，请精准削掉这些子句只留刀锋金句",
        })
    if fluff_hits:
        hints.append({
            "severity": "WARN",
            "type": "fluff_or_qa",
            "affected_ids": sorted(set(fluff_ids)),
            "message": f"疑似准废话/洗护/悬空子句：{'、'.join(fluff_hits[:6])}，请核查删除或替换",
        })

    # 4) 全片跨段同卖点复读检测（覆盖非相邻多段聚类与超长单卖点，以及相邻高重合）
    rep_alerts = detect_cross_segment_repetitions(merged_clips)
    for alert in rep_alerts:
        if alert["kind"] == "cross_segment":
            seg_label = "/".join(f"段{s}(ID {cid})" for s, cid in zip(alert["seg_nums"], alert["clip_ids"]))
            hints.append({
                "severity": "WARN",
                "type": "repetition",
                "affected_ids": alert["clip_ids"],
                "message": (
                    f"检测到全片多个段落跨段重复同一细分卖点「{alert['topic']}」（{seg_label}，共 {alert['total_seconds']:.1f}s），"
                    "建议只保留讲得最透的 1 段（单卖点 ≤ 25s），删掉其余重复段并从一洗剩余干货池补入尚未覆盖的核心卖点"
                    "（如保暖/抗起球/不粘毛/工艺/版型实测维度），保持 80–100s"
                ),
            })
        else:
            hints.append({
                "severity": "INFO",
                "type": "repetition",
                "affected_ids": alert["clip_ids"],
                "message": f"相邻段 [{alert['clip_ids'][0]}]↔[{alert['clip_ids'][1]}] 卖点重合度较高，请核查是否留最强一段即可",
            })

    return hints


def apply_overlong_slim_response(slim_data: dict[str, Any],
                                 sections: list[dict[str, Any]],
                                 overlong_clips: list[dict[str, Any]],
                                 pool_by_id: dict[int, dict[str, Any]],
                                 all_clauses: list[dict[str, Any]]
                                 ) -> tuple[list[dict[str, Any]], list[int], dict[str, Any]]:
    """应用聚焦超长段瘦身修订：仅原地替换指定超长段的子句，并可追加合规短金句补时长。"""
    if not isinstance(slim_data, dict):
        raise AIReturnError("超长段瘦身返回不是 JSON 对象")
    raw_replacements = slim_data.get("replacements")
    if not isinstance(raw_replacements, list):
        raise AIReturnError("超长段瘦身返回缺少 replacements 数组")

    by_id = {int(c["id"]): c for c in all_clauses}
    overlong_by_idx = {int(item["clip_index"]): item for item in overlong_clips}

    # 为每个超长段计算要删除的成员 ID 集合（严格限定为原成员子集，至少保留 1 句）
    drop_ids: set[int] = set()
    slimmed_records: list[dict[str, Any]] = []
    for rep in raw_replacements:
        if not isinstance(rep, dict):
            continue
        cidx = rep.get("clip_index")
        if not isinstance(cidx, int) or isinstance(cidx, bool) or cidx not in overlong_by_idx:
            continue
        item = overlong_by_idx[cidx]
        orig_members = [int(m) for m in item["members"]]
        orig_set = set(orig_members)
        raw_keep = rep.get("keep_ids")
        if not isinstance(raw_keep, list):
            continue
        keep_ids: list[int] = []
        seen_k: set[int] = set()
        for cid in raw_keep:
            if isinstance(cid, int) and not isinstance(cid, bool) and cid in orig_set and cid not in seen_k:
                if check_pro_cut_compliance(str(by_id[cid].get("text") or "")) is None:
                    seen_k.add(cid)
                    keep_ids.append(cid)
        if not keep_ids:
            continue
        removed_here = [m for m in orig_members if m not in seen_k]
        if removed_here:
            drop_ids.update(removed_here)
            slimmed_records.append({
                "clip_index": cidx,
                "removed_ids": removed_here,
                "kept_ids": keep_ids,
                "reason": str(rep.get("reason") or "").strip(),
            })

    updated_sections: list[dict[str, Any]] = []
    used_ids: set[int] = set()
    for sec in sections:
        kept = [int(cid) for cid in sec["ids"] if int(cid) not in drop_ids]
        if kept:
            updated_sections.append({**sec, "ids": kept})
            used_ids.update(kept)

    if not updated_sections:
        updated_sections = copy.deepcopy(sections)
        used_ids = {int(cid) for sec in updated_sections for cid in sec["ids"]}

    # 校验并补入短金句（仅接收剩余干货池中合规且未使用的 ID）
    added_ids: list[int] = []
    raw_replenish = slim_data.get("replenish_ids")
    if isinstance(raw_replenish, list):
        for cid in raw_replenish:
            if (isinstance(cid, int) and not isinstance(cid, bool)
                    and cid in pool_by_id and cid not in used_ids):
                if check_pro_cut_compliance(str(pool_by_id[cid].get("text") or "")) is None:
                    used_ids.add(cid)
                    added_ids.append(cid)

    if added_ids:
        add_sec = {"role": "proof", "topic": "硬核卖点补充", "ids": added_ids}
        if updated_sections and updated_sections[-1]["role"] == "cta":
            updated_sections.insert(len(updated_sections) - 1, add_sec)
        else:
            updated_sections.append(add_sec)

    ordered_ids = [int(cid) for sec in updated_sections for cid in sec["ids"]]
    return updated_sections, ordered_ids, {
        "slimmed_clips": slimmed_records,
        "dropped_ids": sorted(drop_ids),
        "added_ids": added_ids,
    }


def enforce_clip_duration_cap(sections: list[dict[str, Any]],
                              all_clauses: list[dict[str, Any]],
                              *,
                              hard_max_seconds: float = OVERLONG_HARD_CAP_SECONDS,
                              target_cap_seconds: float = 9.0,
                              max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP
                              ) -> tuple[list[dict[str, Any]], list[int], list[dict[str, Any]]]:
    """确定性单段硬上限兜底：若合并后仍有 > hard_max_seconds (10.0s) 的多子句超长段，优先删段内废话子句并压至 <= target_cap_seconds。"""
    if not sections or not all_clauses:
        return copy.deepcopy(sections), [cid for s in sections for cid in s["ids"]], []

    by_id = {int(c["id"]): c for c in all_clauses}
    working = copy.deepcopy(sections)
    actions: list[dict[str, Any]] = []

    for _ in range(4):
        ordered = [int(cid) for s in working for cid in s["ids"]]
        hook_protected = set(int(cid) for cid in (working[0]["ids"] if working else []))
        merged = merge_contiguous_clauses(ordered, all_clauses, max_gap=max_gap)
        overlong = [c for c in merged if _duration(c) > hard_max_seconds + 1e-6 and len(c.get("members") or []) >= 2]
        if not overlong:
            break

        drop_this_pass: set[int] = set()
        for clip in overlong:
            members = [int(m) for m in clip["members"]]
            orig_dur = round(_duration(clip), 2)
            # 先按权重挑出要删的废话子句（绝不删 Hook 保护句）
            keep = list(members)
            removed_local: list[int] = []

            def _span_dur(id_list: list[int]) -> float:
                if not id_list:
                    return 0.0
                sub_merged = merge_contiguous_clauses(id_list, all_clauses, max_gap=max_gap)
                return max((_duration(c) for c in sub_merged), default=0.0)

            # 1) 优先删除明显命中废话/调度/复述/口水模式的非 Hook 子句
            filler_candidates = [
                m for m in keep
                if m in by_id and m not in hook_protected and (
                    is_bloated_or_live_filler(str(by_id[m].get("text") or "")) is not None
                    or _STUMBLE_SELF_CORRECT_RE.search(str(by_id[m].get("text") or ""))
                    or _QA_CHATTER_RE.search(str(by_id[m].get("text") or ""))
                    or _CARE_INSTRUCTION_RE.search(str(by_id[m].get("text") or ""))
                )
            ]
            for m in filler_candidates:
                if len(keep) <= 1 or _span_dur(keep) <= target_cap_seconds:
                    break
                keep.remove(m)
                removed_local.append(m)

            # 2) 若仍超过 hard_max_seconds，从非 Hook 两端裁剪低密度铺垫（绝不误删 Hook 首句）
            while len(keep) >= 2 and _span_dur(keep) > hard_max_seconds - 0.1:
                non_hook = [m for m in keep if m not in hook_protected]
                if not non_hook:
                    break
                first_id, last_id = keep[0], keep[-1]
                if first_id in hook_protected and last_id not in hook_protected:
                    victim = last_id
                elif last_id in hook_protected and first_id not in hook_protected:
                    victim = first_id
                elif first_id in hook_protected and last_id in hook_protected:
                    victim = non_hook[-1]
                elif len(keep) >= 2 and has_truncated_ending(str(by_id[keep[-2]].get("text") or "")) is not None:
                    victim = first_id
                else:
                    f_txt = str(by_id[first_id].get("text") or "").strip()
                    if re.match(r"^(?:所以|因为|其实|你看|大家看|这个|那个|就是|然后|但是|而且|它)", f_txt):
                        victim = first_id
                    elif _duration(by_id[first_id]) <= _duration(by_id[last_id]):
                        victim = first_id
                    else:
                        victim = last_id
                keep.remove(victim)
                removed_local.append(victim)

            if removed_local:
                drop_this_pass.update(removed_local)
                actions.append({
                    "clip_id": int(clip["id"]),
                    "orig_seconds": orig_dur,
                    "new_max_seconds": round(_span_dur(keep), 2),
                    "removed_ids": removed_local,
                    "kept_ids": keep,
                })

        if not drop_this_pass:
            break
        next_sections: list[dict[str, Any]] = []
        for sec in working:
            kept = [int(cid) for cid in sec["ids"] if int(cid) not in drop_this_pass]
            if kept:
                next_sections.append({**sec, "ids": kept})
        if not next_sections:
            break
        working = next_sections

    return working, [int(cid) for s in working for cid in s["ids"]], actions
