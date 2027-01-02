# -*- coding: utf-8 -*-
"""独立发布质检门（一票否决）：繁转简确定性合规硬闸门 + AI 4 项总检 + 绿灯/黄灯分级。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from agent_video.engine.scripts.textnorm import to_simplified as _repo_to_simplified

from .models import LiteClause, QualityGateReport
from .semantic import LlmJsonFn, invoke_llm_json

# 补充高频繁→简映射表（在仓库 textnorm.to_simplified 之上兜底，覆盖真实 Whisper 常见繁体字）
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
        "給": "给", "買": "买", "注": "注", "車": "车", "黃": "黄", "帶": "带", "進": "进",
        "毫": "毫", "圍": "围", "長": "长", "彈": "弹", "顏": "颜", "質": "质", "廠": "厂",
        "敵": "敌", "倫": "伦", "爾": "尔", "蘭": "兰", "馬": "马", "馳": "驰", "達": "达",
        "瑪": "玛", "歐": "欧", "迪": "迪", "凱": "凯", "麗": "丽", "實": "实", "際": "际",
        "樣": "样", "還": "还", "裡": "里", "裏": "里", "邊": "边",
        # 真实 Whisper 直播女装高频繁体补全
        "貴": "贵", "麼": "么", "嗎": "吗", "於": "于", "務": "务", "奮": "奋", "搖": "摇",
        "暫": "暂", "樹": "树", "櫻": "樱", "歡": "欢", "歲": "岁", "疊": "叠", "糾": "纠",
        "紗": "纱", "紹": "绍", "結": "结", "腸": "肠", "薦": "荐", "訪": "访", "訴": "诉",
        "誰": "谁", "調": "调", "諒": "谅", "貝": "贝", "賬": "账", "較": "较", "鄭": "郑",
        "釘": "钉", "鐘": "钟", "鍾": "钟", "傷": "伤", "償": "偿", "兒": "儿", "內": "内",
        "剛": "刚", "媽": "妈", "島": "岛", "戰": "战", "戶": "户", "捨": "舍", "據": "据",
        "曬": "晒", "濟": "济", "畫": "画", "瘋": "疯", "盤": "盘", "簡": "简", "紮": "扎",
        "縮": "缩", "賀": "贺", "賺": "赚", "辦": "办", "辯": "辩", "遞": "递", "電": "电",
        "願": "愿", "騙": "骗", "妳": "你", "纔": "才", "麵": "面", "佈": "布", "沖": "冲",
        "寫": "写", "讀": "读", "語": "语", "課": "课", "書": "书", "詞": "词", "夢": "梦",
        "戀": "恋", "態": "态", "懷": "怀", "憶": "忆", "懶": "懒", "戲": "戏", "掃": "扫",
        "拋": "抛", "採": "采", "損": "损", "攜": "携", "歸": "归", "殘": "残", "殺": "杀",
        "殼": "壳", "毀": "毁", "畢": "毕", "漢": "汉", "溝": "沟", "漲": "涨", "潛": "潜",
        "濤": "涛", "濫": "滥", "濱": "滨", "灑": "洒", "灘": "滩", "灣": "湾", "爐": "炉",
        "爛": "烂", "煙": "烟", "燒": "烧", "營": "营", "燦": "灿", "爍": "烁", "爭": "争",
        "牆": "墙", "狹": "狭", "獵": "猎", "豬": "猪", "貓": "猫", "獻": "献", "獎": "奖",
        "猶": "犹", "獄": "狱", "獅": "狮", "獸": "兽", "監": "监", "蓋": "盖", "眾": "众",
        "睜": "睁", "瞞": "瞒", "矚": "瞩", "矯": "矫", "礎": "础", "碩": "硕", "礙": "碍",
        "禱": "祷", "積": "积", "稱": "称", "穩": "稳", "穀": "谷", "窮": "穷", "竊": "窃",
        "競": "竞", "筆": "笔", "箋": "笺", "範": "范", "築": "筑", "籌": "筹", "簽": "签",
        "籃": "篮", "籠": "笼", "籤": "签", "納": "纳", "紛": "纷", "紙": "纸", "絡": "络",
        "綁": "绑", "綜": "综", "維": "维", "綿": "绵", "緩": "缓", "緯": "纬", "練": "练",
        "縛": "缚", "縫": "缝", "縱": "纵", "繁": "繁", "繞": "绕", "繪": "绘", "繳": "缴",
        "續": "续", "罰": "罚", "罵": "骂", "罷": "罢", "習": "习", "聰": "聪", "職": "职",
        "肅": "肃", "脅": "胁", "脈": "脉", "脫": "脱", "臉": "脸", "臘": "腊", "膠": "胶",
        "膩": "腻", "腫": "肿", "腳": "脚", "臟": "脏", "艙": "舱", "艦": "舰", "艱": "艰",
        "茲": "兹", "莊": "庄", "葉": "叶", "蔥": "葱", "蔣": "蒋", "蕭": "萧", "藏": "藏",
        "藥": "药", "蘆": "芦", "蘇": "苏", "虛": "虚", "虧": "亏", "蟲": "虫", "規": "规",
        "覽": "览", "觀": "观", "觸": "触", "訊": "讯", "討": "讨", "訓": "训", "託": "托",
        "許": "许", "診": "诊", "詢": "询", "詩": "诗", "詳": "详", "誇": "夸", "誌": "志",
        "誓": "誓", "誕": "诞", "誘": "诱", "誠": "诚", "誤": "误", "諾": "诺", "謀": "谋",
        "謂": "谓", "謠": "谣", "謹": "谨", "譯": "译", "議": "议", "譽": "誉", "讚": "赞",
        "貞": "贞", "負": "负", "財": "财", "貢": "贡", "貧": "贫", "販": "贩", "貪": "贪",
        "貫": "贯", "責": "责", "貯": "贮", "貸": "贷", "貼": "贴", "資": "资", "賈": "贾",
        "賄": "贿", "賃": "赁", "賂": "赂", "贓": "赃", "賑": "赈", "賒": "赊", "賦": "赋",
        "賭": "赌", "賴": "赖", "賽": "赛", "贊": "赞", "贏": "赢", "贖": "赎", "趕": "赶",
        "趙": "赵", "趨": "趋", "跡": "迹", "踐": "践", "踴": "踊", "躍": "跃", "軌": "轨",
        "軍": "军", "軒": "轩", "載": "载", "輔": "辅", "輛": "辆", "輝": "辉", "輩": "辈",
        "輪": "轮", "輯": "辑", "輸": "输", "轉": "转", "轍": "辙", "轟": "轰", "辭": "辞",
        "農": "农", "週": "周", "違": "违", "遙": "遥", "遜": "逊", "遠": "远", "遭": "遭",
        "遲": "迟", "遷": "迁", "遺": "遗", "邁": "迈", "邏": "逻", "鄉": "乡", "鄧": "邓",
        "鄰": "邻", "醫": "医", "醬": "酱", "釀": "酿", "釋": "释", "釣": "钓", "鈴": "铃",
        "銘": "铭", "鋪": "铺", "鋒": "锋", "錫": "锡", "錦": "锦", "鍵": "键", "鎮": "镇",
        "閏": "闰", "閒": "闲", "閣": "阁", "閱": "阅", "闆": "板", "闡": "阐", "際": "际",
        "陰": "阴", "陳": "陈", "陸": "陆", "隆": "隆", "隊": "队", "階": "阶", "障": "障",
        "隱": "隐", "隸": "隶", "雜": "杂", "雞": "鸡", "離": "离", "雲": "云", "霧": "雾",
        "靜": "静", "韓": "韩", "韻": "韵", "頁": "页", "項": "项", "順": "顺", "須": "须",
        "頑": "顽", "顧": "顾", "頓": "顿", "頒": "颁", "頗": "颇", "顆": "颗", "題": "题",
        "類": "类", "飢": "饥", "飼": "饲", "餅": "饼", "饒": "饶", "駐": "驻", "駕": "驾",
        "駿": "骏", "騎": "骑", "驅": "驱", "髮": "发", "鬍": "胡", "鬥": "斗", "鬧": "闹",
        "鬱": "郁", "魯": "鲁", "鯨": "鲸", "鴉": "鸦", "鴻": "鸿", "鶴": "鹤", "鷹": "鹰",
        "黨": "党", "齒": "齿",
        # Phase 3.1 补漏：高频女装/场景繁体
        "參": "参", "飄": "飘", "約": "约", "緻": "致", "紡": "纺", "繡": "绣", "釦": "扣",
        "鍊": "链", "憂": "忧", "慮": "虑", "繃": "绷", "悶": "闷", "遊": "游",
    }
)
# 上下文敏感的 著 -> 着（保留 著名/著作/显著 等书面词）
_ZHU_KEEP_BEFORE = set("显卓原名土编合专遗巨昭论译")
_ZHU_KEEP_AFTER = set("名作称述者")

# 异常语速/疑似截断硬阈值：有效汉字 >= 8 且时长 < 0.45s
ABNORMAL_SPEECH_MIN_CJK = 8
ABNORMAL_SPEECH_MAX_SECONDS = 0.45

# AI 直发成片时长硬门禁与智能短素材保护阈值
DIRECT_PUBLISH_HARD_MIN_SECONDS = 90.0
DIRECT_PUBLISH_TARGET_MIN_SECONDS = 95.0
DIRECT_PUBLISH_TARGET_MAX_SECONDS = 130.0
DIRECT_PUBLISH_SOFT_MAX_SECONDS = 140.0
SHORT_SOURCE_THRESHOLD_SECONDS = 95.0
SHORT_SOURCE_RELAX_RATIO = 0.65
MICRO_SOURCE_THRESHOLD_SECONDS = 15.0
MICRO_SOURCE_RELAX_RATIO = 0.30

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

# 通用结构化违规模式（交易/报价/尺码/履约/仿品复刻/原版大货对比/品牌定制/直播场控）
_GENERIC_HARD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("报价数字", re.compile(r"(?<!\d)\d{4,6}\s*[多来几]?(?!\s*(?:年|克|支|针|密|cm|厘米|毫米|ml|毫升))")),
    ("数字尺码", re.compile(r"(?<!\d)(?:[2-4]\d|50)\s*码")),
    ("字母尺码", re.compile(r"(?<![A-Za-z])(?:XXS|XS|S|M|L|XL|XXL|2XL|3XL|均)\s*码", re.IGNORECASE)),
    ("销量报数", re.compile(r"卖了?\s*\d{2,6}\s*[多来几]?\s*(?:条|件|单|个|套)")),
    ("库存翻单", re.compile(r"(?:余量|替余亮|不翻单|翻单|加单|补单|尾单|截单|抢单|最后\d+[单件条]|只剩\d+[单件条])")),
    ("原版大货对比", re.compile(r"(?:原版|大货|打版|照着做|哪个是原|圆版)")),
    ("仿品复刻", re.compile(r"(?:完美复刻|复刻|高仿|原单|尾货|1比1|一比一|1:1|同厂|专柜同步)")),
    ("品牌定制擦边", re.compile(r"(?:品牌定制|大牌定制|专柜同款|专柜同源|代工厂|原厂尾单)")),
    ("大牌侵权", re.compile(r"(?:miu\s*miu|缪缪|mewm|mewmew|香奈儿|迪奥|爱马仕|普拉达|施华洛世奇)", re.IGNORECASE)),
    ("直播场控", re.compile(r"(?:一号链接|1号链接|小黄车|左下角链接|点个关注|亮灯牌|上灯牌|扣1|拍1|改价|公屏打|设置品|二摄电|慎拍|别拍|不要拍|抢拍)")),
    ("履约时效", re.compile(r"(?:几天发|马上发|今天发|明天发|现货发|预售\d+天|包邮|顺丰直发)")),
)

AI_GATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "score": {"type": "integer", "minimum": 0, "maximum": 100},
        "hook_ok": {"type": "boolean"},
        "structure_flow_ok": {"type": "boolean"},
        "single_product_ok": {"type": "boolean"},
        "fluency_ok": {"type": "boolean"},
        "compliance_ok": {"type": "boolean"},
        "blockers": {"type": "array", "items": {"type": "string"}},
        "blocker_clause_ids": {
            "type": "array",
            "items": {"type": "integer", "minimum": 0},
        },
        "revision_advice": {"type": "string"},
        "warnings": {"type": "array", "items": {"type": "string"}},
    },
    "required": [
        "score",
        "hook_ok",
        "structure_flow_ok",
        "single_product_ok",
        "fluency_ok",
        "compliance_ok",
        "blockers",
        "blocker_clause_ids",
        "revision_advice",
        "warnings",
    ],
}


def _convert_zhu_to_zhe(text: str) -> str:
    if "著" not in text:
        return text
    chars = list(text)
    n = len(chars)
    for i, ch in enumerate(chars):
        if ch != "著":
            continue
        prev_ch = chars[i - 1] if i > 0 else ""
        next_ch = chars[i + 1] if i + 1 < n else ""
        if prev_ch in _ZHU_KEEP_BEFORE or next_ch in _ZHU_KEEP_AFTER:
            continue
        chars[i] = "着"
    return "".join(chars)


def to_simplified(text: str) -> str:
    """繁转简归一（先复用仓库 textnorm.to_simplified，再叠加扩充映射表与 著→着 语境转换）。"""
    raw = _repo_to_simplified(str(text or ""))
    raw = raw.translate(_TRAD_TO_SIMP_TABLE)
    return _convert_zhu_to_zhe(raw)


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


def _effective_clause_duration(clause: LiteClause) -> float:
    """计算子句有效时长：优先 target_start/end，其次考虑 source 映射时长与时间线时长。"""
    if clause.target_start is not None and clause.target_end is not None:
        return max(0.0, float(clause.target_end) - float(clause.target_start))
    dur = clause.duration
    if clause.source_end > clause.source_start:
        src_dur = (float(clause.source_end) - float(clause.source_start)) / max(float(clause.speed or 1.0), 1e-4)
        return min(dur, src_dur) if dur > 0 else src_dur
    return dur


def compute_clauses_duration(clauses: list[LiteClause]) -> float:
    """计算已选子句总时长：优先以 target_end 最大值衡量实际成片长度，其次累加有效子句时长。"""
    if not clauses:
        return 0.0
    target_ends = [float(c.target_end) for c in clauses if c.target_end is not None]
    if target_ends and max(target_ends) > 0:
        return max(0.0, max(target_ends))
    return round(sum(_effective_clause_duration(c) for c in clauses), 3)


def compute_eligible_total_duration(
    clauses: list[LiteClause],
    *,
    profile_path: Path | None = None,
    vocab_rules_path: Path | None = None,
) -> tuple[float, int]:
    """计算全片非拦截合规子句总时长 eligible_total_dur（联动剔除同 split_from 句组）。"""
    if not clauses:
        return 0.0, 0
    det = run_deterministic_gate(
        clauses,
        profile_path=profile_path,
        vocab_rules_path=vocab_rules_path,
    )
    blocked: set[int] = set(det.get("blocker_clause_ids") or [])
    if blocked:
        groups: dict[int, list[int]] = {}
        for c in clauses:
            if c.split_from is not None:
                groups.setdefault(c.split_from, []).append(c.id)
        for members in groups.values():
            if any(cid in blocked for cid in members):
                blocked.update(members)
    eligible = [c for c in clauses if c.id not in blocked]
    total_dur = sum(_effective_clause_duration(c) for c in eligible)
    return round(total_dur, 3), len(eligible)


def compute_effective_hard_min_duration(
    eligible_total_duration: float,
    *,
    hard_min_seconds: float = DIRECT_PUBLISH_HARD_MIN_SECONDS,
) -> tuple[float, bool]:
    """智能短素材保护：仅当原片有效干货总时长本身不足 95s 时才按比例动态放宽下限；素材充足一律严守 hard_min=90.0s。"""
    base = max(0.0, float(hard_min_seconds))
    elig = max(0.0, float(eligible_total_duration))
    if elig >= SHORT_SOURCE_THRESHOLD_SECONDS:
        return round(base, 3), False
    if elig < MICRO_SOURCE_THRESHOLD_SECONDS:
        return round(min(base, elig * MICRO_SOURCE_RELAX_RATIO), 3), True
    return round(min(base, elig * SHORT_SOURCE_RELAX_RATIO), 3), True


def run_deterministic_gate(
    clauses: list[LiteClause],
    *,
    profile_path: Path | None = None,
    vocab_rules_path: Path | None = None,
) -> dict[str, Any]:
    """层 1：确定性繁转简合规硬闸门 + 异常语速/截断硬拦截，任何命中均计入 blockers。"""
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

        # 0) 异常语速 / 疑似截断硬拦截（有效汉字 >= 8 且时长 < 0.45s）
        cjk_count = len(re.findall(r"[\u4e00-\u9fff]", simp_text))
        eff_dur = _effective_clause_duration(clause)
        if cjk_count >= ABNORMAL_SPEECH_MIN_CJK and eff_dur < ABNORMAL_SPEECH_MAX_SECONDS:
            msg = (
                f"硬合规拦截 [句{clause.id}] 异常语速/疑似截断"
                f"（{cjk_count}字仅{eff_dur:.3f}s）：{simp_text}"
            )
            blockers.append(msg)
            hits.append(
                {
                    "clause_id": clause.id,
                    "type": "abnormal_speech_rate",
                    "match": f"{cjk_count}字/{eff_dur:.3f}s",
                }
            )

        # 1) 硬禁词匹配（拉丁字母短词按词边界匹配，中文按子串匹配）
        for kw in rules["hard_words"]:
            kw_low = kw.lower()
            matched = False
            if re.fullmatch(r"[a-z0-9 ]+", kw_low):
                matched = re.search(rf"(?<![a-z0-9]){re.escape(kw_low)}(?![a-z0-9])", masked_lower) is not None
            else:
                matched = kw_low in masked_lower
            if matched:
                msg = f"硬合规拦截 [句{clause.id}] 命中禁词「{kw}」：{simp_text}"
                blockers.append(msg)
                hits.append({"clause_id": clause.id, "type": "hard_word", "match": kw})

        # 2) douyin-strict 正则匹配
        for pat in compiled_profile_re:
            m = pat.search(masked)
            if m:
                msg = f"硬合规拦截 [句{clause.id}] 命中规则「{m.group(0)}」：{simp_text}"
                blockers.append(msg)
                hits.append({"clause_id": clause.id, "type": "profile_regex", "match": m.group(0)})

        # 3) 通用交易/尺码/报价/履约/复刻/原版大货/品牌定制/场控结构化正则
        for label, pat in _GENERIC_HARD_PATTERNS:
            m = pat.search(masked)
            if m:
                msg = f"硬合规拦截 [句{clause.id}] 命中{label}「{m.group(0)}」：{simp_text}"
                blockers.append(msg)
                hits.append({"clause_id": clause.id, "type": label, "match": m.group(0)})

        # 4) 复核提醒词（仅 warning，不直接否决）
        for rw in rules["review_words"]:
            if rw.lower() in masked_lower:
                warnings.append(f"复核提醒 [句{clause.id}] 含词「{rw}」：{simp_text}")

    # 去重保序
    blockers = list(dict.fromkeys(blockers))
    warnings = list(dict.fromkeys(warnings))
    blocker_clause_ids = list(dict.fromkeys(int(h["clause_id"]) for h in hits if "clause_id" in h))
    return {
        "passed": len(blockers) == 0,
        "blockers": blockers,
        "warnings": warnings,
        "hits": hits,
        "blocker_clause_ids": blocker_clause_ids,
    }


def _extract_clause_ids_from_messages(messages: list[str], valid_ids: set[int]) -> list[int]:
    found: list[int] = []
    for msg in messages:
        for m in re.finditer(r"\[(?:句|id=)?(\d+)\]|句(\d+)", str(msg)):
            cid = int(m.group(1) or m.group(2))
            if cid in valid_ids and cid not in found:
                found.append(cid)
    return found


def evaluate_publish_gate(
    clauses: list[LiteClause],
    *,
    main_product: str = "",
    eligible_total_duration: float | None = None,
    actual_duration_seconds: float | None = None,
    hard_min_seconds: float | None = None,
    soft_max_seconds: float = DIRECT_PUBLISH_SOFT_MAX_SECONDS,
    llm_fn: LlmJsonFn | None = None,
    provider: str | None = None,
    model: str | None = None,
    cwd: Path | None = None,
    skip_ai_review: bool = False,
    profile_path: Path | None = None,
    vocab_rules_path: Path | None = None,
) -> QualityGateReport:
    """执行双层发布质检门：层 1 确定性硬闸门（含 >= 90s 硬时长门禁与短素材保护）+ 层 2 校准版 AI 5 项总检。"""
    det = run_deterministic_gate(
        clauses,
        profile_path=profile_path,
        vocab_rules_path=vocab_rules_path,
    )
    blockers = list(det["blockers"])
    warnings = list(det["warnings"])
    valid_ids = {c.id for c in clauses}
    blocker_clause_ids: list[int] = [cid for cid in det.get("blocker_clause_ids") or [] if cid in valid_ids]
    actual_dur = (
        max(0.0, float(actual_duration_seconds))
        if actual_duration_seconds is not None
        else compute_clauses_duration(clauses)
    )
    checks: dict[str, Any] = {
        "deterministic": det,
        "ai_review": None,
        "blocker_clause_ids": blocker_clause_ids,
        "duration_too_short": False,
        "duration_ok": True,
    }

    if not clauses:
        return QualityGateReport(
            status="yellow",
            score=0,
            blockers=["成片没有任何有效口播内容"],
            warnings=warnings,
            checks=checks,
            blocker_clause_ids=[],
        )

    # 层 1.5：硬时长门禁（原片有效干货 >= 95s 时严守 hard_min=90.0s；短素材按比例动态放宽）
    duration_gate_enabled = eligible_total_duration is not None or hard_min_seconds is not None
    if duration_gate_enabled:
        base_hard_min = (
            DIRECT_PUBLISH_HARD_MIN_SECONDS
            if hard_min_seconds is None
            else max(0.0, float(hard_min_seconds))
        )
        if eligible_total_duration is not None:
            effective_hard_min, short_source_relaxed = compute_effective_hard_min_duration(
                eligible_total_duration,
                hard_min_seconds=base_hard_min,
            )
        else:
            effective_hard_min, short_source_relaxed = round(base_hard_min, 3), False

        duration_too_short = actual_dur < effective_hard_min
        checks["duration"] = {
            "checked": True,
            "actual_seconds": round(actual_dur, 3),
            "eligible_total_seconds": (
                round(float(eligible_total_duration), 3)
                if eligible_total_duration is not None
                else None
            ),
            "base_hard_min_seconds": round(base_hard_min, 3),
            "effective_hard_min_seconds": round(effective_hard_min, 3),
            "soft_max_seconds": round(float(soft_max_seconds), 3),
            "short_source_relaxed": short_source_relaxed,
            "duration_too_short": duration_too_short,
        }
        checks["duration_too_short"] = duration_too_short
        checks["duration_ok"] = not duration_too_short

        if duration_too_short:
            elig_note = (
                f"（原片有效合规干货 {float(eligible_total_duration):.1f}s）"
                if eligible_total_duration is not None
                else ""
            )
            blockers.append(
                f"硬时长拦截(duration_too_short)：成片实测 {actual_dur:.1f}s < 硬下限 {effective_hard_min:.1f}s"
                f"{elig_note}，请保住优质 Hook 与主干并从高价值候选池补充卖点/工艺/穿搭干货至 95-130s"
            )
        elif soft_max_seconds > 0 and actual_dur > float(soft_max_seconds):
            warnings.append(
                f"时长偏长提醒：成片实测 {actual_dur:.1f}s 超过软上限 {float(soft_max_seconds):.1f}s（目标 95-130s），可酌情精修"
            )
    else:
        checks["duration"] = {
            "checked": False,
            "actual_seconds": round(actual_dur, 3),
        }

    score = 90 if (det["passed"] and not checks["duration_too_short"]) else 40
    if not skip_ai_review:
        script_lines = "\n".join(
            f"[{c.id}] ({(c.target_start or 0.0):.1f}s-{(c.target_end or c.duration):.1f}s)"
            f"{f' [{c.role}]' if c.role else ''} {to_simplified(c.display_text)}"
            for c in clauses
        )
        prompt = (
            f"你是抖音高端女装短视频上线总审官（主品：{main_product or '主推女装'}；当前成片实测时长：{actual_dur:.1f}s，共 {len(clauses)} 条子句）。\n"
            "请以《塞纳回忆》等抖音女装爆款成片为标杆，对以下成片完整字幕做【5 项上线终检】（目标成片时长 95-130s、硬下限 >= 90s，五幕节奏：Hook 3-6s → 痛点+面料版型 25-35s → 工艺细节+上身实证 25-35s → 多场景穿搭+全色系对比 25-35s → 干脆收尾 5-10s）：\n"
            "1. hook_ok（一票否决硬项）：黄金前 3 秒（1-2 句、3-6s）是否属于以下任一高抓手爆款开场：\n"
            "   - 精准场景直击问句（如「要参加公司年会吗姐妹们 / 要参加大型商务场合吗」等一秒命中刚需穿着场景的提问开场）；\n"
            "   - 强氛围定调 / 痛点反差击穿 / 显瘦显腿长视觉实证 / 高端工艺与专柜级背书；\n"
            "   若出现连词起句（如而且/所以/但是/然后）、平淡唠嗑铺垫、无头悬空指代句或毫无刷屏抓手，必须判 hook_ok=false！\n"
            "2. structure_flow_ok（一票否决硬项）：整体是否遵循抖音女装爆款五幕递进（强Hook → 痛点+面料版型王炸 → 工艺细节+上身实证 → 穿搭配色种草 → 干脆情绪收尾）？"
            "若出现生硬跳题、逻辑断裂、单句/单段超 10s 冗长唠嗑或头重脚轻虎头蛇尾，必须判 structure_flow_ok=false！\n"
            "3. single_product_ok（一票否决硬项）：全程是否只讲同一主品，无串品干扰；\n"
            "4. fluency_ok（一票否决硬项）：无半截残句、无异常截断、无连续 3 遍车轱辘复读；\n"
            "5. compliance_ok（一票否决硬项）：0 明确大牌侵权/原版大货对比/价格报价/尺码库存/场控催单风险。\n\n"
            "【Blocker vs Warning 严格校准边界（必须遵守）】\n"
            "● 真正 Blocker（必须一票否决，写进 blockers，并将对应子句 ID 填入 blocker_clause_ids，同时在 revision_advice 给出明确返修方向）：\n"
            "  - hook_ok=false（平淡开头/连词起句/无头悬空句/前3秒无抓手）；\n"
            "  - structure_flow_ok=false（结构混乱/明显跳题/冗长唠嗑铺垫/缺少五幕递进）；\n"
            "  - 明确大牌名侵权（如香奈儿/Chanel、迪奥/Dior、爱马仕/Hermes、普拉达/Prada、MiuMiu、古驰、LV、施华洛世奇等）；\n"
            "  - 原版/大货/打版/复刻/1比1/高仿/品牌定制对比；\n"
            "  - 价格/报价/金额数字/折扣/满减；\n"
            "  - 尺码（S/M/L/28码等）/库存/余量/加单/翻单/发货期/慎拍/直播场控催单；\n"
            "  - 明显串品（脱离主品推销另一件衣服）；\n"
            "  - 明显半截残句、异常截断、或连续 3 遍以上车轱辘复读。\n"
            "● 绝不能判为 Blocker（严禁因这些词扣分至 85 分以下，最多在 warnings 轻提或直接忽略）：\n"
            "  - 为达到 95-130s 爆款含金量而保留的多维度卖点、工艺实测、多色系风格对比与多场景穿搭（只要逻辑清晰、无纯唠嗑水话，绝不因成片在 95-135s 区间而判偏长或扣分）；\n"
            "  - 抖音女装行业通用风格与质感词：小香风、莫兰迪、老钱风、高奢 / 高奢感、出口级别、奥地利钻 / 水钻、精纺羊毛、百分百羊毛；\n"
            "  - 常见带货口播表达与网感词：显瘦 / 巨显瘦、完全不扎、不扎、很高级、板正、万元级别、专柜无压力、姐妹们 / 宝贝们、给到夯、漂亮饭、白牛等；\n"
            "  - 客观身材参数（身高1米6、体重102斤、臀围92等）和面料客观参数（门幅1米08、用量2米9等）。\n"
            "● 评分标准：5 项全绿且不存在上述真正 Blocker 时，请给 score >= 88、blockers=[]、blocker_clause_ids=[]、revision_advice=\"\"（绿灯放行）；\n"
            "  若 hook_ok=false 或 structure_flow_ok=false，必须在 revision_advice 中具体写出「开头为何不达标、应换成什么类型的强Hook、哪几段跳题需要如何重排」，"
            "以便编导系统触发真重写自愈！若存在具体违规/复读/残缺子句，务必把其方括号数字 [id] 填入 blocker_clause_ids。\n\n"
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
            ai_blockers: list[str] = []
            for b in ai_data.get("blockers") or []:
                b_str = str(b).strip()
                if b_str:
                    ai_blockers.append(b_str)
                    if b_str not in blockers:
                        blockers.append(b_str)
            for w in ai_data.get("warnings") or []:
                w_str = str(w).strip()
                if w_str and w_str not in warnings:
                    warnings.append(w_str)
            for raw_cid in ai_data.get("blocker_clause_ids") or []:
                try:
                    cid = int(raw_cid)
                except (TypeError, ValueError):
                    continue
                if cid in valid_ids and cid not in blocker_clause_ids:
                    blocker_clause_ids.append(cid)
            for cid in _extract_clause_ids_from_messages(ai_blockers, valid_ids):
                if cid not in blocker_clause_ids:
                    blocker_clause_ids.append(cid)

            hook_ok = ai_data.get("hook_ok")
            structure_flow_ok = ai_data.get("structure_flow_ok", True)
            revision_advice = str(ai_data.get("revision_advice") or "").strip()

            if hook_ok is False and not any(("hook" in b.lower() or "开头" in b or "开场" in b) for b in blockers):
                blockers.append("AI 总检阻塞：黄金前 3 秒 Hook 不达标（平淡/连词起句/无抓手），必须更换强开头")
            if structure_flow_ok is False and not any(("结构" in b or "衔接" in b or "跳题" in b or "五幕" in b) for b in blockers):
                blockers.append("AI 总检阻塞：爆款五幕结构衔接不达标（跳题/唠嗑过长/缺少递进），必须重排结构")
            if ai_data.get("fluency_ok") is False and not any(("流畅" in b or "残句" in b or "复读" in b or "截断" in b) for b in blockers):
                blockers.append("AI 总检阻塞：语句流畅度不达标（存在半截残句/截断或车轱辘复读）")
            if ai_data.get("compliance_ok") is False and not any("合规" in b for b in blockers):
                blockers.append("AI 总检发现隐性合规风险")
            if ai_data.get("single_product_ok") is False and not any("串品" in b for b in blockers):
                blockers.append("AI 总检发现疑似串品内容")

            checks["hook_ok"] = hook_ok is not False
            checks["structure_flow_ok"] = structure_flow_ok is not False
            checks["needs_story_rewrite"] = bool(hook_ok is False or structure_flow_ok is False)
            checks["revision_advice"] = revision_advice
        except Exception as exc:
            warnings.append(f"AI 总检调用失败，降级为黄灯复核：{exc}")
            score = min(score, 80)

    checks["blocker_clause_ids"] = list(blocker_clause_ids)
    if blockers:
        score = min(score, 79)

    status = "green" if (len(blockers) == 0 and score >= 85) else "yellow"
    return QualityGateReport(
        status=status,
        score=max(0, min(100, int(score))),
        blockers=blockers,
        warnings=warnings,
        checks=checks,
        blocker_clause_ids=blocker_clause_ids,
    )
