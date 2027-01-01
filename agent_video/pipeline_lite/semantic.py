# -*- coding: utf-8 -*-
"""pipeline_lite 语义编排模块：去杂底稿（保原序）、直发成片（叙事重排）与字幕同音错字校对。"""
from __future__ import annotations

import copy
import json
import os
import shutil
import sys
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
)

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


def _format_clause_lines(clauses: list[LiteClause]) -> str:
    lines: list[str] = []
    for c in clauses:
        grp = f" [句组S{c.split_from}]" if c.split_from is not None else ""
        lines.append(f"[{c.id}] ({c.start:.1f}s-{c.end:.1f}s){grp} {c.display_text}")
    return "\n".join(lines)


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


def run_semantic_clean(
    clauses: list[LiteClause],
    *,
    product_hint: str = "",
    llm_fn: LlmJsonFn | None = None,
    provider: str | None = None,
    model: str | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """模式 A（AI 去杂底稿）：单轮语义去杂，100% 保持原时间线顺序不乱排。"""
    if not clauses:
        return {"main_product": product_hint or "", "kept_clauses": [], "dropped_clauses": [], "decisions": {}}

    hint_line = f"主品提示：{product_hint}\n" if product_hint else ""
    prompt = (
        "你是高端女装短视频剪辑编导，请对以下按时间顺序排列的口播子句做【单轮语义去杂】，生成干净底稿。\n"
        f"{hint_line}"
        "【硬性原则】\n"
        "1. 先锁定唯一主品（main_product），剔除一切串品（非主品的其他衣物单独介绍）。\n"
        "2. 必须剔除：报价/折扣/尺码/库存/加单/发货期/复刻/大牌擦边、纯场控互动（灯牌/音乐/念评论/吐槽主图）、"
        "ASR 同音错字隐藏的交易废话（如 设置品/替余亮/二摄电）、无信息增量的纯口水复读。\n"
        "3. 保留全部高价值主品卖点、痛点、工艺、版型、上身穿搭、场景描述。\n"
        "4. 严格完整句保护：带相同 [句组S*] 标记的相邻半句必须同留或同删，严禁只留半句。\n"
        "5. 绝对保持原时间线顺序，只对每条 id 给出 keep(true/false) 与简短 reason。\n\n"
        f"子句清单：\n{_format_clause_lines(clauses)}"
    )
    data = invoke_llm_json(prompt, CLEAN_SCHEMA, llm_fn=llm_fn, provider=provider, model=model, cwd=cwd)
    main_product = str(data.get("main_product") or product_hint or "主推女装").strip()

    raw_decisions: dict[int, tuple[bool, str]] = {}
    for item in data.get("decisions") or []:
        if not isinstance(item, dict) or "id" not in item:
            continue
        raw_decisions[int(item["id"])] = (bool(item.get("keep")), str(item.get("reason") or ""))
    decisions = _enforce_clean_sentence_integrity(clauses, raw_decisions)

    kept: list[LiteClause] = []
    dropped: list[LiteClause] = []
    # 100% 严格按原始 clauses 顺序输出，绝不乱排
    for idx, clause in enumerate(clauses):
        cloned = copy.deepcopy(clause)
        keep, reason = decisions.get(clause.id, (False, "未在模型决策中保留"))
        cloned.usable = keep
        cloned.reason = reason
        if keep:
            cloned.order = len(kept)
            kept.append(cloned)
        else:
            cloned.order = None
            dropped.append(cloned)

    return {
        "main_product": main_product,
        "kept_clauses": kept,
        "dropped_clauses": dropped,
        "decisions": {cid: {"keep": k, "reason": r} for cid, (k, r) in decisions.items()},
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
    """模式 B（AI 直发成片）：单轮全局语义挑选 + 带货叙事结构重排。"""
    if not clauses:
        return {"main_product": product_hint or "", "selected_clauses": [], "sections": [], "ordered_ids": []}

    hint_line = f"主品提示：{product_hint}\n" if product_hint else ""
    prompt = (
        "你是顶级抖音高端女装带货短视频总编导，请从以下口播子句中完成【单轮全局挑选与叙事重排】。\n"
        f"{hint_line}"
        f"目标弹性成片时长：{target_seconds} 秒（上限弹性控制，宁缺毋滥，绝不硬凑水话！）。\n"
        "【叙事结构】\n"
        "1. hook：强痛点反差 / 情绪画面开头（严禁强行把本来已经很顺畅的好开头改烂！）。\n"
        "2. selling_point / proof：核心卖点、面料工艺、版型显瘦与信任证明。\n"
        "3. styling：上身穿搭与真实穿着场景。\n"
        "4. closing：自然收尾（严禁任何报价、尺码、库存、催单、大牌擦边）。\n"
        "【铁律】\n"
        "- 只围绕唯一主品（main_product），彻底排除串品、交易废话、场控互动、无信息复读。\n"
        "- 严守完整句保护：带相同 [句组S*] 的子句必须整句同留且按原句顺序紧邻出现。\n"
        "- 不拆因果块：存在因果/转折承接的相邻句子必须保持连贯顺序。\n\n"
        f"子句清单：\n{_format_clause_lines(clauses)}"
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

    raw_ordered = [int(cid) for cid in (data.get("ordered_ids") or section_ids)]
    final_ids = _expand_story_sentence_groups(raw_ordered, clauses)

    by_id = {c.id: c for c in clauses}
    selected: list[LiteClause] = []
    for order_idx, cid in enumerate(final_ids):
        cloned = copy.deepcopy(by_id[cid])
        cloned.usable = True
        cloned.order = order_idx
        cloned.role = role_by_id.get(cid, "selling_point")
        selected.append(cloned)

    return {
        "main_product": main_product,
        "selected_clauses": selected,
        "sections": sections,
        "ordered_ids": final_ids,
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
    """轻量字幕同音错字校对：仅修正明显 ASR 同音错别字，严禁改写原意或增删句子。"""
    if not selected_clauses:
        return {}

    lines = "\n".join(f"[{c.id}] {c.text}" for c in selected_clauses)
    prompt = (
        f"你是女装短视频字幕校对员（当前主品：{product_name or '女装'}）。\n"
        "请只修正下列字幕中明显的语音识别同音错别字（例如：销保→削薄、壁龙→壁笼、裸口→罗纹）。\n"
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
        corrected = str(item.get("corrected") or "").strip()
        clause = by_id.get(cid)
        if clause is None or not corrected or corrected == clause.text.strip():
            continue
        # 防护：长度偏离过大说明模型改写了原句，拒绝采纳
        max_delta = max(3, int(len(clause.text) * 0.35))
        if abs(len(corrected) - len(clause.text)) > max_delta:
            continue
        clause.corrected_text = corrected
        applied[cid] = corrected
    return applied
