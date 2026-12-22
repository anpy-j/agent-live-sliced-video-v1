# -*- coding: utf-8 -*-
"""S2 规则粗筛（确定性）。

复用 ``badvocab``（违禁词/价格/库存/场控/绝对化/仿品货源等硬禁与正则），
外加时长/长度门禁、中文字符占比门禁，以及 normalize 后的近似去重。
命中即写 ``usable=False``、``reason=<规则名>``。

只做高置信度的确定性剔除；含糊的语义判断留给 S3。这里**不**因为
context_dependent_start / incomplete_sentence 就淘汰（子句已经保证不跨句，
残句由 S3 判），因此不会退化成旧的本地启发式兜底。

``badvocab`` 的账号层（``hard_add`` 等）需要显式加载；管线入口调用
:func:`activate_account_vocab`，命中即 ``hard_vocab``。该函数只影响进程内
``badvocab`` 全局词表，**改动需重启服务后才生效**。
"""
from __future__ import annotations

from agent_video.pinyin_rules import apply_rules, load_rules
from agent_video import vocab_rules as _vocab_rules

import difflib
import re
from typing import Any

from agent_video.engine.scripts import badvocab, textnorm
from agent_video.engine.scripts.prep import is_cjk

DEFAULT_MIN_DURATION = 0.8
DEFAULT_MAX_SIMILARITY = 0.9
_NORMALIZE_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")
_NEGATIONS_RE = re.compile(r"[不没无未非]")
_NUMBERS_RE = re.compile(r"\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万亿]+")
_HEIGHT_RE = re.compile(r"(\d+)\s*米\s*(\d+)")
_COLORS_RE = re.compile(
    r"(?:象牙白|牛油果绿|安可拉红|美拉德|雾霾蓝|复古蓝|水洗蓝|巧克力|"
    r"奶白色?|米白色?|本白色?|米黄色?|米灰色?|米杏色?|燕麦色?|焦糖色?|"
    r"卡其色?|奶茶色?|香槟色?|摩卡色?|咖啡色?|豆沙色?|藕粉色?|裸粉色?|"
    r"皮粉色?|酒红色?|砖红色?|玫红色?|枣红色?|姜黄色?|鹅黄色?|藏青色?|"
    r"藏蓝色?|宝蓝色?|天蓝色?|水蓝色?|深蓝色?|浅蓝色?|军绿色?|墨绿色?|"
    r"浅灰色?|深灰色?|炭灰色?|花灰色?|麻灰色?|银灰色?|青灰色?|"
    r"米色|杏色|卡色|咖色|驼色|棕色|褐色|黑色|白色|灰色|红色|粉色|"
    r"紫色|蓝色|绿色|黄色|橙色|橘色|金色|银色|青色|"
    r"黑|白|灰|红|粉|蓝|绿|黄|紫|棕|驼|咖|杏|橙|橘)"
)
_CONTENT_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fffA-Za-z0-9%]")
_EFFECTIVE_NON_CJK_RE = re.compile(
    r"(?<![A-Za-z])oversize(?![A-Za-z])"
    r"|\d+(?:\.\d+)?%"
    r"|\d+(?:\.\d+)?\s*(?:cm|mm|kg|g)(?![A-Za-z])"
    r"|\d+(?:\.\d+)?\s*(?:克|微米)"
    r"|(?<![A-Za-z])(?:cm|mm|kg|g)(?![A-Za-z])",
    re.I,
)

# 显式关闭账号词表（只用通用基础层）的取值。
_PROFILE_OFF = {"none", "off", "no", "0"}


def activate_account_vocab(path: str | None = None) -> str | None:
    """让 S2 使用账号级红线词表（默认 ``profiles/douyin-strict.json``）。

    精简管线此前只加载 ``badvocab`` 的通用基础层，账号词表里的 ``hard_add``
    （价格/现货/发货/库存/尺码/优惠券…）从未生效。这里在管线启动时显式加载账号
    词表：``_rule_reason`` 始终通过 ``badvocab.BAD_RE`` 动态取用，加载后立即生效。

    ``path`` 非空时使用它；显式传 ``none``/``off``/空串则回退到只用通用基础词表。
    未传 ``path`` 时：已有生效词表则沿用（不覆盖标注补丁），否则加载默认账号词表。
    返回实际生效的词表路径，未加载任何账号词表时返回 ``None``。本函数幂等。
    """
    if path is not None:
        normalized = str(path).strip()
        if normalized.lower() in _PROFILE_OFF or normalized == "":
            badvocab.set_profile({}, None)
            return None
        return badvocab.reload_profile(normalized).get("profile")
    if badvocab.PROFILE_SOURCE:
        return badvocab.PROFILE_SOURCE
    default = badvocab.default_profile_path()
    if not default:
        return None
    return badvocab.reload_profile(default).get("profile")


