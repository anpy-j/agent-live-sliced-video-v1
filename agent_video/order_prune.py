# -*- coding: utf-8 -*-
"""S4 编排审校与去水精简（order_prune）。

- 默认 ``protect_hook=True``（保持 V1 兼容语义，不动 Hook）；
- 爆款精剪（``pro_cut``）传入 ``protect_hook=False``：允许对弱 Hook / 啰嗦 Hook 做审校精简，
  同时硬性保证成片始终保留至少 1 段有效 Hook，绝不把开头删空；
- 支持去重/去空泛夸赞/去低信息增益水段，以及总时长硬上限下的非核心段尾部优先安全裁剪。
"""
from __future__ import annotations

import copy
from typing import Any

from .engine.scripts import global_quality


# 非核心段优先裁剪顺序（数字越小越先被裁掉；hook 永不删空）
_TRIM_PRIORITY: dict[str, int] = {
    "cta": 0,
    "styling": 1,
    "proof": 2,
    "scene": 3,
    "selling_point": 4,
    "hook": 99,
}


def _duration(cand: dict[str, Any]) -> float:
    return max(0.0, float(cand["end"]) - float(cand["start"]))


def _is_weak_text(text: str) -> tuple[bool, str]:
    cleaned = str(text or "").strip()
    if not cleaned:
        return True, "空文本"
    if global_quality.LOW_VALUE_OPENING.match(cleaned):
        return True, "低价值寒暄/过渡话术"
    if global_quality.EMPTY_PRAISE_OPENING.match(cleaned):
        return True, "空泛夸赞"
    if global_quality.SHOUT_OPENING.match(cleaned):
        return True, "叫卖催单话术"
    return False, ""


