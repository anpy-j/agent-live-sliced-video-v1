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


def _format_clause_lines(clauses: list[LiteClause]) -> str:
    lines: list[str] = []
    for c in clauses:
        grp = f" [句组S{c.split_from}]" if c.split_from is not None else ""
        lines.append(f"[{c.id}] ({c.start:.1f}s-{c.end:.1f}s){grp} {_to_simplified(c.display_text)}")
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


def run_semantic_story(
    clauses: list[LiteClause],
    *,
    target_seconds: str = "55-120",
    product_hint: str = "",
    llm_fn: LlmJsonFn | None = None,
    provider: str | None = None,
    model: str | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """模式 B（AI 直发成片）：上游硬合规预筛 + 单轮全局语义挑选与带货叙事重排 + 后置兜底。"""
    if not clauses:
        return {"main_product": product_hint or "", "selected_clauses": [], "sections": [], "ordered_ids": []}

    # 1. 上游确定性硬合规预筛，先剥离违规句与同句组
    pre_blocked = _deterministic_hard_block_map(clauses)
    eligible = [c for c in clauses if c.id not in pre_blocked]
    if not eligible:
        return {
            "main_product": product_hint or "主推女装",
            "selected_clauses": [],
            "sections": [],
            "ordered_ids": [],
            "pre_blocked_count": len(pre_blocked),
        }

    hint_line = f"主品提示：{product_hint}\n" if product_hint else ""
    prompt = (
        "你是顶级抖音高端女装带货短视频总编导，请从以下口播子句中完成【单轮全局挑选与叙事重排】。\n"
        f"{hint_line}"
        f"目标弹性成片时长：{target_seconds} 秒（上限弹性控制，宁缺毋滥，绝不硬凑水话！）。\n"
        "【叙事结构】\n"
        "1. hook：强痛点反差 / 情绪画面开头（严禁强行把本来已经很顺畅的好开头改烂！）。\n"
        "2. selling_point / proof：核心卖点、面料工艺、版型显瘦与信任证明。\n"
        "3. styling：上身穿搭与真实穿着场景。\n"
        "4. closing：自然收尾（严禁任何报价、尺码、库存、催单、慎拍、原版/大货对比、品牌定制或大牌擦边）。\n"
        "【铁律】\n"
        "- 只围绕唯一主品（main_product），彻底排除串品、交易废话、场控互动、原版/大货/打版/品牌定制擦边句。\n"
        "- 坚决剔除任何 2-3 遍自我复述/车轱辘口水句（例如同一意思或数字连说两三遍）、残缺半截句（如语序断残的“是不是很好看袖子”）。\n"
        "- 严控节奏与密度：追求短平快、高信息密度卖点推进，严禁选入超过 25 秒且夹带铺垫废话的超长单一连续段，可只摘取精华句。\n"
        "- 严守完整句保护：带相同 [句组S*] 的子句必须整句同留且按原句顺序紧邻出现。\n"
        "- 不拆因果块：存在因果/转折承接的相邻句子必须保持连贯顺序。\n\n"
        f"子句清单：\n{_format_clause_lines(eligible)}"
    )
    data = invoke_llm_json(prompt, STORY_SCHEMA, llm_fn=llm_fn, provider=provider, model=model, cwd=cwd)
    main_product = str(data.get("main_product") or product_hint or "主推女装").strip()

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

    raw_ordered = [int(cid) for cid in (data.get("ordered_ids") or section_ids) if int(cid) not in pre_blocked]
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
        "请只修正下列字幕中明显的语音识别同音错别字（例如：销保→削薄、壁龙→壁笼、裸口→罗纹、雷丝→蕾丝、插件→插肩、金房→精纺、末兰底→莫兰迪）。\n"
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

    # 校对后统一兜底：确保每条最终 display_text 为 100% 简体中文
    for c in selected_clauses:
        final_simp = _to_simplified(c.display_text).strip()
        if final_simp and final_simp != c.display_text:
            c.corrected_text = final_simp
    return applied
