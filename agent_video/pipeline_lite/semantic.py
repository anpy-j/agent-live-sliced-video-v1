# -*- coding: utf-8 -*-
"""pipeline_lite 语义编排模块：去杂底稿（保原序）、直发成片（叙事重排）与字幕同音错字校对。"""
from __future__ import annotations

import copy
import json
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from agent_video.ai import (
    AntigravityCli,
    CodexCli,
    DEFAULT_AI_TIMEOUT_SECONDS,
    OpenCodeCli,
    WorkBuddyCli,
    _workbuddy_cli_entries,
)

from .models import LiteClause

LlmJsonFn = Callable[[str, dict[str, Any]], dict[str, Any]]

_PROVIDERS = {
    "workbuddy": WorkBuddyCli,
    "codex": CodexCli,
    "opencode": OpenCodeCli,
    "antigravity": AntigravityCli,
}
_PROVIDER_ORDER = ("workbuddy", "codex", "opencode", "antigravity")
_HARD_DROP_KEYWORDS = (
    "交易", "报价", "价格", "折扣", "尺码", "库存", "加单", "发货", "串品",
    "复刻", "大牌", "违禁", "合规", "场控", "灯牌", "评论", "链接", "催单",
    "原版", "大货", "打版", "品牌定制", "慎拍",
)
DEFAULT_CLEAN_BATCH_SIZE = 240
DEFAULT_CLEAN_WORKERS = 3
STORY_TWO_STAGE_MIN_CLAUSES = 450
STORY_TWO_STAGE_MIN_CHARS = 16000
STORY_DISTILL_BATCH_SIZE = 200
STORY_DISTILL_WORKERS = 3

# 女装高频明确 ASR 同音错词表（仅做语义理解提示与字幕纠错，绝不修改任何时间戳）
_FASHION_ASR_HOMOPHONE_MAP: tuple[tuple[str, str], ...] = (
    ("穿进装备", "穿进专柜"),
    ("进装备", "进专柜"),
    ("装备毫无压力", "专柜毫无压力"),
    ("装备无压力", "专柜无压力"),
    ("30公米", "30姆米"),
    ("三十公米", "三十姆米"),
    ("22公米", "22姆米"),
    ("19公米", "19姆米"),
    ("秤衫", "衬衫"),
    ("无绣", "无袖"),
    ("雷丝", "蕾丝"),
    ("鱼皮半裙", "鱼尾半裙"),
    ("鱼皮裙", "鱼尾裙"),
    ("末兰底", "莫兰迪"),
    ("金房羊毛", "精纺羊毛"),
)


def normalize_fashion_asr_homophones(text: str) -> str:
    """修正女装领域高置信度 ASR 同音错词（不改语序与时间戳，用于编导语义理解与字幕校对兜底）。"""
    out = _to_simplified(str(text or ""))
    for wrong, right in _FASHION_ASR_HOMOPHONE_MAP:
        if wrong in out:
            out = out.replace(wrong, right)
    return out

CLEAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "main_product": {"type": "string", "minLength": 1},
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "integer", "minimum": 0},
                    "keep": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["id", "keep", "reason"],
            },
        },
    },
    "required": ["main_product", "decisions"],
}

DISTILL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "main_product": {"type": "string", "minLength": 1},
        "hook_ids": {
            "type": "array",
            "items": {"type": "integer", "minimum": 0},
        },
        "keep_ids": {
            "type": "array",
            "items": {"type": "integer", "minimum": 0},
        },
    },
    "required": ["main_product", "hook_ids", "keep_ids"],
}

STORY_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "main_product": {"type": "string", "minLength": 1},
        "sections": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "role": {
                        "type": "string",
                        "enum": ["hook", "selling_point", "proof", "styling", "closing"],
                    },
                    "ids": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"type": "integer", "minimum": 0},
                    },
                },
                "required": ["role", "ids"],
            },
        },
        "ordered_ids": {
            "type": "array",
            "minItems": 1,
            "items": {"type": "integer", "minimum": 0},
        },
    },
    "required": ["main_product", "sections", "ordered_ids"],
}

PROOFREAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "corrections": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "integer", "minimum": 0},
                    "corrected": {"type": "string"},
                },
                "required": ["id", "corrected"],
            },
        },
    },
    "required": ["corrections"],
}


def _find_provider_executable(provider_id: str) -> str:
    if provider_id == "workbuddy":
        for entry in _workbuddy_cli_entries():
            if entry.is_file():
                return str(entry)
    which_map = {
        "workbuddy": "codebuddy",
        "codex": "codex",
        "opencode": "opencode",
        "antigravity": "agy",
    }
    found = shutil.which(which_map.get(provider_id, provider_id))
    if found:
        return found
    if provider_id == "codex" and sys.platform == "win32":
        cand = Path.home() / "AppData" / "Roaming" / "npm" / "codex.cmd"
        if cand.is_file():
            return str(cand)
    return ""


