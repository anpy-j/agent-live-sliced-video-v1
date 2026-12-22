# -*- coding: utf-8 -*-
"""本地合规词表（唯一合规词源）。

分两层：

- **硬禁**：命中即整句淘汰，不进入候选、不进入成片。
- **复核**：只标记，让调用方核对时效与上下文后决定。

基础词表是通用默认。账号级差异（例如把「价格/现货/发货/快飞」也当硬禁）
不改代码，用词表配置 JSON 覆盖：

    DOUYIN_VOCAB_PROFILE=<project>/agent_video/engine/profiles/douyin-strict.json

配置键（全部可选）：

    hard_add / hard_remove          增删硬禁词
    review_add / review_remove      增删复核词
    hard_regex_add / hard_regex_remove
    review_regex_add / review_regex_remove
    secondary_products              副商品词表（正则片段，供 audit_bounds 用）
    secondary_attributes            副商品属性词表（正则片段）

硬禁优先：同一个词同时出现在两层时，一律按硬禁处理。
`run_slice.py` 默认使用随包提供的 `profiles/douyin-strict.json` 并把它写进子进程环境；
直接调用底层脚本时不带配置，只是通用默认。
"""
import json
import os
import re

try:
    from .textnorm import to_simplified as _to_simplified
except ImportError:
    from textnorm import to_simplified as _to_simplified

HARD_PLAIN = [
    # 链接及引流
    "上链接", "放链接", "开链接", "挂链接", "一号链接", "链接上车", "小黄车",
    "上车", "链接", "宝子们拍", "点击下方", "左下方",
    # 直播状态
    "直播间", "开播", "下播", "直播", "场控",
    # 销售结果与强催单
    "卖出去", "卖爆", "卖空", "售罄", "爆单", "卖了多少单",
    "快拍", "拍它", "拍一单", "加单", "上单", "单量", "秒杀", "抢购",
    # 任何形式的报价：专柜价也是价格
    "售价", "专柜价", "专柜售价", "原价", "划线价", "标价", "报价",
    # 品牌 / 大牌名：未经授权的品牌名一律不进成片（命中即硬禁）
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
]

REVIEW_PLAIN = [
    # 库存、履约与价格：可能有效，但要核对时效和上下文
    "下单", "拍下", "发货", "现货", "库存", "快飞", "价格", "到手价", "优惠价", "福利价",
    "打折", "折扣", "降价", "多少钱", "限量", "专柜",
]

HARD_REGEX = [
    r"\d+\s*单",          # 300单 / 上100单
    r"[一二三四五六七八九十百千]+\s*单",
    r"\d{1,3}(?:,\d{3})+",  # 逗号千分位数字几乎都是报价，例如 5,980专柜售价
    # 「小香」只在品牌语境命中；「小香风/小香外套/小香款/小香的羊毛」放行。
    r"小香(?![风風]|外套|款|的羊毛)",
]
REVIEW_REGEX = [r"多少\s*钱", r"多钱", r"几\s*折"]

# 副商品判定的默认词表（女装场景）。换类目时用配置覆盖。
_DEFAULT_SECONDARY_PRODUCTS = "牛仔裤|裤子|半裙|裙子|外套|衬衫|打底(?:衫)?|内搭|鞋子|包包"
_DEFAULT_SECONDARY_ATTRIBUTES = "中腰|低腰|矮腰|高腰|裤长|弹力|尺码|版型|面料|材质|颜色"
SECONDARY_PRODUCTS = _DEFAULT_SECONDARY_PRODUCTS
SECONDARY_ATTRIBUTES = _DEFAULT_SECONDARY_ATTRIBUTES

DEFAULT_PROFILE_NAME = "douyin-strict.json"


