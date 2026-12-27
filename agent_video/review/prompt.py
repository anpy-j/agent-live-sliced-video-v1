# -*- coding: utf-8 -*-
"""人工剪辑成品 AI 终审 Prompt、JSON Schema、结构化解析与合规融合。"""
from __future__ import annotations

import json
import re
from typing import Any

VERDICTS = ("pass", "minor_fix", "rework")
SEVERITIES = ("critical", "warning", "tip")
CATEGORIES = ("结构", "顺序", "话术", "合规", "节奏")

_SEVERITY_RANK = {"critical": 0, "warning": 1, "tip": 2}
_VERDICT_ALIASES = {
    "pass": "pass",
    "ok": "pass",
    "approve": "pass",
    "approved": "pass",
    "通过": "pass",
    "可直接发": "pass",
    "minor_fix": "minor_fix",
    "minor": "minor_fix",
    "warn": "minor_fix",
    "warning": "minor_fix",
    "微调后发": "minor_fix",
    "微调": "minor_fix",
    "rework": "rework",
    "reject": "rework",
    "fail": "rework",
    "failed": "rework",
    "返工": "rework",
    "建议返工": "rework",
}
_SEVERITY_ALIASES = {
    "critical": "critical",
    "high": "critical",
    "error": "critical",
    "blocker": "critical",
    "严重": "critical",
    "必改": "critical",
    "warning": "warning",
    "medium": "warning",
    "warn": "warning",
    "警告": "warning",
    "建议": "warning",
    "tip": "tip",
    "low": "tip",
    "info": "tip",
    "提示": "tip",
    "优化": "tip",
}
_CATEGORY_ALIASES = {
    "结构": "结构",
    "structure": "结构",
    "hook": "结构",
    "钩子": "结构",
    "顺序": "顺序",
    "order": "顺序",
    "重排": "顺序",
    "逻辑": "顺序",
    "话术": "话术",
    "copywriting": "话术",
    "copy": "话术",
    "文案": "话术",
    "合规": "合规",
    "compliance": "合规",
    "违规": "合规",
    "节奏": "节奏",
    "rhythm": "节奏",
    "pacing": "节奏",
    "时长": "节奏",
}

_DIM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "score": {"type": "integer", "minimum": 0, "maximum": 100},
        "comment": {"type": "string"},
    },
    "required": ["score", "comment"],
}

REVIEW_RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "verdict": {
            "type": "string",
            "enum": list(VERDICTS),
        },
        "overall_score": {
            "type": "integer",
            "minimum": 0,
            "maximum": 100,
        },
        "one_line_summary": {
            "type": "string",
        },
        "dimension_scores": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "structure": _DIM_SCHEMA,
                "order": _DIM_SCHEMA,
                "copywriting": _DIM_SCHEMA,
                "compliance": _DIM_SCHEMA,
            },
            "required": ["structure", "order", "copywriting", "compliance"],
        },
        "hook_analysis": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "current_hook_comment": {"type": "string"},
                "better_hook_candidate": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "timecode": {"type": "string"},
                        "quote": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["timecode", "quote", "reason"],
                },
            },
            "required": ["current_hook_comment", "better_hook_candidate"],
        },
        "action_items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "severity": {"type": "string", "enum": list(SEVERITIES)},
                    "category": {"type": "string", "enum": list(CATEGORIES)},
                    "start_ms": {"type": "integer", "minimum": 0},
                    "end_ms": {"type": "integer", "minimum": 0},
                    "timecode": {"type": "string"},
                    "quote": {"type": "string"},
                    "issue": {"type": "string"},
                    "suggestion": {"type": "string"},
                },
                "required": [
                    "severity",
                    "category",
                    "start_ms",
                    "end_ms",
                    "timecode",
                    "quote",
                    "issue",
                    "suggestion",
                ],
            },
        },
        "reorder_suggestion": {"type": "string"},
        "rebuild_plan": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "summary": {"type": "string"},
                "clips": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "clause_index": {"type": "integer", "minimum": 1},
                            "role": {"type": "string"},
                            "note": {"type": "string"},
                        },
                        "required": ["clause_index", "role", "note"],
                    },
                },
                "dropped": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "clause_index": {"type": "integer", "minimum": 1},
                            "reason": {"type": "string"},
                        },
                        "required": ["clause_index", "reason"],
                    },
                },
            },
            "required": ["summary", "clips", "dropped"],
        },
    },
    "required": [
        "verdict",
        "overall_score",
        "one_line_summary",
        "dimension_scores",
        "hook_analysis",
        "action_items",
        "reorder_suggestion",
        "rebuild_plan",
    ],
}