def _resolve_cli_provider(provider: str | None = None) -> tuple[str, Any]:
    req = (provider or os.environ.get("PIPELINE_AI_PROVIDER") or "auto").strip().lower()
    candidates = [req] if req and req != "auto" else list(_PROVIDER_ORDER)
    for pid in candidates:
        cls = _PROVIDERS.get(pid)
        if not cls:
            continue
        exe = _find_provider_executable(pid)
        if exe and Path(exe).is_file():
            return pid, cls(Path(exe))
    raise RuntimeError(f"未找到可用的 AI 文本提供方（请求：{req}）")


def invoke_llm_json(
    prompt: str,
    schema: dict[str, Any],
    *,
    llm_fn: LlmJsonFn | None = None,
    provider: str | None = None,
    model: str | None = None,
    cwd: Path | None = None,
    timeout: int = DEFAULT_AI_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """统一 JSON 结构化 LLM 调用入口；支持注入 llm_fn 供单测使用。"""
    if llm_fn is not None:
        result = llm_fn(prompt, schema)
        if not isinstance(result, dict):
            raise ValueError("llm_fn 必须返回 dict")
        return result

    _, cli = _resolve_cli_provider(provider)
    chosen_model = (model or os.environ.get("PIPELINE_AI_MODEL") or "").strip()
    if not chosen_model:
        choices = cli.models()
        chosen_model = choices[0][0] if choices else "auto"
    resp = cli.generate_json(
        model=chosen_model,
        prompt=prompt,
        schema=schema,
        cwd=Path(cwd or Path.cwd()).resolve(),
        timeout=timeout,
    )
    data = resp.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("AI 模型未返回合法 JSON 对象")
    return data


def _to_simplified(text: str) -> str:
    from .publish_gate import to_simplified

    return to_simplified(text)


def _deterministic_hard_block_map(
    clauses: list[LiteClause],
    *,
    profile_path: Path | None = None,
    vocab_rules_path: Path | None = None,
) -> dict[int, str]:
    """调用 publish_gate 确定性硬合规层做上游预筛/后置兜底，并联动同 split_from 句组。"""
    from .publish_gate import run_deterministic_gate

    if not clauses:
        return {}
    det = run_deterministic_gate(
        clauses,
        profile_path=profile_path,
        vocab_rules_path=vocab_rules_path,
    )
    reasons_by_id: dict[int, str] = {}
    for hit in det.get("hits") or []:
        cid = int(hit["clause_id"])
        reasons_by_id.setdefault(cid, f"确定性合规拦截({hit.get('type')}:{hit.get('match')})")

    if not reasons_by_id:
        return {}

    # 联动同 split_from 句组整句剔除，避免出现残缺半句
    groups: dict[int, list[int]] = {}
    for c in clauses:
        if c.split_from is not None:
            groups.setdefault(c.split_from, []).append(c.id)
    for _, members in groups.items():
        if any(cid in reasons_by_id for cid in members):
            shared_reason = next(reasons_by_id[cid] for cid in members if cid in reasons_by_id)
            for cid in members:
                reasons_by_id.setdefault(cid, f"同句组联动剔除：{shared_reason}")
    return reasons_by_id


def _format_clause_lines(
    clauses: list[LiteClause],
    *,
    hook_ids: set[int] | None = None,
) -> str:
    lines: list[str] = []
    hooks = hook_ids or set()
    for c in clauses:
        grp = f" [句组S{c.split_from}]" if c.split_from is not None else ""
        hk = " [王炸Hook候选]" if c.id in hooks else ""
        dur = max(0.0, c.end - c.start)
        simp_txt = _to_simplified(c.display_text)
        norm_txt = normalize_fashion_asr_homophones(simp_txt)
        asr_hint = f" [ASR同音参考:{norm_txt}]" if norm_txt != simp_txt else ""
        lines.append(
            f"[{c.id}] ({c.start:.1f}s-{c.end:.1f}s, {dur:.1f}s){grp}{hk} {simp_txt}{asr_hint}"
        )
    return "\n".join(lines)


def _chunk_clauses_preserving_groups(
    clauses: list[LiteClause],
    batch_size: int,
) -> list[list[LiteClause]]:
    """按 batch_size 切分去杂批次，且不把同一 split_from 句组拆到两个批次。"""
    if not clauses:
        return []
    limit = max(1, int(batch_size))
    batches: list[list[LiteClause]] = []
    cur: list[LiteClause] = []
    for idx, c in enumerate(clauses):
        cur.append(c)
        if len(cur) >= limit:
            next_c = clauses[idx + 1] if idx + 1 < len(clauses) else None
            same_group_as_next = (
                next_c is not None
                and c.split_from is not None
                and next_c.split_from == c.split_from
            )
            if not same_group_as_next:
                batches.append(cur)
                cur = []
    if cur:
        batches.append(cur)
    return batches


def _enforce_clean_sentence_integrity(
    clauses: list[LiteClause],
    decisions: dict[int, tuple[bool, str]],
) -> dict[int, tuple[bool, str]]:
    """完整句保护：同 split_from 句组必须同留或同删，防止半截句。"""
    groups: dict[int, list[int]] = {}
    for c in clauses:
        if c.split_from is not None:
            groups.setdefault(c.split_from, []).append(c.id)

    adjusted = dict(decisions)
    for _, member_ids in groups.items():
        if len(member_ids) < 2:
            continue
        states = [adjusted.get(cid, (False, "")) for cid in member_ids]
        keeps = [s[0] for s in states]
        if all(keeps) or not any(keeps):
            continue
        has_hard_drop = any(
            (not keep) and any(k in reason for k in _HARD_DROP_KEYWORDS)
            for keep, reason in states
        )
        if has_hard_drop:
            for cid in member_ids:
                _, orig_reason = adjusted.get(cid, (False, ""))
                adjusted[cid] = (False, orig_reason or "同句组含违规或交易废话，整句联动剔除")
        else:
            keep_group = sum(1 for k in keeps if k) * 2 >= len(keeps)
            for cid in member_ids:
                _, orig_reason = adjusted.get(cid, (keep_group, ""))
                adjusted[cid] = (
                    keep_group,
                    orig_reason or ("同句组完整句保护保留" if keep_group else "同句组完整句保护剔除"),
                )
    return adjusted


def _build_clean_prompt(batch: list[LiteClause], *, product_hint: str) -> str:
    hint_line = f"主品提示：{product_hint}\n" if product_hint else ""
    return (
        "你是高端女装短视频剪辑编导，请对以下按时间顺序排列的口播子句做【单轮语义去杂】，生成干净底稿。\n"
        f"{hint_line}"
        "【硬性原则】\n"
        "1. 先锁定唯一主品（main_product），剔除一切串品（非主品的其他衣物单独介绍）。\n"
        "2. 必须剔除：报价/折扣/尺码/库存/加单/发货期/慎拍/原版大货对比/品牌定制/复刻/大牌擦边、纯场控互动（灯牌/音乐/念评论/吐槽主图）、"
        "ASR 同音错字隐藏的交易废话（如 设置品/替余亮/二摄电）、无信息增量的纯口水复读。\n"
        "3. 保留全部高价值主品卖点、痛点、工艺、版型、上身穿搭、场景描述（允许正常女装通用词如小香风/莫兰迪/高奢感/出口级别/奥地利钻/身高体重臀围描述）。\n"
        "4. 严格完整句保护：带相同 [句组S*] 标记的相邻半句必须同留或同删，严禁只留半句。\n"
        "5. 绝对保持原时间线顺序，只对每条 id 给出 keep(true/false) 与简短 reason。\n\n"
        f"子句清单：\n{_format_clause_lines(batch)}"
    )


def run_semantic_clean(
    clauses: list[LiteClause],
    *,
    product_hint: str = "",
    batch_size: int = DEFAULT_CLEAN_BATCH_SIZE,
    max_workers: int = DEFAULT_CLEAN_WORKERS,
    llm_fn: LlmJsonFn | None = None,
    provider: str | None = None,
    model: str | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """模式 A（AI 去杂底稿）：上游确定性合规预筛 + 大批次并发语义去杂，100% 保持原时间线顺序。"""
    if not clauses:
        return {"main_product": product_hint or "", "kept_clauses": [], "dropped_clauses": [], "decisions": {}}

    # 1. 上游确定性硬合规预筛（含原版/大货/品牌定制/慎拍/报价/尺码/场控，同时严格尊重白名单）
    pre_blocked = _deterministic_hard_block_map(clauses)
    eligible = [c for c in clauses if c.id not in pre_blocked]

    raw_decisions: dict[int, tuple[bool, str]] = {
        cid: (False, reason) for cid, reason in pre_blocked.items()
    }
    main_product = (product_hint or "").strip()

    batches = _chunk_clauses_preserving_groups(eligible, batch_size=batch_size)
    if batches:
        def _run_batch(batch: list[LiteClause], hint: str) -> dict[str, Any]:
            prompt = _build_clean_prompt(batch, product_hint=hint)
            return invoke_llm_json(
                prompt,
                CLEAN_SCHEMA,
                llm_fn=llm_fn,
                provider=provider,
                model=model,
                cwd=cwd,
            )

        batch_results: list[dict[str, Any]] = []
        if len(batches) == 1:
            batch_results.append(_run_batch(batches[0], main_product))
        elif llm_fn is not None or max_workers <= 1:
            # 单测或显式串行：按顺序跑批次，首批锁定 main_product
            for batch in batches:
                res = _run_batch(batch, main_product)
                if not main_product and res.get("main_product"):
                    main_product = str(res["main_product"]).strip()
                batch_results.append(res)
        else:
            # 若无主品提示，先跑首批锁定主品；有提示时直接并发全部批次提速
            start_idx = 0
            if not main_product:
                first_res = _run_batch(batches[0], "")
                batch_results.append(first_res)
                main_product = str(first_res.get("main_product") or "").strip()
                start_idx = 1
            rem = batches[start_idx:]
            if rem:
                workers = max(1, min(int(max_workers), len(rem)))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futs = [pool.submit(_run_batch, b, main_product) for b in rem]
                    for fut in futs:
                        batch_results.append(fut.result())

        for data in batch_results:
            if not main_product and data.get("main_product"):
                main_product = str(data.get("main_product") or "").strip()
            for item in data.get("decisions") or []:
                if not isinstance(item, dict) or "id" not in item:
                    continue
                cid = int(item["id"])
                if cid in pre_blocked:
                    continue
                raw_decisions[cid] = (bool(item.get("keep")), str(item.get("reason") or ""))

    main_product = main_product or product_hint or "主推女装"
    decisions = _enforce_clean_sentence_integrity(clauses, raw_decisions)

    kept: list[LiteClause] = []
    dropped: list[LiteClause] = []
    # 100% 严格按原始 clauses 顺序输出，绝不乱排；同步繁转简保证输出底稿 100% 简体
    for clause in clauses:
        cloned = copy.deepcopy(clause)
        simp = _to_simplified(cloned.display_text).strip()
        if simp and simp != cloned.display_text:
            cloned.corrected_text = simp
        keep, reason = decisions.get(clause.id, (False, "未在模型决策中保留"))
        if clause.id in pre_blocked:
            keep = False
            reason = pre_blocked[clause.id]
        cloned.usable = keep
        cloned.reason = reason
        if keep:
            cloned.order = len(kept)
            kept.append(cloned)
        else:
            cloned.order = None
            dropped.append(cloned)

    # 后置确定性合规兜底
    post_blocked = _deterministic_hard_block_map(kept)
    if post_blocked:
        final_kept: list[LiteClause] = []
        for c in kept:
            if c.id in post_blocked:
                c.usable = False
                c.order = None
                c.reason = post_blocked[c.id]
                decisions[c.id] = (False, post_blocked[c.id])
                dropped.append(c)
            else:
                c.order = len(final_kept)
                final_kept.append(c)
        kept = final_kept

    return {
        "main_product": main_product,
        "kept_clauses": kept,
        "dropped_clauses": dropped,
        "decisions": {cid: {"keep": k, "reason": r} for cid, (k, r) in decisions.items()},
        "pre_blocked_count": len(pre_blocked),
        "batch_count": len(batches),
    }


def _expand_story_sentence_groups(
    ordered_ids: list[int],
    clauses: list[LiteClause],
) -> list[int]:
    """在叙事重排结果中补全被拆散的同句组半句，避免半截句进入成片。"""
    by_id = {c.id: c for c in clauses}
    groups: dict[int, list[int]] = {}
    for c in clauses:
        if c.split_from is not None:
            groups.setdefault(c.split_from, []).append(c.id)

    expanded: list[int] = []
    seen: set[int] = set()
    for cid in ordered_ids:
        if cid not in by_id or cid in seen:
            continue
        grp = by_id[cid].split_from
        if grp is not None and len(groups.get(grp, [])) > 1:
            for member_id in groups[grp]:
                if member_id not in seen:
                    seen.add(member_id)
                    expanded.append(member_id)
        else:
            seen.add(cid)
            expanded.append(cid)
    return expanded


def _build_distill_prompt(batch: list[LiteClause], *, product_hint: str, batch_idx: int, total_batches: int) -> str:
    hint_line = f"主品提示：{product_hint}\n" if product_hint else ""
    return (
        f"你是顶级抖音高端女装带货短视频提纯编导（分块精筛第 {batch_idx}/{total_batches} 块）。\n"
        f"{hint_line}"
        "本阶段目标：从长直播口播片段中快速提纯高价值带货句，彻底解决长上下文淹没问题，为下一阶段【抖音女装爆款五幕结构重排】准备高密度精华候选池。\n"
        "【请严格完成两件事】\n"
        "1. hook_ids（必须专门捞出并全部保留本块内所有王炸 Hook 候选句，宁可多留几句给总编导挑，绝不能漏掉任何金句）：\n"
        "   - 高情绪氛围定调与强场景切入句（一秒种草高级感、显贵、法式/老钱/千金氛围，或「要参加公司年会/商务场合/聚会吗」这类高共鸣场景提问开场）；\n"
        "   - 痛点反差击穿句（直击女生担心的显胖/扎/透/显老/鼓包/显壮并瞬间反转）；\n"
        "   - 显瘦显腿长/视觉实证句（如「1米8大长腿」「穿完薄一圈」「腰细一截」等具象画面冲击）；\n"
        "   - 高端工艺/专柜级背书句（如「穿进专柜毫无压力」「如果蕾丝有等级给到夯」「这不是普通的蕾丝衬衫它是丝绒蕾丝」等硬核信任钩子；注意结合 [ASR同音参考:...] 识别被语音错识的专柜/面料金句，绝不漏捞！）。\n"
        "2. keep_ids（本块内所有高价值主品带货句，按原顺序返回 id）：\n"
        "   - 痛点解决、面料材质与版型核心卖点、工艺细节实证、上身效果佐证、多场景穿搭（单穿/叠穿/季节）与配色区分、干脆温暖的情绪收尾。\n"
        "【坚决踢除】\n"
        "- 纯直播互动、拍链接、报价格/尺码/库存/加单/催单/发货期、串品介绍、无信息增量的唠嗑铺垫与车轱辘复读。\n"
        "- 带相同 [句组S*] 标记的半句必须同留或同删，严禁只留半句。\n\n"
        f"本块子句清单：\n{_format_clause_lines(batch)}"
    )


def _distill_story_candidates(
    eligible: list[LiteClause],
    *,
    product_hint: str = "",
    batch_size: int = STORY_DISTILL_BATCH_SIZE,
    max_workers: int = STORY_DISTILL_WORKERS,
    llm_fn: LlmJsonFn | None = None,
    provider: str | None = None,
    model: str | None = None,
    cwd: Path | None = None,
) -> tuple[str, list[LiteClause], list[int], int]:
    """阶段 A：长直播分块提纯高价值带货句，并专门捞出保留所有王炸 Hook 候选。"""
    batches = _chunk_clauses_preserving_groups(eligible, batch_size=batch_size)
    if not batches:
        return product_hint or "主推女装", [], [], 0

    main_product = (product_hint or "").strip()
    total_batches = len(batches)

    def _run_batch(idx: int, batch: list[LiteClause], hint: str) -> dict[str, Any]:
        prompt = _build_distill_prompt(batch, product_hint=hint, batch_idx=idx + 1, total_batches=total_batches)
        return invoke_llm_json(
            prompt,
            DISTILL_SCHEMA,
            llm_fn=llm_fn,
            provider=provider,
            model=model,
            cwd=cwd,
        )

    batch_results: list[dict[str, Any]] = []
    if total_batches == 1:
        batch_results.append(_run_batch(0, batches[0], main_product))
    elif llm_fn is not None or max_workers <= 1:
        for idx, batch in enumerate(batches):
            res = _run_batch(idx, batch, main_product)
            if not main_product and res.get("main_product"):
                main_product = str(res["main_product"]).strip()
            batch_results.append(res)
    else:
        start_idx = 0
        if not main_product:
            first_res = _run_batch(0, batches[0], "")
            batch_results.append(first_res)
            main_product = str(first_res.get("main_product") or "").strip()
            start_idx = 1
        rem = list(enumerate(batches[start_idx:], start=start_idx))
        if rem:
            workers = max(1, min(int(max_workers), len(rem)))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [pool.submit(_run_batch, idx, b, main_product) for idx, b in rem]
                for fut in futs:
                    batch_results.append(fut.result())

    valid_ids = {c.id for c in eligible}
    hook_id_set: set[int] = set()
    keep_id_set: set[int] = set()
    for data in batch_results:
        if not main_product and data.get("main_product"):
            main_product = str(data.get("main_product") or "").strip()
        for raw_cid in data.get("hook_ids") or []:
            try:
                cid = int(raw_cid)
            except (TypeError, ValueError):
                continue
            if cid in valid_ids:
                hook_id_set.add(cid)
                keep_id_set.add(cid)
        for raw_cid in data.get("keep_ids") or []:
            try:
                cid = int(raw_cid)
            except (TypeError, ValueError):
                continue
            if cid in valid_ids:
                keep_id_set.add(cid)

    # 完整句组联动补齐，确保进入阶段 B 的候选池无残缺半句
    groups: dict[int, list[int]] = {}
    for c in eligible:
        if c.split_from is not None:
            groups.setdefault(c.split_from, []).append(c.id)
    for members in groups.values():
        if any(cid in hook_id_set for cid in members):
            hook_id_set.update(members)
        if any(cid in keep_id_set for cid in members):
            keep_id_set.update(members)

    distilled = [c for c in eligible if c.id in keep_id_set]
    if not distilled:
        # 极端兜底：若提纯全空则回退原候选池，避免流程中断
        distilled = list(eligible)
    ordered_hook_ids = [c.id for c in distilled if c.id in hook_id_set]
    return main_product or product_hint or "主推女装", distilled, ordered_hook_ids, total_batches


def _build_story_prompt(
    candidates: list[LiteClause],
    *,
    target_seconds: str,
    product_hint: str,
    hook_candidate_ids: set[int] | None = None,
    revision_feedback: str = "",
    previous_ordered_ids: list[int] | None = None,
) -> str:
    hint_line = f"主品提示：{product_hint}\n" if product_hint else ""
    hook_hint_line = (
        "（下方已用 [王炸Hook候选] 标出前序提纯捞出的高潜开场金句，请结合语境与五幕节奏从中甄选或挖掘最强开场！）\n"
        if hook_candidate_ids
        else ""
    )
    revision_block = ""
    if revision_feedback.strip():
        prev_line = (
            f"上一版顺序：{previous_ordered_ids}\n"
            if previous_ordered_ids
            else ""
        )
        revision_block = (
            "\n【质检官返修指令（本轮自愈重写必须彻底整改！）】\n"
            f"{prev_line}"
            f"质检官具体意见：{revision_feedback.strip()}\n"
            "请务必按意见换掉平淡/连词起句/无头悬空的开头，并重新编排五幕递进结构；绝不要原样照抄上一版开头或只做简单删句凑合！\n"
        )

    return (
        "你是顶级抖音高端女装带货短视频总编导，请基于以下候选子句，严格按【《塞纳回忆》抖音女装爆款五幕结构】完成挑选与叙事重排。\n"
        f"{hint_line}"
        f"目标弹性成片时长：{target_seconds} 秒（建议 55-100 秒，宁缺毋滥，绝不硬凑水话！）。\n"
        f"{hook_hint_line}"
        "【《塞纳回忆》抖音女装爆款五幕黄金结构（靠专业带货编导逻辑判断，节奏层层递进）】\n"
        "① hook — 黄金前 3 秒强 Hook（短平快 1-2 句、总长约 2-6s）：\n"
        "   - 以下 5 类高抓手开场均属优质爆款 Hook，请顺应素材本身语境挑选最自然、最抓人的一类：\n"
        "     a) 精准场景直击问句 Hook（如「要参加公司年会吗姐妹们 / 要参加一些大型的商务场合吗」「年底小型聚会穿什么」等一秒命中目标客群真实刚需场景的提问开场）；\n"
        "     b) 情绪氛围定调 Hook（如「这件衣服站在那就是清冷挂的」）；\n"
        "     c) 痛点反差击穿 Hook（如「其实穿浅色不怕颜色浅，怕的是没质感」「这不是普通的蕾丝衬衫，它是丝绒蕾丝」）；\n"
        "     d) 显瘦显腿长视觉实证 Hook（如「你整个人穿出1米8大长腿的感觉」）；\n"
        "     e) 高端工艺/专柜级背书 Hook（如「穿进专柜毫无压力」「如果蕾丝有等级给到夯」「克重非常高一个醋酸能达到300多克」）；\n"
        "   - 严禁连词起句（如「而且/所以/但是/然后/那」），严禁平淡唠嗑铺垫，严禁缺少主语或指代悬空的无头句！\n"
        "② selling_point — 痛点直击 + 核心面料/版型王炸（约 15-25s）：\n"
        "   - 顺着 Hook 立即打消女生买这款女装最担心的显胖/显壮/扎皮肤/透/显老/鼓包等顾虑，亮出面料克重、垂感、剪裁版型王炸。\n"
        "③ proof — 工艺细节实证 + 上身效果佐证（约 15-25s）：\n"
        "   - 用看得见的走线、领口、袖型、收腰、插肩、显瘦显高实测等细节夯实信任，话题与第二幕递进流畅、绝不生硬跳题。\n"
        "④ styling — 多场景穿搭 + 配色种草（约 15-25s）：\n"
        "   - 讲清怎么搭（单穿/叠穿/配裤配裙）、什么季节和场合穿（通勤/约会/旅游/聚会）、不同颜色各自的风格气质区分。\n"
        "⑤ closing — 干脆温暖的情绪收尾（约 3-8s）：\n"
        "   - 一句利落有温度的审美价值收束，干净落幕（严禁任何报价、尺码、库存、催单、慎拍、原版/大货对比或大牌擦边）。\n"
        "【硬性剪辑铁律】\n"
        "- 全程只围绕唯一主品（main_product），彻底排除串品、交易废话、场控互动、原版/大货/打版/品牌定制擦边句。\n"
        "- 短平快完整句：理想单句 2-8s，严控超过 10s 的连续唠嗑铺垫段；坚决剔除 2-3 遍车轱辘复读与残缺半截句。\n"
        "- 严守完整句保护：带相同 [句组S*] 的子句必须整句同留且按原句顺序紧邻出现。\n"
        "- 不拆因果块：存在因果/转折承接的相邻句子必须保持自然逻辑连贯。\n"
        "- sections 按 hook -> selling_point -> proof -> styling -> closing 依次编排，ordered_ids 与 sections 顺序完全一致。\n"
        f"{revision_block}\n"
        f"子句清单：\n{_format_clause_lines(candidates, hook_ids=hook_candidate_ids)}"
    )


def run_semantic_story(
    clauses: list[LiteClause],
    *,
    target_seconds: str = "55-100",
    product_hint: str = "",
    distill_batch_size: int = STORY_DISTILL_BATCH_SIZE,
    two_stage_min_clauses: int = STORY_TWO_STAGE_MIN_CLAUSES,
    two_stage_min_chars: int = STORY_TWO_STAGE_MIN_CHARS,
    max_workers: int = STORY_DISTILL_WORKERS,
    prebuilt_pool: list[LiteClause] | None = None,
    hook_candidate_ids: list[int] | None = None,
    revision_feedback: str = "",
    previous_ordered_ids: list[int] | None = None,
    exclude_clause_ids: set[int] | None = None,
    llm_fn: LlmJsonFn | None = None,
    provider: str | None = None,
    model: str | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """模式 B（AI 直发成片）：硬合规预筛 + 长直播两阶段语义提纯与《塞纳回忆》五幕爆款重排 + 后置兜底。"""
    if not clauses and not prebuilt_pool:
        return {
            "main_product": product_hint or "",
            "selected_clauses": [],
            "sections": [],
            "ordered_ids": [],
            "two_stage": False,
            "distill_batch_count": 0,
            "distilled_count": 0,
            "hook_candidate_ids": [],
            "distilled_clauses": [],
        }

    excluded = set(exclude_clause_ids or ())
    source_clauses = list(prebuilt_pool) if prebuilt_pool is not None else list(clauses)

    # 1. 上游确定性硬合规预筛，先剥离违规句、已排除问题句及其同句组
    pre_blocked = _deterministic_hard_block_map(source_clauses)
    if excluded:
        groups_all: dict[int, list[int]] = {}
        for c in source_clauses:
            if c.split_from is not None:
                groups_all.setdefault(c.split_from, []).append(c.id)
        for members in groups_all.values():
            if any(cid in excluded for cid in members):
                excluded.update(members)

    eligible = [c for c in source_clauses if c.id not in pre_blocked and c.id not in excluded]
    if not eligible:
        return {
            "main_product": product_hint or "主推女装",
            "selected_clauses": [],
            "sections": [],
            "ordered_ids": [],
            "pre_blocked_count": len(pre_blocked),
            "two_stage": False,
            "distill_batch_count": 0,
            "distilled_count": 0,
            "hook_candidate_ids": [],
            "distilled_clauses": [],
        }

    # 2. 判断是否触发两阶段语义编导（解决长直播 lost-in-the-middle）
    total_chars = sum(len(_to_simplified(c.display_text)) for c in eligible)
    need_two_stage = (
        prebuilt_pool is None
        and (len(eligible) > int(two_stage_min_clauses) or total_chars > int(two_stage_min_chars))
    )

    stage_a_product = (product_hint or "").strip()
    distill_batch_count = 0
    resolved_hook_ids: list[int] = [cid for cid in (hook_candidate_ids or []) if cid not in pre_blocked and cid not in excluded]

    if need_two_stage:
        stage_a_product, stage_b_pool, stage_a_hooks, distill_batch_count = _distill_story_candidates(
            eligible,
            product_hint=stage_a_product,
            batch_size=distill_batch_size,
            max_workers=max_workers,
            llm_fn=llm_fn,
            provider=provider,
            model=model,
            cwd=cwd,
        )
        resolved_hook_ids = stage_a_hooks
    else:
        stage_b_pool = eligible

    # 3. 阶段 B：基于精华候选池按《塞纳回忆》五幕爆款结构编导重排
    prompt = _build_story_prompt(
        stage_b_pool,
        target_seconds=target_seconds,
        product_hint=stage_a_product,
        hook_candidate_ids=set(resolved_hook_ids),
        revision_feedback=revision_feedback,
        previous_ordered_ids=previous_ordered_ids,
    )
    data = invoke_llm_json(prompt, STORY_SCHEMA, llm_fn=llm_fn, provider=provider, model=model, cwd=cwd)
    main_product = str(data.get("main_product") or stage_a_product or product_hint or "主推女装").strip()

    role_by_id: dict[int, str] = {}
    sections = data.get("sections") or []
    section_ids: list[int] = []
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        role = str(sec.get("role") or "")
        for cid in sec.get("ids") or []:
            cid_int = int(cid)
            role_by_id.setdefault(cid_int, role)
            section_ids.append(cid_int)

    blocked_all = set(pre_blocked.keys()) | excluded
    raw_ordered = [int(cid) for cid in (data.get("ordered_ids") or section_ids) if int(cid) not in blocked_all]
    final_ids = _expand_story_sentence_groups(raw_ordered, eligible)

    by_id = {c.id: c for c in eligible}
    selected: list[LiteClause] = []
    for cid in final_ids:
        if cid not in by_id:
            continue
        cloned = copy.deepcopy(by_id[cid])
        simp = _to_simplified(cloned.display_text).strip()
        if simp and simp != cloned.display_text:
            cloned.corrected_text = simp
        cloned.usable = True
        cloned.role = role_by_id.get(cid, "selling_point")
        selected.append(cloned)

    # 后置确定性硬合规兜底（含繁转简与异常语速检查）
    post_blocked = _deterministic_hard_block_map(selected)
    if post_blocked:
        selected = [c for c in selected if c.id not in post_blocked]
    for order_idx, c in enumerate(selected):
        c.order = order_idx

    return {
        "main_product": main_product,
        "selected_clauses": selected,
        "sections": sections,
        "ordered_ids": [c.id for c in selected],
        "pre_blocked_count": len(pre_blocked),
        "two_stage": need_two_stage,
        "distill_batch_count": distill_batch_count,
        "distilled_count": len(stage_b_pool),
        "hook_candidate_ids": resolved_hook_ids,
        "distilled_clauses": stage_b_pool,
    }


def proofread_subtitles(
    selected_clauses: list[LiteClause],
    *,
    product_name: str = "",
    llm_fn: LlmJsonFn | None = None,
    provider: str | None = None,
    model: str | None = None,
    cwd: Path | None = None,
) -> dict[int, str]:
    """轻量字幕同音错字校对：校对前后统一繁转简，仅修正明显 ASR 同音错别字，严禁改写原意或增删句子。"""
    if not selected_clauses:
        return {}

    # 校对前先统一为简体中文输入
    simplified_inputs: dict[int, str] = {}
    for c in selected_clauses:
        simp = _to_simplified(c.display_text).strip()
        simplified_inputs[c.id] = simp
        if simp and simp != c.display_text:
            c.corrected_text = simp

    lines = "\n".join(f"[{c.id}] {simplified_inputs[c.id]}" for c in selected_clauses)
    prompt = (
        f"你是女装短视频字幕校对员（当前主品：{product_name or '女装'}）。\n"
        "请只修正下列字幕中明显的语音识别同音错别字（例如：穿进装备→穿进专柜、30公米→30姆米、秤衫→衬衫、无绣→无袖、雷丝→蕾丝、鱼皮半裙→鱼尾半裙、销保→削薄、壁龙→壁笼、裸口→罗纹、插件→插肩、金房→精纺、末兰底→莫兰迪）。\n"
        "所有输出必须为规范简体中文。\n"
        "【严禁】改写口语原意、润色句式、改变词序或增删句子！没有错字的条目不要输出。\n\n"
        f"字幕列表：\n{lines}"
    )
    data = invoke_llm_json(prompt, PROOFREAD_SCHEMA, llm_fn=llm_fn, provider=provider, model=model, cwd=cwd)

    by_id = {c.id: c for c in selected_clauses}
    applied: dict[int, str] = {}
    for item in data.get("corrections") or []:
        if not isinstance(item, dict) or "id" not in item:
            continue
        cid = int(item["id"])
        corrected = _to_simplified(str(item.get("corrected") or "")).strip()
        clause = by_id.get(cid)
        if clause is None or not corrected:
            continue
        base_text = simplified_inputs.get(cid, _to_simplified(clause.text).strip())
        if corrected == base_text:
            continue
        # 防护：长度偏离过大说明模型改写了原句，拒绝采纳
        max_delta = max(3, int(len(base_text) * 0.35))
        if abs(len(corrected) - len(base_text)) > max_delta:
            continue
        clause.corrected_text = corrected
        applied[cid] = corrected

    # 校对后统一兜底：确保 100% 简体中文 + 修正高置信度女装高频 ASR 同音错词（绝不修改时间戳）
    for c in selected_clauses:
        final_simp = normalize_fashion_asr_homophones(c.display_text).strip()
        if final_simp and final_simp != c.display_text:
            c.corrected_text = final_simp
            applied[c.id] = final_simp
    return applied