def normalize(text: str) -> str:
    """去掉标点/空白/大小写差异，只留可比较的字符。"""
    simplified = textnorm.to_simplified(text or "")
    return _NORMALIZE_RE.sub("", simplified).lower()


def _is_non_chinese(text: str) -> bool:
    """检查有效中文占比：分母去除标点空白，将版型/配比/单位计入有效内容。"""
    cjk_indices = {idx for idx, char in enumerate(text) if is_cjk(char)}
    if not cjk_indices:
        return True
    content_indices = {m.start() for m in _CONTENT_CHAR_RE.finditer(text)}
    if not content_indices:
        return True
    effective = set(cjk_indices)
    for match in _EFFECTIVE_NON_CJK_RE.finditer(text):
        for idx in range(match.start(), match.end()):
            if idx in content_indices:
                effective.add(idx)
    return len(effective) / len(content_indices) < 0.5


def _dedup_signature(text: str) -> tuple[str, tuple]:
    """生成去重键与语义保护签名（否定词、归一后数字、服装颜色词）。"""
    simplified = textnorm.to_simplified(text or "")
    normalized_height = _HEIGHT_RE.sub(r"\1.\2", simplified)
    key = normalize(normalized_height)
    protected = (
        tuple(_NEGATIONS_RE.findall(normalized_height)),
        tuple(_NUMBERS_RE.findall(normalized_height)),
        tuple(_COLORS_RE.findall(normalized_height)),
    )
    return key, protected


def _rule_reason(clause: dict[str, Any], min_duration: float,
                 vocab_bundle: dict[str, Any] | None = None) -> str | None:
    text = textnorm.to_simplified(str(clause.get("text") or ""))
    if len(text.strip()) < 2:
        return "too_short"
    if _is_non_chinese(text):
        return "non_chinese"
    vocab_check = badvocab.check_text(text, vocab_rules=vocab_bundle)
    if vocab_check["hit"]:
        return "hard_vocab"
    rejection = textnorm.stage_or_malformed_rejection(vocab_check["masked"])
    if rejection:
        return rejection
    try:
        if float(clause["end"]) - float(clause["start"]) < min_duration - 1e-9:
            return "duration_gate"
    except (KeyError, TypeError, ValueError):
        return "invalid_bounds"
    return None


def filter_clauses(clauses: list[dict[str, Any]],
                   min_duration: float = DEFAULT_MIN_DURATION,
                   max_similarity: float = DEFAULT_MAX_SIMILARITY,
                   pinyin_rules: dict | None = None) -> list[dict[str, Any]]:
    """就地写 ``usable``/``reason`` 并返回同一列表。"""
    vocab_bundle = _vocab_rules.load_vocab_rules()
    for clause in clauses:
        clause["usable"] = True
        clause["reason"] = ""
    for clause in clauses:
        reason = _rule_reason(clause, min_duration, vocab_bundle=vocab_bundle)
        if reason:
            clause["usable"] = False
            clause["reason"] = reason

    apply_rules(
        clauses,
        pinyin_rules if pinyin_rules is not None else load_rules(),
        text_transform=lambda raw: _vocab_rules.mask_allowed(raw, rules=vocab_bundle)[0],
    )

    kept: list[tuple[str, tuple]] = []
    for clause in clauses:
        if not clause["usable"]:
            continue
        # Similar spelling is not sufficient evidence when polarity, amounts, or colors
        # differ. Keep both for S3/S4 instead of deleting a conflicting claim.
        key, protected = _dedup_signature(str(clause.get("text") or ""))
        duplicate = False
        for previous, previous_protected in kept:
            if key and protected == previous_protected and (
                    key == previous or difflib.SequenceMatcher(None, key, previous).ratio()
                    >= max_similarity):
                duplicate = True
                break
        if duplicate:
            clause["usable"] = False
            clause["reason"] = "duplicate"
        else:
            kept.append((key, protected))
    return clauses


def reject_hit(clause: dict[str, Any]) -> str | None:
    """返回导致淘汰的**字面命中**（可回填词表），结构性命中返回 None。

    只有 ``hard_vocab`` 的命中来自可配置词表；话术/病句命中来自 textnorm
    内置正则，不能靠词表增删，返回 None 以便标注端标为「无法自动成规」。
    """
    if str(clause.get("reason") or "") != "hard_vocab":
        return None
    return badvocab.hit(textnorm.to_simplified(str(clause.get("text") or "")))