_TIMECODE_POINT_RE = re.compile(r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?")


def format_ms(ms: int | float) -> str:
    """将毫秒格式化为 ``mm:ss``。"""
    total_sec = max(0, int(round(float(ms) / 1000.0)))
    minutes, seconds = divmod(total_sec, 60)
    return f"{minutes:02d}:{seconds:02d}"


def format_timecode(start_ms: int | float, end_ms: int | float) -> str:
    """将起止毫秒格式化为 ``mm:ss-mm:ss``。"""
    s_ms = max(0, int(round(float(start_ms))))
    e_ms = max(s_ms, int(round(float(end_ms))))
    return f"{format_ms(s_ms)}-{format_ms(e_ms)}"


def parse_timecode_ms(value: str) -> tuple[int, int] | None:
    """解析 ``mm:ss-mm:ss`` 或 ``mm:ss`` 为 ``(start_ms, end_ms)``。"""
    raw = str(value or "").strip()
    if not raw:
        return None
    matches = list(_TIMECODE_POINT_RE.finditer(raw))
    if not matches:
        return None

    def _to_ms(match: re.Match[str]) -> int:
        hours = int(match.group(1) or 0)
        minutes = int(match.group(2) or 0)
        seconds = int(match.group(3) or 0)
        frac = match.group(4) or ""
        millis = int(frac.ljust(3, "0")[:3]) if frac else 0
        return ((hours * 3600) + (minutes * 60) + seconds) * 1000 + millis

    start = _to_ms(matches[0])
    end = _to_ms(matches[1]) if len(matches) >= 2 else start
    return start, max(start, end)


def build_review_prompt(
    *,
    file_name: str,
    duration_sec: float,
    clauses: list[dict[str, Any]],
    long_segments: list[dict[str, Any]],
    compliance_hits: list[dict[str, Any]],
    quality_signals: dict[str, Any] | None,
    enable_compliance: bool,
) -> str:
    """构建贴合抖音女装直播切片实战标准的一次性终审 Prompt。"""
    transcript_lines: list[str] = []
    for idx, clause in enumerate(clauses, start=1):
        tc = clause.get("timecode") or format_timecode(clause.get("start_ms", 0), clause.get("end_ms", 0))
        dur = float(clause.get("duration_sec") or max(0.0, (clause.get("end_ms", 0) - clause.get("start_ms", 0)) / 1000.0))
        flags: list[str] = []
        if clause.get("is_long"):
            flags.append(f"超长段:{dur:.1f}s")
        if clause.get("compliance_hits"):
            flags.append("命中合规词")
        flag_text = f" [{' / '.join(flags)}]" if flags else ""
        transcript_lines.append(
            f"[{idx}] {tc} ({clause.get('start_ms', 0)}ms-{clause.get('end_ms', 0)}ms, {dur:.1f}s){flag_text}: "
            f"{clause.get('text', '')}"
        )

    long_block = (
        "\n".join(
            f"- [{seg['timecode']}] 时长 {seg['duration_sec']:.1f}s：{seg['text'][:120]}"
            for seg in long_segments
        )
        if long_segments
        else "无 >10s 连续超长唠嗑段。"
    )

    if enable_compliance:
        if compliance_hits:
            compliance_block = "\n".join(
                f"- [{hit['timecode']}] 规则：{' / '.join(hit.get('matched_rules') or [])}"
                f"{'（词：' + '、'.join(hit.get('words') or []) + '）' if hit.get('words') else ''}"
                f" | 原话：{hit.get('text', '')}"
                for hit in compliance_hits
            )
        else:
            compliance_block = "已开启抖音严格合规扫雷：规则引擎暂未命中硬违规词（请继续人工语义复核是否有擦边价格/极限词/仿大牌暗示）。"
    else:
        compliance_block = "本次终审关闭了规则扫雷，仅按常规话术质量评估；若仍发现明显抖音违规隐患可在 tip/warning 中提醒。"

    signal_items = (quality_signals or {}).get("issues") or []
    if signal_items:
        signal_block = "\n".join(
            f"- [{item.get('timecode') or '整片'}] {item.get('code')}: {item.get('detail')}"
            for item in signal_items[:12]
        )
    else:
        signal_block = "无明显预检异常信号。"

    return f"""你是资深抖音女装直播切片终审主编，负责在人工剪辑成品发布前做最后一道上线把关。
请严格基于下方成品视频的带时间戳逐句台词、超长段预警、合规扫雷结果与质量预检信号，输出结构化终审报告 JSON。

【审片核心标准（抖音女装直播切片实战）】
1. 整体结构（structure）：
   - 前 3 秒钩子冲击力：看是否具备痛点反差、情绪/画面强冲击、直观上身/面料实测或悬念感；严禁死板要求开头必须出现字面品类词（如“大衣”“毛衣”），重点看能不能 3 秒留住抖音划屏路人。
   - 起承转合顺畅度：钩子→痛点/场景/版型→面料工艺实测→穿搭/上身证明→自然收口，是否连贯有牵引力。
   - 短平快节奏：重点揪出 >10s 的超长唠嗑段、段内铺垫废话、拖沓无信息量的口水句，给出精准裁剪区间。
2. 段落顺序（order）：
   - 检查有无跳题、前后矛盾、颜色/款式交叉跳回、逻辑断层或因果倒置。
   - 重点排查成品中后段是否存在比当前 00:00 开头更具冲击力的强钩子句；若有，必须在 `hook_analysis.better_hook_candidate` 指出精确 `timecode`、`quote`、`reason`，并在 `reorder_suggestion` 给出具体调序方案；若当前顺序已顺畅，则 `better_hook_candidate` 三个字段填 `""`，`reorder_suggestion` 填 `"当前顺序顺畅"`。
3. 话术质量（copywriting）：
   - 评估卖点密度与信息增量；揪出同义复读（反复车轱辘话讲同一个卖点）、口水废话、喊助理/看屏幕/直播间串场、悬空指代（突然说“这个/它”但观众听不懂指什么）。
4. 合规安全（compliance）：
   - 抖音女装严禁：价格/券/折扣/满减/数字报价、大牌名/谐音/专柜款号/平替高仿、广告法极限词、直播间场控/库存/催单/自报尺码（注意：“万元级别”“穿进专柜毫无压力”“百分百羊毛/羊绒/桑蚕丝”等合法面料与质感描述属于放行表达，不要误判）。
   - 如果规则扫雷已命中严重合规项，`verdict` 绝对不能给 `pass`，并在 `action_items` 中给出明确裁剪/替换建议。

【输出要求】
- `verdict` 只能是 `"pass"`（可直接发）、`"minor_fix"`（微调后发）、`"rework"`（建议返工）。
- `overall_score` 与四维 `score` 为 0-100 整数；评语简洁尖锐、直指剪辑动作，不要空泛套话。
- `action_items` 按时间轴升序排列，每条必须可执行、可定位：
  - `severity`: `"critical"`（必改/合规红线/致命开头或断层） / `"warning"`（建议改/超长拖沓/复读/跳题） / `"tip"`（锦上添花优化）
  - `category`: `"结构"` / `"顺序"` / `"话术"` / `"合规"` / `"节奏"`
  - `start_ms` / `end_ms`: 严格对应台词毫秒时间戳（整数）
  - `timecode`: `"mm:ss-mm:ss"`
  - `quote`: 原话摘录
  - `issue`: 问题一句话说透
  - `suggestion`: 剪映里具体怎么改（删哪句、把哪段提前、保留哪半句）
- 若没有比当前开头更强的钩子候选，`hook_analysis.better_hook_candidate` 必须返回 `{{"timecode": "", "quote": "", "reason": ""}}`。
- 必须返回 `rebuild_plan`（可直接用于新建剪映时间线的重排方案，基于下方 `[1]..[N]` 的 1-based 句号）：
  - `summary`: 一句话概括怎么重排（例如“把第12句痛点反差挪到开头当钩子，删掉第4/5句复读与第9句违规词，保留主干重排”；若原顺序已最优则说明“当前顺序已顺畅，仅剔除冗余/违规句”）。
  - `clips`: 按推荐播放顺序排列的保留句数组，每项包含 `clause_index`（1-based 整数）、`role`（如 `"钩子开头"` / `"痛点场景"` / `"卖点承接"` / `"面料实测"` / `"收口转化"`）、`note`（简短说明）。**严禁将任何命中严重违规词的句子放入 `clips`**，同一 `clause_index` 不得重复。
  - `dropped`: 建议删除的句子数组，每项包含 `clause_index`（1-based 整数）与 `reason`（如 `"命中违规词"` / `"同义复读"` / `"超长铺垫废话"`）。

【成品基础信息】
- 文件名：{file_name}
- 成片总时长：{duration_sec:.1f} 秒（{format_ms(duration_sec * 1000)}）
- 有效子句数：{len(clauses)} 句
- 抖音严格合规扫雷：{"开启" if enable_compliance else "关闭"}

【超长唠嗑段预警（>10s）】
{long_block}

【系统合规扫雷结果】
{compliance_block}

【质量预检辅助信号】
{signal_block}

【完整带时间戳逐句台词】
{chr(10).join(transcript_lines) if transcript_lines else "（无可用转写文本）"}
"""


def _clamp_int(value: Any, default: int, lo: int = 0, hi: int = 100) -> int:
    try:
        if isinstance(value, bool):
            return default
        num = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, num))


