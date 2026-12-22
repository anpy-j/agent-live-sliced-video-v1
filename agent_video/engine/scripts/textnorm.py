# -*- coding: utf-8 -*-
"""Shared text normalization and deterministic sentence-boundary rules.

字幕常写「150斤 / 90白鹅」，而 whisper 转写出「一百五十斤 / 九十白鹅」。
不归一就字符级对不上：对齐会被迫放宽，审计会把正确选段误报成
spoken_text_mismatch（实测相似度掉到 0.67–0.81，反复触发无意义的换段）。
cuts.py 与 audit_bounds.py 必须用同一份实现，否则两侧归一方式不一致。
"""
import re

try:
    from zhconv import convert as _zhconv_convert
except Exception:
    _zhconv_convert = None

# 轻量化高频繁简兜底映射表：当环境缺少 zhconv 时，保证 S2 规则匹配不被繁体绕过。
_TRAD_TO_SIMP = str.maketrans({
    "價": "价", "碼": "码", "預": "预", "單": "单", "發": "发", "貨": "货",
    "風": "风", "買": "买", "賣": "卖", "來": "来", "幫": "帮", "個": "个",
    "雙": "双", "萬": "万", "塊": "块", "鏈": "链", "車": "车", "號": "号",
    "搶": "抢", "給": "给", "點": "点", "關": "关", "註": "注", "這": "这",
    "們": "们", "樣": "样", "裏": "里", "裡": "里",
    "錢": "钱", "購": "购", "庫": "库", "現": "现", "場": "场", "間": "间",
    "開": "开", "殺": "杀", "劃": "划", "線": "线", "標": "标", "報": "报",
    "優": "优", "減": "减", "無": "无", "壓": "压", "專": "专", "櫃": "柜",
    "級": "级", "別": "别", "滿": "满", "細": "细", "節": "节", "圓": "圆",
    "選": "选", "閉": "闭", "數": "数", "幾": "几", "兩": "两", "億": "亿",
    "刪": "删", "掛": "挂", "頂": "顶", "後": "后", "臺": "台", "時": "时",
    "飛": "飞", "運": "运", "費": "费", "險": "险", "沒": "没", "夠": "够",
    "評": "评", "補": "补", "斷": "断", "還": "还", "對": "对", "說": "说",
    "話": "话", "讓": "让", "請": "请", "謝": "谢", "為": "为", "與": "与",
    "從": "从", "過": "过", "進": "进", "會": "会", "學": "学", "經": "经",
    "實": "实", "當": "当", "動": "动", "頭": "头", "見": "见", "長": "长",
    "門": "门", "問": "问", "體": "体", "機": "机", "氣": "气", "質": "质",
    "覺": "觉", "顏": "颜", "藍": "蓝", "紅": "红", "綠": "绿", "黃": "黄",
    "絨": "绒", "絲": "丝", "蠶": "蚕", "鵝": "鹅", "鴨": "鸭", "襯": "衬",
    "針": "针", "織": "织", "褲": "裤", "襪": "袜", "領": "领", "飾": "饰",
    "條": "条", "張": "张", "種": "种", "親": "亲", "膚": "肤", "軟": "软",
    "輕": "轻", "熱": "热", "涼": "凉", "適": "适", "應": "应", "該": "该",
    "確": "确", "認": "认", "識": "识", "記": "记", "訂": "订", "設": "设",
    "計": "计", "裝": "装", "顯": "显", "寬": "宽", "鬆": "松", "緊": "紧",
    "彈": "弹", "純": "纯", "華": "华", "倫": "伦", "麗": "丽", "蘭": "兰",
    "瑪": "玛", "達": "达", "奧": "奥", "馬": "马", "愛": "爱", "寶": "宝",
    "馳": "驰", "亞": "亚", "歐": "欧", "羅": "罗", "勞": "劳", "薩": "萨",
    "爾": "尔", "敵": "敌", "麥": "麦", "廠": "厂", "連": "连", "錯": "错",
    "難": "难", "雖": "虽", "並": "并", "僅": "仅", "儘": "尽", "盡": "尽",
    "處": "处", "備": "备", "準": "准", "帶": "带", "網": "网", "頁": "页",
    "圖": "图", "視": "视", "頻": "频", "檔": "档", "組": "组", "編": "编",
    "錄": "录", "銷": "销", "贈": "赠", "禮": "礼", "聯": "联", "係": "系",
    "繫": "系", "總": "总", "統": "统", "極": "极", "絕": "绝", "獨": "独",
    "藝": "艺", "術": "术", "師": "师", "製": "制", "業": "业", "產": "产",
    "國": "国", "際": "际", "銀": "银", "鐵": "铁", "銅": "铜", "鋁": "铝",
    "鑽": "钻", "環": "环", "錶": "表", "鏡": "镜", "傘": "伞", "皺": "皱",
    "摺": "折", "燙": "烫", "護": "护", "養": "养", "髒": "脏", "舊": "旧",
    "鮮": "鲜", "艷": "艳", "豔": "艳", "淺": "浅", "濃": "浓", "濕": "湿",
    "乾": "干", "淨": "净", "潔": "洁", "響": "响", "聲": "声", "聽": "听",
    "講": "讲", "談": "谈", "論": "论", "証": "证", "證": "证", "試": "试",
    "驗": "验", "測": "测", "壞": "坏", "爛": "烂", "醜": "丑", "變": "变",
    "換": "换", "揀": "拣", "擇": "择", "撐": "撑", "擔": "担", "擺": "摆",
    "攤": "摊", "擴": "扩", "攝": "摄", "擠": "挤", "擋": "挡", "撥": "拨",
    "撿": "捡", "擁": "拥", "擊": "击", "舉": "举", "興": "兴", "館": "馆",
    "餘": "余", "飽": "饱", "飲": "饮", "飯": "饭", "騷": "骚", "驚": "惊",
    "魚": "鱼", "鳥": "鸟", "鳳": "凤", "鳴": "鸣", "齊": "齐", "齡": "龄",
    "龍": "龙", "龜": "龟", "駝": "驼", "陽": "阳", "榮": "荣", "襲": "袭",
    "廣": "广", "東": "东", "義": "义", "烏": "乌", "溫": "温", "額": "额",
})