def default_profile_path():
    """随包提供的账号级词表；run_slice 默认使用它。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "profiles", DEFAULT_PROFILE_NAME)
    return path if os.path.isfile(path) else None


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return [str(x) for x in value if str(x).strip()]


def _dedup(values):
    seen, out = set(), []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def load_profile(path=None):
    """读入一份词表配置；文件不存在或不可解析时返回空配置（不抛异常）。"""
    path = path or os.environ.get("DOUYIN_VOCAB_PROFILE")
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _merge(base, add, remove):
    out = [x for x in base if x not in set(remove)]
    out.extend(x for x in add if x not in out)
    return _dedup(out)


def _build(profile):
    hard = _merge(HARD_PLAIN, _as_list(profile.get("hard_add")),
                  set(_as_list(profile.get("hard_remove"))))
    review = _merge(REVIEW_PLAIN, _as_list(profile.get("review_add")),
                    set(_as_list(profile.get("review_remove"))))
    hard_re = _merge(HARD_REGEX, _as_list(profile.get("hard_regex_add")),
                     set(_as_list(profile.get("hard_regex_remove"))))
    review_re = _merge(REVIEW_REGEX, _as_list(profile.get("review_regex_add")),
                       set(_as_list(profile.get("review_regex_remove"))))
    # 硬禁优先：出现在硬禁里的词不再作为「复核」提示，避免同一条同时报两级。
    review = [x for x in review if x not in set(hard)]
    return hard, review, hard_re, review_re


_LAYER_KEYS = ("hard_add", "review_add", "hard_regex_add", "review_regex_add",
               "hard_remove", "review_remove", "hard_regex_remove", "review_regex_remove")


def merge_profiles(*profiles):
    """把多份词表配置按顺序叠加成一份（用于「账号级基础 + 标注补丁」）。"""
    out: dict = {}
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        for key in _LAYER_KEYS:
            values = _as_list(profile.get(key))
            if values:
                bucket = out.setdefault(key, [])
                bucket.extend(value for value in values if value not in bucket)
        for key in ("secondary_products", "secondary_attributes"):
            if profile.get(key):
                out[key] = str(profile[key])
    return out


PROFILE: dict = {}
PROFILE_SOURCE: str | None = None
HARD: list = []
REVIEW: list = []
HARD_RES: list = []
REVIEW_RES: list = []
BAD_RE: re.Pattern = re.compile(r"(?!x)x")
REVIEW_RE: re.Pattern = re.compile(r"(?!x)x")
_PROFILE_GEN: int = 0
_BUILTIN_RE_CACHE: dict[tuple[int, frozenset[str]], tuple[re.Pattern | None, re.Pattern | None]] = {}


def _hard_plain_pattern(term):
    # 「身上」+「单纯/单薄/单穿」是穿着描述，不是直播催单「上单」。
    # S4 合并相邻 ASR 子句后仍需检查真正跨子句出现的禁词，不能靠加分隔符规避。
    if term == "上单":
        return r"(?<!身)上单"
    return re.escape(term)


def _apply(profile, source=None):
    """用一份已确定的配置重建全局词表与正则。"""
    global PROFILE, PROFILE_SOURCE, HARD, REVIEW, HARD_RES, REVIEW_RES, BAD_RE, REVIEW_RE
    global SECONDARY_PRODUCTS, SECONDARY_ATTRIBUTES, _PROFILE_GEN
    PROFILE = profile if isinstance(profile, dict) else {}
    PROFILE_SOURCE = source
    HARD, REVIEW, HARD_RES, REVIEW_RES = _build(PROFILE)
    SECONDARY_PRODUCTS = str(PROFILE.get("secondary_products") or _DEFAULT_SECONDARY_PRODUCTS)
    SECONDARY_ATTRIBUTES = str(PROFILE.get("secondary_attributes")
                               or _DEFAULT_SECONDARY_ATTRIBUTES)
    BAD_RE = re.compile("|".join([_hard_plain_pattern(p) for p in HARD]
                                 + [f"(?:{p})" for p in HARD_RES]), re.I)
    REVIEW_RE = re.compile("|".join([re.escape(p) for p in REVIEW]
                                    + [f"(?:{p})" for p in REVIEW_RES]), re.I)
    _PROFILE_GEN += 1
    _BUILTIN_RE_CACHE.clear()


def _refresh():
    path = os.environ.get("DOUYIN_VOCAB_PROFILE")
    _apply(load_profile(path), path)


def reload_profile(path=None):
    """按文件（或 ``DOUYIN_VOCAB_PROFILE``）重新加载词表，供规则热更新用。

    ``path`` 非空时先写入环境变量再加载；调用方模块（如 ``filter``）必须通过
    ``badvocab.BAD_RE`` 动态取用才会生效。
    """
    if path is not None:
        os.environ["DOUYIN_VOCAB_PROFILE"] = str(path)
    _refresh()
    return summary()


def set_profile(profile, source=None):
    """直接使用一份**已合并**的配置（不读文件/环境变量），并热加载。"""
    _apply(profile, source)
    return summary()


_refresh()


def _load_dynamic_vocab_rules():
    try:
        from agent_video.vocab_rules import load_vocab_rules
    except Exception:
        return None
    try:
        return load_vocab_rules()
    except Exception:
        return None


def _effective_builtin_patterns(disabled_keys=None):
    disabled = frozenset(disabled_keys or ())
    key = (_PROFILE_GEN, disabled)
    cached = _BUILTIN_RE_CACHE.get(key)
    if cached is not None:
        return cached
    active_hard = [
        p for p in HARD
        if _to_simplified(p).lower() not in disabled and str(p).lower() not in disabled
    ]
    active_res = [
        p for p in HARD_RES
        if _to_simplified(p).lower() not in disabled and str(p).lower() not in disabled
    ]
    plain_re = re.compile("|".join(_hard_plain_pattern(p) for p in active_hard), re.I) if active_hard else None
    regex_re = re.compile("|".join(f"(?:{p})" for p in active_res), re.I) if active_res else None
    _BUILTIN_RE_CACHE[key] = (plain_re, regex_re)
    return plain_re, regex_re


def hit_builtin_only(masked_text, disabled_keys=None):
    """在已屏蔽放行词的文本上匹配内置硬禁词与正则（跳过已放开的内置词）。"""
    if not masked_text:
        return None
    plain_re, regex_re = _effective_builtin_patterns(disabled_keys)
    if plain_re is not None:
        m = plain_re.search(masked_text)
        if m:
            return {"term": m.group(0), "source": "builtin_blocked"}
    if regex_re is not None:
        m = regex_re.search(masked_text)
        if m:
            return {"term": m.group(0), "source": "builtin_regex"}
    return None


def check_text(text, vocab_rules=None):
    """执行完整 S2 词表判定：繁转简 -> 放行词优先屏蔽 -> 自定义禁用 -> 内置禁用。"""
    simplified = _to_simplified(text or "")
    bundle = vocab_rules if vocab_rules is not None else _load_dynamic_vocab_rules()
    if bundle is not None:
        from agent_video.vocab_rules import custom_blocked_hit, mask_allowed
        masked, allowed_hits = mask_allowed(simplified, rules=bundle)
        custom_hit = custom_blocked_hit(masked, rules=bundle)
        if custom_hit:
            return {
                "hit": custom_hit,
                "source": "custom_blocked",
                "simplified": simplified,
                "masked": masked,
                "allowed_hits": allowed_hits,
            }
        builtin = hit_builtin_only(masked, disabled_keys=bundle.get("disabled_builtin_keys"))
        if builtin:
            return {
                "hit": builtin["term"],
                "source": builtin["source"],
                "simplified": simplified,
                "masked": masked,
                "allowed_hits": allowed_hits,
            }
        return {
            "hit": None,
            "source": None,
            "simplified": simplified,
            "masked": masked,
            "allowed_hits": allowed_hits,
        }
    m = BAD_RE.search(simplified)
    return {
        "hit": m.group(0) if m else None,
        "source": "builtin_blocked" if m else None,
        "simplified": simplified,
        "masked": simplified,
        "allowed_hits": [],
    }


def hit(text):
    """返回命中的违禁词，无命中返回 None。"""
    return check_text(text)["hit"]


def review_hits(text):
    """返回所有需上下文复核的命中，去重且保留出现顺序。"""
    return list(dict.fromkeys(m.group(0) for m in REVIEW_RE.finditer(_to_simplified(text or ""))))


def summary():
    """词表生效状况，写进 pipeline 摘要供排查（只报数量与来源，不泄词表内容）。"""
    return {"profile": PROFILE_SOURCE,
            "hard": len(HARD), "review": len(REVIEW),
            "hard_regex": len(HARD_RES), "review_regex": len(REVIEW_RES)}
