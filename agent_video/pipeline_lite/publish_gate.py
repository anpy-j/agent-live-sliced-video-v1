# -*- coding: utf-8 -*-
"""独立发布质检门（一票否决）：繁转简确定性合规硬闸门 + AI 4 项总检 + 绿灯/黄灯分级。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .models import LiteClause, QualityGateReport
from .semantic import LlmJsonFn, invoke_llm_json

try:
    from zhconv import convert as _zhconv_convert  # type: ignore
except Exception:
    _zhconv_convert = None

# 内置高频繁→简字符表（即使环境未安装 zhconv/opencc 也能稳定拦截繁体合规词）
_TRAD_TO_SIMP_TABLE = str.maketrans(
    {
        "餘": "余", "碼": "码", "價": "价", "賣": "卖", "復": "复", "發": "发", "貨": "货",
        "庫": "库", "專": "专", "櫃": "柜", "線": "线", "購": "购", "單": "单", "優": "优",
        "塊": "块", "萬": "万", "個": "个", "這": "这", "來": "来", "說": "说", "時": "时",
        "點": "点", "無": "无", "壓": "压", "級": "级", "別": "别", "條": "条", "隻": "只",
        "雙": "双", "現": "现", "預": "预", "補": "补", "斷": "断", "搶": "抢", "鏈": "链",
        "號": "号", "網": "网", "評": "评", "論": "论", "燈": "灯", "樂": "乐", "圖": "图",
        "裝": "装", "寬": "宽", "鬆": "松", "顯": "显", "襯": "衬", "褲": "裤", "針": "针",
        "織": "织", "緞": "缎", "絲": "丝", "絨": "绒", "細": "细", "節": "节", "設": "设",
        "計": "计", "開": "开", "關": "关", "體": "体", "園": "园", "圓": "圆", "滿": "满",
        "錢": "钱", "劃": "划", "標": "标", "減": "减", "數": "数", "選": "选", "飛": "飞",
        "給": "给", "買": "买", "點": "点", "關": "关", "注": "注", "車": "车", "黃": "黄",
        "帶": "带", "進": "进", "毫": "毫", "圍": "围", "長": "长", "彈": "弹", "顏": "颜",
        "質": "质", "廠": "厂", "敵": "敌", "倫": "伦", "爾": "尔", "蘭": "兰", "馬": "马",
        "馳": "驰", "達": "达", "瑪": "玛", "歐": "欧", "迪": "迪", "凱": "凯", "麗": "丽",
        "實": "实", "際": "际", "樣": "样", "還": "还", "這": "这", "裡": "里", "邊": "边",
    }
)

# 严格保护的身材/版型客观尺码描述（绝不误杀）
_BODY_MEASUREMENT_RE = re.compile(
    r"(?:"
    r"1\s*[米mM]\s*[4-9]\d?"
    r"|(?:身高|个子)\s*\d{2,3}(?:\s*(?:cm|厘米|公分))?"
    r"|\d{2,3}\s*(?:cm|厘米|公分)"
    r"|(?:体重)?\s*\d{2,3}\s*斤"
    r"|(?:臀围|腰围|胸围|肩宽|衣长|裤长|裙长|袖长|大臂围|大腿围)\s*\d{2,3}"
    r"|\d{2,3}\s*(?:臀围|腰围|胸围|肩宽|衣长|裤长|裙长|袖长)"
    r")",
    re.IGNORECASE,
)

# 通用结构化违规模式（交易/报价/尺码/履约/仿品复刻/直播场控）
_GENERIC_HARD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("报价数字", re.compile(r"(?<!\d)\d{4,6}\s*[多来几]?(?!\s*(?:年|克|支|针|密|cm|厘米|毫米|ml|毫升))")),
    ("数字尺码", re.compile(r"(?<!\d)(?:[2-4]\d|50)\s*码")),
    ("字母尺码", re.compile(r"(?<![A-Za-z])(?:XXS|XS|S|M|L|XL|XXL|2XL|3XL|均)\s*码", re.IGNORECASE)),
    ("销量报数", re.compile(r"卖了?\s*\d{2,6}\s*[多来几]?\s*(?:条|件|单|个|套)")),
    ("库存翻单", re.compile(r"(?:余量|替余亮|不翻单|翻单|加单|补单|尾单|截单|抢单|最后\d+[单件条]|只剩\d+[单件条])")),
    ("仿品复刻", re.compile(r"(?:完美复刻|复刻|高仿|原单|尾货|1比1|一比一|1:1|同厂|专柜同步)")),
    ("直播场控", re.compile(r"(?:一号链接|1号链接|小黄车|左下角链接|点个关注|亮灯牌|上灯牌|扣1|拍1|改价|公屏打|设置品|二摄电)")),
    ("履约时效", re.compile(r"(?:几天发|马上发|今天发|明天发|现货发|预售\d+天|包邮|顺丰直发)")),
)

AI_GATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "score": {"type": "integer", "minimum": 0, "maximum": 100},
        "hook_ok": {"type": "boolean"},
        "single_product_ok": {"type": "boolean"},
        "fluency_ok": {"type": "boolean"},
        "compliance_ok": {"type": "boolean"},
        "blockers": {"type": "array", "items": {"type": "string"}},
        "warnings": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "score",
        "hook_ok",
        "single_product_ok",
        "fluency_ok",
        "compliance_ok",
        "blockers",
        "warnings",
    ],
}


def to_simplified(text: str) -> str:
    """繁转简归一（先尝试 zhconv，再应用内置高频繁简表确保零漏网）。"""
    raw = str(text or "")
    if _zhconv_convert is not None:
        try:
            raw = _zhconv_convert(raw, "zh-cn")
        except Exception:
            pass
    return raw.translate(_TRAD_TO_SIMP_TABLE)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_compliance_rules(
    profile_path: Path | None = None,
    vocab_rules_path: Path | None = None,
) -> dict[str, Any]:
    root = _repo_root()
    prof_file = profile_path or (root / "agent_video" / "engine" / "profiles" / "douyin-strict.json")
    vocab_file = vocab_rules_path or (root / "data" / "vocab_rules.json")

    profile: dict[str, Any] = {}
    if prof_file.is_file():
        try:
            profile = json.loads(prof_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            profile = {}

    vocab: dict[str, Any] = {}
    if vocab_file.is_file():
        try:
            vocab = json.loads(vocab_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            vocab = {}

    disabled = {to_simplified(str(w)).lower() for w in (vocab.get("disabled_builtin_blocked") or []) if w}
    hard_words = [
        to_simplified(str(w)).strip()
        for w in [*(profile.get("hard_add") or []), *(vocab.get("custom_blocked") or [])]
        if str(w).strip() and to_simplified(str(w)).strip().lower() not in disabled
    ]
    hard_regexes = [str(p) for p in (profile.get("hard_regex_add") or []) if str(p).strip()]
    custom_allowed = [
        to_simplified(str(w)).strip()
        for w in (vocab.get("custom_allowed") or [])
        if str(w).strip()
    ]
    review_words = [to_simplified(str(w)).strip() for w in (profile.get("review_add") or []) if str(w).strip()]
    return {
        "hard_words": hard_words,
        "hard_regexes": hard_regexes,
        "custom_allowed": custom_allowed,
        "review_words": review_words,
    }


def _mask_allowed(text: str, custom_allowed: list[str]) -> str:
    """屏蔽用户白名单短语与身高/体重/三围等合法客观描述，防止硬闸门误杀。"""
    masked = text
    for phrase in sorted(custom_allowed, key=len, reverse=True):
        if phrase:
            masked = re.sub(re.escape(phrase), "□" * len(phrase), masked, flags=re.IGNORECASE)
    masked = _BODY_MEASUREMENT_RE.sub(lambda m: "□" * len(m.group(0)), masked)
    return masked


def run_deterministic_gate(
    clauses: list[LiteClause],
    *,
    profile_path: Path | None = None,
    vocab_rules_path: Path | None = None,
) -> dict[str, Any]:
    """层 1：确定性繁转简合规硬闸门，任何命中均计入 blockers。"""
    rules = _load_compliance_rules(profile_path, vocab_rules_path)
    blockers: list[str] = []
    warnings: list[str] = []
    hits: list[dict[str, Any]] = []

    compiled_profile_re: list[re.Pattern[str]] = []
    for raw_pat in rules["hard_regexes"]:
        try:
            compiled_profile_re.append(re.compile(raw_pat, re.IGNORECASE))
        except re.error:
            continue

    for clause in clauses:
        simp_text = to_simplified(clause.display_text)
        masked = _mask_allowed(simp_text, rules["custom_allowed"])
        masked_lower = masked.lower()

        # 1) 硬禁词匹配（拉丁字母短词按词边界匹配，中文按子串匹配）
        for kw in rules["hard_words"]:
            kw_low = kw.lower()
            matched = False
            if re.fullmatch(r"[a-z0-9 ]+", kw_low):
                matched = re.search(rf"(?<![a-z0-9]){re.escape(kw_low)}(?![a-z0-9])", masked_lower) is not None
            else:
                matched = kw_low in masked_lower
            if matched:
                msg = f"硬合规拦截 [句{clause.id}] 命中禁词「{kw}」：{clause.display_text}"
                blockers.append(msg)
                hits.append({"clause_id": clause.id, "type": "hard_word", "match": kw})

        # 2) douyin-strict 正则匹配
        for pat in compiled_profile_re:
            m = pat.search(masked)
            if m:
                msg = f"硬合规拦截 [句{clause.id}] 命中规则「{m.group(0)}」：{clause.display_text}"
                blockers.append(msg)
                hits.append({"clause_id": clause.id, "type": "profile_regex", "match": m.group(0)})

        # 3) 通用交易/尺码/报价/履约/复刻/场控结构化正则
        for label, pat in _GENERIC_HARD_PATTERNS:
            m = pat.search(masked)
            if m:
                msg = f"硬合规拦截 [句{clause.id}] 命中{label}「{m.group(0)}」：{clause.display_text}"
                blockers.append(msg)
                hits.append({"clause_id": clause.id, "type": label, "match": m.group(0)})

        # 4) 复核提醒词（仅 warning，不直接否决）
        for rw in rules["review_words"]:
            if rw.lower() in masked_lower:
                warnings.append(f"复核提醒 [句{clause.id}] 含词「{rw}」：{clause.display_text}")

    # 去重保序
    blockers = list(dict.fromkeys(blockers))
    warnings = list(dict.fromkeys(warnings))
    return {"passed": len(blockers) == 0, "blockers": blockers, "warnings": warnings, "hits": hits}


def evaluate_publish_gate(
    clauses: list[LiteClause],
    *,
    main_product: str = "",
    llm_fn: LlmJsonFn | None = None,
    provider: str | None = None,
    model: str | None = None,
    cwd: Path | None = None,
    skip_ai_review: bool = False,
    profile_path: Path | None = None,
    vocab_rules_path: Path | None = None,
) -> QualityGateReport:
    """执行双层发布质检门：层 1 确定性硬闸门 + 层 2 AI 4 项总检。"""
    det = run_deterministic_gate(
        clauses,
        profile_path=profile_path,
        vocab_rules_path=vocab_rules_path,
    )
    blockers = list(det["blockers"])
    warnings = list(det["warnings"])
    checks: dict[str, Any] = {"deterministic": det, "ai_review": None}

    if not clauses:
        return QualityGateReport(
            status="yellow",
            score=0,
            blockers=["成片没有任何有效口播内容"],
            warnings=warnings,
            checks=checks,
        )

    score = 90 if det["passed"] else 40
    if not skip_ai_review:
        script_lines = "\n".join(
            f"[{c.id}] ({(c.target_start or 0.0):.1f}s-{(c.target_end or c.duration):.1f}s) {c.display_text}"
            for c in clauses
        )
        prompt = (
            f"你是抖音高端女装短视频上线总审官（主品：{main_product or '主推女装'}）。\n"
            "请对以下成片完整字幕做【4 项上线终检】：\n"
            "1. hook_ok：前 3 秒开头是否有明确吸引力/痛点反差，不突兀不无聊；\n"
            "2. single_product_ok：全程是否只讲同一主品，无串品干扰；\n"
            "3. fluency_ok：无半截残句、无明显口水复读；\n"
            "4. compliance_ok：0 隐性报价/尺码/库存/复刻/大牌擦边/直播场控风险。\n"
            "给出总分 score（0-100）、必须修改的 blockers 列表与轻微建议 warnings 列表。\n\n"
            f"成片文案：\n{script_lines}"
        )
        try:
            ai_data = invoke_llm_json(
                prompt,
                AI_GATE_SCHEMA,
                llm_fn=llm_fn,
                provider=provider,
                model=model,
                cwd=cwd,
            )
            checks["ai_review"] = ai_data
            score = int(ai_data.get("score", score))
            for b in ai_data.get("blockers") or []:
                b_str = str(b).strip()
                if b_str and b_str not in blockers:
                    blockers.append(b_str)
            for w in ai_data.get("warnings") or []:
                w_str = str(w).strip()
                if w_str and w_str not in warnings:
                    warnings.append(w_str)
            if ai_data.get("compliance_ok") is False and not any("合规" in b for b in blockers):
                blockers.append("AI 总检发现隐性合规风险")
            if ai_data.get("single_product_ok") is False and not any("串品" in b for b in blockers):
                blockers.append("AI 总检发现疑似串品内容")
        except Exception as exc:
            warnings.append(f"AI 总检调用失败，降级为黄灯复核：{exc}")
            score = min(score, 80)

    if blockers:
        score = min(score, 79)

    status = "green" if (len(blockers) == 0 and score >= 85) else "yellow"
    return QualityGateReport(
        status=status,
        score=max(0, min(100, int(score))),
        blockers=blockers,
        warnings=warnings,
        checks=checks,
    )
