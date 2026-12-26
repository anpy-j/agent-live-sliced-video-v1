# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）抖音严格合规二次过滤（防 S2 漏网同音价格/券、大牌谐音款号与广告法极限词）。"""
from __future__ import annotations

import re
from typing import Any

# 主人明确放行表述：先掩码，绝不误杀
_WHITELIST_RE = re.compile(
    r"(?:万元级别?|穿进专柜毫无压力|穿去专柜毫无压力)"
)

# 1) 奢侈品/大牌名称、Whisper 同音/近音、专柜款号及仿大牌表述
_LUXURY_BRAND_RE = re.compile(
    r"(?:"
    r"max\s*mara|maslara|masmaro|masamara|mass\s*morrow|mmar|マックスマロ|马斯玛罗|麦丝玛拉|"
    r"manuela|麦牛埃拉|101801|(?:^|[^\d])1018(?:$|[^\d])|四大金刚|"
    r"loro\s*piana|罗尔平安娜|罗洛皮亚纳|诺悠翩雅|"
    r"香奈儿|chanel|爱马仕|herm[eè]s|迪奥|(?:^|[^a-z])dior(?:$|[^a-z])|"
    r"古驰|(?:^|[^a-z])gucci(?:$|[^a-z])|普拉达|(?:^|[^a-z])prada(?:$|[^a-z])|"
    r"路易威登|巴宝莉|burberry|香家|马家|"
    r"大牌同款|专柜同款|平替|高仿|原单复刻|一比一复刻|1比1复刻"
    r")",
    re.IGNORECASE,
)

# 2) S2 漏网价格、数字报价、同音优惠券（有圈/顶圈）、满减（瞒减）与折扣
#    严格保护面料/尺寸/气候/耐穿数字（10微米/78/22/120厘米/1%到5%/零下30度/穿20年/2026年/拿到手）
_PRICE_COUPON_RE = re.compile(
    r"(?:"
    r"有[圈券]\s*\d+|"
    r"(?:领|顶|用|叠|抢|点)[圈券]|"
    r"[满瞒]减|凑单|拍一发[二两三四五\d]|买一送一|限时秒杀|"
    r"(?:券后|到手价|折后|活动价|直播价|一口价|特价|直降|立减)\s*\d{2,5}|"
    r"(?<!拿)到手\s*\d{2,5}|"
    r"(?:只要|只卖|卖到|卖你|开到|开了|报价)\s*\d{2,5}|"
    r"(?:^|[^\d])\d{3,5}\s*(?:出头|起步|多买|多块|块钱|元(?:起|买|拿)?|加吧)|"
    r"(?:要|卖|得|给到)\s*\d{1,2}\s*到\s*\d{3,5}|"
    r"(?:要|卖|得)\s*\d{3,5}\s*多|"
    r"(?:^|[^\d])\d{3,5}\s*(?:多|出头|起步)?\s*(?:买|拿下|入手|拍下|带走)|"
    r"(?:^|[^\d])(?:[1-9]\d{3}\s*[1-9]\d{3})(?:$|[^\d])|"
    r"的话\s*(?:[1-9]\d{2,4})(?:$|[^\d%厘米微毂斤年])|"
    r"几百块|几千块|大几千|小几千|"
    r"(?<!\d)\d(?:\.\d)?\s*折"
    r")"
)

# 3) 广告法极限词
_SUPERLATIVE_RE = re.compile(
    r"(?:"
    r"最贵|全网第一|绝对第一|整个互联网的第一|互联网第一|全网最低|全网最好|全网独一|"
    r"史上最[强低贵好]|第一品牌|顶级品牌|顶级大牌|国家级|最高版本"
    r")"
)

# 4) 明显直播间加库存/售罄/报销量与尺码自报话术（绝不误杀 1米5几小个子 / 90几不超100厘米 / 零下30度 / 70桑蚕丝 / 万元级别）
_LIVE_STOCK_RE = re.compile(
    r"(?:"
    r"再帮我加\s*\d+\s*[条件双]|最多给到\s*\d+\s*件|马上\s*\d+\s*件了|都\s*\d+\s*多件了|"
    r"(?:都)?卖完了|卖完啦|卖网子|没货了|断货了|断码了|已售罄|售罄|"
    r"最后\s*[一二两三四五六七八九十\d]+\s*[条件双单波]|"
    r"(?:还有|只剩|剩余)\s*(?:最后)?\s*[一二两三四五六七八九十\d]+\s*[条件双单]|"
    r"余量(?:不多|很少|有限|告急|只剩)?"
    r")"
)

_LIVE_SIZE_SELF_REPORT_RE = re.compile(
    r"(?:"
    r"我(?:身上|今天|现在|目前)?穿的是\s*(?:(?:XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL)(?:码|的|呀|啊|$|[^A-Za-z0-9])|[一二三四五六七八九十\d]+\s*码|均码|大码|小码|中码)|"
    r"(?:^|[^A-Za-z0-9])(?:XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL)\s*码"
    r")",
    re.IGNORECASE,
)

# 5) 直播间串场开场白（禁止做 Hook）
_LIVESTREAM_TRANSITION_OPENING_RE = re.compile(
    r"^(?:没有买|没买|没抢到|刚才买了|上一款|下一款|接下来给大家|下面给大家|我再给大家|姐妹们今天给大家)"
)


def check_pro_cut_compliance(text: str) -> str | None:
    """检查单条子句是否命中抖音严格合规二次拦截；合规返回 None，违规返回简短原因。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    masked = _WHITELIST_RE.sub("", raw)
    if _LUXURY_BRAND_RE.search(masked):
        return "命中大牌名/谐音/专柜款号"
    if _PRICE_COUPON_RE.search(masked):
        return "命中价格/同音优惠券/折扣"
    if _SUPERLATIVE_RE.search(masked):
        return "命中广告法极限词"
    if _LIVE_STOCK_RE.search(masked):
        return "命中直播间库存/售罄/销量场控"
    if _LIVE_SIZE_SELF_REPORT_RE.search(masked):
        return "命中直播间尺码自报/尺码答疑"
    return None


def is_livestream_transition_opening(text: str) -> bool:
    """识别抖音路人听不懂的直播间串场开场白（如「没有买双排扣的可以看一下这一件」）。"""
    raw = str(text or "").strip()
    if not raw:
        return False
    return bool(_LIVESTREAM_TRANSITION_OPENING_RE.match(raw))


def filter_compliant_clauses(clauses: list[dict[str, Any]]
                             ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """对输入子句执行轻量确定性合规二次过滤，返回 (合规保留子句, 拦截明细)。"""
    kept: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    for clause in clauses:
        reason = check_pro_cut_compliance(str(clause.get("text") or ""))
        if reason is not None:
            blocked.append({
                "id": int(clause["id"]),
                "text": str(clause.get("text") or ""),
                "reason": reason,
            })
        else:
            kept.append(clause)
    return kept, blocked
