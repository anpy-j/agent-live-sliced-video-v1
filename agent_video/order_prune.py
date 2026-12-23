"""Opt-in, cached V1 S4.5 pure-subtraction fluff pruner and pro_cut order pruner.

- V1 (`prune`): opt-in, cached S4.5 pure-subtraction fluff pruner; never edits S1/S2/S3 or reorders S4.
- pro_cut (`prune_order`): rule-based S4 pruning with configurable `protect_hook` and hard total-duration cap.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from .ai_fallback import response_check
from .engine.scripts import global_quality
from .pipeline.errors import AIReturnError

VERSION = 1
DEFAULT_MIN_SECONDS = 80
MIN_SECONDS_BOUNDS = (30, 300)

CATEGORIES = (
    "duplicate",
    "empty_praise",
    "filler_transition",
    "incomplete_or_offtopic",
)

CATEGORY_LABELS = {
    "duplicate": "同卖点重复",
    "empty_praise": "空泛夸赞",
    "filler_transition": "水话/看画面过渡",
    "incomplete_or_offtopic": "残句/串商品",
}


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(properties),
    }


PRUNE_SCHEMA: dict[str, Any] = _object({
    "removals": {
        "type": "array",
        "items": _object({
            "id": {"type": "integer", "minimum": 0},
            "category": {"type": "string", "enum": list(CATEGORIES)},
            "priority": {"type": "integer", "minimum": 1, "maximum": 3},
            "reason": {"type": "string"},
        }),
    },
})


def normalize_min_seconds(value: Any) -> int:
    if value is None:
        return DEFAULT_MIN_SECONDS
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("保底时长必须是数字")
    low, high = MIN_SECONDS_BOUNDS
    if value < low or value > high:
        raise ValueError(f"保底时长需在 {low}–{high} 秒之间")
    return int(round(value))


def _duration(candidate: dict[str, Any]) -> float:
    return max(0.0, float(candidate["end"]) - float(candidate["start"]))


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def save_s4_original(workdir: str | Path, payload: dict[str, Any]) -> Path:
    path = Path(workdir) / "plugins" / "order_prune" / "s4_original.json"
    _write(path, payload)
    return path


def load_s4_original(workdir: str | Path) -> dict[str, Any] | None:
    path = Path(workdir) / "plugins" / "order_prune" / "s4_original.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("ordered_ids"), list):
            return data
    except (OSError, ValueError, TypeError):
        pass
    return None


def validate_removals(data: Any, ordered_ids: list[int]) -> list[dict[str, Any]]:
    removals = data.get("removals") if isinstance(data, dict) else None
    if not isinstance(removals, list):
        raise AIReturnError("去水审校返回缺少 removals 数组")
    allowed = set(ordered_ids)
    seen: set[int] = set()
    cleaned: list[dict[str, Any]] = []
    for item in removals:
        if not isinstance(item, dict):
            raise AIReturnError("去水审校条目格式无效")
        cid = item.get("id")
        if type(cid) is not int or cid not in allowed or cid in seen:
            raise AIReturnError(f"去水审校包含非法或重复 ID：{cid!r}")
        category = item.get("category")
        if category not in CATEGORIES:
            raise AIReturnError(f"去水审校分类无效：{category!r}")
        priority = item.get("priority")
        if type(priority) is not int or priority not in (1, 2, 3):
            raise AIReturnError(f"去水审校优先级无效：{priority!r}")
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise AIReturnError(f"去水审校条目 {cid} 缺少理由")
        seen.add(cid)
        cleaned.append({
            "id": cid,
            "category": category,
            "priority": priority,
            "reason": reason.strip(),
        })
    return cleaned


def apply_removals(
    ordered_items: list[dict[str, Any]],
    sections: list[dict[str, Any]],
    removals: list[dict[str, Any]],
    min_seconds: float,
) -> dict[str, Any]:
    """Apply pure subtraction with hard hook protection and min-duration floor."""
    by_id = {item["id"]: item for item in ordered_items}
    index_of = {item["id"]: idx for idx, item in enumerate(ordered_items)}
    before_seconds = round(sum(float(item["seconds"]) for item in ordered_items), 3)

    protected: list[dict[str, Any]] = []
    eligible: list[dict[str, Any]] = []
    for entry in removals:
        item = by_id[entry["id"]]
        enriched = {
            **entry,
            "category_label": CATEGORY_LABELS.get(entry["category"], entry["category"]),
            "role": item["role"],
            "seconds": item["seconds"],
            "text": item["text"],
        }
        if item["role"] == "hook":
            protected.append({**enriched, "guard": "hook_protected", "guard_label": "保护开头 Hook"})
            continue
        eligible.append(enriched)

    # Highest-confidence fluff first; within same priority, prune later repeats before earlier intros.
    eligible.sort(key=lambda e: (e["priority"], -index_of[e["id"]]))

    remaining_seconds = before_seconds
    remaining_count = len(ordered_items)
    applied: list[dict[str, Any]] = []
    removed_ids: set[int] = set()

    for entry in eligible:
        sec = float(entry["seconds"])
        if remaining_count <= 1 or remaining_seconds - sec < float(min_seconds) - 1e-9:
            protected.append({
                **entry,
                "guard": "min_seconds_floor",
                "guard_label": f"触及保底时长（{int(round(min_seconds))}s）",
            })
            continue
        removed_ids.add(entry["id"])
        applied.append(entry)
        remaining_seconds = round(max(0.0, remaining_seconds - sec), 3)
        remaining_count -= 1

    applied.sort(key=lambda e: index_of[e["id"]])
    protected.sort(key=lambda e: index_of[e["id"]])

    kept_ids = [item["id"] for item in ordered_items if item["id"] not in removed_ids]
    kept_sections: list[dict[str, Any]] = []
    for sec in sections:
        sec_ids = [cid for cid in sec.get("ids", []) if cid not in removed_ids]
        if sec_ids:
            kept_sections.append({"role": sec["role"], "ids": sec_ids})

    return {
        "kept_ids": kept_ids,
        "kept_sections": kept_sections,
        "removed": applied,
        "protected": protected,
        "before_count": len(ordered_items),
        "after_count": len(kept_ids),
        "before_seconds": before_seconds,
        "after_seconds": remaining_seconds,
        "removed_seconds": round(before_seconds - remaining_seconds, 3),
    }


def _build_prompt(
    ordered_items: list[dict[str, Any]],
    main_product: str,
    min_seconds: int,
    before_seconds: float,
) -> str:
    return (
        "直接分析，不调用外部工具或执行命令行。若平台要求通过 StructuredOutput "
        "提交结构化结果，必须调用该提交工具；它不属于上述禁止的外部工具。\n"
        f"你是女装直播切片的「去水审校员」，正在对主商品「{main_product}」的 S4 成片脚本做纯减法审校。\n"
        f"当前成片共 {len(ordered_items)} 段、总时长 {before_seconds:.1f} 秒；"
        f"程序会强制保留至少 {min_seconds} 秒（留出人工删画面废片的余量），你只需标出确实属于水分的段 ID。\n"
        "只做减法：不改写文字、不重排顺序、不新增片段。\n"
        "重点删除以下四类水分：\n"
        "1) duplicate（同卖点重复）：前面已经讲清的材质/版型/工艺/痛点/搭配，后面换句话车轱辘重复；"
        "保留表达最完整、具体的一两段，把多余重复段标为删除。\n"
        "2) empty_praise（空泛夸赞）：没有具体面料、版型、工艺或对比支撑的纯夸口号"
        "（如「真的太好看了」「很时髦的感觉」「实打实口碑堆出来」「氛围感拉满」）。\n"
        "3) filler_transition（水话/看画面过渡）：纯看画面指令、动作预告或回弹幕拉扯"
        "（如「看看这软度」「我现在穿给你们感受一下」「领口大不大还好吧」）。\n"
        "4) incomplete_or_offtopic（残句/串商品）：没说完的半截句，或明显主推其他商品的句子。\n"
        "硬性保护规则：\n"
        "- 禁止删除 role=hook 的开头段；\n"
        "- 如果某段是紧邻下一段的前提或承接，不要破坏上下文连贯性；\n"
        "- 优先给最明显该删的重复/残句/串商品标 priority=1，较明显空夸/水话标 priority=2，次要可删标 priority=3；\n"
        "- 如果全片已经很紧凑没有明显水分，返回空的 removals 数组。\n\n"
        f"当前成片分段（按播放顺序，JSON）：\n{json.dumps(ordered_items, ensure_ascii=False)}"
    )


def _cached(path: Path, fingerprint: str, ordered_ids: list[int]) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("fingerprint") != fingerprint:
            return None
        if not isinstance(data.get("kept_ids"), list) or not data["kept_ids"]:
            return None
        allowed = set(ordered_ids)
        if any(type(cid) is not int or cid not in allowed for cid in data["kept_ids"]):
            return None
        return data
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def prune(
    candidates: list[dict[str, Any]],
    ordered_ids: list[int],
    sections: list[dict[str, Any]],
    main_product: str,
    workdir: str | Path,
    model: str,
    timeout: int,
    call: Any,
    emit: Any,
    config: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Run S4.5 pure subtraction; disabled returns None before any I/O or AI calls."""
    if not config or not config.get("enabled"):
        return None

    min_seconds = normalize_min_seconds(config.get("min_seconds"))
    by_id = {c["id"]: c for c in candidates}
    role_map = {
        cid: sec["role"]
        for sec in sections
        for cid in sec.get("ids", [])
    }
    ordered_items = [
        {
            "id": cid,
            "role": role_map.get(cid, "selling_point"),
            "seconds": round(_duration(by_id[cid]), 2),
            "text": str(by_id[cid].get("text") or ""),
        }
        for cid in ordered_ids
    ]
    before_seconds = round(sum(float(item["seconds"]) for item in ordered_items), 3)
    non_hook_count = sum(1 for item in ordered_items if item["role"] != "hook")

    folder = Path(workdir) / "plugins" / "order_prune"
    prune_path = folder / "prune.json"

    fingerprint = hashlib.sha256(json.dumps({
        "version": VERSION,
        "model": model,
        "ai_configuration": {
            key: os.environ.get(key, "") for key in (
                "PIPELINE_AI_ENGINE", "PIPELINE_AI_PROVIDER", "PIPELINE_AI_MODEL",
                "PIPELINE_AI_FALLBACKS", "LIVE_CUT_API_BASE_URL", "TYPESAFE_BASE_URL",
            )
        },
        "main_product": main_product,
        "min_seconds": min_seconds,
        "items": ordered_items,
    }, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    emit("order_prune", "start", f"通读 S4 成片（{len(ordered_items)} 段 / {before_seconds:.1f}s），执行纯减法去水（保底 {min_seconds}s）")

    cached = _cached(prune_path, fingerprint, ordered_ids)
    if cached is not None:
        report = {**cached, "ai_calls": 0}
        emit(
            "order_prune",
            "done",
            f"删水 {len(report['removed'])} 段（-{report['removed_seconds']:.1f}s），"
            f"保留 {report['after_count']} 段共 {report['after_seconds']:.1f}s（复用缓存）",
        )
        return report

    if before_seconds <= float(min_seconds) + 1e-9 or len(ordered_items) <= 1 or non_hook_count == 0:
        applied = apply_removals(ordered_items, sections, [], min_seconds)
        report = {
            "version": VERSION,
            "fingerprint": fingerprint,
            "main_product": main_product,
            "min_seconds": min_seconds,
            "s4_original_ordered_ids": list(ordered_ids),
            "s4_original_total_seconds": before_seconds,
            "skipped": True,
            "skip_reason": "成片时长已不高于保底时长或无可删非开头段，保留全部片段",
            "elapsed_seconds": 0.0,
            "ai_calls": 0,
            **applied,
        }
        _write(prune_path, report)
        emit(
            "order_prune",
            "done",
            f"总时长 {before_seconds:.1f}s 未超过保底 {min_seconds}s，保留全部 {len(ordered_items)} 段",
        )
        return report

    started = time.monotonic()
    prompt = _build_prompt(ordered_items, main_product, min_seconds, before_seconds)
    with response_check(lambda data: validate_removals(data, ordered_ids)):
        raw = call(model, prompt, PRUNE_SCHEMA, timeout)
    removals = validate_removals(raw, ordered_ids)
    applied = apply_removals(ordered_items, sections, removals, min_seconds)
    report = {
        "version": VERSION,
        "fingerprint": fingerprint,
        "main_product": main_product,
        "min_seconds": min_seconds,
        "s4_original_ordered_ids": list(ordered_ids),
        "s4_original_total_seconds": before_seconds,
        "skipped": False,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "ai_calls": 1,
        **applied,
    }
    _write(prune_path, report)
    emit(
        "order_prune",
        "done",
        f"删水 {len(report['removed'])} 段（-{report['removed_seconds']:.1f}s），"
        f"保留 {report['after_count']} 段共 {report['after_seconds']:.1f}s（保底 {min_seconds}s）",
    )
    return report


# ---------------------------------------------------------------------------
# 爆款精剪（pro_cut）S4 规则审校与硬时长上限裁剪（prune_order）
# ---------------------------------------------------------------------------

# 非核心段优先裁剪顺序（数字越小越先被裁掉；hook 永不删空）
_TRIM_PRIORITY: dict[str, int] = {
    "cta": 0,
    "styling": 1,
    "proof": 2,
    "scene": 3,
    "selling_point": 4,
    "hook": 99,
}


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
                body_usage: dict[int, int] | None = None,
                dedup_groups: list[dict[str, Any]] | None = None) -> dict[str, Any]:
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

    # 2) 正文去重与去水（同卖点语义组冗余 / 近义重复 / 空泛水段 / 低信息增益），不触碰 hook（除非 protect_hook=False 已处理）
    id_to_group: dict[int, tuple[int, str]] = {}
    for g_idx, group in enumerate(dedup_groups or []):
        g_name = str(group.get("name") or f"group-{g_idx}")
        for gid in group.get("ids") or []:
            id_to_group[int(gid)] = (g_idx, g_name)
    seen_groups: set[int] = set()
    seen_texts: list[str] = []
    for sec in work_sections:
        role = sec.get("role", "")
        if role == "hook":
            for cid in sec["ids"]:
                seen_texts.append(str(by_id[cid].get("text") or ""))
                if int(cid) in id_to_group:
                    seen_groups.add(id_to_group[int(cid)][0])
            continue
        kept_ids: list[int] = []
        for cid in sec["ids"]:
            cand = by_id[cid]
            text = str(cand.get("text") or "").strip()
            group_info = id_to_group.get(int(cid))
            if group_info is not None and group_info[0] in seen_groups:
                removed.append({
                    "id": cid, "role": role,
                    "reason": f"同卖点语义组冗余去水（{group_info[1]}）",
                    "text": text,
                })
                continue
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
            if group_info is not None:
                seen_groups.add(group_info[0])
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