def prune_order(sections: list[dict[str, Any]],
                by_id: dict[int, dict[str, Any]],
                *,
                protect_hook: bool = True,
                max_hook_seconds: float | None = 5.0,
                max_total_seconds: float | None = None,
                body_usage: dict[int, int] | None = None) -> dict[str, Any]:
    """对 S4 编排结果执行审校精简与硬时长上限裁剪。"""
    work_sections = copy.deepcopy(sections)
    removed: list[dict[str, Any]] = []
    usage = body_usage or {}

    def _total_duration() -> float:
        return sum(_duration(by_id[cid]) for s in work_sections for cid in s["ids"])

    # 1) Hook 审校与精简（仅在 protect_hook=False 时启用）
    if not protect_hook and work_sections and work_sections[0].get("role") == "hook":
        hook_ids = list(work_sections[0]["ids"])
        # 1a. 多段 Hook 时，剔除低质/寒暄/空泛夸赞/极低钩子分的水词子段，但至少保留 1 段最强 Hook
        if len(hook_ids) > 1:
            kept: list[int] = []
            for cid in hook_ids:
                cand = by_id[cid]
                weak, reason = _is_weak_text(cand.get("text", ""))
                low_score = ("hook_strength" in cand and int(cand["hook_strength"]) <= 3
                             and int(cand.get("information_gain", 5)) <= 3)
                if weak or low_score:
                    removed.append({
                        "id": cid, "role": "hook",
                        "reason": f"Hook 精简：{reason or '弱钩子水段'}",
                        "text": str(cand.get("text") or ""),
                    })
                else:
                    kept.append(cid)
            if not kept:
                # 绝不把开头删空：回退保留 hook_strength 最高且时长最短的 1 段
                best = max(
                    hook_ids,
                    key=lambda x: (int(by_id[x].get("hook_strength", 0)), -_duration(by_id[x])),
                )
                removed = [r for r in removed if not (r["role"] == "hook" and r["id"] == best)]
                kept = [best]
            hook_ids = kept

        # 1b. Hook 超出 max_hook_seconds 时从尾部安全精简，同时保证保留至少 1 段
        if max_hook_seconds is not None and len(hook_ids) > 1:
            while len(hook_ids) > 1 and sum(_duration(by_id[cid]) for cid in hook_ids) > max_hook_seconds + 1e-6:
                dropped = hook_ids.pop()
                removed.append({
                    "id": dropped, "role": "hook",
                    "reason": f"Hook 超出 {max_hook_seconds:g}s 硬上限，尾部精简",
                    "text": str(by_id[dropped].get("text") or ""),
                })
        work_sections[0]["ids"] = hook_ids

    # 2) 正文去重与去水（近义重复 / 空泛水段 / 低信息增益），不触碰 hook（除非 protect_hook=False 已处理）
    seen_texts: list[str] = []
    for sec in work_sections:
        role = sec.get("role", "")
        if role == "hook":
            for cid in sec["ids"]:
                seen_texts.append(str(by_id[cid].get("text") or ""))
            continue
        kept_ids: list[int] = []
        for cid in sec["ids"]:
            cand = by_id[cid]
            text = str(cand.get("text") or "").strip()
            dup = any(global_quality._near_duplicate(text, old) for old in seen_texts)
            if dup:
                removed.append({"id": cid, "role": role, "reason": "正文近义重复去水", "text": text})
                continue
            weak, weak_reason = _is_weak_text(text)
            if weak and int(cand.get("information_gain", 5)) <= 3:
                removed.append({"id": cid, "role": role, "reason": f"正文去水：{weak_reason}", "text": text})
                continue
            kept_ids.append(cid)
            seen_texts.append(text)
        sec["ids"] = kept_ids

    work_sections = [s for s in work_sections if s["ids"]]

    # 3) 总时长硬上限拦截：按非核心段尾部优先安全裁剪，绝不删空 Hook
    if max_total_seconds is not None:
        while _total_duration() > max_total_seconds + 1e-6:
            # 寻找最可裁剪的候选：(role_priority 升序, 使用次数 降序, information_gain 升序, 位置越靠后越优先裁)
            candidates_to_drop: list[tuple[int, int, int, int, int, int]] = []
            for s_idx, sec in enumerate(work_sections):
                role = sec.get("role", "")
                if role == "hook":
                    continue
                prio = _TRIM_PRIORITY.get(role, 5)
                for i_idx, cid in enumerate(sec["ids"]):
                    cand = by_id[cid]
                    # 元组越小越先被裁掉
                    candidates_to_drop.append((
                        prio,
                        -int(usage.get(cid, 0)),
                        int(cand.get("information_gain", 5)),
                        -s_idx,
                        -i_idx,
                        cid,
                    ))
            if not candidates_to_drop:
                # 仅剩 hook；若 protect_hook=False 且 hook 有多段，可裁尾部但保留至少 1 段
                if (not protect_hook and work_sections
                        and work_sections[0].get("role") == "hook"
                        and len(work_sections[0]["ids"]) > 1):
                    dropped = work_sections[0]["ids"].pop()
                    removed.append({
                        "id": dropped, "role": "hook",
                        "reason": f"总时长超上限 {max_total_seconds:g}s，精简 Hook 尾段",
                        "text": str(by_id[dropped].get("text") or ""),
                    })
                    continue
                break
            candidates_to_drop.sort()
            _, _, _, neg_s, neg_i, drop_cid = candidates_to_drop[0]
            s_idx, i_idx = -neg_s, -neg_i
            drop_role = work_sections[s_idx]["role"]
            work_sections[s_idx]["ids"].pop(i_idx)
            removed.append({
                "id": drop_cid,
                "role": drop_role,
                "reason": f"总时长超过硬上限 {max_total_seconds:g}s，按非核心段尾部优先安全裁剪",
                "text": str(by_id[drop_cid].get("text") or ""),
            })
            work_sections = [s for s in work_sections if s["ids"]]

    ordered_ids = [cid for s in work_sections for cid in s["ids"]]
    total_seconds = round(_total_duration(), 3)
    return {
        "version": 1,
        "protect_hook": bool(protect_hook),
        "max_hook_seconds": max_hook_seconds,
        "max_total_seconds": max_total_seconds,
        "removed": removed,
        "removed_count": len(removed),
        "sections": work_sections,
        "ordered_ids": ordered_ids,
        "total_seconds": total_seconds,
    }
