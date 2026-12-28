# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）二洗校验、三洗终审应用、半截残句修补与连续子句自然合并（<=1.0s）。"""
from __future__ import annotations

from collections.abc import Collection
import copy
import re
from typing import Any

from ..engine.scripts.textnorm import incomplete_ending, to_simplified
from ..pipeline.ai import ORDER_SECTION_ROLES
from ..pipeline.errors import AIReturnError
from ..pipeline_versions import PRO_CUT_DEFAULT_TARGET
from .compliance import check_pro_cut_compliance
from .prompts import MAX_HOOK_SECONDS

try:
    from pypinyin import Style as _PinyinStyle
    from pypinyin import lazy_pinyin as _lazy_pinyin
except ImportError:  # pragma: no cover
    _PinyinStyle = None
    _lazy_pinyin = None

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

    has_final_cta = bool(sections and sections[-1]["role"] == "cta")
    for idx in range(1, len(sections)):
        if sections[idx]["role"] == "hook":
            sections[idx]["role"] = "selling_point"
        if sections[idx]["role"] == "cta" and idx < len(sections) - 1 and has_final_cta:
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
                       target_seconds: tuple[float, float] = PRO_CUT_DEFAULT_TARGET,
                       all_clauses: list[dict[str, Any]] | None = None,
                       pool_clauses: list[dict[str, Any]] | None = None,
                       used_hook_ids: list[int] | None = None,
                       max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP
                       ) -> tuple[list[dict[str, Any]], list[int], dict[str, Any]]:
    """应用三洗观众终审结果：approved=True 时叠加 P0 防撒谎门禁；approved=False 校验并应用精准替换/补全。"""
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
        check_clauses = all_clauses if all_clauses is not None else list(legal_by_id.values())
        main_product = str(wash2_result.get("main_product") or "")
        unresolved_p0 = check_unresolved_p0_flaws(
            wash2_result["sections"], check_clauses,
            max_gap=max_gap, main_product=main_product,
        )
        if not unresolved_p0:
            return (
                copy.deepcopy(wash2_result["sections"]),
                before_ids,
                {
                    "status": "approved",
                    "approved": True,
                    "changed": False,
                    "fallback": False,
                    "p0_guard_triggered": False,
                    "p0_guard_reasons": [],
                    "p0_guard_actions": [],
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

        # P0 防撒谎门禁：三洗返回 approved=True，但仍存在未解决硬伤（承接残头 / >9.5s 超长段 / 严重同义复读等），不盲信放行
        guarded_sections = copy.deepcopy(wash2_result["sections"])
        guarded_ids = list(before_ids)
        p0_actions: list[dict[str, Any]] = []
        p0_types = [u["type"] for u in unresolved_p0]
        if any(t in {"bad_opening_connector", "bad_opening"} for t in p0_types):
            guarded_sections, guarded_ids, open_actions = repair_bad_opening_connector(
                guarded_sections,
                check_clauses,
                pool_clauses=pool_clauses,
                used_hook_ids=used_hook_ids,
            )
            p0_actions.extend(open_actions)
        if "repetition" in p0_types:
            guarded_sections, guarded_ids, rep_actions = repair_severe_repetitions(
                guarded_sections,
                check_clauses,
                main_product=main_product,
                max_gap=max_gap,
            )
            p0_actions.extend(rep_actions)
        if "fragmented_or_disordered" in p0_types:
            pool_id_set = {int(c["id"]) for c in pool_clauses} if pool_clauses is not None else None
            guarded_sections, guarded_ids, micro_actions = cleanup_isolated_micro_fragments(
                guarded_sections,
                check_clauses,
                target_seconds=target_seconds,
                max_gap=max_gap,
                pool_ids=pool_id_set,
            )
            p0_actions.extend(micro_actions)

        before_set = set(before_ids)
        after_set = set(guarded_ids)
        added_ids = [cid for cid in guarded_ids if cid not in before_set]
        removed_ids = [cid for cid in before_ids if cid not in after_set]
        after_seconds = round(
            sum(_duration(legal_by_id[cid]) for cid in guarded_ids if cid in legal_by_id), 3,
        )
        reason_text = "、".join(u["reason"] for u in unresolved_p0)
        return (
            guarded_sections,
            guarded_ids,
            {
                "status": "p0_guarded",
                "approved": False,
                "changed": guarded_ids != before_ids,
                "fallback": False,
                "p0_guard_triggered": True,
                "p0_guard_reasons": p0_types,
                "p0_guard_actions": p0_actions,
                "verdict_summary": f"三洗返回 approved=True 但触发 P0 防撒谎门禁（{reason_text}），已转入受控兜底修正",
                "issues": issues + [
                    {
                        "type": u["type"],
                        "affected_ids": u["affected_ids"],
                        "reason": u["reason"],
                    }
                    for u in unresolved_p0
                ],
                "added_ids": added_ids,
                "removed_ids": removed_ids,
                "dropped_invalid_ids": [],
                "dropped_compliance_ids": [],
                "before_count": len(before_ids),
                "after_count": len(guarded_ids),
                "before_seconds": round(before_seconds, 3),
                "after_seconds": after_seconds,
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
    target_min = min(float(target_seconds[0]), float(target_seconds[1]))
    # 保护门禁：仅拦截大量非法 ID（如误把行号当 ID）或极端误删导致的灾难性残片（< 30–35s），
    # 允许三洗把注水成片正常去水瘦身（如 120s → 60s），绝不误回退二洗。
    excessive_invalid = len(dropped_invalid) >= max(4, len(revised_ids) // 3)
    disaster_floor = min(35.0, max(20.0, target_min * 0.6))
    abnormal_shrink = (
        before_seconds >= max(45.0, disaster_floor * 1.5)
        and after_seconds < before_seconds * 0.50
        and after_seconds < disaster_floor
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


# ------------------------------------------------------ 品类词/主语词提取、Hook 预检、局部顺排与三洗客观预检

_CATEGORY_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("大衣", "风衣", "外套", "呢大衣", "双面尼"),
    ("半身裙", "连衣裙", "长裙", "短裙", "半裙", "裙子", "裙"),
    ("马甲", "背心", "坎肩", "马夹", "满假", "骂甲"),
    ("阔腿裤", "直筒裤", "西装裤", "牛仔裤", "休闲裤", "神裤", "裤裙", "裤子", "长裤", "短裤", "裤"),
    ("羽绒服", "羽绒", "棉服", "棉衣"),
    ("西装", "西服", "小西装"),
    ("卫衣", "连帽卫衣", "圆领卫衣", "小卫衣", "位移", "唯一"),
    ("毛衣", "针织衫", "针织", "羊绒衫", "打底衫", "开衫"),
    ("衬衫", "衬衣", "白衬衫", "上衣", "T恤", "小衫"),
    ("套装", "两件套", "三件套"),
    ("皮衣", "皮草", "皮毛一体"),
    ("旗袍", "唐装"),
)

_COLOR_FAMILIES: tuple[tuple[str, ...], ...] = (
    ("红色", "红衣", "红衣服", "红卫衣", "大红", "正红", "亮红", "深红", "酒红", "砖红", "中国红", "红"),
    ("黑色", "炭黑", "深黑", "纯黑", "黑"),
    ("白色", "米白", "奶白", "象牙白", "本白", "纯白", "白"),
    ("灰色", "深灰", "浅灰", "麻灰", "高级灰", "灰"),
    ("驼色", "燕麦色", "燕麦", "卡其", "棕色", "咖色", "焦糖", "驼", "棕", "咖"),
    ("蓝色", "深蓝", "浅蓝", "藏蓝", "雾霾蓝", "复古蓝", "牛仔蓝", "蓝"),
    ("绿色", "墨绿", "军绿", "浅绿", "牛油果绿", "绿"),
    ("粉色", "浅粉", "裸粉", "橡皮粉", "粉"),
    ("紫色", "香芋紫", "浅紫", "深紫", "紫"),
    ("黄色", "姜黄", "鹅黄", "奶黄", "杏色", "杏", "黄"),
)

_GENERIC_SUBJECT_TERMS: frozenset[str] = frozenset({
    "这件", "这条", "这款", "那件", "那条", "那款",
    "衣服", "款式", "单品", "衣裳", "衣身", "大身",
    "颜色", "色彩", "质感", "手感", "感觉", "版型", "板型",
    "设计", "细节", "面料", "料子", "灭料", "鱼料", "女装",
    "大货", "整件", "整个", "上身", "穿上", "穿上去", "穿着", "穿搭",
})

# 硬禁承接残头句：首句开头严禁出现残缺承接连词/悬空指示词
_BAD_OPENING_CONNECTOR_RE = re.compile(
    r"^(?:而且|但是|所以|因为|然后|这种|这个|那个|其实|就是|还有|包括|并且|不过|另外|那么)"
)

# 真王炸 Hook 爆发力信号（痛点/反差/情绪画面/视觉稀缺/硬核实测）
_HOOK_PUNCH_RE = re.compile(
    r"(?:很少|完全可以|天花板|抢着|女儿|没有肚子|遮小腹|显瘦|显高|显腿长|腿粗|屁股|假[胯跨]|"
    r"不挑人|发光|零下|穿\s*(?:10|20|十|二十)\s*年|清冷|给到夯|千万不要|巨高级|洋气|"
    r"不起球|不[黏粘]毛|不冷|显白|不俗气|抗皱|耐穿|绝了|王炸|买回去|后悔|不带退)"
)

# 说明书式伪 Hook（平铺直叙的材质/版型工艺陈述，且无任何痛点/情绪/稀缺爆发力）
_MANUAL_SPEC_OPENING_RE = re.compile(
    r"(?:"
    r"^(?:我?[\u4e00-\u9fff]{0,4}(?:卫衣|位移|唯一|裤子|衣服|裙子|大衣|马甲|衬衫|料子|面料|大身|版型|板型|领子|袖子|门幅|它|这件|这条))"
    r"(?:的?(?:料子|面料|里面|大身|版型|板型|领子|袖子|门幅))?"
    r"(?:里面|大身|前后|这里)?"
    r"(?:就是|是|做的?是?|做到的是|做了|加了|用了|只有|有)"
    r".{0,16}(?:德[绒荣容]|得[绒荣容]|短[绒荣容]|中低腰|高腰|低腰|直筒|精纺|羊毛|两粒扣|门[幅服]|微弹|加[绒荣容]|家容|切割|分割线|中长款|定制|出口|双面|偏瘦)"
    r")"
)

_STUMBLE_SELF_CORRECT_RE = re.compile(r"不是[\u4e00-\u9fff]{1,4}不是[\u4e00-\u9fff]{1,4}是[\u4e00-\u9fff]{1,4}")
_QA_CHATTER_RE = re.compile(r"(?:一样的呀对呀|对呀它|怎么穿上去的.{0,8}对|对呀姐妹们)")
_CARE_INSTRUCTION_RE = re.compile(r"(?:专用洗液|不[机激]洗|不能机洗|手洗|干洗|冷水洗|洗涤方式|怎么洗|护理方式)")
_DANGLING_LEAD_RE = re.compile(r"^(?:是同一种|这个位置|这一块|这里整个位置|那种粘毛|其实这个|它整个就是)")
_BLOATED_OR_LIVE_FILLER_RE = re.compile(
    r"(?:"
    r"来.{0,4}给我一下|拿给我一下|披在肩膀上|帮我拿一下|给我拿一下|"
    r"再给你(?:穿|试|看|展示|翻|脱)一下(?:反面|正面|里面|外面|背面)?|"
    r"我先说一遍(?:啊|哈|呀)?|"
    r"^(?:(?:姐妹们|宝贝们?|宝宝们?|大家|你们)?(?:看到了吗|看到没有|是不是啊|对不对啊|好不好看?))[。！？!?]*$|"
    r"漂不漂亮|咱单从.{0,6}的角度来说|肯定是不多的|这一辈子.{0,8}只有|能明白吗|懂我的意思吗|"
    r"(?:搭|配)[\u4e00-\u9fffA-Za-z]{1,4}(?:搭|配)[\u4e00-\u9fffA-Za-z]{1,4}(?:搭|配)[\u4e00-\u9fffA-Za-z]{1,4}(?:搭|配)|"
    r"([\u4e00-\u9fff0-9]{3,7})\1"
    r")"
)
_LIVE_ORDER_PUSH_RE = re.compile(
    r"(?:上链接|发链接|拍链接|快去拍|抓紧拍|最后几件|还有几件|剩几件|余量不多|换个?账号|去领券|截单|加库存)"
)
_MEANINGLESS_FILLER_ONLY_RE = re.compile(
    r"^(?:(?:姐妹们|宝贝们?|宝宝们?|家人们|大家|你们)?(?:看到了吗|看到没有|对不对|是不是|好不好|明白吗|懂了吗|对呀|是呀|嗯+|啊+|来吧|你看|看一下|真的))[啊呀呢吧嘛。！？!?]*$"
)

# 弱/悬空开头检测（缺主语短问句、突然半截结果句、平淡泛指「穿的东西」、直播元话术开场）
_WEAK_OPENING_TAG_Q_RE = re.compile(r"(?:是不是|对不对|看到了吗|看到没有|好不好|漂不漂亮|行不行|明白吗|懂不懂)")
_WEAK_SUDDEN_RESULT_RE = re.compile(r"^(?:一下子就|一下就|瞬间就|直接就|立马就)")
_WEAK_VAGUE_THINGS_RE = re.compile(
    r"^(?:这是|这就是|这个就是|它就是)(?:你|咱们|我们|大家)?[\u4e00-\u9fff]{0,16}(?:穿的|用的|买的|戴的)?(?:东西|玩意儿?)"
)
_WEAK_META_OPENING_RE = re.compile(r"^(?:我先说一遍|先说一遍|我跟你们说|我给大家讲|先给大家看一下)")

OVERLONG_PRECHECK_SECONDS = 9.0
OVERLONG_SOFT_CLAUSE_COUNT = 5
OVERLONG_SOFT_SECONDS = 8.5
OVERLONG_HARD_CAP_SECONDS = 9.5
ISOLATED_TINY_CLIP_SECONDS = 1.45
ISOLATED_SHORT_CLIP_SECONDS = 1.8
ISOLATED_SHORT_MIN_COUNT = 2


def find_bad_opening_connector(text: str) -> str | None:
    """检查开头首句是否以残缺承接词（而且/但是/所以/因为/然后/这种/这个/那个/其实/就是/还有/包括等）开头。"""
    cleaned = re.sub(r"^[\s，,。！？!?、：:；;\"'“”‘’]+", "", to_simplified(str(text or "")).strip())
    if not cleaned:
        return None
    m = _BAD_OPENING_CONNECTOR_RE.match(cleaned)
    return m.group(0) if m else None


def is_manual_spec_opening(text: str) -> str | None:
    """检查开头是否属于平铺直叙的材质/版型说明书式伪 Hook（无任何停滑痛点/情绪/稀缺反差）。"""
    cleaned = re.sub(r"[\s，,。！？!?、：:；;\"'“”‘’]+", "", to_simplified(str(text or "")).strip())
    if not cleaned:
        return None
    if _HOOK_PUNCH_RE.search(cleaned):
        return None
    if _MANUAL_SPEC_OPENING_RE.search(cleaned):
        return f"说明书式伪Hook「{cleaned[:20]}」"
    return None


def is_weak_or_dangling_opening(text: str, duration: float | None = None) -> str | None:
    """检查开头是否属于缺主语悬空短问句、平淡泛指句（「这是你…穿的东西」）或直播元话术弱开头。"""
    cleaned = re.sub(r"[\s，,。！？!?、：:；;\"'“”‘’]+", "", to_simplified(str(text or "")).strip())
    if not cleaned:
        return None
    if _WEAK_META_OPENING_RE.match(cleaned):
        return f"直播元话术弱开头「{cleaned[:20]}」"
    if _WEAK_SUDDEN_RESULT_RE.match(cleaned):
        return f"缺主语悬空短句开头「{cleaned[:20]}」"
    if duration is not None and float(duration) < 2.3 and _WEAK_OPENING_TAG_Q_RE.search(cleaned):
        return f"过短悬空反问弱开头({float(duration):.1f}s)「{cleaned[:20]}」"
    if _WEAK_VAGUE_THINGS_RE.search(cleaned) and not _HOOK_PUNCH_RE.search(cleaned):
        return f"平淡泛指弱开头「{cleaned[:20]}」"
    return None


def repair_swiss_cheese_pool(selected_ids: list[int],
                             usable_clauses: list[dict[str, Any]],
                             *,
                             max_gap: float = 2.5,
                             max_bridge_duration: float = 8.0) -> tuple[list[int], list[int]]:
    """瑞士奶酪桥接修复：Wash 1 中若 id=a 与 id=b 均入选且 b-a==2 且源间隔 <= 2.5s，中间那 1 句合规且非垃圾则自动补入。"""
    if len(selected_ids) < 2 or not usable_clauses:
        return list(selected_ids), []

    usable_by_id = {int(c["id"]): c for c in usable_clauses}
    order_rank = {
        int(c["id"]): idx
        for idx, c in enumerate(
            sorted(usable_clauses, key=lambda c: (float(c["start"]), float(c["end"]), int(c["id"])))
        )
    }
    ordered_sel = sorted(
        {int(cid) for cid in selected_ids if int(cid) in usable_by_id},
        key=lambda cid: order_rank[cid],
    )
    selected_set = set(ordered_sel)
    bridged: list[int] = []

    for idx in range(len(ordered_sel) - 1):
        a = ordered_sel[idx]
        b = ordered_sel[idx + 1]
        if b - a != 2:
            continue
        mid_id = a + 1
        if mid_id in selected_set or mid_id not in usable_by_id:
            continue
        ca = usable_by_id[a]
        cm = usable_by_id[mid_id]
        cb = usable_by_id[b]
        gap1 = float(cm["start"]) - float(ca["end"])
        gap2 = float(cb["start"]) - float(cm["end"])
        if not (-1e-6 <= gap1 <= max_gap + 1e-9 and -1e-6 <= gap2 <= max_gap + 1e-9):
            continue
        if _duration(cm) > max_bridge_duration + 1e-6:
            continue
        mid_txt = str(cm.get("text") or "").strip()
        if not mid_txt or check_pro_cut_compliance(mid_txt) is not None:
            continue
        if (is_bloated_or_live_filler(mid_txt) is not None
                or _LIVE_ORDER_PUSH_RE.search(mid_txt)
                or _MEANINGLESS_FILLER_ONLY_RE.match(mid_txt)
                or _STUMBLE_SELF_CORRECT_RE.search(mid_txt)
                or _QA_CHATTER_RE.search(mid_txt)
                or _CARE_INSTRUCTION_RE.search(mid_txt)):
            continue
        selected_set.add(mid_id)
        bridged.append(mid_id)

    if not bridged:
        return ordered_sel, []
    merged = sorted(selected_set, key=lambda cid: order_rank[cid])
    return merged, bridged


def _to_pinyin_key(text: str) -> str:
    """将简体汉字转为无声调空格分隔拼音（用于同音卖点归一与主语词豁免）。"""
    cjk = "".join(re.findall(r"[\u4e00-\u9fff]+", to_simplified(str(text or ""))))
    if not cjk:
        return ""
    if _lazy_pinyin is not None and _PinyinStyle is not None:
        return " ".join(s.replace("ü", "v") for s in _lazy_pinyin(cjk, style=_PinyinStyle.NORMAL, strict=False))
    return cjk


def extract_subject_exempt_terms(main_product: str) -> set[str]:
    """从主商品名拆出品类词、颜色词及通用主语词（绝不把面料/工艺卖点词豁免）。"""
    product = to_simplified(str(main_product or "").strip())
    exempt: set[str] = set(_GENERIC_SUBJECT_TERMS)
    if not product:
        return exempt

    # 1) 品类主语词（含同音辅助词，如 卫衣 -> 位移/唯一）
    for family in _CATEGORY_FAMILIES:
        if any(term in product for term in family):
            exempt.update(family)
    if "牛仔" in product:
        exempt.update({"牛仔", "牛仔裤", "蓝牛", "白牛"})

    # 2) 颜色主语词（如 红色/红/红衣服/红卫衣）
    for family in _COLOR_FAMILIES:
        if any(term in product for term in family):
            exempt.update(family)

    return exempt


def extract_subject_exempt_pinyins(main_product: str) -> set[str]:
    """将主语词白名单转为无声调拼音集合，确保同音主语词（如 位移=卫衣）同样豁免。"""
    pinyins: set[str] = set()
    for term in extract_subject_exempt_terms(main_product):
        if len(term) >= 2:
            py = _to_pinyin_key(term)
            if py:
                pinyins.add(py)
    return pinyins


def _strip_subject_terms(text: str, exempt_terms: set[str]) -> str:
    """去除长度 >=2 的主语白名单词（品类/颜色/通用主语），保留实质卖点词。"""
    cleaned = to_simplified(str(text or ""))
    if not cleaned or not exempt_terms:
        return cleaned
    for term in sorted((t for t in exempt_terms if len(t) >= 2), key=len, reverse=True):
        if term in cleaned:
            cleaned = cleaned.replace(term, " ")
    return cleaned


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
                             max_time_span: float = 12.0,
                             max_index_gap: int = 2
                             ) -> tuple[list[dict[str, Any]], list[int], list[dict[str, Any]]]:
    """确定性局部顺排：仅修复同一 section 内部源时间差 <= 12s 的局部倒序，绝不跨 section 拽乱主题结构。"""
    if not sections or not all_clauses:
        return copy.deepcopy(sections), [cid for s in sections for cid in s["ids"]], []

    by_id = {int(c["id"]): c for c in all_clauses}
    working = copy.deepcopy(sections)
    fixes: list[dict[str, Any]] = []

    def _start(cid: int) -> float:
        return float(by_id[cid]["start"])

    # 仅做 Section 内部局部顺排（含 hook 与各卖点 section），彻底禁止跨 section 拉句破坏结构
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

    ordered = [cid for sec in working for cid in sec["ids"]]
    return working, ordered, fixes


_CONTENT_STOP_CHARS = frozenset(
    "的了啊呀呢吧嘛就是这个那个我们你们大家姐妹宝贝宝宝衣服件条非常特别真的其实因为所以然后如果可以这种那种一个一下这里那里它她他我你都也就会还有跟和很太更最"
)

_DISPERSION_STOP_WORDS: frozenset[str] = frozenset({
    "没有", "不是", "都是", "可以", "不会", "一样", "这么", "那么", "什么", "怎么",
    "如果", "只要", "一定", "还是", "只是", "也是", "这是", "那是", "它是", "他是",
    "她是", "就是", "其实", "但是", "而且", "因为", "所以", "然后", "还有", "包括",
    "或者", "非常", "特别", "真的", "完全", "比较", "一点", "一下", "一个", "一件",
    "一条", "这种", "那种", "这个", "那个", "这里", "那里", "里面", "外面", "前面",
    "后面", "时候", "东西", "位置", "上去", "出来", "起来", "下来", "的话", "对不",
    "不对", "姐妹", "宝贝", "宝宝", "自己", "我们", "你们", "大家", "给你", "给到",
    "做到", "做的", "穿的", "穿起", "穿上", "觉得", "感觉", "看到", "知道", "告诉",
    "发现", "好看", "高级", "漂亮", "舒服", "洋气", "显瘦", "显高", "自然", "完全",
    "特别", "整个", "整件", "整条", "这种", "这样", "那样", "所以", "而且", "但是",
    "因为", "然后", "还有", "其他", "所有", "全部", "一般", "正常", "普通", "基本",
    "已经", "一直", "直接", "肯定", "绝对", "应该", "需要", "不能", "不要", "不用",
    "个人", "整个人", "大家", "平时", "时间", "效果", "问题", "回事", "地方",
})

# 高频女装非主语卖点词归一映射（含 Whisper 同音/近音错字；若某词属于当前主商品品类则自动豁免）
_CANONICAL_SELLING_CONCEPTS: tuple[tuple[str, re.Pattern[str], frozenset[str], str], ...] = (
    ("德绒", re.compile(r"(?:德[绒荣容]|得[绒荣容]|短[绒荣容]|底[绒荣容])"), frozenset({"de rong", "duan rong", "di rong"}), "德绒"),
    ("蕾丝", re.compile(r"(?:[蕾雷][丝斯])"), frozenset({"lei si"}), "蕾丝"),
    ("微弹/弹力", re.compile(r"(?:微弹|弹力|弹性|有弹|无弹)"), frozenset({"wei tan", "dan li", "tan li", "tan xing", "wu tan", "you tan"}), "微弹"),
    ("加绒", re.compile(r"(?:[加家][绒荣容])"), frozenset({"jia rong"}), "加绒"),
    ("牛仔搭配", re.compile(r"(?:牛仔裤|牛仔|蓝牛|白牛)"), frozenset({"niu zai", "lan niu", "bai niu"}), "牛仔"),
    ("过年/日常场景", re.compile(r"(?:过年|新年|日常)"), frozenset({"guo nian", "xin nian", "ri chang"}), "过年"),
    ("中低腰", re.compile(r"(?:中低腰|低腰)"), frozenset({"zhong di yao", "di yao"}), "低腰"),
    ("领型/领子", re.compile(r"(?:小立领|堆堆领|压领边|领子|领边|领口)"), frozenset({"li ling", "dui ling", "ling zi", "ling bian", "ling kou"}), "领子"),
    ("切割/分割线", re.compile(r"(?:切割缝|分割线|切割片|切割|切缝)"), frozenset({"qie ge", "fen ge", "qie feng"}), "切割"),
    ("穿十年/二十年", re.compile(r"(?:穿\s*(?:10|20|十|二十)\s*年|十年二十年|10年20年)"), frozenset(), "穿十年"),
    ("正肩/落肩", re.compile(r"(?:正肩|落肩)"), frozenset({"zheng jian", "luo jian"}), "正肩"),
    ("门幅/费料", re.compile(r"(?:门[幅服]|费料)"), frozenset({"men fu", "fei liao"}), "门幅"),
    ("起球/粘毛", re.compile(r"(?:不起球|起球|不[黏粘]毛|粘毛)"), frozenset({"qi qiu", "zhan mao", "nian mao"}), "起球"),
    ("保暖/零下", re.compile(r"(?:零下\s*\d+|保暖|自发热|控温|暖和)"), frozenset({"bao nuan", "nuan huo", "kong wen"}), "保暖"),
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


def _char_bigrams(text: str, *, exempt_terms: set[str] | None = None) -> set[str]:
    base = _strip_subject_terms(text, exempt_terms) if exempt_terms else to_simplified(str(text or ""))
    cleaned = _PUNCT_STRIP_RE.sub("", base)
    if len(cleaned) < 2:
        return set()
    return {cleaned[i:i + 2] for i in range(len(cleaned) - 1)}


def _content_bigrams(text: str, *, exempt_terms: set[str] | None = None) -> set[str]:
    base = _strip_subject_terms(text, exempt_terms) if exempt_terms else to_simplified(str(text or ""))
    cleaned = "".join(ch for ch in _PUNCT_STRIP_RE.sub("", base) if ch not in _CONTENT_STOP_CHARS)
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


def _extract_canonical_concepts(text: str, exempt_terms: set[str]) -> set[str]:
    """提取单段命中的非主语规范卖点概念标签。"""
    simplified = to_simplified(str(text or ""))
    hits: set[str] = set()
    for label, pattern, _, guard_token in _CANONICAL_SELLING_CONCEPTS:
        if guard_token in exempt_terms:
            continue
        if pattern.search(simplified):
            hits.add(label)
    return hits


def _count_non_adjacent_runs(sorted_indices: list[int]) -> int:
    if not sorted_indices:
        return 0
    runs = 1
    for k in range(1, len(sorted_indices)):
        if sorted_indices[k] - sorted_indices[k - 1] > 1:
            runs += 1
    return runs


def detect_selling_point_dispersion(merged_clips: list[dict[str, Any]],
                                    *,
                                    main_product: str = "",
                                    min_clips: int = 4,
                                    min_non_adjacent_runs: int = 3) -> list[dict[str, Any]]:
    """主语词豁免 + 拼音归一化非主语卖点词跨段频次检测（仅生成核查/归拢提醒，绝不机械硬删）。

    触发条件（满足任一）：
    1) 同一非主语卖点词散落在 >= min_clips (默认 4) 个独立段；
    2) 横跨 >= min_non_adjacent_runs (默认 3) 个不相邻段落区间。
    """
    n = len(merged_clips)
    if n < 3:
        return []

    exempt_terms = extract_subject_exempt_terms(main_product)
    exempt_pinyins = extract_subject_exempt_pinyins(main_product)
    stop_pinyins = {_to_pinyin_key(w) for w in _DISPERSION_STOP_WORDS} - {""}

    # 1) 规范卖点概念（含高频女装 Whisper 同音/近音归一）
    concept_hits: dict[str, list[int]] = {}
    covered_pinyins: set[str] = set()
    for label, pattern, pys, guard_token in _CANONICAL_SELLING_CONCEPTS:
        if guard_token in exempt_terms:
            continue
        matched_idx: list[int] = []
        for i, clip in enumerate(merged_clips):
            txt = to_simplified(str(clip.get("text") or ""))
            if pattern.search(txt):
                matched_idx.append(i)
        if matched_idx:
            concept_hits[label] = matched_idx
            covered_pinyins.update(pys)

    # 2) 通用 2 字非主语实词拼音归一扫描（覆盖未内置的其他品类卖点词，如羊驼/强捻/宋锦/水洗等）
    py_to_indices: dict[str, set[int]] = {}
    py_surface_counts: dict[str, dict[str, int]] = {}
    for i, clip in enumerate(merged_clips):
        stripped = _strip_subject_terms(str(clip.get("text") or ""), exempt_terms)
        cjk_chunks = re.findall(r"[\u4e00-\u9fff]+", stripped)
        seen_py_in_clip: set[str] = set()
        for chunk in cjk_chunks:
            if len(chunk) < 2:
                continue
            for pos in range(len(chunk) - 1):
                tok = chunk[pos:pos + 2]
                if tok in exempt_terms or tok in _DISPERSION_STOP_WORDS:
                    continue
                if any(ch in _CONTENT_STOP_CHARS for ch in tok):
                    continue
                py = _to_pinyin_key(tok)
                if not py or py in exempt_pinyins or py in stop_pinyins or py in covered_pinyins:
                    continue
                if py not in seen_py_in_clip:
                    seen_py_in_clip.add(py)
                    py_to_indices.setdefault(py, set()).add(i)
                surf = py_surface_counts.setdefault(py, {})
                surf[tok] = surf.get(tok, 0) + 1

    alerts: list[dict[str, Any]] = []
    emitted_index_sets: list[set[int]] = []

    def _maybe_append(label: str, indices: list[int], *, source: str) -> None:
        runs = _count_non_adjacent_runs(indices)
        if len(indices) < min_clips and runs < min_non_adjacent_runs:
            return
        idx_set = set(indices)
        if source == "pinyin_auto" and any(idx_set.issubset(prev) for prev in emitted_index_sets):
            return
        emitted_index_sets.append(idx_set)
        alerts.append({
            "kind": "dispersion",
            "source": source,
            "topic": label,
            "clip_ids": [int(merged_clips[k]["id"]) for k in indices],
            "seg_nums": [k + 1 for k in indices],
            "count": len(indices),
            "non_adjacent_runs": runs,
            "total_seconds": round(sum(_duration(merged_clips[k]) for k in indices), 1),
        })

    for label, indices in sorted(concept_hits.items(), key=lambda kv: (-_count_non_adjacent_runs(kv[1]), -len(kv[1]), kv[0])):
        _maybe_append(label, indices, source="canonical")

    for py, idx_set in sorted(py_to_indices.items(), key=lambda kv: (-_count_non_adjacent_runs(sorted(kv[1])), -len(kv[1]), kv[0])):
        indices = sorted(idx_set)
        surfaces = py_surface_counts.get(py, {})
        top_surface = max(surfaces.items(), key=lambda kv: (kv[1], kv[0]))[0] if surfaces else py
        _maybe_append(top_surface, indices, source="pinyin_auto")

    alerts.sort(key=lambda a: (-a["non_adjacent_runs"], -a["count"], -a["total_seconds"]))
    return alerts[:4]


def detect_cross_segment_repetitions(merged_clips: list[dict[str, Any]],
                                     *,
                                     min_cluster_clips: int = 3,
                                     max_topic_seconds: float = 28.0,
                                     main_product: str = "") -> list[dict[str, Any]]:
    """通用全片跨段同卖点复读检测（主语词自动豁免，支持非相邻段落聚类，不写死任何商品名）。

    触发条件（满足任一即告警）：
    1) 全片 >= min_cluster_clips (默认 3) 个合并段落落入同一细分卖点聚类；
    2) 同一细分卖点聚类跨段累计总时长 > max_topic_seconds (默认 28.0s)；
    3) 相邻两段去主语后词面 2-gram Jaccard >= 0.35（相邻复读）。
    """
    n = len(merged_clips)
    if n < 2:
        return []

    exempt_terms = extract_subject_exempt_terms(main_product) if main_product else set()
    raw_bgs = [_char_bigrams(c.get("text") or "", exempt_terms=exempt_terms) for c in merged_clips]
    content_bgs = [_content_bigrams(c.get("text") or "", exempt_terms=exempt_terms) for c in merged_clips]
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
            # - 或去主语与停用词后 2-gram 高度重合（Jaccard >= 0.25 或 overlap >= 0.45 且共享 >= 4 个词元）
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
            elif j == i + 2 and (c_jaccard >= 0.35 or (c_overlap >= 0.55 and c_inter >= 4)):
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


def detect_isolated_short_fragments(merged_clips: list[dict[str, Any]],
                                    *,
                                    tiny_seconds: float = ISOLATED_TINY_CLIP_SECONDS,
                                    max_seconds: float = ISOLATED_SHORT_CLIP_SECONDS,
                                    min_count: int = ISOLATED_SHORT_MIN_COUNT) -> list[dict[str, Any]]:
    """检测孤立极短碎段：任意 <= 1.45s 独立碎段或全片 >= 2 个 < 1.8s 碎段即返回明细（列为 P0）。"""
    short_clips: list[dict[str, Any]] = []
    has_tiny = False
    for idx, clip in enumerate(merged_clips, start=1):
        members = [int(m) for m in (clip.get("members") or [clip["id"]])]
        dur = round(_duration(clip), 2)
        if len(members) == 1 and dur < max_seconds - 1e-6:
            if dur <= tiny_seconds + 1e-6:
                has_tiny = True
            short_clips.append({
                "clip_index": idx,
                "clip_id": int(clip["id"]),
                "duration": dur,
                "tiny": dur <= tiny_seconds + 1e-6,
                "text": str(clip.get("text") or "").strip(),
            })
    if has_tiny or len(short_clips) >= min_count:
        return short_clips
    return []


def _is_explicit_filler_or_weak_micro(text: str) -> bool:
    """判断孤立微碎段是否属于明确的弱过渡、残头连词、互动问句或直播口水（应直接干净删除，绝不桥接拉回邻句）。"""
    raw = str(text or "").strip()
    if not raw:
        return True
    simplified = to_simplified(raw)
    if (is_bloated_or_live_filler(simplified) is not None
            or _LIVE_ORDER_PUSH_RE.search(simplified)
            or _MEANINGLESS_FILLER_ONLY_RE.match(simplified)
            or _DANGLING_LEAD_RE.match(simplified)
            or find_bad_opening_connector(simplified) is not None
            or _WEAK_OPENING_TAG_Q_RE.search(simplified)
            or _WEAK_SUDDEN_RESULT_RE.match(simplified)):
        return True
    return False


def _has_core_selling_signal(text: str) -> bool:
    """判断短句是否携带实质卖点/工艺/版型/体感/适配人群/规格信号（而非空泛夸赞或口水过渡）。"""
    simplified = to_simplified(str(text or "").strip())
    if not simplified:
        return False
    if (_GENERIC_NUM_UNIT_RE.search(simplified)
            or _HOOK_PUNCH_RE.search(simplified)
            or _extract_spec_topics(simplified)
            or _extract_canonical_concepts(simplified, set())):
        return True
    return bool(re.search(
        r"(?:细节|工艺|做工|走线|版型|板型|廓形|剪裁|裁剪|面料|料子|羊毛|鹅绒|羽绒|真丝|桑蚕丝|羊绒|宋锦|提花|刺绣|双面|单面|"
        r"肩线|腰线|高腰|收腰|下摆|垂坠|垂顺|抗皱|考究|精纺|头层|进口|原生态|高支|重磅|手工|定制|专柜|高定|压褶|包边|内衬|里布|"
        r"轻盈|轻薄|轻便|零负担|厚实|挺括|有型|亲肤|柔软|软糯|细腻|防风|透气|不扎|不臃肿|不显胖|不显壮|有筋骨|"
        r"小个子|高个子|微胖|梨形|苹果形|大码|不挑身材|不挑身形|不挑年龄|不挑肤色|不压个|不压身|"
        r"随便(?:去)?穿|都能穿|闭眼穿|百搭|单穿|叠穿|内搭|外穿|藏肉|遮肉|修饰|拉长)",
        simplified,
    ))


def _count_effective_cjk(text: str) -> int:
    """统计有效汉字个数（用于识别过短碎片与完整独立短句）。"""
    simplified = to_simplified(str(text or "").strip())
    return len(re.findall(r"[\u4e00-\u9fff]", simplified))


def _is_complete_standalone_short_clause(text: str,
                                         duration: float,
                                         *,
                                         min_seconds: float = 0.9,
                                         min_cjk: int = 6) -> bool:
    """判断孤立短句是否为语义完整、无半截截断且非弱口水/场控的独立短句。"""
    raw = str(text or "").strip()
    if not raw or duration < min_seconds - 1e-6:
        return False
    if _count_effective_cjk(raw) < min_cjk:
        return False
    if has_truncated_ending(raw) is not None:
        return False
    if (_is_explicit_filler_or_weak_micro(raw)
            or _STUMBLE_SELF_CORRECT_RE.search(raw)
            or _QA_CHATTER_RE.search(raw)
            or _CARE_INSTRUCTION_RE.search(raw)):
        return False
    return True


def _is_weak_micro_fragment(text: str) -> bool:
    """判断 <=1.5s 孤立微碎段是否属于弱口水/悬空/无硬核卖点的碎句（应直接安全清理）。"""
    raw = str(text or "").strip()
    if not raw:
        return True
    if _is_explicit_filler_or_weak_micro(raw):
        return True
    if _has_core_selling_signal(raw):
        return False
    simplified = to_simplified(raw)
    cjk = "".join(re.findall(r"[\u4e00-\u9fff]+", simplified))
    return len(cjk) <= 10


def cleanup_isolated_micro_fragments(sections: list[dict[str, Any]],
                                     all_clauses: list[dict[str, Any]],
                                     *,
                                     target_seconds: tuple[float, float] = PRO_CUT_DEFAULT_TARGET,
                                     max_micro_seconds: float = 1.55,
                                     min_standalone_seconds: float = 0.9,
                                     min_standalone_cjk: int = 6,
                                     bridge_max_gap: float = 1.2,
                                     max_merged_seconds: float = 9.0,
                                     max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP,
                                     pool_ids: set[int] | None = None,
                                     removed_ids: set[int] | None = None,
                                     protected_ids: set[int] | Collection[int] | None = None
                                     ) -> tuple[list[dict[str, Any]], list[int], list[dict[str, Any]]]:
    """三洗后确定性孤立微碎段清理兜底：弱口水/过渡残句与过短残缺碎片坚决清理；三洗主动补回句或完整独立短金句放行保留；仅当碎句携带卖点信号且 Wash 1 池内紧邻句同样为实质卖点时才桥接补全。"""
    _ = target_seconds
    if not sections or not all_clauses:
        return copy.deepcopy(sections), [int(cid) for s in sections for cid in s["ids"]], []

    sorted_all = sorted(
        all_clauses,
        key=lambda c: (float(c["start"]), float(c["end"]), int(c["id"])),
    )
    by_id = {int(c["id"]): c for c in sorted_all}
    rank_by_id = {int(c["id"]): idx for idx, c in enumerate(sorted_all)}
    working = copy.deepcopy(sections)
    actions: list[dict[str, Any]] = []

    ordered = [int(cid) for s in working for cid in s["ids"] if int(cid) in by_id]
    if len(ordered) <= 1:
        return working, ordered, []

    merged_clips = merge_contiguous_clauses(ordered, sorted_all, max_gap=max_gap)
    running_total = sum(_duration(by_id[cid]) for cid in ordered)
    used_ids = set(ordered)
    allowed_pool = {int(x) for x in pool_ids} if pool_ids is not None else None
    blocked_removed = {int(x) for x in removed_ids} if removed_ids is not None else set()
    protected_set = {int(x) for x in protected_ids} if protected_ids is not None else set()

    def _neighbor_ok(cand: dict[str, Any]) -> bool:
        cid = int(cand["id"])
        if cid in used_ids or cid in blocked_removed:
            return False
        # 严格禁止从 S2 坟墓拉回不在 Wash 1 干货池的句子！
        if allowed_pool is not None:
            if cid not in allowed_pool:
                return False
        elif not cand.get("usable"):
            return False
        txt = str(cand.get("text") or "").strip()
        if not txt or check_pro_cut_compliance(txt) is not None:
            return False
        if (_is_weak_micro_fragment(txt)
                or _STUMBLE_SELF_CORRECT_RE.search(txt)
                or _QA_CHATTER_RE.search(txt)
                or _CARE_INSTRUCTION_RE.search(txt)):
            return False
        return True

    micro_ids: list[int] = []
    for clip in merged_clips:
        members = [int(m) for m in (clip.get("members") or [clip["id"]])]
        if len(members) == 1 and _duration(clip) < max_micro_seconds - 1e-6:
            micro_ids.append(members[0])

    if not micro_ids:
        return working, ordered, []

    hook_sole_id = working[0]["ids"][0] if (working and len(working[0]["ids"]) == 1) else None
    micro_set = set(micro_ids)

    new_sections: list[dict[str, Any]] = []
    for sec in working:
        new_ids: list[int] = []
        for cid in sec["ids"]:
            if cid not in micro_set or cid == hook_sole_id or cid not in by_id:
                new_ids.append(cid)
                continue

            clause = by_id[cid]
            clause_txt = str(clause.get("text") or "").strip()
            dur = _duration(clause)
            rank = rank_by_id.get(cid)
            remaining_count = len(used_ids) - 1
            is_protected = cid in protected_set
            is_complete_standalone = _is_complete_standalone_short_clause(
                clause_txt,
                dur,
                min_seconds=min_standalone_seconds,
                min_cjk=min_standalone_cjk,
            )

            # 0) 三洗主动补回且语义完整的非口水短句（>=0.9s 且有效汉字 >=6）：尊重三洗选择，直接放行保留
            if is_protected and is_complete_standalone:
                new_ids.append(cid)
                continue

            # 1) 明确属于弱过渡/口水/无卖点残句时，直接干净删除，绝不为了保时长强行桥接拉回邻句
            if _is_weak_micro_fragment(clause_txt):
                if remaining_count >= 1:
                    used_ids.discard(cid)
                    running_total -= dur
                    actions.append({
                        "action": "dropped_micro_fragment",
                        "id": cid,
                        "duration": round(dur, 2),
                        "text": clause_txt[:24],
                    })
                else:
                    new_ids.append(cid)
                continue

            # 2) 仅当该微碎句本身携带核心卖点信号，且 Wash 1 池内紧邻句同样为非口水实质卖点时才桥接补全
            bridged = False
            if rank is not None:
                if rank + 1 < len(sorted_all):
                    nxt = sorted_all[rank + 1]
                    gap_after = float(nxt["start"]) - float(clause["end"])
                    merged_span = float(nxt["end"]) - float(clause["start"])
                    if (-1e-6 <= gap_after <= bridge_max_gap + 1e-9
                            and merged_span <= max_merged_seconds + 1e-6
                            and _neighbor_ok(nxt)):
                        nxt_id = int(nxt["id"])
                        new_ids.append(cid)
                        new_ids.append(nxt_id)
                        used_ids.add(nxt_id)
                        running_total += _duration(nxt)
                        actions.append({
                            "action": "bridged_micro_fragment",
                            "id": cid,
                            "added_id": nxt_id,
                            "direction": "after",
                            "merged_seconds": round(merged_span, 2),
                        })
                        bridged = True
                if not bridged and rank - 1 >= 0:
                    prv = sorted_all[rank - 1]
                    gap_before = float(clause["start"]) - float(prv["end"])
                    merged_span = float(clause["end"]) - float(prv["start"])
                    if (-1e-6 <= gap_before <= bridge_max_gap + 1e-9
                            and merged_span <= max_merged_seconds + 1e-6
                            and _neighbor_ok(prv)):
                        prv_id = int(prv["id"])
                        new_ids.append(prv_id)
                        new_ids.append(cid)
                        used_ids.add(prv_id)
                        running_total += _duration(prv)
                        actions.append({
                            "action": "bridged_micro_fragment",
                            "id": cid,
                            "added_id": prv_id,
                            "direction": "before",
                            "merged_seconds": round(merged_span, 2),
                        })
                        bridged = True

            if bridged:
                continue

            # 3) 无法桥接但属于意思完整的独立短金句（非弱口水、>=0.9s、有效汉字 >=6、无半截截断）时放行保留
            if is_complete_standalone:
                new_ids.append(cid)
                continue

            # 4) 过短碎片（<0.9s 或有效汉字 <6）或半截残句且无法桥接时，解除 target_min 硬下限绑定直接干净剔除
            if remaining_count >= 1:
                used_ids.discard(cid)
                running_total -= dur
                actions.append({
                    "action": "dropped_micro_fragment",
                    "id": cid,
                    "duration": round(dur, 2),
                    "text": clause_txt[:24],
                })
            else:
                new_ids.append(cid)

        if new_ids:
            new_sections.append({**sec, "ids": new_ids})

    if not new_sections:
        return working, ordered, []
    return new_sections, [int(cid) for s in new_sections for cid in s["ids"]], actions


def normalize_section_boundaries(sections: list[dict[str, Any]],
                                 all_clauses: list[dict[str, Any]],
                                 *,
                                 max_hook_section_seconds: float = 12.0,
                                 target_hook_section_seconds: float = 10.0,
                                 max_cta_section_seconds: float = 15.0,
                                 target_cta_section_seconds: float = 12.0,
                                 max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP
                                 ) -> tuple[list[dict[str, Any]], list[int], list[dict[str, Any]]]:
    """最终保护性区块边界归一化：拆分过长 hook(>12s)/cta(>15s)，并将错放中间的 cta 纠正至片尾。"""
    if not sections or not all_clauses:
        return copy.deepcopy(sections), [int(cid) for s in sections for cid in s["ids"]], []

    by_id = {int(c["id"]): c for c in all_clauses}
    working = copy.deepcopy(sections)
    actions: list[dict[str, Any]] = []

    def _sec_duration(sec: dict[str, Any]) -> float:
        return round(sum(_duration(by_id[cid]) for cid in sec["ids"] if cid in by_id), 2)

    # 1) 拆分过长 hook 区块（> 12s 且包含 >=2 个合并播放段）：前 1-2 个播放段（<=10s）留作 hook，其余转正文承接
    if working and working[0]["role"] == "hook":
        hook_dur = _sec_duration(working[0])
        if hook_dur > max_hook_section_seconds + 1e-6:
            hook_clips = merge_contiguous_clauses(working[0]["ids"], all_clauses, max_gap=max_gap)
            if len(hook_clips) >= 2:
                kept_hook_ids: list[int] = list(hook_clips[0]["members"])
                acc = _duration(hook_clips[0])
                split_idx = 1
                if (split_idx < len(hook_clips)
                        and acc + _duration(hook_clips[split_idx]) <= target_hook_section_seconds + 1e-6):
                    kept_hook_ids.extend(hook_clips[split_idx]["members"])
                    split_idx += 1
                overflow_ids = [cid for clip in hook_clips[split_idx:] for cid in clip["members"]]
                if overflow_ids:
                    working[0]["ids"] = kept_hook_ids
                    working.insert(1, {"role": "selling_point", "topic": "核心卖点承接", "ids": overflow_ids})
                    actions.append({
                        "action": "split_bloated_hook_section",
                        "orig_seconds": hook_dur,
                        "new_hook_ids": kept_hook_ids,
                        "moved_to_body_ids": overflow_ids,
                    })

    # 2) 错放中间的 cta 保护性纠正：若片尾尚无 cta 且该 cta <= 15s，整体移至全片最后；否则仅降级为 styling
    has_final_cta = bool(working and working[-1]["role"] == "cta")
    mid_cta_indices = [idx for idx in range(1, len(working) - 1) if working[idx]["role"] == "cta"]
    if mid_cta_indices:
        if not has_final_cta and len(mid_cta_indices) == 1 and _sec_duration(working[mid_cta_indices[0]]) <= max_cta_section_seconds + 1e-6:
            mid_idx = mid_cta_indices[0]
            cta_sec = working.pop(mid_idx)
            working.append(cta_sec)
            actions.append({
                "action": "moved_mid_cta_to_end",
                "from_index": mid_idx,
                "cta_ids": list(cta_sec["ids"]),
            })
        else:
            for mid_idx in mid_cta_indices:
                working[mid_idx]["role"] = "styling"
                actions.append({
                    "action": "relabeled_mid_cta_to_styling",
                    "index": mid_idx,
                    "ids": list(working[mid_idx]["ids"]),
                })

    # 3) 拆分过长 cta 区块（> 15s 且包含 >=2 个合并播放段）：保留最后 1-2 个播放段（<=12s）为 cta，前段转穿搭/场景
    if len(working) >= 2 and working[-1]["role"] == "cta":
        cta_dur = _sec_duration(working[-1])
        if cta_dur > max_cta_section_seconds + 1e-6:
            cta_clips = merge_contiguous_clauses(working[-1]["ids"], all_clauses, max_gap=max_gap)
            if len(cta_clips) >= 2:
                kept_tail_clips = [cta_clips[-1]]
                acc = _duration(cta_clips[-1])
                split_pos = len(cta_clips) - 1
                if (split_pos - 1 >= 1
                        and acc + _duration(cta_clips[split_pos - 1]) <= target_cta_section_seconds + 1e-6):
                    kept_tail_clips.insert(0, cta_clips[split_pos - 1])
                    split_pos -= 1
                leading_ids = [cid for clip in cta_clips[:split_pos] for cid in clip["members"]]
                tail_ids = [cid for clip in kept_tail_clips for cid in clip["members"]]
                if leading_ids and tail_ids:
                    working[-1]["ids"] = tail_ids
                    working.insert(len(working) - 1, {"role": "styling", "topic": "穿搭场景", "ids": leading_ids})
                    actions.append({
                        "action": "split_bloated_cta_section",
                        "orig_seconds": cta_dur,
                        "moved_to_styling_ids": leading_ids,
                        "new_cta_ids": tail_ids,
                    })

    ordered = [int(cid) for s in working for cid in s["ids"]]
    return working, ordered, actions


def detect_structural_jump_cuts(merged_clips: list[dict[str, Any]],
                                *,
                                big_jump_seconds: float = 45.0,
                                min_big_jumps: int = 5,
                                min_reversals: int = 3,
                                min_jump_ratio: float = 0.50) -> dict[str, Any] | None:
    """检测正文跨大时间轴高频来回跳切（排除 Hook→第2段首跳，仅在明显前后折返碎跳时触发）。"""
    if len(merged_clips) < 6:
        return None

    # 从播放段 #2 起统计正文内部相邻段的源时间轴跨跳与方向折返
    body_transitions = len(merged_clips) - 2
    if body_transitions < min_big_jumps:
        return None

    big_jumps: list[dict[str, Any]] = []
    jump_dirs: list[int] = []
    for i in range(1, len(merged_clips) - 1):
        prev_clip = merged_clips[i]
        curr_clip = merged_clips[i + 1]
        delta = float(curr_clip["start"]) - float(prev_clip["end"])
        if abs(delta) > big_jump_seconds:
            direction = 1 if delta > 0 else -1
            jump_dirs.append(direction)
            big_jumps.append({
                "from_seg": i + 1,
                "to_seg": i + 2,
                "from_id": int(prev_clip["id"]),
                "to_id": int(curr_clip["id"]),
                "delta_seconds": round(delta, 1),
            })

    reversals = sum(1 for k in range(1, len(jump_dirs)) if jump_dirs[k] != jump_dirs[k - 1])
    ratio = len(big_jumps) / max(1, body_transitions)
    if len(big_jumps) >= min_big_jumps and reversals >= min_reversals and ratio >= min_jump_ratio:
        return {
            "big_jump_count": len(big_jumps),
            "body_transitions": body_transitions,
            "jump_ratio": round(ratio, 3),
            "reversal_count": reversals,
            "jumps": big_jumps,
        }
    return None


def find_severe_repetitions(merged_clips: list[dict[str, Any]],
                            *,
                            main_product: str = "") -> list[dict[str, Any]]:
    """检测无法忽视的严重同义车轱辘复读（主语词自动豁免，绝不误杀互补不同维度的好句）。"""
    n = len(merged_clips)
    if n < 2:
        return []

    exempt_terms = extract_subject_exempt_terms(main_product) if main_product else set()
    raw_bgs = [_char_bigrams(c.get("text") or "", exempt_terms=exempt_terms) for c in merged_clips]
    content_bgs = [_content_bigrams(c.get("text") or "", exempt_terms=exempt_terms) for c in merged_clips]

    severe: list[dict[str, Any]] = []
    flagged_dups: set[int] = set()
    for i in range(n):
        if i in flagged_dups or len(content_bgs[i]) < 4:
            continue
        for j in range(i + 1, n):
            if j in flagged_dups or len(content_bgs[j]) < 4:
                continue
            c_inter = len(content_bgs[i].intersection(content_bgs[j]))
            c_union = len(content_bgs[i].union(content_bgs[j]))
            c_jaccard = c_inter / max(1, c_union)
            c_overlap = c_inter / max(1, min(len(content_bgs[i]), len(content_bgs[j])))
            r_inter = len(raw_bgs[i].intersection(raw_bgs[j]))
            r_union = len(raw_bgs[i].union(raw_bgs[j]))
            r_jaccard = r_inter / max(1, r_union)

            if c_jaccard >= 0.48 or (c_overlap >= 0.72 and c_inter >= 4) or r_jaccard >= 0.52:
                flagged_dups.add(j)
                severe.append({
                    "keep_index": i + 1,
                    "drop_index": j + 1,
                    "keep_id": int(merged_clips[i]["id"]),
                    "drop_id": int(merged_clips[j]["id"]),
                    "keep_members": [int(m) for m in (merged_clips[i].get("members") or [merged_clips[i]["id"]])],
                    "drop_members": [int(m) for m in (merged_clips[j].get("members") or [merged_clips[j]["id"]])],
                    "similarity": round(max(c_jaccard, r_jaccard), 3),
                    "reason": f"段{i + 1}(ID {merged_clips[i]['id']})与段{j + 1}(ID {merged_clips[j]['id']})高度同义复读",
                })
    return severe


def repair_severe_repetitions(sections: list[dict[str, Any]],
                              all_clauses: list[dict[str, Any]],
                              *,
                              main_product: str = "",
                              max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP
                              ) -> tuple[list[dict[str, Any]], list[int], list[dict[str, Any]]]:
    """确定性去重兜底：仅删去与前文严重同义复读的后置重复播放段，绝不删 Hook 保护句。"""
    if not sections or not all_clauses:
        return copy.deepcopy(sections), [int(cid) for s in sections for cid in s["ids"]], []

    working = copy.deepcopy(sections)
    ordered = [int(cid) for s in working for cid in s["ids"]]
    merged_clips = merge_contiguous_clauses(ordered, all_clauses, max_gap=max_gap)
    severe = find_severe_repetitions(merged_clips, main_product=main_product)
    if not severe:
        return working, ordered, []

    hook_protected = set(int(cid) for cid in (working[0]["ids"] if working else []))
    drop_ids: set[int] = set()
    actions: list[dict[str, Any]] = []
    for item in severe:
        cand_drop = [cid for cid in item["drop_members"] if cid not in hook_protected]
        if not cand_drop:
            continue
        if len(ordered) - len(drop_ids | set(cand_drop)) < 1:
            continue
        drop_ids.update(cand_drop)
        actions.append({
            "action": "dropped_severe_repetition",
            "kept_id": item["keep_id"],
            "removed_ids": cand_drop,
            "similarity": item["similarity"],
            "reason": item["reason"],
        })

    if not drop_ids:
        return working, ordered, []

    cleaned_sections: list[dict[str, Any]] = []
    for sec in working:
        kept = [int(cid) for cid in sec["ids"] if int(cid) not in drop_ids]
        if kept:
            cleaned_sections.append({**sec, "ids": kept})
    if not cleaned_sections:
        return working, ordered, []
    return cleaned_sections, [int(cid) for s in cleaned_sections for cid in s["ids"]], actions


def check_unresolved_p0_flaws(sections: list[dict[str, Any]],
                              all_clauses: list[dict[str, Any]],
                              *,
                              max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP,
                              hard_max_seconds: float = OVERLONG_HARD_CAP_SECONDS,
                              main_product: str = ""
                              ) -> list[dict[str, Any]]:
    """三洗 P0 防撒谎门禁检查：检测仍未解决的首句承接残头、直播串场开头、>9.5s 多子句超长段、严重同义复读或合规违规。"""
    from .compliance import is_livestream_transition_opening

    if not sections or not all_clauses:
        return []
    by_id = {int(c["id"]): c for c in all_clauses}
    ordered_ids = [int(cid) for sec in sections for cid in sec["ids"] if int(cid) in by_id]
    if not ordered_ids:
        return []

    flaws: list[dict[str, Any]] = []
    first_id = ordered_ids[0]
    first_clause = by_id[first_id]
    first_text = str(first_clause.get("text") or "").strip()
    first_dur = _duration(first_clause)
    hook_ids_all = [int(cid) for cid in (sections[0]["ids"] if sections else []) if int(cid) in by_id]
    opening_text = "".join(str(by_id[cid].get("text") or "").strip() for cid in hook_ids_all)

    bad_conn = find_bad_opening_connector(first_text)
    weak_open = is_weak_or_dangling_opening(first_text, duration=first_dur)
    manual_open = is_manual_spec_opening(opening_text)
    if bad_conn:
        flaws.append({
            "type": "bad_opening_connector",
            "affected_ids": [first_id],
            "reason": f"首句以残缺承接词「{bad_conn}」开头：{first_text[:20]}",
        })
    elif is_livestream_transition_opening(first_text):
        flaws.append({
            "type": "bad_opening",
            "affected_ids": [first_id],
            "reason": f"首句为直播间串场开场白：{first_text[:20]}",
        })
    elif weak_open:
        flaws.append({
            "type": "bad_opening",
            "affected_ids": [first_id],
            "reason": f"首句为悬空/平淡弱开头（{weak_open}）",
        })
    elif manual_open:
        flaws.append({
            "type": "bad_opening",
            "affected_ids": hook_ids_all or [first_id],
            "reason": f"开头为说明书式伪 Hook（{manual_open}）",
        })

    merged_clips = merge_contiguous_clauses(ordered_ids, all_clauses, max_gap=max_gap)
    for item in find_overlong_clips(
        merged_clips,
        max_seconds=hard_max_seconds,
        max_clauses_at_soft_cap=999,
        soft_cap_seconds=hard_max_seconds,
    ):
        if len(item["members"]) >= 2:
            flaws.append({
                "type": "overlong_segment",
                "affected_ids": item["members"],
                "reason": f"段{item['clip_index']}（{item['duration']:.1f}s）仍超过 {hard_max_seconds:g}s 硬红线",
            })

    for rep in find_severe_repetitions(merged_clips, main_product=main_product):
        flaws.append({
            "type": "repetition",
            "affected_ids": list(rep["drop_members"]),
            "reason": rep["reason"],
        })

    weak_micro_hits = [
        item for item in detect_isolated_short_fragments(merged_clips)
        if item["duration"] <= 1.5 + 1e-6 and _is_weak_micro_fragment(item["text"])
    ]
    if weak_micro_hits:
        flaws.append({
            "type": "fragmented_or_disordered",
            "affected_ids": [item["clip_id"] for item in weak_micro_hits],
            "reason": f"残留 {len(weak_micro_hits)} 个 <=1.5s 孤立弱微碎段",
        })
    return flaws


_HOOK_TIER1_RE = re.compile(
    r"(?:很少|完全可以|没有肚子|遮小腹|显瘦|显高|显腿长|腿粗|屁股|假[胯跨]|不挑人|千万不要|巨高级|洋气|显白|不俗气)"
)
_HOOK_TIER2_RE = re.compile(
    r"(?:抢着|女儿|穿\s*(?:10|20|十|二十)\s*年|清冷|买回去|后悔|不带退)"
)
_HOOK_TIER3_RE = re.compile(
    r"(?:天花板|发光|给到夯|零下|不起球|不[黏粘]毛|不冷|抗皱|耐穿|绝了|王炸)"
)


def _score_hook_replacement(clause: dict[str, Any]) -> int:
    """为受控兜底开头候选打分：严格按 3 类真王炸 Hook 优先级排序，排除承接残头与说明书式伪 Hook。"""
    from .compliance import is_livestream_transition_opening

    txt = str(clause.get("text") or "").strip()
    if not txt or check_pro_cut_compliance(txt) is not None:
        return -100
    if find_bad_opening_connector(txt) or is_livestream_transition_opening(txt):
        return -100
    dur = _duration(clause)
    if is_weak_or_dangling_opening(txt, duration=dur) is not None:
        return -100
    if dur < 1.5 or dur > MAX_HOOK_SECONDS:
        return -50
    simplified = to_simplified(txt)
    score = 10
    if _HOOK_TIER1_RE.search(simplified):
        score += 60
    elif _HOOK_TIER2_RE.search(simplified):
        score += 50
    elif _HOOK_TIER3_RE.search(simplified):
        score += 40
    if is_manual_spec_opening(txt) is not None:
        score -= 25
    if _DANGLING_LEAD_RE.match(txt) or is_bloated_or_live_filler(txt) is not None:
        score -= 30
    if 2.2 <= dur <= 5.2:
        score += 10
    return score


def repair_bad_opening_connector(sections: list[dict[str, Any]],
                                 all_clauses: list[dict[str, Any]],
                                 *,
                                 pool_clauses: list[dict[str, Any]] | None = None,
                                 used_hook_ids: list[int] | None = None
                                 ) -> tuple[list[dict[str, Any]], list[int], list[dict[str, Any]]]:
    """受控兜底修正：若首句仍命中承接残头或直播串场，优先用干净王炸句替换首句并将原句安全降级或剔除。"""
    from .compliance import is_livestream_transition_opening

    if not sections or not all_clauses:
        return copy.deepcopy(sections), [int(cid) for s in sections for cid in s["ids"]], []

    by_id = {int(c["id"]): c for c in all_clauses}
    working = copy.deepcopy(sections)
    hook_ids = list(working[0]["ids"])
    if not hook_ids or hook_ids[0] not in by_id:
        return working, [int(cid) for s in working for cid in s["ids"]], []

    first_id = int(hook_ids[0])
    first_clause = by_id[first_id]
    first_txt = str(first_clause.get("text") or "").strip()
    first_dur = _duration(first_clause)
    opening_txt = "".join(str(by_id[cid].get("text") or "").strip() for cid in hook_ids if cid in by_id)
    bad_conn = find_bad_opening_connector(first_txt)
    bad_live = is_livestream_transition_opening(first_txt)
    weak_open = is_weak_or_dangling_opening(first_txt, duration=first_dur)
    manual_open = is_manual_spec_opening(opening_txt)
    if not bad_conn and not bad_live and not weak_open and not manual_open:
        return working, [int(cid) for s in working for cid in s["ids"]], []

    reason = (
        f"承接残头「{bad_conn}」" if bad_conn
        else ("直播间串场开场白" if bad_live else (weak_open or manual_open or "弱开头"))
    )
    used_hooks = set(used_hook_ids or [])

    # 策略 1：hook 段内后续子句本身干净，直接剔除残头/弱首句
    clean_pos = next(
        (idx for idx in range(1, len(hook_ids))
         if hook_ids[idx] in by_id
         and not find_bad_opening_connector(str(by_id[hook_ids[idx]].get("text") or ""))
         and not is_livestream_transition_opening(str(by_id[hook_ids[idx]].get("text") or ""))
         and is_weak_or_dangling_opening(
             str(by_id[hook_ids[idx]].get("text") or ""),
             duration=_duration(by_id[hook_ids[idx]]),
         ) is None),
        None,
    )
    if clean_pos is not None:
        dropped_head = hook_ids[:clean_pos]
        working[0]["ids"] = hook_ids[clean_pos:]
        action = {
            "action": "trimmed_bad_hook_head",
            "removed_ids": dropped_head,
            "new_hook_id": working[0]["ids"][0],
            "reason": reason,
        }
        return working, [int(cid) for s in working for cid in s["ids"]], [action]

    # 策略 2：从干货池未用王炸句或现有正文段中挑选最高分干净真王炸 Hook 提拔到开头
    all_selected = {int(cid) for s in working for cid in s["ids"]}
    best_pool: tuple[int, int] | None = None
    for c in (pool_clauses or []):
        cid = int(c["id"])
        if cid in all_selected or cid in used_hooks:
            continue
        sc = _score_hook_replacement(c)
        if sc >= 40 and (best_pool is None or sc > best_pool[0]):
            best_pool = (sc, cid)

    best_body: tuple[int, int, int] | None = None
    for sec_idx in range(1, len(working)):
        for cid in working[sec_idx]["ids"]:
            if cid in used_hooks or cid not in by_id:
                continue
            sc = _score_hook_replacement(by_id[cid])
            if sc > 0 and (best_body is None or sc > best_body[0]):
                best_body = (sc, sec_idx, int(cid))

    if best_pool is not None and (best_body is None or best_pool[0] >= best_body[0]):
        new_hid = best_pool[1]
        working[0]["ids"] = [new_hid]
        if not bad_live and _duration(by_id[first_id]) >= 1.8:
            if len(working) > 1:
                working[1]["ids"].append(first_id)
            else:
                working.append({"role": "selling_point", "topic": "核心卖点", "ids": [first_id]})
        action = {
            "action": "replaced_bad_hook_from_pool",
            "old_hook_id": first_id,
            "new_hook_id": new_hid,
            "reason": reason,
        }
        return working, [int(cid) for s in working for cid in s["ids"]], [action]

    if best_body is not None:
        _, sec_idx, new_hid = best_body
        working[sec_idx]["ids"] = [cid for cid in working[sec_idx]["ids"] if int(cid) != new_hid]
        working[0]["ids"] = [new_hid]
        if not bad_live and _duration(by_id[first_id]) >= 1.8:
            working[sec_idx]["ids"].append(first_id)
        working = [sec for sec in working if sec["ids"]]
        action = {
            "action": "promoted_body_hook",
            "old_hook_id": first_id,
            "new_hook_id": new_hid,
            "reason": reason,
        }
        return working, [int(cid) for s in working for cid in s["ids"]], [action]

    return working, [int(cid) for s in working for cid in s["ids"]], []


def build_wash3_precheck_hints(wash2_result: dict[str, Any],
                               all_clauses: list[dict[str, Any]],
                               pool_clauses: list[dict[str, Any]],
                               *,
                               used_hook_ids: list[int] | None = None,
                               max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP,
                               target_seconds: tuple[float, float] = PRO_CUT_DEFAULT_TARGET
                               ) -> list[dict[str, Any]]:
    """为三洗生成客观预检提示（仅做事实提醒，交由三洗 AI 审慎决策，绝不盲改好片）。"""
    from .compliance import is_livestream_transition_opening

    low_target, high_target = float(target_seconds[0]), float(target_seconds[1])
    hints: list[dict[str, Any]] = []
    ordered_ids = list(wash2_result.get("ordered_ids") or [])
    if not ordered_ids:
        return hints

    by_id = {int(c["id"]): c for c in all_clauses}
    main_product = str(wash2_result.get("main_product") or "")
    hook_ids = list(wash2_result.get("hook_ids") or (wash2_result["sections"][0]["ids"] if wash2_result.get("sections") else []))
    used_hooks = set(used_hook_ids or [])

    # 1) P0 爆款 Hook 预检（已解绑字面品类词硬锁；硬禁承接残头、直播串场与说明书式伪 Hook）
    first_hook_id = hook_ids[0] if hook_ids else ordered_ids[0]
    first_hook_text = str(by_id[first_hook_id].get("text") or "").strip() if first_hook_id in by_id else ""
    opening_text = "".join(str(by_id[cid].get("text") or "").strip() for cid in hook_ids if cid in by_id)

    def _top_hook_candidates() -> str:
        scored: list[tuple[int, int, float, str]] = []
        for clause in pool_clauses:
            cid = int(clause["id"])
            if cid in used_hooks or cid in set(hook_ids):
                continue
            sc = _score_hook_replacement(clause)
            if sc >= 40:
                txt = str(clause.get("text") or "").strip()
                scored.append((sc, cid, _duration(clause), txt[:24]))
        scored.sort(key=lambda x: (-x[0], x[1]))
        if not scored:
            return ""
        refs = [f"[{cid}|{dur:.1f}s]{snippet}" for _, cid, dur, snippet in scored[:4]]
        return f"；干货池王炸 Hook 候选参考：{' / '.join(refs)}"

    first_hook_dur = _duration(by_id[first_hook_id]) if first_hook_id in by_id else None
    bad_conn = find_bad_opening_connector(first_hook_text)
    weak_open = is_weak_or_dangling_opening(first_hook_text, duration=first_hook_dur)
    if bad_conn:
        hints.append({
            "severity": "P0",
            "type": "bad_opening_connector",
            "affected_ids": [first_hook_id],
            "message": (
                f"首句 [{first_hook_id}]「{first_hook_text[:28]}」以残缺承接词「{bad_conn}」开头（硬禁！），"
                f"必须替换为无承接残头、直接抓人的真王炸 Hook{_top_hook_candidates()}"
            ),
        })
    elif is_livestream_transition_opening(first_hook_text):
        hints.append({
            "severity": "P0",
            "type": "bad_opening",
            "affected_ids": [first_hook_id],
            "message": (
                f"首句 [{first_hook_id}]「{first_hook_text[:28]}」属于直播间串场开场白，抖音路人听不懂，"
                f"必须替换为真王炸 Hook{_top_hook_candidates()}"
            ),
        })
    elif weak_open:
        hints.append({
            "severity": "P0",
            "type": "bad_opening",
            "affected_ids": [first_hook_id],
            "message": (
                f"首句 [{first_hook_id}] 属于悬空/平淡弱开头（{weak_open}），缺乏品感与停滑张力，"
                f"必须替换为 3 类真王炸 Hook（强痛点反差 > 情绪画面 > 视觉稀缺实测）{_top_hook_candidates()}"
            ),
        })
    else:
        manual_reason = is_manual_spec_opening(opening_text)
        if manual_reason:
            hints.append({
                "severity": "P0",
                "type": "bad_opening",
                "affected_ids": hook_ids,
                "message": (
                    f"开头「{opening_text[:30]}」属于平铺直叙的材质/版型说明书式伪 Hook（{manual_reason}），"
                    f"这类句子应放正文卖点区，必须替换为 3 类真王炸 Hook（强痛点反差 > 情绪画面 > 视觉稀缺实测）{_top_hook_candidates()}"
                ),
            })

    # 1b) hook / cta 区块边界结构预警（hook >12s、cta 不在最后、cta >15s）
    w2_sections = wash2_result.get("sections") or []
    if w2_sections:
        if w2_sections[0].get("role") == "hook":
            hook_sec_dur = round(sum(_duration(by_id[cid]) for cid in w2_sections[0].get("ids") or [] if cid in by_id), 1)
            if hook_sec_dur > 12.0 + 1e-6:
                hints.append({
                    "severity": "WARN",
                    "type": "bad_section_structure",
                    "affected_ids": list(w2_sections[0].get("ids") or []),
                    "message": (
                        f"hook 区块总时长 {hook_sec_dur:.1f}s > 12s（严禁把 20–30s 正文全塞进 hook），"
                        "请只留开篇 1–2 个王炸抓手播放段（3–10s），其余卖点展开归入 selling_point/scene/proof"
                    ),
                })
        for s_idx, sec in enumerate(w2_sections):
            if sec.get("role") != "cta":
                continue
            cta_ids = list(sec.get("ids") or [])
            cta_dur = round(sum(_duration(by_id[cid]) for cid in cta_ids if cid in by_id), 1)
            if s_idx < len(w2_sections) - 1:
                hints.append({
                    "severity": "WARN",
                    "type": "bad_section_structure",
                    "affected_ids": cta_ids,
                    "message": (
                        f"cta 区块位于第 {s_idx + 1}/{len(w2_sections)} 块（不在全片最后），后面又挂了正文段，"
                        "请将收口金句移至全片最后一个 section 并只留 1–2 个收口播放段（3–12s）"
                    ),
                })
            elif cta_dur > 15.0 + 1e-6:
                hints.append({
                    "severity": "WARN",
                    "type": "bad_section_structure",
                    "affected_ids": cta_ids,
                    "message": (
                        f"cta 区块总时长 {cta_dur:.1f}s > 15s，请只保留最后 1–2 个收口金句播放段（3–12s），"
                        "其余正文归入 selling_point/styling 区块"
                    ),
                })

    # 2) 模拟合并后检查超长段（>9.5s 标 P0 硬上限；>9.0s 或 >=5 句且 >8.5s 标 WARN 预警）
    merged_clips = merge_contiguous_clauses(ordered_ids, all_clauses, max_gap=max_gap)

    # 2a) 长素材过碎/段数过多 P0 门禁（上限 >=90s 且 >24 段，或 >22 段且均长 <4.2s）
    if high_target >= 90.0 - 1e-6 and merged_clips:
        avg_seg_dur = sum(_duration(c) for c in merged_clips) / len(merged_clips)
        if len(merged_clips) > 24 or (len(merged_clips) > 22 and avg_seg_dur < 4.2 - 1e-6):
            short_seg_ids = [int(c["id"]) for c in merged_clips if _duration(c) < 2.8][:8]
            hints.append({
                "severity": "P0",
                "type": "too_many_segments",
                "affected_ids": short_seg_ids or [int(c["id"]) for c in merged_clips[:6]],
                "message": (
                    f"全片合并播放段多达 {len(merged_clips)} 段（均长 {avg_seg_dur:.1f}s），明显偏碎！"
                    "请删除零碎 1–2s 孤句或整合为干货池里更完整的 4–8.5s 连贯语段，压回 ≤22 个扎实连贯段"
                ),
            })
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
        is_hard_p0 = float(item["duration"]) > OVERLONG_HARD_CAP_SECONDS + 1e-6
        severity = "P0" if is_hard_p0 else "WARN"
        threshold_desc = f"超过 {OVERLONG_HARD_CAP_SECONDS:g}s 硬上限红线" if is_hard_p0 else f"超过 {OVERLONG_PRECHECK_SECONDS:g}s 预警线"
        hints.append({
            "severity": severity,
            "type": "overlong_segment",
            "affected_ids": members,
            "message": (
                f"播放段 #{item['clip_index']}（{item['duration']:.1f}s，含 {len(members)} 句）{threshold_desc}。"
                "注意：源时间轴紧邻的子句即使拆分到两个 section 仍会合并为同一超长段，必须实际删除冗余子句压到 ≤8.5s，"
                f"并从剩余干货池补入紧贴主题、不重复的 3–8s 完整金句：{breakdown}"
            ),
        })

    # 2b) 孤立 <1.8s 极短碎段预检（全片 >=4 个）或连续 >=3 个 <1.6s 断头碎句预检
    isolated_short = detect_isolated_short_fragments(merged_clips)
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
    if isolated_short:
        short_ids = [item["clip_id"] for item in isolated_short]
        short_desc = " / ".join(
            f"段{item['clip_index']}[{item['clip_id']}|{item['duration']:.1f}s]"
            for item in isolated_short[:6]
        )
        hints.append({
            "severity": "P0",
            "type": "fragmented_or_disordered",
            "affected_ids": short_ids,
            "message": (
                f"检测到 {len(isolated_short)} 个孤立极短碎段（命中 <={ISOLATED_TINY_CLIP_SECONDS:g}s 独立碎段或 >=2 个 <{ISOLATED_SHORT_CLIP_SECONDS:g}s 碎段：{short_desc}），"
                "容易显得东一句西一句、节奏碎裂，必须删掉无实质卖点的孤立碎句或替换为 3.5–8.5s 完整连贯金句"
            ),
        })
    elif stutter_runs:
        flat_stutter = [cid for run in stutter_runs for cid in run]
        hints.append({
            "severity": "WARN",
            "type": "fragmented_or_disordered",
            "affected_ids": flat_stutter,
            "message": f"检测到连续 ≥3 个 <1.6s 断头极短碎句 {flat_stutter}，请删掉无实质卖点的碎句或替换为完整 3–8s 金句",
        })

    # 2c) 正文跨大时间轴高频来回跳切预检（专治东一句西一句）
    jump_info = detect_structural_jump_cuts(merged_clips)
    if jump_info is not None:
        sample_jumps = "、".join(
            f"段{j['from_seg']}→段{j['to_seg']}({j['delta_seconds']:+.0f}s)"
            for j in jump_info["jumps"][:5]
        )
        affected_jump_ids = sorted({j["to_id"] for j in jump_info["jumps"]})
        hints.append({
            "severity": "WARN",
            "type": "fragmented_or_disordered",
            "affected_ids": affected_jump_ids,
            "message": (
                f"检测到正文频繁跨大时间轴来回跳切（{jump_info['big_jump_count']}/{jump_info['body_transitions']} 次 >45s 大跳跃，"
                f"{jump_info['reversal_count']} 次前后折返，如 {sample_jumps}），容易造成「东一句西一句」割裂感。"
                "请按「起→承→转→合」归拢为 3–4 个连贯主题区块，每块优先从 1–2 个连续源区间取材，删除突兀跨段孤句"
            ),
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

    # 4) 全片跨段同卖点复读检测（主语词自动豁免 + 覆盖非相邻多段聚类与相邻高重合）
    rep_alerts = detect_cross_segment_repetitions(merged_clips, main_product=main_product)
    for alert in rep_alerts:
        if alert["kind"] == "cross_segment":
            seg_label = "/".join(f"段{s}(ID {cid})" for s, cid in zip(alert["seg_nums"], alert["clip_ids"]))
            hints.append({
                "severity": "WARN",
                "type": "repetition",
                "affected_ids": alert["clip_ids"],
                "message": (
                    f"检测到全片多个段落跨段重复同一细分卖点「{alert['topic']}」（{seg_label}，共 {alert['total_seconds']:.1f}s），"
                    f"请核查：① 若讲不同维度/互补新信息则归拢到相邻区块一次讲透；② 若属车轱辘复读则只留讲得最透的 1 段，直接删重瘦身（严禁为凑 {low_target:g}–{high_target:g}s 时长保留复读或塞水话）"
                ),
            })
        else:
            pos_label = "相邻" if abs(alert["seg_nums"][1] - alert["seg_nums"][0]) == 1 else "近邻"
            hints.append({
                "severity": "P0",
                "type": "repetition",
                "affected_ids": alert["clip_ids"],
                "message": (
                    f"{pos_label}播放段 段{alert['seg_nums'][0]}([{alert['clip_ids'][0]}])↔段{alert['seg_nums'][1]}([{alert['clip_ids'][1]}]) 语义高度重合，"
                    "请核查：① 若讲不同维度则归拢衔接；② 若几乎复述同一卖点则只留最强 1 段"
                ),
            })

    # 5) 拼音归一化非主语卖点词跨段频次/分散核查提醒（主语词白名单豁免，绝不机械硬删；分散 >=3 个不相邻区间升为 P0）
    cross_rep_sets = [set(a["clip_ids"]) for a in rep_alerts if a["kind"] == "cross_segment"]
    disp_alerts = detect_selling_point_dispersion(merged_clips, main_product=main_product)
    for d in disp_alerts:
        d_set = set(d["clip_ids"])
        if any(d_set.issubset(cs) or (d["source"] == "pinyin_auto" and len(d_set & cs) / max(1, len(d_set)) >= 0.75) for cs in cross_rep_sets):
            continue
        seg_label = "/".join(f"段{s}(ID {cid})" for s, cid in zip(d["seg_nums"], d["clip_ids"]))
        disp_severity = "P0" if int(d.get("non_adjacent_runs") or 0) >= 3 else "WARN"
        hints.append({
            "severity": disp_severity,
            "type": "repetition",
            "affected_ids": d["clip_ids"],
            "message": (
                f"非主语卖点词「{d['topic']}」散落在 {d['count']} 个独立段（横跨 {d['non_adjacent_runs']} 个不相邻区间：{seg_label}，共 {d['total_seconds']:.1f}s）。"
                "核查提醒（绝不机械硬删！）：① 若这几句讲的是不同维度/互补新信息，全部保留并归拢到相邻区块一次讲透（不要散落全片多处）；"
                "② 只有反复报词无新信息的车轱辘才删到只留最强 1 句"
            ),
        })

    return hints


def is_redundant_replenish_candidate(cand_text: str,
                                     kept_clips: list[dict[str, Any]],
                                     *,
                                     main_product: str = "") -> bool:
    """判断补句候选是否与已选段高度重合（主语词豁免，避免 overlong_slim 补入车轱辘重复句）。"""
    exempt_terms = extract_subject_exempt_terms(main_product) if main_product else set()
    cand_bgs = _content_bigrams(cand_text, exempt_terms=exempt_terms)
    cand_concepts = _extract_canonical_concepts(cand_text, exempt_terms)

    concept_counts: dict[str, int] = {}
    for clip in kept_clips:
        clip_txt = str(clip.get("text") or "")
        clip_bgs = _content_bigrams(clip_txt, exempt_terms=exempt_terms)
        if cand_bgs and clip_bgs:
            inter = len(cand_bgs.intersection(clip_bgs))
            union = len(cand_bgs.union(clip_bgs))
            jaccard = inter / max(1, union)
            overlap = inter / max(1, min(len(cand_bgs), len(clip_bgs)))
            if jaccard >= 0.25 or (overlap >= 0.45 and inter >= 3) or (overlap >= 0.60 and inter >= 2):
                return True
        for concept in _extract_canonical_concepts(clip_txt, exempt_terms):
            concept_counts[concept] = concept_counts.get(concept, 0) + 1

    # 若候选句命中的核心卖点概念在成片里已出现 >= 2 次，且该句本身无明显新维度内容，判定为重复候选
    if cand_concepts and all(concept_counts.get(c, 0) >= 2 for c in cand_concepts):
        return True
    return False


def apply_overlong_slim_response(slim_data: dict[str, Any],
                                 sections: list[dict[str, Any]],
                                 overlong_clips: list[dict[str, Any]],
                                 pool_by_id: dict[int, dict[str, Any]],
                                 all_clauses: list[dict[str, Any]],
                                 *,
                                 main_product: str = "",
                                 max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP
                                 ) -> tuple[list[dict[str, Any]], list[int], dict[str, Any]]:
    """应用聚焦超长段瘦身修订：原地替换超长段子句，去重过滤补句并优先落位到对应正文区（绝不盲插 CTA 前）。"""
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

    # 校验并去重过滤补入短金句（先剔除与已选段高度重合的重复候选）
    kept_ordered = [int(cid) for sec in updated_sections for cid in sec["ids"]]
    kept_clips = merge_contiguous_clauses(kept_ordered, all_clauses, max_gap=max_gap)
    added_ids: list[int] = []
    skipped_duplicate_ids: list[int] = []
    raw_replenish = slim_data.get("replenish_ids")
    if isinstance(raw_replenish, list):
        for cid in raw_replenish:
            if (isinstance(cid, int) and not isinstance(cid, bool)
                    and cid in pool_by_id and cid not in used_ids):
                cand = pool_by_id[cid]
                cand_txt = str(cand.get("text") or "")
                if check_pro_cut_compliance(cand_txt) is not None:
                    continue
                if is_redundant_replenish_candidate(cand_txt, kept_clips, main_product=main_product):
                    skipped_duplicate_ids.append(cid)
                    continue
                used_ids.add(cid)
                added_ids.append(cid)
                kept_clips.append({
                    "id": cid,
                    "start": float(cand["start"]),
                    "end": float(cand["end"]),
                    "text": cand_txt,
                    "members": [cid],
                })

    # 优先将补句落位到对应的正文区（同主题/相近源时间正文段），禁止盲插在 CTA 之前
    if added_ids:
        exempt_terms = extract_subject_exempt_terms(main_product) if main_product else set()
        unmatched_ids: list[int] = []
        for cid in added_ids:
            cand = pool_by_id[cid]
            cand_txt = str(cand.get("text") or "")
            cand_bgs = _content_bigrams(cand_txt, exempt_terms=exempt_terms)
            cand_concepts = _extract_canonical_concepts(cand_txt, exempt_terms)
            cand_start = float(cand["start"])

            best_sec_idx: int | None = None
            best_score = 0.0
            for sec_idx in range(1, len(updated_sections)):
                sec = updated_sections[sec_idx]
                if sec["role"] in {"hook", "cta"}:
                    continue
                sec_ids = sec["ids"]
                # 确认合入该段不会制造新的 >9.5s 超长合并段
                trial_ids = sec_ids + [cid]
                trial_merged = merge_contiguous_clauses(trial_ids, all_clauses, max_gap=max_gap)
                if any(_duration(c) > OVERLONG_PRECHECK_SECONDS for c in trial_merged):
                    continue
                sec_text = str(sec.get("topic") or "") + " " + " ".join(
                    str(by_id[m].get("text") or "") for m in sec_ids if m in by_id
                )
                sec_bgs = _content_bigrams(sec_text, exempt_terms=exempt_terms)
                sec_concepts = _extract_canonical_concepts(sec_text, exempt_terms)
                topic_score = 0.0
                if cand_concepts.intersection(sec_concepts):
                    topic_score += 4.0
                topic_score += float(len(cand_bgs.intersection(sec_bgs)))
                min_dt = min(
                    (abs(cand_start - float(by_id[m]["start"])) for m in sec_ids if m in by_id),
                    default=9999.0,
                )
                time_bonus = 2.0 if (min_dt <= 30.0 and sec["role"] in {"selling_point", "proof"}) else 0.0
                score = topic_score + time_bonus
                if score > best_score:
                    best_score = score
                    best_sec_idx = sec_idx

            if best_sec_idx is not None and best_score >= 2.0:
                updated_sections[best_sec_idx]["ids"].append(cid)
            else:
                unmatched_ids.append(cid)

        if unmatched_ids:
            add_sec = {"role": "proof", "topic": "硬核卖点补充", "ids": unmatched_ids}
            # 优先落位在最后一个 selling_point / proof 正文区之后（不盲插在 styling/close 与 cta 之间）
            last_core_body = None
            for idx in range(1, len(updated_sections)):
                if updated_sections[idx]["role"] in {"selling_point", "proof", "scene"}:
                    last_core_body = idx
            if last_core_body is not None:
                updated_sections.insert(last_core_body + 1, add_sec)
            elif len(updated_sections) > 1 and updated_sections[-1]["role"] == "cta":
                # 仅有 hook + styling/cta 或 hook + cta 时，放在正文起始位置（hook 之后）
                updated_sections.insert(1, add_sec)
            else:
                updated_sections.append(add_sec)

    ordered_ids = [int(cid) for sec in updated_sections for cid in sec["ids"]]
    return updated_sections, ordered_ids, {
        "slimmed_clips": slimmed_records,
        "dropped_ids": sorted(drop_ids),
        "added_ids": added_ids,
        "skipped_duplicate_replenish_ids": skipped_duplicate_ids,
    }


def enforce_clip_duration_cap(sections: list[dict[str, Any]],
                              all_clauses: list[dict[str, Any]],
                              *,
                              hard_max_seconds: float = OVERLONG_HARD_CAP_SECONDS,
                              target_cap_seconds: float = 8.5,
                              max_gap: float = DEFAULT_CONTIGUOUS_MERGE_GAP
                              ) -> tuple[list[dict[str, Any]], list[int], list[dict[str, Any]]]:
    """确定性单段硬上限兜底：若合并后仍有 > hard_max_seconds (9.5s) 的多子句超长段，优先删段内废话子句并压至 <= target_cap_seconds。"""
    if not sections or not all_clauses:
        return copy.deepcopy(sections), [cid for s in sections for cid in s["ids"]], []

    by_id = {int(c["id"]): c for c in all_clauses}
    working = copy.deepcopy(sections)
    actions: list[dict[str, Any]] = []

    for _ in range(4):
        ordered = [int(cid) for s in working for cid in s["ids"]]
        hook_ids_all = [int(cid) for cid in (working[0]["ids"] if working else [])]
        hook_protected = set(hook_ids_all)
        hook_first_id = hook_ids_all[0] if hook_ids_all else None
        merged = merge_contiguous_clauses(ordered, all_clauses, max_gap=max_gap)
        overlong = [c for c in merged if _duration(c) > hard_max_seconds + 1e-6 and len(c.get("members") or []) >= 2]
        if not overlong:
            break

        drop_this_pass: set[int] = set()
        for clip in overlong:
            members = [int(m) for m in clip["members"]]
            orig_dur = round(_duration(clip), 2)
            # 先按权重挑出要删的废话子句（优先保护 Hook 段，绝不删 Hook 首句）
            keep = list(members)
            removed_local: list[int] = []

            def _span_dur(id_list: list[int]) -> float:
                if not id_list:
                    return 0.0
                sub_merged = merge_contiguous_clauses(id_list, all_clauses, max_gap=max_gap)
                return max((_duration(c) for c in sub_merged), default=0.0)

            # 1) 优先删除明显命中废话/调度/复述/口水模式的非 Hook 首句子句
            filler_candidates = [
                m for m in keep
                if m in by_id and m != hook_first_id and (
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

            # 2) 若仍超过 hard_max_seconds，从两端裁剪低密度铺垫（优先保 Hook，仅当 Hook 本身超 9.5s 时从尾裁剪并严保 Hook 首句）
            while len(keep) >= 2 and _span_dur(keep) > hard_max_seconds - 0.05:
                non_hook = [m for m in keep if m not in hook_protected]
                if not non_hook:
                    # 整个超长段都在 Hook 内：严格保护 Hook 首句，从末尾裁剪压至 <= hard_max_seconds
                    trimmable = [m for m in keep if m != hook_first_id]
                    if not trimmable:
                        break
                    victim = trimmable[-1]
                else:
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