def to_simplified(text):
    """将繁体中文转为简体中文。优先使用 zhconv，缺少时回退内置高频繁简映射表。"""
    value = str(text or "")
    if not value:
        return ""
    if _zhconv_convert is not None:
        return _zhconv_convert(value, "zh-cn")
    return value.translate(_TRAD_TO_SIMP)


INCOMPLETE_END_RE = re.compile(
    r"(?:因为|所以|但是|而且|然后|如果|虽然|不过|并且|以及|或者|要是|只要|除非|比如|包括|接着)$"
)
CONTEXT_DEPENDENT_START_RE = re.compile(
    r"^(?:的(?!确)|然后|所以|但是|不过|而且|还有|因为|其实这个|这个的话|它的话|"
    r"那这个|这(?:条|套|双)(?:的话)?|穿上以后|腰部这里|它整个就是|你看这个)"
)
STAGE_CHATTER_RE = re.compile(
    r"(?:删掉|先删|再拍(?:一个|一下)|稍等(?:一下)?|给我拿|帮我置顶|"
    r"后台|催单|挂一个(?:链接|车|小黄车|号|商品)|上链接|报一下|"
    r"还有多少(?:件|条|双)|48小时(?:可以)?飞|"
    r"发货|物流|运费险|给我打个有|全没了|不够卖|预售|自己去看评价)"
)
MALFORMED_SPEECH_RE = re.compile(
    r"(?:羊毛手手|一定要把我告诉你|想给你做出这么漂(?:啊|呀|哎|哦|$)|"
    r"你很糟糕[，, ]*你好着急)"
)
_D = "零一二三四五六七八九"


def _int2cn(n):
    if n < 10:
        return _D[n]
    if n < 20:
        return "十" + (_D[n % 10] if n % 10 else "")
    if n < 100:
        return _D[n // 10] + "十" + (_D[n % 10] if n % 10 else "")
    if n < 1000:
        s = _D[n // 100] + "百"
        r = n % 100
        if r == 0:
            return s
        return s + ("零" + _D[r] if r < 10 else _int2cn(r))
    return str(n)


def cn_num(t):
    out, i = [], 0
    t = t or ""
    while i < len(t):
        if t[i].isdigit():
            j = i
            while j < len(t) and t[j].isdigit():
                j += 1
            out.append(_int2cn(int(t[i:j])))
            i = j
        else:
            out.append(t[i])
            i += 1
    return "".join(out)


def incomplete_ending(text):
    """Return an obvious dangling connector, otherwise None.

    Punctuation alone cannot make a trailing conjunction semantically complete, so it is
    stripped before the check.  This intentionally handles only deterministic cases; less
    certain semantic judgments remain outside the platform's automatic claims.
    """
    value = re.sub(r"[\s。！？!?…，,；;：:]+$", "", text or "")
    match = INCOMPLETE_END_RE.search(value)
    return match.group(0) if match else None


def context_dependent_start(text):
    """Return an obvious context-dependent opening connector, otherwise None."""
    value = re.sub(r"^[\s。！？!?…，,；;：:]+", "", text or "")
    match = CONTEXT_DEPENDENT_START_RE.search(value)
    return match.group(0) if match else None


def stage_or_malformed_rejection(text):
    """直接检测场控话术与病句，不受开头/结尾连词短路影响。"""
    value = re.sub(r"\s+", "", to_simplified(text or ""))
    if not value:
        return None
    if STAGE_CHATTER_RE.search(value):
        return "stage_chatter"
    if MALFORMED_SPEECH_RE.search(value):
        return "malformed_speech"
    return None


def content_rejection(text):
    """Return a high-confidence reason why a clip is not publishable speech.

    Keep this deterministic and deliberately conservative.  Ambiguous selling quality
    remains the planner's job, while obvious dependent fragments, production chatter,
    and known malformed ASR must never be used by automatic duration filling.
    """
    value = re.sub(r"\s+", "", to_simplified(text or ""))
    if not value:
        return "empty_text"
    opening = context_dependent_start(value)
    if opening:
        return "context_dependent_start"
    ending = incomplete_ending(value)
    if ending:
        return "incomplete_sentence"
    if STAGE_CHATTER_RE.search(value):
        return "stage_chatter"
    if MALFORMED_SPEECH_RE.search(value):
        return "malformed_speech"
    return None
