# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）黄金前 3 秒候选池、质量门禁（global_quality）与编排校验/纠偏。"""
from __future__ import annotations

import copy
import re
from typing import Any

from ..engine.scripts import global_quality
from ..engine.scripts.textnorm import incomplete_ending
from ..pipeline.ai import ORDER_SECTION_ROLES
from ..pipeline.errors import AIReturnError
from ..pipeline.units import DEFAULT_SILENCE_GAP, order_candidates
from .prompts import (
    HOOK_MAX_SECONDS,
    HOOK_MIN_SECONDS,
    MAX_HOOK_SECONDS,
    is_empty_praise,
    is_visual_deictic_without_entity,
)

_STRONG_BODY_DANGLING_START_RE = re.compile(
    r"^(?:它整个就是|你看这个|其实这个|这个的话|它的话|那这个|腰部这里)"
)

_BODY_BLOCKING_ERROR_CODES = frozenset({
    "unfinished_condition",
    "dangling_reference",
    "dangling_continuation",
    "unfinished_connector",
    "unsupported_causality",
    "product_jump",
})


def _duration(item: dict[str, Any]) -> float:
    return max(0.0, float(item["end"]) - float(item["start"]))


def build_pro_cut_candidates(clauses: list[dict[str, Any]]
                             ) -> tuple[dict[int, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """构建爆款精剪双层候选池：
    - ``body_candidates``：完整句单元候选（保持正文流畅）
    - ``hook_candidates``：额外提供的短句/子句级（1.5–4.5s）Hook 专用池，打破 4–8s 单元不可拆限制。

    返回 ``(all_by_id, body_candidates, hook_candidates)``。
    """
    clause_by_id = {int(c["id"]): c for c in clauses}
    raw_body = order_candidates(clauses)
    body_candidates: list[dict[str, Any]] = []
    for cand in raw_body:
        members = [clause_by_id[m] for m in cand["members"] if m in clause_by_id]
        hook_strength = max((int(m.get("hook_strength", 5)) for m in members), default=5)
        info_gain = round(
            sum(int(m.get("information_gain", 5)) for m in members) / max(1, len(members))
        )
        pain_points = [str(m.get("pain_point") or "").strip() for m in members
                       if str(m.get("pain_point") or "").strip() and str(m.get("pain_point") or "").strip() != "无"]
        enriched = {
            **cand,
            "unit": members[0].get("unit") if members else None,
            "hook_strength": hook_strength,
            "information_gain": info_gain,
            "pain_point": pain_points[0] if pain_points else "无",
            "hook_only": False,
        }
        body_candidates.append(enriched)

    all_by_id: dict[int, dict[str, Any]] = {int(c["id"]): c for c in body_candidates}
    next_synth_id = max([int(c["id"]) for c in clauses] + [int(c["id"]) for c in body_candidates] + [0]) + 1000

    hook_candidates: list[dict[str, Any]] = []
    seen_member_tuples: set[tuple[int, ...]] = set()

    # 1) 自身就在 1.5–4.5s 内的完整句单元直接进入 Hook 池（复用其原生 ID）
    for cand in body_candidates:
        dur = _duration(cand)
        if HOOK_MIN_SECONDS - 1e-6 <= dur <= HOOK_MAX_SECONDS + 1e-6:
            hook_candidates.append(cand)
            seen_member_tuples.add(tuple(cand["members"]))

    # 2) 对超过 4.5s 的多子句单元，拆出其中 1.5–4.5s 的单子句或相邻 2 子句作为独立短 Hook 候选
    for cand in body_candidates:
        members = [clause_by_id[m] for m in cand["members"] if m in clause_by_id]
        if len(members) <= 1 and _duration(cand) <= HOOK_MAX_SECONDS + 1e-6:
            continue
        # 单子句候选
        for clause in members:
            dur = _duration(clause)
            m_tuple = (int(clause["id"]),)
            if m_tuple in seen_member_tuples:
                continue
            if HOOK_MIN_SECONDS - 1e-6 <= dur <= HOOK_MAX_SECONDS + 1e-6:
                synth = {
                    "id": next_synth_id,
                    "text": str(clause.get("text") or ""),
                    "start": float(clause["start"]),
                    "end": float(clause["end"]),
                    "usable": True,
                    "members": [int(clause["id"])],
                    "hook_strength": int(clause.get("hook_strength", 5)),
                    "information_gain": int(clause.get("information_gain", 5)),
                    "pain_point": str(clause.get("pain_point") or "无"),
                    "hook_only": True,
                    "parent_candidate_id": int(cand["id"]),
                }
                next_synth_id += 1
                all_by_id[synth["id"]] = synth
                hook_candidates.append(synth)
                seen_member_tuples.add(m_tuple)
        # 相邻 2 子句组合（当单子句 < 1.5s 或两句合起来恰在 1.5–4.5s 且无大静音间隙时）
        for idx in range(len(members) - 1):
            c1, c2 = members[idx], members[idx + 1]
            gap = float(c2["start"]) - float(c1["end"])
            if not (-1e-6 <= gap < DEFAULT_SILENCE_GAP - 1e-9):
                continue
            dur = float(c2["end"]) - float(c1["start"])
            m_tuple = (int(c1["id"]), int(c2["id"]))
            if m_tuple in seen_member_tuples:
                continue
            if HOOK_MIN_SECONDS - 1e-6 <= dur <= HOOK_MAX_SECONDS + 1e-6:
                pain = next(
                    (str(x.get("pain_point") or "").strip() for x in (c1, c2)
                     if str(x.get("pain_point") or "").strip() not in ("", "无")),
                    "无",
                )
                synth = {
                    "id": next_synth_id,
                    "text": f"{c1.get('text', '')}{c2.get('text', '')}",
                    "start": float(c1["start"]),
                    "end": float(c2["end"]),
                    "usable": True,
                    "members": [int(c1["id"]), int(c2["id"])],
                    "hook_strength": max(int(c1.get("hook_strength", 5)), int(c2.get("hook_strength", 5))),
                    "information_gain": round((int(c1.get("information_gain", 5)) + int(c2.get("information_gain", 5))) / 2),
                    "pain_point": pain,
                    "hook_only": True,
                    "parent_candidate_id": int(cand["id"]),
                }
                next_synth_id += 1
                all_by_id[synth["id"]] = synth
                hook_candidates.append(synth)
                seen_member_tuples.add(m_tuple)

    # 兜底：若整条素材没有任何 1.5–4.5s 子句，放宽到 <= 5.0s 的可用子句或正文候选，避免空 Hook 池
    if not hook_candidates:
        for cand in body_candidates:
            if _duration(cand) <= MAX_HOOK_SECONDS + 1e-6:
                hook_candidates.append(cand)
                seen_member_tuples.add(tuple(cand["members"]))
    if not hook_candidates:
        for clause in clauses:
            if clause.get("usable") and _duration(clause) <= MAX_HOOK_SECONDS + 1e-6:
                m_tuple = (int(clause["id"]),)
                if m_tuple in seen_member_tuples:
                    continue
                synth = {
                    "id": next_synth_id,
                    "text": str(clause.get("text") or ""),
                    "start": float(clause["start"]),
                    "end": float(clause["end"]),
                    "usable": True,
                    "members": [int(clause["id"])],
                    "hook_strength": int(clause.get("hook_strength", 5)),
                    "information_gain": int(clause.get("information_gain", 5)),
                    "pain_point": str(clause.get("pain_point") or "无"),
                    "hook_only": True,
                }
                next_synth_id += 1
                all_by_id[synth["id"]] = synth
                hook_candidates.append(synth)
                seen_member_tuples.add(m_tuple)

    # 按钩子强度降序、信息增益降序、时间序排列
    hook_candidates.sort(
        key=lambda c: (-int(c.get("hook_strength", 0)), -int(c.get("information_gain", 0)), float(c["start"]))
    )
    return all_by_id, body_candidates, hook_candidates


def filter_non_standalone_candidates(
    body_candidates: list[dict[str, Any]],
    hook_candidates: list[dict[str, Any]],
    extracted_items: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[int]]:
    """消费 claim_extract 的 standalone 字段，过滤孤立的 standalone=False 残句候选。

    仅允许与原文连续承接的同单元片段保留（多子句连续合并单元，或与同 unit 相邻候选时间连续）。
    任何 standalone=False 的孤立候选也会从 hook_candidates 排除。
    若全部候选均被过滤则安全回退原候选池，不阻断编排。
    """
    if not extracted_items or not body_candidates:
        return body_candidates, hook_candidates, []

    standalone_by_id = {
        int(item["id"]): bool(item.get("standalone", True))
        for item in extracted_items
        if isinstance(item, dict) and isinstance(item.get("id"), int) and not isinstance(item.get("id"), bool)
    }

    sorted_body = sorted(body_candidates, key=lambda c: (float(c["start"]), float(c["end"])))
    contiguous_same_unit_ids: set[int] = set()
    for idx in range(len(sorted_body) - 1):
        prev_c, next_c = sorted_body[idx], sorted_body[idx + 1]
        prev_unit, next_unit = prev_c.get("unit"), next_c.get("unit")
        gap = float(next_c["start"]) - float(prev_c["end"])
        if (prev_unit is not None and prev_unit == next_unit
                and -1e-6 <= gap < DEFAULT_SILENCE_GAP - 1e-9):
            contiguous_same_unit_ids.add(int(prev_c["id"]))
            contiguous_same_unit_ids.add(int(next_c["id"]))

    kept_body: list[dict[str, Any]] = []
    filtered_ids: list[int] = []
    filtered_member_ids: set[int] = set()
    for cand in body_candidates:
        cid = int(cand["id"])
        is_standalone = standalone_by_id.get(cid, True)
        members = [int(m) for m in (cand.get("members") or [cid])]
        is_contiguous_unit = len(members) > 1 or cid in contiguous_same_unit_ids
        if not is_standalone and not is_contiguous_unit:
            filtered_ids.append(cid)
            filtered_member_ids.update(members)
            continue
        kept_body.append(cand)

    if not kept_body:
        return body_candidates, hook_candidates, []

    non_standalone_ids = {cid for cid, ok in standalone_by_id.items() if not ok}
    kept_hooks = [
        h for h in hook_candidates
        if int(h["id"]) not in non_standalone_ids
        and int(h["id"]) not in filtered_ids
        and not set(int(m) for m in (h.get("members") or [h["id"]])).issubset(filtered_member_ids)
    ]
    if not kept_hooks:
        kept_hooks = hook_candidates
    return kept_body, kept_hooks, filtered_ids


def _are_contiguous_rows(left: dict[str, Any], right: dict[str, Any]) -> bool:
    gap = float(right["start"]) - float(left["end"])
    return -1e-6 <= gap < DEFAULT_SILENCE_GAP + 0.2


def audit_order_quality(sections: list[dict[str, Any]],
                        all_by_id: dict[int, dict[str, Any]],
                        main_product: str) -> dict[str, Any]:
    """接入 global_quality.py 检查开头与正文断裂错误（unfinished_condition、dangling_reference 等）。"""
    rows: list[dict[str, Any]] = []
    for section in sections:
        role = section["role"]
        for cid in section["ids"]:
            cand = all_by_id[cid]
            rows.append({
                "id": cid,
                "text": str(cand.get("text") or "").strip(),
                "start": float(cand["start"]),
                "end": float(cand["end"]),
                "role": role,
                "product": main_product,
            })

    report = global_quality.review_copy(rows)
    opening_errors: list[dict[str, Any]] = []
    body_errors: list[dict[str, Any]] = []
    seen_body_keys: set[tuple[int, str]] = set()

    hook_section = sections[0] if sections and sections[0]["role"] == "hook" else None
    hook_text = "".join(
        str(all_by_id[cid].get("text") or "").strip()
        for cid in (hook_section["ids"] if hook_section else [])
    )
    if hook_text:
        if global_quality.LOW_VALUE_OPENING.match(hook_text):
            opening_errors.append({
                "code": "LOW_VALUE_OPENING",
                "detail": f"开头命中低价值寒暄/过渡话术：「{hook_text[:20]}」",
            })
        if global_quality.EMPTY_PRAISE_OPENING.match(hook_text) or is_empty_praise(hook_text):
            opening_errors.append({
                "code": "EMPTY_PRAISE_OPENING",
                "detail": f"开头命中空泛夸赞：「{hook_text[:20]}」",
            })
        if global_quality.SHOUT_OPENING.match(hook_text):
            opening_errors.append({
                "code": "SHOUT_OPENING",
                "detail": f"开头命中叫卖催单话术：「{hook_text[:20]}」",
            })

    def _add_body_error(seg_idx: int, code: str, detail: str) -> None:
        key = (seg_idx, code)
        if key in seen_body_keys or not (0 <= seg_idx < len(rows)):
            return
        seen_body_keys.add(key)
        row = rows[seg_idx]
        body_errors.append({
            "code": code,
            "segment": seg_idx,
            "id": int(row["id"]),
            "role": str(row["role"]),
            "text": row["text"],
            "detail": f"正文第 {seg_idx + 1} 段（ID {row['id']}）{detail}",
        })

    for issue in report.get("issues") or []:
        code = str(issue.get("code") or "")
        level = str(issue.get("level") or "")
        seg = issue.get("segment")
        if seg == 0:
            if code in {"dangling_reference", "unsupported_causality", "unfinished_condition",
                        "dangling_continuation", "unfinished_connector"}:
                opening_errors.append({
                    "code": code,
                    "detail": f"开头存在悬空指代或语义断裂：{issue.get('detail', '')}",
                })
            elif code == "weak_opening_reason" and not opening_errors and report.get("opening_score", 100) < 35:
                opening_errors.append({
                    "code": code,
                    "detail": f"前 3–5 秒缺少明确观看理由（opening_score={report.get('opening_score')}）",
                })
        elif isinstance(seg, int) and seg > 0 and level == "error" and code in _BODY_BLOCKING_ERROR_CODES:
            _add_body_error(seg, code, str(issue.get("detail") or code))

    # 补充非连续剪辑拼接下的正文断裂检查（global_quality 对中段末尾连词及跨段悬空指代不检查时间戳连续性）
    for idx in range(1, len(rows)):
        row = rows[idx]
        text = row["text"]
        prev_row = rows[idx - 1]
        next_row = rows[idx + 1] if idx + 1 < len(rows) else None
        ending = incomplete_ending(text)
        if ending and (next_row is None or not _are_contiguous_rows(row, next_row)):
            _add_body_error(idx, "unfinished_connector", f"末尾悬空连接词「{ending}」且未与下段连续承接")
        if ((_STRONG_BODY_DANGLING_START_RE.match(text) or is_visual_deictic_without_entity(text))
                and not _are_contiguous_rows(prev_row, row)):
            _add_body_error(idx, "dangling_reference", f"存在悬空看画面/指代开头：「{text[:20]}」")

    return {
        "ok": len(opening_errors) == 0 and len(body_errors) == 0,
        "opening_ok": len(opening_errors) == 0,
        "opening_errors": opening_errors,
        "body_errors": body_errors,
        "review": report,
    }


def validate_pro_cut_order_structure(data: dict[str, Any],
                                     all_by_id: dict[int, dict[str, Any]],
                                     *,
                                     excluded_hook_first_ids: set[int] | None = None,
                                     excluded_hook_first_members: set[int] | None = None,
                                     excluded_hook_combos: set[tuple[int, ...]] | None = None,
                                     excluded_hook_member_combos: set[tuple[int, ...]] | None = None,
                                     max_hook_seconds: float = MAX_HOOK_SECONDS,
                                     enforce_hook_history: bool = True,
                                     enforce_max_hook: bool = True
                                     ) -> tuple[str, list[int], float, list[dict[str, Any]], float]:
    """校验爆款精剪 S4 结构、成员无重叠、Hook ≤5.0s 与 Hook 防撞车约束。"""
    main_product = data.get("main_product")
    if not isinstance(main_product, str) or not main_product.strip():
        raise AIReturnError("爆款精剪 S4 返回缺少 main_product")
    raw_sections = data.get("sections")
    if not isinstance(raw_sections, list) or not raw_sections:
        raise AIReturnError("爆款精剪 S4 返回缺少非空 sections")

    sections: list[dict[str, Any]] = []
    flat: list[int] = []
    seen_members: set[int] = set()
    hook_count = 0
    for section in raw_sections:
        if not isinstance(section, dict):
            raise AIReturnError(f"爆款精剪 S4 section 不是对象：{section!r}")
        role = section.get("role")
        if role not in ORDER_SECTION_ROLES:
            raise AIReturnError(f"爆款精剪 S4 section role 非法：{role!r}")
        ids = section.get("ids")
        if not isinstance(ids, list) or not ids:
            raise AIReturnError(f"爆款精剪 S4 section {role} 缺少非空 ids")
        section_ids: list[int] = []
        for cid in ids:
            if not isinstance(cid, int) or isinstance(cid, bool) or cid not in all_by_id:
                raise AIReturnError(f"爆款精剪 S4 sections 含非法/越界 id：{cid!r}")
            cand_members = [int(m) for m in (all_by_id[cid].get("members") or [cid])]
            overlap = seen_members.intersection(cand_members)
            if overlap:
                raise AIReturnError(
                    f"爆款精剪 S4 片段 {cid} 与已选片段存在底层子句重叠 {sorted(overlap)}，禁止同一句话重复出现"
                )
            seen_members.update(cand_members)
            section_ids.append(cid)
        if role == "hook":
            hook_count += 1
        sections.append({"role": role, "ids": section_ids})
        flat.extend(section_ids)

    if len(flat) != len(set(flat)):
        raise AIReturnError("爆款精剪 S4 sections 的 id 有重复")
    if hook_count != 1 or sections[0]["role"] != "hook":
        raise AIReturnError("爆款精剪 S4 必须恰好有一个 hook，且位于第一个 section")
    if any(section["role"] == "cta" for section in sections[:-1]):
        raise AIReturnError("爆款精剪 S4 cta 只能作为最后一个 section")

    ordered_ids = data.get("ordered_ids")
    if not isinstance(ordered_ids, list) or not ordered_ids:
        raise AIReturnError("爆款精剪 S4 返回缺少非空 ordered_ids")
    if ordered_ids != flat:
        raise AIReturnError("爆款精剪 S4 ordered_ids 与 sections 的 ids 拼接不一致")

    hook_ids = sections[0]["ids"]
    hook_duration = round(sum(_duration(all_by_id[cid]) for cid in hook_ids), 3)
    if enforce_max_hook and hook_duration > max_hook_seconds + 1e-6:
        raise AIReturnError(
            f"Hook 总时长为 {hook_duration:.2f}s，超过硬上限 {max_hook_seconds:g}s（目标 2–4s）"
        )

    if enforce_hook_history:
        first_id = hook_ids[0]
        first_members = [int(m) for m in (all_by_id[first_id].get("members") or [first_id])]
        hook_member_tuple = tuple(
            int(m) for cid in hook_ids for m in (all_by_id[cid].get("members") or [cid])
        )
        if (excluded_hook_first_ids and first_id in excluded_hook_first_ids) or (
            excluded_hook_first_members and first_members[0] in excluded_hook_first_members
        ):
            raise AIReturnError(
                f"Hook 首段 {first_id} 已在同素材历史成片中使用过，请更换全新 Hook 避免撞车"
            )
        if (excluded_hook_combos and tuple(hook_ids) in excluded_hook_combos) or (
            excluded_hook_member_combos and hook_member_tuple in excluded_hook_member_combos
        ):
            raise AIReturnError(
                f"Hook 组合 {hook_ids} 已在同素材历史成片中使用过，请更换全新 Hook"
            )

    total = round(sum(_duration(all_by_id[cid]) for cid in flat), 3)
    return main_product.strip(), flat, total, sections, hook_duration


def rectify_hook_from_pool(sections: list[dict[str, Any]],
                           all_by_id: dict[int, dict[str, Any]],
                           active_hook_pool: list[dict[str, Any]],
                           main_product: str,
                           *,
                           max_hook_seconds: float = MAX_HOOK_SECONDS
                           ) -> tuple[list[dict[str, Any]], list[int], bool, str]:
    """当 LLM 多次重试后 Hook 仍超 5s 或命中严重开头问题时，从候选池安全纠偏，绝不放行超长/劣质 Hook。"""
    updated_sections = copy.deepcopy(sections)
    hook_ids = updated_sections[0]["ids"]
    hook_dur = sum(_duration(all_by_id[cid]) for cid in hook_ids)
    quality = audit_order_quality(updated_sections, all_by_id, main_product)
    if hook_dur <= max_hook_seconds + 1e-6 and quality.get("opening_ok", len(quality["opening_errors"]) == 0):
        ordered = [cid for s in updated_sections for cid in s["ids"]]
        return updated_sections, ordered, False, ""

    # 尝试 1：若当前 Hook 多段且删减尾部后满足 <= 5s 且质量合格，优先保留前段
    if len(hook_ids) > 1:
        kept_hook: list[int] = []
        acc = 0.0
        for cid in hook_ids:
            d = _duration(all_by_id[cid])
            if acc + d <= max_hook_seconds + 1e-6:
                kept_hook.append(cid)
                acc += d
        if kept_hook:
            trial = copy.deepcopy(updated_sections)
            trial[0]["ids"] = kept_hook
            trial_q = audit_order_quality(trial, all_by_id, main_product)
            if trial_q.get("opening_ok", len(trial_q["opening_errors"]) == 0):
                ordered = [cid for s in trial for cid in s["ids"]]
                return trial, ordered, True, f"Hook 超时纠偏：裁剪为 {kept_hook}（{acc:.2f}s）"

    # 尝试 2：从 active_hook_pool 选出 <= 5s、质量合格、钩子分最高的候选替换 Hook，并移除正文成员重叠项
    def _candidate_ok(cand: dict[str, Any]) -> bool:
        if _duration(cand) > max_hook_seconds + 1e-6:
            return False
        trial_sections = [{"role": "hook", "ids": [int(cand["id"])]}]
        trial_q = audit_order_quality(trial_sections, all_by_id, main_product)
        return bool(trial_q.get("opening_ok", len(trial_q["opening_errors"]) == 0))

    pool_sorted = sorted(
        active_hook_pool,
        key=lambda c: (-int(c.get("hook_strength", 0)), -int(c.get("information_gain", 0)), float(c["start"])),
    )
    chosen = next((c for c in pool_sorted if _candidate_ok(c)), None)
    if chosen is None:
        chosen = next((c for c in pool_sorted if _duration(c) <= max_hook_seconds + 1e-6), None)
    if chosen is None:
        ordered = [cid for s in updated_sections for cid in s["ids"]]
        return updated_sections, ordered, False, ""

    chosen_id = int(chosen["id"])
    chosen_members = set(int(m) for m in (chosen.get("members") or [chosen_id]))
    new_sections: list[dict[str, Any]] = [{"role": "hook", "ids": [chosen_id]}]
    for sec in updated_sections[1:]:
        kept = [
            cid for cid in sec["ids"]
            if not chosen_members.intersection(int(m) for m in (all_by_id[cid].get("members") or [cid]))
        ]
        if kept:
            new_sections.append({"role": sec["role"], "ids": kept})
    ordered = [cid for s in new_sections for cid in s["ids"]]
    return (
        new_sections,
        ordered,
        True,
        f"Hook 从候选池自动纠偏为 {chosen_id}（{_duration(chosen):.2f}s，避免超长/低质开头）",
    )


def rectify_body_errors(sections: list[dict[str, Any]],
                        all_by_id: dict[int, dict[str, Any]],
                        main_product: str,
                        *,
                        max_passes: int = 3
                        ) -> tuple[list[dict[str, Any]], list[int], list[dict[str, Any]], str]:
    """当 LLM 质量门禁重试后正文仍残留明确断裂错误（如 unfinished_condition / dangling_reference）时，
    执行确定性剔除兜底（永不删除 hook，也不致死循环），防止明显残句进入成片。
    """
    working = copy.deepcopy(sections)
    removed: list[dict[str, Any]] = []
    for _ in range(max(1, max_passes)):
        quality = audit_order_quality(working, all_by_id, main_product)
        body_errs = [err for err in quality.get("body_errors") or [] if err.get("role") != "hook"]
        if not body_errs:
            break
        bad_ids = {int(err["id"]) for err in body_errs}
        err_by_id = {int(err["id"]): err for err in body_errs}
        next_sections: list[dict[str, Any]] = []
        removed_this_pass = False
        for sec in working:
            if sec["role"] == "hook":
                next_sections.append(sec)
                continue
            kept_ids: list[int] = []
            for cid in sec["ids"]:
                if int(cid) in bad_ids:
                    err = err_by_id[int(cid)]
                    removed.append({
                        "id": int(cid),
                        "role": sec["role"],
                        "code": err["code"],
                        "detail": err["detail"],
                        "text": str(all_by_id[cid].get("text") or ""),
                    })
                    removed_this_pass = True
                else:
                    kept_ids.append(cid)
            if kept_ids:
                next_sections.append({"role": sec["role"], "ids": kept_ids})
        working = next_sections
        if not removed_this_pass:
            break

    ordered = [cid for s in working for cid in s["ids"]]
    note = (
        f"正文质量门禁确定性兜底：剔除 {len(removed)} 个断裂/残句片段 {[r['id'] for r in removed]}"
        if removed else ""
    )
    return working, ordered, removed, note
