# -*- coding: utf-8 -*-
"""S2 禁用词 / 放行词持久化配置与 mtime 热重载引擎。

V1、V3 与「纯净粗剪（clean_cut）」共享同一份 `data/vocab_rules.json`：
1. 繁转简之后，**放行词优先**：命中 `custom_allowed` 的片段先替换为等长 `_` 占位符，
   避免被禁用词/拼音规则误杀，同时不放过同句里其他真正违规词（如 `1比1`）；
2. 匹配 `custom_blocked` 自定义禁用词；
3. 匹配内置 `badvocab` + `douyin-strict.json` 禁用词（跳过 `disabled_builtin_blocked`）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from pathlib import Path
from typing import Any

from agent_video.engine.scripts.textnorm import to_simplified

_LOCK = threading.RLock()
_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}

DEFAULT_CUSTOM_ALLOWED: tuple[str, ...] = (
    "万元级别",
    "穿进专柜毫无压力",
    "带进专柜毫无压力",
)

_SPLIT_TERMS_RE = re.compile(r"[,，、;；\r\n]+")

_BUILTIN_GROUPS_SPEC: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "pricing",
        "价格与促销",
        (
            "价格", "售价", "专柜价", "专柜售价", "原价", "划线价", "标价", "报价",
            "到手价", "优惠价", "福利价", "优惠券", "券后", "立减", "满减", "半价",
            "多少钱", "降价", "打折", "折扣", "限量", "秒杀价", "四位数", "大几百", "大几千",
        ),
    ),
    (
        "sales_urgency",
        "催单与销量",
        (
            "卖出去", "卖爆", "卖空", "售罄", "爆单", "卖了多少单",
            "快拍", "拍它", "拍一单", "加单", "上单", "单量", "秒杀", "抢购",
            "下单", "拍下", "放心拍", "直接拍", "闭眼拍",
        ),
    ),
    (
        "links",
        "链接与引流",
        (
            "上链接", "放链接", "开链接", "挂链接", "一号链接", "链接上车", "小黄车",
            "上车", "链接", "宝子们拍", "点击下方", "左下方",
        ),
    ),
    (
        "live_chatter",
        "直播场控",
        ("直播间", "开播", "下播", "直播", "场控"),
    ),
    (
        "fulfillment",
        "库存与履约",
        ("现货", "发货", "快飞", "库存"),
    ),
    (
        "sizing",
        "尺码与选码",
        (
            "尺码", "码数", "正码", "选码", "偏大码", "偏小码",
            "卡码", "正码正拍", "拍大", "拍小", "大一码", "小一码", "最大码", "最小码",
        ),
    ),
    (
        "counterfeit",
        "仿品与货源",
        ("一比一", "1比1", "1:1", "圆满开发", "圆满细节", "哥弟", "各地同厂"),
    ),
    (
        "brands",
        "品牌与大牌",
        (
            "迪奥", "dior", "香奈儿", "香奈", "chanel", "爱马仕", "hermes",
            "路易威登", "lv", "古驰", "古奇", "gucci", "普拉达", "prada",
            "思琳", "celine", "博柏利", "巴宝莉", "burberry", "芬迪", "fendi",
            "阿玛尼", "armani", "max mara", "麦丝玛拉", "bottega", "bv", "葆蝶家",
            "迪家", "驴牌", "巴黎世家", "balenciaga", "圣罗兰", "ysl",
            "纪梵希", "givenchy", "华伦天奴", "valentino", "范思哲", "versace",
            "卡地亚", "cartier", "蒂芙尼", "tiffany", "劳力士", "rolex", "欧米茄",
            "omega", "百达翡丽", "江诗丹顿", "浪琴", "天梭", "耐克", "nike",
            "阿迪达斯", "adidas", "优衣库", "uniqlo", "zara", "h&m",
            "miss sixty", "maje", "sandro", "loro piana", "洛罗皮亚纳",
            "拉夫劳伦", "巴尔曼", "麦坤", "分敌",
        ),
    ),
)

BUILTIN_ALLOWED_RULES: list[dict[str, Any]] = [
    {
        "id": "bai_fen_bai_fabric",
        "title": "百分百 + 面料材质",
        "badge": "拼音豁免",
        "examples": ["百分百羊毛", "百分百醋酸", "百分百纯棉", "百分百桑蚕丝", "百分百白鹅绒"],
        "description": "当「百分百」紧跟天然面料或填充材质时，自动豁免拼音规则 bai fen bai，仅拦截「百分百好评」等绝对化宣称。",
    },
    {
        "id": "yi_kuai_fabric",
        "title": "一块面料 / 一块工艺",
        "badge": "正则前瞻",
        "examples": ["这一块面料", "那一块工艺", "同一块皮料", "另一块拼接"],
        "description": "通过负向前瞻排除「这/那/同/另/哪/每 + 一块」，仅拦截真实价格表达「一块钱 / 一元」。",
    },
    {
        "id": "xiao_xiang_style",
        "title": "小香外套 / 小香风",
        "badge": "语境保护",
        "examples": ["小香风", "小香外套", "小香款", "小香的羊毛"],
        "description": "仅在品牌语境下拦截「小香」，自动放行「小香风」「小香外套」「小香款」「小香的羊毛」等风格描述。",
    },
    {
        "id": "fashion_units_ratio",
        "title": "oversize / 百分比 / 参数单位",
        "badge": "中文占比",
        "examples": ["oversize 版型", "100% 羊绒", "280g 克重", "165cm 上身"],
        "description": "中文字符占比门禁自动将 oversize、百分比、cm/mm/kg/g/克/微米 计入有效内容，防止专业女装参数句被误删。",
    },
]

_REASON_LABELS = {
    "too_short": "文本过短",
    "non_chinese": "有效中文占比过低",
    "hard_vocab": "命中禁用词",
    "custom_blocked": "命中自定义禁用词",
    "pinyin_rule": "命中拼音禁语规则",
    "stage_chatter": "命中直播场控话术",
    "malformed_speech": "命中病句/口误规则",
}


def default_rules_path() -> Path:
    return Path(__file__).resolve().parent.parent / "data" / "vocab_rules.json"


def rules_path() -> Path:
    override = os.environ.get("LIVECUT_VOCAB_RULES", "").strip()
    return Path(override) if override else default_rules_path()


def _dedup_terms(values: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in values:
        term = str(raw or "").strip()
        if not term:
            continue
        key = to_simplified(term).lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(term)
    return result


def parse_terms(value: Any) -> list[str]:
    """解析单个词、词数组或逗号/顿号/分号/换行分隔的批量文本。"""
    if value is None:
        return []
    raw_items: list[str] = []
    if isinstance(value, str):
        raw_items.extend(_SPLIT_TERMS_RE.split(value))
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            if isinstance(item, str):
                raw_items.extend(_SPLIT_TERMS_RE.split(item))
            elif item is not None:
                raw_items.append(str(item))
    else:
        raw_items.extend(_SPLIT_TERMS_RE.split(str(value)))
    cleaned = [item.strip() for item in raw_items if item and item.strip()]
    return _dedup_terms(cleaned)


def _default_data() -> dict[str, Any]:
    return {
        "version": 1,
        "custom_blocked": [],
        "custom_allowed": list(DEFAULT_CUSTOM_ALLOWED),
        "disabled_builtin_blocked": [],
    }


def _normalize_data(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return _default_data()
    return {
        "version": 1,
        "custom_blocked": _dedup_terms(list(raw.get("custom_blocked") or [])),
        "custom_allowed": _dedup_terms(list(raw.get("custom_allowed") or [])),
        "disabled_builtin_blocked": _dedup_terms(list(raw.get("disabled_builtin_blocked") or [])),
    }


def _write(file: Path, data: dict[str, Any]) -> dict[str, Any]:
    normalized = _normalize_data(data)
    file.parent.mkdir(parents=True, exist_ok=True)
    temp = file.with_name(file.name + ".tmp")
    temp.write_text(json.dumps(normalized, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, file)
    return normalized


def _compile_terms_regex(terms: list[str]) -> re.Pattern[str] | None:
    if not terms:
        return None
    simplified = _dedup_terms([to_simplified(t) for t in terms])
    if not simplified:
        return None
    ordered = sorted(simplified, key=len, reverse=True)
    return re.compile("|".join(re.escape(t) for t in ordered), re.I)


def _build_bundle(data: dict[str, Any]) -> dict[str, Any]:
    normalized = _normalize_data(data)
    digest = hashlib.sha256(
        json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    disabled_keys = {to_simplified(t).lower() for t in normalized["disabled_builtin_blocked"]}
    disabled_raw = {t.lower() for t in normalized["disabled_builtin_blocked"]}
    return {
        **normalized,
        "revision": digest,
        "allowed_re": _compile_terms_regex(normalized["custom_allowed"]),
        "custom_blocked_re": _compile_terms_regex(normalized["custom_blocked"]),
        "disabled_builtin_keys": disabled_keys | disabled_raw,
    }


def ensure_initialized(path: str | Path | None = None) -> Path:
    """首次访问时自动初始化 `data/vocab_rules.json`。"""
    file = Path(path) if path is not None else rules_path()
    with _LOCK:
        if not file.exists():
            _write(file, _default_data())
    return file


def load_vocab_rules(path: str | Path | None = None) -> dict[str, Any]:
    """按文件 mtime_ns + size 自动热加载规则并返回编译后的规则快照。"""
    file = ensure_initialized(path)
    cache_key = str(file.resolve())
    try:
        stat = file.stat()
        sig = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return _build_bundle(_default_data())

    with _LOCK:
        cached = _CACHE.get(cache_key)
        if cached and cached[0] == sig:
            return cached[1]
        try:
            raw = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = _default_data()
        bundle = _build_bundle(raw)
        _CACHE[cache_key] = (sig, bundle)
        return bundle


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def mask_allowed(text: str, *, path: str | Path | None = None,
                 rules: dict[str, Any] | None = None) -> tuple[str, list[str]]:
    """繁转简后将命中的自定义放行词替换为等长 `_` 占位符，保护放行片段不被误杀。"""
    simplified = to_simplified(text or "")
    if not simplified:
        return "", []
    bundle = rules if rules is not None else load_vocab_rules(path)
    allowed_re = bundle.get("allowed_re")
    if allowed_re is None:
        return simplified, []
    matched: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token not in matched:
            matched.append(token)
        return "_" * len(token)

    masked = allowed_re.sub(_replace, simplified)
    return masked, matched


def custom_blocked_hit(masked_text: str, *, path: str | Path | None = None,
                       rules: dict[str, Any] | None = None) -> str | None:
    if not masked_text:
        return None
    bundle = rules if rules is not None else load_vocab_rules(path)
    pattern = bundle.get("custom_blocked_re")
    if pattern is None:
        return None
    match = pattern.search(masked_text)
    return match.group(0) if match else None


def is_builtin_disabled(term: str, *, path: str | Path | None = None,
                        rules: dict[str, Any] | None = None) -> bool:
    bundle = rules if rules is not None else load_vocab_rules(path)
    disabled = bundle.get("disabled_builtin_keys") or set()
    if not disabled:
        return False
    key = to_simplified(str(term or "")).lower()
    return key in disabled or str(term or "").lower() in disabled


def builtin_blocked_catalog() -> list[dict[str, str]]:
    """返回完整内置禁用词目录（badvocab.HARD_PLAIN + douyin-strict.json hard_add），含分组信息。"""
    from agent_video.engine.scripts import badvocab

    profile_path = badvocab.default_profile_path()
    profile = badvocab.load_profile(profile_path) if profile_path else {}
    raw_terms: list[str] = []
    seen: set[str] = set()
    for term in [*badvocab.HARD_PLAIN, *(profile.get("hard_add") or [])]:
        cleaned = str(term or "").strip()
        if not cleaned:
            continue
        key = to_simplified(cleaned).lower()
        if key in seen:
            continue
        seen.add(key)
        raw_terms.append(cleaned)

    term_to_group: dict[str, tuple[str, str]] = {}
    for gid, glabel, members in _BUILTIN_GROUPS_SPEC:
        for member in members:
            term_to_group[to_simplified(member).lower()] = (gid, glabel)

    items: list[dict[str, str]] = []
    for term in raw_terms:
        gid, glabel = term_to_group.get(to_simplified(term).lower(), ("other", "其他红线"))
        items.append({"term": term, "group": gid, "group_label": glabel})
    return items


def vocab_payload(path: str | Path | None = None) -> dict[str, Any]:
    """供 GET /api/rules/vocab 与修改接口返回完整可视化词表状态。"""
    bundle = load_vocab_rules(path)
    disabled = bundle["disabled_builtin_keys"]
    catalog = builtin_blocked_catalog()

    group_order = [gid for gid, _, _ in _BUILTIN_GROUPS_SPEC] + ["other"]
    group_labels = {gid: glabel for gid, glabel, _ in _BUILTIN_GROUPS_SPEC}
    group_labels["other"] = "其他红线"
    group_stats: dict[str, dict[str, Any]] = {}

    builtin_items: list[dict[str, Any]] = []
    enabled_builtin_count = 0
    disabled_builtin_count = 0
    for item in catalog:
        enabled = to_simplified(item["term"]).lower() not in disabled and item["term"].lower() not in disabled
        if enabled:
            enabled_builtin_count += 1
        else:
            disabled_builtin_count += 1
        entry = {**item, "enabled": enabled}
        builtin_items.append(entry)
        gstat = group_stats.setdefault(
            item["group"],
            {"id": item["group"], "label": group_labels[item["group"]], "total": 0, "enabled": 0},
        )
        gstat["total"] += 1
        if enabled:
            gstat["enabled"] += 1

    builtin_groups = [group_stats[gid] for gid in group_order if gid in group_stats]
    custom_blocked = list(bundle["custom_blocked"])
    custom_allowed = list(bundle["custom_allowed"])
    disabled_list = list(bundle["disabled_builtin_blocked"])

    return {
        "revision": bundle["revision"],
        "builtin_blocked": builtin_items,
        "builtin_groups": builtin_groups,
        "custom_blocked": custom_blocked,
        "custom_allowed": custom_allowed,
        "disabled_builtin_blocked": disabled_list,
        "builtin_allowed_rules": BUILTIN_ALLOWED_RULES,
        "stats": {
            "builtin_total": len(builtin_items),
            "builtin_enabled": enabled_builtin_count,
            "disabled_builtin_count": disabled_builtin_count,
            "custom_blocked_count": len(custom_blocked),
            "active_blocked_count": enabled_builtin_count + len(custom_blocked),
            "custom_allowed_count": len(custom_allowed),
            "builtin_allowed_rules_count": len(BUILTIN_ALLOWED_RULES),
        },
    }


def add_blocked_terms(terms: Any, path: str | Path | None = None) -> dict[str, Any]:
    parsed = parse_terms(terms)
    if not parsed:
        raise ValueError("请输入至少一个禁用词")
    file = ensure_initialized(path)
    with _LOCK:
        bundle = load_vocab_rules(file)
        existing_keys = {to_simplified(t).lower() for t in bundle["custom_blocked"]}
        added = [t for t in parsed if to_simplified(t).lower() not in existing_keys]
        updated = {
            "version": 1,
            "custom_blocked": [*bundle["custom_blocked"], *added],
            "custom_allowed": list(bundle["custom_allowed"]),
            "disabled_builtin_blocked": list(bundle["disabled_builtin_blocked"]),
        }
        _write(file, updated)
        clear_cache()
    return {**vocab_payload(file), "added": added}


def remove_blocked_terms(terms: Any, path: str | Path | None = None) -> dict[str, Any]:
    parsed = parse_terms(terms)
    if not parsed:
        raise ValueError("请指定要删除的禁用词")
    remove_keys = {to_simplified(t).lower() for t in parsed}
    file = ensure_initialized(path)
    with _LOCK:
        bundle = load_vocab_rules(file)
        remaining = [t for t in bundle["custom_blocked"] if to_simplified(t).lower() not in remove_keys]
        removed = [t for t in bundle["custom_blocked"] if to_simplified(t).lower() in remove_keys]
        if not removed:
            raise ValueError("指定的自定义禁用词不存在")
        updated = {
            "version": 1,
            "custom_blocked": remaining,
            "custom_allowed": list(bundle["custom_allowed"]),
            "disabled_builtin_blocked": list(bundle["disabled_builtin_blocked"]),
        }
        _write(file, updated)
        clear_cache()
    return {**vocab_payload(file), "removed": removed}


def add_allowed_terms(terms: Any, path: str | Path | None = None) -> dict[str, Any]:
    parsed = parse_terms(terms)
    if not parsed:
        raise ValueError("请输入至少一个放行词")
    file = ensure_initialized(path)
    with _LOCK:
        bundle = load_vocab_rules(file)
        existing_keys = {to_simplified(t).lower() for t in bundle["custom_allowed"]}
        added = [t for t in parsed if to_simplified(t).lower() not in existing_keys]
        updated = {
            "version": 1,
            "custom_blocked": list(bundle["custom_blocked"]),
            "custom_allowed": [*bundle["custom_allowed"], *added],
            "disabled_builtin_blocked": list(bundle["disabled_builtin_blocked"]),
        }
        _write(file, updated)
        clear_cache()
    return {**vocab_payload(file), "added": added}


def remove_allowed_terms(terms: Any, path: str | Path | None = None) -> dict[str, Any]:
    parsed = parse_terms(terms)
    if not parsed:
        raise ValueError("请指定要删除的放行词")
    remove_keys = {to_simplified(t).lower() for t in parsed}
    file = ensure_initialized(path)
    with _LOCK:
        bundle = load_vocab_rules(file)
        remaining = [t for t in bundle["custom_allowed"] if to_simplified(t).lower() not in remove_keys]
        removed = [t for t in bundle["custom_allowed"] if to_simplified(t).lower() in remove_keys]
        if not removed:
            raise ValueError("指定的自定义放行词不存在")
        updated = {
            "version": 1,
            "custom_blocked": list(bundle["custom_blocked"]),
            "custom_allowed": remaining,
            "disabled_builtin_blocked": list(bundle["disabled_builtin_blocked"]),
        }
        _write(file, updated)
        clear_cache()
    return {**vocab_payload(file), "removed": removed}


def toggle_builtin_blocked(term: str, *, enabled: bool | None = None,
                           path: str | Path | None = None) -> dict[str, Any]:
    raw_term = str(term or "").strip()
    if not raw_term:
        raise ValueError("请指定内置禁用词")
    catalog = builtin_blocked_catalog()
    lookup = {to_simplified(item["term"]).lower(): item["term"] for item in catalog}
    canonical = lookup.get(to_simplified(raw_term).lower())
    if not canonical:
        raise ValueError(f"未找到内置禁用词：{raw_term}")
    canonical_key = to_simplified(canonical).lower()

    file = ensure_initialized(path)
    with _LOCK:
        bundle = load_vocab_rules(file)
        currently_disabled = canonical_key in bundle["disabled_builtin_keys"]
        target_enabled = currently_disabled if enabled is None else bool(enabled)
        disabled_list = [
            t for t in bundle["disabled_builtin_blocked"]
            if to_simplified(t).lower() != canonical_key
        ]
        if not target_enabled:
            disabled_list.append(canonical)
        updated = {
            "version": 1,
            "custom_blocked": list(bundle["custom_blocked"]),
            "custom_allowed": list(bundle["custom_allowed"]),
            "disabled_builtin_blocked": disabled_list,
        }
        _write(file, updated)
        clear_cache()
    return {**vocab_payload(file), "term": canonical, "enabled": target_enabled}


def test_text_against_s2(text: str, *, vocab_path: str | Path | None = None,
                         pinyin_path: str | Path | None = None) -> dict[str, Any]:
    """实时按当前 S2 完整规则（含热加载词表、放行优先、拼音规则与场控正则）试测单句口播。"""
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("请输入需要测试的口播文本")

    from agent_video.engine.scripts import badvocab, textnorm
    from agent_video.pinyin_rules import load_rules as load_pinyin_rules, match_text as match_pinyin
    from agent_video.pipeline.filter import _is_non_chinese, activate_account_vocab

    activate_account_vocab()
    bundle = load_vocab_rules(vocab_path)
    simplified = textnorm.to_simplified(raw)
    masked, matched_allowed = mask_allowed(simplified, rules=bundle)

    # 检查是否存在被用户放开的内置词（用于界面提示）
    matched_builtin_disabled: list[str] = []
    for disabled_term in bundle["disabled_builtin_blocked"]:
        term_simp = textnorm.to_simplified(disabled_term)
        if term_simp and re.search(re.escape(term_simp), masked, re.I):
            matched_builtin_disabled.append(disabled_term)

    matched_blocked: list[dict[str, str]] = []
    reason = ""

    if len(simplified.strip()) < 2:
        reason = "too_short"
    elif _is_non_chinese(simplified):
        reason = "non_chinese"
    else:
        custom_re = bundle.get("custom_blocked_re")
        if custom_re is not None:
            for match in custom_re.finditer(masked):
                matched_blocked.append({"term": match.group(0), "source": "custom_blocked"})

        builtin_hit = badvocab.hit_builtin_only(masked, disabled_keys=bundle["disabled_builtin_keys"])
        if builtin_hit:
            matched_blocked.append({"term": builtin_hit["term"], "source": builtin_hit["source"]})

        if matched_blocked:
            reason = "custom_blocked" if matched_blocked[0]["source"] == "custom_blocked" else "hard_vocab"
        else:
            rejection = textnorm.stage_or_malformed_rejection(masked)
            if rejection:
                reason = rejection

    pinyin_snapshot = load_pinyin_rules(pinyin_path)
    pinyin_result = match_pinyin(masked, pinyin_snapshot)
    matched_pinyin = [
        {"pinyin": h["pinyin"], "text": h["text"], "name": h.get("name") or h["pinyin"]}
        for h in pinyin_result.get("hits", [])
    ]
    if not reason and matched_pinyin:
        reason = "pinyin_rule"

    allowed = not bool(reason)
    reason_label = "已放行" if allowed else _REASON_LABELS.get(reason, reason)

    parts: list[str] = []
    if matched_allowed:
        parts.append(f"优先放行：{'、'.join(matched_allowed)}")
    if matched_builtin_disabled and allowed:
        parts.append(f"已放开内置词：{'、'.join(matched_builtin_disabled)}")
    if matched_blocked:
        blocked_desc = "、".join(
            f"{item['term']}（{'自定义禁用' if item['source'] == 'custom_blocked' else '内置禁用'}）"
            for item in matched_blocked
        )
        parts.append(f"触发禁用：{blocked_desc}")
    if matched_pinyin:
        pinyin_desc = "、".join(f"{h['text']}({h['pinyin']})" for h in matched_pinyin)
        parts.append(f"触发拼音规则：{pinyin_desc}")
    if not parts:
        parts.append("未命中任何禁用词、场控话术或拼音禁语规则" if allowed else reason_label)

    return {
        "text": raw,
        "simplified": simplified,
        "masked_text": masked,
        "allowed": allowed,
        "verdict": "pass" if allowed else "block",
        "reason": reason,
        "reason_label": reason_label,
        "matched_allowed": matched_allowed,
        "matched_blocked": matched_blocked,
        "matched_builtin_disabled": matched_builtin_disabled,
        "matched_pinyin": matched_pinyin,
        "summary": "；".join(parts),
    }