def _extract_json_object(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    # Strip markdown fences if present
    fenced = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fenced:
        text = fenced.group(1).strip()
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    # Try locating outermost JSON object braces
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return None


def _normalize_verdict(raw: Any, overall_score: int) -> str:
    key = str(raw or "").strip().lower()
    if key in _VERDICT_ALIASES:
        return _VERDICT_ALIASES[key]
    if overall_score >= 82:
        return "pass"
    if overall_score >= 65:
        return "minor_fix"
    return "rework"


def _normalize_severity(raw: Any) -> str:
    key = str(raw or "").strip().lower()
    return _SEVERITY_ALIASES.get(key, "warning")


def _normalize_category(raw: Any) -> str:
    text = str(raw or "").strip()
    if text in CATEGORIES:
        return text
    lowered = text.lower()
    for alias, canonical in _CATEGORY_ALIASES.items():
        if alias in lowered:
            return canonical
    return "话术"


def _normalize_action_item(raw: Any, duration_ms: int) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    issue = str(raw.get("issue") or raw.get("problem") or "").strip()
    suggestion = str(raw.get("suggestion") or raw.get("advice") or "").strip()
    quote = str(raw.get("quote") or raw.get("text") or "").strip()
    if not issue and not suggestion:
        return None

    tc_raw = str(raw.get("timecode") or "").strip()
    parsed_tc = parse_timecode_ms(tc_raw)
    has_start = "start_ms" in raw and raw.get("start_ms") is not None
    has_end = "end_ms" in raw and raw.get("end_ms") is not None

    if has_start:
        start_ms = _clamp_int(raw.get("start_ms"), 0, 0, max(duration_ms, 3_600_000))
    elif parsed_tc is not None:
        start_ms = parsed_tc[0]
    else:
        start_ms = 0

    if has_end:
        end_ms = _clamp_int(raw.get("end_ms"), start_ms, start_ms, max(duration_ms, 3_600_000))
    elif parsed_tc is not None:
        end_ms = max(start_ms, parsed_tc[1])
    else:
        end_ms = start_ms

    timecode = format_timecode(start_ms, end_ms)
    return {
        "severity": _normalize_severity(raw.get("severity")),
        "category": _normalize_category(raw.get("category")),
        "start_ms": start_ms,
        "end_ms": end_ms,
        "timecode": timecode,
        "quote": quote,
        "issue": issue or "需优化该处表达",
        "suggestion": suggestion or "建议在剪映中裁剪或调整该片段",
    }


def build_fallback_review_result(
    *,
    clauses: list[dict[str, Any]],
    compliance_hits: list[dict[str, Any]],
    long_segments: list[dict[str, Any]],
    quality_signals: dict[str, Any] | None = None,
    enable_compliance: bool = True,
    note: str = "AI 返回格式异常，已降级为规则引擎与预检信号生成的兜底终审报告",
) -> dict[str, Any]:
    """当 AI 返回完全无法解析为有效 JSON 时，基于规则扫雷与预检信号生成可用兜底报告。"""
    action_items: list[dict[str, Any]] = []
    for seg in long_segments:
        action_items.append({
            "severity": "warning",
            "category": "节奏",
            "start_ms": int(seg["start_ms"]),
            "end_ms": int(seg["end_ms"]),
            "timecode": seg["timecode"],
            "quote": str(seg.get("text") or "")[:120],
            "issue": f"连续口播长达 {seg['duration_sec']:.1f}s（超过 10s 短平快红线）",
            "suggestion": "拆掉铺垫废话，只保留核心卖点句并控制单段在 6-8 秒内",
        })

    for sig in (quality_signals or {}).get("issues") or []:
        if sig.get("code") in {"dangling_reference", "repeated_conclusion", "weak_opening_reason"}:
            s_ms = int(sig.get("start_ms") or 0)
            e_ms = int(sig.get("end_ms") or s_ms)
            action_items.append({
                "severity": "warning",
                "category": "结构" if sig["code"] == "weak_opening_reason" else "话术",
                "start_ms": s_ms,
                "end_ms": e_ms,
                "timecode": format_timecode(s_ms, e_ms),
                "quote": str(sig.get("quote") or ""),
                "issue": str(sig.get("detail") or sig["code"]),
                "suggestion": "建议人工复核上下文衔接或删减重复表达",
            })

    struct_score = max(45, 80 - len(long_segments) * 8)
    order_score = 75
    copy_score = max(45, 80 - len([i for i in (quality_signals or {}).get("issues") or [] if i.get("code") == "repeated_conclusion"]) * 8)
    comp_score = 100 if not compliance_hits else max(20, 65 - 15 * len(compliance_hits))
    overall = round((struct_score + order_score + copy_score + comp_score) / 4)

    if compliance_hits:
        verdict = "rework" if len(compliance_hits) >= 2 else "minor_fix"
    elif long_segments or len(action_items) >= 2:
        verdict = "minor_fix"
    else:
        verdict = "minor_fix"  # 降级兜底默认不盲目给 pass，提示人工复核

    opening_quote = clauses[0]["text"] if clauses else ""
    raw_result: dict[str, Any] = {
        "verdict": verdict,
        "overall_score": overall,
        "one_line_summary": note,
        "dimension_scores": {
            "structure": {"score": struct_score, "comment": f"检测到 {len(long_segments)} 处 >10s 超长口播段" if long_segments else "未发现明显超长拖沓段（降级模式）"},
            "order": {"score": order_score, "comment": "降级模式下未做深度语义重排分析，建议点击重审"},
            "copywriting": {"score": copy_score, "comment": "已结合预检信号标记重复与衔接提示"},
            "compliance": {
                "score": comp_score,
                "comment": (
                    f"命中 {len(compliance_hits)} 处合规风险，发布前务必删除/消音"
                    if compliance_hits
                    else ("规则扫雷未命中硬违规词" if enable_compliance else "本次未开启规则扫雷")
                ),
            },
        },
        "hook_analysis": {
            "current_hook_comment": f"当前开场：{opening_quote[:60]}（降级模式，建议重审获取 AI 钩子诊断）" if opening_quote else "未提取到开场台词",
            "better_hook_candidate": None,
        },
        "action_items": action_items,
        "reorder_suggestion": "降级模式暂未生成重排方案，建议点击重审获取完整建议",
        "degraded": True,
    }
    finalized = _merge_compliance_and_finalize(raw_result, compliance_hits=compliance_hits, enable_compliance=enable_compliance)
    rebuild_plan = normalize_rebuild_plan(
        None,
        clauses=clauses,
        compliance_hits=compliance_hits,
        enable_compliance=enable_compliance,
    )
    finalized["rebuild_plan"] = rebuild_plan
    finalized["reordered_script"] = rebuild_plan["reordered_script"]
    finalized["estimated_duration_ms"] = rebuild_plan["estimated_duration_ms"]
    return finalized


def _join_script_lines(clips: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for clip in clips:
        text = str(clip.get("text") or "").strip()
        if not text:
            continue
        if parts:
            prev = parts[-1]
            if prev[-1] not in "。！？!?；;…":
                parts[-1] = prev + "。"
        parts.append(text)
    return "".join(parts)


def normalize_rebuild_plan(
    raw_plan: Any,
    *,
    clauses: list[dict[str, Any]],
    compliance_hits: list[dict[str, Any]],
    enable_compliance: bool = True,
) -> dict[str, Any]:
    """规范化校验 AI 返回的 ``rebuild_plan``，强制执行合规兜底与空方案降级。"""
    total = len(clauses)
    if total == 0:
        return {
            "summary": "暂无可用台词片段",
            "clips": [],
            "dropped": [],
            "reordered_script": "",
            "estimated_duration_ms": 0,
        }

    # 1) 定位所有命中严重合规规则的 1-based 句号
    compliance_reasons: dict[int, str] = {}
    if enable_compliance:
        hit_clause_ids: dict[int, str] = {}
        hit_spans: list[tuple[int, int, str]] = []
        for hit in compliance_hits or []:
            rules = [str(r) for r in (hit.get("matched_rules") or []) if str(r).strip()]
            words = [str(w) for w in (hit.get("words") or []) if str(w).strip()]
            reason = f"命中严重合规词（{'、'.join(words)}）" if words else (f"命中合规红线：{' / '.join(rules)}" if rules else "命中抖音严重合规规则")
            if "clause_id" in hit and hit.get("clause_id") is not None:
                try:
                    hit_clause_ids[int(hit["clause_id"])] = reason
                except (TypeError, ValueError):
                    pass
            hit_spans.append((int(hit.get("start_ms") or 0), int(hit.get("end_ms") or 0), reason))

        for idx, clause in enumerate(clauses, start=1):
            c_hits = clause.get("compliance_hits") or []
            cid = clause.get("id")
            if cid is not None and int(cid) in hit_clause_ids:
                compliance_reasons[idx] = hit_clause_ids[int(cid)]
                continue
            if c_hits:
                compliance_reasons[idx] = f"命中合规红线：{' / '.join(str(x) for x in c_hits if x)}"
                continue
            c_start = int(clause.get("start_ms") or 0)
            c_end = max(c_start, int(clause.get("end_ms") or c_start))
            for h_s, h_e, h_reason in hit_spans:
                if h_s == c_start and h_e == c_end and (h_s > 0 or h_e > 0):
                    compliance_reasons[idx] = h_reason
                    break

    def _enrich_clip(idx: int, role: str, note: str) -> dict[str, Any]:
        c = clauses[idx - 1]
        s_ms = max(0, int(c.get("start_ms") or 0))
        e_ms = max(s_ms, int(c.get("end_ms") or s_ms))
        return {
            "clause_index": idx,
            "role": role or "正文",
            "note": note,
            "start_ms": s_ms,
            "end_ms": e_ms,
            "duration_ms": max(0, e_ms - s_ms),
            "timecode": str(c.get("timecode") or format_timecode(s_ms, e_ms)),
            "text": str(c.get("text") or "").strip(),
        }

    def _enrich_dropped(idx: int, reason: str, *, is_compliance: bool = False) -> dict[str, Any]:
        c = clauses[idx - 1]
        s_ms = max(0, int(c.get("start_ms") or 0))
        e_ms = max(s_ms, int(c.get("end_ms") or s_ms))
        return {
            "clause_index": idx,
            "reason": reason or ("命中严重合规词" if is_compliance else "建议删减"),
            "is_compliance": bool(is_compliance),
            "start_ms": s_ms,
            "end_ms": e_ms,
            "duration_ms": max(0, e_ms - s_ms),
            "timecode": str(c.get("timecode") or format_timecode(s_ms, e_ms)),
            "text": str(c.get("text") or "").strip(),
        }

    raw_dict = raw_plan if isinstance(raw_plan, dict) else {}
    summary = str(raw_dict.get("summary") or "").strip()
    raw_clips = raw_dict.get("clips") if isinstance(raw_dict.get("clips"), list) else []
    raw_dropped = raw_dict.get("dropped") if isinstance(raw_dict.get("dropped"), list) else []

    clips: list[dict[str, Any]] = []
    dropped_map: dict[int, dict[str, Any]] = {}
    used_indices: set[int] = set()

    for entry in raw_clips:
        if not isinstance(entry, dict):
            continue
        raw_idx = entry.get("clause_index")
        if isinstance(raw_idx, bool):
            continue
        try:
            idx = int(raw_idx)
        except (TypeError, ValueError):
            continue
        if idx < 1 or idx > total or idx in used_indices:
            continue
        used_indices.add(idx)
        if idx in compliance_reasons:
            dropped_map[idx] = _enrich_dropped(idx, compliance_reasons[idx], is_compliance=True)
            continue
        role = str(entry.get("role") or "").strip() or ("钩子开头" if not clips else "核心卖点")
        note = str(entry.get("note") or "").strip()
        clips.append(_enrich_clip(idx, role, note))

    for entry in raw_dropped:
        if not isinstance(entry, dict):
            continue
        raw_idx = entry.get("clause_index")
        if isinstance(raw_idx, bool):
            continue
        try:
            idx = int(raw_idx)
        except (TypeError, ValueError):
            continue
        if idx < 1 or idx > total or idx in used_indices:
            continue
        used_indices.add(idx)
        is_comp = idx in compliance_reasons
        reason = compliance_reasons[idx] if is_comp else (str(entry.get("reason") or "").strip() or "建议删减")
        dropped_map[idx] = _enrich_dropped(idx, reason, is_compliance=is_comp)

    # 2) 若 AI 未返回或全部非法/空，自动降级为「剔除严重违规句后按原顺序保留其余句子」
    used_fallback = False
    if not clips:
        used_fallback = True
        used_indices.clear()
        dropped_map.clear()
        for idx in range(1, total + 1):
            if idx in compliance_reasons:
                dropped_map[idx] = _enrich_dropped(idx, compliance_reasons[idx], is_compliance=True)
            else:
                role = "开场" if not clips else ("收口" if idx == total else "正文")
                clips.append(_enrich_clip(idx, role, "按原顺序保留"))
            used_indices.add(idx)
        if not summary:
            summary = (
                f"已自动剔除 {len(dropped_map)} 句严重违规台词，其余片段按原顺序保留"
                if dropped_map
                else "当前顺序可直接使用，保留全部主干片段"
            )
    else:
        # 补齐未提及的句子进入 dropped（优先标记违规句）
        for idx in range(1, total + 1):
            if idx not in used_indices:
                is_comp = idx in compliance_reasons
                reason = compliance_reasons[idx] if is_comp else "未选入重排主干（可手动捞回）"
                dropped_map[idx] = _enrich_dropped(idx, reason, is_compliance=is_comp)
        if not summary:
            summary = f"保留 {len(clips)} 句主干重排" + (f"，剔除 {len(dropped_map)} 句冗余/违规片段" if dropped_map else "")

    dropped = [dropped_map[idx] for idx in sorted(dropped_map)]
    reordered_script = _join_script_lines(clips)
    estimated_duration_ms = sum(int(c.get("duration_ms") or 0) for c in clips)

    return {
        "summary": summary,
        "clips": clips,
        "dropped": dropped,
        "reordered_script": reordered_script,
        "estimated_duration_ms": estimated_duration_ms,
        "fallback": used_fallback,
    }


def _merge_compliance_and_finalize(
    result: dict[str, Any],
    *,
    compliance_hits: list[dict[str, Any]],
    enable_compliance: bool,
) -> dict[str, Any]:
    """合并确定性合规扫雷结果，保证零漏报且严重违规绝不返回 pass。"""
    action_items: list[dict[str, Any]] = list(result.get("action_items") or [])

    if enable_compliance and compliance_hits:
        for hit in compliance_hits:
            h_start = int(hit.get("start_ms") or 0)
            h_end = max(h_start, int(hit.get("end_ms") or h_start))
            h_tc = hit.get("timecode") or format_timecode(h_start, h_end)
            rules = [str(r) for r in (hit.get("matched_rules") or []) if str(r).strip()]
            words = [str(w) for w in (hit.get("words") or []) if str(w).strip()]
            rule_summary = " / ".join(rules) if rules else "命中抖音严格合规规则"
            word_suffix = f"（命中词：{'、'.join(words)}）" if words else ""
            issue_text = f"合规红线：{rule_summary}{word_suffix}"
            suggestion_text = str(hit.get("suggestion") or "").strip() or (
                f"删除或消音「{'、'.join(words)}」所在片段，避免抖音限流/违规判罚"
                if words
                else "删除或替换该句违规表达，避免抖音限流/违规判罚"
            )

            # Deduplicate with AI-generated compliance action items covering the same span
            merged_existing = False
            for existing in action_items:
                if existing.get("category") != "合规":
                    continue
                if abs(int(existing.get("start_ms", 0)) - h_start) <= 800 and abs(int(existing.get("end_ms", 0)) - h_end) <= 1200:
                    existing["severity"] = "critical"
                    if word_suffix and words and not any(w in existing.get("issue", "") for w in words):
                        existing["issue"] = f"{existing['issue']}；{issue_text}"
                    merged_existing = True
                    break

            if not merged_existing:
                action_items.append({
                    "severity": "critical",
                    "category": "合规",
                    "start_ms": h_start,
                    "end_ms": h_end,
                    "timecode": h_tc,
                    "quote": str(hit.get("text") or ""),
                    "issue": issue_text,
                    "suggestion": suggestion_text,
                })

        # Hard compliance guardrails on scores & verdict
        hit_count = len(compliance_hits)
        comp_dim = result["dimension_scores"]["compliance"]
        comp_cap = max(15, 60 - 15 * hit_count)
        comp_dim["score"] = min(int(comp_dim["score"]), comp_cap)
        if f"{hit_count}" not in comp_dim["comment"] and "违规" not in comp_dim["comment"] and "合规红线" not in comp_dim["comment"]:
            prefix = f"系统扫雷命中 {hit_count} 处抖音合规红线，发布前必须处理。"
            comp_dim["comment"] = f"{prefix} {comp_dim['comment']}".strip()

        if result["verdict"] == "pass":
            result["verdict"] = "rework" if hit_count >= 2 else "minor_fix"
        elif hit_count >= 3 and result["verdict"] == "minor_fix":
            result["verdict"] = "rework"

        overall_cap = 75 if hit_count == 1 else 62
        result["overall_score"] = min(int(result["overall_score"]), overall_cap)
        if "合规" not in result["one_line_summary"] and "违规" not in result["one_line_summary"]:
            result["one_line_summary"] = f"命中 {hit_count} 处抖音合规红线，需先删改违规词；{result['one_line_summary']}"

    action_items.sort(
        key=lambda item: (
            int(item.get("start_ms") or 0),
            int(item.get("end_ms") or 0),
            _SEVERITY_RANK.get(str(item.get("severity") or "warning"), 1),
        )
    )
    result["action_items"] = action_items
    return result


def parse_review_response(
    raw: Any,
    *,
    clauses: list[dict[str, Any]],
    compliance_hits: list[dict[str, Any]],
    long_segments: list[dict[str, Any]],
    quality_signals: dict[str, Any] | None = None,
    enable_compliance: bool = True,
) -> dict[str, Any]:
    """容错解析 AI 终审输出，规范化全部字段并强制合并合规红线。"""
    parsed = _extract_json_object(raw)
    if parsed is None:
        return build_fallback_review_result(
            clauses=clauses,
            compliance_hits=compliance_hits,
            long_segments=long_segments,
            quality_signals=quality_signals,
            enable_compliance=enable_compliance,
        )

    duration_ms = max((int(c.get("end_ms") or 0) for c in clauses), default=0)

    raw_dims = parsed.get("dimension_scores") if isinstance(parsed.get("dimension_scores"), dict) else {}
    dim_defaults = {
        "structure": "结构整体可用，注意前 3 秒钩子与节奏收紧",
        "order": "段落顺序基本连贯",
        "copywriting": "话术表达清晰",
        "compliance": "未发现明显违规风险" if not compliance_hits else f"命中 {len(compliance_hits)} 处合规风险",
    }
    dimension_scores: dict[str, dict[str, Any]] = {}
    score_values: list[int] = []
    for dim_key, fallback_comment in dim_defaults.items():
        dim_raw = raw_dims.get(dim_key)
        if isinstance(dim_raw, dict):
            score = _clamp_int(dim_raw.get("score"), 75)
            comment = str(dim_raw.get("comment") or "").strip() or fallback_comment
        elif isinstance(dim_raw, (int, float)) and not isinstance(dim_raw, bool):
            score = _clamp_int(dim_raw, 75)
            comment = fallback_comment
        else:
            score = 75
            comment = fallback_comment
        dimension_scores[dim_key] = {"score": score, "comment": comment}
        score_values.append(score)

    avg_score = round(sum(score_values) / len(score_values)) if score_values else 75
    overall_score = _clamp_int(parsed.get("overall_score"), avg_score)
    verdict = _normalize_verdict(parsed.get("verdict"), overall_score)
    one_line_summary = str(parsed.get("one_line_summary") or "").strip() or (
        "成片结构清晰、节奏紧凑，可直接发布" if verdict == "pass"
        else ("成片底子不错，按清单微调几处细节后即可发布" if verdict == "minor_fix"
              else "成片在钩子/节奏/合规方面存在明显硬伤，建议按清单返工后发布")
    )

    raw_hook = parsed.get("hook_analysis") if isinstance(parsed.get("hook_analysis"), dict) else {}
    current_hook_comment = str(raw_hook.get("current_hook_comment") or "").strip() or "前 3 秒开场已评估，请结合修改清单优化开头留存。"
    raw_candidate = raw_hook.get("better_hook_candidate")
    better_hook_candidate: dict[str, Any] | None = None
    if isinstance(raw_candidate, dict):
        cand_tc = str(raw_candidate.get("timecode") or "").strip()
        cand_quote = str(raw_candidate.get("quote") or "").strip()
        cand_reason = str(raw_candidate.get("reason") or "").strip()
        if cand_tc or cand_quote:
            parsed_cand_ms = parse_timecode_ms(cand_tc)
            better_hook_candidate = {
                "timecode": cand_tc or (format_timecode(*parsed_cand_ms) if parsed_cand_ms else ""),
                "start_ms": parsed_cand_ms[0] if parsed_cand_ms else 0,
                "quote": cand_quote,
                "reason": cand_reason,
            }

    raw_actions = parsed.get("action_items") if isinstance(parsed.get("action_items"), list) else []
    action_items: list[dict[str, Any]] = []
    for item in raw_actions:
        normalized = _normalize_action_item(item, duration_ms)
        if normalized is not None:
            action_items.append(normalized)

    reorder_suggestion = str(parsed.get("reorder_suggestion") or "").strip()
    if not reorder_suggestion:
        reorder_suggestion = "当前顺序顺畅"

    result: dict[str, Any] = {
        "verdict": verdict,
        "overall_score": overall_score,
        "one_line_summary": one_line_summary,
        "dimension_scores": dimension_scores,
        "hook_analysis": {
            "current_hook_comment": current_hook_comment,
            "better_hook_candidate": better_hook_candidate,
        },
        "action_items": action_items,
        "reorder_suggestion": reorder_suggestion,
    }
    finalized = _merge_compliance_and_finalize(
        result,
        compliance_hits=compliance_hits,
        enable_compliance=enable_compliance,
    )
    rebuild_plan = normalize_rebuild_plan(
        parsed.get("rebuild_plan"),
        clauses=clauses,
        compliance_hits=compliance_hits,
        enable_compliance=enable_compliance,
    )
    finalized["rebuild_plan"] = rebuild_plan
    finalized["reordered_script"] = rebuild_plan["reordered_script"]
    finalized["estimated_duration_ms"] = rebuild_plan["estimated_duration_ms"]
    return finalized
